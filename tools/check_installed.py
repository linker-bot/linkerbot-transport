"""Run on every repaired wheel, outside the source checkout and without devices."""

import math
import sys
from importlib.metadata import distribution
from pathlib import Path

from linkerbot_transport import _native as native

package = distribution("linkerbot-transport")
assert Path(native.__file__).resolve().is_relative_to(Path(sys.prefix))
assert any(str(f).endswith("/py.typed") for f in package.files)
assert any("LICENSE" in str(f) for f in package.files)
assert native.modbus_crc(b"123456789") == 0x4B37
assert callable(native.Device.completion_revision)
assert callable(native.Profile.close_device)
assert native.Ticket.completed_results({}, 1) == []
if sys.argv[1:] == ["--transport-only"]:
    print(f"Verified standalone Transport {package.version}")
    sys.exit(0)

assert native.HandRuntime and native.HandRuntimeConfig
assert callable(native.HandRuntime.close_until)
assert native.hand_can_generation is True
assert native.hand_operation_generation is True
assert callable(native.HandRuntime.read_force)
assert callable(native.HandRuntimeConfig.serial_line)
assert native.hand_serial_discovery_line is True
assert native.hand_force_sample_schema == 2
assert native.hand_hop_tactile_pages is True
assert native.discover_hand_endpoints and native.HandDiscoveryCandidate
assert callable(native.ArmDevice)
assert native.arm_pro_control_revision >= 2
assert callable(native.ArmDevice.pro_stop_pending)
assert native.ArmMotionClock and native.arm_calibration_frames
assert callable(native.socketcan_links)
for method in (
    "read_lite_startup",
    "read_lite_register",
    "configure_lite_report_off",
    "read_scalar_startup",
    "read_scalar_diagnostic",
    "read_scalar_state",
    "configure_lite_modes",
    "begin_scalar_state",
    "finish_scalar_state",
    "enable_io_revision",
    "interrupt_enable_io",
    "begin_lite_status",
    "finish_lite_status",
    "write_lite_stop",
    "write_lite_enable",
    "write_h75_brake",
    "read_p7_flash",
    "write_p7_flash",
    "cancel_lifecycle_writes",
    "write_maintenance",
    "write_drive_enable",
    "write_scalar_mode",
    "write_lite_register",
    "begin_p7_status",
    "finish_p7_status",
    "write_lite_reporting",
    "write_h75_hold",
    "read_feedback",
    "pro_snapshot",
    "disconnect_snapshots",
    "motion_epoch",
    "set_targets",
    "set_target_age",
    "target_health",
    "pro_enable_state",
    "calibration",
    "read_diagnostics",
    "set_calibration",
    "read_positions",
    "read_currents",
    "read_velocities",
    "read_temperatures",
    "enable",
    "enable_pp",
    "set_profile",
    "reset_error",
    "calibrate_zero",
    "disable",
    "lock_brakes",
    "release_brakes",
    "stop",
    "emergency_stop",
    "is_software_stopped",
    "resume",
    "shutdown",
    "move_j",
    "move_l",
):
    assert callable(getattr(native.ArmDevice, method, None)), method
