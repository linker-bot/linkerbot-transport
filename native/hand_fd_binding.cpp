// Protocol-only adapters. Keep session ownership, wire timing and matching
// on the same HandCycle as the classic CAN devices.
#include <linkerbot/hand/a30/protocol.hpp>
#include <linkerbot/can/vendor_canfd_transport.hpp>
#include <linkerbot/hand/api/can_configuration.hpp>
#include <linkerbot/hand/l30/fragments.hpp>
#include <linkerbot/hand/l30/version.hpp>
#include <linkerbot/hand/l30_z/protocol.hpp>
#include <linkerbot/hand/o30/v25.hpp>
#include <linkerbot/hand/protocol/hop_descriptor.hpp>
#include <linkerbot/hand/protocol/hop_objects.hpp>
#include <linkerbot/hand/protocol/hop_sensors.hpp>
#include <linkerbot/hand/protocol/hop_identity.hpp>
#if __has_include(<linkerbot/hand/protocol/hop_discovery.hpp>)
#include <linkerbot/hand/protocol/hop_discovery.hpp>
#endif
#include <memory>
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

namespace py = pybind11;
namespace {
    namespace hop = linkerbot::hand::protocol::hop;
    namespace v25 = linkerbot::hand::o30::v25;
    namespace l30 = linkerbot::hand::l30;
    namespace z = linkerbot::hand::l30_z::protocol;
    using Bytes = std::vector<uint8_t>;

    Bytes raw(const std::string &data) { return {data.begin(), data.end()}; }

    const uint8_t *ptr(const std::string &data) { return reinterpret_cast<const uint8_t *>(data.data()); }

    template <typename Container>
    py::bytes wire(const Container &data, size_t skip = 0) {
        if (skip > data.size())
            throw std::invalid_argument("invalid wire offset");
        if (skip == data.size())
            return py::bytes("");
        return py::bytes(reinterpret_cast<const char *>(data.data() + skip), data.size() - skip);
    }

    template <typename Container>
    py::tuple numbers(const Container &values) {
        py::tuple result(values.size());
        size_t i = 0;
        for (auto value : values)
            result[i++] = py::int_(value);
        return result;
    }

    py::bytes version(const l30::Version &v) { return wire(Bytes{v.major, v.minor, v.patch}); }

