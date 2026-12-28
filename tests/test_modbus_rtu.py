"""Offline RTU framing, whole-bus exclusion, lifecycle and late-reply tests."""

from __future__ import annotations

import os
import sys
import threading
import time

import pytest

from linkerbot_transport import SendOutcome, TransportState, _native
from linkerbot_transport.errors import (
    ClosedError,
    DeviceNotReadyError,
    TimeoutError,
    TransportError,
    UnsupportedOperationError,
    ValidationError,
)
from linkerbot_transport.modbus import (
    ModbusExceptionError,
    ModbusRequest,
    ModbusRouteKey,
    ModbusRTUTransport,
    RTUResponseFramer,
    crc16,
    decode_response,
    encode_request,
)
from linkerbot_transport.rs485 import RS485Mode, SerialConfig, open_serial


def frame(payload: bytes) -> bytes:
    return payload + crc16(payload).to_bytes(2, "little")


class SerialStub:
    def __init__(self, config: SerialConfig) -> None:
        self.config = config
        self.written: list[bytes] = []
        self.buffer = bytearray()
        self.lock = threading.Lock()
        self.closed = False
        self.write_error: Exception | None = None

    @property
    def in_waiting(self) -> int:
        with self.lock:
            return len(self.buffer)

    def read(self, size: int = 1) -> bytes:
        with self.lock:
            data = bytes(self.buffer[:size])
            del self.buffer[:size]
            return data

    def write(self, data: bytes) -> int:
        if self.write_error:
            raise self.write_error
        with self.lock:
            self.written.append(data)
        return len(data)

    def inject(self, data: bytes) -> None:
        with self.lock:
            self.buffer.extend(data)

    def reset_input_buffer(self) -> None:
        with self.lock:
            self.buffer.clear()

    def close(self) -> None:
        self.closed = True


def wait_until(predicate, timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.001)


@pytest.mark.parametrize(
    ("operation", "expected"),
    [
        (ModbusRequest(1, 3, 0, 2), "01 03 00 00 00 02 C4 0B"),
        (ModbusRequest(1, 4, 200, 4), "01 04 00 C8 00 04 70 37"),
        (ModbusRequest(1, 6, 16, values=(100,)), "01 06 00 10 00 64 89 E4"),
        (
            ModbusRequest(1, 16, 0, 2, (100, 200)),
            "01 10 00 00 00 02 04 00 64 00 C8 B3 E6",
        ),
    ],
)
def test_standard_wire_vectors_and_corrected_manual_examples(
    operation, expected
) -> None:
    assert encode_request(operation) == bytes.fromhex(expected)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"slave_id": 0},
        {"slave_id": 248},
        {"slave_id": True},
        {"function": 5},
        {"count": 126},
        {"address": 65535, "count": 2},
        {"function": 6, "values": ()},
        {"function": 16, "count": 124, "values": (0,) * 124},
        {"response_timeout_s": float("nan")},
        {"response_timeout_s": False},
    ],
)
def test_invalid_requests_do_not_reach_the_bus(kwargs) -> None:
    options = dict(slave_id=1, function=3, address=0)
    options.update(kwargs)
    with pytest.raises(ValidationError):
        ModbusRequest(**options)


@pytest.mark.parametrize("use_request", [True, False])
def test_fragmented_coalesced_noise_and_crc_corruption(use_request) -> None:
    response = bytes.fromhex("01 03 04 00 64 00 C8 BA 7A")
    exception = bytes.fromhex("01 83 02 C0 F1")
    framer = RTUResponseFramer()
    request = ModbusRequest(1, 3, 0, 2) if use_request else None
    # An incomplete-looking noisy prefix must not hide a later valid frame.
    assert framer.feed(b"\x01\x03\xfa" + response[:3], request=request) == ()
    assert framer.feed(
        response[3:] + response[:-1] + b"\x00" + exception, request=request
    ) == (
        response,
        exception,
    )
    assert framer.feed(b"\xff" * 10000, request=request) == ()
    assert framer.feed(response, request=request) == (response,)


