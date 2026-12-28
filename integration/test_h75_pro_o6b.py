"""Run explicitly with the pinned Arm and Hand test fixtures on PYTHONPATH."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from uuid import uuid4

import pytest
from linkerbot_arm import PollingPlan
from linkerbot_hand import DeviceConfig, HandDevice, HandSide, TransportKind
from test_pro_control import drive_bus
from tests.hand.api_v1.runtime.hop_six_fake import HOPSixScript
from tests.hand.api_v1.runtime.o30_classic_fake import ClassicO30Transport

from integration.devices import CANPeer
from linkerbot_transport.can import CANTransport

# drive_bus is imported directly, outside the Arm suite's pytest fixtures.
pytest_plugins = ("tests.hand.api_v1.runtime.conftest",)


class Fingers:
    """Bridge the existing Hand protocol fixture to the shared CAN peer."""

    def __init__(self, wire):
        self.wire = wire

    def respond(self, message):
        if message.arbitration_id != 0x28:
            return ()
        assert not message.is_fd and not message.bitrate_switch
        replies = []
        self.wire.emit = replies.append
        self.wire.send(message).result(timeout=1)
        return replies


@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.usefixtures("native_cycle_timer")
def test_shared_pro_o6b(side):
    channel = f"joint-pro-{uuid4()}"
    start = [0.2, 0.3 if side == "left" else -0.3, 0.2, -0.3, 0.2, -0.2, 0.15]
    script = HOPSixScript("O6", HandSide(side), 0x28, "TSSP_HWK")
    script.device_uid = f"LHO6B 01.4-00P6-{side[0].upper()}-B-3-A"
    with (
        drive_bus(
            side, start, acknowledge_targets=side == "left", channel=channel
        ) as rig,
        closing(ClassicO30Transport(script)) as wire,
    ):
        arm, _, sent, _ = rig
        wire.open()
        hand = HandDevice(
            model="O6B",
            side=side,
            transport=CANTransport(channel, "virtual"),
            config=DeviceConfig(hop_request_id=0x028, hop_transport=TransportKind.CAN),
        )
        with (
            closing(CANPeer("virtual", channel, Fingers(wire))),
            closing(hand.open()),
            ThreadPoolExecutor(1) as pool,
        ):
            assert hand.get_device_info(timeout=1).product_code == script.device_uid
            arm.start_polling(PollingPlan(joint_state_hz=70, temperature_hz=5))
            arm.enable()
            goal = start.copy()
            goal[0] += 0.04
            sent.clear()
            before = arm.get_snapshot().snapshot_sequence
            arm.move_j(goal, blocking=False, max_velocity=0.06)
            assert sent.wait(2)
            target = (123, 115, 105, 122, 45, 100)
            force = pool.submit(hand.get_force, "fn", timeout=2)
            hand.set_angles(target).wait(timeout=1)
            assert hand.get_angles(timeout=1).raw == target
            assert len(force.result(2).fields[0].raw) == 5
            arm.wait_motion_done()
            assert arm.get_snapshot().snapshot_sequence > before
            assert arm.get_angles() == pytest.approx(goal, abs=1e-7)
            arm.disable()
