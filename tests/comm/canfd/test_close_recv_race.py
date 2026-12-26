"""Check native adapter synchronization without requiring physical CAN hardware."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from linkerbot_transport.canfd import CANFDMessage
from linkerbot_transport.canfd.ctypes_backend import CANFDInterface
from linkerbot_transport.errors import TransportError


def test_blocking_receive_does_not_block_tx_or_concurrent_close(simulated_vendor):
    path, driver = simulated_vendor
    interface = CANFDInterface(library_path=path)
    ready = threading.Event()

    def wait_for_message():
        ready.set()
        return interface.receive(timeout_ms=3000)

    with ThreadPoolExecutor(max_workers=4) as pool:
        try:
            pending = pool.submit(wait_for_message)
            assert ready.wait(1)
            pool.submit(interface.send, CANFDMessage(1, b"ok")).result(1)
            assert pending.result(1)[0].data == b"ok"
            ready.clear()
            pending = pool.submit(wait_for_message)
            assert ready.wait(1)
            closing = [pool.submit(interface.close) for _ in range(3)]
            with pytest.raises(TransportError, match="closed"):
                pending.result(1)
            for future in closing:
                future.result(1)
        finally:
            interface.close()
    assert driver.Test_Get(2) == 1
    assert driver.Test_Get(6) == driver.Test_Get(7)
    with pytest.raises(TransportError):
        interface.send(CANFDMessage(1, b"late"))
    with pytest.raises(TransportError):
        interface.send_batch([CANFDMessage(2, b"late")])
    assert driver.Test_Get(4) == 1


def test_concurrent_sends_deliver_each_frame_once(simulated_vendor):
    path, driver = simulated_vendor
    driver.Test_Set(11, 2)
    with CANFDInterface(library_path=path) as interface:
        with ThreadPoolExecutor(max_workers=4) as workers:
            sends = [
                workers.submit(interface.send, CANFDMessage(i, b"data"), 1000)
                for i in range(12)
            ]
            for send in sends:
                send.result(2)
        seen = []
        while len(seen) < len(sends):
            incoming = interface.receive(timeout_ms=1000)
            assert incoming
            seen.extend(message.arbitration_id for message in incoming)
        assert sorted(seen) == list(range(12))
        assert driver.Test_Get(4) == 12