    void bind_l30(py::module_ &m) {
        namespace p = l30::protocol;
        m.attr("l30_control") = py::make_tuple(p::kParentControl, p::kParentTactile, p::kParentConfig,
            p::kParentQuery, p::kSubPosition, p::kSubCurrentLimit, p::kSubCurrent, p::kSubSpeed,
            p::kSubTemperature, p::kSubFault, p::kSubEnable, p::kSubDisable, p::kSubConfigUnlock,
            p::kSubDeviceInfo, p::kSubProductCode, p::kSubCalibrate);
        m.attr("l30_shape") = py::make_tuple(l30::kJointCount, p::kDeviceInfoBytes, p::kTactileRows,
            p::kTactileColumns, p::kTactileDataLength, p::kTactileFirstLength, p::kTactileSecondLength);
        m.attr("z_commands") = py::make_tuple(z::kResponseBit, z::kWriteBit, z::kPosition, z::kTorque,
            z::kSpeed, z::kEnable, z::kTemperature, z::kFault, z::kCurrent, numbers(z::kFingers),
            z::kProduct, z::kVersion, z::kAddress);
        m.def("l30_control_sequence", [](const std::string &operation) {
            py::list steps;
            for (const auto &step : p::control_sequence(operation))
                steps.append(py::make_tuple(step.key, step.parent, step.subcommand, wire(step.payload, 2),
                    step.wire_bytes > 8 ? py::cast(linkerbot::can::vendor_length_to_dlc(step.wire_bytes)) : py::none()));
            return steps;
        });
        m.def("l30_id", [](uint8_t priority, uint8_t access, uint8_t parent, uint8_t sub,
                           uint8_t dst, uint8_t src) {
            return p::build_can_id({priority, access, parent, sub, dst, src});
        });
        m.def("l30_parse_id", [](uint32_t id) {
            auto info = p::parse_can_id(id);
            return py::make_tuple(info.priority, info.access, info.parent, info.subcmd, info.dst_id, info.src_id);
        });
        m.def("l30_request", [](const std::string &payload, uint8_t counter) {
            return wire(z::request_payload(raw(payload), counter));
        });
        m.def("l30_i16", [](const std::array<int16_t, l30::kJointCount> &values) {
            return wire(p::encode_i16_vector(values), 2);
        });
        m.def("l30_u16", [](const std::array<uint16_t, l30::kJointCount> &values) {
            return wire(p::encode_u16_vector(values), 2);
        });
        m.def("l30_response", [](const std::string &frame, size_t length) {
            return wire(p::decode_response_payload(ptr(frame), frame.size(), length));
        });
        m.def("l30_decode", [](const std::string &frame, bool byte_vector) {
            if (byte_vector)
                return numbers(p::decode_u8_response(ptr(frame), frame.size()));
            return numbers(p::decode_i16_response(ptr(frame), frame.size()));
        });
        m.def("l30_device_info", [](const std::string &frame) {
            auto info = l30::decode_device_info_response(raw(frame));
            return py::make_tuple(info.serial_number, version(info.software_version),
                                  version(info.hardware_version), version(info.structure_version));
        });
        py::class_<p::TactileFragments>(m, "L30Tactile")
            .def(py::init<>())
            .def("offer", [](p::TactileFragments &reader, const std::string &frame) -> py::object {
                auto value = reader.offer(raw(frame));
                if (!value)
                    return py::none();
                return wire(*value);
            });

        m.def("z_id", &z::request_id);
        m.attr("z_identity_commands") = numbers(z::IdentityReader::commands);
        py::class_<z::IdentityReader>(m, "L30ZIdentity")
            .def(py::init<uint8_t>())
            .def("offer", [](z::IdentityReader &reader, uint8_t command, const std::string &payload) -> py::object {
                if (!reader.offer(command, raw(payload)))
                    return py::none();
                const auto &v = reader.triplets();
                return py::make_tuple(reader.right(), reader.code(), wire(reader.wire()),
                                      py::make_tuple(wire(v[0]), wire(v[1]), wire(v[2])));
            });
        m.def("z_enable_sequence", [](bool enable) {
            py::list steps;
            for (const auto &step : z::enable_sequence(enable))
                steps.append(py::make_tuple(step.enabled, wire(z::enable_payload(step.enabled)),
                                            std::chrono::duration<double>(step.after_ack).count()));
            return steps;
        });
        m.def("z_factory_code", [](const std::string &data) { return z::factory_code(raw(data)); });
        m.def("z_response", [](const std::string &frame, uint32_t id, uint8_t control, bool fragments) -> py::object {
            auto response = z::decode_response(raw(frame), id, control, fragments);
            if (!response)
                return py::none();
            return py::make_tuple(response->control, response->status, wire(response->payload));
        });
        m.def("z_versions", [](const std::string &data) {
            auto v = z::versions(raw(data));
            return py::make_tuple(wire(v[0]), wire(v[1]), wire(v[2]));
        });
        m.def("z_decode", [](const std::string &data, bool byte_vector) {
            if (byte_vector) {
                if (data.size() != l30::kJointCount)
                    throw std::invalid_argument("invalid L30-Z vector length");
                return numbers(raw(data));
            }
            return numbers(z::decode_i16(raw(data)));
        });
        m.def("z_enable", [](bool enable) { return wire(z::enable_payload(enable)); });
        py::class_<z::Tactile>(m, "L30ZTactile")
            .def(py::init<>())
            .def("offer", [](z::Tactile &reader, const std::string &payload, uint8_t control) -> py::object {
                auto value = reader.offer(raw(payload), control);
                if (!value)
                    return py::none();
                return wire(*value);
            });
    }

