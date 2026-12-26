"""Dynamic MiniCANFD library discovery, ownership and failure recovery."""

import sys

import pytest

from linkerbot_transport.canfd import CANFDTransport, enumerate_minicanfd_channels
from linkerbot_transport.canfd.ctypes_backend import CANFDInterface
from linkerbot_transport.errors import DeviceFaultError, TransportError, ValidationError

linux_abi = pytest.mark.skipif(sys.platform == "win32", reason="Linux ABI")


def test_one_scan_and_balanced_lifecycle_across_open_channels(simulated_vendor):
    path, driver = simulated_vendor
    with CANFDInterface(library_path=path) as first:
        with CANFDInterface(device_index=5, library_path=path):
            assert driver.Test_Get(0) == 1
            assert driver.Test_Get(1) == 2
            with pytest.raises(DeviceFaultError):
                CANFDInterface(library_path=path)
            assert driver.Test_Get(1) == 2  # No duplicate open attempt.
            first.close()
            assert driver.Test_Get(2) == 1
            assert driver.Test_Get(7) == 0
            assert enumerate_minicanfd_channels(path).failures[0].stage == "busy"
            assert driver.Test_Get(0) == 1
    assert driver.Test_Get(2) == 2
    assert driver.Test_Get(6) == driver.Test_Get(7)
    with CANFDInterface(library_path=path):
        assert driver.Test_Get(0) == 2


@linux_abi
def test_linux_layout_empty_explicit_and_filtered_channels(simulated_vendor):
    path, driver = simulated_vendor
    empty = enumerate_minicanfd_channels(path, linux_channels={})
    assert not empty.channels
    assert {failure.stage for failure in empty.failures} == {"layout"}
    result = enumerate_minicanfd_channels(
        path,
        linux_channels={0: (1, 1), 1: (0,), 2: (0,), 3: (1,), 4: (1,), 5: (), 12: (0,)},
    )
    assert [(c.device_index, c.channel_index) for c in result.channels] == [(0, 1)]
    assert {(f.stage, f.device_index) for f in result.failures} == {
        ("layout", 12),
        ("type", 3),
        ("type", 4),
    }
    assert (
        driver.Test_Get(1)
        == driver.Test_Get(3)
        == driver.Test_Get(4)
        == driver.Test_Get(5)
        == 0
    )
    assert driver.Test_Get(6) == driver.Test_Get(7) == 2


@linux_abi
@pytest.mark.parametrize("simulated_vendor", ["LEGACY"], indirect=True)
def test_legacy_driver_only_verifies_channel_zero(simulated_vendor):
    path, driver = simulated_vendor
    automatic = enumerate_minicanfd_channels(path)
    assert [(c.device_index, c.channel_index) for c in automatic.channels] == [
        (0, 0),
        (5, 0),
    ]
    assert all(failure.channel_index != 1 for failure in automatic.failures)
    result = enumerate_minicanfd_channels(path, linux_channels={0: (0, 1), 5: (0,)})
    assert [(c.device_index, c.channel_index) for c in result.channels] == [
        (0, 0),
        (5, 0),
    ]
    assert any(
        f.stage == "layout" and f.device_index == 0 and f.channel_index == 1
        for f in result.failures
    )
    with CANFDInterface(library_path=path):
        assert driver.Test_Get(1) == 1
    assert driver.Test_Get(2) == 1
    assert driver.Test_Get(6) == driver.Test_Get(7) == 0


@pytest.mark.parametrize(
    "simulated_vendor",
    [
        pytest.param("PARTIAL", marks=linux_abi),
        "MISSING_RX",
    ],
    indirect=True,
)
def test_incomplete_libraries_rejected_before_open(simulated_vendor):
    path, driver = simulated_vendor
    with pytest.raises(TransportError):
        CANFDInterface(library_path=path)
    assert driver.Test_Get(1) == 0


