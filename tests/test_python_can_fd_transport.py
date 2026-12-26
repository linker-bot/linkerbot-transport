"""CAN FD compatibility over native, virtual and explicitly injected test buses."""

import threading

import can
import pytest

from linkerbot_transport.can import CANTransport
from linkerbot_transport.canfd import (
    CANFDMessage,
    CANRouteKey,
    PythonCANFDTransport,
    dlc_to_length,
)
from linkerbot_transport.canfd.python_can_backend import PythonCANFDBackend
from linkerbot_transport.errors import TransportError, ValidationError


def test_slcan_constructor_does_not_touch_serial_and_normalizes_baudrate():
    one = PythonCANFDTransport("COM5@1000000", "slcan")
    two = PythonCANFDTransport("COM5", "slcan", bus_options={"tty_baudrate": 1_000_000})
    assert one.pool_key == two.pool_key


def test_native_receive_error_is_reported_after_the_valid_prefix(monkeypatch):
    from linkerbot_transport import _native

    class FaultingReceiver:
        def __init__(self, *args):
            self.received = 0

        def read(self, timeout_ms):
            self.received += 1
            if self.received == 1:
                return (0x123, False, b"\xaa", 4, None, True, 1.0)
            raise _native.CANError("invalid SLCAN frame")

        def close(self):
            pass

    monkeypatch.setattr(_native, "RawCAN", FaultingReceiver)
    backend = PythonCANFDBackend("COM5", "slcan", bus_options={"sleep_after_open": 0})
    try:
        assert [frame.data for frame in backend.receive(timeout_ms=0)] == [b"\xaa"]
        with pytest.raises(TransportError, match="invalid SLCAN frame"):
            backend.receive(timeout_ms=0)
    finally:
        backend.close()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"data_bitrate": 4_000_000},
        {"bitrate": True},
        {"fd": "true"},
        {"bus_options": {"tty_baudrate": 0}},
        {"bus_options": {"fd": True}},
        {"timing": "not-a-timing-object"},
    ],
)
def test_invalid_fd_config_rejected_before_open(kwargs):
    with pytest.raises(ValidationError):
        PythonCANFDTransport("COM5", "slcan", **kwargs)


@pytest.mark.parametrize("dlc", range(16))
def test_virtual_fd_uses_encoded_dlc_and_defaults_brs_off(dlc):
    backend = PythonCANFDBackend("fd-wire", "virtual")
    try:
        with can.Bus(
            interface="virtual", channel="fd-wire", ignore_config=True
        ) as peer:
            backend.send(CANFDMessage(0x123, b"", dlc=dlc))
            message = peer.recv(timeout=1)
            assert message is not None
            assert message.is_fd and not message.bitrate_switch
            assert message.dlc == dlc_to_length(dlc)
            assert bytes(message.data) == bytes(dlc_to_length(dlc))
    finally:
        backend.close()


def test_fd_public_transport_routes_classic_and_fd_and_recovers():
    transport = PythonCANFDTransport("fd-lifecycle", "virtual")
    with can.Bus(
        interface="virtual", channel="fd-lifecycle", ignore_config=True
    ) as peer:
        transport.open()
        try:
            route = transport.subscribe_route(CANRouteKey(0x123, False))
            transport.send(CANFDMessage(0x123, b"abc", is_extended_id=False)).result(
                timeout=1
            )
            assert peer.recv(timeout=1).is_fd
            peer.send(
                can.Message(
                    arbitration_id=0x123, is_extended_id=False, data=b"x", check=True
                )
            )
            assert route.receive(timeout_s=1).message.frame_type == 0
            transport.recover()
            fresh = transport.subscribe_route(CANRouteKey(0x123, False))
            peer.send(
                can.Message(
                    arbitration_id=0x123,
                    is_extended_id=False,
                    data=bytes(64),
                    is_fd=True,
                    bitrate_switch=True,
                    check=True,
                )
            )
            received = fresh.receive(timeout_s=1).message
            assert received.frame_type == 0x0C and received.dlc == 15
            assert peer.recv(timeout=0.02) is None
        finally:
            transport.close()


def test_classic_and_fd_config_conflict_before_driver_reopen():
    classic = CANTransport("conflicting-modes", "virtual")
    fd = PythonCANFDTransport("conflicting-modes", "virtual")
    classic.open()
    try:
        with pytest.raises(TransportError, match="different settings"):
            fd.open()
    finally:
        classic.close()
        fd.close()
    fd.open()
    fd.close()


def test_error_and_remote_frames_cannot_become_device_replies():
    backend = PythonCANFDBackend("fd-errors", "virtual")
    try:
        with can.Bus(
            interface="virtual", channel="fd-errors", ignore_config=True
        ) as peer:
            peer.send(can.Message(arbitration_id=1, is_remote_frame=True, dlc=2))
            assert backend.receive(timeout_ms=0) == []
            peer.send(can.Message(is_error_frame=True))
            with pytest.raises(TransportError, match="error frame"):
                backend.receive(timeout_ms=0)
    finally:
        backend.close()


def test_startup_interruption_retains_failed_cleanup_for_retry(monkeypatch):
    original_start = threading.Thread.start
    original_close = PythonCANFDBackend.close
    created = []

    def fail_worker_start(thread):
        if thread.name == "CANFDMessageDispatcher.recv_loop":
            raise KeyboardInterrupt("interrupted startup")
        original_start(thread)

    def fail_close(backend):
        created.append(backend)
        raise OSError("USB shutdown failed")

    monkeypatch.setattr(threading.Thread, "start", fail_worker_start)
    monkeypatch.setattr(PythonCANFDBackend, "close", fail_close)
    transport = PythonCANFDTransport("fd-startup", "virtual")
    with pytest.raises(KeyboardInterrupt, match="startup"):
        transport.open()
    assert created
    conflicting = PythonCANFDTransport("fd-startup", "virtual", bitrate=500_000)
    with pytest.raises(TransportError, match="different settings"):
        conflicting.open()
    monkeypatch.setattr(PythonCANFDBackend, "close", original_close)
    monkeypatch.setattr(threading.Thread, "start", original_start)
    transport.close()
    conflicting.close()
    conflicting.open()
    conflicting.close()
