#include "raw.hpp"
#include <algorithm>
#include <linkerbot/hand/identity.hpp>
#include <linkerbot/hand/l6/force_sensor.hpp>
#include <linkerbot/hand/l6/torque.hpp>
#include <linkerbot/hand/protocol/classic_vectors.hpp>
#include <linkerbot/hand/protocol/classic_identity.hpp>
#include <linkerbot/hand/runtime/connection.hpp>
#include <linkerbot/hand/runtime/poll_deadline.hpp>
#include <linkerbot/hand/runtime/transaction_window.hpp>
#include <linkerbot/transport/transaction_cycle.hpp>
#include <pybind11/stl.h>

namespace py = pybind11;
namespace hand = linkerbot::hand;
namespace classic = hand::protocol::classic;
namespace {
    struct ClassicIdentityMismatch : std::runtime_error { using std::runtime_error::runtime_error; };
    struct ClassicIdentityProtocol : std::invalid_argument { using std::invalid_argument::invalid_argument; };

    py::bytes payload(const linkerbot::can::Message &message) {
        return {reinterpret_cast<const char *>(message.data.data()), message.dlc};
    }

    template<class Frames> py::tuple packets(const Frames &frames) {
        py::tuple data(frames.size());
        for (size_t i = 0; i < frames.size(); ++i)
            data[i] = payload(frames[i]);
        return data;
    }

    template<class Frames> py::tuple slots(const Frames &parts) {
        py::tuple result(parts.size());
        for (size_t i = 0; i < parts.size(); ++i) {
            const auto &part = parts[i];
            py::tuple layout(part.count);
            for (size_t j = 0; j < part.count; ++j) {
                const auto joint = part.joints[j];
                layout[j] = joint == hand::l20::kNoJoint ? py::none() : py::cast(joint);
            }
            result[i] = py::make_tuple(part.cmd, layout);
        }
        return result;
    }
}