assert callable(native.ArmMotionClock.track_stream)
assert callable(native.ArmMotionClock.wait_released)
assert callable(native.ArmPath.submit_owned)
assert native.arm_validate_joint_bounds and native.arm_protocol.layout
assert {
    "default_kp",
    "default_kd",
    "default_torque",
    "default_velocity",
    "default_acceleration",
    "heartbeat_s",
} <= native.arm_protocol.p7.keys()
assert callable(native.arm_lifecycle.maintain)
assert {"a7", "a7lite", "p7", "h75", "h75_pro"} <= set(native.arm_protocol.models())
assert native.arm_protocol.layout("h75")["discovery"] == "h75"
assert native.arm_protocol.layout("h75_pro")["discovery"] is None
assert {"L6", "O6", "O6B", "L20", "L20Lite", "L30", "A30", "O30"} <= set(
    native.hand_profiles
)
assert native.hand_profiles["O6B"]["families"] == {"hop": "hop_six"}
assert native.hand_profiles["O6B"]["default"] == "hop"
assert hasattr(native.ArmCycle, "extend_stream")
assert hasattr(native.ArmCycle, "poll_stats")
assert native.HandCycle
assert callable(native.arm_lifecycle.confirm_stops)
assert native.hand_faults["L6"][2](0x40) == ("mcu_over_temperature",)
assert native.hand_profiles["L6"]["hop_l6"] is True
assert native.hand_force_rates(0.0, [], True)[1] == {}
assert native.hand_schedule.PollState
assert native.hand_classic.six_profile("L6")
assert native.hand_classic.l20_vectors
assert native.hand_profiles["A30"]["default"] == "hop"
assert native.hand_product_model("LHL6-1", False) == "L6"
assert native.hand_product_model("LHO6B-01.4-0006-L-B-3-A", True) == "O6B"
assert hasattr(native.hand_fd.HOPIdentity, "product_code")
assert native.arm_joint_duration
assert native.arm_trapezoid_params
assert native.arm_trapezoid_progress
assert native.ArmCycle.poll_drive
assert native.ArmCycle.poll_lite
assert native.ArmCycle.brake
assert native.arm_feedback_plan
assert native.arm_line_extent
assert native.ArmLinearSamples
assert native.arm_plan_linear
assert native.arm_point_interval
assert native.hand_fd.hop_nominal_bitrates
assert native.hand_fd.hop_data_bitrates
assert native.arm_protocol.probe("a7lite", 51) == (
    0x1100FD33,
    True,
    bytes.fromhex("1670000000000000"),
)
assert len(native.A7LiteState("right").report_off_queries()) == 7
lite_limits = native.arm_protocol.mit_axis_limits
assert len(lite_limits) == 7
assert [entry[1][1] for entry in lite_limits] == [20, 20, 44, 50, 33, 33, 33]
assert [entry[4][1] for entry in lite_limits] == [60, 60, 17, 36, 14, 14, 14]
# A full wheel must use those ranges for both standalone and batched feedback.
for side, first in (("right", 51), ("left", 61)):
    state = native.A7LiteState(side)
    for axis, limits in enumerate(lite_limits):
        mid = first + axis
        reply = 0x028000FD | (mid << 8)
        sample = native.arm_protocol.lite_feedback(reply, b"\xff" * 8, 1.0, 0)
        assert sample[3:5] == (limits[1][1], limits[4][1])
        assert state.consume(reply, bytearray(b"\xff" * 8), 1.0, True) == sample
        command, data = native.arm_protocol.mit(mid, *[hi for _, hi in limits])
        assert command == (0x01FFFF00 | mid) and data == b"\xff" * 8
# Shifted left J1 shares ID 65 with a standard J5, but uses RS03 gains.
assert native.arm_protocol.mit_axis(65, 0, (0, 20, 5000, 100, 60)) == (
    0x01FFFF41,
    bytes.fromhex("7fffffffffffffff"),
)
assert (
    native.arm_protocol.lite_feedback(
        0x028033FD, bytes.fromhex("00c4560003011507"), 1.0, 0
    )
    is None
)
path = native.ArmJointTrajectory.synchronized(
    [0.0] * 7, [0.1] * 7, [[0.5] * 7, [1.0] * 7, [1.0] * 7], 0.01
)
assert math.dist(path[len(path) - 1], [0.1] * 7) < 1e-10
arm = native.ArmKinematics([[0, 0, 0, 0, 0, 1]], [1, 0, 0], [1, 0, 0, 0, 1, 0, 0, 0, 1])
position, _ = arm.forward([math.pi / 2])
assert math.dist(position, [0, 1, 0]) < 1e-10
assert native.hand_classic.frame(0x28, 1, [1, 2, 3, 4, 5, 6]) == bytes(
    [1, 1, 2, 3, 4, 5, 6]
)
fields = (1, 1, 1, 1, 2, 3)
assert native.hand_fd.l30_parse_id(native.hand_fd.l30_id(*fields)) == fields
assert native.hand_modbus.profile("L6")[0] == 6
print(f"Verified full Transport {package.version}: {native.__file__}")
