// ArmDevice owns the session route, feedback cache and cycle. The public Python
// motor adapters can borrow those views without registering another owner.
#include "raw.hpp"
#include <linkerbot/arm/a7_lite.hpp>
#if __has_include(<linkerbot/arm/lifecycle.hpp>)
#define LINKERBOT_HAS_ARM_LIFECYCLE
#include <linkerbot/arm/lifecycle.hpp>
#include <pybind11/functional.h>
#endif
#if __has_include(<linkerbot/arm/device.hpp>)
#define LINKERBOT_HAS_ARM_DEVICE
#include <linkerbot/arm/device.hpp>
#ifdef LINKERBOT_ARM_HAS_DEVICE_RUNTIME
#include <linkerbot/arm/arm_cycle.hpp>
#endif
#include <linkerbot/arm/trajectory.hpp>
#endif
#if __has_include(<linkerbot/arm/motor_protocol.hpp>)
#define LINKERBOT_HAS_MOTOR_PROTOCOL
#include <linkerbot/arm/motor_protocol.hpp>
#endif
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <chrono>
#include <cmath>
#include <cstring>
#include <limits>
#include <memory>
#include <string>

namespace py = pybind11;
namespace tr = linkerbot::transport;
#if defined(LINKERBOT_ARM_HAS_H75_PRO_CONTROL) && defined(LINKERBOT_ARM_HAS_KINEMATICS)
py::dict arm_line_summary(size_t, double, const linkerbot::arm::planning::Profiles &, double, double, double, double);
#endif
namespace {
    using linkerbot::arm::A7LiteState;
    using linkerbot::arm::Side;
    py::tuple feedback(const linkerbot::arm::A7LiteFeedback &item);

#ifdef LINKERBOT_HAS_MOTOR_PROTOCOL
    namespace wire = linkerbot::arm::protocol;
    using Message = linkerbot::can::Message;

    py::bytes bytes(const wire::Word &word) {
        return py::bytes(reinterpret_cast<const char *>(word.data()), word.size());
    }

    py::bytes payload(const Message &frame) {
        return py::bytes(reinterpret_cast<const char *>(frame.data.data()), frame.dlc);
    }

    wire::Word word(const std::string &data) {
        if (data.size() != 4)
            throw py::value_error("Expected four register bytes");
        wire::Word value;
        std::memcpy(value.data(), data.data(), 4);
        return value;
    }

    std::optional<wire::Word> optional_word(const std::optional<std::string> &data) {
        if (!data)
            return std::nullopt;
        return word(*data);
    }

    // The Python dispatcher filters flags and routes before passing on data.
    Message input(uint32_t id, const std::string &data, bool extended = false) {
        if (data.size() > 8)
            throw py::value_error("Expected classic CAN data");
        Message frame;
        frame.id = id;
        frame.is_extended = extended;
        frame.dlc = static_cast<uint8_t>(data.size());
        std::memcpy(frame.data.data(), data.data(), data.size());
        return frame;
    }

    Side arm_side(const std::string &side) {
        if (side == "left") return Side::kLeft;
        if (side == "right") return Side::kRight;
        throw py::value_error("Arm side must be left or right");
    }

    py::object reply(const std::optional<wire::RegisterReply> &item) {
        if (!item)
            return py::none();
        return py::make_tuple(item->index, bytes(item->value));
    }

    py::object identification(const std::optional<linkerbot::arm::Identification> &result) {
        if (!result) return py::none();
        return py::make_tuple(result->model, result->ids, result->problem);
    }

