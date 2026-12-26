"""Exercise production CAN FD bindings using only C++ simulated peers."""

import can
import pytest

from linkerbot_transport import native
from linkerbot_transport.canfd import (
    CANFDMessage,
    CANFDTransport,
    CANRouteKey,
    PythonCANFDTransport,
    SocketCANFDTransport,
    dlc_to_length,
)
from linkerbot_transport.canfd._native import decode, encode, open_args
from linkerbot_transport.errors import UnsupportedOperationError, ValidationError


@pytest.mark.parametrize(
    "descriptor",
    [
        lambda **kwargs: CANFDTransport(**kwargs),
        lambda **kwargs: PythonCANFDTransport("fd-loop", "fake", **kwargs),
        lambda **kwargs: SocketCANFDTransport("vcan-test", **kwargs),
    ],
)
def test_shared_fd_does_not_ignore_custom_timing_or_error_limits(descriptor):
    assert native.native_enabled(descriptor())
    assert not native.native_enabled(
        descriptor(dispatcher_factory=lambda callback: None)
    )
    with pytest.raises(UnsupportedOperationError):
        native.native_enabled(descriptor(max_consecutive_errors=2))
    with pytest.raises(UnsupportedOperationError):
        native.native_enabled(descriptor(monotonic=lambda: 0.0))


@pytest.mark.parametrize("shared", [False, True])
def test_native_fd_routes_brs_and_classic_without_python_driver(monkeypatch, shared):
    monkeypatch.setattr(can, "Bus", lambda **kwargs: pytest.fail("Python CAN driver"))
    descriptor = PythonCANFDTransport("fd-loop", "fake")
    device = (
        native.NativeDevice(
            descriptor,
            identity="hand",
            arm=False,
            send_period_s=0,
            fifo_capacity=8,
            join_timeout_s=1,
        )
        if shared
        else descriptor
    )
    device.open()
    try:
        keys = [CANRouteKey(0x123, extended) for extended in (True, False)]
        route = device.subscribe_routes(keys, queue_capacity=4)
        frames = [(False, 0, 4)] + [
            (extended, flags, dlc)
            for extended in (False, True)
            for flags in (None, 12)
            for dlc in (0, 8, 9, 13, 15)
        ]
        for extended, flags, dlc in frames:
            length = dlc_to_length(dlc)
            payload = bytes(range(min(length, 9)))
            message = CANFDMessage(0x123, payload, dlc, extended, flags)
            if shared:
                device.tx.submit_fifo(message, endpoint_id="hand").result(timeout=1)
            else:
                device.send(message).result(timeout=1)
            packet = route.receive(timeout_s=1)
            assert packet.route_key == CANRouteKey(0x123, extended)
            assert packet.message.data == payload.ljust(length, b"\0")
            assert packet.message.frame_type == (4 if flags is None else flags)
            assert packet.message.dlc == dlc
            assert packet.message.is_extended_id == extended
            assert packet.message.timestamp > 0
    finally:
        device.close()


def test_fd_rejects_unsupported_flags_and_preserves_vendor_ticks():
    classic = PythonCANFDTransport("classic", "fake", fd=False).pool_key
    for flags in (1, 4, 8, 12):
        with pytest.raises(ValidationError):
            encode(CANFDMessage(1, b"data", frame_type=flags), classic)
    with pytest.raises(ValidationError, match="DLC"):
        encode(CANFDMessage(1, b"data", dlc=9), classic)
    assert decode(1, True, b"", 4, 0, True, 123.0).timestamp == 0
    assert decode(1, True, b"", 4, None, True, 123.0).timestamp == 123_000_000


@pytest.mark.parametrize("is_rx", [True, False])
def test_fd_direction_survives_both_driver_paths(is_rx):
    from linkerbot_transport.canfd.python_can_backend import _to_canfd_message

    frame = can.Message(arbitration_id=1, data=b"123", is_fd=True, is_rx=is_rx)
    python_frame = _to_canfd_message(frame)
    native_frame = decode(1, True, b"123", 4, 0, is_rx)
    assert python_frame.is_rx is native_frame.is_rx is is_rx
    assert native_frame == CANFDMessage(1, b"123", frame_type=4, timestamp=0)


def test_fd_pcan_timing_and_slcan_baudrate_are_native_options():
    timing = can.BitTimingFd.from_sample_point(
        f_clock=80_000_000,
        nom_bitrate=1_000_000,
        nom_sample_point=80,
        data_bitrate=5_000_000,
        data_sample_point=75,
    )
    pcan = PythonCANFDTransport("PCAN_USBBUS1", "pcan", timing=timing)
    args = open_args(pcan.pool_key)
    assert args[4] == {key: str(value) for key, value in dict(timing).items()}
    assert args[5:] == (True, 5_000_000)
    slcan = PythonCANFDTransport("COM5@1000000", "slcan")
    args = open_args(slcan.pool_key)
    assert args[1] == "COM5"
    assert args[4] == {"tty_baudrate": "1000000"}
