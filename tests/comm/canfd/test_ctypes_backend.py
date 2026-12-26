"""Direct adapter tests against the native driver and a vendor ABI simulator."""

import pytest

from linkerbot_transport.canfd import (
    CANFDConfigOptions,
    CANFDMessage,
    dlc_to_length,
    enumerate_minicanfd_channels,
)
from linkerbot_transport.canfd.ctypes_backend import CANFDInterface
from linkerbot_transport.errors import TransportError, ValidationError


def test_native_minicanfd_enumeration_and_close_retry(simulated_vendor):
    path, fixture = simulated_vendor
    result = enumerate_minicanfd_channels(path)
    assert [(c.device_index, c.channel_index) for c in result.channels] == [
        (0, 0),
        (5, 0),
    ]
    assert all(c.library_path == str(path) for c in result.channels)
    assert any(f.stage == "type" for f in result.failures)
    assert fixture.Test_Get(1) == 0  # Enumeration must not open the bus.
    config = CANFDConfigOptions(frame_type=12)
    adapter = CANFDInterface(library_path=path, config=config)
    try:
        assert adapter.config == config
        assert enumerate_minicanfd_channels(path).failures[0].stage == "busy"
        assert fixture.Test_Get(15) == config.nom_baud
        assert fixture.Test_Get(16) == config.dat_baud
        adapter.send_batch(
            [CANFDMessage(0x123, b"hello", dlc=9), CANFDMessage(1, b"x", frame_type=0)]
        )
        replies = adapter.receive(timeout_ms=1000)
        if len(replies) == 1:
            replies.extend(adapter.receive(timeout_ms=1000))
        assert [(m.frame_type, m.data) for m in replies] == [
            (12, b"hello" + bytes(7)),
            (0, b"x"),
        ]
        assert fixture.Test_Get(4) == 1  # One physical batch.
        fixture.Test_Set(8, -1)  # Force vendor close failure.
        with pytest.raises(TransportError):
            adapter.close()
        assert fixture.Test_Get(1) == 1
    finally:
        fixture.Test_Set(8, 0)
        adapter.close()
        adapter.close()
    assert fixture.Test_Get(2) == 2
    assert fixture.Test_Get(6) == fixture.Test_Get(7)  # Balanced Init/Exit.
    with pytest.raises(TransportError):
        adapter.receive(timeout_ms=0)


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize(
    "configured,override,dlc",
    [(0x04, 0, 9), (0, None, 9), (0x04, 0x08, 1), (0x08, None, 1), (0x04, 0x84, 1)],
)
def test_invalid_frame_never_enters_native_transmit(
    simulated_vendor, batch, configured, override, dlc
):
    path, driver = simulated_vendor
    config = CANFDConfigOptions(frame_type=configured)
    with CANFDInterface(library_path=path, config=config) as adapter:
        invalid = CANFDMessage(1, b"x", dlc=dlc, frame_type=override)
        valid = CANFDMessage(2, b"ok", frame_type=0x04)
        with pytest.raises(ValidationError):
            if batch:
                adapter.send_batch([valid, invalid])
            else:
                adapter.send(invalid)
        assert driver.Test_Get(4) == 0
        adapter.send(valid)
        assert driver.Test_Get(4) == 1


@pytest.mark.parametrize("dlc", range(9, 16))
def test_native_fd_large_dlc_and_zero_padding(simulated_vendor, dlc):
    path, driver = simulated_vendor
    with CANFDInterface(library_path=path) as adapter:
        adapter.send(CANFDMessage(0x1FFFFFFF, bytes([255]) * 64))
        adapter.send(CANFDMessage(0x321, b"ok", dlc=dlc, is_extended_id=False))
        (first,) = adapter.receive(max_frames=1, timeout_ms=1000)
        (second,) = adapter.receive(max_frames=1, timeout_ms=1000)
        assert first.arbitration_id == 0x1FFFFFFF and first.is_extended_id
        assert first.data == bytes([255]) * 64
        assert second.arbitration_id == 0x321 and not second.is_extended_id
        assert second.data == b"ok".ljust(dlc_to_length(dlc), b"\0")
        assert second.dlc == dlc
        assert second.timestamp == 0  # The device tick, even when zero.
        assert driver.Test_Get(4) == 2


def test_empty_batch_bounds_and_validation_do_not_consume_rx(simulated_vendor):
    path, driver = simulated_vendor
    with CANFDInterface(library_path=path) as adapter:
        assert adapter.receive(timeout_ms=0) == []
        adapter.send_batch([])
        message = CANFDMessage(1, b"x")
        with pytest.raises(ValidationError, match="at most 100"):
            adapter.send_batch([message] * 101)
        with pytest.raises(ValidationError):
            adapter.send(message, timeout_ms=-1)
        with pytest.raises(ValidationError):
            adapter.send_batch([message], timeout_ms=-1)
        assert driver.Test_Get(4) == 0
        adapter.send_batch([message] * 100)
        for invalid in (False, -1, 0, 2501):
            with pytest.raises(ValidationError):
                adapter.receive(max_frames=invalid)
        with pytest.raises(ValidationError):
            adapter.receive(timeout_ms=-1)
        count = 0
        while count < 100:
            frames = adapter.receive(max_frames=2500, timeout_ms=1000)
            assert frames
            count += len(frames)
        assert count == 100
        assert driver.Test_Get(4) == 1


def test_read_dev_info_matches_vendor_abi(simulated_vendor):
    path, _ = simulated_vendor
    with CANFDInterface(device_index=5, library_path=path) as adapter:
        assert adapter.read_dev_info() == {
            "hw_type": "MiniCANFD",
            "hw_serial": "SN01",
            "hw_version": "HW1",
            "fw_version": "FW2",
            "manufacture_date": "2025-01-02",
        }
    with pytest.raises(TransportError):
        adapter.read_dev_info()


@pytest.mark.parametrize("simulated_vendor", ["MISSING_INFO"], indirect=True)
def test_missing_optional_info_only_rejects_that_query(simulated_vendor):
    path, driver = simulated_vendor
    with CANFDInterface(library_path=path) as adapter:
        with pytest.raises(TransportError, match="CAN_ReadDevInfo"):
            adapter.read_dev_info()
        adapter.send(CANFDMessage(1, b"ok"))
        assert driver.Test_Get(4) == 1