    py::tuple tactile_values(const linkerbot::hand::o30::SensorField &field) {
        const auto &values = field.values;
        const bool triples = field.semantic == "xyz";
        if (values.size() != field.count * (triples ? 3U : 1U))
            throw py::value_error("invalid HOP tactile scalar count");
        auto number = [&](size_t offset) -> py::object {
            if (field.encoding == "F32")
                return py::float_(values[offset]);
            return py::int_(static_cast<int64_t>(values[offset]));
        };
        py::tuple result(field.count);
        for (size_t i = 0; i < field.count; ++i) {
            if (triples)
                result[i] = py::make_tuple(number(3 * i), number(3 * i + 1), number(3 * i + 2));
            else
                result[i] = number(i);
        }
        return result;
    }

    py::tuple identity_fields(const hop::IdentityReader &reader) {
        py::dict encoded, text;
        for (const auto &[name, field] : reader.fields()) {
            encoded[py::str(name)] = wire(field.first);
            text[py::str(name)] = field.second.empty() ? py::none() : py::cast(field.second);
        }
        py::object side = py::none();
        if (reader.reported_side())
            side = py::str(*reader.reported_side() == linkerbot::hand::IdentitySide::kLeft ? "left" : "right");
        return py::make_tuple(encoded, text, side, wire(reader.wire()));
    }

