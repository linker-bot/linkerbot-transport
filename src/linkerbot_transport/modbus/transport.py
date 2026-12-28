"""One response-gated RTU bus owner shared by all slave endpoints."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass

from .. import _native
from .._managed import ManagedMessageTransport
from .._native_tx import native_time
from .._worker import WorkerThread
from ..errors import TimeoutError, TransportError, ValidationError
from ..rs485.serial import SerialConfig, SerialFactory, open_serial, positive_seconds
from .codec import (
    ModbusRequest,
    ModbusResponse,
    encode_request,
)


@dataclass(frozen=True, slots=True)
class ModbusRTUTransportKey:
    """Physical bus identity; slave ID and model deliberately do not participate."""

    port: str
    serial: SerialConfig
    late_response_guard_s: float
    inter_frame_s: float
    factory_identity: int | None
    bus_acquire_timeout_s: float


class _RTUDispatcher:
    def __init__(
        self,
        config: SerialConfig,
        factory: SerialFactory,
        *,
        on_bus_error: Callable[[Exception], None],
        on_timeout: Callable[[Exception], None],
        bus_acquire_timeout_s: float,
        timing: _native.RTUTiming,
    ) -> None:
        self._config = config
        self._on_bus_error = on_bus_error
        self._on_timeout = on_timeout
        self._callbacks: set[Callable[[ModbusResponse], None]] = set()
        self._lock = threading.Lock()
        self._bus: _native.RTUDispatcher | None = None
        # The thread hosts the blocking C++ receive loop; Python is only
        # re-entered for complete responses, errors and explicitly injected I/O.
        self._thread = WorkerThread(
            target=self._serve,
            name=f"modbus-rtu:{config.port}",
            daemon=True,
            on_failure=on_bus_error,
        )
        try:
            self._port = factory(config)
        except BaseException as error:
            classified = (
                error
                if isinstance(error, TransportError)
                else TransportError(str(error), cause=error)
            )
            failed_port = getattr(error, "_failed_serial_port", None)
            if failed_port is not None:
                self._port = failed_port
                setattr(classified, "_failed_dispatcher", self)
            if classified is error:
                raise
            raise classified from error
        try:
            self._bus = _native.RTUDispatcher(
                self._port, timing, config.write_timeout_s, bus_acquire_timeout_s
            )
            self._thread.start()
        except BaseException as error:
            classified = (
                error
                if isinstance(error, TransportError)
                else TransportError(str(error), cause=error)
            )
            try:
                self.stop()
            except BaseException:
                # ManagedMessageTransport retains the dispatcher for an
                # explicit cleanup retry, preserving the startup exception.
                setattr(classified, "_failed_dispatcher", self)
            if classified is error:
                raise
            raise classified from error

    def subscribe(self, callback: Callable[[ModbusResponse], None]) -> None:
        with self._lock:
            self._callbacks.add(callback)

    def unsubscribe(self, callback: Callable[[ModbusResponse], None]) -> None:
        with self._lock:
            self._callbacks.discard(callback)

    def send_now(self, request: ModbusRequest) -> None:
        if not isinstance(request, ModbusRequest):
            raise ValidationError("message must be ModbusRequest")
        assert self._bus is not None
        try:
            self._bus.send(request, native_time(request._deadline_s))
        except _native.RTUAdmissionTimeout:
            # No transmission was attempted; this is not a link failure.
            raise
        except Exception as error:
            self._on_bus_error(error)
            raise

    def stop(self) -> None:
        if self._bus is not None:
            self._bus.stop()
        try:
            self._port.close()
        finally:
            if (
                self._thread.ident is not None
                and self._thread is not threading.current_thread()
            ):
                if not self._thread.wait_exited(
                    timeout=min(
                        threading.TIMEOUT_MAX, max(1.0, self._config.read_timeout_s * 2)
                    )
                ):
                    raise TransportError("RTU receive worker did not stop")

    def _serve(self) -> None:
        assert self._bus is not None
        try:
            self._bus.serve(self._publish)
        except Exception as error:
            self._on_bus_error(error)

    def _publish(self, request: ModbusRequest, decoded: tuple | None) -> None:
        if decoded is None:
            self._on_timeout(
                TimeoutError(f"Modbus slave {request.slave_id} response timed out")
            )
            return
        response = ModbusResponse(request, *decoded)
        with self._lock:
            callbacks = tuple(self._callbacks)
        for callback in callbacks:
            callback(response)


class ModbusRTUTransport(ManagedMessageTransport):
    """Lazy serial transport for generic Modbus register devices over RS485.

    Use one instance (or the same pool key) per physical bus. ``send`` receipts
    complete after estimated transmission (including configured RTS delays),
    or earlier on a valid reply. Device replies arrive separately through
    ``ModbusRouteKey(slave_id)`` subscriptions. The bus remains reserved until
    a reply or the request's timeout. No writes are retried automatically.

    Default framing is 115200 8N1 with auto-direction USB adapters. Native RTS
    control is optional in SerialConfig. Adapters that echo TX must have echo
    disabled: an FC06 echo is indistinguishable from its device acknowledgement.
    """

    def __init__(
        self,
        port: str | SerialConfig,
        *,
        baudrate: int = 115200,
        late_response_guard_s: float = 0.2,
        inter_frame_s: float | None = None,
        serial_factory: SerialFactory | None = None,
        bus_acquire_timeout_s: float = 1.0,
    ) -> None:
        config = (
            port if isinstance(port, SerialConfig) else SerialConfig(port, baudrate)
        )
        if isinstance(port, SerialConfig) and baudrate != 115200:
            raise ValidationError("set baudrate in SerialConfig when passing a config")
        positive_seconds(late_response_guard_s, "late_response_guard_s")
        positive_seconds(bus_acquire_timeout_s, "bus_acquire_timeout_s")
        if inter_frame_s is not None:
            positive_seconds(inter_frame_s, "inter_frame_s")
        if serial_factory is not None and not callable(serial_factory):
            raise ValidationError("serial_factory must be callable")
        self.serial_config = config
        try:
            timing = _native.RTUTiming(config, late_response_guard_s, inter_frame_s)
        except ValueError as error:
            raise ValidationError(str(error), cause=error) from error
        self._key = ModbusRTUTransportKey(
            config.port_identity,
            # Normalize aliases so /dev/serial/by-id and /dev/ttyUSBn can share.
            SerialConfig(
                config.port_identity,
                config.baudrate,
                config.parity,
                config.stopbits,
                config.read_timeout_s,
                config.write_timeout_s,
                config.rs485_mode,
            ),
            late_response_guard_s,
            timing.inter_frame_s,
            None if serial_factory is None else id(serial_factory),
            bus_acquire_timeout_s,
        )

        def on_timeout(error: Exception) -> None:
            self._record_error(error, faulted=False)

        def create(on_bus_error: Callable[[Exception], None]) -> _RTUDispatcher:
            return _RTUDispatcher(
                config,
                open_serial if serial_factory is None else serial_factory,
                on_bus_error=on_bus_error,
                on_timeout=on_timeout,
                bus_acquire_timeout_s=bus_acquire_timeout_s,
                timing=timing,
            )

        super().__init__(
            create,
            lambda response: response.route_key,
            data_size_of=lambda message: (
                len(encode_request(message))
                if isinstance(message, ModbusRequest)
                else len(message.frame)
            ),
        )

    @property
    def pool_key(self) -> ModbusRTUTransportKey:
        return self._key