def test_rtu_worker_interrupt_faults_transport_before_another_send(monkeypatch):
    port = SerialStub(SerialConfig("fake-rtu"))
    transport = ModbusRTUTransport("fake-rtu", serial_factory=lambda _: port)
    escaped = []
    monkeypatch.setattr(
        threading, "excepthook", lambda args: escaped.append(args.exc_value)
    )
    abort = SystemExit("notifier exited")

    def interrupt():
        raise abort

    transport.open()
    try:
        worker = transport._dispatcher._thread
        route = transport.subscribe_route(ModbusRouteKey(1), on_available=interrupt)
        request = ModbusRequest(1, 4, 0)
        transport.send(request).result(timeout=1)
        port.inject(frame(bytes.fromhex("01 04 02 00 7B")))
        assert worker.wait_exited(1)
        assert escaped == [abort]
        assert transport.get_health().state is TransportState.FAULTED
        assert not route.get_health().active
        with pytest.raises(DeviceNotReadyError):
            transport.send(request).result(timeout=1)
        assert len(port.written) == 1
    finally:
        transport.close()


def test_response_checks_length_echo_slave_and_exceptions() -> None:
    request = ModbusRequest(1, 4, 200, 2)
    assert decode_response(request, frame(b"\x02\x04\x04\x00\x01\x00\x02")) is None
    assert decode_response(request, frame(b"\x01\x04\x02\x00\x01")) is None
    response = decode_response(request, frame(b"\x01\x84\x02"))
    assert response is not None
    with pytest.raises(ModbusExceptionError) as caught:
        response.raise_for_exception()
    assert caught.value.exception_code == 2
    write = ModbusRequest(1, 16, 0, 2, (100, 200))
    assert decode_response(write, frame(bytes.fromhex("01 10 00 00 00 01"))) is None


def test_constructor_is_lazy_and_serial_settings_are_in_pool_key() -> None:
    created = []

    def factory(config):
        port = SerialStub(config)
        created.append(port)
        return port

    first = ModbusRTUTransport("missing", serial_factory=factory)
    same = ModbusRTUTransport("missing", serial_factory=factory)
    other = ModbusRTUTransport("missing", baudrate=230400, serial_factory=factory)
    assert created == []
    assert first.pool_key == same.pool_key
    assert first.pool_key != other.pool_key
    first.open()
    first.open()
    first.close()
    first.close()
    first.open()
    first.close()
    assert len(created) == 2
    assert all(port.closed for port in created)


def test_receipt_is_physical_send_and_entire_bus_waits_for_response() -> None:
    port = SerialStub(SerialConfig("test"))
    transport = ModbusRTUTransport("test", serial_factory=lambda _: port)
    transport.open()
    route = transport.subscribe_route(ModbusRouteKey(1))
    second_done = threading.Event()
    errors = []

    def second_send():
        try:
            transport.send(ModbusRequest(2, 4, 0)).result()
        except Exception as error:
            errors.append(error)
        finally:
            second_done.set()

    thread = threading.Thread(target=second_send)
    try:
        receipt = transport.send(ModbusRequest(1, 4, 0))
        assert receipt.result().outcome is SendOutcome.DISPATCHED
        with pytest.raises(TimeoutError):
            route.receive(timeout_s=0)
        thread.start()
        assert not second_done.wait(0.02)
        assert len(port.written) == 1
        port.inject(frame(bytes.fromhex("01 04 02 00 7B")))
        reply = route.receive(timeout_s=1)
        assert reply.message.registers == (123,)
        assert second_done.wait(1)
        assert len(port.written) == 2
        assert errors == []
        health = transport.get_health()
        assert health.tx_frames == 2
        assert health.rx_frames == 1
        assert health.tx_bytes == 16
        assert health.rx_bytes == 7
    finally:
        transport.close()
        if thread.ident is not None:
            thread.join(1)
    assert not thread.is_alive()


