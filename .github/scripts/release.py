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
from packaging.utils import (
    canonicalize_name,
    parse_sdist_filename,
    parse_wheel_filename,
)

DIST = os.environ["DIST_NAME"]
OUTPUT = Path(os.environ["RUNNER_TEMP"]) / "release"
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
    if os.environ["GITHUB_EVENT_NAME"] == "push":
        require(
            os.environ["GITHUB_REF"] == f"refs/tags/{version}",
            "Tag does not match project version",
        )
        OUTPUT.mkdir(parents=True, exist_ok=True)
        (OUTPUT / "notes.md").write_text(release_notes(version))
        preflight(version)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as out:
        print(f"version={version}", file=out)


def archives() -> tuple[Path, Path]:
    dist = Path("dist")
    wheels, sources = list(dist.glob("*.whl")), list(dist.glob("*.tar.gz"))
    require(
        len(wheels) == len(sources) == 1 and len(list(dist.iterdir())) == 2,
        "Expected one wheel and one sdist",
    )
    return wheels[0], sources[0]


def validate(version: str) -> None:
    wheel, source = archives()
    with zipfile.ZipFile(wheel) as z:
        (name,) = (n for n in z.namelist() if n.endswith(".dist-info/METADATA"))
        wheel_meta = z.read(name)
    with tarfile.open(source) as t:
        (info,) = (
            m for m in t if m.name.count("/") == 1 and m.name.endswith("/PKG-INFO")
        )
        stream = t.extractfile(info)
        if stream is None:
            raise SystemExit("Missing PKG-INFO in sdist")
        source_meta = stream.read()
    expected = canonicalize_name(DIST), version
    for raw, parsed in [
        (wheel_meta, parse_wheel_filename(wheel.name)),
        (source_meta, parse_sdist_filename(source.name)),
    ]:
        meta = email.message_from_bytes(raw)
        require(
            (canonicalize_name(meta["Name"]), meta["Version"]) == expected,
            "Package metadata mismatch",
        )
        require((parsed[0], str(parsed[1])) == expected, "Package filename mismatch")
        require(
            not any(
                host in raw.lower()
                for host in (b"gitea.linkerhub.work", b"git.linkerhub.work")
            ),
            "Internal host in public package metadata",
        )
        for value in meta.get_all("Requires-Dist", []):
            require(not Requirement(value).url, f"Direct URL dependency in {DIST}")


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


def digests() -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in archives()}


def verify_pypi(version: str) -> None:
    want = digests()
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
    want = digests()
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
        "preflight": preflight,
        "verify-pypi": verify_pypi,
        "check-release": check_release,
    }[command](*args)
