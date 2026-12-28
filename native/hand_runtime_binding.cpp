#include <algorithm>
#include <cmath>
#include <type_traits>

#include <linkerbot/hand/api/device.hpp>
#include <linkerbot/hand/api/descriptions.hpp>
#include <linkerbot/hand/discovery.hpp>
#include <linkerbot/hand/identity.hpp>
#include <linkerbot/transport/session.hpp>
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

namespace py = pybind11;
namespace hand = linkerbot::hand;
namespace tr = linkerbot::transport;

namespace {
    using namespace pybind11::literals;
    using namespace std::chrono;
    using Device = hand::HandDevice;
    using Semantic = hand::TelemetrySemantic;
    using Config = hand::HandDeviceConfig;

    milliseconds timeout(double sec) {
        if (!std::isfinite(sec) || sec <= 0 || sec >= duration<double>(steady_clock::duration::max()).count())
            throw hand::ValidationError("timeout must be finite, positive and representable");
        return ceil<milliseconds>(duration<double>(sec));
    }

    void serial_line(hand::HandRS485Config &serial, char parity, uint8_t stop_bits, double gap,
                     double guard, double acquire, double send, std::optional<bool> tx_high) {
        const auto interval = [](double sec) {
            if (!std::isfinite(sec) || sec < 0 || sec >= duration<double>(nanoseconds::max()).count())
                throw hand::ValidationError("invalid serial interval");
            return ceil<nanoseconds>(duration<double>(sec));
        };
        serial.parity = parity;
        serial.stop_bits = stop_bits;
        serial.rts_high_during_send = tx_high;
        serial.inter_frame = interval(gap);
        serial.late_response_guard = interval(guard);
        serial.acquire_timeout = interval(acquire);
        serial.send_timeout = interval(send);
    }

    template <typename D> py::object seconds(const std::optional<D> &v) {
        if (!v)
            return py::none();
        if constexpr (std::is_same_v<D, steady_clock::time_point>)
            return py::float_(duration<double>(v->time_since_epoch()).count());
        else
            return py::float_(duration<double>(*v).count());
    }

    const char *side_name(hand::HandSide side) {
        return side == hand::HandSide::kLeft ? "left" : side == hand::HandSide::kRight ? "right" : "unknown";
    }

    py::dict error(const hand::ErrorInfo &e) {
        return py::dict("code"_a = hand::error_code_name(e.code), "message"_a = e.message, "error_type"_a = e.error_type,
                        "operation"_a = e.context.operation, "model"_a = e.context.model,
                        "generation"_a = e.context.generation);
    }

    py::dict exception_data(const hand::HandError &e) {
        const auto *response = dynamic_cast<const hand::ResponseTimeoutError *>(&e);
        auto result = error({e.code(), e.what(), response ? "ResponseTimeoutError" : "", e.context()});
        if (response) {
            result["response_timeout_s"] = duration<double>(response->response_window()).count();
            result["late_response_guard_s"] = duration<double>(response->late_guard()).count();
        }
        return result;
    }

    py::tuple metadata(const hand::SampleMeta &m) {
        py::object when = py::none();
        if (m.valid && m.collected_at)
            when = py::int_(duration_cast<nanoseconds>(m.collected_at->time_since_epoch()).count());
        const char *origin = "device_response";
        if (!m.valid)
            origin = "none";
        else if (m.origin == hand::TelemetryValueOrigin::kCommandCache)
            origin = "command_cache";
        else if (m.delivery == hand::TelemetryDelivery::kCommandResponse)
            origin = "device_command_feedback";
        else if (m.delivery == hand::TelemetryDelivery::kPeriodicReport)
            origin = "device_report";
        else if (m.origin == hand::TelemetryValueOrigin::kDeviceConfigured)
            origin = "device_config_response";
        return py::make_tuple(m.sequence, when, m.connection_generation, origin, m.within_declared_range);
    }

    py::dict identity(const hand::DeviceIdentity &v) {
        py::dict fields;
        for (const auto &[name, field] : v.hop_fields)
            fields[py::str(name)] = py::make_tuple(py::bytes(std::string(field.first.begin(), field.first.end())), field.second);
        return py::dict("model"_a = hand::model_spelling(v.model), "side"_a = side_name(v.side),
                        "reported_side"_a = v.reported_side ? py::cast(side_name(*v.reported_side)) : py::none(),
                        "address"_a = v.address, "serial_number"_a = v.serial_number, "product_code"_a = v.product_code,
                        "device_uid"_a = v.device_uid, "firmware_version"_a = v.firmware_version,
                        "protocol_name"_a = v.protocol_name, "protocol_version"_a = v.protocol_version,
                        "hardware_version"_a = v.hardware_version, "mechanical_version"_a = v.mechanical_version,
                        "hop_fields"_a = fields, "sensor_variant"_a = v.sensor_variant, "versions"_a = v.version_triplets,
                        "raw"_a = py::bytes(std::string(v.raw_identity.begin(), v.raw_identity.end())),
                        "meta"_a = metadata(v.meta));
    }

