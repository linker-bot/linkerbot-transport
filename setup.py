"""Build all SDK bindings from local checkouts or a self-contained sdist."""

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


def sdk_source(name):
    key = f"LINKERBOT_{name.upper()}_CPP"
    if key in os.environ:
        source = Path(os.environ[key]).resolve()
        if not (source / "CMakeLists.txt").is_file():
            raise RuntimeError(f"{key} must point to a C++ SDK checkout")
        return source
    for candidate in (
        root / "native" / f"{name}-cpp",
        root.parent / f"linkerbot-{name}-cpp",
        root.parent / f"linkerbot-{name}-cpp-sdk",
    ):
        if (candidate / "CMakeLists.txt").is_file():
            return candidate
    raise RuntimeError(f"Set {key} to a linkerbot-{name}-cpp checkout")


def bundle_sdk(name, destination):
    source = sdk_source(name)
    # Do not ship build trees, tests, private checkouts or untracked local code.
    patterns = ["src/**/*.cpp", "src/**/*.hpp", "include/**/*.hpp"]
    if name != "arm":
        patterns += ["cmake/*.cmake", "cmake/*.cmake.in"]
    if name == "transport":
        patterns.append("compat/*.hpp")
    files = {Path("CMakeLists.txt"), Path("LICENSE")}
    if name != "arm":
        files.add(Path("NOTICE"))
    tracked = None
    if (source / ".git").exists():
        tracked = set(
            subprocess.check_output(["git", "ls-files", "-z"], cwd=source)
            .decode("utf-8")
            .split("\0")
        )
    for pattern in patterns:
        for path in source.glob(pattern):
            relative = path.relative_to(source)
            if tracked is not None and relative.as_posix() not in tracked:
                continue
            if any(part.startswith(".") for part in relative.parts):
                continue
            files.add(relative)
    for relative in sorted(files):
        path = source / relative
        if not path.is_file() or path.resolve() != path:
            raise RuntimeError(f"Missing or linked SDK source: {path}")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


class SourceDistribution(sdist):
    def make_release_tree(self, base_dir, files):
        super().make_release_tree(base_dir, files)
        for name in ("transport", "hand", "arm"):
            bundle_sdk(name, Path(base_dir) / "native" / f"{name}-cpp")


class BuildNative(build_ext):
    def build_extension(self, ext):
        import pybind11

        cpp = sdk_source("transport")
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
        for name in ("hand", "arm"):
            key = f"LINKERBOT_{name.upper()}_CPP"
            if key not in os.environ:
                devices.append(f"-U{key}")
                continue
            source = sdk_source(name)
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
