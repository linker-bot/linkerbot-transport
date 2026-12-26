#include "raw.hpp"
#ifdef LINKERBOT_HAS_ARM_CPP
#include <linkerbot/arm/arm_cycle.hpp>
#include <pybind11/functional.h>
#endif
#include <linkerbot/transport/axis_cycle.hpp>
#include <pybind11/stl.h>

namespace py = pybind11;
namespace tr = linkerbot::transport;
using ArmCycle = tr::axis::AxisCycle;
using tr::axis::MotionBlocked;

// Only this binding accepts the Python frame tuple as input. The scheduler
// itself takes the same checked CAN messages as the standalone arm SDK.
namespace pybind11::detail {
    template <> struct type_caster<linkerbot::can::Message> {
        PYBIND11_TYPE_CASTER(linkerbot::can::Message, const_name("Frame"));
        bool load(handle src, bool) {
            auto [id, ext, data, flags] =
                py::cast<std::tuple<uint32_t, bool, std::string, uint8_t>>(src);
            value = native_can::make_frame(id, ext, data, flags);
            return true;
        }
    };
}

namespace {
    tr::axis::Poll compat_poll(const std::string &tag) noexcept {
        using Poll = tr::axis::Poll;
        if (tag == "lite") return Poll::credited;
        if (tag == "v2") return Poll::held;
        if (tag == "watchdog") return Poll::watchdog;
        if (tag == "a7") return Poll::sample;
        return Poll::regular;
    }
}

void bind_arm_cycle(py::module_ &m) {
#ifdef LINKERBOT_HAS_ARM_CPP
    using linkerbot::arm::FeedbackPlan;
    m.def("arm_feedback_plan", [](const std::string &model, double joint, double current,
                                  double temperature) {
        const auto plan = FeedbackPlan::from_rates(linkerbot::arm::model_from_name(model),
                                                   joint, current, temperature);
        return py::make_tuple(plan.combined, plan.registers, plan.wrist, plan.separate, plan.watchdog);
    });
#endif
    py::register_exception<MotionBlocked>(
        m, "_ArmMotionBlocked",
        py::module_::import("linkerbot_transport.errors").attr("DeviceStateError").ptr());
    py::class_<ArmCycle>(m, "ArmCycle", py::release_gil_before_calling_cpp_dtor())
        .def(py::init([](std::shared_ptr<tr::DeviceSession> session, const std::string &model,
                         const std::vector<uint32_t> &routes) {
            const auto protocol = linkerbot::arm::ArmCycle::wire_protocol(model);
            return std::make_unique<ArmCycle>(std::move(session), protocol, routes);
        }))
        .def("stop", &ArmCycle::stop, py::call_guard<py::gil_scoped_release>())
        .def("poll_stats", &ArmCycle::poll_stats)
        .def("grid", &ArmCycle::grid)
        .def("replace", [](ArmCycle &cycle, uint64_t key,
                           const std::vector<std::tuple<int, double, double, tr::axis::Frame, std::string, bool>> &input) {
            std::vector<tr::axis::Request> requests;
            requests.reserve(input.size());
            for (const auto &[id, interval, due, frame, tag, grid] : input)
                requests.emplace_back(id, interval, due, frame, compat_poll(tag), grid);
            cycle.replace(key, requests);
        })
#ifdef LINKERBOT_HAS_ARM_CPP
        .def("poll_drive", [](ArmCycle &cycle, uint64_t owner, const linkerbot::arm::ArmState &state,
                              uint8_t id, std::optional<double> combined,
                              const FeedbackPlan::Registers &extra, std::optional<double> grid,
                              double epoch) {
            cycle.replace(owner, FeedbackPlan::requests(state, id, combined, extra, grid, epoch));
        })
        .def("poll_lite", [](ArmCycle &cycle, uint64_t owner, const tr::axis::Input &frames,
                             double interval, double epoch, bool grid) {
            cycle.replace(owner, linkerbot::arm::ArmCycle::query_plan(
                                     frames, interval, epoch, true, grid));
        })
#endif
        .def("watchdog", &ArmCycle::watchdog)
        .def("brake", &ArmCycle::brake)
        .def("pause", &ArmCycle::pause)
        .def("age", &ArmCycle::age)
        .def("cancel_stream", &ArmCycle::cancel_stream, py::call_guard<py::gil_scoped_release>())
        .def("cancel", &ArmCycle::cancel, py::arg("queued"), py::arg("slots_only") = false)
        .def("before_direct", &ArmCycle::before_direct)
        .def("submit_direct", [](ArmCycle &cycle, const std::vector<int> &ids, bool hold,
                                 tr::SendReceipt &ticket, std::vector<linkerbot::can::Message> frames,
                                 int64_t gap_us, std::string family, int priority,
                                 std::optional<double> until, std::optional<int64_t> max_age_us,
                                 bool replace_only) {
            tr::MessageBatch batch{std::move(frames), std::chrono::microseconds(gap_us)};
            return cycle.submit_direct(ids, hold, ticket, std::move(batch),
                native_can::send_options(std::move(family), priority, until, max_age_us), replace_only);
        })
        .def("after_direct", &ArmCycle::after_direct)
        .def("submit", &ArmCycle::submit)
        .def("stream", &ArmCycle::stream, py::arg("key"), py::arg("frames"), py::arg("seconds"),
             py::arg("positions"), py::arg("limits"), py::arg("final") = true,
             py::call_guard<py::gil_scoped_release>())
        .def("extend_stream", &ArmCycle::extend_stream, py::call_guard<py::gil_scoped_release>())
        .def("rest", &ArmCycle::rest)
        .def("drain", &ArmCycle::drain);
}