    template <class T> py::dict sample(const T &v) {
        return py::dict("raw"_a = v.raw, "meta"_a = metadata(v.meta));
    }

    py::dict sample(const hand::FaultSample &v) {
        return py::dict("raw"_a = v.raw, "meta"_a = metadata(v.meta), "registers"_a = v.raw_registers);
    }

    py::tuple sensor(const hand::o30::SensorInfo &v) {
        return py::make_tuple(v.selected, v.type, v.unit, v.data_range, v.maximum_rows, v.maximum_columns,
                              v.rows, v.columns, v.flags, v.descriptor, v.total_length);
    }

    py::object force_scalar(const hand::ForceScalar &value) {
        return std::visit([](const auto number) { return py::cast(number); }, value);
    }

    py::object force_value(const hand::ForceValue &value) {
        return std::visit([](const auto &item) -> py::object {
            using Value = std::decay_t<decltype(item)>;
            if constexpr (std::is_same_v<Value, std::array<hand::ForceScalar, 3>>) {
                return py::make_tuple(force_scalar(item[0]), force_scalar(item[1]), force_scalar(item[2]));
            } else {
                return py::cast(item);
            }
        }, value);
    }

    py::list force_raw(const std::vector<std::optional<std::vector<hand::ForceValue>>> &raw) {
        py::list result;
        for (const auto &finger : raw) {
            if (!finger) {
                result.append(py::none());
                continue;
            }
            py::list values;
            for (const auto &value : *finger) values.append(force_value(value));
            result.append(std::move(values));
        }
        return result;
    }

    const char *force_channel(Semantic s);

    py::dict sample(const hand::ForceSample &v) {
        py::list fields, sensors;
        for (const auto &x : v.fields)
            fields.append(py::make_tuple(x.name, x.sensor_names, force_raw(x.raw), x.units, x.encodings,
                                         x.valid_values, metadata(x.meta), x.scale_note, force_channel(x.query_channel)));
        for (const auto &info : v.sensor_info) sensors.append(sensor(info));
        return py::dict("meta"_a = metadata(v.meta), "fields"_a = fields, "sensor_info"_a = sensors,
                        "matrix_shapes"_a = v.matrix_shapes, "unsupported"_a = v.unsupported_fields);
    }

    // Only an API name mapping, independent of device models or wire objects.
#define READS(X) \
    X(angles, kAngles, get_angles, angles) \
    X(measured_speeds, kMeasuredSpeeds, get_speeds, measured_speeds) \
    X(configured_speeds, kConfiguredSpeeds, get_configured_speeds, configured_speeds) \
    X(configured_accelerations, kConfiguredAccelerations, get_configured_accelerations, configured_accelerations) \
    X(currents, kCurrents, get_currents, currents) \
    X(current_limits, kCurrentLimits, get_current_limits, current_limits) \
    X(position_kp, kPositionKp, get_position_kp, position_kp) \
    X(position_kd, kPositionKd, get_position_kd, position_kd) \
    X(torque_kd, kTorqueKd, get_torque_kd, torque_kd) \
    X(torques_limits, kTorqueLimits, get_torque_limits, torque_limits) \
    X(torques, kTorques, get_torques, torques) \
    X(temperatures, kTemperatures, get_temperatures, temperatures) \
    X(faults, kFaults, get_faults, faults) \
    X(voltages, kVoltages, get_voltages, voltages) \
    X(motion_times, kMotionTimes, get_motion_times, motion_times) \
    X(stall_detection_times, kStallDetectionTimes, get_stall_detection_times, stall_detection_times) \
    X(stall_thresholds, kStallThresholds, get_stall_thresholds, stall_thresholds) \
    X(stall_hold_currents, kStallHoldCurrents, get_stall_hold_currents, stall_hold_currents) \
    X(stall_hold_torques, kStallHoldTorques, get_stall_hold_torques, stall_hold_torques) \
    X(limit_compensations, kLimitCompensations, get_limit_compensations, limit_compensations) \
    X(voltage_limits, kVoltageLimits, get_voltage_limits, voltage_limits) \
    X(temperature_limits, kTemperatureLimits, get_temperature_limits, temperature_limits) \
    X(configured_angles, kConfiguredAngles, get_configured_angles, configured_angles) \
    X(configured_torques, kConfiguredTorques, get_configured_torques, configured_torques)

    Semantic semantic(const std::string &name) {
#define MATCH(key, tag, getter, member) if (name == #key) return Semantic::tag;
        READS(MATCH)
#undef MATCH
        if (name == "force")
            return Semantic::kForce;
        for (auto force : {Semantic::kForceFns, Semantic::kForceFt, Semantic::kForceFts,
                           Semantic::kForceFd, Semantic::kForceFds, Semantic::kForcePx})
            if (name == force_channel(force))
                return force;
        throw hand::ValidationError("unknown telemetry semantic " + name);
    }

