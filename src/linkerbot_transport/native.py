"""CAN and CAN FD device adapter to the shared C++ TransportRuntime."""

from __future__ import annotations

import atexit
import logging
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from functools import partial

import can

from ._python_can import ChannelClaim, canonical_channel, open_bus, rollback_bus_open
from ._worker import WorkerThread, log_failure
from .can import CANTransport
from .can.can import CANMessageDispatcher, _validate_classic_receive
from .contracts import TransportHealth, TransportState
from .errors import (
    ClosedError,
    DeviceNotReadyError,
    ErrorCode,
    TimeoutError,
    UnsupportedOperationError,
    ValidationError,
)
from .routing import (
    CANRouteKey,
    RoutedMessage,
    RouteHealth,
    _MaskedCANRoute,
    _validate_timeout,
)

_LOG = logging.getLogger(__name__)
_ACTIVE = set()
_FAILED_OPEN = {}
_REGISTRY = threading.Lock()
_LINK_SETUP = threading.Lock()


def native_enabled(descriptor):
    """Only built-in SDK descriptors are owned by the native shared runtime."""
    from .canfd import CANFDTransport, PythonCANFDTransport, SocketCANFDTransport

    if type(descriptor) not in (
        CANTransport,
        CANFDTransport,
        PythonCANFDTransport,
        SocketCANFDTransport,
    ):
        return False
    # An explicitly injected dispatcher owns its own I/O (e.g. a scripted peer).
    if descriptor._injected_dispatcher:
        return False
    if os.environ.get("LINKERBOT_TRANSPORT_BACKEND", "").strip().lower() not in (
        "",
        "native",
    ):
        raise UnsupportedOperationError(
            "Only the native Transport backend is supported"
        )
    if not descriptor._native_compatible:
        raise UnsupportedOperationError(
            "native CAN requires the built-in dispatcher and routing"
        )
    return True


class _VirtualDriver:
    """Bridge only the explicitly requested python-can virtual simulator."""

    def __init__(self, key):
        # A Python exception becomes a C++ I/O error at the driver boundary.
        # Keep any failed rollback owner here until a retry can close it.
        channel = (key.interface_type, key.interface_name)
        with _REGISTRY:
            cleanup = _FAILED_OPEN.get(channel)
        if cleanup is not None:
            cleanup.stop()
            with _REGISTRY:
                if _FAILED_OPEN.get(channel) is cleanup:
                    del _FAILED_OPEN[channel]
        self._claim = ChannelClaim(
            key.interface_type, key.interface_name, ("native", key)
        )
        try:
            self._bus = open_bus(
                channel=key.interface_name,
                interface=key.interface_type,
                bitrate=key.bitrate,
                fd=False,
                receive_own_messages=key.receive_own_messages,
                **dict(key.bus_options),
            )
        except BaseException as error:
            try:
                rollback_bus_open(error, self._claim)
            finally:
                cleanup = getattr(error, "_failed_dispatcher", None)
                if cleanup is not None:
                    with _REGISTRY:
                        _FAILED_OPEN[channel] = cleanup
            raise

    def read(self):
        msg = self._bus.recv(timeout=0.01)
        _validate_classic_receive(msg)
        if msg is None or msg.is_remote_frame:
            return None
        return (
            (msg.arbitration_id, msg.is_extended_id, bytes(msg.data)),
            max(0, round(msg.timestamp * 1e9)),
            msg.is_rx,
        )

    def write(self, identifier, extended, data):
        self._bus.send(
            can.Message(arbitration_id=identifier, is_extended_id=extended, data=data),
            timeout=CANMessageDispatcher.SEND_TIMEOUT_S,
        )

    def close(self):
        if self._bus is not None:
            self._bus.shutdown()
            self._bus = None
            self._claim.release()


