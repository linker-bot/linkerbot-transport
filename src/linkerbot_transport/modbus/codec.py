"""Model-independent Modbus RTU register requests and response framing."""

from __future__ import annotations

from dataclasses import dataclass, field

from .. import _native
from ..errors import DeviceFaultError, ValidationError
from ..rs485.serial import positive_seconds


def _integer(value: object, name: str, minimum: int, maximum: int) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValidationError(f"{name} must be an int within {minimum}..{maximum}")


@dataclass(frozen=True, slots=True)
class ModbusRouteKey:
    """One slave on a physical RTU bus, independent of model or hand side."""

    slave_id: int

    def __post_init__(self) -> None:
        _integer(self.slave_id, "slave_id", 1, 247)


@dataclass(frozen=True, slots=True)
class ModbusRequest:
    """One unicast register operation; addresses are zero-based wire addresses.

    Standard Modbus limits are enforced here. Device profiles may impose lower
    limits. No automatic retry is performed, including for writes that time out.
    """

    slave_id: int
    function: int
    address: int
    count: int = 1
    values: tuple[int, ...] = ()
    response_timeout_s: float = 0.2
    _deadline_s: float | None = field(
        default=None, kw_only=True, compare=False, repr=False
    )

    def __post_init__(self) -> None:
        _integer(self.slave_id, "slave_id", 1, 247)
        _integer(self.function, "function", 0, 255)
        _integer(self.address, "address", 0, 65535)
        _integer(self.count, "count", 1, 65535)
        if not isinstance(self.values, tuple):
            raise ValidationError("values must be a tuple")
        for value in self.values:
            _integer(value, "register value", 0, 65535)
        positive_seconds(self.response_timeout_s, "response_timeout_s")
        if self._deadline_s is not None:
            positive_seconds(self._deadline_s, "deadline")
        try:
            _native.modbus_validate(self)
        except ValueError as error:
            raise ValidationError(str(error), cause=error) from error

    @property
    def route_key(self) -> ModbusRouteKey:
        return ModbusRouteKey(self.slave_id)


class ModbusExceptionError(DeviceFaultError):
    """A CRC-valid exception response, retaining the numeric device code."""

    def __init__(self, slave_id: int, function: int, exception_code: int) -> None:
        self.slave_id = slave_id
        self.function = function
        self.exception_code = exception_code
        super().__init__(
            f"Modbus slave {slave_id}: function 0x{function:02X} "
            f"exception 0x{exception_code:02X}"
        )


@dataclass(frozen=True, slots=True)
class ModbusResponse:
    """A validated reply associated with the local request that owned the bus.

    The request association is local metadata, not an on-wire transaction ID.
    A write reply acknowledges registers; it never reports actual joint state.
    """

    request: ModbusRequest
    frame: bytes
    registers: tuple[int, ...] = ()
    exception_code: int | None = None

    @property
    def route_key(self) -> ModbusRouteKey:
        return self.request.route_key

    def raise_for_exception(self) -> None:
        if self.exception_code is not None:
            raise ModbusExceptionError(
                self.request.slave_id, self.request.function, self.exception_code
            )


def crc16(data: bytes) -> int:
    """Return CRC-16/MODBUS (initial 0xFFFF, reflected polynomial 0xA001)."""

    return _native.modbus_crc(data)


def encode_request(request: ModbusRequest) -> bytes:
    if not isinstance(request, ModbusRequest):
        raise ValidationError("message must be ModbusRequest")
    return _native.modbus_encode(request)


def decode_response(request: ModbusRequest, frame: bytes) -> ModbusResponse | None:
    """Return a matching CRC-valid reply, or None for corrupt/unrelated bytes."""

    decoded = _native.modbus_decode(request, frame)
    return None if decoded is None else ModbusResponse(request, *decoded)


class RTUResponseFramer:
    """Incrementally extract CRC-valid frames with the native RTU parser.

    Supply the current request to preserve incomplete matching responses:
    register data can itself contain CRC-valid frame-shaped byte sequences.
    """

    def __init__(self) -> None:
        self._framer = _native.RTUFramer()

    def feed(
        self, data: bytes, *, request: ModbusRequest | None = None
    ) -> tuple[bytes, ...]:
        return self._framer.feed(data, request)
