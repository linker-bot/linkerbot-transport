// Device I/O, scheduling, queues and routing all live in transport-cpp.
// Only the explicit python-can virtual simulator uses a Python driver.
#include "drivers.hpp"
#include "raw.hpp"
#ifdef LINKERBOT_HAS_HAND_CPP
#include <linkerbot/hand/identity.hpp>
#include <linkerbot/hand/protocol/fault_flags.hpp>
#include <linkerbot/hand/api/events.hpp>
#endif
#include <linkerbot/can/transport.hpp>
#include <linkerbot/transport/runtime.hpp>
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <memory>
#include <utility>

namespace py = pybind11;
namespace tr = linkerbot::transport;
namespace can = linkerbot::can;
using namespace std::chrono_literals;
void bind_serial(py::module_ &m);
void bind_arm_cycle(py::module_ &m);
#ifdef LINKERBOT_HAS_ARM_CPP
void bind_arm_device(py::module_ &m);
#endif
#ifdef LINKERBOT_HAS_HAND_RUNTIME
#include <linkerbot/hand/api/device.hpp>
#include <linkerbot/hand/discovery.hpp>
void bind_hand_runtime(py::module_ &m);
#endif
void bind_hand_cycle(py::module_ &m);
#ifdef LINKERBOT_HAS_HAND_FD
void bind_hand_fd(py::module_ &m);
#endif
#ifdef LINKERBOT_HAS_ARM_TRAJECTORY
void bind_kinematics(py::module_ &m);
void bind_trajectory(py::module_ &m);
#endif
#ifdef LINKERBOT_HAS_HAND_MODBUS
void bind_hand_modbus(py::module_ &m);
#endif
using ClassicFrame = std::tuple<uint32_t, bool, std::string>;
using Frame = std::tuple<uint32_t, bool, std::string, uint8_t>;
using Driver = std::shared_ptr<py::object>;
using Domain = std::shared_ptr<tr::AdmissionDomain>;

namespace {
    const char *outcome_name(tr::SendOutcome outcome) {
        switch (outcome) {
        case tr::SendOutcome::pending:
            return "pending";
        case tr::SendOutcome::dispatched:
            return "dispatched";
        case tr::SendOutcome::superseded:
            return "superseded";
        case tr::SendOutcome::cancelled:
            return "cancelled";
        case tr::SendOutcome::expired:
            return "expired";
        case tr::SendOutcome::failed:
            return "failed";
        }
        throw can::ValidationError("unknown send outcome");
    }
    double seconds(tr::Deadline t) {
        return std::chrono::duration<double>(t.time_since_epoch()).count();
    }
    py::object timestamp(const std::optional<tr::Deadline> &t) {
        return t ? py::cast(seconds(*t)) : py::none();
    }
    py::tuple ticket_result(const tr::SendResult &r) {
        return py::make_tuple(outcome_name(r.outcome), r.generation, seconds(r.accepted_at),
                              timestamp(r.claimed_at), r.claimed_order,
                              timestamp(r.completed_at), r.sent_frames);
    }
    tr::Deadline deadline(std::optional<double> t) {
        if (!t)
            return tr::Deadline::max();
        if (!std::isfinite(*t) || *t >= seconds(tr::Deadline::max()) ||
            *t <= seconds(tr::Deadline::min()))
            throw can::ValidationError("invalid monotonic deadline");
        return tr::Deadline(
            std::chrono::duration_cast<tr::Clock::duration>(std::chrono::duration<double>(*t)));
    }
    py::bytes data(const can::Message &msg) {
        return py::bytes(reinterpret_cast<const char *>(msg.data.data()), msg.dlc);
    }

    // The runtime retains its factory across recovery. Both factory and driver
    // can be released on a native thread, so even the final decref needs the GIL.
    Driver retain(py::object obj) {
        return Driver(new py::object(std::move(obj)), [](py::object *p) {
            py::gil_scoped_acquire gil;
            delete p;
        });
    }
    class VirtualCAN final : public can::CANTransport {
        Driver driver_;

