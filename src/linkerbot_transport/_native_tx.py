"""Future and endpoint adapters. The only message queue is in transport-cpp."""

from __future__ import annotations

import math
import threading
import time
from concurrent.futures import wait as wait_futures
from itertools import islice

from . import _native
from .can.can import _validate_classic_message
from .errors import (
    ClosedError,
    QueueFullError,
    TimeoutError,
    TransportError,
    ValidationError,
)
from .receipts import BatchSendReceipt, SendOutcome, SendResult
from .transmit import SendOptions, SendPolicy, TransmitHealth

if not hasattr(_native.Ticket, "completed_results"):
    raise ImportError("rebuild linkerbot-transport with the matching native extension")

# steady_clock and time.monotonic need not use the same epoch.
_OFFSET = time.monotonic() - _native.now()
_COARSE_CLOCK = time.get_clock_info("monotonic").implementation.startswith(
    "GetTickCount"
)


def monotonic() -> float:
    """Read 'now' on the same timeline as projected native events."""
    # On Windows, GetTickCount64 can stay unchanged for ~16 ms while
    # steady_clock advances. A fixed epoch offset alone cannot order them.
    if _COARSE_CLOCK:
        return _native.now() + _OFFSET
    return time.monotonic()


def python_time(value):
    return None if value is None else value + _OFFSET


def native_time(value):
    return None if value is None else value - _OFFSET


def microseconds(value):
    if not math.isfinite(value) or value < 0:
        raise ValidationError("duration must be finite and non-negative")
    return math.ceil(value * 1_000_000)


def _frame(msg):
    _validate_classic_message(msg)
    if msg.is_remote_frame or msg.is_error_frame:
        raise ValidationError("expected a classic CAN data frame")
    return msg.arbitration_id, msg.is_extended_id, bytes(msg.data), 0


class _Receipt(BatchSendReceipt):
    def __init__(self, count, *, ticket=None, family=None):
        super().__init__(frame_count=count)
        self.ticket = _native.Ticket() if ticket is None else ticket
        self._family = family
        self.cancel_error = None

    @property
    def generation(self):
        return self.ticket.result()[1]

    @property
    def accepted_at_s(self):
        return python_time(self.ticket.result()[2])

    @property
    def sent_frames(self):
        return self.ticket.result()[6]

    @property
    def claimed_at_s(self):
        return python_time(self.ticket.result()[3])

    @property
    def claimed_order(self):
        return self.ticket.result()[4]

    def publish(self, result):
        outcome, gen, accepted, claimed, order, completed, _ = result
        if outcome in ("dispatched", "superseded"):
            terminal = SendOutcome(outcome)
            value = SendResult(
                terminal,
                gen,
                python_time(accepted),
                python_time(claimed),
                python_time(completed),
                order,
            )
            with self._transition_lock:
                self._outcome = terminal
            self.set_result(value)
            return

        if outcome == "cancelled":
            failure = self.cancel_error or ClosedError("native send cancelled")
        elif outcome == "expired":
            failure = TimeoutError("send expired before dispatch")
        else:
            try:
                self.ticket.raise_error()
            except Exception as error:
                error.sent_frames = self.sent_frames
                failure = error
            else:
                failure = TransportError("native send failed")
        # Only the notification worker publishes this Future. Its callbacks
        # must be able to read the outcome from another thread.
        with self._transition_lock:
            self._outcome = SendOutcome.FAILED
        self.set_exception(failure)