def test_late_reply_is_discarded_before_next_request() -> None:
    port = SerialStub(SerialConfig("test"))
    transport = ModbusRTUTransport(
        "test", serial_factory=lambda _: port, late_response_guard_s=0.08
    )
    transport.open()
    route = transport.subscribe_route(ModbusRouteKey(1))
    try:
        transport.send(ModbusRequest(1, 4, 0, response_timeout_s=0.02)).result()
        wait_until(lambda: transport.get_health().last_error_code is not None)
        # Old response arrives during the bus-wide drain and restarts it.
        port.inject(frame(bytes.fromhex("01 04 02 00 0A")))
        wait_until(lambda: port.in_waiting == 0)
        request = ModbusRequest(1, 4, 1)
        transport.send(request).result()
        with pytest.raises(TimeoutError):
            route.receive(timeout_s=0)
        port.inject(frame(bytes.fromhex("01 04 02 00 14")))
        reply = route.receive(timeout_s=1)
        assert reply.message.request is request
        assert reply.message.registers == (20,)
    finally:
        transport.close()


def test_close_wakes_blocked_sender_and_write_failure_faults_connection() -> None:
    port = SerialStub(SerialConfig("test"))
    transport = ModbusRTUTransport("test", serial_factory=lambda _: port)
    transport.open()
    transport.send(ModbusRequest(1, 4, 0, response_timeout_s=10)).result()
    errors = []

    def blocked_send():
        try:
            transport.send(ModbusRequest(2, 4, 0)).result()
        except Exception as error:
            errors.append(error)

    thread = threading.Thread(target=blocked_send)
    thread.start()
    transport.close()
    thread.join(1)
    assert not thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], ClosedError)
    assert transport.get_health().state is TransportState.CLOSED

    broken = SerialStub(SerialConfig("broken"))
    broken.write_error = OSError("device removed")
    transport = ModbusRTUTransport("broken", serial_factory=lambda _: broken)
    transport.open()
    try:
        with pytest.raises(TransportError, match="device removed"):
            transport.send(ModbusRequest(1, 4, 0)).result()
        assert transport.get_health().state is TransportState.FAULTED
    finally:
        transport.close()


def test_bus_acquisition_timeout_also_bounds_waiting_for_an_inflight_write() -> None:
    port = SerialStub(SerialConfig("blocked-write"))
    write_started = threading.Event()
    release_write = threading.Event()
    second_done = threading.Event()
    outcomes = []
    original_write = port.write

    def blocked_write(data: bytes) -> int:
        write_started.set()
        assert release_write.wait(1)
        return original_write(data)

    port.write = blocked_write
    transport = ModbusRTUTransport(
        "blocked-write",
        serial_factory=lambda _: port,
        late_response_guard_s=0.005,
        # Allow the first sender to clear the startup drain on Windows while
        # keeping the competing sender within the 200 ms test bound.
        bus_acquire_timeout_s=0.1,
    )
    transport.open()

    def first_send() -> None:
        outcomes.append(transport.send(ModbusRequest(1, 4, 0)))

    def second_send() -> None:
        try:
            transport.send(ModbusRequest(2, 4, 0)).result()
        except TimeoutError:
            second_done.set()

    first = threading.Thread(target=first_send)
    second = threading.Thread(target=second_send)
    try:
        first.start()
        assert write_started.wait(1)
        second.start()
        # The second admission must time out while the first writer still
        # owns the lock, without waiting for that physical write to return.
        assert second_done.wait(0.2)
        assert not release_write.is_set()
    finally:
        release_write.set()
        first.join(timeout=1)
        if second.ident is not None:
            second.join(timeout=1)
        transport.close()
    assert not first.is_alive() and not second.is_alive()
    assert outcomes[0].result().outcome is SendOutcome.DISPATCHED
    assert len(port.written) == 1 and port.closed