      public:
        explicit VirtualCAN(const Driver &factory) {
            py::gil_scoped_acquire gil;
            try {
                driver_ = retain((*factory)());
            } catch (py::error_already_set &e) {
                throw can::TransportIOError(e.what());
            }
        }
        ~VirtualCAN() override {
            try {
                close();
            } catch (...) {
            }
        }
        std::optional<can::Message> read() override {
            py::gil_scoped_acquire gil;
            try {
                auto packet = driver_->attr("read")();
                if (packet.is_none())
                    return std::nullopt;
                auto [raw, ns, rx] = packet.cast<std::tuple<ClassicFrame, uint64_t, bool>>();
                auto msg =
                    native_can::make_frame(std::get<0>(raw), std::get<1>(raw), std::get<2>(raw), 0);
                msg.timestamp = can::ReceiveTimestamp{ns, can::TimestampUnit::kNanoseconds,
                                                      can::TimestampClock::kSystemRealtime};
                msg.is_rx = rx;
                return msg;
            } catch (py::error_already_set &e) {
                throw can::TransportIOError(e.what());
            }
        }
        void write(const can::Message &msg) override {
            py::gil_scoped_acquire gil;
            try {
                driver_->attr("write")(msg.id, msg.is_extended, data(msg));
            } catch (py::error_already_set &e) {
                throw can::TransportIOError(e.what());
            }
        }
        void close() override {
            py::gil_scoped_acquire gil;
            try {
                if (driver_)
                    driver_->attr("close")();
            } catch (py::error_already_set &e) {
                throw can::TransportIOError(e.what());
            }
        }
    };

    struct Profile {
        tr::TransportRuntime runtime;
        tr::ChannelSpec channel;
        tr::DeviceSpec device;
        // Keep the Python waiter on the same signal across a channel rebind.
        const std::shared_ptr<tr::ChangeSignal> events = std::make_shared<tr::ChangeSignal>();
        // Hand borrows its DeviceSession. Recovery runs without the GIL and
        // can outlive the original endpoint. The caller must explicitly close
        // its replacement even when a Python traceback retains HandRuntime.
        using Endpoint = std::shared_ptr<tr::DeviceSession>;
        std::shared_ptr<Endpoint> hand_endpoint;