    void bind_protocol(py::module_ &parent) {
        namespace arm = linkerbot::arm;
        auto m = parent.def_submodule("arm_protocol");
        using namespace pybind11::literals;
        m.attr("v1") = py::dict(
            "handshake"_a = wire::v1::handshake, "h75_handshake"_a = wire::v1::h75_handshake,
            "h75_serial"_a = wire::v1::h75_serial, "position"_a = wire::v1::position,
            "torque"_a = wire::v1::torque, "current"_a = wire::v1::current,
            "velocity"_a = wire::v1::velocity, "temperature"_a = wire::v1::temperature,
            "read_enabled"_a = wire::v1::read_enabled, "read_mode"_a = wire::v1::read_mode,
            "read_control_velocity"_a = wire::v1::read_control_velocity, "read_acceleration"_a = wire::v1::read_acceleration,
            "read_position_kp"_a = wire::v1::read_position_kp, "read_velocity_kp"_a = wire::v1::read_velocity_kp,
            "read_velocity_ki"_a = wire::v1::read_velocity_ki, "write_enabled"_a = wire::v1::write_enabled,
            "write_mode"_a = wire::v1::write_mode, "write_position"_a = wire::v1::write_position,
            "write_velocity"_a = wire::v1::write_velocity, "write_acceleration"_a = wire::v1::write_acceleration,
            "write_deceleration"_a = wire::v1::write_deceleration, "write_velocity_kp"_a = wire::v1::write_velocity_kp,
            "write_velocity_ki"_a = wire::v1::write_velocity_ki, "write_position_kp"_a = wire::v1::write_position_kp,
            "zero_current"_a = wire::v1::zero_current, "h75_motion"_a = wire::v1::h75_motion,
            "brake"_a = wire::v1::brake, "save"_a = wire::v1::save,
            "reset"_a = wire::v1::reset, "calibrate_zero"_a = wire::v1::calibrate_zero);
        m.attr("lite") = py::dict(
            "mode"_a = wire::lite::mode, "position"_a = wire::lite::position,
            "velocity_limit"_a = wire::lite::velocity_limit, "position_kp"_a = wire::lite::position_kp,
            "velocity_kp"_a = wire::lite::velocity_kp, "velocity_ki"_a = wire::lite::velocity_ki,
            "velocity_filter"_a = wire::lite::velocity_filter, "profile_velocity"_a = wire::lite::profile_velocity,
            "profile_acceleration"_a = wire::lite::profile_acceleration, "version"_a = wire::lite::version,
            "master_id"_a = wire::lite::master_id, "report_off"_a = wire::lite::report_off);
        m.attr("p7") = py::dict(
            "default_kp"_a = wire::p7::default_kp, "default_kd"_a = wire::p7::default_kd,
            "default_torque"_a = wire::p7::default_torque, "default_velocity"_a = wire::p7::default_velocity,
            "default_acceleration"_a = wire::p7::default_acceleration, "heartbeat_s"_a = wire::p7::heartbeat_s,
            "flash_base"_a = wire::p7::flash_base, "save"_a = wire::p7::save,
            "version"_a = wire::p7::version, "mode"_a = wire::p7::mode,
            "current_loop_first"_a = wire::p7::current_loop_first, "current_loop_last"_a = wire::p7::current_loop_last,
            "rest_state"_a = wire::p7::rest_state, "query"_a = wire::p7::query,
            "enable"_a = wire::p7::enable, "disable"_a = wire::p7::disable,
            "zero"_a = wire::p7::zero);
        m.def("models", &arm::arm_models);
#ifdef LINKERBOT_ARM_HAS_DEVICE_RUNTIME
        m.def("layout", [](const std::string &model) {
            const auto &item = arm::layout(arm::model_from_name(model));
            return py::dict("key"_a = item.key, "discovery"_a = item.discovery,
                            "urdf"_a = item.urdf, "class_name"_a = item.class_name,
                            "proximal"_a = arm::drive_name(item.proximal),
                            "wrist"_a = arm::drive_name(item.wrist),
                            "brake_count"_a = item.brake_count,
                            "watchdog_axes"_a = item.watchdog_axes(),
                            "socketcan_period_s"_a = item.socketcan_period_s);
        });
#endif
        m.def("joints", [](const std::string &model, const std::string &side) {
            arm::ArmState state(arm::model_from_name(model), arm_side(side));
            py::tuple joints(7);
            for (size_t i = 0; i < joints.size(); ++i)
                joints[i] = py::make_tuple(state.motor_id(i), arm::drive_name(state.drive(i)));
            return joints;
        });
        m.def("channel", [](const std::string &model, const std::string &side) {
            arm::ArmState state(arm::model_from_name(model), arm_side(side));
            py::list keys;
            std::optional<uint32_t> mask;
            for (const auto &rule : state.routes()) {
                keys.append(py::make_tuple(rule.value, rule.extended));
                if (rule.extended) mask = rule.mask;
            }
            return py::make_tuple(keys, mask, state.socketcan_period_s());
        });
        m.def("modes", [](const std::string &model) {
            using Mode = arm::ControlMode;
            const auto drive = arm::drive_from_name(model);
            py::dict result;
            for (const auto &[name, mode] : {std::pair{"PP", Mode::PP}, {"MIT", Mode::MIT}, {"CSP", Mode::CSP}})
                if (const auto value = arm::mode_value(drive, mode))
                    result[py::str(name)] = *value;
            return result;
        });
        m.def("identify", [](const std::string &side, const py::function &check) -> py::object {
            return identification(arm::identify(arm_side(side), [&](auto drive, auto id) {
                return check(drive, id).template cast<bool>();
            }));
        });
#ifdef LINKERBOT_ARM_HAS_DEVICE_RUNTIME
        m.def("identify_raw", [](const std::string &side, py::object raw, double response, double budget) {
            const auto which = arm_side(side);
            const auto io = native_can::borrow_can(raw);
            const auto start = tr::Clock::now();
            return identification([&] {
                py::gil_scoped_release unlock;
                return arm::identify_bus(which, response, budget, io.send, io.receive, [start] {
                    return std::chrono::duration<double>(tr::Clock::now() - start).count();
                });
            }());
        });
        m.def("identify_source", [](const std::string &side, double response, double deadline,
                                    const py::function &send, const py::function &receive,
                                    const std::function<double()> &now) {
            return identification(arm::identify_bus(arm_side(side), response, deadline,
                [&](const Message &frame, double timeout) {
                    send(frame.id, frame.is_extended, payload(frame), timeout);
                }, [&](double timeout) -> std::optional<Message> {
                    auto item = receive(timeout);
                    if (item.is_none()) return {};
                    const auto [id, extended, data] = item.cast<std::tuple<uint32_t, bool, std::string>>();
                    return input(id, data, extended);
                }, now));
        });
#endif
        m.def("probe", [](const std::string &model, uint8_t id) {
            const auto frame = wire::probe(arm::drive_from_name(model), id);
            return py::make_tuple(frame.id, frame.is_extended, payload(frame));
        });
        m.def("matches_probe", [](const std::string &model, uint8_t id, uint32_t rx_id,
                                  bool extended, const std::string &data) {
            return data.size() <= 8 && wire::matches_probe(arm::drive_from_name(model), id, input(rx_id, data, extended));
        });
        m.def("command", [](uint8_t op, std::optional<uint8_t> arg) {
            return payload(wire::command(0, op, arg));
        }, py::arg("op"), py::arg("arg") = py::none());
        m.def("write", [](uint8_t op, const std::string &data) {
            return payload(wire::write(0, op, word(data)));
        });
        m.def("float_word", [](double value) { return bytes(wire::float_word(value)); });
        m.def("read_float", [](const std::string &data) { return wire::read_float(word(data)); });
        m.def("unsigned_word", [](uint32_t value) { return bytes(wire::unsigned_word(value)); });
        m.def("read_integer", [](const std::string &data, bool is_signed) {
            const int64_t n = wire::read_unsigned(word(data));
            return is_signed && n >= 0x80000000LL ? n - 0x100000000LL : n;
        }, py::arg("data"), py::arg("signed") = false);
        m.def("v1_write", [](uint8_t op, double value) {
            return payload(wire::write(0, op, wire::float_word(value)));
        });
        m.attr("v1_limits") = py::cast(wire::v1_limits);
        m.def("v1_range", &wire::v1_range);
        m.def("v1_feedback", [](const std::string &data, const wire::Ranges &ranges) -> py::object {
            const auto item = wire::v1_feedback(input(0, data), ranges);
            if (!item)
                return py::none();
            return py::make_tuple(item->position, item->velocity, item->torque);
        });
        m.def("p7_feedforward", &wire::p7::feedforward);
        m.def("quantize", &wire::quantize);
        m.def("dequantize", &wire::dequantize);
        m.def("ptm", [](double position, double velocity, double kp, double kd, double torque) {
            return payload(wire::ptm(0, position, velocity, kp, kd, torque));
        });
        m.def("p7_state", [](uint8_t suffix) { return payload(wire::p7_state(0, suffix)); });
        m.def("p7_flash", [](uint8_t index, const std::optional<std::string> &data) {
            return payload(wire::p7_flash(0, index, optional_word(data)));
        }, py::arg("index"), py::arg("data") = py::none());
        m.def("flash_reply", [](uint8_t id, const std::string &data) {
            return reply(wire::flash_reply(id, input(wire::p7::flash_base + id, data)));
        });
        m.def("p7_feedback", [](const std::string &data) -> py::object {
            const auto item = wire::p7_feedback(input(0, data));
            if (!item)
                return py::none();
            const auto &motion = item->motion;
            return py::make_tuple(item->status, motion.position, motion.velocity, motion.torque,
                                  item->fault, item->temperature);
        });
        m.def("h75_gain", [](double n) { return bytes(wire::h75_gain(n)); });
        m.def("iq24", [](double n) { return bytes(wire::iq24(n)); });
        m.def("saturated_iq24", [](double n) { return bytes(wire::saturated_iq24(n)); });
        m.def("read_iq8", [](const std::string &data) {
            return wire::read_iq8(reinterpret_cast<const uint8_t *>(data.data()), data.size());
        });
        m.def("read_iq24", [](const std::string &data) { return wire::read_iq24(word(data)); });
        m.attr("h75_defaults") = wire::H75Scale::defaults;
        py::class_<wire::H75Scale>(m, "H75Scale")
            .def(py::init<double, double, double, double>())
            .def_static("motor_turns", &wire::H75Scale::motor_turns)
            .def_static("radians", &wire::H75Scale::radians)
            .def_static("motor_rpm", &wire::H75Scale::motor_rpm)
            .def_static("radians_s", &wire::H75Scale::radians_s)
            .def_static("profile_value", &wire::H75Scale::profile_value)
            .def_static("profile_fraction", &wire::H75Scale::profile_fraction)
            .def("position", [](const wire::H75Scale &s, double angle) { return bytes(s.position(angle)); })
            .def("profile", [](const wire::H75Scale &s, double value, bool velocity) {
                auto [data, effective] = s.profile(value, velocity);
                return py::make_tuple(bytes(data), effective);
            })
            .def("sensor", [](const wire::H75Scale &s, uint8_t op, const std::string &data) {
                return s.sensor(op, reinterpret_cast<const uint8_t *>(data.data()), data.size());
            })
            .def("feedback", [](const wire::H75Scale &s, const std::string &data) -> py::object {
                const auto item = s.feedback(input(0, data));
                if (!item)
                    return py::none();
                return py::make_tuple(item->position, item->velocity, item->current);
            });
        m.def("lite_id", &wire::lite_id);
        m.def("lite_feedback", [](uint32_t id, const std::string &data, double received,
                                   uint64_t previous) -> py::object {
            auto item = A7LiteState::decode(input(id, data, true), received);
            if (!item) return py::none();
            item->type2_count += previous;
            return feedback(*item);
        });
        m.def("lite_command", [](uint8_t type, bool flag) {
            return payload(wire::lite_command(0, type, flag));
        }, py::arg("type"), py::arg("flag") = false);
        m.def("lite_register", [](uint16_t index, const std::optional<std::string> &data) {
            return payload(wire::lite_register(0, index, optional_word(data)));
        }, py::arg("index"), py::arg("data") = py::none());
        m.def("lite_reply", [](uint8_t id, uint32_t rx_id, const std::string &data) {
            return reply(wire::lite_reply(id, input(rx_id, data, true)));
        });
        m.attr("mit_limits") = wire::lite::mit_limits;
        m.attr("mit_axis_limits") = wire::lite::axis_limits;
        m.attr("mit_hold_gains") = wire::lite::hold_gains;
        m.def("mit_hold", &wire::lite::hold);
        m.def("mit_validate", &wire::lite::validate_mit);
        m.def("lite_quantize", &wire::lite::quantize);
        m.def("mit", [](uint8_t id, double p, double v, double kp, double kd, double torque) {
            const auto frame = wire::mit(id, p, v, kp, kd, torque);
            return py::make_tuple(frame.id, payload(frame));
        });
        m.def("mit_axis", [](uint8_t id, size_t axis, const wire::lite::MitFields &fields) {
            const auto frame = wire::lite::encode_mit(id, axis, fields);
            return py::make_tuple(frame.id, payload(frame));
        });
    }
#endif

#ifdef LINKERBOT_HAS_ARM_LIFECYCLE
    void bind_lifecycle(py::module_ &parent) {
        namespace life = linkerbot::arm::lifecycle;
        auto m = parent.def_submodule("arm_lifecycle");
        py::register_exception<life::StateError>(m, "StateError");
#ifdef LINKERBOT_ARM_HAS_DEVICE_RUNTIME
        m.attr("startup_timeout_s") = life::startup_timeout_s;
        m.def("probe_motors", &life::probe_motors);
        m.def("status_signal", [] { return std::make_shared<tr::ChangeSignal>(); });
        m.def("wait_status", &life::wait_status, py::call_guard<py::gil_scoped_release>());
        m.def("read_parameters", [](const std::string &drive, const life::ReadScalar &read,
                                    const std::function<bool()> &enabled) {
            return life::read_parameters(linkerbot::arm::drive_from_name(drive), read, enabled);
        }, py::arg("drive"), py::arg("read"), py::arg("enabled") = py::none());
        m.def("read_ranges", &life::read_ranges);
        using wire::Maintenance;
        py::enum_<Maintenance>(m, "Maintenance")
            .value("RESET", Maintenance::ResetFault)
            .value("ZERO", Maintenance::CalibrateZero)
            .value("SAVE", Maintenance::SaveParameters);
        m.def("maintain", [](const std::string &drive, uint8_t id, Maintenance operation,
                             const py::function &send, const life::Delay &settle) {
            life::maintain(linkerbot::arm::drive_from_name(drive), id, operation,
                           [&](const auto &frame) { send(frame.id, frame.is_extended, payload(frame)); },
                           settle);
        });
        m.def("prepare_v1_poll", &life::prepare_v1_poll);
        m.def("initialize", [](const std::string &model, const life::Action &read, const life::Check &ready,
                               const std::function<void()> &ptm, const std::function<void()> &patch,
                               const life::Action &probe) {
            namespace arm = linkerbot::arm;
            return life::initialize(arm::layout(arm::model_from_name(model)), read, ready, ptm, patch, probe);
        });
#endif
        m.def("configure_modes", &life::configure_modes);
        m.def("inspect_active", &life::inspect_active);
        m.def("prepare_enable", &life::prepare_enable);
        m.def("enable", &life::enable);
        m.def("confirm_enable", &life::confirm_enable);
        m.def("motion_block", &life::motion_block);
        m.def("release_brakes", &life::release_brakes, py::arg("confirmed"), py::arg("entry"),
              py::arg("released"), py::arg("moving"), py::arg("hold_and_confirm"),
              py::arg("release"), py::arg("settle"), py::arg("rollback") = py::none(),
              py::arg("brake_count") = py::none());
        m.def("disable", &life::disable, py::arg("axes"), py::arg("lock"), py::arg("stop"),
              py::arg("brake_count") = py::none());
        m.def("confirm_stops", &life::confirm_stops);
        m.def("disable_h75", &life::disable_h75);
        m.def("configure_flash", [](bool current_loop, const py::function &read,
                                    const py::function &rest, const py::function &write,
                                    const py::function &save) -> py::object {
            const auto mismatch = life::configure_flash(
                current_loop,
                [&](uint8_t i) { return word(read(i).cast<std::string>()); },
                [&] { rest(); },
                [&](uint8_t i, const wire::Word &value) { write(i, bytes(value)); },
                [&] { save(); });
            if (!mismatch)
                return py::none();
            return py::make_tuple(mismatch->index, bytes(mismatch->actual), bytes(mismatch->expected));
        });
    }
#endif

