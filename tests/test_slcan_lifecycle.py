"""Check SLCAN adapter ownership at the native RawCAN boundary."""

import threading

import can
import pytest

from linkerbot_transport import SharedTransportPool, TransportState, _native
from linkerbot_transport._worker import WorkerThread
from linkerbot_transport.can import CANRouteKey, CANTransport
from linkerbot_transport.canfd import CANFDMessage, PythonCANFDTransport
from linkerbot_transport.errors import ClosedError, TransportError


class RawHandle:
    def __init__(self):
        self.writes = []
        self.closed = threading.Event()
        self.write_error = None
        self.close_error = None
        self.close_calls = 0

    def read(self, timeout_ms):
        self.closed.wait(timeout_ms / 1000)
        return None

    def write(self, identifier, extended, data, flags, timeout_ms):
        if self.write_error is not None:
            raise self.write_error
        self.writes.append((identifier, extended, data, flags))

    def close(self):
        if self.closed.is_set():
            return
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error
        self.closed.set()


@pytest.fixture
def handles():
    return []


@pytest.fixture(params=[False, True], ids=["classic", "fd"])
def transport_factory(request, monkeypatch, handles):
    def create(bitrate=1_000_000):
        cls = PythonCANFDTransport if request.param else CANTransport
        return cls(
            "COM5@115200", "slcan", bitrate=bitrate, bus_options={"sleep_after_open": 0}
        )

    def open_driver(interface, channel, bitrate, echo, options, fd, data_bitrate):
        assert (interface, channel, echo) == ("slcan", "COM5", False)
        assert options["tty_baudrate"] == "115200"
        assert options["sleep_after_open"] == "0"
        assert fd is request.param
        assert data_bitrate == (5_000_000 if fd else 0)
        handle = RawHandle()
        handles.append(handle)
        return handle

    monkeypatch.setattr(_native, "RawCAN", open_driver)
    return create


def test_unplugged_port_recovery_releases_handle_and_invalidates_routes(
    transport_factory,
    handles,
):
    transport = transport_factory()
    transport.open()
    try:
        old_route = transport.subscribe_route(CANRouteKey(0x123, False))
        fd = isinstance(transport, PythonCANFDTransport)
        message = (
            CANFDMessage(0x123, b"\x55", is_extended_id=False)
            if fd
            else can.Message(arbitration_id=0x123, data=b"\x55", is_extended_id=False)
        )
        transport.send(message).result(timeout=1)
        assert handles[0].writes == [(0x123, False, b"\x55", 4 if fd else 0)]
        handles[0].write_error = _native.CANError("USB unplugged")
        with pytest.raises(TransportError, match="USB unplugged"):
            transport.send(message).result(timeout=1)
        generation = transport.get_health().generation
        transport.recover()
        assert handles[0].closed.is_set() and handles[0].close_calls == 1
        assert len(handles) == 2
        assert transport.get_health().generation == generation + 1
        assert transport.get_health().state is TransportState.OPEN
        with pytest.raises(ClosedError):
            old_route.receive(timeout_s=0)
        assert not handles[1].writes
    finally:
        transport.close()
    transport.close()
    assert handles[1].close_calls == 1


def test_serial_release_failure_keeps_claim_and_blocks_reopen(
    transport_factory, handles
):
    transport = transport_factory()
    other = transport_factory(bitrate=500_000)
    transport.open()
    handle = handles[0]
    handle.close_error = _native.CANError("serial close failed")
    try:
        with pytest.raises(TransportError, match="serial close failed"):
            transport.close()
        with pytest.raises(TransportError, match="different settings"):
            other.open()
        assert transport.get_health().state is TransportState.FAULTED
        assert not handle.closed.is_set()
    finally:
        handle.close_error = None
        transport.close()
        other.close()
    assert handle.closed.is_set() and handle.close_calls == 2


@pytest.mark.parametrize("interrupt", [False, True])
def test_partial_open_failure_retained_by_pool_until_release_succeeds(
    monkeypatch, transport_factory, handles, interrupt
):
    transport = transport_factory()
    pool = SharedTransportPool()
    error_type = KeyboardInterrupt if interrupt else _native.CANError

    def fail_after_native_open(worker):
        # RawCAN owns serial setup. Interrupt startup once the SDK owns the
        # open handle, before the receive worker can take its first packet.
        handles[0].close_error = _native.CANError("serial close failed")
        raise error_type("open interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(WorkerThread, "start", fail_after_native_open)
        with pytest.raises(error_type, match="open interrupted"):
            pool.acquire(transport.pool_key, lambda: transport)
    try:
        assert pool.active_keys() == (transport.pool_key,)
        assert transport.get_health().state is TransportState.FAULTED
        other = transport_factory(bitrate=500_000)
        with pytest.raises(TransportError, match="different settings"):
            other.open()
        other.close()
    finally:
        handles[0].close_error = None
        lease = pool.acquire(transport.pool_key, lambda: pytest.fail("lost owner"))
        lease.close()
    assert len(handles) == 2
    assert handles[0].closed.is_set() and handles[1].closed.is_set()
    assert pool.active_keys() == ()


def test_native_open_failure_releases_claim(monkeypatch, transport_factory, handles):
    def fail_open(*args):
        raise _native.CANError("SLCAN configuration failed")

    transport = transport_factory()
    with monkeypatch.context() as patch:
        patch.setattr(_native, "RawCAN", fail_open)
        with pytest.raises(TransportError, match="SLCAN configuration failed"):
            transport.open()
    transport.close()
    assert not handles
    other = transport_factory(bitrate=500_000)
    other.open()
    other.close()
    assert handles[0].closed.is_set()


@pytest.mark.parametrize("released", [False, True])
def test_close_interrupt_preserved_and_cleanup_retried(
    monkeypatch, transport_factory, handles, released
):
    transport = transport_factory()
    transport.open()
    handle = handles[0]
    close = handle.close

    def interrupt():
        # A signal can surface at the Python boundary just after the native
        # handle was released. A retry must be safe in both states.
        if released:
            close()
        raise KeyboardInterrupt("close interrupted")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(handle, "close", interrupt)
            with pytest.raises(KeyboardInterrupt, match="close interrupted"):
                transport.close()
        assert transport.get_health().state is TransportState.FAULTED
        assert handle.closed.is_set() is released
        if not released:
            handle.close_error = _native.CANError("serial close failed")
            with pytest.raises(TransportError, match="serial close failed"):
                transport.close()
            assert not handle.closed.is_set()
    finally:
        handle.close_error = None
        transport.close()
    assert handle.closed.is_set()
    assert handle.close_calls == (1 if released else 2)