        std::shared_ptr<tr::DeviceSession> bind_events(std::shared_ptr<tr::DeviceSession> session) {
            session->set_device_notification(events);
            return session;
        }
        Profile(std::string backend, std::string endpoint, uint32_t bitrate, std::string settings,
                std::string identity, bool arm, int64_t period_us, const Domain &domain,
                std::vector<uint32_t> standard_tx_ids) {
            channel.key = {std::move(backend), std::move(endpoint), 0, 0, false, bitrate, 0};
            channel.configuration_fingerprint = std::move(settings);
            auto &scheduler = channel.scheduling;
            scheduler.endpoint_fifo = true;
            scheduler.domain_round_robin = true;
            scheduler.aging_quantum = 50ms;
            scheduler.tx_capacity = 5000;
            scheduler.max_batch_frames = 32;
            device.identity = std::move(identity);
            device.scheduling.admission_domain = domain;
            device.scheduling.share_admission_domain = !arm;
            device.scheduling.standard_tx_ids = std::move(standard_tx_ids);
            device.scheduling.send_period = std::chrono::microseconds(period_us);
            if (arm) {
                device.scheduling.max_consecutive_send_errors = 10;
                device.channel_reset = tr::ChannelResetPolicy::kRequireDetach;
            }
        }
        std::shared_ptr<tr::DeviceSession> open(py::object factory) {
            if (channel.key.backend != "virtual")
                throw can::ValidationError("Python callbacks are for virtual CAN only");
            auto fn = retain(std::move(factory));
            py::gil_scoped_release unlock;
            return bind_events(runtime.open_device(
                channel, device, [fn] { return std::make_unique<VirtualCAN>(fn); }));
        }
        std::shared_ptr<tr::DeviceSession>
        open_native(bool echo, const std::map<std::string, std::string> &options, bool fd,
                    uint32_t data_bitrate) {
            auto &key = channel.key;
            key.fd_mode = fd;
            key.dat_baud = data_bitrate;
            py::gil_scoped_release unlock;
            return bind_events(runtime.open_device(
                channel, device, native_can::driver_factory(key.backend, key.endpoint,
                                                            key.nom_baud, echo, options, fd,
                                                            data_bitrate)));
        }
        std::shared_ptr<tr::DeviceSession> recover(const std::shared_ptr<tr::DeviceSession> &old,
                                                   double until) {
            const auto limit = deadline(until);
            py::gil_scoped_release unlock;
            runtime.recover_channel_until(channel.key, old->generation(), limit);
            return bind_events(runtime.rebind_device(channel.key, old, device, limit));
        }
#ifdef LINKERBOT_HAS_HAND_RUNTIME
        std::unique_ptr<linkerbot::hand::HandDevice> hand_device(
            linkerbot::hand::HandDeviceConfig config, const std::shared_ptr<tr::DeviceSession> &attached,
            bool detect_l30, const py::object &pinned) {
            if (!attached)
                throw linkerbot::hand::ValidationError("hand requires an open transport endpoint");
            std::optional<linkerbot::hand::DeviceIdentity> expected;
            if (py::isinstance<linkerbot::hand::DiscoveryCandidate>(pinned)) {
                expected = pinned.cast<const linkerbot::hand::DiscoveryCandidate &>().pin_endpoint(config);
            } else if (py::isinstance<linkerbot::hand::DeviceIdentity>(pinned)) {
                expected = pinned.cast<const linkerbot::hand::DeviceIdentity &>();
            } else if (!pinned.is_none()) {
                expected.emplace();
                expected->model = config.model;
                expected->product_code = pinned["product_code"].cast<std::optional<std::string>>();
                expected->serial_number = pinned["serial_number"].cast<std::optional<std::string>>();
                const auto side = pinned["side"].cast<std::string>();
                if (side == "left") expected->side = linkerbot::hand::HandSide::kLeft;
                if (side == "right") expected->side = linkerbot::hand::HandSide::kRight;
                auto values = pinned.cast<py::dict>();
                if (values.contains("hop_fields")) {
                    for (const auto &[key, field] : values["hop_fields"].cast<std::map<std::string, std::string>>())
                        expected->hop_fields[key].second = field;
                }
            }
            hand_endpoint = std::make_shared<Endpoint>(attached);
            py::gil_scoped_release unlocked;
            if (detect_l30) {
                auto detected = linkerbot::hand::select_l30_endpoint(attached->channel_session(), attached, config);
                if (!expected) expected = std::move(detected);
            }
            auto reconnect = [runtime = runtime, channel = channel.key, device = device, slot = hand_endpoint](
                const std::shared_ptr<tr::DeviceSession> &old, uint64_t generation, tr::Deadline until) mutable {
                if (tr::Clock::now() >= until)
                    throw linkerbot::hand::TimeoutError("recovery deadline expired before rebinding");
                try {
                    runtime.recover_channel_until(channel, generation, until);
                } catch (const can::TimeoutError &error) {
                    throw linkerbot::hand::TimeoutError(error.what());
                }
                if (tr::Clock::now() >= until)
                    throw linkerbot::hand::TimeoutError("recovery deadline expired after physical recovery");
                auto next = runtime.rebind_device(channel, old, device, until);
                std::atomic_store(slot.get(), next);
                return next;
            };
            return std::make_unique<linkerbot::hand::HandDevice>(
                std::move(config), attached, std::move(reconnect), std::move(expected));
        }
#endif
        py::dict health() const {
            tr::SessionHealth h;
            can::TransportHealth bus;
            {
                py::gil_scoped_release unlock;
                h = runtime.channel_health(channel.key);
                bus = runtime.channel_transport_health(channel.key);
            }
            using namespace pybind11::literals;
            return py::dict(
                "connected"_a = h.open && bus.connected(), "generation"_a = h.generation,
                "last_successful_tx_s"_a = timestamp(bus.last_successful_tx),
                "last_successful_rx_s"_a = timestamp(bus.last_successful_rx),
                "last_error"_a = bus.last_error.empty() ? h.last_error : bus.last_error,
                "consecutive_errors"_a = bus.consecutive_errors, "reconnect_count"_a = h.recoveries,
                "pending_tx"_a = h.pending_tx, "route_count"_a = h.route_count,
                "pending_rx"_a = h.pending_rx, "max_pending_rx"_a = h.max_pending_rx,
                "rx_frames"_a = h.rx_frames, "routed_rx_frames"_a = h.routed_rx_frames,
                "route_misses"_a = h.route_misses, "rx_overflows"_a = h.overflows,
                "stale_rx_frames"_a = h.stale_rx_frames, "route_key_errors"_a = h.route_key_errors,
                "route_registration_rejections"_a = h.route_registration_rejections,
                "dropped_rx_on_close"_a = h.dropped_rx_on_close, "tx_frames"_a = h.tx_frames,
                "tx_bytes"_a = h.tx_bytes, "rx_bytes"_a = h.rx_bytes);
        }
    };

} // namespace

