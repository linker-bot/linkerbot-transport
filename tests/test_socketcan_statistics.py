"""Kernel diagnostics stay optional, cached and separate from device I/O."""

import struct
from types import SimpleNamespace

import pytest

from linkerbot_transport import _socketcan_statistics as stats
from linkerbot_transport.testing import FakeTransport


def attr(kind, value):
    packet = struct.pack("=HH", 4 + len(value), kind) + value
    return packet + bytes(-len(packet) % 4)


def reply(sequence=1, ifindex=7, bus_error=19, kind=b"can\0"):
    data = struct.pack("=BBHiII", 0, 0, 0, ifindex, 0, 0)
    data += attr(
        18 | 0x8000,
        attr(1, kind) + attr(3, struct.pack("=6I", bus_error, 2, 3, 4, 5, 6)),
    )
    return struct.pack("=IHHII", 16 + len(data), 16, 0, sequence, 0) + data


def test_parser_uses_bus_error_instead_of_tec_rec_or_generic_link_errors():
    assert stats._response(reply(), 1, 7) == (True, 19)
    assert stats._response(reply(bus_error=0), 1, 7) == (True, 0)
    assert stats._response(reply(), 2, 7) == (False, None)
    assert stats._response(reply(), 1, 8) == (False, None)
    assert stats._response(reply(kind=b"vcan\0"), 1, 7) == (True, None)
    for end in range(len(reply())):
        assert stats._response(reply()[:end], 1, 7) == (False, None)
    assert list(stats._attributes(b"\x03\x00\x12\x00")) == []


class Netlink:
    def __init__(self):
        self.sent = []
        self.received = []
        self.closed = False

    def setblocking(self, value):
        assert value is False

    def bind(self, address):
        assert address == (0, 0)

    def sendto(self, data, address):
        assert not self.closed
        self.sent.append(data)
        return len(data)

    def recvfrom(self, size):
        assert not self.closed
        if not self.received:
            raise BlockingIOError
        return self.received.pop(0)

    def close(self):
        self.closed = True


@pytest.fixture
def netlink_socket(monkeypatch):
    # Windows lacks these Linux constants, even when socket() is mocked.
    # Model the complete Netlink API so the same behavioral tests run there.
    monkeypatch.setattr(stats.socket, "AF_NETLINK", 16, raising=False)
    monkeypatch.setattr(stats.socket, "NETLINK_ROUTE", 0, raising=False)
    sock = Netlink()
    monkeypatch.setattr(stats.socket, "socket", lambda *args: sock)
    return sock


def test_nonblocking_refresh_timeout_unknown_and_close(monkeypatch, netlink_socket):
    sock = netlink_socket
    now = SimpleNamespace(value=0.0)
    monkeypatch.setattr(stats.socket, "if_nametoindex", lambda _: 7)
    monkeypatch.setattr(stats.time, "monotonic", lambda: now.value)
    sampler = stats.SocketCANStatistics("can0")
    assert sampler.bus_errors is None
    sampler.poll()
    assert len(sock.sent) == 1
    sock.received = [(reply(bus_error=900), (123, 0)), (reply(bus_error=5), (0, 0))]
    sampler.poll()
    assert sampler.bus_errors == 5
    now.value = 1
    sampler.poll()
    assert len(sock.sent) == 2
    now.value = 1.6
    sampler.poll()
    assert sampler.bus_errors is None
    now.value = 2.1
    sampler.poll()
    sock.received = [(reply(sequence=3, bus_error=0), (0, 0))]
    sampler.poll()
    assert sampler.bus_errors == 0
    sampler.close()
    sampler.close()
    sampler.poll()
    assert sampler.bus_errors is None and sock.closed


def test_statistics_socket_failure_is_optional_and_releases_fd(
    monkeypatch, netlink_socket
):
    sock = netlink_socket
    monkeypatch.setattr(
        sock, "bind", lambda _: (_ for _ in ()).throw(OSError("denied"))
    )
    sampler = stats.SocketCANStatistics("can0")
    sampler.poll()
    assert sampler.bus_errors is None and sock.closed


def test_other_backends_do_not_open_a_statistics_socket(monkeypatch):
    monkeypatch.setattr(
        stats.socket, "socket", lambda *args: pytest.fail("unexpected I/O")
    )
    assert stats.socketcan_statistics("virtual", "can0") is None
    monkeypatch.setattr(stats.sys, "platform", "win32")
    assert stats.socketcan_statistics("socketcan", "can0") is None


def test_transport_health_only_reads_the_dispatcher_cache(monkeypatch):
    transport = FakeTransport()
    transport.open()
    try:
        transport.current_dispatcher.bus_errors = 37
        monkeypatch.setattr(
            stats.socket, "socket", lambda *args: pytest.fail("health did I/O")
        )
        assert transport.get_health().bus_errors == 37
        transport.current_dispatcher.bus_errors = None
        assert transport.get_health().bus_errors is None
    finally:
        transport.close()


def test_classic_worker_startup_failure_closes_diagnostics_socket(monkeypatch):
    from linkerbot_transport.can import can as classic

    sampler = SimpleNamespace(bus_errors=0, close=lambda: closed.append(True))
    closed = []
    monkeypatch.setattr(classic, "socketcan_statistics", lambda *args: sampler)
    monkeypatch.setattr(
        classic.WorkerThread,
        "start",
        lambda _: (_ for _ in ()).throw(RuntimeError("worker failed")),
    )
    with pytest.raises(RuntimeError, match="worker failed"):
        classic.CANMessageDispatcher("statistics-startup", "virtual")
    assert closed == [True]


def test_fd_open_failure_closes_diagnostics_and_releases_channel_claim(monkeypatch):
    from linkerbot_transport.canfd import python_can_backend as fd

    closed = []
    sampler = SimpleNamespace(bus_errors=0, close=lambda: closed.append(True))
    monkeypatch.setattr(fd, "socketcan_statistics", lambda *args: sampler)
    original_open = fd.open_bus
    monkeypatch.setattr(
        fd, "open_bus", lambda **kwargs: (_ for _ in ()).throw(OSError("open failed"))
    )
    with pytest.raises(OSError, match="open failed"):
        fd.PythonCANFDBackend("statistics-open", "virtual")
    assert closed == [True]
    monkeypatch.setattr(fd, "open_bus", original_open)
    backend = fd.PythonCANFDBackend("statistics-open", "virtual")
    backend.close()
    assert closed == [True, True]