def test_large_finite_acquisition_timeout_does_not_overflow_thread_waits() -> None:
    port = SerialStub(SerialConfig("large-timeout"))
    transport = ModbusRTUTransport(
        "large-timeout",
        serial_factory=lambda _: port,
        late_response_guard_s=0.005,
        bus_acquire_timeout_s=1e100,
    )
    transport.open()
    try:
        receipt = transport.send(ModbusRequest(1, 4, 0))
        assert receipt.result().outcome is SendOutcome.DISPATCHED
        assert len(port.written) == 1
    finally:
        transport.close()
    assert port.closed


def test_failed_open_can_be_closed_and_retried() -> None:
    def missing(config):
        raise OSError("missing serial port")

    transport = ModbusRTUTransport("missing", serial_factory=missing)
    with pytest.raises(TransportError, match="missing serial port"):
        transport.open()
    transport.close()
    assert transport.get_health().state is TransportState.CLOSED


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux native serial PTYs")
def test_raw_serial_concurrent_writers_share_each_calls_timeout_budget():
    import pty
    import select
    from concurrent.futures import ThreadPoolExecutor

    master, slave = pty.openpty()
    budget = 0.25
    port = open_serial(SerialConfig(os.ttyname(slave), write_timeout_s=budget))

    def write():
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            port.write(bytes(65536))
        return time.monotonic() - start

    try:
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(write)
            # A readable master proves the first writer entered the driver.
            # Leave it unread to keep the write blocked until its deadline.
            assert select.select([master], [], [], 1)[0]
            second = pool.submit(write)
            assert first.result(timeout=2) < budget * 1.6
            assert second.result(timeout=2) < budget * 1.6
    finally:
        port.close()
        os.close(master)
        os.close(slave)


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux native serial PTYs")
def test_native_backend_exchanges_rtu_frames_over_a_pseudo_terminal() -> None:
    import pty
    import select

    master, slave = pty.openpty()
    port = os.ttyname(slave)
    transport = ModbusRTUTransport(port)
    try:
        transport.open()
        route = transport.subscribe_route(ModbusRouteKey(1))
        request = ModbusRequest(1, 4, 0, 2)
        transport.send(request).result(timeout=1)
        received = bytearray()
        while len(received) < 8:
            readable, _, _ = select.select([master], [], [], 1)
            assert readable, "no request reached the real serial backend"
            received.extend(os.read(master, 8 - len(received)))
        assert received == encode_request(request)
        os.write(master, frame(bytes.fromhex("01 04 04 00 0A 00 14")))
        response = route.receive(timeout_s=1).message
        assert response.request is request
        assert response.registers == (10, 20)
    finally:
        transport.close()
        os.close(master)
        os.close(slave)
    assert not any(t.name == f"modbus-rtu:{port}" for t in threading.enumerate())


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux native serial PTYs")
def test_native_receiver_completes_before_python_waits_for_the_reply() -> None:
    import pty

    master, slave = pty.openpty()
    transport = ModbusRTUTransport(os.ttyname(slave))
    try:
        transport.open()
        route = transport.subscribe_route(ModbusRouteKey(1))
        request = ModbusRequest(1, 4, 0, 2, response_timeout_s=0.1)
        reply = frame(bytes.fromhex("01 04 04 00 0A 00 14"))
        old_interval = sys.getswitchinterval()
        try:
            # Hold the GIL past the wire deadline. C++ must capture the reply
            # independently of Python route publication and receipt handling.
            sys.setswitchinterval(1.0)
            assert transport.send(request).result().outcome is SendOutcome.DISPATCHED
            os.write(master, reply)
            end = time.monotonic() + 0.15
            while time.monotonic() < end:
                pass
            response = route.receive(timeout_s=1).message
            assert response.request is request
            assert response.frame == reply
            assert response.registers == (10, 20)
            assert response.exception_code is None
        finally:
            sys.setswitchinterval(old_interval)
    finally:
        transport.close()
        os.close(master)
        os.close(slave)


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux native serial PTYs")
def test_serial_releases_exclusive_port_after_kernel_rts_setup_failure() -> None:
    import pty
    import select

    master, slave = pty.openpty()
    name = os.ttyname(slave)
    try:
        with pytest.raises(TransportError, match="kernel RS485"):
            open_serial(SerialConfig(name, rs485_mode=RS485Mode()))
        port = open_serial(SerialConfig(name))
        try:
            assert isinstance(port, _native.SerialPort)
            os.write(master, b"abc")
            wait_until(lambda: port.in_waiting == 3)
            assert port.read(2) == b"ab"
            assert port.in_waiting == 1
            port.reset_input_buffer()
            assert not port.in_waiting
            assert port.write(b"xyz") == 3
            assert select.select([master], [], [], 1)[0]
            assert os.read(master, 3) == b"xyz"
        finally:
            port.close()
    finally:
        os.close(master)
        os.close(slave)


