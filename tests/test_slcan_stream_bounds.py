"""Exercise the real native SLCAN parser with a pseudo-terminal adapter."""

import os
import sys
import threading

import can
import pytest

from linkerbot_transport.can import CANRouteKey, CANTransport
from linkerbot_transport.canfd import CANFDMessage, dlc_to_length
from linkerbot_transport.canfd.python_can_backend import PythonCANFDBackend
from linkerbot_transport.errors import DeviceFaultError

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux SLCAN serial driver"
)


@pytest.fixture
def serial_peer(monkeypatch, request):
    import select
    import tty

    monkeypatch.setattr(
        can, "Bus", lambda **kwargs: pytest.fail("Python driver opened")
    )
    master, slave = os.openpty()
    tty.setraw(slave)
    stop = threading.Event()
    commands = []
    fd = getattr(request, "param", False)

    def peer():
        partial = b""
        while not stop.is_set():
            if not select.select([master], [], [], 0.05)[0]:
                continue
            partial += os.read(master, 1024)
            while b"\r" in partial:
                cmd, partial = partial.split(b"\r", 1)
                commands.append(cmd)
                if fd:
                    # CANable FD does not ACK commands. Echo data from the bus.
                    if cmd[:1] in (b"d", b"D", b"b", b"B"):
                        os.write(master, cmd + b"\r")
                    continue
                os.write(master, b"\r")
                if cmd.startswith(b"t"):
                    os.write(master, b"t12")
                    os.write(master, b"31AA\r")

    thread = threading.Thread(target=peer)
    thread.start()
    try:
        yield os.ttyname(slave), commands, master
    finally:
        stop.set()
        thread.join(2)
        os.close(slave)
        os.close(master)
        assert not thread.is_alive()


def test_slcan_ack_and_fragmented_reply_without_python_can(serial_peer):
    port, commands, _ = serial_peer
    transport = CANTransport(
        port,
        "slcan",
        bitrate=1_000_000,
        bus_options={"sleep_after_open": 0},
    )
    try:
        transport.open()
        inbox = transport.subscribe_routes([CANRouteKey(0x123, False)])
        receipt = transport.send(
            can.Message(arbitration_id=0x123, is_extended_id=False, data=b"\xaa")
        )
        receipt.result(timeout=2)
        assert inbox.receive(timeout_s=2).message.data == b"\xaa"
        assert commands[:3] == [b"C", b"S8", b"O"]
    finally:
        transport.close()


@pytest.mark.parametrize("serial_peer", [True], indirect=True)
@pytest.mark.parametrize(
    "extended,brs,prefix",
    [
        (False, False, "d"),
        (True, False, "D"),
        (False, True, "b"),
        (True, True, "B"),
    ],
)
@pytest.mark.parametrize("dlc", [0, 8, 9, 13, 15])
def test_native_fd_wire_round_trip(serial_peer, extended, brs, prefix, dlc):
    port, commands, _ = serial_peer
    backend = PythonCANFDBackend(
        port + "@1000000", "slcan", bus_options={"sleep_after_open": 0}
    )
    try:
        data = bytes(range(dlc_to_length(dlc)))
        frame = CANFDMessage(
            0x123, data, is_extended_id=extended, frame_type=0x0C if brs else 0x04
        )
        backend.send(frame)
        (received,) = backend.receive(max_frames=1, timeout_ms=2000)
        can_id = "00000123" if extended else "123"
        expected = f"{prefix}{can_id}{dlc:X}{data.hex().upper()}".encode()
        assert commands == [b"C", b"S8", b"Y5", b"O", expected]
        assert received.arbitration_id == frame.arbitration_id
        assert received.data == data
        assert received.dlc == dlc
        assert received.is_extended_id == extended
        assert received.frame_type == frame.frame_type
        assert received.timestamp > 0
    finally:
        backend.close()


@pytest.mark.parametrize("serial_peer", [True], indirect=True)
def test_native_fd_reports_bad_frame_after_accepted_prefix(serial_peer):
    port, _, master = serial_peer
    backend = PythonCANFDBackend(port, "slcan", bus_options={"sleep_after_open": 0})
    try:
        os.write(master, b"d1231AA\rd1231ZZ\rd1231BB\r")
        assert [frame.data for frame in backend.receive(timeout_ms=2000)] == [b"\xaa"]
        with pytest.raises(DeviceFaultError):
            backend.receive(timeout_ms=2000)
        # An invalid serial stream must be reopened before more data can be accepted.
        with pytest.raises(DeviceFaultError):
            backend.receive(timeout_ms=0)
    finally:
        backend.close()
