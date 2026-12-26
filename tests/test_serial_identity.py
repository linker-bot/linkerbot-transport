"""Serial identities distinguish Windows device names from filesystem paths."""

import ntpath
import os
import subprocess
from types import SimpleNamespace

import pytest

from linkerbot_transport.rs485 import SerialConfig
from linkerbot_transport.rs485 import serial as serial_backend


@pytest.mark.parametrize("port", ["COM7", "com7", r"\\.\COM7", r"\\.\com7"])
def test_windows_com_aliases_share_one_identity(monkeypatch, port):
    monkeypatch.setattr(serial_backend, "os", SimpleNamespace(name="nt", path=ntpath))
    assert SerialConfig(port).port_identity == "COM7"
    assert SerialConfig("COM8").port_identity != SerialConfig(port).port_identity
    assert SerialConfig("COM07").port_identity != SerialConfig(port).port_identity


def test_filesystem_aliases_share_one_identity(tmp_path):
    devices = tmp_path / "devices"
    devices.mkdir()
    actual = devices / "ttyUSB0"
    actual.touch()
    alias = tmp_path / "by-path"
    if os.name == "nt":
        # Directory junctions resolve through realpath without symlink privileges.
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", alias.name, devices.name],
            cwd=tmp_path,
            check=True,
        )
        alias = alias / actual.name
    else:
        alias.symlink_to(actual)
    assert (
        SerialConfig(str(actual)).port_identity
        == SerialConfig(str(alias)).port_identity
    )