void bind_hand_classic(py::module_ &parent) {
    // CAN cycles run their own wire clock. For serial and explicit actors
    // use the SDK's same due-selection rule with the caller's virtual clock.
    auto schedule = parent.def_submodule("hand_schedule");
    schedule.def("next_command", [](double due, double now, double period) {
        return linkerbot::transport::cycle::next_command(due, now, period, 0.00025);
    });
    schedule.def("baseline", [](const std::string &name, bool hop, bool thresholds) {
        const auto &models = hand::supported_models();
        auto model = std::find_if(models.begin(), models.end(), [&](auto m) { return name == hand::model_spelling(m); });
        if (model == models.end())
            throw py::value_error("unknown hand for initialization");
        using S = hand::TelemetrySemantic;
        std::vector<std::string> names;
        for (auto semantic : hand::runtime::baseline_semantics(*model, hop, thresholds)) {
            switch (semantic) {
            case S::kAngles: names.emplace_back("angles"); break;
            case S::kFaults: names.emplace_back("faults"); break;
            case S::kCurrentLimits: names.emplace_back("current_limits"); break;
            case S::kCurrents: names.emplace_back("currents"); break;
            case S::kStallDetectionTimes: names.emplace_back("stall_detection_times"); break;
            case S::kStallThresholds: names.emplace_back("stall_thresholds"); break;
            case S::kStallHoldCurrents: names.emplace_back("stall_hold_currents"); break;
            default: throw py::value_error("unsupported baseline semantic");
            }
        }
        return names;
    });
    using Admission = hand::runtime::ConnectionAdmission;
    py::class_<Admission>(schedule, "ConnectionAdmission")
        .def(py::init<>())
        .def_property_readonly("generation", &Admission::generation)
        .def_property_readonly("next_generation", &Admission::next_generation)
        .def_property_readonly("closing", &Admission::closing)
        .def_property_readonly("ready", &Admission::ready)
        .def_property_readonly("admitting", &Admission::admitting)
        .def("active", &Admission::active)
        .def("begin_open", &Admission::begin_open)
        .def("begin_close", &Admission::begin_close)
        .def("stop_admission", &Admission::stop_admission)
        .def("invalidate", &Admission::invalidate)
        .def("commit", &Admission::commit);
    using Poll = hand::runtime::PollState;
    py::class_<Poll>(schedule, "PollState")
        .def(py::init<double, double, bool>())
        .def_readonly("requested_hz", &Poll::rate)
        .def_readonly("period_s", &Poll::period)
        .def_readonly("next_deadline_s", &Poll::next)
        .def_readonly("started_at_s", &Poll::started)
        .def_readonly("installed_at_s", &Poll::installed)
        .def_readonly("completed_reads", &Poll::reads)
        .def_readonly("command_feedback_samples", &Poll::commands)
        .def_readonly("feedback_samples", &Poll::feedback)
        .def_readonly("missed_deadlines", &Poll::missed)
        .def_readonly("timeouts", &Poll::timeouts)
        .def_readonly("paused", &Poll::paused)
        .def("rearm", &Poll::rearm)
        .def("set_rate", &Poll::set_rate)
        .def("reset", &Poll::reset)
        .def("advance", &Poll::advance)
        .def("complete", &Poll::complete)
        .def("command", &Poll::command)
        .def("timeout", &Poll::timeout)
        .def("missed_before", &Poll::missed_before);
    using Recovery = hand::runtime::RecoveryWindow;
    py::class_<Recovery>(schedule, "RecoveryWindow")
        .def(py::init<double, bool>(), py::arg("initial"), py::arg("automatic") = true)
        .def_readonly("running", &Recovery::running)
        .def_readonly("due_at_s", &Recovery::due)
        .def_readonly("deadline_at_s", &Recovery::deadline)
        .def("begin", &Recovery::begin)
        .def("prepared", &Recovery::prepared)
        .def("disconnected", &Recovery::disconnected)
        .def("next_attempt", &Recovery::next_attempt)
        .def("ready", &Recovery::ready)
        .def("finish", &Recovery::finish)
        .def_static("retry_quiet", &Recovery::retry_quiet);
    schedule.def("stage_budget", &hand::runtime::stage_budget);
    // Injected backends may use arbitrary hashable keys. Keep them in the
    // caller-owned dict so the native wire worker never retains Python handles.
    schedule.def("record_stage", [](py::dict &history, py::object key, double started, double now) {
        const auto elapsed = std::max(0., now - started);
        if (history.contains(key)) {
            const auto previous = history[key].cast<double>();
            if (PyDict_DelItem(history.ptr(), key.ptr()) < 0)
                throw py::error_already_set();
            history[key] = py::float_(hand::runtime::stage_estimate(previous, elapsed));
        } else {
            if (history.size() >= hand::runtime::kStageHistoryCapacity) {
                const auto oldest = (*history.begin()).first;
                if (PyDict_DelItem(history.ptr(), oldest.ptr()) < 0)
                    throw py::error_already_set();
            }
            history[key] = py::float_(elapsed);
        }
    });
    using Guard = hand::runtime::DispatchFence<double>;
    using Window = hand::runtime::ResponseWindow<double>;
    py::class_<Guard>(schedule, "DispatchGuard")
        .def(py::init<>())
        .def_readonly("not_before_s", &Guard::not_before)
        .def("reserve", &Guard::reserve)
        .def("wait", &Guard::wait, py::arg("now"), py::arg("earliest"), py::arg("deadline"),
             py::arg("settle") = true);
    py::class_<Window>(schedule, "ResponseWindow")
        .def(py::init([](double claim, std::optional<uint64_t> order, double sent, double timeout,
                         std::optional<double> deadline) {
            return Window{claim, order, deadline ? std::min(*deadline, sent + timeout) : sent + timeout};
        }))
        .def_readonly("deadline", &Window::deadline)
        .def_static("after_claim", &Window::after_claim)
        .def("admit", &Window::admit);
    schedule.def("select", [](const py::dict &states, const py::dict &order, double limit) {
        hand::runtime::DuePoll<double, unsigned> due{limit};
        py::object key = py::none();
        for (auto [semantic, state] : states) {
            if (!state.attr("paused").cast<bool>() &&
                due.consider(state.attr("next_deadline_s").cast<double>(), order[semantic].cast<unsigned>()))
                key = py::reinterpret_borrow<py::object>(semantic);
        }
        return key;
    });
    schedule.def("advance", [](double when, double period, double now) {
        auto count = hand::runtime::advance_poll(when, period, now);
        return py::make_tuple(when, count);
    });
    schedule.attr("MAX_ANGLE_RESERVATIONS_PER_READ") = hand::runtime::kMaxAngleReservationsPerRead;
    schedule.def("angle_poll_delay", &hand::runtime::angle_poll_delay);
    schedule.def("interstage_angles", [](bool queued, bool allow_handoff, const py::function &dispatch,
                                         const py::function &feedback, const py::function &wait) {
        return hand::runtime::interstage_angles(
            queued, allow_handoff, [&] { return dispatch().cast<std::optional<bool>>(); },
            [&] { return feedback().cast<bool>(); },
            [&](double seconds) { return wait(seconds).cast<bool>(); });
    });
    auto m = parent.def_submodule("hand_classic");
    using Identity = classic::IdentityCollector;
    m.attr("left_can_id") = hand::l6::kLeftArbitrationId;
    m.attr("right_can_id") = hand::l6::kRightArbitrationId;
    py::register_local_exception<ClassicIdentityMismatch>(m, "IdentityMismatch", PyExc_RuntimeError);
    py::register_local_exception<ClassicIdentityProtocol>(m, "IdentityProtocol", PyExc_ValueError);
    m.def("factory_identity", [](const std::string &product, const std::vector<std::string_view> &expected,
                                 const std::string &side) {
        if (side != "left" && side != "right")
            throw ClassicIdentityMismatch("factory product code side does not match the configured endpoint");
        try {
            auto info = hand::parse_factory_identity(product, expected,
                                                    side == "left" ? hand::IdentitySide::kLeft : hand::IdentitySide::kRight);
            return py::make_tuple(info.product_code, info.model, info.product_version, info.serial_number,
                                  info.sensor_variant, info.sensor_revision, info.factory_code);
        } catch (const hand::IdentityMismatchError &error) {
            throw ClassicIdentityMismatch(error.what());
        } catch (const hand::IdentityProtocolError &error) {
            throw ClassicIdentityProtocol(error.what());
        }
    });
    m.def("classify_product", [](const std::string &product, uint32_t address) {
        auto result = hand::identity_probe::classify_classic_product(product, address);
        py::object model = py::none();
        py::object side = py::none();
        if (result.model != hand::Model::kUnknown)
            model = py::str(hand::model_spelling(result.model));
        if (result.side != hand::HandSide::kUnknown)
            side = py::str(result.side == hand::HandSide::kLeft ? "left" : "right");
        return py::make_tuple(model, side, result.product, result.code, result.message);
    });
    py::register_local_exception<classic::SerialConflict>(m, "SerialConflict", PyExc_ValueError);
    py::class_<Identity>(m, "IdentityCollector")
        .def(py::init<bool, bool>())
        .def("offer", [](Identity &state, const std::string &data) {
            return state.offer(reinterpret_cast<const uint8_t *>(data.data()), data.size());
        })
        .def("requests", [](const Identity &state) {
            py::tuple result(4);
            size_t i = 0;
            for (const auto &data : state.requests())
                result[i++] = py::bytes(data);
            return result;
        })
        .def("version", &Identity::version)
        .def("complete", &Identity::complete)
        .def("product_complete", &Identity::product_complete)
        .def("product", [](const Identity &state) { return py::bytes(state.product()); });
    m.def("l6_torque_delays", [](const std::vector<double> &values) {
        const auto [before, after] = hand::l6::Torque::settling_delays(values);
        return py::make_tuple(std::chrono::duration<double>(before).count(),
                              std::chrono::duration<double>(after).count());
    });
    m.def("tactile_12x6", [](const std::string &raw, size_t fingers) {
        using Sensor = hand::l6::ForceSensorData;
        constexpr size_t width = Sensor::kBytesPerFrame;
        constexpr size_t rows = Sensor::kFrameCount;
        if ((fingers != 1 && fingers != 5) || raw.size() != fingers * rows * width)
            throw std::invalid_argument("invalid 12x6 tactile payload length");
        py::tuple matrices(fingers);
        auto bytes = reinterpret_cast<const uint8_t *>(raw.data());
        for (size_t i = 0; i < fingers; ++i) {
            py::tuple matrix(rows);
            for (size_t row = 0; row < rows; ++row) {
                py::tuple values(width);
                for (size_t col = 0; col < width; ++col)
                    values[col] = py::int_(*bytes++);
                matrix[row] = std::move(values);
            }
            matrices[i] = std::move(matrix);
        }
        return matrices;
    });
    m.def("six_profile", [](const std::string &model) {
        py::dict writes, reads;
        py::list configured;
        const auto append = [&](const auto &channels) {
            for (const auto &c : channels) {
                if (c.command)
                    writes[c.command] = c.opcode;
                reads[c.telemetry] = c.opcode;
                if (c.configured)
                    configured.append(c.telemetry);
            }
        };
        if (model == "L6")
            append(classic::kL6Channels);
        else if (model == "O6")
            append(classic::kO6Channels);
        else
            throw std::invalid_argument("unknown six-axis profile");
        return py::make_tuple(writes, reads, py::tuple(configured));
    });
    m.attr("l6_clear_faults") = payload(hand::l6::protocol::frame(0, hand::l6::kClearFaultOpcode,
                                                               classic::Bytes(6, 1)));
    using L20Tactile = hand::l20::protocol::TactileProfile;
    py::class_<L20Tactile>(m, "L20Tactile")
        .def(py::init<>())
        .def_static("needs_probe", &L20Tactile::needs_probe)
        .def_static("decode", &L20Tactile::decode)
        .def_property_readonly("name", &L20Tactile::name)
        .def_property_readonly("available", &L20Tactile::available)
        .def_property_readonly("resultant", &L20Tactile::resultant)
        .def("requests", [](const L20Tactile &profile) { return packets(profile.requests(0)); });
    m.attr("l20_probe") = py::bytes(std::string(1, static_cast<char>(L20Tactile::kProbe)));
    m.attr("l20_vectors") = py::make_tuple(hand::l20::kJointCount, slots(hand::l20::kAngleFrames),
        slots(hand::l20::kSpeedFrames), slots(hand::l20::kCurrentFrames), slots(hand::l20::kFaultFrames),
        slots(hand::l20::kTemperatureFrames));
    namespace lite = hand::l20lite;
    m.attr("lite_vectors") = py::make_tuple(lite::kJointCount,
        slots(classic::Banks{lite::kAngleFrameA, lite::kAngleFrameB}),
        slots(classic::Banks{lite::kSpeedFrameA, lite::kSpeedFrameB}),
        slots(classic::Banks{lite::kCurrentFrameA, lite::kCurrentFrameB}),
        slots(classic::Banks{lite::kFaultFrameA, lite::kFaultFrameB}),
        slots(classic::Banks{lite::kTempFrameA, lite::kTempFrameB}),
        slots(classic::Banks{lite::kAccelFrameA, lite::kAccelFrameB}));
    m.attr("lite_force") = py::make_tuple(lite::protocol::kTipNormalCmd, lite::protocol::kTipTangentialCmd,
                                            lite::protocol::kTipDirectionCmd, lite::protocol::kTipProximityCmd);
    m.attr("lite_stall") = py::make_tuple(lite::protocol::kStallThresholdCmd, lite::protocol::kStallTimeCmd,
                                           lite::protocol::kStallTorqueCmd);
    m.def("layout", [](uint8_t code) {
        if (auto parts = classic::finger_parts(code))
            return slots(*parts);
        if (auto parts = classic::bank_parts(code))
            return slots(*parts);
        return py::tuple();
    });
    m.def("encode", [](uint32_t id, uint8_t code, const classic::Bytes &raw) {
        return packets(classic::write_vector(id, code, raw));
    });
    m.def("query", [](uint32_t id, uint8_t code) {
        return packets(classic::read_vector(id, code).frames);
    });
    m.def("stall", [](uint32_t id, uint8_t code, const std::array<uint8_t, 10> &raw) {
        return packets(hand::l20lite::protocol::build_stall_bank_frames(id, code, raw));
    });
    m.def("frame", [](uint32_t id, uint8_t code, const classic::Bytes &raw) {
        return payload(hand::l6::protocol::frame(id, code, raw));
    });
    m.def("vector", [](const std::string &data, uint8_t code, uint8_t count, bool strict) -> py::object {
        if (data.empty() || uint8_t(data.front()) != code)
            return py::none();
        if (data.size() != size_t(count) + 1) {
            if (strict)
                throw std::invalid_argument("invalid vector length");
            return py::none();
        }
        return py::bytes(data.data()+1, count);
    });
    py::class_<hand::protocol::TransactionPlan>(m, "Assembler")
        .def(py::init(&classic::read_vector))
        .def("offer", [](hand::protocol::TransactionPlan &plan, const std::string &data) -> py::object {
            auto result = plan.consume(native_can::make_frame(plan.frames.front().id, false, data, 0));
            if (result.kind == hand::protocol::ProgressKind::failed)
                throw std::invalid_argument("classic object fragment conflicts with a duplicate");
            if (result.kind != hand::protocol::ProgressKind::complete)
                return py::none();
            const auto &raw = std::any_cast<const classic::Bytes &>(result.value);
            return py::bytes(reinterpret_cast<const char *>(raw.data()), raw.size());
        });
}
