"""Two independent buses, each with one A7 Lite and the same left L6 address."""

import struct
import uuid
from contextlib import ExitStack

import can
import pytest

from integration.devices import CANPeer, HandWire, wait_until


class _SharedWire(HandWire):
    def __init__(self, first_id, marker):
        super().__init__("left", marker)
        self.first_id = first_id
        self.marker = marker

    def respond(self, message):
        data = bytes(message.data)
        if not message.is_extended_id:
            if (
                message.arbitration_id == self.arbitration_id
                and len(data) == 2
                and 0xB1 <= data[0] <= 0xB5
                and data[1] == 0xC6
            ):
                return tuple(
                    can.Message(
                        arbitration_id=self.arbitration_id,
                        is_extended_id=False,
                        data=bytes([data[0], row << 4])
                        + bytes([self.marker + data[0] - 0xB1, row]) * 3,
                    )
                    for row in reversed(range(12))
                )
            return super().respond(message)

        mid = message.arbitration_id & 255
        axis = mid - self.first_id
        assert 0 <= axis < 7
        kind = message.arbitration_id >> 24
        reply = mid << 8 | 0xFD
        if kind == 17:
            reply |= 17 << 24
            payload = data[:4] + struct.pack("<f", 0.0)
        else:
            assert kind == 24 and data == bytes.fromhex("0102030405060000")
            reply |= 2 << 24
            payload = struct.pack(">4H", 32768 + self.marker + axis, 32767, 32767, 250)
        return (can.Message(arbitration_id=reply, is_extended_id=True, data=payload),)


def test_shared_a7lite_and_two_left_l6(monkeypatch):
    from linkerbot_arm import A7lite
    from linkerbot_arm import PollingPlan as ArmPlan
    from linkerbot_hand import (
        DeviceConfig,
        DiscoveryChannel,
        DiscoveryConfig,
        HandDevice,
        PollingPlan,
        TransportKind,
        discover_hands,
    )

    from linkerbot_transport import _native, native
    from linkerbot_transport.can import CANTransport

    monkeypatch.delenv("LINKERBOT_TRANSPORT_BACKEND", raising=False)
    opened = []
    open_bus = native.open_bus

    def record_bus(**options):
        opened.append(options["channel"])
        return open_bus(**options)

    monkeypatch.setattr(native, "open_bus", record_bus)
    with ExitStack() as stack:

        def open_hand(channel, candidate=None):
            if candidate is None:
                hand = HandDevice(
                    model="L6",
                    side="left",
                    transport=CANTransport(channel, "virtual"),
                    config=DeviceConfig(auto_reconnect=False),
                )
            else:
                hand = candidate.create_hand_device()
            hand.open()
            stack.callback(hand.close)
            assert isinstance(hand._runtime._device, _native.HandRuntime)
            hand.start_polling(PollingPlan(angles_hz=30, force_fn_hz=10))
            return hand

        rigs = []
        for side, mid, marker in (("right", 51, 21), ("left", 61, 93)):
            channel = "lite-" + uuid.uuid4().hex
            peer = CANPeer("virtual", channel, _SharedWire(mid, marker))
            stack.callback(peer.close)
            arm = A7lite(side, channel, "virtual")
            stack.callback(arm.close)
            assert isinstance(arm._can_dispatcher._device, _native.ArmDevice)
            arm.start_polling(ArmPlan(joint_state_hz=50))
            rigs.append((channel, peer, arm, open_hand(channel)))

        for _, peer, arm, hand in rigs:
            marker = peer.wire.marker
            wait_until(lambda: hand.get_snapshot().force is not None)
            expected = tuple(
                tuple(v for row in range(12) for v in (marker + finger, row) * 3)
                for finger in range(5)
            )
            assert tuple(map(tuple, hand.get_snapshot().force.fn.raw)) == expected
            angles = tuple(marker + n for n in range(6))
            hand.set_angles(angles).wait(timeout=2)
            wait_until(lambda: hand.get_snapshot().angles.raw == angles)
            assert peer.command_log() == (angles,)
            assert arm.get_angles() == pytest.approx(
                [(32768 + marker + n) / 65535 * 25.14 - 12.57 for n in range(7)]
            )

        channel, peer, arm, hand = rigs[0]
        hand.close()

        def count_queries():
            with peer.lock:
                return sum(
                    n for (cid, _), n in peer.requests.items() if cid >> 24 == 24
                )

        before = count_queries()
        wait_until(lambda: count_queries() >= before + 7)

        class VirtualWire:
            def list_channels(self, config):
                return (
                    DiscoveryChannel(
                        "socketcan", channel, TransportKind.CAN, 1_000_000
                    ),
                )

            def create_transport(self, selected, wire_protocol):
                return CANTransport(selected.name, "virtual")

        candidate = discover_hands(
            DiscoveryConfig(response_timeout_s=0.05), source=VirtualWire()
        ).require_one()
        assert isinstance(candidate._native_candidate, _native.HandDiscoveryCandidate)
        replacement = open_hand(channel, candidate)
        wait_until(lambda: replacement.get_snapshot().force is not None)
        assert replacement.get_angles(timeout=2).raw == peer.wire.angles
        assert rigs[1][3].get_angles(timeout=2).raw == rigs[1][1].wire.angles
        assert sorted(opened) == sorted(rig[0] for rig in rigs)
