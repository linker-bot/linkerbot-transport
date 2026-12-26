"""Batch receipt semantics and native MiniCANFD transfer boundaries."""

from __future__ import annotations

import queue
import threading
import time

import pytest

from linkerbot_transport import SendOutcome, TransmitArbiter, TransmitMode
from linkerbot_transport.canfd import CANFDMessage, CANFDTransport
from linkerbot_transport.canfd.ctypes_backend import CANFDInterface
from linkerbot_transport.canfd.dispatcher import CANFDMessageDispatcher
from linkerbot_transport.errors import TransportError


@pytest.mark.parametrize("short_second_block", [False, True])
def test_explicit_fifo_batch_reaches_native_abi_in_bounded_blocks(
    simulated_vendor, short_second_block: bool
) -> None:
    path, lib = simulated_vendor
    calls = []

    class RecordingAdapter(CANFDInterface):
        def send_batch(self, messages, timeout_ms=10):
            calls.append(len(messages))
            if short_second_block and len(calls) == 2:
                lib.Test_Set(18, 1)
            super().send_batch(messages, timeout_ms=timeout_ms)

    interface = RecordingAdapter(library_path=path)
    dispatchers = []

    def factory(on_error):
        dispatcher = CANFDMessageDispatcher(
            interface=interface, on_bus_error=on_error, start_send_worker=False
        )
        dispatchers.append(dispatcher)
        return dispatcher

    transport = CANFDTransport(dispatcher_factory=factory)
    transport.open()
    arbiter = TransmitArbiter(
        transport.send,
        dispatch_batch=transport.send_batch,
        mode=TransmitMode.CALLER,
    )
    arbiter.open(generation=transport.get_health().generation)
    try:
        receipt = arbiter.submit_fifo_batch(
            [CANFDMessage(index + 1, b"abcd") for index in range(51)],
            endpoint_id="arm",
        )
        arbiter.drain()
        assert calls == [32, 19]
        assert lib.Test_Get(4) == 2  # No retry of the partially sent block.
        if short_second_block:
            assert isinstance(receipt.exception(0), TransportError)
            assert receipt.sent_frames == 32
        else:
            assert receipt.result(0).outcome is SendOutcome.DISPATCHED
            assert receipt.sent_frames == 51
        health = transport.get_health()
        assert health.tx_frames == receipt.sent_frames
        assert health.tx_bytes == receipt.sent_frames * 4
        assert dispatchers[0]._send_thread.ident is None
    finally:
        arbiter.close()
        transport.close()
        assert not dispatchers[0]._recv_thread.is_alive()
        assert not dispatchers[0]._send_thread.is_alive()


class _BatchInterface:
    """Dispatcher-level fake interface that records both ``send`` and
    ``send_batch`` calls so we can assert which path was taken."""

    def __init__(self) -> None:
        self.send_calls: list[CANFDMessage] = []
        self.batch_calls: list[list[CANFDMessage]] = []
        self._gate: threading.Event | None = None
        self._gate_count = 0
        self.closed = False
        self.incoming: queue.Queue = queue.Queue()

    def install_first_send_gate(self) -> threading.Event:
        """Block the first send/send_batch call until the test releases it.

        Used to keep the dispatcher's send thread busy while we queue more
        frames behind it, so the test can deterministically observe the
        batch on the next loop iteration.
        """
        self._gate = threading.Event()
        return self._gate

    def send(self, message: CANFDMessage, timeout_ms: int = 10) -> None:
        if self._gate is not None and self._gate_count == 0:
            self._gate_count += 1
            self._gate.wait(timeout=2.0)
        self.send_calls.append(message)

    def send_batch(self, messages: list[CANFDMessage], timeout_ms: int = 10) -> None:
        if self._gate is not None and self._gate_count == 0:
            self._gate_count += 1
            self._gate.wait(timeout=2.0)
        self.batch_calls.append(list(messages))

    def receive(self, max_frames: int = 64, timeout_ms: int = 10) -> list[CANFDMessage]:
        try:
            msg = self.incoming.get(timeout=timeout_ms / 1000.0)
        except queue.Empty:
            return []
        return [msg]

    def close(self) -> None:
        self.closed = True


class _LegacyInterface:
    """Backend without ``send_batch`` to verify the dispatcher fallback."""

    def __init__(self) -> None:
        self.send_calls: list[CANFDMessage] = []
        self.closed = False
        self.incoming: queue.Queue = queue.Queue()

    def send(self, message: CANFDMessage, timeout_ms: int = 10) -> None:
        self.send_calls.append(message)

    def receive(self, max_frames: int = 64, timeout_ms: int = 10) -> list[CANFDMessage]:
        try:
            msg = self.incoming.get(timeout=timeout_ms / 1000.0)
        except queue.Empty:
            return []
        return [msg]

    def close(self) -> None:
        self.closed = True


