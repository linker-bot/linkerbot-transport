"""Validate distribution files and prepare GitHub release metadata."""

from __future__ import annotations

import email
import hashlib
import json
import os
import re
import sys
import tarfile
import time
import zipfile
from datetime import date
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

import tomllib
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

DIST = os.environ["DIST_NAME"]
OUTPUT = Path(os.environ["RUNNER_TEMP"]) / "release"
CANDIDATE = Path("candidate.json")
PLATFORMS = ("manylinux_2_28_x86_64", "manylinux_2_28_aarch64", "win_amd64")
VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:\.post(?:0|[1-9][0-9]*))?"


def require(ok: bool, message: str) -> None:
    if not ok:
        raise SystemExit(message)


def release_notes(version: str) -> str:
    sections = re.split(
        r"^##[ \t]+", Path("CHANGELOG.md").read_text(), flags=re.MULTILINE
    )
    tag = re.escape(version)
    heading = (
        rf"(?:\[{tag}\]|{tag})[ \t]+(?:-|—)[ \t]+([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})"
    )
    matches = []
    for section in sections[1:]:
        title, _, body = section.partition("\n")
        match = re.fullmatch(heading, title.strip())
        if match:
            date.fromisoformat(match[1])
            matches.append(body.strip())
    require(
        len(matches) == 1 and bool(matches[0]),
        f"Expected one dated CHANGELOG entry for {version}",
    )
    return matches[0] + "\n"


def prepare() -> None:
    project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
    version = project["version"]
    require(project["name"] == DIST, f"Expected distribution name {DIST}")
    require(bool(re.fullmatch(VERSION, version)), "Expected X.Y.Z or X.Y.Z.postN")
    notes = release_notes(version)
    if os.environ["GITHUB_EVENT_NAME"] == "push":
        require(
            os.environ["GITHUB_REF"] == f"refs/tags/{version}",
            "Tag does not match project version",
        )
        OUTPUT.mkdir(parents=True, exist_ok=True)
        (OUTPUT / "notes.md").write_text(notes)
        preflight(version)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as out:
        print(f"version={version}", file=out)


def archives(version: str) -> dict[Path, str]:
    """Require exactly one source and all supported CPython/ABI/platform pairs."""
    stem = canonicalize_name(DIST).replace("-", "_") + "-" + version
    tags = [
        f"cp3{n}-cp3{n}-{platform}" for n in range(10, 15) for platform in PLATFORMS
    ]
    expected = {Path("dist", f"{stem}-{tag}.whl"): tag for tag in tags}
    expected[Path("dist", f"{stem}.tar.gz")] = ""
    actual = set(Path("dist").iterdir())
    require(
        actual == expected.keys(),
        f"Missing: {sorted(expected.keys() - actual)}; unexpected: {sorted(actual - expected.keys())}",
    )
    return expected


def wheel_metadata(path: Path, tag: str) -> bytes:
    with zipfile.ZipFile(path) as z:
        (name,) = (n for n in z.namelist() if n.endswith(".dist-info/METADATA"))
        wheel = email.message_from_bytes(
            z.read(name.removesuffix("METADATA") + "WHEEL")
        )
        require(
            wheel.get_all("Tag") == [tag] and wheel["Root-Is-Purelib"] == "false",
            f"Native wheel tag mismatch: {path}",
        )
        suffix = ".pyd" if tag.endswith("-win_amd64") else ".so"
        require(
            any(
                n.startswith("linkerbot_transport/_native.") and n.endswith(suffix)
                for n in z.namelist()
            ),
            f"No native module: {path}",
        )
        return z.read(name)


def source_metadata(path: Path) -> bytes:
    root = path.name.removesuffix(".tar.gz")
    with tarfile.open(path) as t:
        for sdk in ("transport", "arm", "hand"):
            require(
                f"{root}/native/{sdk}-cpp/CMakeLists.txt" in t.getnames(),
                f"Missing {sdk} C++ sources in {path}",
            )
        stream = t.extractfile(f"{root}/PKG-INFO")
        if stream is None:
            raise SystemExit("Missing PKG-INFO in sdist")
        return stream.read()


def validate(version: str) -> None:
    dependencies = set()
    for path, tag in archives(version).items():
        raw = wheel_metadata(path, tag) if tag else source_metadata(path)
        meta = email.message_from_bytes(raw)
        require(
            canonicalize_name(meta["Name"]) == DIST and meta["Version"] == version,
            f"Package metadata mismatch: {path}",
        )
        require(
            not any(
                host in raw.lower()
                for host in (b"gitea.linkerhub.work", b"git.linkerhub.work")
            ),
            "Internal host in public package metadata",
        )
        requires = frozenset(Requirement(s) for s in meta.get_all("Requires-Dist", []))
        require(not any(r.url for r in requires), f"Direct URL dependency in {path}")
        dependencies.add((meta["Requires-Python"], requires))
    require(len(dependencies) == 1, "Distribution dependencies differ")


def candidate(version: str, commit: str) -> dict:
    validate(version)
    return {"commit": commit, "version": version, "sha256": digests(version)}


def seal(version: str, commit: str) -> None:
    manifest = json.dumps(candidate(version, commit), indent=2, sort_keys=True)
    CANDIDATE.write_text(manifest + "\n")
    print(manifest)


def verify(version: str, commit: str) -> None:
    require(
        json.loads(CANDIDATE.read_text()) == candidate(version, commit),
        "Candidate revision or SHA-256 digest mismatch",
    )


def read_pypi(version: str) -> dict[str, str | None] | None:
    try:
        with urlopen(
            f"https://pypi.org/pypi/{DIST}/{version}/json", timeout=10
        ) as reply:
            return {
                row["filename"]: None if row["yanked"] else row["digests"]["sha256"]
                for row in json.load(reply)["urls"]
            }
    except HTTPError as e:
        if e.code == 404:
            return None
        raise


def preflight(version: str) -> None:
    require(read_pypi(version) is None, f"{DIST} {version} already exists on PyPI")


def digests(version: str) -> dict[str, str]:
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in archives(version)
    }


def verify_pypi(version: str) -> None:
    want = digests(version)
    for attempt in range(12):
        found = read_pypi(version)
        if found == want:
            return
        if found is not None and any(
            want.get(name) != digest or not digest for name, digest in found.items()
        ):
            raise SystemExit(
                "PyPI contains unexpected or yanked artifacts; do not republish"
            )
        if attempt < 11:
            time.sleep(5)
    raise SystemExit("PyPI verification incomplete; do not republish")


def check_release(path: str, version: str) -> None:
    release = json.loads(Path(path).read_text())
    want = digests(version)
    assets = release["assets"]
    found = {
        asset["name"]: asset["digest"]
        for asset in assets
        if asset["state"] == "uploaded"
    }
    require(
        release["tag_name"] == version and not release["prerelease"],
        "Unexpected GitHub Release",
    )
    require(
        len(assets) == len(want)
        and found == {n: f"sha256:{h}" for n, h in want.items()},
        "GitHub Release assets differ from the approved build",
    )


if __name__ == "__main__":
    command, *args = sys.argv[1:]
    {
        "prepare": prepare,
        "validate": validate,
        "seal": seal,
        "verify": verify,
        "preflight": preflight,
        "verify-pypi": verify_pypi,
        "check-release": check_release,
    }[command](*args)