    void bind_hop(py::module_ &m) {
        namespace config = linkerbot::hand::detail;
        using CanReader = config::HopCanReader;
        m.attr("hop_nominal_bitrates") = numbers(linkerbot::hand::kHopNominalBitrates);
        m.attr("hop_data_bitrates") = numbers(linkerbot::hand::kHopDataBitrates);
        m.attr("hop_config_mi") = config::kHopCanMi;
        m.attr("hop_config_spans") = py::tuple(py::cast(CanReader::spans));
        m.attr("hop_save_si") = config::kHopCanSaveSi;
        py::class_<CanReader>(m, "HOPCanReader")
            .def(py::init<>())
            .def("offer", [](CanReader &reader, size_t stage, const std::string &payload) -> py::object {
                const auto value = reader.offer(stage, ptr(payload), payload.size());
                if (!value)
                    return py::none();
                return py::make_tuple(value->request_id, static_cast<uint8_t>(value->interface_mode), value->brs,
                                      value->nominal_bitrate, value->data_bitrate);
            });
        m.def("hop_can_write_rts", [](unsigned si, const std::string &data, bool legacy) {
            return config::hop_can_write_rts(si, ptr(data), data.size(), legacy);
        });
        m.def("hop_save_response", [](const std::string &data, bool legacy) {
            config::check_hop_save_response(ptr(data), data.size(), legacy);
        });
        m.def("hop_request", [](uint8_t mi, uint8_t si, uint8_t length, const std::string &payload, bool rts) {
            // Only return the common unpadded MI/SI/EDL + payload. The
            // endpoint supplies its own validated CAN ID, DLC and FD flags.
            auto message = hop::build_message(0, mi, si, length, raw(payload), rts);
            return py::bytes(reinterpret_cast<const char *>(message.data.data()), hop::kHeaderBytes + payload.size());
        });
        m.def("hop_frame", [](const std::string &frame) {
            auto decoded = hop::decode_fragment(ptr(frame), frame.size());
            return py::make_tuple(decoded.mi, decoded.si, wire(decoded.payload), decoded.rts);
        });
        py::class_<hop::ObjectRange>(m, "HOPRange")
            .def(py::init<uint8_t, uint8_t, size_t, bool>())
            .def("classic_writes", [](const hop::ObjectRange &range, const std::string &data) {
                const auto frames = range.classic_writes(raw(data));
                py::tuple requests(frames.size());
                for (size_t i = 0; i < frames.size(); ++i)
                    requests[i] = wire(frames[i]);
                return requests;
            })
            .def("classic_reads", [](const hop::ObjectRange &range) {
                const auto headers = range.classic_reads();
                py::tuple requests(headers.size());
                for (size_t i = 0; i < headers.size(); ++i)
                    requests[i] = wire(headers[i]);
                return requests;
            })
            .def("offer_classic", [](hop::ObjectRange &state, size_t index, const std::string &data, bool optional) {
                const bool matched = state.offer_response(ptr(data), data.size(), optional, index);
                const bool complete = matched && state.stage_complete(index);
                py::object result = py::none();
                if (complete && state.complete())
                    result = wire(state.assembled());
                return py::make_tuple(matched, complete, result);
            })
            .def("offer", [](hop::ObjectRange &state, const std::string &data, bool optional,
                             bool assembled) -> py::tuple {
                if (assembled && state.exact(ptr(data), data.size()))
                    return py::make_tuple(true, wire(data, hop::kHeaderBytes));
                const bool matched = state.offer_response(ptr(data), data.size(), optional);
                if (matched && state.complete())
                    return py::make_tuple(true, wire(state.data()));
                return py::make_tuple(matched, py::none());
            }, py::arg("data"), py::arg("optional") = false, py::arg("assembled") = false);
        m.def("encode_u16", [](uint16_t value) {
            Bytes encoded;
            hop::append_u16_le(encoded, value);
            return wire(encoded);
        });
        m.def("hop_u16", [](const std::string &data) {
            if (data.size() != 2)
                throw std::invalid_argument("invalid HOP u16");
            return hop::read_u16_le(ptr(data));
        });
        py::register_local_exception<linkerbot::hand::IdentityMismatchError>(m, "IdentityMismatch", PyExc_RuntimeError);
        py::register_local_exception<linkerbot::hand::UnsupportedOperationError>(m, "HOPUnsupported", PyExc_RuntimeError);
        py::class_<hop::IdentityReader>(m, "HOPIdentity")
            .def(py::init<std::string>())
            .def_property_readonly("product_code", &hop::IdentityReader::product_code)
            .def("stage", [](const hop::IdentityReader &reader) {
                const auto f = reader.request();
                return py::make_tuple(f.name, f.si, f.length, reader.last());
            })
            .def("offer", [](hop::IdentityReader &reader, const std::string &data) -> py::object {
                reader.offer(raw(data));
                if (!reader.done())
                    return py::none();
                return identity_fields(reader);
            });
#if __has_include(<linkerbot/hand/protocol/hop_discovery.hpp>)
        m.def("discover_hop", [](bool fd, bool brs, const std::optional<std::vector<uint32_t>> &directed_ids,
                                 const std::vector<uint32_t> &legacy_ids, const py::function &exchange,
                                 const py::function &emit) {
            hop::discover(fd, brs, directed_ids ? *directed_ids : hop::discovery_id_override(legacy_ids),
                [&](const auto &request, const auto &route, const auto &consume) {
                    // Python can retain the callback, but the discovery state it
                    // references is valid only during this exchange.
                    auto consumer = std::make_shared<hop::DiscoveryConsumer>(consume);
                    exchange(request.id, route.value, route.mask, py::bytes(
                        reinterpret_cast<const char *>(request.data.data()), request.dlc),
                        py::cpp_function([weak = std::weak_ptr{consumer}, fd](uint32_t id, const std::string &data) {
                            const auto active = weak.lock();
                            if (!active)
                                throw std::runtime_error("HOP discovery exchange has ended");
                            linkerbot::can::Message reply;
                            if (data.size() > reply.data.size())
                                throw std::invalid_argument("discovery response exceeds CAN frame size");
                            reply.id = id;
                            reply.is_fd = fd;
                            reply.dlc = static_cast<uint8_t>(data.size());
                            std::copy(data.begin(), data.end(), reply.data.begin());
                            return (*active)(reply);
                        }));
                },
                [&](hop::DiscoveryResult result) {
                    py::object model = result.model == linkerbot::hand::Model::kUnknown
                        ? py::none() : py::cast(linkerbot::hand::model_spelling(result.model));
                    py::object identity = py::none(), product = py::none();
                    if (result.identity) {
                        identity = identity_fields(*result.identity);
                        product = py::cast(result.identity->product_code());
                    }
                    emit(result.request_id, model, identity, product, result.problem_code, result.problem_message);
                });
        });
#endif
        m.def("hop_identity", [](size_t length, const std::vector<std::pair<size_t, std::string>> &fields) {
            return wire(hop::join_fields(length, fields));
        });
        m.def("hop_six_spans", [](size_t width, bool can_fd) { return py::tuple(py::cast(hop::six_spans(width, can_fd))); });
        m.def("hop_six_encode", [](const std::array<uint16_t, 6> &values, size_t width) {
            return wire(hop::encode_six(values, width));
        });
        m.def("hop_six_decode", [](const std::string &data, size_t width) {
            return numbers(hop::decode_six(raw(data), width));
        });
        m.def("encode_v25", [](const std::vector<double> &values) { return wire(v25::encode(values)); });
        m.def("decode_v25", [](const std::string &data) {
            auto values = v25::decode(raw(data));
            return numbers(Bytes(values.begin(), values.end()));
        });
        namespace o = linkerbot::hand::o30::protocol;
        m.attr("hop_indices") = py::make_tuple(o::kMiPosition, o::kMiSpeed, o::kMiAcceleration,
            o::kMiCurrent, o::kMiVoltage, o::kMiTemperature, v25::kMiMotionTime, o::kMiStallTime,
            o::kMiStallThreshold, o::kMiStallHoldCurrent, o::kMiFaultV004, o::kMiValidJointV004,
            o::kMiSensorInfo, o::kMiSensorCh1, o::kMiSensorCh2, o::kMiSensorCh3, o::kMiProductInfo);
        m.attr("v25_slots") = numbers(v25::kSlots);
        m.attr("v25_size") = v25::kWireSize;
        m.def("hop_collect", [](uint8_t mi, bool rts, uint8_t length, const std::vector<std::string> &ranges) {
            hop::ObjectRange range(mi, 0, length, rts);
            size_t next = 0;
            const auto &payload = range.collect(ranges, next);
            if (next != ranges.size())
                throw std::invalid_argument("unexpected trailing HOP object ranges");
            return wire(payload);
        });
        m.def("hop_six_collect", [](uint8_t mi, bool rts, bool can_fd, const std::vector<std::string> &ranges) {
            return numbers(hop::collect_six(mi, rts, can_fd, ranges));
        });
        m.def("v25_profile", [] {
            const auto fields = [](const auto &items) {
                py::dict out;
                for (const auto &[name, semantic] : items) {
                    const auto object = v25::object(semantic);
                    out[name] = py::make_tuple(object.mi, object.rts);
                }
                return out;
            };
            return py::make_tuple(fields(v25::kCommands), fields(v25::kTelemetry));
        });
        m.attr("hop_six_positions") = numbers(linkerbot::hand::o6::hop::kJointSlots);
        m.def("hop_six_profile", [] {
            py::dict writes, reads;
            for (const auto &item : hop::kSixReads)
                reads[item.name] = py::make_tuple(item.mi, item.configured);
            for (const auto &item : hop::kSixWrites)
                writes[item.name] = py::make_tuple(item.mi, item.configured);
            return py::make_tuple(writes, reads);
        });
        m.def("hop_six_width", &hop::six_width);
        m.def("a30_joint_names", [] {
            return py::make_tuple(linkerbot::hand::a30::kJointNames, linkerbot::hand::a30::kPhysicalJointNames);
        });
        m.def("a30_layout", [] {
            namespace a30 = linkerbot::hand::a30;
            py::dict commands, queries;
            for (const auto &item : a30::kCommands)
                commands[item.name] = py::make_tuple(item.object.mi, item.object.configured);
            for (const auto &item : a30::kTelemetry)
                queries[item.name] = py::make_tuple(item.object.mi, item.object.configured);
            return py::make_tuple(commands, queries, a30::kMapping, a30::kWireSize);
        });
        // Retain the pre-2.0.0a2 private entry point for installed clients.
        m.def("a30_segments", [](const Bytes &slots, const Bytes &values, bool can_fd) {
            const auto payload = hop::encode_v36(slots, values);
            const size_t width = linkerbot::hand::o6::hop::max_payload_bytes(can_fd);
            py::list result;
            for (size_t start = 0; start < payload.size(); start += width) {
                const auto count = std::min(width, payload.size() - start);
                result.append(py::make_tuple(start, py::bytes(
                    reinterpret_cast<const char *>(payload.data() + start), count)));
            }
            return result;
        });
        m.def("a30_slots", [](const std::vector<std::string> &names) {
            return numbers(linkerbot::hand::a30::installed_slots(names));
        });
        m.def("a30_check_mapping", [](const std::string &data) {
            try {
                linkerbot::hand::a30::check_mapping(raw(data));
            } catch (const linkerbot::hand::UnsupportedOperationError &error) {
                throw std::invalid_argument(error.what());
            }
        });
        m.def("encode_v36", [](const Bytes &slots, const Bytes &values) {
            return wire(hop::encode_v36(slots, values));
        });
        m.def("decode_v36", [](const std::string &data, const Bytes &slots) {
            return numbers(hop::decode_v36(raw(data), slots));
        });
        py::class_<hop::TactileLayout>(m, "HOPTactile")
            .def(py::init<const std::string &>())
            .def("fields", [](const hop::TactileLayout &layout) {
                py::tuple fields(layout.fields().size());
                size_t i = 0;
                for (const auto &field : layout.fields())
                    fields[i++] = py::make_tuple(field.semantic, field.encoding, field.count, field.offset, field.length);
                return fields;
            })
            .def("decode", [](const hop::TactileLayout &layout, const std::string &data) {
                auto fields = layout.decode(raw(data));
                py::tuple decoded(fields.size());
                for (size_t i = 0; i < fields.size(); ++i)
                    decoded[i] = tactile_values(fields[i]);
                return decoded;
            });
        const auto sensor_request = [](const hop::SensorRequest &r) {
            return py::make_tuple(r.name, r.finger, r.chunk, r.mi, r.si, r.length,
                                  r.write ? wire(Bytes{r.finger}) : py::bytes());
        };
        py::class_<hop::SensorDiscovery>(m, "HOPSensorDiscovery")
            .def(py::init<bool, bool>())
            .def("offer_repeated_type", [](hop::SensorDiscovery &reader, const std::string &data) {
                return reader.offer_repeated_type(ptr(data), data.size());
            })
            .def("stage", [sensor_request](const hop::SensorDiscovery &reader) {
                return py::make_tuple(sensor_request(reader.request()), reader.last(), reader.repeated_type());
            })
            .def("offer", [](hop::SensorDiscovery &reader, const std::string &data) -> py::object {
                reader.offer(raw(data));
                if (!reader.done())
                    return py::none();
                py::tuple sensors(reader.metadata().size());
                for (const auto &s : reader.metadata()) {
                    sensors[s.selected - 1] = py::make_tuple(s.selected, s.type, s.unit, s.data_range,
                        s.maximum_rows, s.maximum_columns, s.rows, s.columns, bool(s.flags & 1),
                        bool(s.flags & 0x100), s.descriptor, s.total_length);
                }
                return sensors;
            });
        py::class_<hop::SensorRound>(m, "HOPSensorRound")
            .def(py::init<const hop::SensorRound::Sensors &, bool>())
            .def("requests", [sensor_request](const hop::SensorRound &reader) {
                py::tuple requests(reader.requests().size());
                size_t i = 0;
                for (const auto &request : reader.requests())
                    requests[i++] = sensor_request(request);
                return requests;
            })
            .def("collect", [](const hop::SensorRound &reader, const std::vector<std::string> &ranges) {
                const auto payloads = [&] {
                    py::gil_scoped_release unlock;
                    return reader.collect(ranges);
                }();
                py::tuple result(payloads.size());
                for (size_t i = 0; i < payloads.size(); ++i)
                    result[i] = wire(payloads[i]);
                return result;
            })
            .def("offer", [](hop::SensorRound &reader, size_t index, const std::string &data) -> py::object {
                if (!reader.offer(index, raw(data)))
                    return py::none();
                py::tuple result(reader.payloads().size());
                size_t i = 0;
                for (const auto &payload : reader.payloads())
                    result[i++] = wire(payload);
                return result;
            });
        m.def("sensor_chunks", [](size_t length, size_t limit) {
            auto chunks = hop::sensor_chunks(length, limit);
            py::tuple results(chunks.size());
            for (size_t i = 0; i < chunks.size(); ++i)
                results[i] = numbers(chunks[i]);
            return results;
        });
    }
} // namespace

void bind_hand_fd(py::module_ &parent) {
    auto m = parent.def_submodule("hand_fd");
    bind_l30(m);
    bind_hop(m);
}