    const char *force_channel(Semantic s) {
        switch (s) {
        case Semantic::kForceFns: return "force_fns";
        case Semantic::kForceFt: return "force_ft";
        case Semantic::kForceFts: return "force_fts";
        case Semantic::kForceFd: return "force_fd";
        case Semantic::kForceFds: return "force_fds";
        case Semantic::kForcePx: return "force_px";
        default: return "force";
        }
    }

    py::dict snapshot(const hand::HandSnapshot &s) {
        py::dict result("captured"_a = duration<double>(s.captured_at.time_since_epoch()).count(),
                        "revision"_a = s.snapshot_sequence, "generation"_a = s.connection_generation);
        if (s.device_info)
            result["device_info"] = identity(*s.device_info);
        if (s.force)
            result["force"] = sample(*s.force);
#define ROW(key, tag, getter, member) if (s.member) result[#key] = sample(*s.member);
        READS(ROW)
#undef ROW
        return result;
    }

    py::dict read_sample(Device &d, const std::string &name, double sec) {
        const auto wait = timeout(sec);
#define GET(key, tag, getter, member) \
        if (name == #key) { \
            auto value = [&] { py::gil_scoped_release unlocked; return d.getter(wait); }(); \
            return sample(value); \
        }
        READS(GET)
#undef GET
        if (name == "force" || name.rfind("force_", 0) == 0) {
            auto value = [&] {
                py::gil_scoped_release unlocked;
                return name == "force" ? d.get_force(wait) : d.get_force(std::vector<std::string>{name.substr(6)}, wait);
            }();
            auto result = sample(value);
            result["query"] = name;
            return result;
        }
        throw hand::UnsupportedOperationError("unknown read semantic " + name);
    }
    const char *telemetry_name(Semantic semantic) {
#define NAME(key, tag, getter, member) if (semantic == Semantic::tag) return #key;
        READS(NAME)
#undef NAME
        return force_channel(semantic);
    }
#undef READS

    constexpr const char *command_names[] = {
        "angles", "speeds", "accelerations", "current_limits", "position_kp", "position_kd",
        "torque_kd", "torques_limits", "torques", "motion_times", "stall_detection_times",
        "stall_thresholds", "stall_hold_currents", "limit_compensations", "voltage_limits",
        "temperature_limits", "stall_hold_torques"};

    hand::CommandHandle submit(Device &d, const std::string &name, const std::vector<double> &values,
                               std::optional<uint64_t> generation) {
        const bool force = name == "force_set_angles";
        const auto it = std::find(std::begin(command_names), std::end(command_names), force ? "angles" : name);
        if (it == std::end(command_names))
            throw hand::UnsupportedOperationError("unknown command semantic " + name);
        return d.submit_if_current(generation ? *generation : d.verified_generation(),
                                   static_cast<hand::CommandSemantic>(it - std::begin(command_names)), values, force);
    }

    hand::CommandHandle operate(Device &d, const std::string &name, const std::vector<double> &values,
                                std::optional<uint64_t> generation) {
        if (name == "force_set_angles")
            return submit(d, name, values, generation);
        hand::DeviceOperation operation;
        if (name == "save_parameters")
            operation = hand::DeviceOperation::kSaveParameters;
        else if (name == "clear_faults")
            operation = hand::DeviceOperation::kClearFaults;
        else if (name == "enable")
            operation = hand::DeviceOperation::kEnable;
        else if (name == "disable")
            operation = hand::DeviceOperation::kDisable;
        else if (name == "calibrate")
            operation = hand::DeviceOperation::kCalibrate;
        else
            throw hand::UnsupportedOperationError("unknown operation " + name);
        return d.submit_operation_if_current(generation ? *generation : d.verified_generation(), operation);
    }

    const char *stage(hand::CommandStage value) {
        static const char *names[]{"accepted", "dispatched", "acknowledged", "failed", "superseded", "failed"};
        return names[static_cast<unsigned>(value)];
    }

    py::tuple latency(const hand::LatencyMetrics &l) {
        return py::make_tuple(l.count, seconds(l.p50), seconds(l.p95), seconds(l.p99));
    }