    py::tuple wire_frames(const A7LiteState::Frames &batch) {
        py::tuple result(batch.size());
        for (size_t i = 0; i < batch.size(); ++i) {
            const auto &frame = batch[i];
            result[i] = py::make_tuple(
                frame.id, py::bytes(reinterpret_cast<const char *>(frame.data.data()), frame.dlc));
        }
        return result;
    }

    py::tuple feedback(const linkerbot::arm::A7LiteFeedback &item) {
        return py::make_tuple(item.drive_state, item.fault, item.angle, item.velocity,
                              item.torque, item.temperature, item.type2_count);
    }

    A7LiteState::Limits bounds(const std::optional<A7LiteState::Limits> &limits) {
        if (limits)
            return *limits;
        constexpr double inf = std::numeric_limits<double>::infinity();
        A7LiteState::Limits unbounded;
        unbounded.fill({-inf, inf});
        return unbounded;
    }

#ifdef LINKERBOT_HAS_ARM_DEVICE
    using linkerbot::arm::ArmState;

    py::tuple motion(const linkerbot::arm::JointFeedback &item) {
        return py::make_tuple(item.angle, item.velocity, item.current ? item.current : item.torque,
                              item.enabled, item.fault, item.temperature);
    }

    // Single-motor routes can consume full feedback without allocating a
    // python-can message. Register and flash replies retain the original route.
    py::object receive_standard(ArmState &state, tr::RouteInbox &inbox, double offset) {
        const auto packet = inbox.try_receive();
        if (!packet)
            return py::none();
        const auto at = std::chrono::duration<double>(packet->received_at.time_since_epoch()).count()
                        + offset;
        const auto &f = packet->message;
        if (f.is_extended || f.is_fd || f.is_brs || f.format == linkerbot::can::FrameFormat::kFd ||
            !f.is_rx.value_or(true) || f.dlc > 8 || f.dlc < 2)
            return py::tuple();
        const uint32_t axis = f.id - state.motor_id(0);
        if (axis < 7 && f.dlc == 8) {
            const auto type = state.drive(axis);
            // H75 enables combined feedback only after its capability probe.
            // Let that motor gate consumption before changing the native cache.
            if (type == wire::Drive::H75 && f.data[0] == wire::v1::h75_motion)
                return py::make_tuple(f.id, at, payload(f));
            if (type == wire::Drive::P7V2 ||
                (type == wire::Drive::A7V1 && (f.data[0] == wire::v1::zero_current || f.data[0] == wire::v1::write_position))) {
                const auto sample = state.consume(f, at);
                if (!sample)
                    return py::tuple();
                if (type == wire::Drive::P7V2)
                    return py::make_tuple(f.id, at, motion(*sample));
                return py::make_tuple(f.id, at, py::make_tuple(payload(f), motion(*sample)));
            }
        }
        return py::make_tuple(py::none(), at, native_can::routed_packet(*packet, py::none()));
    }

#ifdef LINKERBOT_ARM_HAS_DEVICE_RUNTIME
    tr::Deadline arm_deadline(double timeout_s) {
        const auto now = tr::Clock::now();
        if (!std::isfinite(timeout_s) || timeout_s <= 0 ||
            timeout_s >= std::chrono::duration<double>(tr::Deadline::max() - now).count())
            throw py::value_error("timeout_s must be a positive finite duration");
        return now + std::chrono::duration_cast<tr::Clock::duration>(
            std::chrono::duration<double>(timeout_s));
    }

