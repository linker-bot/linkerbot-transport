"""Exercise the shared C++ CAN runtime through Python devices and a virtual peer."""

import gc
import threading
import weakref
from contextlib import ExitStack
from types import SimpleNamespace

import can
import pytest

from linkerbot_transport import _native, _native_tx, native
from linkerbot_transport.can import CANRouteKey, CANTransport, SendOutcome
from linkerbot_transport.contracts import TransportState
from linkerbot_transport.errors import (
    ClosedError,
    QueueFullError,
    TimeoutError,
    TransportError,
    ValidationError,
)

requires_arm_cycle = pytest.mark.skipif(
    not hasattr(_native, "ArmCycle"), reason="requires native Arm bindings"
)
requires_hand_cycle = pytest.mark.skipif(
    not hasattr(_native, "HandCycle"), reason="requires native Hand bindings"
)


def frame(identifier):
    return can.Message(
        arbitration_id=identifier,
        is_extended_id=identifier > 0x7FF,
        data=[identifier & 0xFF],
    )


def receive_id(peer):
    message = peer.recv(timeout=1)
    assert message is not None
    return message.arbitration_id


@pytest.fixture
def channel(request, monkeypatch):
    name = request.node.name
    buses = []
    open_bus = native.open_bus

    def track_open(**kwargs):
        bus = open_bus(**kwargs)
        buses.append(bus)
        return bus

    monkeypatch.setattr(native, "open_bus", track_open)
    with can.Bus(channel=name, interface="virtual", ignore_config=True) as peer:
        with ExitStack() as stack:

            def attach(identity, *, capacity=16, period=0, **settings):
                device = native.NativeDevice(
                    CANTransport(name, "virtual", **settings),
                    identity=identity,
                    arm=identity == "arm",
                    send_period_s=period,
                    fifo_capacity=capacity,
                    join_timeout_s=2,
                )
                stack.callback(device.close)
                device.open()
                return device

            yield attach, buses, peer


def test_native_batch_snapshots_each_yield_before_advancing(channel):
    attach, _, peer = channel
    device = attach("hand")
    message = frame(1)

    def reuse(values):
        for value in values:
            message.data[0] = value
            yield message

    with pytest.raises(ValidationError):
        device.tx.submit_fifo_batch(reuse(range(33)), endpoint_id="hand")
    sent = device.tx.submit_fifo_batch(reuse([7, 8, 9]), endpoint_id="hand")
    sent.result(timeout=1)
    assert [peer.recv(timeout=1).data[0] for _ in range(3)] == [7, 8, 9]
    assert peer.recv(timeout=0) is None


