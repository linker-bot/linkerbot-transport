#include <linkerbot/arm/trajectory.hpp>
#include <linkerbot/arm/arm_path.hpp>
#include <linkerbot/arm/arm_cycle.hpp>
#include <linkerbot/arm/device.hpp>
#include <limits>
#include <linkerbot/transport/stream_profile.hpp>
#include <pybind11/functional.h>
#include <pybind11/stl.h>
#ifdef LINKERBOT_ARM_HAS_KINEMATICS
#include <linkerbot/arm/kinematics.hpp>
#endif

namespace py = pybind11;
using namespace linkerbot::arm::planning;

#ifdef LINKERBOT_ARM_HAS_KINEMATICS
py::dict arm_line_summary(size_t count, double requested_velocity, const Profiles &measured,
                          double scale, double duration, double velocity, double angular_velocity) {
    return py::dict(py::arg("time_scale") = scale, py::arg("duration_s") = duration,
                    py::arg("waypoints") = count, py::arg("requested_velocity") = requested_velocity,
                    py::arg("planned_velocity") = velocity, py::arg("planned_angular_velocity") = angular_velocity,
                    py::arg("peak_joint_velocity") = measured[0], py::arg("peak_joint_acceleration") = measured[1],
                    py::arg("peak_joint_deceleration") = measured[2]);
}
#endif

// Built-in plans poll the native flag without the GIL. Custom cancellable
// homes may still supply a Python callable backed by a user-owned Event.
std::function<bool()> arm_cancel_check(const py::object &source) {
    if (py::isinstance<MotionClock>(source)) {
        auto clock = source.cast<std::shared_ptr<MotionClock>>();
        return [clock = std::move(clock)] { return clock->cancelled(); };
    }
    return source.cast<std::function<bool()>>();
}