    void bind_device(py::module_ &m) {
        using linkerbot::arm::ArmDevice;
        py::register_exception<linkerbot::arm::MotionStopped>(m, "_ArmMotionStopped",
                                                              m.attr("FaultedError").ptr());
        auto binding = py::class_<ArmDevice, std::shared_ptr<ArmDevice>>(
            m, "ArmDevice", py::release_gil_before_calling_cpp_dtor());
        py::class_<ArmDevice::LiteStatusProbe, std::shared_ptr<ArmDevice::LiteStatusProbe>>(
            m, "ArmLiteStatusProbe");
        binding.def(py::init([](const std::shared_ptr<tr::DeviceSession> &device,
                           const std::string &model, const std::string &side) {
                return std::make_shared<ArmDevice>(device, linkerbot::arm::model_from_name(model), arm_side(side));
            }))
            .def_property_readonly("inbox", &ArmDevice::inbox)
            .def_property_readonly("cycle", [](ArmDevice &device) -> tr::axis::AxisCycle & {
                return device.cycle();
            }, py::return_value_policy::reference_internal)
            .def_property_readonly("state", [](const std::shared_ptr<ArmDevice> &device) {
                return std::shared_ptr<ArmState>(device, &device->feedback_state());
            })
            .def_property_readonly("lite_state", [](const std::shared_ptr<ArmDevice> &device) {
                return std::shared_ptr<A7LiteState>(device, device->lite_state());
            })
            .def("read_lite_startup", [](ArmDevice &device, double timeout_s, double clock_offset) {
                const auto result = [&] {
                    py::gil_scoped_release unlock;
                    return device.read_lite_startup(arm_deadline(timeout_s), clock_offset);
                }();
                py::list reports;
                if (result.missing.empty()) {
                    for (size_t i = 0; i < result.parameters.size(); ++i) {
                        const auto id = device.state().motor_id(i);
                        const auto sample = device.lite_state()->latest(id);
                        if (sample) {
                            // Use the same projection as the ordinary receive adapter.
                            const auto wire_id = ((sample->type2 ? 2u : 24u) << 24)
                                | (uint32_t(id) << 8) | (sample->addressed_to_master ? wire::lite::master_id : 0u);
                            reports.append(py::make_tuple(i, wire_id, sample->received_at_s, feedback(*sample)));
                        }
                    }
                }
                return py::make_tuple(result.missing, result.parameters, result.discovery_elapsed_s, reports);
            })
            .def("read_scalar_startup", [](ArmDevice &device, double timeout_s, double clock_offset,
                                           const std::function<void()> &prepare_p7_wrists) {
                const auto deadline = arm_deadline(timeout_s);
                const auto result = [&] {
                    py::gil_scoped_release unlock;
                    return device.read_scalar_startup(deadline, clock_offset, prepare_p7_wrists);
                }();
                py::list feedback;
                if (result.missing.empty()) {
                    for (size_t i = 0; i < result.feedback.size(); ++i) {
                        const auto &q = result.feedback[i];
                        feedback.append(py::make_tuple(
                            q.angle, q.velocity, q.current ? q.current : q.torque,
                            q.enabled, q.motion_at_s, q.status_at_s, q.fault, q.temperature));
                    }
                }
                return py::make_tuple(result.missing, result.parameters,
                                      result.discovery_elapsed_s, feedback, result.ranges);
            }, py::arg("timeout_s"), py::arg("clock_offset"), py::arg("prepare_p7_wrists") = nullptr)
            .def("read_lite_register", [](ArmDevice &device, size_t axis, uint16_t index, double timeout_s,
                                          std::optional<uint64_t> enable_revision) {
                const auto deadline = arm_deadline(timeout_s);
                const auto value = [&] {
                    py::gil_scoped_release unlock;
                    return device.read_lite_register(axis, index, deadline, enable_revision);
                }();
                return bytes(value);
            }, py::arg("axis"), py::arg("index"), py::arg("timeout_s"),
               py::arg("enable_revision") = py::none())
            .def("begin_lite_status", [](ArmDevice &device, size_t axis, double timeout_s,
                                          std::optional<uint64_t> enable_revision) {
                return device.begin_lite_status(axis, arm_deadline(timeout_s), enable_revision);
            }, py::arg("axis"), py::arg("timeout_s"), py::arg("enable_revision") = py::none(),
               py::call_guard<py::gil_scoped_release>())
            .def("finish_lite_status", [](ArmDevice &device, const ArmDevice::LiteStatusProbe &probe,
                                           double timeout_s) {
                const auto deadline = timeout_s == 0 ? tr::Clock::now() : arm_deadline(timeout_s);
                const auto packet = device.finish_lite_status(probe, deadline);
                return std::chrono::duration<double>(packet.received_at.time_since_epoch()).count();
            }, py::call_guard<py::gil_scoped_release>())
            .def("begin_p7_status", [](ArmDevice &device, size_t axis, bool rest, double timeout_s,
                                        std::optional<uint64_t> enable_revision) {
                return device.begin_p7_status(axis, rest, arm_deadline(timeout_s), enable_revision);
            }, py::arg("axis"), py::arg("rest"), py::arg("timeout_s"), py::arg("enable_revision") = py::none(),
               py::call_guard<py::gil_scoped_release>())
            .def("finish_p7_status", [](ArmDevice &device, const ArmDevice::StatusProbe &probe, double timeout_s) {
                const auto deadline = timeout_s == 0 ? tr::Clock::now() : arm_deadline(timeout_s);
                const auto packet = device.finish_p7_status(probe, deadline);
                return std::chrono::duration<double>(packet.received_at.time_since_epoch()).count();
            }, py::call_guard<py::gil_scoped_release>())
            .def("configure_lite_report_off", [](ArmDevice &device, double timeout_s) {
                const auto deadline = arm_deadline(timeout_s);
                py::gil_scoped_release unlock;
                device.configure_lite_report_off(deadline);
            })
            .def("configure_lite_modes", [](ArmDevice &device, const std::array<std::string, 7> &input,
                                             bool moving, const std::function<void(size_t, std::optional<uint8_t>)> &observed,
                                             double timeout_s) {
                using linkerbot::arm::ControlMode;
                std::array<ControlMode, 7> modes;
                for (size_t i = 0; i < modes.size(); ++i) {
                    if (input[i] == "PP") modes[i] = ControlMode::PP;
                    else if (input[i] == "MIT") modes[i] = ControlMode::MIT;
                    else if (input[i] == "CSP") modes[i] = ControlMode::CSP;
                    else throw py::value_error("Unsupported A7 Lite run mode");
                }
                const auto deadline = arm_deadline(timeout_s);
                py::gil_scoped_release unlock;
                device.configure_lite_modes(modes, moving, observed, deadline);
            })
            .def("cancel_lifecycle_writes", &ArmDevice::cancel_lifecycle_writes)
            .def("write_lite_stop", [](ArmDevice &device, size_t axis, double timeout_s) {
                device.write_lite_stop(axis, arm_deadline(timeout_s));
            }, py::call_guard<py::gil_scoped_release>())
            .def("write_lite_enable", [](ArmDevice &device, size_t axis, bool enabled, double timeout_s,
                                         std::optional<uint64_t> enable_revision) {
                return device.write_lite_enable(axis, enabled, arm_deadline(timeout_s), enable_revision);
            }, py::arg("axis"), py::arg("enabled"), py::arg("timeout_s"),
               py::arg("enable_revision") = py::none(), py::call_guard<py::gil_scoped_release>())
            .def("write_drive_enable", [](ArmDevice &device, size_t axis, bool enabled, double timeout_s,
                                          std::optional<uint64_t> enable_revision) {
                return device.write_drive_enable(axis, enabled, arm_deadline(timeout_s), enable_revision);
            }, py::arg("axis"), py::arg("enabled"), py::arg("timeout_s"),
               py::arg("enable_revision") = py::none(), py::call_guard<py::gil_scoped_release>())
            .def("write_scalar_mode", [](ArmDevice &device, size_t axis, uint8_t mode, double timeout_s,
                                         std::optional<uint64_t> enable_revision) {
                device.write_scalar_mode(axis, mode, arm_deadline(timeout_s), enable_revision);
            }, py::arg("axis"), py::arg("mode"), py::arg("timeout_s"),
               py::arg("enable_revision") = py::none(), py::call_guard<py::gil_scoped_release>())
            .def("write_lite_register", [](ArmDevice &device, size_t axis, uint16_t index,
                                           const std::string &data, double timeout_s,
                                           std::optional<uint64_t> enable_revision) {
                const auto value = word(data);
                const auto deadline = arm_deadline(timeout_s);
                py::gil_scoped_release unlock;
                device.write_lite_register(axis, index, value, deadline, enable_revision);
            }, py::arg("axis"), py::arg("index"), py::arg("data"), py::arg("timeout_s"),
               py::arg("enable_revision") = py::none())
            .def("write_lite_reporting", [](ArmDevice &device, size_t axis, bool enabled, double timeout_s,
                                             std::optional<uint64_t> enable_revision) {
                device.write_lite_reporting(axis, enabled, arm_deadline(timeout_s), enable_revision);
            }, py::arg("axis"), py::arg("enabled"), py::arg("timeout_s"),
               py::arg("enable_revision") = py::none(), py::call_guard<py::gil_scoped_release>())
            .def("write_h75_hold", [](ArmDevice &device, size_t axis, const std::string &data, double timeout_s,
                                      std::optional<uint64_t> enable_revision) {
                const auto value = word(data);
                const auto deadline = arm_deadline(timeout_s);
                py::gil_scoped_release unlock;
                device.write_h75_hold(axis, value, deadline, enable_revision);
            }, py::arg("axis"), py::arg("data"), py::arg("timeout_s"), py::arg("enable_revision") = py::none())
            .def("write_h75_brake", [](ArmDevice &device, size_t axis, bool release, double timeout_s,
                                        std::optional<uint64_t> enable_revision) {
                device.write_h75_brake(axis, release, arm_deadline(timeout_s), enable_revision);
            }, py::arg("axis"), py::arg("release"), py::arg("timeout_s"),
               py::arg("enable_revision") = py::none(), py::call_guard<py::gil_scoped_release>())
            .def("write_maintenance", [](ArmDevice &device, size_t axis, wire::Maintenance operation,
                                          double timeout_s, std::optional<uint64_t> enable_revision) {
                const auto start = tr::Clock::now();
                device.write_maintenance(axis, operation, arm_deadline(timeout_s) - start, enable_revision);
            }, py::arg("axis"), py::arg("operation"), py::arg("timeout_s"),
               py::arg("enable_revision") = py::none(), py::call_guard<py::gil_scoped_release>())
            .def("read_p7_flash", [](ArmDevice &device, size_t axis, uint8_t index, double timeout_s,
                                     std::optional<uint64_t> enable_revision) {
                const auto deadline = arm_deadline(timeout_s);
                const auto value = [&] {
                    py::gil_scoped_release unlock;
                    return device.read_p7_flash(axis, index, deadline, enable_revision);
                }();
                return bytes(value);
            }, py::arg("axis"), py::arg("index"), py::arg("timeout_s"),
               py::arg("enable_revision") = py::none())
            .def("read_scalar_diagnostic", [](ArmDevice &device, size_t axis, uint8_t opcode, double timeout_s) {
                const auto deadline = arm_deadline(timeout_s);
                const auto frame = [&] {
                    py::gil_scoped_release unlock;
                    return device.read_scalar_diagnostic(axis, opcode, deadline);
                }();
                return py::bytes(reinterpret_cast<const char *>(frame.data.data() + 1), frame.dlc - 1);
            })
            .def("read_scalar_state", [](ArmDevice &device, size_t axis, uint8_t opcode,
                                          double timeout_s, std::optional<uint64_t> enable_revision) {
                const auto packet = [&] {
                    py::gil_scoped_release unlock;
                    return device.read_scalar_state(axis, opcode, arm_deadline(timeout_s), enable_revision);
                }();
                const auto &frame = packet.message;
                return py::make_tuple(
                    py::bytes(reinterpret_cast<const char *>(frame.data.data() + 1), frame.dlc - 1),
                    std::chrono::duration<double>(packet.received_at.time_since_epoch()).count());
            }, py::arg("axis"), py::arg("opcode"), py::arg("timeout_s"),
               py::arg("enable_revision") = py::none())
            .def("begin_scalar_state", [](ArmDevice &device, size_t axis, uint8_t opcode, double timeout_s,
                                           std::optional<uint64_t> enable_revision) {
                return device.begin_scalar_state(axis, opcode, arm_deadline(timeout_s), enable_revision);
            }, py::arg("axis"), py::arg("opcode"), py::arg("timeout_s"),
               py::arg("enable_revision") = py::none(), py::call_guard<py::gil_scoped_release>())
            .def("finish_scalar_state", [](ArmDevice &device, const ArmDevice::StatusProbe &probe,
                                            double timeout_s) {
                const auto packet = [&] {
                    py::gil_scoped_release unlock;
                    return device.finish_scalar_state(probe,
                        timeout_s == 0 ? tr::Clock::now() : arm_deadline(timeout_s));
                }();
                const auto &frame = packet.message;
                return py::make_tuple(
                    py::bytes(reinterpret_cast<const char *>(frame.data.data() + 1), frame.dlc - 1),
                    std::chrono::duration<double>(packet.received_at.time_since_epoch()).count());
            })
            .def("enable_io_revision", &ArmDevice::enable_io_revision)
            .def("interrupt_enable_io", &ArmDevice::interrupt_enable_io)
            .def("write_p7_flash", [](ArmDevice &device, size_t axis, uint8_t index,
                                      const std::string &data, double timeout_s,
                                      std::optional<uint64_t> enable_revision) {
                const auto value = word(data);
                const auto deadline = arm_deadline(timeout_s);
                py::gil_scoped_release unlock;
                device.write_p7_flash(axis, index, value, deadline, enable_revision);
            }, py::arg("axis"), py::arg("index"), py::arg("data"), py::arg("timeout_s"),
               py::arg("enable_revision") = py::none())
            .def("poll_stats", &ArmDevice::poll_stats)
            .def("start_polling", [](ArmDevice &device, double period_s) {
                device.start_polling(period_s);
            }, py::call_guard<py::gil_scoped_release>())
            .def("stop_polling", &ArmDevice::stop_polling, py::call_guard<py::gil_scoped_release>());
#ifdef LINKERBOT_ARM_HAS_H75_PRO_CONTROL
        m.attr("arm_pro_control_revision") = py::int_(2);
        namespace planning = linkerbot::arm::planning;
        binding
            .def("pro_snapshot", [](ArmDevice &device, uint64_t after, double timeout_s) -> py::object {
                const auto sample = [&] {
                    if (timeout_s == 0) return device.h75_pro_snapshot(after);
                    const auto deadline = arm_deadline(timeout_s);
                    py::gil_scoped_release unlock;
                    return device.wait_h75_pro_snapshot(after, deadline);
                }();
                if (!sample) return py::none();
                py::tuple angles(7), speeds(7), currents(7);
                for (size_t i = 0; i < 7; ++i) {
                    const auto &axis = sample->joints[i];
                    angles[i] = axis.angle.value();
                    speeds[i] = axis.velocity.value();
                    currents[i] = axis.current.value();
                }
                return py::make_tuple(sample->sequence, sample->captured_at_s, angles, speeds, currents);
            })
            .def("disconnect_snapshots", &ArmDevice::disconnect_h75_pro_snapshots,
                 py::call_guard<py::gil_scoped_release>())
            .def("calibration", [](ArmDevice &device) {
                const auto c = device.h75_pro_calibration();
                return std::make_pair(c.motor_turns_per_joint_turn, c.motor_zero_turns);
            }, py::call_guard<py::gil_scoped_release>())
            .def("read_feedback", [](ArmDevice &device, double timeout_s) {
                const auto deadline = arm_deadline(timeout_s);
                const auto snapshot = [&] {
                    py::gil_scoped_release unlock;
                    return device.read_feedback(deadline);
                }();
                py::tuple turns(7), speeds(7), currents(7);
                for (size_t i = 0; i < 7; ++i) {
                    const auto &axis = snapshot.joints[i];
                    turns[i] = axis.h75_pro ? axis.h75_pro->motor_turns : axis.angle;
                    speeds[i] = axis.h75_pro ? axis.h75_pro->velocity_fraction : axis.velocity;
                    currents[i] = axis.current ? axis.current : axis.torque;
                }
                return py::make_tuple(snapshot.sequence, snapshot.captured_at_s, turns, speeds, currents);
            })
            .def("read_diagnostics", [](ArmDevice &device, double timeout_s) {
                const auto deadline = arm_deadline(timeout_s);
                const auto axes = [&] {
                    py::gil_scoped_release unlock;
                    return device.read_diagnostics(deadline);
                }();
                py::tuple result(axes.size());
                for (size_t i = 0; i < axes.size(); ++i) {
                    const auto &axis = axes[i];
                    const auto &pro = *axis.h75_pro;
                    result[i] = py::make_tuple(axis.motor_id, *axis.enabled, *axis.mode, *axis.temperature,
                                              *pro.driver_temperature_c, *pro.bus_voltage_v,
                                              pro.current_full_scale_a,
                                              py::bytes(reinterpret_cast<const char *>(pro.alarm.data()),
                                                        pro.alarm_bytes));
                }
                return result;
            })
            .def("start_polling", &ArmDevice::start_h75_pro_polling, py::call_guard<py::gil_scoped_release>());
        using linkerbot::arm::ControlMode;
#ifdef LINKERBOT_ARM_HAS_H75_PRO_ZERO
        binding.def("calibrate_zero", [](ArmDevice &device, double timeout_s, uint64_t epoch) {
            device.calibrate_pro_zero(arm_deadline(timeout_s), epoch);
        }, py::call_guard<py::gil_scoped_release>());
#endif
#ifdef LINKERBOT_ARM_HAS_H75_PRO_PROFILE
        using linkerbot::arm::H75Profile;
        binding
            .def("enable_pp", [](ArmDevice &device, double timeout_s, uint64_t epoch) {
                device.enable_pro_mode(ControlMode::PP, arm_deadline(timeout_s), epoch);
            }, py::call_guard<py::gil_scoped_release>())
            .def("reset_error", [](ArmDevice &device, double timeout_s, uint64_t epoch) {
                device.reset_pro_error(arm_deadline(timeout_s), epoch);
            }, py::call_guard<py::gil_scoped_release>())
            .def("set_profile", [](ArmDevice &device, const ArmState::Angles &values,
                                   const std::string &kind, double timeout_s, uint64_t epoch) {
                H75Profile profile;
                if (kind == "velocity") profile = H75Profile::Velocity;
                else if (kind == "acceleration") profile = H75Profile::Acceleration;
                else if (kind == "deceleration") profile = H75Profile::Deceleration;
                else throw std::invalid_argument("Unsupported H75 Pro profile");
                device.write_pro_profile(profile, values, arm_deadline(timeout_s), epoch);
            }, py::call_guard<py::gil_scoped_release>());
#endif
        binding
            .def("set_calibration", [](ArmDevice &device, const std::optional<ArmState::Angles> &ratios,
                                       const std::optional<ArmState::Angles> &zeros, double timeout_s) {
                device.set_h75_pro_calibration(ratios, zeros, arm_deadline(timeout_s));
            }, py::call_guard<py::gil_scoped_release>())
            .def("read_positions", [](ArmDevice &device, bool angles, double timeout_s) {
                return device.read_h75_pro_positions(arm_deadline(timeout_s), angles);
            }, py::call_guard<py::gil_scoped_release>())
            .def("target_replies", &ArmDevice::h75_pro_target_replies)
            .def("set_control_mode", [](ArmDevice &device, const std::string &requested, double timeout_s,
                                        std::optional<uint64_t> epoch) {
                ControlMode mode;
                if (requested == "PP") mode = ControlMode::PP;
                else if (requested == "CSP") mode = ControlMode::CSP;
                else if (requested == "CURRENT") mode = ControlMode::Current;
                else throw std::invalid_argument("Unsupported H75 Pro control mode");
                device.configure_pro_mode(mode, arm_deadline(timeout_s), epoch);
            }, py::arg("mode"), py::arg("timeout_s"), py::arg("expected_epoch") = py::none(),
               py::call_guard<py::gil_scoped_release>())
            .def("is_software_stopped", &ArmDevice::h75_pro_software_stopped)
            .def("pro_stop_pending", &ArmDevice::h75_pro_stop_pending)
            .def("is_moving", &ArmDevice::h75_pro_moving)
            .def("motion_epoch", &ArmDevice::h75_pro_motion_epoch)
            .def("pro_enable_state", [](ArmDevice &device, bool refresh, double timeout_s) {
                const auto deadline = arm_deadline(timeout_s);
                const auto [axes, released] = [&] {
                    py::gil_scoped_release unlock;
                    return device.h75_pro_enable_state(refresh, deadline);
                }();
                py::tuple joints(axes.size());
                for (size_t i = 0; i < axes.size(); ++i) {
                    const auto &axis = axes[i];
                    const bool fault = axis.h75_pro.value().has_alarm();
                    joints[i] = py::make_tuple(axis.motor_id, axis.enabled, axis.status_at_s, fault, released,
                                              axis.pro_target_valid_until() > tr::Clock::now());
                }
                return joints;
            })
            .def("set_target_age", &ArmDevice::set_h75_pro_target_age, py::call_guard<py::gil_scoped_release>())
            .def("target_health", [](ArmDevice &device) {
                const auto h = device.h75_pro_target_health();
                return py::make_tuple(h.accepted, h.dispatched, h.superseded, h.failed, h.expired,
                                      h.last, h.last ? h.last->result().total_frames : 0);
            })
            .def("set_targets", [](ArmDevice &device, const std::map<size_t, double> &angles,
                                   const ArmState::Limits &limits, bool latest, std::optional<uint64_t> epoch,
                                   std::optional<double> until) {
                const auto deadline = native_can::send_options({}, 0, until, {}).deadline;
                (void)device.set_h75_pro_targets(angles, limits, latest, deadline, epoch);
            }, py::arg("angles"), py::arg("limits"), py::arg("latest"), py::arg("expected_epoch") = py::none(),
               py::arg("until") = py::none(),
               py::call_guard<py::gil_scoped_release>())
            .def("move_j", [](ArmDevice &device, const ArmState::Angles &goal, const ArmState::Limits &limits,
                              double timeout_s, const planning::Profiles &profiles, uint64_t epoch) {
                device.move_h75_pro_j(goal, limits, arm_deadline(timeout_s), profiles, epoch);
            }, py::call_guard<py::gil_scoped_release>());
#ifdef LINKERBOT_ARM_HAS_KINEMATICS
        binding
            .def("move_l", [](ArmDevice &device, const planning::Pose &goal,
                              const planning::Kinematics &chain, const ArmState::Limits &limits,
                              double timeout_s, const std::array<double, 4> &rates, const planning::Profiles &profiles,
                              const std::optional<planning::Pose> &pose, const std::optional<ArmState::Angles> &angles,
                              uint64_t epoch) -> py::object {
                const auto deadline = arm_deadline(timeout_s);
                const auto plan = [&] {
                    py::gil_scoped_release unlock;
                    return device.move_h75_pro_l(goal, chain, limits, deadline,
                        {rates[0], rates[1], rates[2], rates[3]}, profiles, pose, angles, epoch);
                }();
                if (!plan) return py::none();
                auto summary = arm_line_summary(plan->waypoints, rates[0], plan->measured, plan->scale,
                                                plan->duration, plan->velocity, plan->angular_velocity);
                summary["joint_limits_applied"] = true;
                return summary;
            });
#endif
        using FieldReader = decltype(&ArmDevice::read_h75_pro_currents);
        for (const auto &[name, method] : std::array<std::pair<const char *, FieldReader>, 3>{{
                 {"read_currents", &ArmDevice::read_h75_pro_currents},
                 {"read_velocities", &ArmDevice::read_h75_pro_velocities},
                 {"read_temperatures", &ArmDevice::read_h75_pro_temperatures},
             }}) {
            binding.def(name, [method](ArmDevice &device, double timeout_s) {
                return (device.*method)(arm_deadline(timeout_s));
            }, py::call_guard<py::gil_scoped_release>());
        }
        using ProControl = decltype(&ArmDevice::enable_pro);
        for (const auto &[name, method] : std::array<std::pair<const char *, ProControl>, 2>{{
                 {"enable", &ArmDevice::enable_pro}, {"release_brakes", &ArmDevice::release_pro},
             }}) {
            binding.def(name, [method](ArmDevice &device, double timeout_s, std::optional<uint64_t> epoch) {
                (device.*method)(arm_deadline(timeout_s), epoch);
            }, py::arg("timeout_s"), py::arg("expected_epoch") = py::none(), py::call_guard<py::gil_scoped_release>());
        }
        for (const auto &[name, method] : std::array<std::pair<const char *, void (ArmDevice::*)(tr::Deadline)>, 6>{{
                 {"disable", &ArmDevice::disable_checked}, {"lock_brakes", &ArmDevice::lock_h75_pro_brakes},
                 {"emergency_stop", &ArmDevice::emergency_stop_h75_pro}, {"resume", &ArmDevice::resume_h75_pro},
                 {"stop", &ArmDevice::stop_h75_pro_motion}, {"shutdown", &ArmDevice::shutdown_h75_pro},
             }}) {
            binding.def(name, [method](ArmDevice &device, double timeout_s) {
                (device.*method)(arm_deadline(timeout_s));
            }, py::call_guard<py::gil_scoped_release>());
        }
#endif
    }
#endif