@pytest.mark.parametrize(
    "mode",
    [
        RS485Mode(delay_before_tx=0.01),
        RS485Mode(delay_before_rx=0.01),
        RS485Mode(rts_level_for_tx=False, rts_level_for_rx=False),
    ],
)
def test_native_serial_rejects_unsupported_rts_before_open(mode) -> None:
    with pytest.raises(UnsupportedOperationError):
        open_serial(SerialConfig("unused", rs485_mode=mode))


def test_native_serial_preserves_line_settings_and_driver_error(monkeypatch) -> None:
    opened = []

    def open_port(*args):
        opened.append(args)
        raise _native.SerialError("missing adapter")

    monkeypatch.setattr(_native, "SerialPort", open_port)
    mode = RS485Mode(rts_level_for_tx=False, rts_level_for_rx=True)
    config = SerialConfig("COM7", 230400, "O", 2, 0.1, 0.3, mode)
    with pytest.raises(TransportError, match="missing adapter"):
        open_serial(config)
    assert opened == [("COM7", 230400, "O", 2, 0.1, 0.3, False)]


def test_native_receiver_discards_unrelated_data_and_reports_exception() -> None:
    port = SerialStub(SerialConfig("injected"))
    pending = ModbusRequest(1, 3, 0, 1, response_timeout_s=0.05)
    transport = ModbusRTUTransport(
        port.config, serial_factory=lambda _: port, late_response_guard_s=0.005
    )
    exception = frame(bytes.fromhex("01 83 02"))
    try:
        transport.open()
        route = transport.subscribe_route(pending.route_key)
        transport.send(pending).result()
        port.inject(frame(bytes.fromhex("02 03 02 00 01")) + b"noise" + exception)
        response = route.receive(timeout_s=1).message
        assert response.request is pending
        assert response.frame == exception
        assert response.registers == ()
        assert response.exception_code == 2
        transport.send(pending).result()
        wait_until(lambda: transport.get_health().last_error_code is not None)
        with pytest.raises(TimeoutError):
            route.receive(timeout_s=0)
    finally:
        transport.close()


@pytest.mark.parametrize("transaction_deadline", [False, True])
def test_injected_reset_can_exhaust_budget_before_write(transaction_deadline):
    config = SerialConfig(
        "slow-reset", write_timeout_s=1 if transaction_deadline else 0.05
    )
    port = SerialStub(config)
    transport = ModbusRTUTransport(
        config, serial_factory=lambda _: port, late_response_guard_s=0.005
    )
    reset_started = threading.Event()

    def slow_reset():
        reset_started.set()
        time.sleep(0.1)

    transport.open()
    try:
        port.reset_input_buffer = slow_reset
        request = ModbusRequest(
            1,
            6,
            1,
            values=(7,),
            _deadline_s=time.monotonic() + 0.05 if transaction_deadline else None,
        )
        with pytest.raises(_native.RTUAdmissionTimeout):
            transport.send(request).result()
        assert reset_started.is_set()
        assert not port.written
        assert transport.get_health().state is TransportState.OPEN
        # No uncertain write, so the same connection must remain usable.
        del port.reset_input_buffer
        transport.send(ModbusRequest(1, 4, 0)).result()
        assert len(port.written) == 1
    finally:
        transport.close()


