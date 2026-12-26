"""Check the lifetime of Python callbacks into synchronous HOP discovery."""

import pytest

from linkerbot_transport import _native


@pytest.mark.parametrize("abort", [False, True])
def test_discovery_consumer_expires_when_exchange_returns(abort):
    saved = []

    def exchange(request, route, mask, payload, consume):
        assert not consume(0, b"")
        saved.append(consume)
        if abort:
            raise ValueError("exchange aborted")

    def discover():
        _native.hand_fd.discover_hop(False, False, [1], [], exchange, lambda *_: None)

    if abort:
        with pytest.raises(ValueError, match="exchange aborted"):
            discover()
    else:
        discover()
    assert saved
    for consume in saved:
        with pytest.raises(RuntimeError, match="exchange has ended"):
            consume(0, b"")