    void bind_state(py::module_ &m) {
        m.def("arm_limit_stream_target", &linkerbot::arm::planning::limit_stream_target);
#ifdef LINKERBOT_ARM_HAS_DEVICE_RUNTIME
        bind_device(m);
#endif
        py::class_<ArmState, std::shared_ptr<ArmState>>(m, "ArmState")
            .def(py::init([](const std::string &model, const std::string &side) {
                const auto type = linkerbot::arm::model_from_name(model);
                if (linkerbot::arm::wrist_drive(type) == linkerbot::arm::protocol::Drive::A7Lite)
                    throw py::value_error("Expected a standard-frame arm");
                return std::make_shared<ArmState>(type, arm_side(side));
            }))
            .def("set_ranges", &ArmState::set_ranges)
            .def("set_scale", &ArmState::set_scale)
            .def("set_wrist", &ArmState::set_wrist)
            .def("encode_positions", [](const ArmState &state, const ArmState::Angles &angles,
                                        const std::optional<ArmState::Limits> &limits) {
                return wire_frames(state.encode_positions(angles, bounds(limits)));
            })
            .def("consume", [](ArmState &state, uint32_t id, const std::string &data,
                               double received) -> py::object {
                const auto item = state.consume(input(id, data), received);
                if (!item) return py::none();
                return motion(*item);
            })
            .def("consume_fields", [](ArmState &state, uint32_t id, const std::string &data,
                                      double received) -> py::object {
                const auto item = state.consume(input(id, data), received);
                if (!item) return py::none();
                constexpr double nan = std::numeric_limits<double>::quiet_NaN();
                const auto &at = item->motion_at_s;
                const auto effort = item->current ? item->current : item->torque;
                return py::make_tuple(item->angle.value_or(nan), item->velocity.value_or(nan),
                                      effort.value_or(nan), at[0], at[1], at[2]);
            })
            .def("try_receive", &receive_standard)
            .def("restart_snapshots", &ArmState::restart_snapshots)
            .def("snapshot", [](const ArmState &state, uint64_t after) -> py::object {
                const auto sample = state.snapshot(after);
                if (!sample) return py::none();
                py::tuple angles(7), speeds(7), third(7);
                for (size_t i = 0; i < 7; ++i) {
                    const auto &axis = sample->joints[i];
                    if (!axis.angle || !axis.velocity || (!axis.current && !axis.torque))
                        return py::none(); // The legacy tuple is in joint units.
                    angles[i] = *axis.angle;
                    speeds[i] = *axis.velocity;
                    third[i] = axis.current ? *axis.current : *axis.torque;
                }
                return py::make_tuple(sample->sequence, sample->captured_at_s, angles, speeds, third);
            }, py::arg("after") = 0);
    }
#endif