class _Subscription:
    def __init__(self, inbox, keys, callback, fd):
        self._fd = fd
        self._inbox = inbox
        self.route_keys = keys
        self.route_key = keys[0]
        self.generation = inbox.health()[1]
        self._callback = callback
        self._seen = (0, 0, False)
        self._cycle_receiving = False

    def poll(self):
        closed, _, _, _, delivered, overflow, _ = self._inbox.health()
        status = delivered, overflow, closed
        if self._seen != status and self._callback is not None:
            overflow_changed = overflow != self._seen[1]
            self._seen = status
            # The native cycle waits on this inbox itself and publishes
            # complete events. Don't wake the Python actor once per row.
            if self._cycle_receiving and not closed and not overflow_changed:
                return False
            try:
                self._callback()
            except BaseException:
                log_failure(_LOG.exception, "native route notifier failed")
        return closed

    def get_health(self):
        closed, generation, capacity, pending, delivered, overflow, dropped = (
            self._inbox.health()
        )
        return RouteHealth(
            self.route_key,
            generation,
            not closed,
            capacity,
            pending,
            delivered,
            overflow,
            dropped,
            self.route_keys,
        )

    def receive(self, *, timeout_s=None):
        from ._native_tx import monotonic, native_time

        _validate_timeout(timeout_s)
        until = None if timeout_s is None else native_time(monotonic() + timeout_s)
        packet = self._inbox.receive(until)
        if packet is None:
            raise TimeoutError("no routed message received before timeout")
        return self._decode(packet)

    def try_receive(self):
        packet = self._inbox.receive(0)
        return self._decode(packet) if packet is not None else None

    def _decode(self, packet):
        from ._native_tx import python_time

        (
            identifier,
            ext,
            data,
            ts,
            rx,
            route,
            extended,
            gen,
            seq,
            received,
            order,
            flags,
            ticks,
        ) = packet
        msg = self._message(identifier, ext, data, ts, rx, flags, ticks)
        return RoutedMessage(
            msg, CANRouteKey(route, extended), gen, seq, python_time(received), order
        )

    def _message(self, identifier, ext, data, ts, rx, flags, ticks):
        if self._fd:
            from .canfd._native import decode

            return decode(identifier, ext, data, flags, ticks, rx, ts)
        return can.Message(
            arbitration_id=identifier,
            is_extended_id=ext,
            data=data,
            timestamp=ts,
            is_rx=rx,
        )

    def close(self):
        self._inbox.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class NativeDevice:
    """One logical device, with shared physical I/O and isolated admission."""

    def __init__(
        self,
        descriptor,
        *,
        identity,
        arm,
        send_period_s,
        fifo_capacity,
        join_timeout_s,
        standard_tx_ids=(),
    ):
        try:
            from ._native_tx import NativeEndpoint, microseconds
        except ImportError as error:
            raise UnsupportedOperationError(
                "native CAN extension unavailable; build linkerbot-transport with LINKERBOT_TRANSPORT_CPP"
            ) from error
        if not native_enabled(descriptor):
            raise UnsupportedOperationError(
                "native CAN requires a built-in CANTransport"
            )
        if not identity or fifo_capacity < 1 or join_timeout_s <= 0:
            raise ValidationError("invalid native device settings")
        self._claim = None
        self._fd = type(descriptor) is not CANTransport
        key = self._key = descriptor.pool_key
        if self._fd:
            from .canfd._native import open_args

            backend, channel, bitrate, echo, options, fd, data_bitrate = open_args(key)
        else:
            self.can_interface = descriptor.can_interface
            backend, channel = key.interface_type, key.interface_name
            bitrate, echo = key.bitrate, key.receive_own_messages
            options = {k: str(v) for k, v in key.bus_options}
            fd, data_bitrate = False, 0
        channel = canonical_channel(backend, channel)
        self._channel = (
            backend,
            channel,
            bitrate,
            echo,
            tuple(sorted(options.items())),
            fd,
            data_bitrate,
        )

        self._arm = arm
        self._standard_tx_ids = frozenset(standard_tx_ids)
        self._identity = identity
        self._period = microseconds(send_period_s)
        self._timeout = join_timeout_s
        self._capacity = fifo_capacity
        self._lock = threading.RLock()
        self._lifecycle = threading.RLock()
        self._session = self._profile = self._thread = None
        self._accepting = False
        self._stopped = False
        self._closing = False
        self._closed_health = None
        self._routes = set()
        self.tx = NativeEndpoint(self)

    def _profile_for_channel(self):
        from . import _native

        key = self._channel
        return _native.Profile(
            key[0],
            key[1],
            key[2],
            repr(key[3:]),
            self._identity,
            self._arm,
            self._period,
            _native.Domain(self._capacity, self._arm),
            sorted(self._standard_tx_ids),
        )

    def _open_session(self):
        backend, name, _, echo, options, fd, data_bitrate = self._channel
        if backend == "virtual" and not self._fd:
            return self._profile.open(partial(_VirtualDriver, self._key))

        # Each logical owner retains a claim, including while the physical
        # driver is being replaced on recovery or a failed close is retried.
        if self._fd and backend == "socketcan":
            from .canfd._native import prepare_channel

            with _LINK_SETUP:
                self._claim = ChannelClaim(backend, name, ("native", self._channel))
                try:
                    if self._claim.first_owner:
                        prepare_channel(self._key)
                    return self._profile.open_native(
                        echo, dict(options), fd, data_bitrate
                    )
                except BaseException:
                    self._release_claim()
                    raise
        self._claim = ChannelClaim(backend, name, ("native", self._channel))
        return self._profile.open_native(echo, dict(options), fd, data_bitrate)

    def _release_claim(self):
        if self._claim is not None:
            self._claim.release()
            self._claim = None

    def _connect(self):
        # The lifecycle and state locks are held by the caller.
        if self._session is not None:
            if self._accepting:
                return False
            raise DeviceNotReadyError("finish closing the previous session")
        if self._thread is not None and not self._thread.exited.is_set():
            raise DeviceNotReadyError("previous callbacks are still running")
        self._profile = self._profile_for_channel()
        try:
            self._session = self._open_session()
        except BaseException:
            self._release_claim()
            self._profile = None
            raise
        with _REGISTRY:
            _ACTIVE.add(self)
        self._closed_health = None
        self._closing = False
        self._stopped = False
        self.tx._scanned_revision = None
        self._accepting = True
        return True

    def open(self):
        failed = None
        try:
            with self._lifecycle, self._lock:
                if not self._connect():
                    return
                try:
                    self._thread = WorkerThread(
                        target=self._notify,
                        args=(self._session.signal(),),
                        daemon=True,
                        name="LinkerbotNative-" + self._identity,
                    )
                    self._thread.start()
                except BaseException:
                    # Revoke ownership before the worker can take the lock.
                    failed, self._thread = self._thread, None
                    self.close()
                    raise
        finally:
            if failed is not None and failed.is_alive():
                failed.wait_exited(self._timeout)

    def _open_native_session(self):
        """Borrow this device's existing C++ channel without a notifier thread."""
        with self._lifecycle, self._lock:
            if not self._connect():
                raise DeviceNotReadyError("native device session already open")
            return self._session

    def _open_hand_device(self, config, detect_l30, expected=None):
        """Lend the owned endpoint to C++ HandDevice, without a Python poller."""
        with self._lifecycle, self._lock:
            if not self._connect():
                raise DeviceNotReadyError(
                    "native Hand runtime already owns the session"
                )
            # HandDevice receives only C++ callbacks. Virtual CAN is the sole
            # backend that invokes Python for frame I/O.
            try:
                return self._profile.hand_device(
                    config, self._session, detect_l30, expected
                )
            except BaseException:
                self.close()
                raise

    def _require_open(self):
        if self._session is None:
            raise DeviceNotReadyError("native device is closed")
        return self._session

    def _notify(self, signal):
        owner = threading.current_thread()
        # Read the revision BEFORE collecting to avoid a lost wake-up. This
        # worker publishes futures and wake-ups only. It never sends or reads.
        while True:
            rev = signal.revision()
            retry, stopping = self._notify_once(owner)
            if retry:
                time.sleep(0.001)
                continue
            if stopping:
                return
            signal.wait(rev)

    def _notify_once(self, owner):
        # Drop callbacks, receipts and closed routes before waiting for more work.
        retry = False
        with self._lock:
            # A delayed bootstrap cannot adopt a reopened device. Recovery
            # may legitimately replace the session under the same worker.
            if self._thread is not owner:
                return False, True
            try:
                ready = self.tx.collect()
            except Exception:
                log_failure(_LOG.exception, "native send results unavailable")
                ready, retry = (), True
            routes = tuple(self._routes)
            stopping = self._stopped
        for receipt, result in ready:
            try:
                receipt.publish(result)
            except BaseException:
                # A callback can raise after Future has become terminal.
                # Retry conversion failures only for unpublished receipts.
                log_failure(_LOG.exception, "native send notification failed")
            if receipt.done():
                with self._lock:
                    self.tx.finish(receipt, result[0])
            else:
                with self._lock:
                    self.tx._scanned_revision = None
                retry = True
        notify_cycle = getattr(self, "_cycle_notify", None)
        if notify_cycle is not None:
            try:
                notify_cycle()
            except BaseException:
                log_failure(_LOG.exception, "native cycle notification failed")
        for route in routes:
            if route.poll():
                with self._lock:
                    self._routes.discard(route)
        return retry, stopping

    def hand_cycle(self, command_period_s, route):
        from ._hand_cycle import HandCycle

        with self._lock:
            return HandCycle(self, command_period_s, route)

    def _cycle_encode(self, msg):
        if self._fd:
            from .canfd._native import encode

            return encode(msg, self._key)
        from ._native_tx import _frame

        return _frame(msg)

    def _cycle_decode(self, msg):
        return msg

    def subscribe_routes(
        self,
        keys,
        *,
        queue_capacity=None,
        on_available=None,
        extended_mask=None,
        observe=False,
    ):
        """Subscribe as the primary consumer, or observe copies of matching frames."""
        keys = tuple(keys)
        if not keys or not all(isinstance(k, CANRouteKey) for k in keys):
            raise ValidationError("expected CAN route keys")
        if queue_capacity is None:
            queue_capacity = 256
        if queue_capacity < 1 or (
            on_available is not None and not callable(on_available)
        ):
            raise ValidationError("invalid route options")
        mask = 0x1FFFFFFF if extended_mask is None else extended_mask
        rules = [
            (
                k.arbitration_id,
                k.mask
                if isinstance(k, _MaskedCANRoute)
                else (mask if k.is_extended_id else 0x7FF),
                k.is_extended_id,
            )
            for k in keys
        ]
        with self._lock:
            session = self._require_open()
            if not self._accepting:
                raise DeviceNotReadyError("native endpoint is stopping")
            inbox = (
                session.subscribe(rules, queue_capacity, True)
                if observe
                else session.subscribe(rules, queue_capacity)
            )
            return self._attach_route(inbox, keys, on_available)

    def _attach_route(self, inbox, keys, on_available):
        """Notify a consumer of an existing inbox without subscribing twice."""
        with self._lock:
            session = self._require_open()
            if not self._accepting:
                raise DeviceNotReadyError("native endpoint is stopping")
            route = _Subscription(inbox, tuple(keys), on_available, self._fd)
            self._routes.add(route)
            session.signal().notify()
            return route

    def submit(self, messages, **options):
        return self.tx.submit(messages, **options)

    def replace_latest_if_pending(self, messages, **options):
        return self.tx.submit(messages, replace_only=True, **options)

    def stop_admission_and_drain(self, *, timeout_s=None):
        with self._lock:
            self._accepting = False
        self.tx.cancel_endpoint(
            self.tx._endpoint,
            ClosedError("native device is stopping"),
            timeout_s=self._timeout
            if timeout_s is None
            else min(timeout_s, self._timeout),
        )

    def check_recovery_allowed(self):
        """Check before disconnecting a hand. The runtime rechecks during reset."""
        with self._lock:
            if self._session is not None:
                self._session.check_recovery_allowed()

    def recover(self):
        from ._native_tx import monotonic, native_time

        # TransportRuntime checks reset blockers before touching the queue.
        # A refused reset leaves both the session and pending work intact.
        with self._lifecycle, self._lock:
            old = self._require_open()
            if self._closing:
                raise ClosedError("finish closing the previous session")
            try:
                self._session = self._profile.recover(
                    old, native_time(monotonic() + self._timeout)
                )
                self.tx._scanned_revision = None
            except BaseException:
                self._accepting = self._accepting and old.health()[0]
                raise
            self._accepting = True

    def get_health(self):
        from ._native_tx import monotonic, python_time

        with self._lock:
            if self._closed_health is not None:
                return self._closed_health
            session = self._require_open()
            health = self._profile.health()
            active, faulted, generation, *_, failures = session.health()
        connected = health.pop("connected") and active
        if faulted:
            health["last_error"] = "native device exceeded its send error limit"
            health["consecutive_errors"] = failures
        elif generation != health["generation"]:
            health["last_error"] = (
                "native device requires rebind after channel recovery"
            )
            connected = False
        health["state"] = TransportState.OPEN if connected else TransportState.FAULTED
        for direction in ("rx", "tx"):
            field = "last_successful_" + direction + "_s"
            ts = health[field] = python_time(health[field])
            health[direction + "_age_s"] = (
                None if ts is None else max(0, monotonic() - ts)
            )
        health["last_error"] = health["last_error"] or None
        health["last_error_code"] = (
            ErrorCode.TRANSPORT if health["last_error"] else None
        )
        return TransportHealth(**health)

    def get_arbiter_health(self):
        return self.tx.get_health()

    def close(self):
        from ._native_tx import monotonic

        self._close_until(monotonic() + self._timeout)

    def _close_until(self, until):
        """Share the caller's budget across admission, native drain and exit."""
        from ._native_tx import monotonic, native_time

        @contextmanager
        def acquire(lock):
            if not lock.acquire(timeout=max(0, until - monotonic())):
                raise TimeoutError("native CAN close timed out waiting for ownership")
            try:
                yield
            finally:
                lock.release()

        with acquire(self._lifecycle):
            with acquire(self._lock):
                if self._session is None:
                    return
                session, thread = self._session, self._thread
                self._accepting = False
                self._closing = True
                # The runtime drops the channel on last close. Retain the last
                # live snapshot, including across a failed shutdown or join.
                if self._closed_health is None:
                    try:
                        self._closed_health = replace(
                            self.get_health(), state=TransportState.CLOSING
                        )
                    except Exception:
                        # A failed channel may no longer have a readable profile.
                        log_failure(
                            _LOG.warning,
                            "native CAN health unavailable on close",
                            exc_info=True,
                        )
            if not self._stopped:
                self._profile.close_device(session, native_time(until))
                with acquire(self._lock):
                    self._stopped = True
                    session.signal().notify()
            elif thread is threading.current_thread():
                return

        # A callback may itself close the device. Never join while holding
        # the lifecycle lock or let a concurrent closer retire a new session.
        if thread and thread is not threading.current_thread():
            if not thread.wait_exited(max(0, until - monotonic())):
                raise TimeoutError("native CAN notification thread has not stopped")
        with acquire(self._lifecycle), acquire(self._lock):
            if self._session is not session:
                return
            if self._closed_health is not None:
                self._closed_health = replace(
                    self._closed_health,
                    state=TransportState.CLOSED,
                    pending_tx=0,
                    pending_rx=0,
                    route_count=0,
                )
            self._routes.clear()
            self._session = self._profile = None
            if self._thread is not threading.current_thread():
                self._thread = None
            self._release_claim()
            with _REGISTRY:
                _ACTIVE.discard(self)


@atexit.register
def _shutdown():
    # Release native threads while Python driver callbacks can still acquire the GIL.
    for device in tuple(_ACTIVE):
        try:
            device.close()
        except Exception:
            log_failure(_LOG.exception, "native CAN shutdown failed")

    for cleanup in tuple(_FAILED_OPEN.values()):
        try:
            cleanup.stop()
        except Exception:
            log_failure(_LOG.exception, "native CAN rollback failed")