    py::dict health(const hand::HandHealth &h) {
        static const char *lifecycle[]{"closed", "opening", "open", "closing", "recovering", "faulted"};
        static const char *connection[]{"closed", "connecting", "connected", "reconnecting", "faulted"};
        static const char *policies[]{"query_only", "command_feedback_only", "adaptive"};
        py::list channels, families, force;
        for (const auto &c : h.channels) {
            channels.append(py::make_tuple(c.channel, c.requested_hz, c.achieved_hz, c.missed_deadlines, c.timeouts,
                                          c.completed_reads, c.command_feedback_samples, c.feedback_samples,
                                          c.feedback_policy ? py::cast(policies[static_cast<int>(*c.feedback_policy)]) : py::none(),
                                          seconds(c.data_age.age), c.data_age.valid, c.data_age.stale,
                                          c.data_age.sequence, c.data_age.generation, c.supported, c.polling_paused));
        }
        size_t fifo = 0;
        for (const auto &f : h.command_families) {
            families.append(py::make_tuple(f.family, f.pending, f.accepted, f.dispatched, f.acknowledged, f.failed, f.superseded));
            if (f.family == "discrete_operations")
                fifo = f.pending;
        }
        for (const auto &f : h.force_fields)
            force.append(py::make_tuple(f.field, f.requested_hz, f.query_hz, f.achieved_hz,
                                        f.query_channel ? py::cast(force_channel(*f.query_channel)) : py::none(), f.supported));
        return py::dict("lifecycle"_a = lifecycle[static_cast<int>(h.lifecycle_state)],
                        "connection"_a = connection[static_cast<int>(h.connection_state)], "connected"_a = h.connected(),
                        "polling"_a = h.polling_active, "generation"_a = h.connection_generation,
                        "verified"_a = h.identity_verified, "recoveries"_a = h.reconnect_count,
                        "tx"_a = seconds(h.last_successful_send), "rx"_a = seconds(h.last_successful_receive),
                        "round"_a = seconds(h.last_successful_transaction), "errors"_a = h.consecutive_errors,
                        "error"_a = h.recent_error ? py::object(error(*h.recent_error)) : py::none(),
                        "families"_a = families, "fifo"_a = fifo, "channels"_a = channels, "force"_a = force,
                        "latency"_a = latency(h.transaction_latency),
                        "transport"_a = py::make_tuple(h.session.tx_frames, h.session.rx_frames, h.session.tx_bytes,
                            h.session.rx_bytes, h.session.overflows, h.session.route_misses, h.session.pending_tx, h.session.pending_rx));
    }

    py::tuple range(const hand::NumericRange &v) {
        return py::make_tuple(v.minimum, v.maximum, v.integer_only, v.step);
    }

    // Wire fields and model rules live in Hand C++. Only the public SDK
    // vocabulary is translated here; no model table is maintained by pybind.
    constexpr const char *operations[] = {"read_device_info", "clear_faults", "enable", "disable",
        "calibrate", "save_parameters", "save_parameters_confirmed", "force_set_angles"};
    constexpr const char *confidence[] = {"measured", "documented", "approximate", "conflicting", "unknown"};
    constexpr const char *motion[] = {"unknown", "flexion", "abduction", "roll", "rotation", "wrist"};
    constexpr const char *quantization[] = {"nearest_ties_away_from_zero", "floor", "ceil"};
    constexpr const char *read_mode[] = {"query", "report", "query_and_report", "command_cache", "command_response"};
    constexpr const char *transport_kind[] = {"can", "can_fd", "rs485"};
    static_assert(std::size(command_names) == size_t(hand::CommandSemantic::kStallHoldTorques) + 1);