    // Only used when all routes have a single motor subscriber. Preserve the
    // original packet for register replies. Never retry rejected feedback
    // through a path which has already discarded the native frame flags.
    py::object try_receive(A7LiteState &state, tr::RouteInbox &inbox, double offset) {
        auto packet = inbox.try_receive();
        if (!packet)
            return py::none();
        const auto at = std::chrono::duration<double>(packet->received_at.time_since_epoch()).count()
                        + offset;
        if (auto sample = state.consume(packet->message, at))
            return py::make_tuple(packet->message.id, at, feedback(*sample));
        if ((packet->message.id >> 24) != 17)
            return py::tuple();
        return py::make_tuple(py::none(), at, native_can::routed_packet(*packet, py::none()));
    }

    py::object consume(A7LiteState &state, uint32_t id, const py::bytearray &data,
                       double received, bool is_rx) {
        if (PyByteArray_Size(data.ptr()) != 8)
            return py::none();
        linkerbot::can::Message frame;
        frame.id = id;
        frame.dlc = 8;
        frame.is_extended = true; // Adapter has already checked classic data frame flags.
        frame.is_rx = is_rx;
        std::memcpy(frame.data.data(), PyByteArray_AsString(data.ptr()), 8);
        auto item = state.consume(frame, received);
        if (!item)
            return py::none();
        return feedback(*item);
    }

