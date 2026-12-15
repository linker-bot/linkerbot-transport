"""Selective stop preserves the global FIFO and waits only selected sends."""

import threading

import pytest

from linkerbot_transport import SendReceipt, TransmitArbiter
from linkerbot_transport.errors import TransportError, ValidationError


def test_selective_cancellation_retains_read_configuration_order():
    entered, release = threading.Event(), threading.Event()
    sent = []

    def send(message):
        if message == "block":
            entered.set()
            assert release.wait(2)
        sent.append(message)
        return SendReceipt.completed()

    arbiter = TransmitArbiter(send)
    arbiter.open(generation=1)
    try:
        block = arbiter.submit_fifo("block", endpoint_id="arm")
        assert entered.wait(1)
        motion = arbiter.submit_fifo_batch(["old1", "old2"], endpoint_id="arm")
        read = arbiter.submit_fifo("read", endpoint_id="arm")
        config = arbiter.submit_fifo("config", endpoint_id="arm")
        assert (
            arbiter.cancel_endpoint("arm", TransportError("stop"), receipts=[motion])
            == 1
        )
        assert not block.done()
        assert motion.done() and motion.exception()
        assert arbiter.get_health().pending_fifo == 2
        release.set()
        assert read.result(timeout=1)
        assert config.result(timeout=1)
        assert sent == ["block", "read", "config"]
    finally:
        release.set()
        arbiter.close()


def test_selected_claimed_batch_is_drained_before_stop_returns():
    entered, release, cancelled = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )

    def send(message):
        entered.set()
        assert release.wait(2)
        return SendReceipt.completed()

    arbiter = TransmitArbiter(send)
    arbiter.open(generation=1)
    try:
        receipt = arbiter.submit_fifo_batch(["first", "last"], endpoint_id="arm")
        assert entered.wait(1)
        thread = threading.Thread(
            target=lambda: (
                arbiter.cancel_endpoint(
                    "arm", TransportError("stop"), receipts=[receipt]
                ),
                cancelled.set(),
            )
        )
        thread.start()
        assert not cancelled.wait(0.02)
        release.set()
        thread.join(1)
        assert cancelled.is_set()
        assert receipt.sent_frames == 2
    finally:
        release.set()
        arbiter.close()


def test_bad_receipt_selection_does_not_mutate_queue():
    arbiter = TransmitArbiter(lambda _: SendReceipt.completed())
    arbiter.open(generation=1)
    try:
        with pytest.raises(ValidationError):
            arbiter.cancel_endpoint("arm", TransportError("stop"), receipts=[object()])
    finally:
        arbiter.close()