def test_native_receive_budget_and_event_order_within_one_coarse_tick(monkeypatch):
    # Python still reads 100.000 while the native counter has advanced 9 ms.
    monkeypatch.setattr(_native_tx, "_COARSE_CLOCK", True)
    monkeypatch.setattr(_native_tx, "_OFFSET", 90.0)
    monkeypatch.setattr(_native_tx, "time", SimpleNamespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(_native_tx, "_native", SimpleNamespace(now=lambda: 10.009))

    def receive(deadline):
        assert deadline == pytest.approx(10.014, abs=1e-9)
        return None

    inbox = SimpleNamespace(health=lambda: (False, 1), receive=receive)
    route = native._Subscription(inbox, [CANRouteKey(40, False)], None, False)
    assert _native_tx.python_time(10.008) < _native_tx.monotonic()
    with pytest.raises(TimeoutError):
        route.receive(timeout_s=0.005)


def test_native_shared_bus_routes_masked_and_exact_replies_across_device_close(channel):
    attach, buses, peer = channel
    arm = attach("arm")
    hand = attach("hand")
    assert len(buses) == 1
    available = threading.Event()
    arm_key = CANRouteKey(0x5600, True)
    arm_rx = arm.subscribe_routes(
        [arm_key], queue_capacity=2, on_available=available.set, extended_mask=0xFF00
    )
    hand_key = CANRouteKey(0x28, False)
    hand_rx = hand.subscribe_routes([hand_key], queue_capacity=2)
    with pytest.raises(ValidationError):
        hand.subscribe_routes([CANRouteKey(0x12356A7, True)], queue_capacity=2)

    peer.send(frame(0x28))
    peer.send(frame(0x12356A7))
    assert available.wait(1)
    reply = arm_rx.receive(timeout_s=1)
    assert reply.route_key == arm_key
    assert reply.message.arbitration_id == 0x12356A7
    assert hand_rx.receive(timeout_s=1).route_key == hand_key
    assert arm_rx.try_receive() is None
    arm.tx.submit_fifo(frame(0x21), endpoint_id="arm").result(timeout=1)
    assert receive_id(peer) == 0x21
    health = hand.get_health()
    assert health.last_successful_tx_s is not None
    assert health.last_successful_rx_s is not None
    assert (health.tx_frames, health.routed_rx_frames) == (1, 2)

    arm.close()
    with pytest.raises(ClosedError):
        arm_rx.try_receive()
    hand.tx.submit_fifo(frame(0x22), endpoint_id="hand").result(timeout=1)
    assert receive_id(peer) == 0x22
    peer.send(frame(0x28))
    assert hand_rx.receive(timeout_s=1).generation == health.generation
    assert len(buses) == 1


@requires_arm_cycle
def test_native_lite_backlog_yields_one_slot_without_stalling_peers(channel):
    attach, _buses, peer = channel
    arm = attach("arm")
    arm.subscribe_routes(
        [CANRouteKey(0x3300, True), CANRouteKey(0x3400, True)], extended_mask=0xFF00
    )
    cycle = _native.ArmCycle(arm._require_open(), "a7_lite", [0x3300, 0x3400])
    try:
        due = _native.now() + 0.01
        first, second = 0x1800FD33, 0x1800FD34
        payload = bytes.fromhex("0102030405060000")
        cycle.replace(
            1,
            [
                (51, 0.05, due, (first, True, payload, 0), "lite", False),
                (52, 0.05, due, (second, True, payload, 0), "lite", False),
            ],
        )
        for _ in range(2):
            assert receive_id(peer) == first
            assert receive_id(peer) == second
            peer.send(can.Message(arbitration_id=0x020034FD, data=bytes(8)))
        # Axis 51 has not replied. It yields once, then probes again even
        # though both replies are still missing. Axis 52 keeps its cadence.
        assert receive_id(peer) == second
        assert receive_id(peer) == first
    finally:
        cycle.stop()


@requires_arm_cycle
def test_native_lite_drops_stale_read_before_the_next_axis_slot(channel):
    attach, _buses, peer = channel
    arm = attach("arm")
    arm.subscribe_routes([CANRouteKey(0x3300, True)], extended_mask=0xFF00)
    cycle = _native.ArmCycle(arm._require_open(), "a7_lite", [0x3300])
    try:
        # Model a delayed wake 75 ms before the next 700 ms poll. A stale
        # read would create a second, closely spaced read at the next tick.
        query = (0x1800FD33, True, bytes.fromhex("0102030405060000"), 0)
        cycle.replace(1, [(51, 0.7, _native.now() - 0.625, query, "lite", False)])
        assert peer.recv(0.03) is None
        assert receive_id(peer) == query[0]
        assert peer.recv(0.03) is None
    finally:
        cycle.stop()


@requires_arm_cycle
def test_native_lite_delayed_wrap_keeps_earlier_axis_ahead_of_next_tick(channel):
    attach, _buses, peer = channel
    arm = attach("arm", period=0.005)
    ids = [0x3300, 0x3900]
    arm.subscribe_routes([CANRouteKey(i, True) for i in ids], extended_mask=0xFF00)
    cycle = _native.ArmCycle(arm._require_open(), "a7_lite", ids)
    try:
        # At entry J1 is due, J7 from the prior period is still valid.
        # FIFO must receive J7 first even though it was listed last.
        now = _native.now()
        payload = bytes.fromhex("0102030405060000")
        cycle.replace(
            1,
            [
                (51, 0.7, now, (0x1800FD33, True, payload, 0), "lite", False),
                (57, 0.7, now - 0.1, (0x1800FD39, True, payload, 0), "lite", False),
            ],
        )
        assert receive_id(peer) == 0x1800FD39
        assert receive_id(peer) == 0x1800FD33
        assert peer.recv(0.02) is None
    finally:
        cycle.stop()


@requires_arm_cycle
def test_lite_delayed_grid_recovers_without_bursting_or_shifting_phase(channel):
    attach, _, peer = channel
    arm = attach("arm")
    ids = [0x3300, 0x3400, 0x3500]
    arm.subscribe_routes([CANRouteKey(i, True) for i in ids], extended_mask=0xFF00)
    cycle = _native.ArmCycle(arm._require_open(), "a7_lite", ids)
    try:
        # The first two ticks are overdue. The third is still 160 ms away.
        cycle.grid(_native.now() - 0.24, 0.6, [51, 52, 53], False)
        cycle.replace(
            1,
            [
                (i, 0.6, 0, (0x1800FD00 + i, True, bytes(8), 0), "lite", True)
                for i in (51, 52, 53)
            ],
        )
        assert receive_id(peer) == 0x1800FD33
        # Without this reply the same-axis guard must skip the next tick.
        peer.send(can.Message(arbitration_id=0x020033FD, data=bytes(8)))
        assert peer.recv(0.05) is None
        assert receive_id(peer) == 0x1800FD34
        assert receive_id(peer) == 0x1800FD35
        # Return to the original grid, not a new epoch after the last send.
        following = peer.recv(0.28)
        assert following is not None and following.arbitration_id == 0x1800FD33
    finally:
        cycle.stop()


@requires_arm_cycle
def test_lite_delayed_read_skips_close_repeat_but_recovers_lost_reply(channel):
    attach, _buses, peer = channel
    arm = attach("arm")
    arm.subscribe_routes([CANRouteKey(0x3900, True)], extended_mask=0xFF00)
    cycle = _native.ArmCycle(arm._require_open(), "a7_lite", [0x3900])
    try:
        # The first read runs 60% of a period late. Withhold its reply;
        # the next tick is too close, but the following one must still probe.
        query = (0x1800FD39, True, bytes.fromhex("0102030405060000"), 0)
        cycle.replace(1, [(57, 0.2, _native.now() - 0.12, query, "lite", False)])
        assert receive_id(peer) == query[0]
        assert peer.recv(0.15) is None
        assert receive_id(peer) == query[0]
        stats = cycle.poll_stats()[57]
        assert stats["too_close"] == 1
        assert stats["expired"] == stats["enqueue_failed"] == 0
    finally:
        cycle.stop()


@requires_arm_cycle
def test_stopping_arm_cycle_revokes_queued_direct_motion_only(channel):
    attach, _, peer = channel
    arm = attach("arm", period=3600)
    hand = attach("hand")
    arm.tx.submit_fifo(frame(1), endpoint_id="arm")
    assert receive_id(peer) == 1
    cycle = _native.ArmCycle(arm._require_open(), "a7_lite", [0x3300])
    packet = (0x1200FD33, True, bytes(8), 0)
    queued = _native.Ticket()
    try:
        cycle.before_direct()
        assert cycle.submit_direct(
            [51], False, queued, [packet], 0, "", 0, None, None, False
        )
        cycle.after_direct([(51, packet)], queued)
        assert not queued.completed()
        other = hand.tx.submit_fifo(frame(40), endpoint_id="hand")
    finally:
        cycle.stop()

    assert queued.completed() and queued.result()[0] == "cancelled"
    assert receive_id(peer) == 40
    assert other.result(timeout=1).outcome is SendOutcome.DISPATCHED


def test_native_arm_final_cooldown_leaves_writer_available_to_hand(channel):
    attach, _, peer = channel
    # A deliberately long period lets device close end the cooldown deterministically.
    arm = attach("arm", period=3600)
    hand = attach("hand")
    cooling = arm.tx.submit_fifo(frame(1), endpoint_id="arm")
    assert receive_id(peer) == 1
    hand.tx.submit_fifo(frame(2), endpoint_id="hand").result(timeout=1)
    assert receive_id(peer) == 2
    assert not cooling.done()
    assert arm.get_arbiter_health().in_flight
    assert arm.get_arbiter_health().in_flight_frames == 1
    assert hand.get_arbiter_health().in_flight_frames == 0
    arm.close()
    assert cooling.result(timeout=1).outcome == SendOutcome.DISPATCHED


def test_native_slow_send_isolates_admission_and_cancels_only_selected_work(
    channel, monkeypatch
):
    attach, buses, peer = channel
    arm = attach("arm", capacity=3)
    hand = attach("hand", capacity=1)
    other_hand = attach("other-hand", capacity=1)
    entered, release = threading.Event(), threading.Event()
    send = buses[0].send

    def gated_send(message, **kwargs):
        if message.arbitration_id == 1:
            entered.set()
            assert release.wait(3)
        return send(message, **kwargs)

    monkeypatch.setattr(buses[0], "send", gated_send)
    try:
        active = arm.tx.submit_fifo_batch((frame(1), frame(2)), endpoint_id="arm")
        assert entered.wait(1)
        assert arm.get_arbiter_health().in_flight_frames == 2
        assert hand.get_arbiter_health().in_flight_frames == 0
        motion = arm.tx.submit_fifo_batch((frame(3), frame(4)), endpoint_id="arm")
        read = arm.tx.submit_fifo(frame(5), endpoint_id="arm")
        with pytest.raises(QueueFullError):
            arm.tx.submit_fifo(frame(6), endpoint_id="arm")
        assert arm.get_arbiter_health().pending_fifo == 3

        # Hands share a request budget. A two-frame batch consumes one request.
        request = hand.tx.submit_fifo_batch((frame(7), frame(8)), endpoint_id="hand")
        with pytest.raises(QueueFullError):
            other_hand.tx.submit_fifo(frame(9), endpoint_id="other-hand")
        key = dict(endpoint_id="hand", command_family=("angles", 1))
        old = hand.tx.submit_latest((frame(10), frame(11)), **key)
        middle = hand.tx.replace_latest_if_pending(frame(11), **key)
        assert old.result(timeout=1).outcome == SendOutcome.SUPERSEDED
        # Retiring the superseded future must not retire the still-live key.
        key["command_family"] = tuple(["angles", 1])
        newest = hand.tx.replace_latest_if_pending((frame(12), frame(13)), **key)
        assert middle.result(timeout=1).outcome == SendOutcome.SUPERSEDED
        with pytest.raises(ValidationError):
            hand.recover()
        assert hand.get_arbiter_health().pending_latest == 1

        stopped = TransportError("stop arm motion")
        count = arm.tx.cancel_endpoint(
            "arm", stopped, receipts=[active, motion, motion, request], wait=False
        )
        assert count == 1
        assert motion.exception(timeout=1) is stopped
        assert motion.claimed_at_s is None
        assert arm.get_arbiter_health().pending_fifo == 1
        with pytest.raises(TimeoutError):
            arm.tx.cancel_endpoint("arm", stopped, receipts=[active], timeout_s=0)
    finally:
        release.set()

    for receipt in (active, request, read, newest):
        assert receipt.result(timeout=1).outcome == SendOutcome.DISPATCHED
    assert active.sent_frames == 2
    # Round-robin switches domains at batch boundaries, preserving the arm read.
    assert [receive_id(peer) for _ in range(7)] == [1, 2, 7, 8, 5, 12, 13]
    assert peer.recv(timeout=0) is None
    assert hand.tx.replace_latest_if_pending((frame(14),), **key) is None


@pytest.mark.parametrize("period", [0, 0.0003])
def test_native_batch_failure_reports_only_the_accepted_prefix(
    channel, monkeypatch, period
):
    attach, buses, peer = channel
    arm = attach("arm", period=period)
    hand = attach("hand")
    send = buses[0].send

    def fail_second(message, **kwargs):
        if message.arbitration_id == 2:
            raise can.CanOperationError("second frame rejected")
        return send(message, **kwargs)

    monkeypatch.setattr(buses[0], "send", fail_second)
    batch = arm.tx.submit_fifo_batch((frame(1), frame(2), frame(3)), endpoint_id="arm")
    with pytest.raises(TransportError, match="second frame rejected") as failure:
        batch.result(timeout=1)
    assert batch.outcome == SendOutcome.FAILED
    assert batch.sent_frames == failure.value.sent_frames == 1
    assert arm.get_arbiter_health().failed == 1
    hand.tx.submit_fifo(frame(4), endpoint_id="hand").result(timeout=1)
    assert [receive_id(peer), receive_id(peer)] == [1, 4]
    assert peer.recv(timeout=0) is None


@pytest.mark.parametrize(
    "settings", [{"bitrate": 500_000}, {"receive_own_messages": True}]
)
def test_native_conflicting_settings_are_rejected_until_the_last_close(
    channel, settings
):
    attach, buses, _ = channel
    arm = attach("arm")
    with pytest.raises(ValidationError):
        attach("hand", **settings)
    assert arm.get_health().connected
    assert len(buses) == 1
    arm.close()
    assert attach("hand", **settings).get_health().connected
    assert len(buses) == 2


def test_native_recovery_requires_arm_detach_and_does_not_replay_traffic(channel):
    attach, buses, peer = channel
    hand = attach("hand")
    arm = attach("arm")
    key = CANRouteKey(0x28, False)
    old = hand.subscribe_routes([key], queue_capacity=1)
    generation = hand.get_health().generation
    with pytest.raises(ValidationError, match="reset requires"):
        hand.check_recovery_allowed()
    with pytest.raises(ValidationError):
        hand.recover()
    assert len(buses) == 1
    peer.send(frame(0x28))
    assert old.receive(timeout_s=1).generation == generation
    hand.tx.submit_fifo(frame(0x29), endpoint_id="hand").result(timeout=1)
    assert receive_id(peer) == 0x29

    arm.close()
    hand.check_recovery_allowed()
    hand.recover()
    assert len(buses) == 2
    assert hand.get_health().generation == generation + 1
    with pytest.raises(ClosedError):
        old.try_receive()
    fresh = hand.subscribe_routes([key], queue_capacity=1)
    peer.send(frame(0x28))
    assert fresh.receive(timeout_s=1).generation == generation + 1
    assert peer.recv(timeout=0) is None
    sent = hand.tx.submit_fifo(frame(0x2A), endpoint_id="hand")
    assert sent.result(timeout=1).generation == generation + 1
    assert receive_id(peer) == 0x2A


def test_native_callback_failure_does_not_lose_accepted_receipts(channel, monkeypatch):
    from linkerbot_transport._native_tx import _Receipt

    attach, _, peer = channel
    arm = attach("arm")
    publish = _Receipt.publish
    attempts = []

    def interrupt_once(receipt, result):
        attempts.append(receipt)
        if len(attempts) == 1:
            raise MemoryError("transient result allocation failure")
        publish(receipt, result)
        if len(attempts) == 2:
            raise SystemExit("callback failed after completion")

    def broken_handler(*args):
        raise RuntimeError("notification log sink failed")

    monkeypatch.setattr(native._LOG, "exception", broken_handler)
    monkeypatch.setattr(_Receipt, "publish", interrupt_once)
    a = arm.tx.submit_fifo(frame(1), endpoint_id="arm")
    assert a.result(timeout=1).generation == a.generation
    b = arm.tx.submit_fifo(frame(2), endpoint_id="arm")
    assert b.result(timeout=1).accepted_at_s == b.accepted_at_s
    assert attempts == [a, a, b]
    assert [receive_id(peer), receive_id(peer)] == [1, 2]
    assert peer.recv(timeout=0) is None


def test_native_failed_receipt_callback_can_wait_on_an_outcome_reader(
    channel, monkeypatch
):
    attach, buses, _ = channel
    arm = attach("arm")
    release = threading.Event()
    finished = threading.Event()
    observations = []
    readers = []

    def fail_send(*args, **kwargs):
        if not release.wait(2):
            raise AssertionError("test never released the send")
        raise OSError("injected send error")

    def callback(receipt):
        outcome_read = threading.Event()

        def read():
            observations.append(receipt.outcome)
            outcome_read.set()

        thread = threading.Thread(target=read)
        readers.append(thread)
        thread.start()
        observations.append(outcome_read.wait(0.3))
        finished.set()

    monkeypatch.setattr(buses[0], "send", fail_send)
    receipt = arm.tx.submit_fifo(frame(1), endpoint_id="arm")
    receipt.add_done_callback(callback)
    release.set()
    with pytest.raises(TransportError, match="injected send error"):
        receipt.result(timeout=1)
    assert finished.wait(1)
    readers[0].join(1)
    assert observations == [SendOutcome.FAILED, True]


def test_native_cycle_callback_abort_does_not_stop_receipts(channel, monkeypatch):
    attach, _, peer = channel
    arm = attach("arm")
    notified = threading.Event()

    def interrupt():
        if not notified.is_set():
            notified.set()
            raise SystemExit("injected cycle callback abort")

    # Do not delegate unhandled thread exceptions to the test runner.
    monkeypatch.setattr(threading, "excepthook", lambda _: None)
    arm._cycle_notify = interrupt
    arm._require_open().signal().notify()
    assert notified.wait(1)
    receipt = arm.tx.submit_fifo(frame(7), endpoint_id="arm")
    assert receipt.result(timeout=0.5).outcome == SendOutcome.DISPATCHED
    assert receive_id(peer) == 7


def test_native_drain_waits_for_unpublished_receipts(channel, monkeypatch):
    from linkerbot_transport._native_tx import _Receipt

    attach, _, peer = channel
    arm = attach("arm")
    hand = attach("hand")
    publish = _Receipt.publish
    entered = threading.Event()
    release = threading.Event()

    def hold_once(receipt, result):
        if not entered.is_set():
            entered.set()
            assert release.wait(2)
        publish(receipt, result)

    monkeypatch.setattr(_Receipt, "publish", hold_once)
    try:
        delayed = arm.tx.submit_fifo(frame(1), endpoint_id="arm")
        assert entered.wait(1)
        hand.tx.submit_fifo(frame(2), endpoint_id="hand").result(timeout=1)
        assert [receive_id(peer), receive_id(peer)] == [1, 2]
        with pytest.raises(TimeoutError):
            arm.stop_admission_and_drain(timeout_s=0.01)
        assert not delayed.done()
    finally:
        release.set()
    assert delayed.result(timeout=1).outcome == SendOutcome.DISPATCHED


def test_native_retries_failed_startup_rollback_before_a_new_open(channel, monkeypatch):
    attach, _, _ = channel
    original = native.open_bus
    attempts = []

    class PartialBus:
        def shutdown(self):
            attempts.append("close")
            if attempts.count("close") == 1:
                raise OSError("unavailable")

    def fail_once(**kwargs):
        attempts.append("open")
        if len(attempts) == 1:
            error = OSError("partial open")
            error._failed_bus = PartialBus()
            raise error
        return original(**kwargs)

    monkeypatch.setattr(native, "open_bus", fail_once)
    with pytest.raises(TransportError):
        attach("arm")
    assert attach("hand", bitrate=500_000).get_health().connected
    assert attempts == ["open", "close", "close", "open"]


def test_native_rejects_unmapped_custom_error_limit(monkeypatch):
    from linkerbot_transport.errors import UnsupportedOperationError

    monkeypatch.setenv("LINKERBOT_TRANSPORT_BACKEND", "native")
    with pytest.raises(UnsupportedOperationError):
        native.native_enabled(
            CANTransport("unused", "virtual", max_consecutive_errors=2)
        )


def test_native_device_health_requires_rebind_on_sibling_reset(channel):
    attach, buses, _ = channel
    first, second = attach("hand"), attach("other-hand")
    first.recover()
    assert first.get_health().connected
    assert not second.get_health().connected
    assert not second.get_arbiter_health().running
    second.recover()
    assert second.get_health().connected
    assert first.get_health().connected
    assert len(buses) == 2


@pytest.mark.parametrize(
    "owner", ["session", pytest.param("hand_cycle", marks=requires_hand_cycle)]
)
def test_native_last_handle_destructor_releases_gil(owner):
    import subprocess
    import sys
    import textwrap

    # A reader waiting to regain the GIL must be able to leave a blocking
    # driver call when the last raw session is collected without explicit close.
    subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                """
                from linkerbot_transport import _native
                import sys, threading, time

                entered = threading.Event()
                closed = threading.Event()
                class Driver:
                    def read(self):
                        entered.set()
                        time.sleep(0.01)
                    def close(self):
                        closed.set()

                profile = _native.Profile("virtual", "destructor", 1000000,
                    "test", "hand", False, 0, _native.Domain(10, False))
                session = profile.open(Driver)
                assert entered.wait(2)
                if sys.argv[1] == "hand_cycle":
                    inbox = session.subscribe([(0x28, 0x7ff, False)], 16)
                    cycle = _native.HandCycle(session, inbox, .010)
                    del session, inbox, cycle
                else:
                    del session
                assert closed.wait(2)
                """
            ),
            owner,
        ],
        timeout=6,
        check=True,
    )