def test_scan_failure_preserves_status_and_releases_lifecycle(simulated_vendor):
    path, driver = simulated_vendor
    driver.Test_Set(17, -7)
    result = enumerate_minicanfd_channels(path)
    assert not result.channels
    assert result.failures[0].stage == "scan"
    assert "status -7" in str(result.failures[0].error)
    with pytest.raises(TransportError, match="status -7"):
        CANFDInterface(library_path=path)
    assert driver.Test_Get(1) == driver.Test_Get(2) == 0
    assert driver.Test_Get(6) == driver.Test_Get(7)


@pytest.mark.parametrize("device, error", [(1, TransportError), (6, ValidationError)])
def test_non_fd_or_out_of_range_device_never_opened(simulated_vendor, device, error):
    path, driver = simulated_vendor
    with pytest.raises(error):
        CANFDInterface(device, library_path=path)
    assert driver.Test_Get(1) == driver.Test_Get(2) == 0
    assert driver.Test_Get(6) == driver.Test_Get(7)


@pytest.mark.parametrize("failure, closes", [(10, 0), (9, 1)])
def test_failed_open_or_config_rolls_back_and_allows_retry(
    simulated_vendor, failure, closes
):
    path, driver = simulated_vendor
    driver.Test_Set(failure, -9)
    with pytest.raises(TransportError, match="-9"):
        CANFDInterface(library_path=path)
    assert driver.Test_Get(2) == closes
    assert driver.Test_Get(6) == driver.Test_Get(7)
    driver.Test_Set(failure, 0)
    with CANFDInterface(library_path=path):
        assert driver.Test_Get(1) == 2
    assert driver.Test_Get(2) == closes + 1


def test_failed_initialization_cleanup_blocks_rescan_until_recovery(simulated_vendor):
    path, driver = simulated_vendor
    driver.Test_Set(9, -9)
    driver.Test_Set(8, -8)
    try:
        with pytest.raises(TransportError, match="-9"):
            CANFDInterface(library_path=path)
        assert driver.Test_Get(2) == 1
        # Opening another channel must first retry the failed cleanup. The
        # native driver retains the original handle, not a Python dispatcher.
        with pytest.raises(TransportError, match="-8"):
            CANFDInterface(5, library_path=path)
        assert driver.Test_Get(1) == 1
        assert driver.Test_Get(2) == 2
        result = enumerate_minicanfd_channels(path)
        assert result.failures[0].stage == "cleanup"
        assert driver.Test_Get(2) == 3
        assert not result.channels
        assert driver.Test_Get(0) == 1
    finally:
        driver.Test_Set(8, 0)
        driver.Test_Set(9, 0)
        reopened = enumerate_minicanfd_channels(path)
    assert reopened.channels
    assert driver.Test_Get(2) == 4
    assert driver.Test_Get(6) == driver.Test_Get(7)
    with CANFDInterface(library_path=path):
        assert driver.Test_Get(1) == 2


def test_explicit_library_selection_is_fixed_before_cwd_change(
    simulated_vendor, monkeypatch, tmp_path
):
    path, driver = simulated_vendor
    monkeypatch.chdir(tmp_path)
    descriptor = CANFDTransport(library_path=path.name)
    monkeypatch.chdir(tmp_path.parent)
    descriptor.open()
    try:
        assert driver.Test_Get(1) == 1
    finally:
        descriptor.close()
    monkeypatch.setenv("LINKERBOT_CANFD_LIB", str(path))
    with pytest.raises(TransportError):
        CANFDInterface(library_path=tmp_path / "absent")
    assert driver.Test_Get(1) == 1
    with CANFDInterface():
        assert driver.Test_Get(1) == 2


@linux_abi
def test_linux_fallback_only_when_no_layout_is_requested(simulated_vendor):
    path, driver = simulated_vendor
    driver.Test_Set(20, 1)
    default = enumerate_minicanfd_channels(path)
    assert {(c.device_index, c.channel_index) for c in default.channels} == {
        (0, 0),
        (1, 1),
        (5, 0),
    }
    explicit = enumerate_minicanfd_channels(path, linux_channels={1: (0,)})
    assert not explicit.channels
    with CANFDInterface(1, 1, library_path=path):
        assert driver.Test_Get(12) == driver.Test_Get(19) == 1
