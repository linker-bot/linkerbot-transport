"""Configuration snapshots and process-local ownership for CAN channels."""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .errors import TransportError, ValidationError

_LOGGER = logging.getLogger(__name__)

BusOption = str | int | float | bool | None
_RESERVED = {
    "channel",
    "interface",
    "bustype",
    "bitrate",
    "data_bitrate",
    "fd",
    "receive_own_messages",
    "timing",
    "ignore_config",
    "config_context",
    # device_id can override PCAN's channel, bypassing channel ownership.
    "device_id",
}


def freeze_bus_options(
    options: Mapping[str, BusOption] | None,
) -> tuple[tuple[str, BusOption], ...]:
    """Copy scalar backend options into a stable, hashable snapshot."""
    if options is None:
        return ()
    if not isinstance(options, Mapping):
        raise ValidationError("bus_options must be a mapping")
    result = []
    for key, value in options.items():
        if not isinstance(key, str) or not key or key in _RESERVED:
            raise ValidationError(f"reserved or invalid bus_options key: {key!r}")
        if type(value) not in (str, int, float, bool, type(None)):
            raise ValidationError(f"bus_options[{key!r}] must be a scalar value")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValidationError(f"bus_options[{key!r}] must be finite")
        result.append((key, value))
    return tuple(sorted(result))


def validate_channel(channel: str, interface: str) -> None:
    if not isinstance(channel, str) or not channel.strip():
        raise ValidationError("channel must be a non-empty string")
    if not isinstance(interface, str) or not interface.strip():
        raise ValidationError("interface must be a non-empty string")


def positive_int(value: object, name: str) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValidationError(f"{name} must be a positive int")


def normalize_channel_options(
    channel: str, interface: str, bus_options: Mapping[str, BusOption] | None
) -> tuple[str, tuple[tuple[str, BusOption], ...]]:
    """Resolve the SLCAN port@baud spelling before keys, claims or driver I/O."""
    validate_channel(channel, interface)
    options = dict(freeze_bus_options(bus_options))
    if interface == "slcan":
        if "@" in channel:
            channel, baud = channel.rsplit("@", 1)
            try:
                serial_baud = int(baud)
            except ValueError as error:
                raise ValidationError("invalid SLCAN channel@baudrate") from error
            if "@" in channel:
                raise ValidationError("invalid SLCAN channel@baudrate")
            if "tty_baudrate" in options and options["tty_baudrate"] != serial_baud:
                raise ValidationError("conflicting SLCAN serial baudrates")
            options["tty_baudrate"] = serial_baud
        validate_channel(channel, interface)
        positive_int(options.setdefault("tty_baudrate", 115_200), "tty_baudrate")
    return channel, freeze_bus_options(options)


@dataclass
class _ChannelUse:
    settings: object
    owners: set[object] = field(default_factory=set)
    deferred: dict[object, _FailedBusCleanup] = field(default_factory=dict)

    @property
    def count(self) -> int:
        return len(self.owners)


_CHANNEL_LOCK = threading.Lock()
_CHANNELS: dict[tuple[str, str], _ChannelUse] = {}


class ChannelClaim:
    """Reject conflicting settings before opening a second handle.

    Identical handles remain allowed, as on SocketCAN; applications use the
    shared pool to reuse one receiver. This is not a cross-process lock.
    Release only after successful shutdown, including startup rollback.
    """

    def __init__(self, interface: str, channel: str, settings: object) -> None:
        channel = canonical_channel(interface, channel)
        self._key = (interface, channel)
        self._token = object()
        # Never perform driver I/O under the process-wide channel lock. A
        # concurrent opener can share the same idempotent cleanup owner.
        with _CHANNEL_LOCK:
            previous = _CHANNELS.get(self._key)
            pending = tuple(previous.deferred.values()) if previous else ()
        for owner in pending:
            owner.stop()
        with _CHANNEL_LOCK:
            current = _CHANNELS.get(self._key)
            if current is not None:
                if current.settings != settings:
                    raise TransportError(
                        f"{interface} channel {channel!r} is already open with "
                        "different settings; close its users before reconfiguring"
                    )
            else:
                current = _ChannelUse(settings)
                _CHANNELS[self._key] = current
            self.first_owner = not current.owners
            self._use = current
            current.owners.add(self._token)

    @property
    def _released(self) -> bool:
        return self._token not in self._use.owners

    def defer_cleanup(self, shutdown: Callable[[], None]) -> None:
        """Retain a failed probe until a later opener can finish shutdown."""
        with _CHANNEL_LOCK:
            if self._token in self._use.owners:
                self._use.deferred[self._token] = _FailedBusCleanup(shutdown, self)

    def release(self) -> None:
        with _CHANNEL_LOCK:
            # One owner-specific idempotent mutation replaces count/flag writes.
            # Retrying after an interrupt cannot consume another handle's claim.
            self._use.deferred.pop(self._token, None)
            self._use.owners.discard(self._token)
            if not self._use.owners and _CHANNELS.get(self._key) is self._use:
                _CHANNELS.pop(self._key, None)