def test_native_close_retains_health_without_counting_peer_traffic(channel):
    attach, _, peer = channel
    arm, hand = attach("arm"), attach("hand")
    arm.tx.submit_fifo(frame(1), endpoint_id="arm").result(timeout=1)
    assert receive_id(peer) == 1
    generation = arm.get_health().generation
    arm.close()
    hand.tx.submit_fifo(frame(2), endpoint_id="hand").result(timeout=1)
    health = arm.get_health()
    assert health.state is TransportState.CLOSED
    assert health.generation == generation
    assert health.tx_frames == 1
    arbiter = arm.get_arbiter_health()
    assert not arbiter.running and not arbiter.in_flight
    assert arbiter.generation == generation
    assert arbiter.dispatched == arbiter.accepted == 1
    arm.open()
    assert arm.get_health().connected
    assert arm.get_arbiter_health().running


def test_native_failed_health_snapshot_does_not_prevent_close(channel, monkeypatch):
    attach, buses, _ = channel
    arm = attach("arm")

    def fail():
        raise ClosedError("profile unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(arm, "get_health", fail)
        arm.close()
    assert arm not in native._ACTIVE
    arm.open()
    assert len(buses) == 2
    assert arm.get_health().connected


def test_native_invalid_dlc_does_not_become_valid_feedback(channel):
    attach, _, peer = channel
    arm = attach("arm")
    route = arm.subscribe_routes([CANRouteKey(i, False) for i in (1, 2)])
    bad = frame(1)
    bad.dlc = 2
    peer.send(bad)
    peer.send(frame(2))
    assert route.receive(timeout_s=1).message.arbitration_id == 2
    assert arm.get_health().rx_frames == 1


def test_native_observer_does_not_take_over_primary_route(channel):
    attach, _, peer = channel
    arm = attach("arm")
    keys = [CANRouteKey(61, False)]
    primary = arm.subscribe_routes(keys)
    observer = arm.subscribe_routes(keys, observe=True)
    peer.send(frame(61))
    assert primary.receive(timeout_s=1).message.arbitration_id == 61
    assert observer.receive(timeout_s=1).message.arbitration_id == 61
    observer.close()
    peer.send(frame(61))
    assert primary.receive(timeout_s=1).message.arbitration_id == 61


def test_native_observer_notifies_without_traffic_on_its_primary_routes(channel):
    attach, _, peer = channel
    owner = attach("arm")
    watcher = attach("hand")
    keys = [CANRouteKey(61, False)]
    primary = owner.subscribe_routes(keys)
    available = threading.Event()
    observer = watcher.subscribe_routes(keys, observe=True, on_available=available.set)
    for _ in range(2):
        peer.send(frame(61))
        assert primary.receive(timeout_s=1).message.arbitration_id == 61
        assert available.wait(1)
        assert observer.receive(timeout_s=1).message.arbitration_id == 61
        available.clear()
    observer.close()
    assert available.wait(1)


def test_native_rejects_invalid_classic_tx_flags(channel):
    attach, _, peer = channel
    arm = attach("arm")
    bad = frame(1)
    bad.error_state_indicator = True
    with pytest.raises(ValidationError):
        arm.tx.submit_fifo(bad, endpoint_id="arm")
    assert peer.recv(timeout=0) is None


def test_native_receive_error_limit_faults_whole_channel(channel):
    attach, _, peer = channel
    arm, hand = attach("arm"), attach("hand")
    route = arm.subscribe_routes([CANRouteKey(1, False)])
    for _ in range(10):
        peer.send(can.Message(is_error_frame=True, is_extended_id=False))
    with pytest.raises(ClosedError):
        route.receive(timeout_s=2)
    for device in (arm, hand):
        health = device.get_health()
        assert health.state is TransportState.FAULTED
        assert "CAN receive error frame" in health.last_error
        assert health.consecutive_errors == 10
        assert health.rx_frames == 0
        assert not device.get_arbiter_health().running


def test_native_thread_creation_failure_releases_channel(channel, monkeypatch):
    attach, buses, _ = channel

    def fail(**options):
        raise RuntimeError("thread allocation failed")

    with monkeypatch.context() as patch:
        patch.setattr(native, "WorkerThread", fail)
        with pytest.raises(RuntimeError, match="allocation failed"):
            attach("hand")
    assert attach("hand", capacity=3).get_health().connected
    assert len(buses) == 2


@pytest.mark.parametrize("delayed_bootstrap", [False, True])
def test_interrupted_notifier_cannot_observe_reopen(
    channel, monkeypatch, delayed_bootstrap
):
    attach, _, _ = channel
    device = attach("hand")
    device.close()
    start = threading.Thread.start
    workers = []
    stale = threading.Event()

    def interrupt(worker):
        if not worker.name.startswith("LinkerbotNative-"):
            return start(worker)
        workers.append(worker)
        if not delayed_bootstrap:
            start(worker)
        raise KeyboardInterrupt("interrupted startup")

    def check_owner():
        if threading.current_thread() is workers[0]:
            stale.set()

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", interrupt)
        with pytest.raises(KeyboardInterrupt):
            device.open()
    old = workers[0]
    assert not old.is_alive()
    device._cycle_notify = check_owner
    device.open()
    if delayed_bootstrap:
        old.start()
        old.join(1)
    assert not old.is_alive()
    assert not stale.is_set()
    assert device.get_health().connected


def test_close_deadline_includes_wait_for_device_ownership(channel):
    attach, _, _ = channel
    device = attach("hand")
    held, release = threading.Event(), threading.Event()

    def busy():
        with device._lifecycle:
            held.set()
            release.wait(2)

    owner = threading.Thread(target=busy)
    owner.start()
    try:
        assert held.wait(1)
        with pytest.raises(TimeoutError):
            device._close_until(_native_tx.monotonic() + 0.02)
    finally:
        release.set()
        owner.join(1)
    device.close()
    assert device.get_health().state is TransportState.CLOSED


def test_interrupted_close_does_not_retire_a_running_callback(channel, monkeypatch):
    attach, _, peer = channel
    device = attach("hand")
    worker = device._thread
    entered, release = threading.Event(), threading.Event()

    def callback():
        entered.set()
        release.wait(3)

    def interrupt(timeout):
        raise KeyboardInterrupt

    device.subscribe_routes([CANRouteKey(1, False)], on_available=callback)
    peer.send(frame(1))
    try:
        assert entered.wait(1)
        with monkeypatch.context() as patch:
            patch.setattr(worker.exited, "wait", interrupt)
            with pytest.raises(KeyboardInterrupt):
                device.close()
        # Interrupted joins can make is_alive report false before cleanup.
        with monkeypatch.context() as patch:
            patch.setattr(worker, "is_alive", lambda: False)
            device._timeout = 0.02
            with pytest.raises(TimeoutError):
                device.close()
            assert device.get_health().state is TransportState.CLOSING
    finally:
        release.set()
        device._timeout = 2
    device.close()
    assert worker.exited.is_set()
    device.open()
    assert device.get_health().connected


def test_native_observes_late_registration_without_another_completion(
    channel, monkeypatch
):
    attach, buses, peer = channel
    device = attach("hand")
    first = device.tx.submit_fifo(frame(20), endpoint_id="hand")
    first.result(timeout=1)
    assert receive_id(peer) == 20
    gate, entered = threading.Event(), threading.Event()
    send = buses[0].send

    def pause(message, **kwargs):
        entered.set()
        assert gate.wait(3)
        return send(message, **kwargs)

    monkeypatch.setattr(buses[0], "send", pause)
    try:
        pending = device.tx.submit_fifo(frame(21), endpoint_id="hand")
        assert entered.wait(1)
        following = device.tx.submit_fifo(frame(22), endpoint_id="hand")
        with device._lock:
            # Even when a scan just found no new results, observing an
            # already-completed ticket must not wait for the next write.
            assert not device.tx.collect()
            late = device.tx.observe(first.ticket)
        assert late.result(timeout=1).outcome is SendOutcome.DISPATCHED
    finally:
        gate.set()
    assert pending.result(timeout=1).outcome is SendOutcome.DISPATCHED
    assert following.result(timeout=1).outcome is SendOutcome.DISPATCHED


@pytest.mark.parametrize("replace", [True, False])
def test_single_tail_completion_skips_unrelated_fifo(channel, monkeypatch, replace):
    attach, _, peer = channel
    arm = attach("arm", period=3600, capacity=64)
    arm.tx.submit_fifo(frame(1), endpoint_id="arm")
    assert receive_id(peer) == 1
    error = ClosedError("cancelled")
    with arm._lock:
        for i in range(32):
            arm.tx.submit_fifo(frame(2 + i), endpoint_id="arm")
        latest = dict(endpoint_id="arm", command_family="angles")
        tail = arm.tx.submit_latest(frame(40), **latest)
        assert not arm.tx.collect()
        collect = _native.Ticket.completed_results
        sizes = []

        def measured(pending, limit=0):
            sizes.append(len(pending))
            return collect(pending, limit)

        monkeypatch.setattr(_native.Ticket, "completed_results", staticmethod(measured))
        if replace:
            arm.tx.replace_latest_if_pending(frame(41), **latest)
        else:
            arm.tx.cancel_endpoint("arm", error, receipts=[tail], wait=False)
    if replace:
        assert tail.result(timeout=1).outcome is SendOutcome.SUPERSEDED
    else:
        assert tail.exception(timeout=1) is error
    assert sizes[0] == 1


def test_native_completion_during_collection_cannot_hide_older_result(
    channel, monkeypatch
):
    attach, _, peer = channel
    arm = attach("arm", period=3600)
    arm.tx.submit_fifo(frame(1), endpoint_id="arm")
    assert receive_id(peer) == 1
    error = ClosedError("cancelled")
    with arm._lock:
        earlier, later = [
            arm.tx.submit_fifo(frame(i), endpoint_id="arm") for i in (2, 3)
        ]
        assert not arm.tx.collect()
        collect = _native.Ticket.completed_results
        raced = False

        def during_scan(pending, limit=0):
            nonlocal raced
            if not raced:
                raced = True
                # This completion is earlier in the dictionary, but occurs
                # after the worker sampled the revision for the later one.
                arm.tx.cancel_endpoint("arm", error, receipts=[earlier], wait=False)
            return collect(pending, limit)

        monkeypatch.setattr(
            _native.Ticket, "completed_results", staticmethod(during_scan)
        )
        arm.tx.cancel_endpoint("arm", error, receipts=[later], wait=False)
    assert earlier.exception(timeout=1) is error
    assert later.exception(timeout=1) is error
    assert raced


def test_cancelled_ticket_and_duplicate_observer_publish_behind_cooling_head(
    channel, monkeypatch
):
    attach, _, peer = channel
    arm = attach("arm", period=3600)
    head = arm.tx.submit_fifo(frame(1), endpoint_id="arm")
    assert receive_id(peer) == 1
    error = ClosedError("cancelled")
    with arm._lock:
        tail = arm.tx.submit_fifo(frame(2), endpoint_id="arm")
        duplicate = arm.tx.observe(tail.ticket)
        following = arm.tx.submit_fifo(frame(3), endpoint_id="arm")
        original = tail.publish

        def interrupt_once(result):
            monkeypatch.setattr(tail, "publish", original)
            raise RuntimeError("interrupted conversion")

        monkeypatch.setattr(tail, "publish", interrupt_once)
        assert not arm.tx.collect()
        assert (
            arm.tx.cancel_endpoint("arm", error, receipts=[tail, duplicate], wait=False)
            == 1
        )
    assert duplicate.exception(timeout=1) is error
    assert tail.exception(timeout=1) is error
    assert not head.done() and not following.done()
    assert peer.recv(timeout=0) is None


def test_idle_notifier_releases_published_receipts_and_closed_routes(channel):
    attach, _, _ = channel
    device = attach("hand")
    dropped, released = threading.Event(), threading.Event()
    with device._lock:
        route = device.subscribe_routes([CANRouteKey(2, False)])
        receipt = device.tx.submit_fifo(frame(1), endpoint_id="hand")
        weakref.finalize(route, dropped.set)
        weakref.finalize(receipt, released.set)
        route.close()
        del receipt, route
    gc.collect()
    assert dropped.wait(1) and released.wait(1)
    assert device.get_health().connected


def test_notifier_closing_itself_drains_terminal_tickets(channel):
    attach, _, peer = channel
    arm = attach("arm", period=3600)
    cooling = arm.tx.submit_fifo(frame(1), endpoint_id="arm")
    assert receive_id(peer) == 1
    worker = arm._thread
    arm.subscribe_routes([CANRouteKey(2, False)], on_available=arm.close)
    peer.send(frame(2))
    assert worker.wait_exited(1)
    assert cooling.result(timeout=1).outcome is SendOutcome.DISPATCHED


def test_native_last_close_can_retry_driver_shutdown(channel, monkeypatch):
    attach, buses, _ = channel
    arm = attach("arm")

    def fail():
        raise OSError("retry shutdown")

    with monkeypatch.context() as patch:
        patch.setattr(buses[0], "shutdown", fail)
        with pytest.raises(TransportError):
            arm.close()
        assert arm.get_health().state is TransportState.CLOSING
    arm.close()
    assert arm.get_health().state is TransportState.CLOSED
    assert attach("hand").get_health().connected
    assert len(buses) == 2


def test_native_callback_can_close_during_external_join(channel, monkeypatch):
    attach, _, peer = channel
    hand, arm = attach("hand"), attach("arm")
    entered = threading.Event()
    joining = threading.Event()
    finished = threading.Event()

    def callback():
        entered.set()
        if joining.wait(2):
            hand.close()
            finished.set()

    wait_exited = hand._thread.wait_exited

    def observe_join(timeout):
        joining.set()
        return wait_exited(timeout)

    monkeypatch.setattr(hand._thread, "wait_exited", observe_join)
    hand._timeout = 0.5
    hand.subscribe_routes([CANRouteKey(1, False)], on_available=callback)
    peer.send(frame(1))
    assert entered.wait(1)
    hand.close()
    assert finished.is_set()
    assert hand.get_health().state is TransportState.CLOSED
    assert arm.get_health().connected
    hand.open()
    assert hand.get_health().connected


@pytest.mark.parametrize(
    "periodic",
    [
        pytest.param(False, id="queued"),
        pytest.param(
            True,
            id="periodic",
            marks=pytest.mark.skipif(
                not all(hasattr(_native, name) for name in ("ArmCycle", "HandCycle")),
                reason="requires native Arm and Hand bindings",
            ),
        ),
    ],
)
def test_shared_driver_keeps_both_endpoints_running_while_python_holds_gil(
    monkeypatch, periodic
):
    """The native loopback, TX scheduling and RX timestamps must not enter Python."""
    import ctypes
    import sys

    if sys.platform == "win32":
        pause, delay = ctypes.PyDLL("kernel32").Sleep, 300
    else:
        pause, delay = ctypes.PyDLL(None).usleep, 300_000

    monkeypatch.setattr(
        native, "open_bus", lambda **kw: pytest.fail("Python bus opened")
    )
    with ExitStack() as stack:
        streams = []
        for identity, identifier, count, period in (
            ("arm", 51, 8, 0.01),
            ("hand", 40, 4, 0.012),
        ):
            device = native.NativeDevice(
                CANTransport("shared", "fake"),
                identity=identity,
                arm=identity == "arm",
                send_period_s=period,
                fifo_capacity=32,
                join_timeout_s=2,
            )
            device.open()
            stack.callback(device.close)
            inbox = device.subscribe_routes([CANRouteKey(identifier, False)])
            streams.append((device, inbox, identifier, count, identity))
        if periodic:
            # No pre-filled FIFO. Each new sample requires a native timer tick
            # and both hand stages must receive a response before completing.
            (arm, feedback, *_), (hand, route, *_) = streams
            arm_cycle = _native.ArmCycle(arm._require_open(), "p7", [51])
            stack.callback(arm_cycle.stop)
            hand_cycle = hand.hand_cycle(0.004, route)
            stack.callback(hand_cycle.stop)
            query = (51, False, bytes([8]), 0)
            arm_cycle.replace(
                1, [(51, 0.02, _native.now() + 0.02, query, "register", False)]
            )
            stage = ([frame(40)], 0, 0.1, [(40, False, b"", b"")])
            hand_cycle.set_poll("angles", 0.02, [stage, stage])
            hand_cycle.resume()
            start = _native_tx.monotonic()
            pause(delay)
            end = _native_tx.monotonic()
            hand_cycle.pause()
            arm_cycle.stop()
            ticks = []
            while (packet := feedback.try_receive()) is not None:
                if start < packet.received_at_s < end:
                    ticks.append(packet.received_at_s)
            samples = []
            while (event := hand_cycle.take()) is not None:
                assert event[:4] == ("angles", 0, "ok", 2)
                if start < event[4] <= event[5] < end:
                    samples.append(event[5])
            # Leave headroom for the host scheduler, including Windows.
            assert len(ticks) >= 4 and len(samples) >= 4
            return
        tickets = [
            device.tx.submit_fifo_batch(
                tuple(frame(identifier) for _ in range(count)),
                endpoint_id=identity,
                request_interval_s=0.012 if identity == "hand" else 0,
            )
            for device, _, identifier, count, identity in streams
        ]
        start = _native_tx.monotonic()
        pause(delay)  # PyDLL retains the GIL for the whole call.
        end = _native_tx.monotonic()
        for (device, inbox, identifier, count, _), ticket in zip(streams, tickets):
            ticket.result(timeout=1)
            replies = [inbox.receive(timeout_s=1) for _ in range(count)]
            assert all(reply.message.arbitration_id == identifier for reply in replies)
            assert start < replies[-1].received_at_s < end
            assert inbox.try_receive() is None
            assert device.get_health().tx_frames == 12


def _cycle_reply(data):
    return can.Message(arbitration_id=0x28, is_extended_id=False, data=data)


def _next_event(cycle):
    cycle.wait(1)
    event = cycle.take()
    assert event is not None
    return event


@requires_hand_cycle
def test_native_hand_cycle_can_stop_before_first_resume(channel):
    attach, _buses, peer = channel
    device = attach("hand")
    route = device.subscribe_routes([CANRouteKey(0x28, False)])
    # A rejected configuration stops the new worker before it ever receives work.
    for _ in range(128):
        cycle = device.hand_cycle(0.004, route)
        cycle.stop()
    peer.send(_cycle_reply([0x12]))
    assert route.receive(timeout_s=1).message.data == b"\x12"


@requires_hand_cycle
def test_native_route_handoff_wakes_only_current_consumer(channel):
    attach, _buses, peer = channel
    device = attach("hand")
    available = threading.Event()
    route = device.subscribe_routes(
        [CANRouteKey(0x28, False)], on_available=available.set
    )
    cycle = device.hand_cycle(0.004, route)
    try:
        signal = device._require_open().signal()
        cycle.resume()
        revision = signal.revision()
        assert cycle.command(1, [([frame(0x10)], 0, 0, [])], False)
        assert receive_id(peer) == 0x10
        assert _next_event(cycle)[2] == "dispatched"
        assert _next_event(cycle)[2] == "ok"
        peer.send(_cycle_reply([0x11]))
        assert _next_event(cycle)[2] == "inbound"
        assert signal.revision() == revision
        cycle.pause()
        peer.send(_cycle_reply([0x12]))
        assert available.wait(1)
        assert route.receive(timeout_s=1).message.data == b"\x12"
    finally:
        cycle.stop()


@requires_hand_cycle
def test_native_l6_echo_cannot_publish_the_requested_pose(channel):
    attach, _buses, peer = channel
    device = attach("hand", receive_own_messages=True)
    route = device.subscribe_routes([CANRouteKey(0x28, False)])
    cycle = device.hand_cycle(0.004, route)
    try:
        assert cycle.l6_command(1, [10] * 6, 0.25, 0.005, True)
        cycle.resume()
        assert receive_id(peer) == 0x28
        assert _next_event(cycle)[2] == "dispatched"
        peer.send(_cycle_reply([1, 2, 3, 4, 5, 6, 7]))
        assert _next_event(cycle)[-1] == (bytes(range(2, 8)), True, True)
    finally:
        cycle.stop()


@requires_hand_cycle
def test_native_hand_cycle_uses_custom_frame_adapters_on_the_calling_thread(channel):
    attach, _, peer = channel
    device = attach("hand")
    route = device.subscribe_routes([CANRouteKey(0x28, False)])
    cycle = device.hand_cycle(0.004, route)
    caller = threading.get_ident()

    def encode(value):
        assert threading.get_ident() == caller
        return 0x10, False, bytes([value]), 0

    def decode(message):
        assert threading.get_ident() == caller
        return message.arbitration_id, bytes(message.data), message.is_rx

    device._cycle_encode = encode
    device._cycle_decode = decode
    try:
        cycle.resume()
        match = [(0x28, False, b"\xff", b"\x11")]
        assert cycle.command(1, [([23], 0, 0.25, match)], False)
        assert bytes(peer.recv(1).data) == bytes([23])
        peer.send(_cycle_reply([0x11, 0x42]))
        assert _next_event(cycle)[2] == "dispatched"
        assert _next_event(cycle)[-1] == [[(0x28, b"\x11\x42", True)]]
    finally:
        cycle.stop()


@requires_hand_cycle
def test_native_hand_hop_bounds_conflicts_and_handoff(channel):
    attach, _buses, peer = channel
    device = attach("hand")
    available = threading.Event()
    route = device.subscribe_routes(
        [CANRouteKey(0x28, False)], on_available=available.set
    )
    cycle = device.hand_cycle(0.004, route)
    try:
        # Late/unrelated messages cannot advance the send state machine.
        stages = [
            ([frame(0x10)], 0, 0.25, (0x28, 0x11, 2, 3)),
            ([frame(0x11)], 0, 0.25, (0x28, 0x11, 5, 1)),
        ]
        cycle.command(1, stages, False)
        assert not cycle.command(2, stages, False, replace_token=3)
        assert cycle.command(3, stages, False, replace_token=1)
        assert _next_event(cycle)[1:3] == (1, "superseded")
        cycle.resume()
        assert receive_id(peer) == 0x10
        peer.send(_cycle_reply([0x11, 4, 1, 42]))
        peer.send(_cycle_reply([0x11, 4, 1, 42]))
        assert peer.recv(0.01) is None
        peer.send(_cycle_reply([0x11, 2, 2, 1, 2]))
        assert receive_id(peer) == 0x11
        assert _next_event(cycle)[1:4] == (3, "dispatched", 2)
        peer.send(_cycle_reply([0x11, 5, 1, 0]))
        event = _next_event(cycle)
        assert event[1:4] == (3, "ok", 2)
        assert list(map(len, event[-1])) == [3, 1]
        cycle.command(4, stages, False)
        assert receive_id(peer) == 0x10
        peer.send(_cycle_reply([0x11, 3, 1, 1]))
        peer.send(_cycle_reply([0x11, 3, 1, 2]))
        assert _next_event(cycle)[1:4] == (4, "failed", 1)
        # Even a partial, rejected transaction belongs to the native cycle.
        route.poll()
        assert not available.is_set()
        cycle.pause()
        assert peer.recv(0.01) is None
        peer.send(_cycle_reply([1, 2, 3]))
        assert available.wait(1)
        assert bytes(route.receive(timeout_s=1).message.data) == bytes([1, 2, 3])
    finally:
        cycle.stop()


@requires_hand_cycle
def test_native_hand_timer_only_runs_one_safe_transaction(channel):
    attach, _buses, peer = channel
    device = attach("hand")
    route = device.subscribe_routes([CANRouteKey(0x28, False)])
    cycle = device.hand_cycle(0.01, route)
    try:
        cycle.set_poll("angles", 1, [([frame(0x10)], 0, 0, [])])
        cycle.set_poll("force", 1, [([frame(0x11)], 0, 0, [])])
        assert cycle.yield_once()
        assert receive_id(peer) == 0x10
        assert _next_event(cycle)[:3] == ("angles", 0, "ok")
        assert not cycle.yield_once()
        assert peer.recv(0.02) is None
        cycle.resume()
        assert receive_id(peer) == 0x11
        assert _next_event(cycle)[:3] == ("force", 0, "ok")
        route.close()
        assert _next_event(cycle)[2] == "closed"
    finally:
        cycle.stop()


@requires_hand_cycle
def test_native_matrix_yields_to_control_only_after_complete_finger(channel):
    attach, _buses, peer = channel
    device = attach("hand")
    route = device.subscribe_routes([CANRouteKey(0x28, False)])
    cycle = device.hand_cycle(0.004, route)
    try:
        matrix = (0x28, False, 0xB1, 2, 2, True)
        cycle.set_poll(
            "force",
            1,
            [
                ([frame(0x10)], 0, 0.25, matrix, 0.01, None, True),
                ([frame(0x11)], 0, 0, []),
            ],
        )
        cycle.resume()
        assert receive_id(peer) == 0x10
        assert cycle.command(1, [([frame(0x12)], 0, 0, [])], False)
        peer.send(_cycle_reply([0xB1, 0x10, 1, 2]))
        peer.send(_cycle_reply([0xB1, 0, 4, 5]))
        assert peer.recv(0.01) is None
        peer.send(_cycle_reply([0xB1, 0xFF, 6, 7]))
        assert receive_id(peer) == 0x12
        assert receive_id(peer) == 0x11
        dispatched = _next_event(cycle)
        assert dispatched[1:3] == (1, "dispatched")
        assert _next_event(cycle)[1:3] == (1, "ok")
        poll = _next_event(cycle)
        assert poll[:3] == ("force", 0, "ok")
        assert poll[4] < dispatched[4] <= poll[5]
        assert list(map(len, poll[-1])) == [3, 0]
    finally:
        cycle.stop()


@pytest.mark.parametrize("interrupt", ["close", "command", "angles"])
@requires_hand_cycle
def test_native_shared_matrix_spacing_is_interruptible(channel, interrupt):
    attach, _buses, peer = channel
    arm = attach("arm")
    arm_rx = arm.subscribe_routes([CANRouteKey(0x33, False)])
    device = attach("hand")
    route = device.subscribe_routes([CANRouteKey(0x28, False)])
    cycle = device.hand_cycle(0.004, route)
    try:
        cycle.set_poll(
            "force",
            2,
            [
                ([frame(0x10)], 0, 1, (0x28, False, 0xB1, 2, 2, False), 0, None, True),
                ([frame(0x11)], 0, 0, []),
            ],
        )
        cycle.resume()
        assert receive_id(peer) == 0x10
        peer.send(_cycle_reply([0xB1, 0, 1, 2]))
        peer.send(frame(0x33))
        assert arm_rx.receive(timeout_s=1).message.arbitration_id == 0x33
        # Stretch the finger transfer to make the sharing window observable.
        assert peer.recv(0.4) is None
        peer.send(_cycle_reply([0xB1, 1, 3, 4]))
        assert peer.recv(0.02) is None
        if interrupt == "angles":
            cycle.set_poll("angles", 1, [([frame(0x12)], 0, 0, [])], True)
            assert receive_id(peer) == 0x12
            # A short angle read must not pull the next burst forward.
            assert peer.recv(0.08) is None
            assert receive_id(peer) == 0x11
            return
        if interrupt == "close":
            route.close()
            assert _next_event(cycle)[2] == "closed"
            assert peer.recv(0.02) is None
            return
        assert cycle.command(1, [([frame(0x12)], 0, 0, [])], False)
        # A command should wake the worker before the 200 ms spacing expires.
        urgent = peer.recv(0.12)
        assert urgent is not None and urgent.arbitration_id == 0x12
        assert receive_id(peer) == 0x11
    finally:
        cycle.stop()


@requires_hand_cycle
def test_native_matrix_wrap_preserves_spacing_without_delaying_angles(channel):
    attach, _, peer = channel
    arm = attach("arm")
    arm_rx = arm.subscribe_routes([CANRouteKey(0x33, False)])
    device = attach("hand")
    route = device.subscribe_routes([CANRouteKey(0x28, False)])
    cycle = device.hand_cycle(0.004, route)
    try:
        cycle.set_poll(
            "force",
            0.5,
            [
                ([frame(0x10)], 0, 0, [], 0, None, True),
                ([frame(0x11)], 0, 1, (0x28, False, 0xB5, 2, 2, False)),
            ],
        )
        cycle.resume()
        assert receive_id(peer) == 0x10
        assert receive_id(peer) == 0x11
        peer.send(_cycle_reply([0xB5, 0, 1, 2]))
        peer.send(frame(0x33))
        assert arm_rx.receive(timeout_s=1).message.arbitration_id == 0x33
        assert peer.recv(0.52) is None
        cycle.set_poll("angles", 1, [([frame(0x12)], 0, 0, [])], True)
        peer.send(_cycle_reply([0xB5, 1, 3, 4]))
        assert receive_id(peer) == 0x12
        assert peer.recv(0.012) is None
        assert receive_id(peer) == 0x10
    finally:
        cycle.stop()


@pytest.mark.parametrize("response_delay", [0.12, 0.21])
@requires_hand_cycle
def test_native_overdue_matrix_yields_to_angles_then_resumes(channel, response_delay):
    attach, _buses, peer = channel
    device = attach("hand")
    route = device.subscribe_routes([CANRouteKey(0x28, False)])
    cycle = device.hand_cycle(0.004, route)
    try:
        # Keep the last finger in flight until the next sample is due first.
        # An angle poll installed afterwards must wait for the complete matrix
        # but must not be put behind the first finger of the next sample.
        cycle.set_poll(
            "force",
            0.1,
            [
                ([frame(0x10)], 0, 0, [], 0.01, None, True),
                ([frame(0x11)], 0, 0.5, (0x28, False, 0xB5, 2, 2, False)),
            ],
        )
        cycle.resume()
        assert receive_id(peer) == 0x10
        assert receive_id(peer) == 0x11
        peer.send(_cycle_reply([0xB5, 0, 1, 2]))
        assert peer.recv(response_delay) is None
        cycle.set_poll("angles", 1, [([frame(0x12)], 0, 0, [])], True)
        cycle.set_poll("temperature", 1, [([frame(0x13)], 0, 0, [])])
        assert peer.recv(0.01) is None
        peer.send(_cycle_reply([0xB5, 1, 3, 4]))
        assert receive_id(peer) == 0x12
        # The current matrix remains due before the newer temperature poll,
        # even when the previous matrix ran for over two periods.
        assert receive_id(peer) == 0x10
        assert _next_event(cycle)[:3] == ("force", 0, "ok")
        assert _next_event(cycle)[:3] == ("angles", 0, "ok")
    finally:
        cycle.stop()


@requires_hand_cycle
def test_native_hand_invalid_selector_aborts_following_read(channel):
    attach, _buses, peer = channel
    device = attach("hand")
    route = device.subscribe_routes([CANRouteKey(0x28, False)])
    cycle = device.hand_cycle(0.004, route)
    try:
        stages = [
            ([frame(0x10)], 0, 0.25, (0x28, 0x11, 2, 1, bytes([1]))),
            ([frame(0x11)], 0, 0, []),
        ]
        cycle.set_poll("force", 1, stages)
        cycle.resume()
        assert receive_id(peer) == 0x10
        peer.send(_cycle_reply([0x11, 2, 1, 2]))
        assert _next_event(cycle)[:4] == ("force", 0, "failed", 1)
        assert peer.recv(0.02) is None
    finally:
        cycle.stop()


@requires_hand_cycle
def test_native_sensor_discovery_keeps_next_poll_deadline(channel):
    attach, _buses, peer = channel
    device = attach("hand")
    route = device.subscribe_routes([CANRouteKey(0x28, False)])
    cycle = device.hand_cycle(0.004, route)
    try:
        cycle.set_poll("force", 1, [])
        cycle.resume()
        assert _next_event(cycle)[:3] == ("force", 0, "due")
        cycle.set_poll("force", 1, [([frame(0x10)], 0, 0, [])])
        assert peer.recv(0.02) is None
    finally:
        cycle.stop()