void bind_trajectory(py::module_ &m) {
    using linkerbot::arm::ArmPath;
    using linkerbot::arm::ArmState;
    using linkerbot::arm::A7LiteState;
    py::class_<MotionClock, std::shared_ptr<MotionClock>>(m, "ArmMotionClock")
        .def(py::init<>())
        .def("start", &MotionClock::start)
        .def("reserve", &MotionClock::reserve)
        .def("reserved", &MotionClock::reserved)
        .def("handoff", &MotionClock::handoff)
        .def("release", &MotionClock::release, py::call_guard<py::gil_scoped_release>())
        .def("clear", [](MotionClock &clock) { clock.start(); })
        .def("set", &MotionClock::finish)
        .def("is_set", &MotionClock::done)
        .def("track_stream", [](MotionClock &clock, const std::shared_ptr<linkerbot::arm::ArmDevice> &device,
                                 uint64_t key) {
            clock.track_stream({device, &device->cycle()}, key);
        }, py::call_guard<py::gil_scoped_release>())
        .def("clear_stream", &MotionClock::clear_stream)
        .def("request_cancel", &MotionClock::request_cancel, py::call_guard<py::gil_scoped_release>())
        .def("cancelled", &MotionClock::cancelled)
        .def("wait", &MotionClock::wait_done, py::call_guard<py::gil_scoped_release>())
        .def("wait_released", &MotionClock::wait_released, py::call_guard<py::gil_scoped_release>())
        .def("notify_delivery", [](MotionClock &clock, const py::object &) { clock.notify_delivery(); })
        .def("wait_cancelled", &MotionClock::wait_cancelled, py::arg("timeout_s"),
             py::arg("wake_on_delivery") = false, py::call_guard<py::gil_scoped_release>());
    // Python sees a read-only sequence. ArmPath shares the original points,
    // including while preflight or an event consumer is running without GIL.
    py::class_<LinearPlan, std::shared_ptr<LinearPlan>>(m, "ArmLinearSamples")
        .def("__len__", [](const LinearPlan &plan) { return plan.points.size(); })
        .def("__getitem__", [](const LinearPlan &plan, py::ssize_t index) {
            if (index < 0)
                index += static_cast<py::ssize_t>(plan.points.size());
            return plan.points.at(static_cast<size_t>(index));
        });
    py::class_<ArmPath, std::shared_ptr<ArmPath>>(m, "ArmPath")
        .def(py::init([](py::object state, py::object samples, ArmPath::Axes ids,
                         std::optional<ArmState::Limits> limits) {
            ArmPath::Path path = ArmPath::Points{};
            if (py::isinstance<JointTrajectory>(samples))
                path = samples.cast<JointTrajectory>();
            else if (py::isinstance<LinearPlan>(samples))
                path = samples.cast<std::shared_ptr<LinearPlan>>();
            else
                path = samples.cast<ArmPath::Points>();
            ArmState::Limits bounds{};
            if (limits)
                bounds = *limits;
            else {
                constexpr auto inf = std::numeric_limits<double>::infinity();
                bounds.fill({-inf, inf});
            }
            if (py::isinstance<ArmState>(state))
                return std::make_shared<ArmPath>(state.cast<std::shared_ptr<ArmState>>(),
                                                  std::move(path), ids, bounds);
            return std::make_shared<ArmPath>(state.cast<std::shared_ptr<A7LiteState>>(),
                                              std::move(path), ids, bounds);
        }))
        .def("__len__", &ArmPath::size)
        .def("__getitem__", &ArmPath::position)
        .def("preflight", [](ArmPath &path, const py::object &source) {
            const auto cancel = arm_cancel_check(source);
            py::gil_scoped_release release;
            return path.preflight(cancel);
        })
        .def("submit", &ArmPath::submit, py::call_guard<py::gil_scoped_release>())
        .def("submit_owned", [](const std::shared_ptr<ArmPath> &path, MotionClock &clock,
                                 const std::shared_ptr<linkerbot::arm::ArmDevice> &device,
                                 uint64_t key, double period, const linkerbot::transport::axis::Values &limits) {
            return ArmPath::submit_owned(path, clock, {device, &device->cycle()}, key, period, limits);
        }, py::call_guard<py::gil_scoped_release>());
    m.def("arm_valid_profile", &valid_profile, py::arg("values"), py::arg("maxima"),
          py::arg("minimum") = py::none());
    m.attr("arm_move_l_defaults") = py::cast(move_l_defaults.components());
    m.attr("arm_move_l_maxima") = py::cast(move_l_maxima.components());
    m.def("arm_invalid_move_l_rate", [](double velocity, double angular_velocity,
                                        double acceleration, double angular_acceleration) {
        return invalid_move_l_rate({velocity, acceleration, angular_velocity, angular_acceleration});
    });
    m.def("arm_constrain_profiles", &constrain_profiles);
    m.def("arm_csp_start_matches", &csp_start_matches);
    m.def("arm_validate_target", [](const py::sequence &angles, const std::optional<JointBounds> &bounds) {
        const size_t count = angles.size();
        if (bounds && bounds->size() != count)
            throw py::value_error("Joint limit count must match the joint count");
        for (size_t i = 0; i < count; ++i) {
            double value;
            try {
                value = angles[i].cast<double>();
            } catch (const py::cast_error &) {
                value = std::numeric_limits<double>::quiet_NaN();
            }
            linkerbot::arm::protocol::validate_position(i, value, bounds ? &(*bounds)[i] : nullptr);
        }
    });
    m.def("arm_point_interval", &linkerbot::transport::axis::StreamProfile::interval);
    m.def("arm_write_motion_profile", [](linkerbot::arm::ArmDevice &device,
                const ArmState::Angles &values, bool velocity, const std::function<void(size_t)> &accepted) {
        device.write_motion_profile(values, velocity, std::chrono::seconds(1), accepted);
    }, py::call_guard<py::gil_scoped_release>());
    py::class_<ProfileChange>(m, "ArmProfileChange")
        .def(py::init<>())
        .def("apply", [](ProfileChange &change, const std::function<void()> &velocity,
                         const std::function<void()> &acceleration, const py::object &source) {
            change.apply(velocity, acceleration, arm_cancel_check(source));
        })
        .def("restore", &ProfileChange::restore);
#ifdef LINKERBOT_ARM_HAS_KINEMATICS
    m.def("arm_line_extent", &line_extent);
    m.def("arm_poses_close", &poses_close);
    m.def("arm_plan_linear", [](const Joints &start, const Pose &from, const Pose &to,
                                const std::array<double, 4> &rates, const Profiles &limits,
                                double period, const py::object &sample, const py::object &source,
                                const Kinematics *chain, const JointBounds &bounds,
                                const CartesianLine::Fallback &fallback, bool native) -> py::tuple {
        const LineRates requested{rates[0], rates[1], rates[2], rates[3]};
        const auto cancel = arm_cancel_check(source);
        if (!chain && !PyCallable_Check(sample.ptr()))
            throw py::type_error("A custom trajectory requires a sampler");
        std::optional<LinearPlan> plan;
        {
            py::gil_scoped_release unlock;
            if (chain) {
                plan = plan_cartesian(*chain, bounds, start, from, to, requested, limits,
                                      period, cancel, fallback);
            } else {
                const auto [distance, angle] = line_extent(from, to);
                plan = plan_linear(start, distance, angle, requested, limits, period,
                    [&](const LineRates &r, double tolerance) {
                        py::gil_scoped_acquire lock;
                        return sample(r.velocity, r.acceleration, r.angular_velocity,
                                      r.angular_acceleration, tolerance).cast<std::vector<Joints>>();
                    }, cancel);
            }
        }
        if (!plan)
            return py::make_tuple(py::list(), py::none());
        auto summary = arm_line_summary(plan->points.size(), rates[0], plan->measured, plan->scale,
                                        plan->duration, plan->velocity, plan->angular_velocity);
        if (native)
            return py::make_tuple(std::move(*plan), summary);
        return py::make_tuple(plan->points, summary);
    }, py::arg("start"), py::arg("from_pose"), py::arg("to_pose"), py::arg("rates"),
       py::arg("limits"), py::arg("period"), py::arg("sample"), py::arg("cancel"),
       py::arg("chain"), py::arg("bounds"), py::arg("fallback"), py::arg("native") = false);
#endif
}
