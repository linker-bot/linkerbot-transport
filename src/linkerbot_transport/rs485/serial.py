"""Lazy native serial configuration. Constructors never open a port."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from ..errors import UnsupportedOperationError, ValidationError


def positive_seconds(value: object, name: str) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValidationError(f"{name} must be finite and positive")


@dataclass(frozen=True, slots=True)
class RS485Mode:
    """Optional native RTS direction control; omit for auto-direction adapters."""

    rts_level_for_tx: bool = True
    rts_level_for_rx: bool = False
    delay_before_tx: float = 0.0
    delay_before_rx: float = 0.0

    def __post_init__(self) -> None:
        if (
            type(self.rts_level_for_tx) is not bool
            or type(self.rts_level_for_rx) is not bool
        ):
            raise ValidationError("RTS levels must be bool")
        for value in (self.delay_before_tx, self.delay_before_rx):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                raise ValidationError("RS485 direction delays must be non-negative")


@dataclass(frozen=True, slots=True)
class SerialConfig:
    """Physical serial settings, independent of slave address and device model."""

    port: str
    baudrate: int = 115200
    parity: str = "N"
    stopbits: int = 1
    read_timeout_s: float = 0.005
    write_timeout_s: float = 0.2
    rs485_mode: RS485Mode | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.port, str) or not self.port.strip():
            raise ValidationError("port must be a non-empty str")
        if type(self.baudrate) is not int or self.baudrate <= 0:
            raise ValidationError("baudrate must be a positive int")
        if self.parity not in ("N", "E", "O"):
            raise ValidationError("parity must be N, E or O")
        if type(self.stopbits) is not int or self.stopbits not in (1, 2):
            raise ValidationError("stopbits must be 1 or 2")
        positive_seconds(self.read_timeout_s, "read_timeout_s")
        positive_seconds(self.write_timeout_s, "write_timeout_s")
        if self.rs485_mode is not None and not isinstance(self.rs485_mode, RS485Mode):
            raise ValidationError("rs485_mode must be RS485Mode or None")

    @property
    def port_identity(self) -> str:
        if os.name == "nt":
            port = self.port.upper().removeprefix("\\\\.\\")
            if re.fullmatch(r"COM[0-9]+", port):
                return port
        return os.path.normcase(os.path.realpath(self.port))


class SerialPort(Protocol):
    """Small serial I/O surface also implemented by offline test backends."""

    @property
    def in_waiting(self) -> int: ...

    def read(self, size: int = 1) -> bytes: ...

    def write(self, data: bytes) -> int: ...

    def reset_input_buffer(self) -> None: ...

    def close(self) -> None: ...


SerialFactory = Callable[[SerialConfig], SerialPort]


def open_serial(config: SerialConfig) -> SerialPort:
    """Open one exclusive C++ byte stream, with no Python serial fallback."""
    from .. import _native

    mode = config.rs485_mode
    if mode is not None:
        if mode.delay_before_tx or mode.delay_before_rx:
            raise UnsupportedOperationError(
                "Native RS485 direction delays are unsupported"
            )
        if mode.rts_level_for_rx == mode.rts_level_for_tx:
            raise UnsupportedOperationError("Native RS485 requires opposite RTS levels")
    if config.baudrate > 4_000_000 or "\x00" in config.port:
        raise ValidationError("invalid native serial port or baud rate")
    try:
        return _native.SerialPort(
            config.port_identity if os.name == "nt" else config.port,
            config.baudrate,
            config.parity,
            config.stopbits,
            config.read_timeout_s,
            config.write_timeout_s,
            None if mode is None else mode.rts_level_for_tx,
        )
    except ValueError as error:
        raise ValidationError(str(error), cause=error) from error