    py::object stall(const hand::DeviceCapabilities &v, hand::CommandSemantic field) {
        auto value = hand::stall_field(v, field);
        if (!value) return py::none();
        return py::make_tuple(range(value->raw_ranges.front()), value->raw_encoding,
                              value->raw_unit, value->raw_scale_note, confidence[int(value->unit_confidence)]);
    }
    py::dict capabilities(const hand::DeviceCapabilities &v) {
        py::list joints, commands, telemetry;
        for (const auto &joint : v.joints) {
            py::object percent = py::none(), physical = py::none();
            if (const auto &p = joint.percent_mapping)
                percent = py::make_tuple(p->raw_at_zero, p->raw_at_hundred, p->zero_label,
                                         p->hundred_label, confidence[int(p->confidence)], quantization[int(p->quantization)]);
            if (const auto &p = joint.physical_angle_mapping)
                physical = py::make_tuple(p->raw_at_first, p->raw_at_second, p->radians_at_first,
                                          p->radians_at_second, confidence[int(p->confidence)]);
            joints.append(py::make_tuple(joint.name, motion[int(joint.motion_type)], range(joint.raw_angle_range),
                                         percent, physical, joint.coupled_with));
        }
        for (const auto &c : v.commands) {
            py::list ranges;
            for (const auto &r : c.raw_ranges) ranges.append(range(r));
            commands.append(py::make_tuple(command_names[int(c.semantic)], c.channels, ranges, c.raw_encoding, c.raw_unit,
                                           c.raw_scale_note, confidence[int(c.unit_confidence)],
                                           c.ack_support != hand::AckSupport::kUnsupported, c.returns_current_state));
        }
        for (const auto &t : v.telemetry) {
            py::object bounds = py::none();
            if (t.raw_range) bounds = range(*t.raw_range);
            telemetry.append(py::make_tuple(telemetry_name(t.semantic), t.channels, read_mode[int(t.read_mode)], t.raw_encoding, t.shape,
                                            bounds, t.raw_unit, t.raw_scale_note, confidence[int(t.unit_confidence)],
                                            t.device_measured, t.device_queried, t.freshness_ms, t.recommended_hz,
                                            t.estimated_transaction_s, t.decoded_statuses, t.projection,
                                            t.force_fields, t.max_matrix_cells));
        }
        const auto &t = v.transport;
        const auto &o = v.operations;
        py::list acks, unsupported;
        for (auto op : o.acknowledged_operations)
            if (op != hand::DeviceOperation::kSaveParametersConfirmed) acks.append(operations[int(op)]);
        for (auto channel : v.firmware_unsupported_telemetry) unsupported.append(telemetry_name(channel));
        return py::dict("joints"_a=joints, "commands"_a=commands, "telemetry"_a=telemetry,
                        "transport"_a=py::make_tuple(transport_kind[int(t.kind)], t.nominal_bitrate, t.data_bitrate, t.addressing_note),
                        "operations"_a=py::make_tuple(o.read_device_info, o.clear_faults, o.enable, o.disable, o.calibrate,
                                                      o.save_parameters, o.read_stall_protection, o.write_stall_protection,
                                                      acks, o.read_can_configuration,
                                                      o.write_can_configuration, o.force_set_angles),
                        "unsupported"_a=unsupported, "fields"_a=v.identity_fields, "fault"_a=v.fault_profile,
                        "stall"_a=py::make_tuple(stall(v, hand::CommandSemantic::kStallDetectionTimes),
                                                stall(v, hand::CommandSemantic::kStallThresholds),
                                                stall(v, hand::CommandSemantic::kStallHoldCurrents),
                                                confidence[int(v.stall_confidence)]));
    }

    Config config(const std::string &model, const std::string &side, const std::string &protocol,
                  const std::string &channel, bool fd, std::optional<uint32_t> address) {
        const auto selected = side == "left" ? hand::HandSide::kLeft
                            : side == "right" ? hand::HandSide::kRight : hand::HandSide::kUnknown;
        const auto wire = protocol == "modbus_rtu" ? hand::TransportKind::kRs485
                        : fd ? hand::TransportKind::kCanFd : hand::TransportKind::kCan;
        return hand::endpoint_config(model, selected, protocol, channel, wire, address);
    }
}

