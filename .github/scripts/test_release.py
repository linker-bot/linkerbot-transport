"""Offline checks for promotion of the exact tested wheel set."""

import io
import tarfile
import tempfile
import unittest
import zipfile
from contextlib import chdir, redirect_stdout
from pathlib import Path

import release

VERSION = "2.0.0"
STEM = f"linkerbot_transport-{VERSION}"
METADATA = f"Name: linkerbot-transport\nVersion: {VERSION}\nRequires-Python: >=3.10\n"


def write_wheel(path, tag, metadata=METADATA):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(f"{STEM}.dist-info/METADATA", metadata)
        z.writestr(f"{STEM}.dist-info/WHEEL", f"Root-Is-Purelib: false\nTag: {tag}\n")
        suffix = "pyd" if tag.endswith("win_amd64") else "so"
        z.writestr(f"linkerbot_transport/_native.cp.{suffix}", b"test")


class CandidateTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(chdir(tmp))
        dist = Path("dist")
        dist.mkdir()
        with tarfile.open(dist / f"{STEM}.tar.gz", "w:gz") as archive:
            info = tarfile.TarInfo(f"{STEM}/PKG-INFO")
            info.size = len(METADATA)
            archive.addfile(info, io.BytesIO(METADATA.encode()))
            for sdk in ("transport", "hand", "arm"):
                archive.addfile(
                    tarfile.TarInfo(f"{STEM}/native/{sdk}-cpp/CMakeLists.txt")
                )
        for py in ("cp310", "cp311", "cp312", "cp313", "cp314"):
            for platform in (
                "manylinux_2_28_x86_64",
                "manylinux_2_28_aarch64",
                "win_amd64",
            ):
                tag = f"{py}-{py}-{platform}"
                write_wheel(dist / f"{STEM}-{tag}.whl", tag)
        self.tag = "cp312-cp312-manylinux_2_28_aarch64"
        self.wheel = dist / f"{STEM}-{self.tag}.whl"

    def test_promotion_binds_the_commit_and_every_byte(self):
        with redirect_stdout(io.StringIO()):
            release.seal(VERSION, "tested")
        release.verify(VERSION, "tested")
        with self.assertRaisesRegex(SystemExit, "revision"):
            release.verify(VERSION, "other")
        with zipfile.ZipFile(self.wheel, "a") as z:
            z.writestr("extra", b"changed")
        with self.assertRaisesRegex(SystemExit, "digest"):
            release.verify(VERSION, "tested")

    def test_same_count_with_unrepaired_wheel_fails(self):
        self.wheel.rename(str(self.wheel).replace("manylinux_2_28", "linux"))
        with self.assertRaisesRegex(SystemExit, "Missing"):
            release.validate(VERSION)

    def test_renamed_wheel_must_match_its_internal_tags(self):
        write_wheel(self.wheel, self.tag.replace("aarch64", "x86_64"))
        with self.assertRaisesRegex(SystemExit, "tag mismatch"):
            release.validate(VERSION)

    def test_one_inconsistent_dependency_rejects_the_batch(self):
        write_wheel(self.wheel, self.tag, METADATA + "Requires-Dist: extra-dep\n")
        with self.assertRaisesRegex(SystemExit, "dependencies differ"):
            release.validate(VERSION)