    py::object snapshot(const A7LiteState &state, uint64_t after) {
        auto sample = state.snapshot(after);
        if (!sample)
            return py::none();
        py::tuple angles(7), speeds(7), torques(7);
        for (size_t i = 0; i < sample->joints.size(); ++i) {
            const auto &axis = sample->joints[i];
            angles[i] = axis.angle;
            speeds[i] = axis.velocity;
            torques[i] = axis.torque;
        }
        return py::make_tuple(sample->sequence, sample->captured_at_s, angles, speeds, torques);
    }
} // namespace

void bind_arm_device(py::module_ &m) {
#ifdef LINKERBOT_HAS_MOTOR_PROTOCOL
    bind_protocol(m);
#endif
#ifdef LINKERBOT_HAS_ARM_DEVICE
    bind_state(m);
#endif
#ifdef LINKERBOT_HAS_ARM_LIFECYCLE
    bind_lifecycle(m);
#endif
    py::class_<A7LiteState, std::shared_ptr<A7LiteState>>(m, "A7LiteState")
        .def(py::init([](const std::string &side) {
            if (side != "left" && side != "right")
                throw py::value_error("A7 Lite side must be left or right");
            return std::make_shared<A7LiteState>(side == "left" ? Side::kLeft : Side::kRight);
        }))
        .def("encode_positions", [](const A7LiteState &state, const A7LiteState::Angles &angles,
                                    const std::optional<A7LiteState::Limits> &limits) {
            return wire_frames(state.encode_positions(angles, bounds(limits)));
        })
#ifdef LINKERBOT_HAS_ARM_DEVICE
        .def("encode_targets", [](const A7LiteState &state, const A7LiteState::Angles &angles,
                                  const std::optional<A7LiteState::Limits> &limits,
                                  const A7LiteState::MitTargets &mit) {
            return wire_frames(state.encode_targets(angles, bounds(limits), mit));
        })
#endif
        .def("report_off_queries", [](const A7LiteState &state) {
            return wire_frames(state.report_off_queries());
        })
        .def("consume", &consume)
        .def("try_receive", &try_receive)
        .def("restart_snapshots", &A7LiteState::restart_snapshots)
        .def("snapshot", &snapshot, py::arg("after") = 0);
}