class NativeEndpoint:
    """One logical endpoint. Track Python futures without retaining CAN payloads."""

    def __init__(self, device):
        self.device = device
        self._pending = {}
        self._endpoint = None
        self._families = {}
        self._accepted = self._dispatched = self._superseded = self._failed = 0
        self._full = self._stale = self._expired = 0

    def submit_fifo(self, message, **options):
        return self.submit_fifo_batch((message,), **options)

    def submit_fifo_batch(self, messages, **options):
        return self.submit(tuple(islice(messages, 33)), **options)

    def submit_latest(self, message, *, command_family, **options):
        if command_family is None:
            raise ValidationError("latest sends require command_family")
        return self.submit(
            message if isinstance(message, tuple) else (message,),
            latest_family=command_family,
            **options,
        )

    def replace_latest_if_pending(self, message, **options):
        return self.submit_latest(message, replace_only=True, **options)

    def submit(
        self,
        messages,
        *,
        endpoint_id,
        latest_family=None,
        priority=0,
        deadline_at_s=None,
        request_interval_s=0,
        max_pending_age_s=None,
        replace_only=False,
        _submit=None,
    ):
        policy = SendPolicy.FIFO if latest_family is None else SendPolicy.LATEST
        SendOptions(endpoint_id, policy, latest_family, priority, deadline_at_s)
        if not messages or len(messages) > 32:
            raise ValidationError("expected 1 to 32 messages per CAN batch")
        if self.device._fd:
            from .canfd._native import encode

            frames = [encode(msg, self.device._key) for msg in messages]
        else:
            frames = [_frame(msg) for msg in messages]
        gap = microseconds(request_interval_s)
        age = None if max_pending_age_s is None else microseconds(max_pending_age_s)
        receipt = _Receipt(len(frames), family=latest_family)
        with self.device._lock:
            session = self.device._require_open()
            if not self.device._accepting:
                raise ClosedError("native endpoint is stopping")
            if self._endpoint is not None and endpoint_id != self._endpoint:
                raise ValidationError("endpoint_id does not match this device")
            self._endpoint = endpoint_id
            if len(self._pending) >= self.device._capacity + 128:
                self._full += 1
                raise QueueFullError("native completion backlog is full")
            # Intern live families by Python equality, including tuple and enum keys.
            family = ""
            if latest_family is not None:
                family, live = self._families.get(
                    latest_family, (str(self._accepted + 1), 0)
                )
                self._families[latest_family] = family, live + 1
            self._pending[receipt] = receipt.ticket
            try:
                # Arm motion must consume any new fault feedback and enqueue
                # under its native cycle mutex. Keep the same endpoint policy,
                # capacity, completion and family accounting for that path.
                submit = session.submit if _submit is None else _submit
                accepted = submit(
                    receipt.ticket,
                    frames,
                    gap,
                    family,
                    priority,
                    native_time(deadline_at_s),
                    age,
                    replace_only,
                )
            except BaseException as error:
                self._remove(receipt)
                self._full += isinstance(error, QueueFullError)
                self._stale += isinstance(error, TimeoutError)
                raise
            if not accepted:
                self._remove(receipt)
                return None
            self._accepted += 1
            return receipt

    def observe(self, ticket, count=1):
        """Publish a ticket already admitted by the device's cycle worker."""
        receipt = _Receipt(count, ticket=ticket)
        with self.device._lock:
            session = self.device._require_open()
            if self.device._stopped:
                raise ClosedError("native completion worker has stopped")
            self._pending[receipt] = ticket
            self._accepted += 1
            # A fast backend can complete before we register the ticket.
            session.signal().notify()
        return receipt

    def _remove(self, receipt):
        del self._pending[receipt]
        key = receipt._family
        if key is not None:
            receipt._family = None
            family, live = self._families[key]
            if live == 1:
                del self._families[key]
            else:
                self._families[key] = family, live - 1

    def collect(self):
        # Retain each future until publication. A concurrent drain must still
        # observe receipts waiting behind another Python callback.
        return _native.Ticket.completed_results(self._pending) if self._pending else ()

    def finish(self, receipt, outcome):
        self._dispatched += outcome == "dispatched"
        self._superseded += outcome == "superseded"
        self._failed += outcome not in ("dispatched", "superseded")
        self._expired += outcome == "expired"
        self._remove(receipt)

    def cancel_endpoint(
        self, endpoint_id, error, *, timeout_s=None, receipts=None, wait=True
    ):
        with self.device._lock:
            if not self._pending or endpoint_id != self._endpoint:
                return 0
            selected = tuple(
                self._pending
                if receipts is None
                else (r for r in receipts if r in self._pending)
            )
            if not selected:
                return 0
            count = self.device._require_open().cancel_pending(
                [r.ticket for r in selected]
            )
            for receipt in selected:
                if receipt.cancel_error is None:
                    receipt.cancel_error = error
        if wait and threading.current_thread() is not self.device._thread:
            timeout = self.device._timeout if timeout_s is None else timeout_s
            if wait_futures(selected, timeout=timeout).not_done:
                raise TimeoutError("native CAN batch is still in flight")
        return count

    def get_health(self):
        with self.device._lock:
            if self.device._session is None and self.device._closed_health is not None:
                generation = self.device._closed_health.generation
                active, fifo, latest, busy, oldest = False, 0, 0, False, None
            else:
                active, _, generation, _, fifo, latest, busy, oldest, _ = (
                    self.device._require_open().health()
                )
            in_flight = sum(
                r.frame_count
                for r in self._pending
                if busy and r.claimed_order is not None and not r.ticket.completed()
            )
            return TransmitHealth(
                running=active and self.device._accepting,
                generation=generation,
                pending_latest=latest,
                pending_fifo=fifo,
                in_flight=bool(busy),
                accepted=self._accepted,
                dispatched=self._dispatched,
                superseded=self._superseded,
                failed=self._failed,
                rejected_full=self._full,
                expired=self._expired,
                rejected_stale=self._stale,
                in_flight_frames=in_flight,
                oldest_pending_age_s=None
                if oldest is None
                else max(0, monotonic() - python_time(oldest)),
            )

    def close(self):
        self.device.stop_admission_and_drain()
