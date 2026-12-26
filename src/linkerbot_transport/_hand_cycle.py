"""Marshal immutable CAN cycle plans and publish native completions."""

from . import _native
from ._native_tx import _OFFSET, native_time


class HandCycle:
    # HOP consumers opt into assembled objects; other consumers get CAN packets.
    _hop_range_type = None

    def __init__(self, device, command_period_s, route):
        self._device = device
        self._route = route
        self._worker = _native.HandCycle(
            device._require_open(), route._inbox, command_period_s
        )
        self.wait_polls = self._worker.wait_polls
        self.reset_poll_failures = self._worker.reset_poll_failures
        self.reserve_command = self._worker.reserve_command
        self.set_l20_probe_poll = self._worker.set_l20_probe_poll
        self.set_hop_sensor_poll = self._worker.set_hop_sensor_poll
        self.discard_pending = self._worker.discard_pending

    @property
    def l6_route(self):
        """The single Classic route eligible for the L6 codec."""
        if (
            not self._device._fd
            and len(self._route.route_keys) == 1
            and not self._route.route_key.is_extended_id
        ):
            return self._route.route_key
        return None

    def set_l6_poll(self, key, period_s, timeout_s, guard_s, adaptive):
        self._worker.set_l6_poll(
            key,
            period_s,
            self._route.route_key.arbitration_id,
            timeout_s,
            guard_s,
            adaptive,
        )

    def l6_command(self, token, raw, timeout_s, guard_s, fulfills_angles):
        return self._worker.l6_command(
            token,
            self._route.route_key.arbitration_id,
            raw,
            timeout_s,
            guard_s,
            fulfills_angles,
        )

    def set_poll(self, key, period_s, stages, angle=False):
        self._worker.set_poll(
            key,
            period_s,
            stages,
            angle,
            self._device._cycle_encode,
            self._hop_range_type is not None,
        )

    def query(self, key, stages):
        self._worker.query(
            key, stages, self._device._cycle_encode, self._hop_range_type is not None
        )

    def command(self, token, stages, fulfills_angles, replace_token=0):
        return self._worker.command(
            token,
            stages,
            fulfills_angles,
            replace_token,
            self._device._cycle_encode,
            self._hop_range_type is not None,
        )

    def pause(self):
        # Explicit reads temporarily own this route and need the Python wakeup.
        self._route._cycle_receiving = False
        self._worker.pause()

    def yield_once(self, not_before_s=None):
        return self._worker.yield_once(native_time(not_before_s))

    def resume(self, not_before_s=None):
        self._worker.resume(native_time(not_before_s))
        self._route._cycle_receiving = True

    def wait(self, timeout_s=None):
        self._worker.wait(timeout_s)

    def wake(self):
        self._worker.wake()

    def stop(self):
        self._route._cycle_receiving = False
        self._worker.stop()

    def _decode(self, *wire):
        return self._device._cycle_decode(self._route._message(*wire))

    def take(self):
        return self._worker.take(self._decode, self._hop_range_type, _OFFSET)

    def command_receipts(self):
        """Drain stopped-cycle outcomes without decoding stale telemetry."""
        while (event := self._worker.take_receipt(_OFFSET)) is not None:
            yield event