def test_close_during_injected_reset_cancels_before_write():
    port = SerialStub(SerialConfig("cancel-reset"))
    transport = ModbusRTUTransport(
        port.config, serial_factory=lambda _: port, late_response_guard_s=0.005
    )
    entered, release = threading.Event(), threading.Event()
    receipts = []

    def blocked_reset():
        entered.set()
        assert release.wait(2)

    port.reset_input_buffer = blocked_reset
    transport.open()
    sender = threading.Thread(
        target=lambda: receipts.append(
            transport.send(ModbusRequest(1, 6, 1, values=(7,)))
        )
    )
    sender.start()
    try:
        assert entered.wait(1)
        transport.close()
    finally:
        release.set()
        sender.join(1)
        transport.close()
    assert not sender.is_alive() and not port.written
    with pytest.raises(ClosedError):
        receipts[0].result(timeout=1)


def test_reset_input_failure_faults_the_connection_and_closes_cleanly() -> None:
    class RemovedPort(SerialStub):
        def reset_input_buffer(self):
            raise OSError("serial adapter removed")

    port = RemovedPort(SerialConfig("removed"))
    transport = ModbusRTUTransport("removed", serial_factory=lambda _: port)
    transport.open()
    try:
        with pytest.raises(TransportError, match="adapter removed"):
            transport.send(ModbusRequest(1, 4, 0)).result()
        assert transport.get_health().state is TransportState.FAULTED
    finally:
        transport.close()
    assert port.closed


def test_large_serial_read_timeout_does_not_delay_buffered_responses() -> None:
    polled_empty = threading.Event()

    class ObservedPort(SerialStub):
        @property
        def in_waiting(self):
            waiting = super().in_waiting
            if self.written and not waiting:
                polled_empty.set()
            return waiting

    config = SerialConfig("slow-read", read_timeout_s=0.5)
    port = ObservedPort(config)
    transport = ModbusRTUTransport(config, serial_factory=lambda _: port)
    try:
        transport.open()
        route = transport.subscribe_route(ModbusRouteKey(1))
        request = ModbusRequest(1, 4, 0, response_timeout_s=0.08)
        transport.send(request).result()
        assert polled_empty.wait(1)
        port.inject(frame(bytes.fromhex("01 04 02 00 7B")))
        assert route.receive(timeout_s=1).message.registers == (123,)
    finally:
        transport.close()


@pytest.mark.parametrize("recover", [True, False])
def test_reopening_preserves_the_unfinished_response_window_and_quarantine(
    recover,
) -> None:
    ports = []

    def factory(config):
        port = SerialStub(config)
        ports.append(port)
        return port

    transport = ModbusRTUTransport(
        "reopening", serial_factory=factory, late_response_guard_s=0.04
    )
    errors = []
    sent = threading.Event()
    new_request = ModbusRequest(1, 4, 1)

    def send_new():
        try:
            transport.send(new_request).result()
        except Exception as error:
            errors.append(error)
        finally:
            sent.set()

    thread = threading.Thread(target=send_new)
    try:
        transport.open()
        transport.send(ModbusRequest(1, 4, 0, response_timeout_s=0.15)).result()
        if recover:
            transport.recover()
        else:
            transport.close()
            transport.open()
        route = transport.subscribe_route(ModbusRouteKey(1))
        thread.start()
        assert not sent.wait(0.02)
        # This reply has the same slave/function/count as the new request;
        # RTU read replies omit the register address, so it must be drained.
        ports[-1].inject(frame(bytes.fromhex("01 04 02 00 0A")))
        wait_until(lambda: ports[-1].in_waiting == 0)
        assert not sent.wait(0.05)
        assert sent.wait(1)
        assert errors == []
        with pytest.raises(TimeoutError):
            route.receive(timeout_s=0)
        ports[-1].inject(frame(bytes.fromhex("01 04 02 00 14")))
        response = route.receive(timeout_s=1).message
        assert response.request is new_request
        assert response.registers == (20,)
    finally:
        transport.close()
        if thread.ident is not None:
            thread.join(1)
    assert not thread.is_alive()
    assert all(port.closed for port in ports)