namespace native_can {
    tr::SendOptions send_options(std::string family, int priority, std::optional<double> until,
                                 std::optional<int64_t> max_age_us) {
        tr::SendOptions options;
        options.priority = priority;
        options.deadline = deadline(until);
        options.deadline_policy = tr::DeadlinePolicy::kDispatchStart;
        if (max_age_us) {
            options.max_pending_age = std::chrono::microseconds(*max_age_us);
            options.pending_age_scope = tr::PendingAgeScope::kEndpoint;
        }
        if (!family.empty()) {
            options.policy = tr::SendPolicy::latest;
            options.family = std::move(family);
        }
        return options;
    }
    bool submit(tr::DeviceSession &dev, tr::SendReceipt &ticket, const std::vector<Frame> &frames,
                int64_t gap_us, std::string family, int priority, std::optional<double> until,
                std::optional<int64_t> max_age_us, bool replace_only) {
        tr::MessageBatch batch;
        for (const auto &[id, ext, payload, flags] : frames)
            batch.frames.push_back(native_can::make_frame(id, ext, payload, flags));
        batch.gap = std::chrono::microseconds(gap_us);
        auto options = send_options(std::move(family), priority, until, max_age_us);
        if (replace_only) {
            auto result = dev.replace_latest_if_pending(std::move(batch), std::move(options));
            if (!result)
                return false;
            ticket = std::move(*result);
        } else {
            ticket = dev.submit(std::move(batch), std::move(options));
        }
        return true;
    }
} // namespace native_can

py::object native_can::routed_packet(const tr::RoutedMessage &packet, const py::object &decode) {
    const auto *got = &packet;

    const auto &msg = got->message;
    // Vendor ticks are not a Unix timestamp. Convert arrival time, not
    // dequeue time (Python may have been paused since the frame arrived).
    auto epoch = std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch() -
                                               (tr::Clock::now() - got->received_at))
                     .count();
    if (msg.timestamp && msg.timestamp->clock == can::TimestampClock::kSystemRealtime) {
        if (msg.timestamp->unit == can::TimestampUnit::kNanoseconds)
            epoch = msg.timestamp->value * 1e-9;
        else if (msg.timestamp->unit == can::TimestampUnit::kMicroseconds)
            epoch = msg.timestamp->value * 1e-6;
    }
    // A cycle has already consumed the routing metadata. Only direct inbox
    // callers need sequence numbers, route keys and generation information.
    if (!decode.is_none())
        return decode(msg.id, msg.is_extended, data(msg), epoch, msg.is_rx.value_or(true),
                      frame_flags(msg), frame_timestamp(msg));
    return py::make_tuple(msg.id, msg.is_extended, data(msg), epoch, msg.is_rx.value_or(true),
                          got->route_key.id, got->route_key.extended, got->generation,
                          got->compatibility_sequence, seconds(got->received_at),
                          got->received_order, native_can::frame_flags(msg),
                          native_can::frame_timestamp(msg));
}