void bind_hand_runtime(py::module_ &m) {
    // Distinguishes a runtime that can carry non-default RTU line settings
    // through discovery and opening from older bindings with the same types.
    m.attr("hand_force_sample_schema") = py::int_(2);
    m.attr("hand_serial_discovery_line") = py::bool_(true);
    m.attr("hand_can_generation") = py::bool_(true);
    m.attr("hand_operation_generation") = py::bool_(true);
    // Keep the complete C++ identity between Python close/open cycles. The
    // opaque value owns neither the device nor any transport resources.
    py::class_<hand::DeviceIdentity>(m, "_HandIdentity");
    using Candidate = hand::DiscoveryCandidate;
    py::class_<Candidate>(m, "HandDiscoveryCandidate")
        .def_property_readonly("identity", [](const Candidate &c) { return identity(c.identity()); })
        .def_property_readonly("address", [](const Candidate &c) {
            const auto &a = c.address();
            return py::make_tuple(a.scheme(), a.request_id(), a.response_id(), a.extended_id(), a.node_id());
        })
        .def_property_readonly("problems", [](const Candidate &c) {
            py::list result;
            for (const auto &p : c.problems())
                result.append(py::make_tuple(p.code(), p.message()));
            return result;
        })
        .def_property_readonly("verified", [](const Candidate &c) { return c.status() == hand::DiscoveryStatus::kVerified; })
        .def("__deepcopy__", [](const Candidate &c, py::dict) { return c; });
    m.def("discover_hand_endpoints", [](const std::shared_ptr<tr::DeviceSession> &session, py::object cfg,
                                        py::object channel, const std::string &wire, double remaining,
                                        py::object serial_key) {
        hand::DiscoveryConfig scan;
        scan.total_timeout = timeout(remaining);
        scan.response_timeout = timeout(cfg.attr("response_timeout_s").cast<double>());
        scan.send_timeout = timeout(cfg.attr("send_timeout_s").cast<double>());
        const auto delay = cfg.attr("inter_request_delay_s").cast<double>();
        scan.inter_request_delay = delay == 0 ? milliseconds::zero() : timeout(delay);
        scan.route_queue_capacity = cfg.attr("route_queue_capacity").cast<size_t>();
        const auto name = channel.attr("name").cast<std::string>();
        std::vector<Candidate> candidates;
        py::list failures;
        if (wire == "rs485") {
            const auto serial = cfg.attr("rs485");
            scan.backends = {"rs485"};
            scan.rs485.slave_ids = serial.attr("slave_ids").cast<std::vector<uint8_t>>();
            if (!serial_key.is_none()) {
                const auto settings = serial_key.attr("serial");
                const auto mode = settings.attr("rs485_mode");
                scan.rs485.ports = {serial_key.attr("port").cast<std::string>()};
                scan.rs485.baudrate = settings.attr("baudrate").cast<uint32_t>();
                serial_line(scan.rs485.line.emplace(), settings.attr("parity").cast<char>(),
                            settings.attr("stopbits").cast<uint8_t>(), serial_key.attr("inter_frame_s").cast<double>(),
                            serial_key.attr("late_response_guard_s").cast<double>(),
                            serial_key.attr("bus_acquire_timeout_s").cast<double>(),
                            settings.attr("write_timeout_s").cast<double>(),
                            mode.is_none() ? std::nullopt : std::optional{mode.attr("rts_level_for_tx").cast<bool>()});
            } else {
                if (name.rfind("rs485:", 0) != 0 || name.size() == 6)
                    throw hand::ValidationError("missing RS485 discovery port");
                scan.rs485.ports = {name.substr(6)};
                scan.rs485.baudrate = serial.attr("baudrate").cast<uint32_t>();
            }
            const auto report = [&] {
                py::gil_scoped_release release;
                hand::RS485DiscoverySource source;
                return hand::discover_hands(scan, source);
            }();
            candidates = report.candidates();
            for (const auto &f : report.failures())
                failures.append(py::make_tuple(f.operation(), f.code(), f.message(), f.error_type().value_or("DiscoveryError")));
        } else {
            if (wire != "can" && wire != "can_fd")
                throw hand::ValidationError("invalid CAN discovery link");
            scan.l30_node_ids = cfg.attr("l30_node_ids").cast<std::vector<uint8_t>>();
            scan.o30_request_ids = cfg.attr("o30_request_ids").cast<std::vector<uint32_t>>();
            const auto ids = cfg.attr("hop_request_ids").cast<std::optional<std::vector<uint32_t>>>();
            const bool fd = wire == "can_fd", brs = cfg.attr("hop_brs").cast<bool>();
            const hand::DiscoveryChannel link(channel.attr("provider").cast<std::string>(), name,
                fd ? hand::TransportKind::kCanFd : hand::TransportKind::kCan,
                channel.attr("nominal_bitrate").cast<std::optional<uint32_t>>(),
                fd ? channel.attr("data_bitrate").cast<std::optional<uint32_t>>() : std::nullopt,
                channel.attr("supports_classic").cast<bool>(), channel.attr("supports_fd").cast<std::optional<bool>>());
            py::gil_scoped_release release;
            candidates = hand::discover_on_device(scan, link, session, ids, brs);
        }
        return py::make_tuple(std::move(candidates), failures);
    }, "session"_a, "config"_a, "channel"_a, "wire"_a, "remaining"_a, "serial_key"_a = py::none());
    py::register_local_exception_translator([](std::exception_ptr ptr) {
        if (!ptr)
            return;
        try {
            std::rethrow_exception(ptr);
        } catch (const hand::HandError &e) {
            auto value = exception_data(e);
            py::object exc = py::reinterpret_steal<py::object>(PyObject_CallOneArg(PyExc_RuntimeError, value.ptr()));
            if (exc)
                PyErr_SetObject(PyExc_RuntimeError, exc.ptr());
        }
    });
    m.def("hand_wrist_feedback", &hand::wrist_feedback);
    m.def("hand_tactile_layout", &hand::tactile_layout);
    m.def("hand_declared_capabilities", [](const std::string &model, const std::string &side,
                                          const std::string &protocol, bool fd) {
        const auto selected = side == "left" ? hand::HandSide::kLeft
                            : side == "right" ? hand::HandSide::kRight : hand::HandSide::kUnknown;
        const auto wire = protocol == "modbus_rtu" ? hand::TransportKind::kRs485
                        : fd ? hand::TransportKind::kCanFd : hand::TransportKind::kCan;
        return capabilities(hand::inspect_endpoint(model, selected, protocol, wire));
    });
    py::class_<Config>(m, "HandRuntimeConfig")
        .def(py::init(&config))
        .def_property_readonly("request_id", [](const Config &c) {
            return hand::declared_capabilities(c).transport.request_id;
        })
        .def_property_readonly("standard_tx_ids", [](const Config &c) {
            auto t = hand::declared_capabilities(c).transport;
            if (t.extended_frame || t.kind == hand::TransportKind::kRs485 || !t.request_id) return py::tuple();
            return py::tuple(py::make_tuple(*t.request_id));
        })
        .def_readwrite("hop_brs", &Config::hop_brs)
        .def_readwrite("o30_tactile_batch_reads", &Config::o30_tactile_batch_reads)
        .def_readwrite("command_rate_hz", &Config::command_rate_hz)
        .def_readwrite("discrete_queue_capacity", &Config::discrete_queue_capacity)
        .def_readwrite("read_waiter_capacity", &Config::read_waiter_capacity)
        .def_readwrite("route_queue_capacity", &Config::route_queue_capacity)
        .def_readwrite("recovery_attempts", &Config::recovery_attempts)
        .def("timing", [](Config &c, double identity, std::optional<double> response, double shutdown,
                          double recovery, double quiet) {
            c.identity_timeout = timeout(identity);
            c.response_timeout = response ? std::optional<milliseconds>{timeout(*response)} : std::nullopt;
            if (c.response_timeout)
                c.transaction_timeout = *c.response_timeout;
            c.shutdown_timeout = timeout(shutdown);
            c.recovery_timeout = timeout(recovery);
            c.recovery_quiet = timeout(quiet);
            c.recovery_backoff = c.recovery_quiet;
        })
        .def("reconnect", [](Config &c, bool automatic, double initial, double maximum) {
            c.auto_reconnect = automatic;
            c.reconnect_initial_delay = timeout(initial);
            c.reconnect_max_delay = timeout(maximum);
        })
        .def("serial_line", [](Config &c, char parity, uint8_t stop_bits, double gap, double guard,
                               double acquire, double send, std::optional<bool> tx_high) {
            if (!c.rs485) throw hand::ValidationError("serial settings require Modbus");
            serial_line(*c.rs485, parity, stop_bits, gap, guard, acquire, send, tx_high);
        })
        .def("serial", [](Config &c, uint32_t baud, std::optional<std::pair<unsigned, unsigned>> matrix) {
            if (!c.rs485)
                throw hand::ValidationError("serial settings require Modbus");
            c.rs485->baudrate = baud;
            c.rs485->matrix_size = matrix;
        });

    py::class_<hand::CommandHandle>(m, "HandCommand")
        .def_property_readonly("id", &hand::CommandHandle::command_id)
        .def_property_readonly("family", [](const hand::CommandHandle &h) { return static_cast<int>(h.family()); })
        .def_property_readonly("ack", [](const hand::CommandHandle &h) {
            return h.ack_expectation() == hand::AckExpectation::kRequired;
        })
        .def_property_readonly("stage", [](const hand::CommandHandle &h) { return stage(h.stage()); })
        .def_property_readonly("sent_frames", &hand::CommandHandle::sent_frames)
        .def_property_readonly("done", &hand::CommandHandle::done)
        .def_property_readonly("history", [](const hand::CommandHandle &h) {
            py::list result;
            for (const auto &t : h.history())
                result.append(py::make_tuple(stage(t.stage), duration<double>(t.timestamp.time_since_epoch()).count(),
                                             t.sent_frames));
            return result;
        })
        .def_property_readonly("error", [](const hand::CommandHandle &h) -> py::object {
            if (auto pointer = h.error()) {
                try {
                    std::rethrow_exception(pointer);
                } catch (const hand::HandError &e) {
                    return exception_data(e);
                } catch (const std::exception &e) {
                    return error({hand::ErrorCode::kInternal, e.what(), "HandError", {}});
                }
            }
            return py::none();
        })
        .def("wait", [](const hand::CommandHandle &h, std::optional<double> sec) {
            py::gil_scoped_release unlocked;
            if (sec && !h.wait_for(timeout(*sec)))
                throw hand::TimeoutError("command did not complete before the deadline");
            return stage(h.wait());
        });

    py::class_<Device>(m, "HandRuntime", py::release_gil_before_calling_cpp_dtor())
        .def(py::init<Config>())
        .def(py::init([](Config c, const Candidate &candidate) {
            return candidate.create_bound_device(std::move(c));
        }))
        .def(py::init([](Config c, const hand::DeviceIdentity &expected) {
            return std::make_unique<Device>(std::move(c), Device::TransportFactory{}, expected);
        }))
        .def_property_readonly("identity_pin", [](const Device &d) {
            auto pin = d.get_identity();
            if (!pin) throw hand::DeviceNotReadyError("hand identity unavailable after open");
            return std::move(*pin);
        })
        .def_property_readonly("is_open", &Device::is_open)
        .def_property_readonly("verified_generation", &Device::verified_generation)
        .def("capabilities", [](const Device &d, bool verified) -> py::object {
            if (!verified) return capabilities(hand::describe_capabilities(d.get_capabilities()));
            auto value = d.get_verified_capabilities();
            if (!value) return py::none();
            return capabilities(hand::describe_capabilities(std::move(*value)));
        })
        .def_property_readonly("l30_torque", [](const Device &d) {
            const auto caps = d.get_capabilities();
            // L30-Z supports commanding torque without a measured torque channel.
            return caps.model == hand::Model::kL30 && caps.supports(hand::CommandSemantic::kTorques);
        })
        .def("open", &Device::open, py::call_guard<py::gil_scoped_release>())
        .def("close", &Device::close, py::call_guard<py::gil_scoped_release>())
        .def("close_until", [](Device &d, double deadline) {
            if (!std::isfinite(deadline) || std::abs(deadline) >= duration<double>(steady_clock::duration::max()).count())
                throw hand::ValidationError("invalid shutdown deadline");
            d.close_until(steady_clock::time_point(duration_cast<steady_clock::duration>(duration<double>(deadline))));
        }, py::call_guard<py::gil_scoped_release>())
        .def("recover", [](Device &d, double sec) { d.recover_for(timeout(sec)); }, py::call_guard<py::gil_scoped_release>())
        .def("read", &read_sample)
        .def("read_force", [](Device &d, const std::vector<std::string> &fields, double sec) {
            const auto wait = timeout(sec);
            auto value = [&] { py::gil_scoped_release unlocked; return d.get_force(fields, wait); }();
            return sample(value);
        })
        .def("submit", &submit, py::arg("name"), py::arg("values"), py::arg("generation") = py::none(),
             py::call_guard<py::gil_scoped_release>())
        .def("operate", &operate, py::arg("name"), py::arg("values"), py::arg("generation") = py::none(),
             py::call_guard<py::gil_scoped_release>())
        .def("snapshot", [](const Device &d, std::optional<std::pair<uint64_t, uint64_t>> previous) -> py::object {
            auto value = [&]() -> std::optional<hand::HandSnapshot> {
                py::gil_scoped_release unlocked;
                if (previous)
                    return d.cached_snapshot_if_changed(previous->first, previous->second);
                return d.get_cached_snapshot();
            }();
            if (!value)
                return py::none();
            return snapshot(*value);
        }, py::arg("previous") = py::none())
        .def("wait_snapshot", [](const Device &d, uint64_t generation, uint64_t sequence, double sec, bool feedback) {
            hand::HandSnapshot previous;
            previous.connection_generation = generation;
            previous.snapshot_sequence = sequence;
            auto result = [&] {
                py::gil_scoped_release unlocked;
                return d.wait_for_cached_snapshot(previous, timeout(sec), feedback);
            }();
            return snapshot(result);
        })
        .def("identity", [](Device &d, double sec) {
            auto info = [&] { py::gil_scoped_release unlocked; return d.refresh_device_info(timeout(sec)); }();
            return identity(info);
        })
        .def("sensor_info", [](Device &d, double sec) {
            auto data = [&] { py::gil_scoped_release unlocked; return d.get_sensor_info(timeout(sec)); }();
            py::list result;
            for (const auto &item : data)
                result.append(sensor(item));
            return result;
        })
        .def("can_configuration", [](Device &d, double sec) {
            auto c = [&] { py::gil_scoped_release unlocked; return d.get_can_configuration(timeout(sec)); }();
            return py::make_tuple(c.request_id, static_cast<int>(c.interface_mode), c.brs, c.nominal_bitrate, c.data_bitrate);
        })
        .def("write_can_configuration", [](Device &d, uint8_t si, const std::string &bytes, double sec,
                                           std::optional<uint64_t> generation) {
            d.write_can_configuration(si, {bytes.begin(), bytes.end()}, timeout(sec), generation);
        }, py::arg("sub_index"), py::arg("payload"), py::arg("timeout"),
           py::arg("expected_generation") = py::none(), py::call_guard<py::gil_scoped_release>())
        .def("health", [](Device &d) {
            auto value = [&] { py::gil_scoped_release unlocked; return d.get_health(); }();
            return health(value);
        })
        .def("start_polling", [](Device &d, const std::map<std::string, double> &rates, int policy,
                                 const std::vector<std::pair<std::string, double>> &force) {
            hand::PollingPlan plan;
            for (const auto &[name, hz] : rates) {
                if (hz > 0)
                    plan.push_back({semantic(name), hand::polling_interval_from_hz(hz), static_cast<hand::AngleFeedbackPolicy>(policy), {}});
            }
            if (!force.empty()) {
                auto it = std::find_if(plan.begin(), plan.end(), [](const auto &p) { return p.semantic == Semantic::kForce; });
                if (it == plan.end())
                    it = plan.insert(plan.end(), {Semantic::kForce, milliseconds{100}, hand::AngleFeedbackPolicy::kAdaptive, {}});
                for (const auto &[name, hz] : force)
                    it->force_fields.push_back({name, hand::polling_interval_from_hz(hz)});
            }
            d.start_polling(plan);
        }, py::call_guard<py::gil_scoped_release>())
        .def("stop_polling", &Device::stop_polling, py::call_guard<py::gil_scoped_release>());
}