def canonical_channel(interface: str, channel: str) -> str:
    if interface == "pcan":
        from . import _native

        return _native.pcan_channel_name(_native.pcan_channel_handle(channel.upper()))
    if interface == "slcan" and not channel.startswith("/"):
        return channel.upper()
    return channel


class _NativeBus:
    """Adapt direct I/O and probes to transport-cpp's buffered CAN dispatcher."""

    def __init__(
        self,
        *,
        channel,
        interface,
        bitrate,
        receive_own_messages,
        fd=False,
        data_bitrate=0,
        timing=None,
        **options,
    ):
        from . import _native

        if fd or timing is not None:
            from .canfd._native import driver_options

            options = driver_options(
                interface,
                options,
                () if timing is None else tuple(dict(timing).items()),
            )
        else:
            options = {k: str(v) for k, v in options.items()}
        self._raw = _native.RawCAN(
            interface,
            canonical_channel(interface, channel),
            bitrate,
            receive_own_messages,
            options,
            fd,
            data_bitrate if fd else 0,
        )

    def recv(self, timeout=0.01):
        import can

        packet = self._raw.read(math.ceil(timeout * 1000))
        if packet is None:
            return None
        identifier, extended, data, flags, _, rx, epoch = packet
        return can.Message(
            arbitration_id=identifier,
            is_extended_id=extended,
            data=data,
            timestamp=time.time() if epoch is None else epoch,
            is_rx=rx,
            is_fd=bool(flags & 4),
            bitrate_switch=bool(flags & 8),
        )

    def send(self, message, timeout=None):
        if message.is_remote_frame or message.is_error_frame:
            raise ValidationError("native CAN supports only data frames")
        flags = (4 if message.is_fd else 0) | (8 if message.bitrate_switch else 0)
        self._raw.write(
            message.arbitration_id,
            message.is_extended_id,
            bytes(message.data),
            flags,
            None if timeout is None else math.ceil(timeout * 1000),
        )

    def shutdown(self):
        self._raw.close()


def open_bus(*, channel: str, interface: str, **kwargs: Any):
    """Physical buses always use transport-cpp. Virtual is an in-process simulator."""
    if interface == "virtual":
        import can

        return can.Bus(
            channel=channel, interface="virtual", ignore_config=True, **kwargs
        )
    return _NativeBus(channel=channel, interface=interface, **kwargs)


def rollback_bus_open(error: BaseException, claim: ChannelClaim) -> None:
    """Retain partially constructed buses until their resources are released."""
    bus = getattr(error, "_failed_bus", None)
    owner = _FailedBusCleanup(bus.shutdown if bus is not None else None, claim)
    try:
        owner.stop()
    except BaseException as cleanup_error:
        _LOGGER.warning("python-can initialization cleanup failed: %s", cleanup_error)
        # The existing managed transport/pool retry this owner before reopening.
        setattr(error, "_failed_dispatcher", owner)
        if isinstance(error, Exception) and not isinstance(cleanup_error, Exception):
            setattr(cleanup_error, "_failed_dispatcher", owner)
            raise cleanup_error from error


class _FailedBusCleanup:
    """Cleanup-only dispatcher for a bus that failed before workers existed."""

    def __init__(
        self, shutdown: Callable[[], None] | None, claim: ChannelClaim
    ) -> None:
        self._shutdown = shutdown
        self._claim = claim
        self._lock = threading.Lock()
        self._closed = False

    def stop(self) -> None:
        with self._lock:
            if not self._closed:
                if self._shutdown is not None:
                    self._shutdown()
                self._closed = True
            self._claim.release()

    def unsubscribe(self, callback: object) -> None:
        # No worker or subscription was created during the failed open.
        pass
