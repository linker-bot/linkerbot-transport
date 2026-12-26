"""Explicit, frame-free MiniCANFD adapter enumeration.

The vendor Linux ABI reports devices, but does not expose their channel count.
Linux starts at channel 0 on every scanned device, falling back to channel 1
when channel 0 cannot be enumerated as FD, or uses an explicit layout. Windows
reports channel numbers directly. Neither path opens or initializes a
CAN bus.
"""

from __future__ import annotations

import os
import platform
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from linkerbot_transport.errors import TransportError, ValidationError


@dataclass(frozen=True)
class MiniCANFDChannel:
    """One FD-capable native channel accepted by ``CANFDTransport``.

    Windows ``device_index`` is the DLL's devNum; ``channel_index`` is zero.
    Linux keeps the device index and caller-confirmed channel index separate.
    ``library_path`` preserves the loaded library selection, including an
    environment-provided path, for later transport construction.
    """

    device_index: int
    channel_index: int
    library_path: str


@dataclass(frozen=True)
class MiniCANFDEnumerationFailure:
    """A backend or native-channel failure; indices are absent when unknown."""

    stage: Literal["library", "busy", "lifecycle", "scan", "layout", "type", "cleanup"]
    error: TransportError
    device_index: int | None = None
    channel_index: int | None = None


@dataclass(frozen=True)
class MiniCANFDEnumerationResult:
    """FD channels plus diagnostics; empty channels alone do not imply success."""

    channels: tuple[MiniCANFDChannel, ...] = ()
    failures: tuple[MiniCANFDEnumerationFailure, ...] = ()


def enumerate_minicanfd_channels(
    library_path: str | Path | None = None,
    *,
    linux_channels: Mapping[int, Sequence[int]] | None = None,
) -> MiniCANFDEnumerationResult:
    """Scan once without opening channels or sending CAN messages.

    On Linux, omitted ``linux_channels`` selects channel 0 on every scanned
    device; if channel 0 is not FD or its type query fails, check channel 1.
    Callers need not know the adapter count. An explicit mapping such
    as ``{0: (0, 1)}`` declares confirmed channels instead. Under that explicit
    policy, unspecified devices produce layout diagnostics and empty channel
    sequences intentionally skip a device. Type queries filter out classic CAN
    and LIN channels. Windows rejects ``linux_channels`` and checks each
    DLL-enumerated devNum instead.

    Invalid configuration raises ``ValidationError`` before loading a library.
    Library, driver and cleanup failures are retained in ``result.failures``;
    failure of one type query does not discard other identified channels.
    Close this process's connections to the same library before scanning:
    an active or pending-close channel produces a busy diagnostic. External
    processes are governed by the vendor driver, not this process-local guard.
    """
    platform_name = platform.system()
    if platform_name not in ("Linux", "Windows"):
        raise ValidationError("MiniCANFD enumeration supports Linux and Windows")
    windows = platform_name == "Windows"
    if windows and linux_channels is not None:
        raise ValidationError("linux_channels is only valid on Linux")
    layouts: dict[int, tuple[int, ...]] = _normalize_layouts(linux_channels)
    return _enumerate(library_path, None if linux_channels is None else layouts)


def _enumerate(library_path, linux_channels):
    from linkerbot_transport import _native

    selected = (
        None
        if library_path is None
        else os.path.abspath(os.path.expanduser(library_path))
    )
    try:
        channels, failures = _native.enumerate_minicanfd(selected, linux_channels)
    except TransportError as error:
        return MiniCANFDEnumerationResult(
            failures=(MiniCANFDEnumerationFailure("library", error),)
        )
    return MiniCANFDEnumerationResult(
        tuple(MiniCANFDChannel(*channel) for channel in channels),
        tuple(
            MiniCANFDEnumerationFailure(stage, TransportError(message), device, channel)
            for stage, code, message, device, channel, status in failures
        ),
    )


def _normalize_layouts(
    layouts: Mapping[int, Sequence[int]] | None,
) -> dict[int, tuple[int, ...]]:
    if layouts is None:
        return {}
    if not isinstance(layouts, Mapping):
        raise ValidationError(
            "linux_channels must map device indices to channel indices"
        )
    result = {}
    for device_index, channel_indices in layouts.items():
        _validate_index(device_index, "device_index")
        if not isinstance(channel_indices, Sequence) or isinstance(
            channel_indices, (str, bytes, bytearray)
        ):
            raise ValidationError("channel indices must be a sequence of integers")
        copied = tuple(channel_indices)
        for channel_index in copied:
            _validate_index(channel_index, "channel_index")
        result[device_index] = tuple(dict.fromkeys(copied))
    return result


def _validate_index(value: int, name: str) -> None:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not 0 <= value <= 0xFFFFFFFF
    ):
        raise ValidationError(f"{name} must be an unsigned 32-bit integer")
