#include <linkerbot/arm/trajectory.hpp>
#ifdef LINKERBOT_ARM_HAS_KINEMATICS
#include <linkerbot/arm/kinematics.hpp>
#endif

#include <pybind11/functional.h>
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

namespace py = pybind11;
using namespace linkerbot::arm::planning;

std::function<bool()> arm_cancel_check(const py::object &source);

void bind_kinematics(py::module_ &m) {
    py::class_<JointTrajectory>(m, "ArmJointTrajectory")
        .def_static("synchronized", &JointTrajectory::synchronized)
        .def_static("independent", &JointTrajectory::independent)
        .def_property_readonly("duration", &JointTrajectory::duration)
        .def("__len__", &JointTrajectory::size)
        .def("__getitem__", &JointTrajectory::point);

    m.def("arm_profile_peaks", &peaks, py::call_guard<py::gil_scoped_release>());
    m.def("arm_required_scale", &required_scale);
    m.def("arm_trapezoid_duration", &trapezoidal_duration);
    m.def("arm_joint_duration", &joint_duration);
    m.def("arm_trapezoid_params", [](double distance, double speed, double acceleration) {
        return Trapezoid(distance, speed, acceleration).parameters();
    });
    m.def("arm_trapezoid_progress", &Trapezoid::symmetric_progress);

#ifdef LINKERBOT_ARM_HAS_KINEMATICS
    m.def("arm_calibration_frames", [](const std::array<double, 3> &tcp,
                                      const std::optional<std::array<double, 3>> &origin) {
        const auto [world, tool] = calibration_frames(tcp, origin);
        return py::make_tuple(world.translation, world.rotation, tool.translation, tool.rotation);
    });
    m.def("arm_validate_joint_bounds", &validate_joint_bounds);
    py::class_<Kinematics>(m, "ArmKinematics")
        .def(py::init([](std::vector<Twist> axes, const std::array<double, 3> &position,
                         const std::array<double, 9> &rotation) {
            return Kinematics(std::move(axes), Transform{position, rotation});
        }))
        .def("forward", [](const Kinematics &chain, const Joints &q) {
            const auto frame = chain.forward(q);
            return std::make_pair(frame.translation, frame.rotation);
        })
        .def("forward_pose", [](const Kinematics &chain, const Joints &q) {
            return transform_pose(chain.forward(q));
        })
        .def("jacobian", &Kinematics::jacobian)
        .def("inverse_pose", [](const Kinematics &chain, const Pose &pose, const Joints &seed,
                                const JointBounds &bounds, double tolerance) {
            return chain.inverse(pose_transform(pose), seed, bounds, tolerance);
        }, py::call_guard<py::gil_scoped_release>())
        .def("inverse", [](const Kinematics &chain, const std::array<double, 3> &position,
                           const std::array<double, 9> &rotation, const Joints &seed,
                           const JointBounds &bounds, double tolerance) {
            return chain.inverse(Transform{position, rotation}, seed, bounds, tolerance);
        }, py::call_guard<py::gil_scoped_release>());

    py::class_<CartesianLine>(m, "ArmCartesianLine")
        .def(py::init<Pose, Pose, double, double, double, double, double>())
        .def_property_readonly("duration", &CartesianLine::duration)
        .def("interpolate", &CartesianLine::interpolate)
        .def("next", &CartesianLine::next)
        .def("next_joints", &CartesianLine::next_joints)
        .def("sample_joints", [](CartesianLine line, const Kinematics &chain, Joints seed,
                                 const JointBounds &bounds, double tolerance,
                                 const py::object &source,
                                 const CartesianLine::Fallback &fallback, bool native) {
            // Copy the mutable cursor before releasing the GIL. A hook can
            // recursively use the same line without changing this plan.
            const auto cancelled = arm_cancel_check(source);
            LinearPlan plan{};
            {
                py::gil_scoped_release unlock;
                plan.points = line.sample_joints(chain, std::move(seed), bounds, tolerance,
                                                  cancelled, fallback);
            }
            return native ? py::cast(std::move(plan)) : py::cast(std::move(plan.points));
        }, py::arg("chain"), py::arg("seed"), py::arg("bounds"), py::arg("tolerance") = 1e-4,
           py::arg("cancelled") = py::none(), py::arg("fallback") = py::none(),
           py::arg("native") = false);
#endif
}