namespace {
    py::object receive(tr::RouteInbox &route, std::optional<double> until) {
        std::optional<tr::RoutedMessage> got;
        if (until && *until == 0) {
            got = route.try_receive();
        } else {
            py::gil_scoped_release unlock;
            got = route.receive_until(deadline(until));
        }
        if (!got)
            return py::none();
        return native_can::routed_packet(*got, py::none());
    }
} // namespace

PYBIND11_MODULE(_native, m) {
    auto err = py::module_::import("linkerbot_transport.errors");
    py::register_exception<can::CANError>(m, "CANError", err.attr("TransportError").ptr());
    py::register_exception<can::ValidationError>(m, "ValidationError",
                                                 err.attr("ValidationError").ptr());
    py::register_exception<can::ClosedError>(m, "ClosedError", err.attr("ClosedError").ptr());
    py::register_exception<can::TimeoutError>(m, "TimeoutError", err.attr("TimeoutError").ptr());
    py::register_exception<can::FaultedError>(m, "FaultedError",
                                              err.attr("DeviceFaultError").ptr());
    py::register_exception<can::QueueFullError>(m, "QueueFullError",
                                                err.attr("QueueFullError").ptr());
    bind_raw(m);
    bind_serial(m);
    m.def("now", [] { return seconds(tr::Clock::now()); });
    py::class_<tr::AdmissionDomain, Domain>(m, "Domain")
        .def(py::init([](size_t capacity, bool arm) {
            return std::make_shared<tr::AdmissionDomain>(tr::AdmissionLimits{
                capacity, 64, arm ? tr::CapacityUnit::kFrames : tr::CapacityUnit::kBatches});
        }));
    py::class_<Profile>(m, "Profile")
        .def(py::init<std::string, std::string, uint32_t, std::string, std::string, bool, int64_t,
                      const Domain &, std::vector<uint32_t>>(),
             py::arg("backend"), py::arg("endpoint"), py::arg("bitrate"), py::arg("settings"),
             py::arg("identity"), py::arg("arm"), py::arg("period_us"), py::arg("domain"),
             py::arg("standard_tx_ids") = std::vector<uint32_t>{})
        .def("open", &Profile::open)
        .def("open_native", &Profile::open_native)
        .def("recover", &Profile::recover)
        .def("close_device", [](Profile &p, const Profile::Endpoint &original, double until) {
            const auto active = p.hand_endpoint ? std::atomic_load(p.hand_endpoint.get()) : original;
            if (!active)
                throw can::ValidationError("missing endpoint to close");
            py::gil_scoped_release unlock;
            active->close_until(deadline(until));
        })
#ifdef LINKERBOT_HAS_HAND_RUNTIME
        .def("hand_device", &Profile::hand_device)
#endif
        .def("health", &Profile::health);
    py::class_<tr::ChangeSignal, std::shared_ptr<tr::ChangeSignal>>(m, "Signal")
        .def("revision", &tr::ChangeSignal::revision)
        .def("notify", &tr::ChangeSignal::notify)
        .def("wait", [](tr::ChangeSignal &s, uint64_t rev) {
            py::gil_scoped_release unlock;
            (void)s.wait_until(rev, tr::Deadline::max());
        });
    py::class_<tr::SendReceipt>(m, "Ticket")
        .def(py::init<>())
        .def("completed", &tr::SendReceipt::completed)
        .def("raise_error",
             [](const tr::SendReceipt &t) {
                 auto r = t.result();
                 if (r.error)
                     std::rethrow_exception(r.error);
             })
        .def("result", [](const tr::SendReceipt &t) {
            return ticket_result(t.result());
        })
        .def_static("completed_results", [](const py::dict &pending, uint64_t limit) {
            // The endpoint lock protects this snapshot. Publish Futures only
            // after returning to Python, outside all native and endpoint locks.
            py::list ready;
            for (auto [future, ticket] : pending) {
                auto result = ticket.cast<const tr::SendReceipt &>().result();
                if (result.outcome != tr::SendOutcome::pending) {
                    ready.append(py::make_tuple(future, ticket_result(result)));
                    if (limit && ready.size() == limit)
                        break;
                }
            }
            return ready;
        }, py::arg("pending"), py::arg("limit") = 0);
    py::class_<tr::RouteInbox, std::shared_ptr<tr::RouteInbox>>(m, "Inbox")
        .def("receive", &receive)
        .def("close", &tr::RouteInbox::close)
        .def("health", [](const tr::RouteInbox &inbox) {
            auto h = inbox.health();
            return py::make_tuple(h.closed, h.generation, h.capacity, h.pending, h.delivered,
                                  h.overflow, h.dropped_on_close);
        });
    // If Python drops the last handle without closing, the destructor can join
    // a reader still waiting to reacquire the GIL after a driver call.
    py::class_<tr::DeviceSession, std::shared_ptr<tr::DeviceSession>>(
        m, "Device", py::release_gil_before_calling_cpp_dtor())
        .def("check_recovery_allowed", &tr::DeviceSession::check_recovery_allowed,
             py::call_guard<py::gil_scoped_release>())
        .def("signal", &tr::DeviceSession::device_notification)
        .def("completion_revision", &tr::DeviceSession::completion_revision)
        .def("submit", [](tr::DeviceSession &dev, tr::SendReceipt &ticket,
                          const std::vector<Frame> &frames, int64_t gap_us, std::string family,
                          int priority, std::optional<double> until, std::optional<int64_t> max_age_us,
                          bool replace_only) {
            return native_can::submit(dev, ticket, frames, gap_us, std::move(family), priority,
                                      until, max_age_us, replace_only);
        })
        .def("cancel_pending", &tr::DeviceSession::cancel_pending)
        .def("subscribe",
             [](tr::DeviceSession &d, const std::vector<std::tuple<uint32_t, uint32_t, bool>> &keys,
                size_t capacity, bool observe) {
                 std::vector<tr::RouteRule> rules;
                 for (auto [id, mask, extended] : keys)
                     rules.push_back({id, mask, extended});
                 if (!observe)
                     return d.subscribe_rules(rules, capacity);
                 auto inbox = d.observe_rules(rules, capacity);
                 inbox->set_device_notification(d.device_notification());
                 return inbox;
             }, py::arg("rules"), py::arg("capacity"), py::arg("observe") = false)
        .def("health",
             [](const tr::DeviceSession &d) {
                 auto h = d.health();
                 return py::make_tuple(h.accepting, h.faulted, h.generation, h.channel_instance,
                                       h.pending_fifo, h.pending_latest, h.in_flight_frames,
                                       timestamp(h.oldest_pending), h.consecutive_send_errors);
             })
        .def("close", [](tr::DeviceSession &d, double until) {
            py::gil_scoped_release unlock;
            d.close_until(deadline(until));
        });
#ifdef LINKERBOT_HAS_ARM_CPP
    bind_arm_cycle(m);
    bind_arm_device(m);
#endif
#ifdef LINKERBOT_HAS_HAND_CPP
    bind_hand_cycle(m);
#ifdef LINKERBOT_HAS_HAND_RUNTIME
    bind_hand_runtime(m);
#endif
    namespace hand = linkerbot::hand;
    m.def("hand_force_rates", [](double automatic, const std::vector<hand::ForceRateRequest> &fields,
                                 bool strict) {
        const auto result = hand::resolve_force_rates(automatic, fields, strict);
        return py::make_tuple(result.fields, result.queries, result.unsupported, result.firmware);
    });
    const auto readonly = py::module_::import("types").attr("MappingProxyType");
    py::dict profiles;
    auto motion_name = [](hand::JointMotionType motion) {
        using Motion = hand::JointMotionType;
        switch (motion) {
        case Motion::kFlexion: return "flexion";
        case Motion::kAbduction: return "abduction";
        case Motion::kRoll: return "roll";
        case Motion::kRotation: return "rotation";
        case Motion::kWrist: return "wrist";
        default: return "unknown";
        }
    };
    for (auto model : hand::supported_models()) {
        const auto &r = hand::identity_probe::rule_for(model);
        py::dict profile;
        profile["transport"] = r.wire_protocol == hand::TransportKind::kCan ? "can" : "can_fd";
        profile["classic"] = py::tuple(py::cast(r.factory_prefixes));
        profile["hop"] = r.supports_hop();
        profile["hop_l6"] = r.uses_l6_hop_profile();
        profile["sided"] = r.requires_side();
        profile["modbus"] = r.modbus;
        profile["default"] = r.hop_only() ? "hop" : "legacy";
        py::dict families;
        if (!r.hop_only())
            families["legacy"] = r.supports_torque_variant() ? "l30" : "legacy";
        if (r.supports_torque_variant())
            families["l30_z"] = "l30_z";
        if (r.modbus)
            families["modbus_rtu"] = "modbus";
        using Hop = hand::identity_probe::HopFamily;
        switch (r.hop_family) {
        case Hop::kNone: break;
        case Hop::kSixAxis:
        case Hop::kSixAxisL6: families["hop"] = "hop_six"; break;
        case Hop::kO30: families["hop"] = "o30"; break;
        case Hop::kA30: families["hop"] = "a30"; break;
        }
        profile["families"] = readonly(families);
        // Both sides share the declared public joint order and percentage endpoints.
        const auto &joints = hand::declared_capabilities(model).joints;
        py::tuple specs(joints.size());
        for (const auto &joint : joints) {
            const auto &range = joint.raw_angle_range;
            py::object endpoints = py::none();
            if (const auto &p = joint.percent_mapping)
                endpoints = py::make_tuple(p->raw_at_zero, p->raw_at_hundred,
                                           p->zero_label, p->hundred_label);
            specs[joint.index] = py::make_tuple(
                joint.name, motion_name(joint.motion_type),
                py::make_tuple(range.minimum, range.maximum, range.integer_only, range.step),
                endpoints);
        }
        profile["joints"] = std::move(specs);
        profiles[hand::model_spelling(model)] = readonly(profile);
    }
    m.attr("hand_profiles") = readonly(profiles);
    py::dict faults;
    for (const auto &profile : hand::fault_profiles()) {
        py::dict bits;
        for (const auto &flag : profile.flags)
            bits[flag.name] = py::make_tuple(flag.mask, flag.description);
        faults[profile.name] = py::make_tuple(
            static_cast<uint8_t>(~profile.defined), readonly(bits),
            py::cpp_function([p = &profile](uint8_t raw) { return py::tuple(py::cast(p->codes(raw))); }));
    }
    m.attr("hand_faults") = readonly(faults);
    m.def("hand_product_model", [](std::string_view product, bool hop) -> py::object {
        const auto model = hop ? hand::identity_probe::hop_model_from_product_code(product)
                               : hand::identity_probe::classic_model_from_product_code(product);
        if (model == hand::Model::kUnknown)
            return py::none();
        return py::str(hand::model_spelling(model));
    });
#endif
#ifdef LINKERBOT_HAS_HAND_FD
    bind_hand_fd(m);
#endif
#ifdef LINKERBOT_HAS_ARM_TRAJECTORY
    bind_kinematics(m);
    bind_trajectory(m);
#endif
#ifdef LINKERBOT_HAS_HAND_MODBUS
    bind_hand_modbus(m);
#endif
}
