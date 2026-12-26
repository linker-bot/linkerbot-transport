"""Compile the independent vendor ABI fixture for explicit hardware-free tests."""

import ctypes
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture(scope="session")
def vendor_library(tmp_path_factory):
    source = (
        Path(
            os.environ.get(
                "LINKERBOT_TRANSPORT_CPP",
                Path(__file__).resolve().parents[4] / "linkerbot-transport-cpp",
            )
        )
        / "tests"
        / "vendor_canfd_fixture.cpp"
    )
    msvc = shutil.which("cl") if sys.platform == "win32" else None
    cxx = msvc or shutil.which("c++")
    if not source.exists() or not cxx:
        pytest.skip("requires the transport-cpp ABI fixture and C++ compiler")
    out = tmp_path_factory.mktemp("canfd-abi")

    def compile_variant(variant):
        target = out / (variant + (".dll" if sys.platform == "win32" else ".so"))
        if not target.exists():
            flags = [] if variant == "default" else ["-DFIXTURE_" + variant]
            if msvc:
                cmd = [
                    cxx,
                    "/std:c++17",
                    "/EHsc",
                    "/LD",
                    *flags,
                    str(source),
                    "/Fe:" + str(target),
                ]
            else:
                cmd = [
                    cxx,
                    "-std=c++17",
                    "-shared",
                    "-fPIC",
                    *flags,
                    str(source),
                    "-o",
                    str(target),
                ]
            subprocess.run(cmd, cwd=out, check=True)
        return target

    return compile_variant


@pytest.fixture
def simulated_vendor(request, vendor_library, tmp_path, monkeypatch):
    """Use a separate loader identity and counters in every test."""
    variant = getattr(request, "param", "default")
    library = vendor_library(variant)
    path = tmp_path / library.name
    shutil.copyfile(library, path)
    if sys.platform == "win32":
        return path, ctypes.WinDLL(str(path))
    # The C++ simulator exposes its Linux ABI on all POSIX test hosts.
    monkeypatch.setattr("platform.system", lambda: "Linux")
    return path, ctypes.CDLL(str(path))
