"""Build the SDK bindings. Only transport-cpp is bundled in source releases."""

import os
import shutil
import subprocess
import sys
from importlib.metadata import distribution
from pathlib import Path

from setuptools import Extension, setup
from setuptools.command.build_ext import build_ext
from setuptools.command.sdist import sdist

root = Path(__file__).resolve().parent
bundled = root / "native" / "transport-cpp"
default = bundled if bundled.is_dir() else root.parent / "linkerbot-transport-cpp"
cpp = Path(os.environ.get("LINKERBOT_TRANSPORT_CPP", default)).resolve()


def check_sources():
    if not (cpp / "include/linkerbot/transport/runtime.hpp").is_file():
        raise RuntimeError(
            "Set LINKERBOT_TRANSPORT_CPP to a linkerbot-transport-cpp checkout"
        )


class SourceDistribution(sdist):
    def make_release_tree(self, base_dir, files):
        check_sources()
        super().make_release_tree(base_dir, files)
        destination = Path(base_dir) / "native" / "transport-cpp"
        for name in ("src", "include", "cmake", "compat"):
            shutil.copytree(cpp / name, destination / name, dirs_exist_ok=True)
        for name in ("CMakeLists.txt", "LICENSE", "NOTICE"):
            shutil.copy2(cpp / name, destination / name)


class BuildNative(build_ext):
    def build_extension(self, ext):
        import pybind11

        check_sources()
        build = Path(self.build_temp).resolve() / "native"
        output = Path(self.get_ext_fullpath(ext.name)).resolve().parent
        # Persist explicit SDK paths for CMake regeneration. Clear old overrides
        # when a later build in this tree should use normal SDK discovery.
        partial = os.environ.get("LINKERBOT_ALLOW_PARTIAL_NATIVE") == "1"
        devices = [
            f"-DLINKERBOT_ALLOW_PARTIAL_NATIVE:BOOL={'ON' if partial else 'OFF'}"
        ]
        if not partial:
            eigen = distribution("cmeel-eigen").locate_file(
                "cmeel.prefix/share/eigen3/cmake"
            )
            devices.append(f"-DEigen3_DIR:PATH={eigen}")
        for key in ("LINKERBOT_HAND_CPP", "LINKERBOT_ARM_CPP"):
            if key not in os.environ:
                devices.append(f"-U{key}")
                continue
            source = Path(os.environ[key]).resolve()
            if not (source / "CMakeLists.txt").is_file():
                raise RuntimeError(f"{key} must point to a C++ SDK checkout")
            devices.append(f"-D{key}:PATH={source}")
        subprocess.run(
            [
                "cmake",
                "-S",
                "native",
                "-B",
                str(build),
                "-DCMAKE_BUILD_TYPE=Release",
                f"-DPython_EXECUTABLE={sys.executable}",
                f"-Dpybind11_DIR={pybind11.get_cmake_dir()}",
                f"-DTRANSPORT_CPP={cpp}",
                *devices,
                f"-DMODULE_OUTPUT={output}",
            ],
            check=True,
        )
        subprocess.run(
            [
                "cmake",
                "--build",
                str(build),
                "--config",
                "Release",
                "--target",
                "_native",
                "--parallel",
                str(self.parallel or 4),
            ],
            check=True,
        )


setup(
    ext_modules=[Extension("linkerbot_transport._native", sources=[])],
    cmdclass={"build_ext": BuildNative, "sdist": SourceDistribution},
)
