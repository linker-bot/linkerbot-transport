"""Public Windows MiniCANFD numbering validation, independent of the test OS."""

import pytest

from linkerbot_transport.canfd import CANFDTransport
from linkerbot_transport.canfd.ctypes_backend import CANFDInterface
from linkerbot_transport.errors import ValidationError


@pytest.mark.parametrize("adapter", [CANFDInterface, CANFDTransport])
def test_windows_refuses_ambiguous_channel_before_loading(monkeypatch, adapter):
    monkeypatch.setattr("platform.system", lambda: "Windows")
    with pytest.raises(ValidationError, match="channel_index must be 0"):
        adapter(3, 1)
    assert CANFDTransport(3).pool_key.device_index == 3