def test_failed_worker_start_keeps_port_owned_when_rollback_also_fails(
    monkeypatch,
) -> None:
    class RetryClosePort(SerialStub):
        close_calls = 0

        def close(self):
            self.close_calls += 1
            if self.close_calls <= 2:
                raise OSError("close temporarily failed")
            super().close()

    def fail_start(thread):
        raise RuntimeError("worker startup failed")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    port = RetryClosePort(SerialConfig("rollback"))
    transport = ModbusRTUTransport("rollback", serial_factory=lambda _: port)
    with pytest.raises(TransportError, match="worker startup failed"):
        transport.open()
    with pytest.raises(DeviceNotReadyError, match="failed dispatcher"):
        transport.open()
    transport.close()
    assert port.closed


def test_serial_setup_failure_keeps_port_owned_when_rollback_also_fails() -> None:
    class RetryClosePort(SerialStub):
        close_calls = 0

        def close(self):
            self.close_calls += 1
            if self.close_calls <= 2:
                raise OSError("close temporarily failed")
            super().close()

    config = SerialConfig("setup-rollback", rs485_mode=RS485Mode())
    port = RetryClosePort(config)

    def failed_setup(config):
        error = ValueError("driver rejected native RTS")
        try:
            port.close()
        except OSError:
            setattr(error, "_failed_serial_port", port)
        raise error

    transport = ModbusRTUTransport(config, serial_factory=failed_setup)
    with pytest.raises(TransportError, match="driver rejected native RTS"):
        transport.open()
    with pytest.raises(DeviceNotReadyError, match="failed dispatcher"):
        transport.open()
    transport.close()
    assert port.closed


def test_route_callback_can_close_the_receive_connection() -> None:
    port = SerialStub(SerialConfig("callback-close"))
    transport = ModbusRTUTransport("callback-close", serial_factory=lambda _: port)
    closed = threading.Event()

    def close_on_receive():
        transport.close()
        closed.set()

    try:
        transport.open()
        transport.subscribe_route(ModbusRouteKey(1), on_available=close_on_receive)
        transport.send(ModbusRequest(1, 4, 0)).result()
        port.inject(frame(bytes.fromhex("01 04 02 00 7B")))
        assert closed.wait(1)
        wait_until(
            lambda: (
                not any(
                    t.name == "modbus-rtu:callback-close" for t in threading.enumerate()
                )
            )
        )
        assert port.closed
        assert transport.get_health().state is TransportState.CLOSED
    finally:
        transport.close()


@pytest.mark.parametrize("function", [3, 4])
@pytest.mark.parametrize("embedded_exception", [True, False])
def test_fragmented_read_keeps_crc_valid_frame_bytes_inside_register_data(
    function, embedded_exception
) -> None:
    port = SerialStub(SerialConfig("embedded-frame"))
    transport = ModbusRTUTransport("embedded-frame", serial_factory=lambda _: port)
    embedded = (
        frame(bytes((1, function | 0x80, 2)))
        if embedded_exception
        else frame(bytes.fromhex("02 04 02 AB CD"))
    )
    data = b"\x11\x22" + embedded + b"\x55" * (14 - len(embedded))
    response = frame(bytes((1, function, len(data))) + data)
    split = 5 + len(embedded)
    try:
        transport.open()
        route = transport.subscribe_route(ModbusRouteKey(1))
        transport.send(ModbusRequest(1, function, 0, 8)).result()
        port.inject(response[:split])
        wait_until(lambda: port.in_waiting == 0)
        with pytest.raises(TimeoutError):
            route.receive(timeout_s=0.02)
        port.inject(response[split:])
        reply = route.receive(timeout_s=1).message
        assert reply.exception_code is None
        assert reply.registers == tuple(
            int.from_bytes(data[i : i + 2], "big") for i in range(0, len(data), 2)
        )
    finally:
        transport.close()