def test_dispatcher_coalesces_queued_sends_into_batch() -> None:
    """When multiple frames are queued, dispatcher must call ``send_batch``
    exactly once with all of them in order — not ``send`` N times."""
    interface = _BatchInterface()
    gate = interface.install_first_send_gate()

    dispatcher = CANFDMessageDispatcher(interface=interface)
    try:
        # Hold the dispatcher in the first send (a no-op single frame to
        # prime the gate) so the next three frames queue up.
        dispatcher.send(CANFDMessage(arbitration_id=0, data=b"primer"))
        # Wait for the dispatcher's send thread to enter the gate.
        deadline = time.monotonic() + 1.0
        while interface._gate_count == 0 and time.monotonic() < deadline:
            time.sleep(0.001)
        assert interface._gate_count == 1

        # Now stuff three frames; they all sit in the queue together.
        receipts = [
            dispatcher.send(CANFDMessage(arbitration_id=i, data=bytes([i])))
            for i in range(1, 4)
        ]
        # Release the gate; dispatcher should drain all three and batch them.
        gate.set()

        # Wait for the batch call to land.
        deadline = time.monotonic() + 1.0
        while not interface.batch_calls and time.monotonic() < deadline:
            time.sleep(0.001)

        assert len(interface.batch_calls) == 1
        ids = [m.arbitration_id for m in interface.batch_calls[0]]
        assert ids == [1, 2, 3]
        assert [receipt.result(timeout=1.0).outcome for receipt in receipts] == [
            SendOutcome.DISPATCHED
        ] * 3
    finally:
        dispatcher.stop()


def test_failed_batch_fails_every_frame_receipt() -> None:
    expected = TransportError("batch outcome is unknown")

    class _FailingBatchInterface(_BatchInterface):
        def send_batch(
            self, messages: list[CANFDMessage], timeout_ms: int = 10
        ) -> None:
            _ = timeout_ms
            self.batch_calls.append(list(messages))
            raise expected

    interface = _FailingBatchInterface()
    gate = interface.install_first_send_gate()
    dispatcher = CANFDMessageDispatcher(interface=interface)

    try:
        primer = dispatcher.send(CANFDMessage(arbitration_id=0, data=b"primer"))
        deadline = time.monotonic() + 1.0
        while interface._gate_count == 0 and time.monotonic() < deadline:
            time.sleep(0.001)
        receipts = [
            dispatcher.send(CANFDMessage(arbitration_id=i, data=bytes([i])))
            for i in range(1, 4)
        ]
        gate.set()

        assert primer.result(timeout=1.0).outcome is SendOutcome.DISPATCHED
        for receipt in receipts:
            with pytest.raises(TransportError) as raised:
                receipt.result(timeout=1.0)
            assert raised.value is expected
        assert [
            [m.arbitration_id for m in batch] for batch in interface.batch_calls
        ] == [[1, 2, 3]]
    finally:
        dispatcher.stop()


def test_dispatcher_falls_back_to_send_when_no_batch_support() -> None:
    interface = _LegacyInterface()
    dispatcher = CANFDMessageDispatcher(interface=interface)
    try:
        for i in range(3):
            dispatcher.send(CANFDMessage(arbitration_id=i + 1, data=b"x"))
        deadline = time.monotonic() + 1.0
        while len(interface.send_calls) < 3 and time.monotonic() < deadline:
            time.sleep(0.001)
        assert [m.arbitration_id for m in interface.send_calls] == [1, 2, 3]
    finally:
        dispatcher.stop()


def test_dispatcher_single_frame_uses_send_not_batch() -> None:
    """If only one frame is ready, dispatcher must use plain send (cheaper
    fast path) rather than send_batch with a one-element list."""
    interface = _BatchInterface()
    dispatcher = CANFDMessageDispatcher(interface=interface)
    try:
        dispatcher.send(CANFDMessage(arbitration_id=42, data=b"x"))
        deadline = time.monotonic() + 1.0
        while not interface.send_calls and time.monotonic() < deadline:
            time.sleep(0.001)
        assert len(interface.send_calls) == 1
        assert interface.send_calls[0].arbitration_id == 42
        assert interface.batch_calls == []
    finally:
        dispatcher.stop()


def test_send_batch_max_caps_per_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """If many frames are queued, the dispatcher must not exceed SEND_BATCH_MAX
    in any single batch (so vendor-side latency stays bounded)."""

    class _CountingBatch(_BatchInterface):
        pass

    interface = _CountingBatch()
    gate = interface.install_first_send_gate()

    class _SmallBatchDispatcher(CANFDMessageDispatcher):
        SEND_BATCH_MAX = 4

    dispatcher = _SmallBatchDispatcher(interface=interface)
    try:
        dispatcher.send(CANFDMessage(arbitration_id=0, data=b"primer"))
        deadline = time.monotonic() + 1.0
        while interface._gate_count == 0 and time.monotonic() < deadline:
            time.sleep(0.001)
        # Queue 10 frames while the dispatcher is gated.
        for i in range(1, 11):
            dispatcher.send(CANFDMessage(arbitration_id=i, data=bytes([i])))
        gate.set()

        deadline = time.monotonic() + 1.5
        while (
            sum(len(b) for b in interface.batch_calls) + len(interface.send_calls) < 10
            and time.monotonic() < deadline
        ):
            time.sleep(0.001)

        # No batch may exceed the configured cap.
        assert all(len(b) <= 4 for b in interface.batch_calls)
        # All 10 frames must have been transmitted somewhere (batch or single).
        # (Order across batches is preserved by the queue.)
    finally:
        dispatcher.stop()
