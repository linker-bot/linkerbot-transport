"""Compatibility import for the native MiniCANFD adapter.

All dynamic-library loading, ABI calls and ownership are handled in C++.
"""

from __future__ import annotations

import ctypes
from pathlib import Path

from linkerbot_transport.errors import (
    ClosedError,
    DeviceFaultError,
    QueueFullError,
    TransportError,
    ValidationError,
)

from ._native import decode, encode, open_args
from .types import CANFDConfigOptions, CANFDMessage

CANFD_DEFAULT_SEND_TIMEOUT_MS = 10
CANFD_DEFAULT_RECEIVE_TIMEOUT_MS = 10
CANFD_DEFAULT_MAX_RECEIVE_FRAMES = 64
CANFD_MAX_RECEIVE_FRAMES = 2500
CANFD_TRANSMIT_MAX_BATCH = 100


CANFD_TRANSMIT_FRAME_COUNT = 1
CANFD_EXTENDED_FRAME_FLAG = 1
CANFD_STANDARD_FRAME_FLAG = 0
CANFD_REMOTE_FRAME_DISABLED = 0
CANFD_STATUS_OK = 0
CANFD_SCAN_NO_DEVICE = 0
CANFD_FRAME_DATA_SIZE = 64
_DEV_INFO_FIELD_LENGTH = 32


class CanFDConfig(ctypes.Structure):
    """Vendor CANFD initialization structure."""

    _fields_ = [
        ("NomBaud", ctypes.c_uint),
        ("DatBaud", ctypes.c_uint),
        ("NomPre", ctypes.c_ushort),
        ("NomTseg1", ctypes.c_ubyte),
        ("NomTseg2", ctypes.c_ubyte),
        ("NomSJW", ctypes.c_ubyte),
        ("DatPre", ctypes.c_ubyte),
        ("DatTseg1", ctypes.c_ubyte),
        ("DatTseg2", ctypes.c_ubyte),
        ("DatSJW", ctypes.c_ubyte),
        ("Config", ctypes.c_ubyte),
        ("Model", ctypes.c_ubyte),
        ("Cantype", ctypes.c_ubyte),
    ]


class CanFDMsg(ctypes.Structure):
    """Vendor CANFD frame structure."""

    _fields_ = [
        ("ID", ctypes.c_uint),
        ("TimeStamp", ctypes.c_uint),
        ("FrameType", ctypes.c_ubyte),
        ("DLC", ctypes.c_ubyte),
        ("ExternFlag", ctypes.c_ubyte),
        ("RemoteFlag", ctypes.c_ubyte),
        ("BusSatus", ctypes.c_ubyte),
        ("ErrSatus", ctypes.c_ubyte),
        ("TECounter", ctypes.c_ubyte),
        ("RECounter", ctypes.c_ubyte),
        ("Data", ctypes.c_ubyte * 64),
    ]


class DevInfo(ctypes.Structure):
    """USB-CANFD adapter information returned by the vendor library."""

    _fields_ = [
        ("HW_Type", ctypes.c_char * _DEV_INFO_FIELD_LENGTH),
        ("HW_Ser", ctypes.c_char * _DEV_INFO_FIELD_LENGTH),
        ("HW_Ver", ctypes.c_char * _DEV_INFO_FIELD_LENGTH),
        ("FW_Ver", ctypes.c_char * _DEV_INFO_FIELD_LENGTH),
        ("MF_Date", ctypes.c_char * _DEV_INFO_FIELD_LENGTH),
    ]


def _decode_c_string(value: bytes) -> str:
    return bytes(value).split(b"\x00", 1)[0].decode(errors="replace")


def _vendor_call(method, *args, **kwargs):
    """Preserve the direct interface's TransportError contract for I/O failures."""
    try:
        return method(*args, **kwargs)
    except (ClosedError, DeviceFaultError, QueueFullError) as error:
        raise TransportError(str(error), cause=error) from error


class CANFDInterface:
    """Direct, synchronous access to one C++ MiniCANFD dispatcher."""

    def __init__(
        self,
        device_index: int = 0,
        channel_index: int = 0,
        library_path: str | Path | None = None,
        config: CANFDConfigOptions | None = None,
    ) -> None:
        from linkerbot_transport import _native

        from .transport import _vendor_key

        self._key = _vendor_key(device_index, channel_index, library_path, config)
        self._raw = _native.RawCAN(*open_args(self._key))

    @property
    def device_index(self) -> int:
        return self._key.device_index

    @property
    def channel_index(self) -> int:
        return self._key.channel_index

    @property
    def config(self) -> CANFDConfigOptions:
        return self._key.config

    def send(self, message: CANFDMessage, timeout_ms: int = 10) -> None:
        if timeout_ms < 0:
            raise ValidationError("timeout_ms must be non-negative")
        _vendor_call(
            self._raw.write, *encode(message, self._key), timeout_ms=timeout_ms
        )

    def send_batch(self, messages: list[CANFDMessage], timeout_ms: int = 10) -> None:
        if timeout_ms < 0:
            raise ValidationError("timeout_ms must be non-negative")
        if len(messages) > CANFD_TRANSMIT_MAX_BATCH:
            raise ValidationError(
                f"send_batch supports at most {CANFD_TRANSMIT_MAX_BATCH} frames"
            )
        if messages:
            batch = [encode(message, self._key) for message in messages]
            _vendor_call(self._raw.write_batch, batch, timeout_ms=timeout_ms)

    def receive(self, max_frames: int = 64, timeout_ms: int = 10) -> list[CANFDMessage]:
        if (
            type(max_frames) is not int
            or not 1 <= max_frames <= CANFD_MAX_RECEIVE_FRAMES
        ):
            raise ValidationError(
                f"max_frames must be between 1 and {CANFD_MAX_RECEIVE_FRAMES}"
            )
        if timeout_ms < 0:
            raise ValidationError("timeout_ms must be non-negative")
        packets = _vendor_call(self._raw.receive, max_frames, timeout_ms)
        return [decode(*item) for item in packets]

    def read_dev_info(self) -> dict[str, str]:
        return {
            name: _decode_c_string(value)
            for name, value in _vendor_call(self._raw.read_dev_info).items()
        }

    def close(self) -> None:
        _vendor_call(self._raw.close)

    def __enter__(self) -> CANFDInterface:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