@pytest.mark.parametrize(
    "mode", [None, RS485Mode(delay_before_tx=0.04, delay_before_rx=0.04)]
)
def test_receipt_and_response_deadline_include_wire_time_and_direction_delays(
    mode,
) -> None:
    config = SerialConfig("transmission-window", baudrate=9600, rs485_mode=mode)
    request = ModbusRequest(1, 16, 0, 30, (100,) * 30, response_timeout_s=0.06)
    response = frame(bytes.fromhex("01 10 00 00 00 1E"))
    submission_time = len(encode_request(request)) * 10 / config.baudrate
    if mode is not None:
        submission_time += mode.delay_before_tx + mode.delay_before_rx

    class TimedPort(SerialStub):
        wrote_at = 0.0

        def write(self, data):
            written = super().write(data)
            self.wrote_at = time.perf_counter()
            timer = threading.Timer(submission_time + 0.02, self.inject, (response,))
            timers.append(timer)
            timer.start()
            return written

    timers = []
    port = TimedPort(config)
    transport = ModbusRTUTransport(config, serial_factory=lambda _: port)
    # Stamp both ends with the same high-resolution clock. On Windows 3.10
    # monotonic() can round a 71.875 ms wire interval down to 62.5 ms.
    transport._monotonic = time.perf_counter
    try:
        transport.open()
        route = transport.subscribe_route(ModbusRouteKey(1))
        result = transport.send(request).result()
        assert result.completed_at_s >= port.wrote_at + submission_time
        assert route.receive(timeout_s=1).message.request is request
        assert transport.get_health().last_error_code is None
    finally:
        transport.close()
        for timer in timers:
            timer.cancel()
            timer.join(1)


def test_valid_reply_completes_submission_before_conservative_wire_estimate() -> None:
    config = SerialConfig("early-reply", baudrate=300)

    class ReplyingPort(SerialStub):
        def write(self, data):
            written = super().write(data)
            self.inject(frame(bytes.fromhex("01 10 00 00 00 1E")))
            return written

    port = ReplyingPort(config)
    transport = ModbusRTUTransport(config, serial_factory=lambda _: port)
    try:
        transport.open()
        route = transport.subscribe_route(ModbusRouteKey(1))
        started_at = time.monotonic()
        request = ModbusRequest(1, 16, 0, 30, (100,) * 30)
        transport.send(request).result()
        # At 300 baud this request's estimate exceeds two seconds. An already
        # buffered ACK proves the actual transmission has finished sooner.
        assert time.monotonic() - started_at < 1
        assert route.receive(timeout_s=1).message.request is request
    finally:
        transport.close()


def test_close_wakes_sender_waiting_for_request_transmission_to_finish() -> None:
    config = SerialConfig("close-during-tx", baudrate=300)
    port = SerialStub(config)
    transport = ModbusRTUTransport(config, serial_factory=lambda _: port)
    errors = []
    done = threading.Event()

    def send_long_request():
        try:
            transport.send(ModbusRequest(1, 16, 0, 30, (100,) * 30)).result()
        except Exception as error:
            errors.append(error)
        finally:
            done.set()

    thread = threading.Thread(target=send_long_request)
    try:
        transport.open()
        thread.start()
        wait_until(lambda: bool(port.written))
        assert not done.wait(0.02)
        transport.close()
        assert done.wait(1)
        assert len(errors) == 1 and isinstance(errors[0], ClosedError)
        assert port.closed
        assert transport.get_health().state is TransportState.CLOSED
    finally:
        transport.close()
        if thread.ident is not None:
            thread.join(1)
    assert not thread.is_alive()
