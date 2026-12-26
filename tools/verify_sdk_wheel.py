"""Verify the installed SDKs together on two isolated virtual CAN channels."""

import argparse
import math
import os
import subprocess
import sys
import uuid
from contextlib import ExitStack
from importlib import import_module
from importlib.metadata import distribution, version
from importlib.util import find_spec
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]


def run(*args):
    subprocess.run([sys.executable, "-I", *args], check=True)


def check_virtual_buses(*, kinetix):
    # Synthetic device identities must not read or add real calibration data.
    with (
        TemporaryDirectory(prefix="linkerbot-wheel-") as config,
        patch.dict(os.environ, {"XDG_CONFIG_HOME": config, "APPDATA": config}),
    ):
        _check_public_devices(kinetix=kinetix)


def _check_public_devices(*, kinetix):
    from linkerbot_arm import A7
    from linkerbot_hand import HandDevice

    from linkerbot_transport import _native
    from linkerbot_transport.can import CANTransport

    # Use only the virtual wire fixtures, never the source SDK packages.
    fixtures = run_path(str(root / "integration/devices.py"))
    peer_type = fixtures["CANPeer"]

    class SharedWire:
        def __init__(self, side, marker):
            self.hand = fixtures["HandWire"]("left", marker)
            self.arm = fixtures["ArmWire"](side, marker / 1000)

        def respond(self, message):
            if message.arbitration_id == self.hand.arbitration_id:
                return self.hand.respond(message)
            return self.arm.respond(message)

    with ExitStack() as stack:
        channels = []
        for side, first in (("left", 61), ("right", 51)):
            channel = f"wheel-{uuid.uuid4().hex}"
            peer = peer_type("virtual", channel, SharedWire(side, first))
            stack.callback(peer.close)
            # Unlike a planned motion this read needs no optional Pinocchio.
            arm = stack.enter_context(A7(side, channel, "virtual"))
            hand = HandDevice(
                model="L6", side="left", transport=CANTransport(channel, "virtual")
            )
            stack.callback(hand.close)
            hand.open()
            assert isinstance(hand._runtime._device, _native.HandRuntime)
            assert isinstance(arm._can_dispatcher._device, _native.ArmDevice)
            channels.append((arm, hand, first))

        for arm, hand, first in channels:
            assert abs(arm.get_angles()[0] - first / 1000) < 1e-3
            assert hand.get_angles(timeout=2).raw == (first,) * 6
            hand.set_angles((first + 1,) * 6).wait(timeout=2)
            assert hand.get_angles(timeout=2).raw == (first + 1,) * 6
            hand.close()
            assert abs(arm.get_angles()[0] - first / 1000) < 1e-3

    if kinetix:
        assert find_spec("pinocchio") is not None, (
            f"Pinocchio unavailable for {kinetix} check"
        )
        rig = fixtures["FourDevices"](
            "virtual", [f"wheel-{uuid.uuid4().hex}" for _ in range(4)]
        )
        try:
            rig.open()
            rig.command_and_observe()
            for side in ("left", "right"):
                arm = rig.devices[f"{side}_arm"]
                assert isinstance(arm._can_dispatcher._device, _native.ArmDevice)
                first = arm.forward_kinematics([0.0] * 7).to_list()
                second = arm.forward_kinematics([0.0, 0.1] + [0.0] * 5).to_list()
                assert len(first) == len(second) == 6
                assert all(math.isfinite(value) for value in (*first, *second))
                assert math.dist(first, second) > 1e-4
        finally:
            rig.close()
        print(f"Verified forward kinematics for both installed A7 sides ({kinetix})")
    else:
        print("Verified base SDKs; Arm [kinetix] is an optional separate check")


def install_wheels(*, with_kinetix):
    wheels = []
    for package in ("linkerbot_arm", "linkerbot_hand"):
        matches = list((root / ".verify-wheels").glob(f"{package}-*-py3-none-any.whl"))
        if len(matches) != 1:
            raise SystemExit(
                f"Expected one reviewed {package} wheel, got {len(matches)}"
            )
        extra = "[kinetix]" if with_kinetix and package == "linkerbot_arm" else ""
        wheels.append(f"{matches[0]}{extra}")

    transport = version("linkerbot-transport")
    # pip skips a rebuilt wheel when its version is already installed. Replace
    # just the two candidates, then let pip resolve any missing dependencies.
    run(
        "-m",
        "pip",
        "install",
        "--only-binary=:all:",
        "--force-reinstall",
        "--no-deps",
        *wheels,
    )
    run("-m", "pip", "install", "--only-binary=:all:", *wheels)
    assert version("linkerbot-transport") == transport


def check_wheels(*, kinetix):
    run("-m", "pip", "check")
    run(str(root / "tools/check_installed.py"))
    for package in ("linkerbot_arm", "linkerbot_hand"):
        installed = Path(import_module(package).__file__).resolve()
        assert installed.is_relative_to(Path(sys.prefix))
    arm_dist = distribution("linkerbot-arm")
    urdfs = [file for file in arm_dist.files if file.suffix == ".urdf"]
    assert len(urdfs) == 8 and all(file.locate().read_bytes() for file in urdfs), urdfs
    print("Verified eight installed URDFs")
    check_virtual_buses(kinetix=kinetix)
    print("Verified three installed SDKs on two virtual CAN channels")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--with-kinetix",
        action="store_true",
        help="Install and exercise the Arm kinetix extra",
    )
    mode.add_argument(
        "--with-kinetix-on-cp312",
        action="store_true",
        help="Install and exercise the Arm kinetix extra only on CPython 3.12",
    )
    mode.add_argument(
        "--with-system-kinetix",
        action="store_true",
        help="Exercise kinematics using a preinstalled compatible Pinocchio",
    )
    parser.add_argument(
        "--check-installed", action="store_true", help=argparse.SUPPRESS
    )
    args = parser.parse_args()
    pip_extra = args.with_kinetix or (
        args.with_kinetix_on_cp312 and sys.version_info[:2] == (3, 12)
    )
    kinetix = None
    if pip_extra:
        kinetix = "pip [kinetix]"
    elif args.with_system_kinetix:
        kinetix = "system Pinocchio"
    if args.check_installed:
        check_wheels(kinetix=kinetix)
        return
    install_wheels(with_kinetix=pip_extra)
    # A fresh interpreter processes the .pth files just installed by cmeel.
    forwarded = ()
    if pip_extra:
        forwarded = ("--with-kinetix",)
    elif args.with_system_kinetix:
        forwarded = ("--with-system-kinetix",)
    run(str(Path(__file__).resolve()), "--check-installed", *forwarded)


if __name__ == "__main__":
    main()
