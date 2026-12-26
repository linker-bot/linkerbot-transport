"""Exercise C++ PCANBasic loading and ownership without any physical device."""

import ctypes
import os
import subprocess
import sys
from pathlib import Path

import can
import pytest

from linkerbot_transport import CANRouteKey, TransportError
from linkerbot_transport.can import CANTransport
from linkerbot_transport.native import NativeDevice


@pytest.fixture(scope="module")
def library(tmp_path_factory):
    cpp = Path(
        os.environ.get(
            "LINKERBOT_TRANSPORT_CPP",
            Path(__file__).resolve().parents[2] / "linkerbot-transport-cpp",
        )
    )
    source = cpp / "tests/pcan_fixture.cpp"
    if not source.exists():
        pytest.skip("requires transport-cpp's independent PCANBasic fixture")
    folder = tmp_path_factory.mktemp("pcan")
    if sys.platform == "win32":
        path = folder / "pcan.dll"
        subprocess.run(
            ["cl", "/std:c++17", "/EHsc", "/LD", str(source), "/Fe:" + str(path)],
            cwd=folder,
            check=True,
        )
        return ctypes.WinDLL(str(path))
    path = folder / "pcan.so"
    subprocess.run(
        [
            os.environ.get("CXX", "c++"),
            "-std=c++17",
            "-fPIC",
            "-shared",
            str(source),
            "-o",
            str(path),
        ],
        check=True,
    )
    return ctypes.CDLL(str(path))


@pytest.fixture
def native(library, monkeypatch):
    monkeypatch.setenv("LINKERBOT_PCAN_LIB", library._name)
    for slot in range(32):
        library.Test_Set(slot, 0)
    return library


def device(identity, channel="PCAN_USBBUS1"):
    return NativeDevice(
        CANTransport(channel, "pcan", bitrate=1_000_000),
        identity=identity,
        arm=identity == "arm",
        send_period_s=0,
        fifo_capacity=16,
        join_timeout_s=2,
    )


def test_native_shared_classic_pcan_retries_only_the_last_release(native):
    arm, hand = device("arm"), device("hand", "0x51")
    try:
        arm.open()
        hand.open()
        arm.close()
        assert native.Test_Get(0) == 1
        assert native.Test_Get(2) == 0
        native.Test_Set(11, 16)
        with pytest.raises(TransportError, match="Uninitialize"):
            hand.close()
        assert native.Test_Get(2) == 1
        with pytest.raises(TransportError, match="already open"):
            CANTransport("PCAN_USBBUS1", "pcan").open()
    finally:
        native.Test_Set(11, 0)
        arm.close()
        hand.close()
    assert native.Test_Get(2) == 2


def test_failed_initialize_never_releases_foreign_handle(native):
    arm = device("arm")
    try:
        native.Test_Set(10, 16)
        with pytest.raises(TransportError):
            arm.open()
        assert native.Test_Get(2) == 0
        native.Test_Set(10, 0)
        arm.open()
    finally:
        arm.close()
    assert native.Test_Get(2) == 1


def test_pcan_direct_exchange_and_timestamp(native):
    transport = CANTransport("PCAN_USBBUS1", "pcan", bitrate=1_000_000)
    try:
        transport.open()
        inbox = transport.subscribe_routes([CANRouteKey(0x12, False)])
        transport.send(
            can.Message(arbitration_id=0x12, is_extended_id=False, data=b"ab")
        ).result(timeout=1)
        got = inbox.receive(timeout_s=1)
        assert got.message.data == b"ab"
        assert got.message.timestamp > 1_000_000_000
    finally:
        transport.close()
    assert native.Test_Get(0) == native.Test_Get(2) == 1


def test_attached_channels_do_not_open_any_handles(native):
    from linkerbot_transport.discovery import enumerate_pcan_channels

    result = enumerate_pcan_channels()
    assert [(it.channel, it.supports_fd) for it in result.channels] == [
        ("PCAN_USBBUS1", False),
        ("PCAN_USBBUS2", True),
    ]
    assert [(it.stage, it.channel) for it in result.failures] == [
        ("capability", "PCAN_USBBUS3"),
        ("busy", "PCAN_USBBUS4"),
    ]
    assert native.Test_Get(0) == native.Test_Get(2) == 0
