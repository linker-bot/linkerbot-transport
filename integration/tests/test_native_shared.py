"""End-to-end virtual devices sharing one native classic CAN channel."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from functools import partial

import pytest

from integration import devices
from integration.devices import FourDevices


def test_native_two_arms_two_hands_share_one_channel(monkeypatch):
    from linkerbot_hand import HandError

    from linkerbot_transport import native

    monkeypatch.delenv("LINKERBOT_TRANSPORT_BACKEND", raising=False)
    # Give the intentionally delayed transaction a response window longer
    # than the arm polling period. The API timeout alone does not change it.
    monkeypatch.setattr(
        devices,
        "DeviceConfig",
        partial(devices.DeviceConfig, transaction_timeout_s=2.0),
    )
    buses = []
    open_bus = native.open_bus

    def record_bus(**options):
        bus = open_bus(**options)
        buses.append(bus)
        return bus

    monkeypatch.setattr(native, "open_bus", record_bus)
    channel = "shared-" + uuid.uuid4().hex
    rig = FourDevices("virtual", [channel] * 4)
    try:
        rig.open()
        assert len(buses) == 1
        rig.command_and_observe()
        # Withhold a real protocol response. Neither the writer nor another
        # device's receive path should be waiting for this hand's reply.
        hand = rig.devices["left_hand"]
        peer = rig.peers["left_hand"]
        hand.stop_polling()
        peer.hold_next_reply(b"\x01")
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(hand.get_angles, timeout=3)
            try:
                assert peer.reply_held.wait(1)
                rig.command_and_observe(
                    ("left_arm", "right_arm", "right_hand"), round_number=1
                )
                assert not pending.done()
            finally:
                peer.reply_gate.set()
            assert pending.result(timeout=3).raw == (30,) * 6
        rig.restart("left_arm")
        rig.command_and_observe(round_number=2)
        # A refused reset must preserve the requesting hand as well as its peers.
        with pytest.raises(HandError, match="reset requires"):
            hand.recover(timeout=3)
        rig.command_and_observe(round_number=3)
        rig.restart("left_hand")
        rig.command_and_observe(round_number=4)
        assert len(buses) == 1
    finally:
        rig.close()


@pytest.mark.parametrize("arm_first", [True, False])
def test_native_p7_and_hop_request_collision_is_rejected_before_tx(
    monkeypatch, arm_first
):
    from contextlib import closing

    import can
    from linkerbot_arm import ValidationError as ArmValidationError
    from linkerbot_arm._transport.can import ManagedCANDispatcher
    from linkerbot_hand.runtime._clock import SystemClock
    from linkerbot_hand.runtime._native_binding import NativeBinding

    from linkerbot_transport import ValidationError
    from linkerbot_transport.can import CANTransport

    monkeypatch.delenv("LINKERBOT_TRANSPORT_BACKEND", raising=False)
    name = "conflict-" + uuid.uuid4().hex

    def arm():
        return ManagedCANDispatcher(name, "virtual", "p7", "right")

    # Reply 0x433 would not overlap any P7 routes, but the request ID is motor 51.
    hand = NativeBinding(
        CANTransport(name, "virtual"),
        endpoint_id=("o30", 0x33, 0x433),
        fifo_capacity=256,
        join_timeout_s=2,
        clock=SystemClock(),
    )
    with (
        can.Bus(channel=name, interface="virtual", ignore_config=True) as peer,
        closing(hand),
    ):
        if arm_first:
            with arm():
                with pytest.raises(ValidationError, match="transmit ID 0x33"):
                    hand.open()
            hand.open()
        else:
            hand.open()
            with pytest.raises(ArmValidationError, match="transmit ID 0x33"):
                with arm():
                    pytest.fail("conflicting arm opened")
        assert hand.get_health().connected
        assert peer.recv(timeout=0) is None
        hand.close()
        with arm():
            pass
