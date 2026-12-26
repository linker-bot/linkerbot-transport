"""MiniCANFD discovery validates its input before invoking the C++ driver."""

import pytest

from linkerbot_transport import _native
from linkerbot_transport.canfd import enumerate_minicanfd_channels
from linkerbot_transport.errors import ValidationError


@pytest.mark.parametrize(
    "bad_layout",
    [{True: (0,)}, {-1: (0,)}, {0: (-1,)}, {0: (True,)}, {0: (2**32,)}, {0: "01"}, []],
)
def test_invalid_layout_never_loads_driver(monkeypatch, bad_layout):
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr(
        _native,
        "enumerate_minicanfd",
        lambda *args: pytest.fail("unexpected driver load"),
    )
    with pytest.raises(ValidationError):
        enumerate_minicanfd_channels(linux_channels=bad_layout)


def test_windows_rejects_linux_numbering_configuration(monkeypatch):
    monkeypatch.setattr("platform.system", lambda: "Windows")
    with pytest.raises(ValidationError, match="only valid on Linux"):
        enumerate_minicanfd_channels(linux_channels={0: (0, 1)})


def test_unsupported_platform(monkeypatch):
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    with pytest.raises(ValidationError, match="Linux and Windows"):
        enumerate_minicanfd_channels()


def test_missing_library_failure_is_not_empty_success(monkeypatch, tmp_path):
    monkeypatch.setattr("platform.system", lambda: "Linux")
    result = enumerate_minicanfd_channels(tmp_path / "missing-driver")
    assert not result.channels
    assert [failure.stage for failure in result.failures] == ["library"]
