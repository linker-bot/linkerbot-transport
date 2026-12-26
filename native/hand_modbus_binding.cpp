#include <pybind11/pybind11.h>
#include <pybind11/stl.h>
#include <linkerbot/hand/protocol/modbus_discovery.hpp>

namespace py = pybind11;
namespace mb = linkerbot::hand::modbus;

void bind_hand_modbus(py::module_ &parent) {
    auto m = parent.def_submodule("hand_modbus");
    m.def("profile", [](const std::string &model) {
        const auto &p = mb::profile(model);
        return py::make_tuple(
            p.joints.count, py::tuple(py::cast(p.joints.offsets)), p.writes, p.reads,
            py::make_tuple(p.identity, p.identity_count),
            py::make_tuple(p.selector, p.matrix, p.max_cells, p.size, p.cell_max,
                           p.selector_function, p.variable));
    });
    // The full SDK registers the hand identity exception once, in hand_fd.
    if (py::hasattr(parent, "hand_fd"))
        m.attr("IdentityMismatch") = parent.attr("hand_fd").attr("IdentityMismatch");
    else
        py::register_local_exception<linkerbot::hand::IdentityMismatchError>(m, "IdentityMismatch", PyExc_RuntimeError);
    auto project_identity = [](const mb::RegisterIdentity &value) {
        using Side = linkerbot::hand::IdentitySide;
        const auto version = [](const mb::Revision &revision) -> py::object {
            if (revision.raw.empty())
                return py::none();
            py::tuple fields(2 + revision.components.size());
            fields[0] = py::bytes(revision.raw);
            fields[1] = revision.text;
            for (size_t i = 0; i < revision.components.size(); ++i)
                fields[2 + i] = revision.components[i];
            return fields;
        };
        py::dict info;
        info["raw_identity"] = py::bytes(value.raw);
        info["reported_side"] = value.side ? py::cast(*value.side == Side::kLeft ? "left" : "right") : py::none();
        info["serial_number"] = value.serial;
        info["product_code"] = value.product;
        info["sensor_variant"] = value.sensor;
        info["identification_method"] = value.method;
        info["pcb_version"] = version(value.pcb);
        info["firmware_version"] = version(value.firmware);
        info["mechanical_version"] = version(value.mechanical);
        if (value.dof) {
            info["degrees_of_freedom"] = value.dof;
            info["hand_version"] = version(value.hand);
            info["serial_number_parts"] = py::tuple(py::cast(value.serial_parts));
        }
        py::tuple fingerprint(value.fingerprint.size());
        for (size_t i = 0; i < fingerprint.size(); ++i)
            fingerprint[i] = py::tuple(py::cast(value.fingerprint[i]));
        return py::make_tuple(info, fingerprint);
    };
    m.def("identity", [project_identity](const std::string &model, const mb::Words &registers,
                                        const std::optional<std::string> &side) -> py::object {
        using Side = linkerbot::hand::IdentitySide;
        std::optional<Side> configured;
        if (side) {
            if (*side != "left" && *side != "right")
                throw std::invalid_argument("invalid Modbus hand side");
            configured = *side == "left" ? Side::kLeft : Side::kRight;
        }
        const auto decoded = mb::decode_identity(model, registers, configured);
        return decoded ? py::object(project_identity(*decoded)) : py::none();
    });
    m.def("discover", [project_identity](const std::vector<uint8_t> &units, const py::function &read,
                                         const py::function &keep_going, const py::function &emit) {
        mb::discover(units,
            [&](auto unit, const auto &request) -> std::optional<mb::Words> {
                const auto reply = read(unit, request.address, request.count);
                if (reply.is_none())
                    return std::nullopt;
                return reply.template cast<mb::Words>();
            },
            [&] { return keep_going().cast<bool>(); },
            [&](auto unit, const auto &matches) {
                py::list identities;
                for (const auto &match : matches)
                    identities.append(py::make_tuple(linkerbot::hand::model_spelling(match.model),
                                                     project_identity(match.identity)));
                emit(unit, identities);
            });
    });
    m.def("encode", [](size_t count, const std::vector<size_t> &offsets, const mb::Words &values) {
        return py::tuple(py::cast(mb::RegisterLayout{count, offsets}.encode(values)));
    });
    m.def("decode", [](size_t count, const std::vector<size_t> &offsets, const mb::Words &words) {
        return py::tuple(py::cast(mb::RegisterLayout{count, offsets}.decode(words)));
    });
    auto fields = [](const mb::RegisterRequest &r) {
        return py::make_tuple(r.function, r.address, r.count, py::tuple(py::cast(r.values)));
    };
    m.def("identity_request", [fields](const std::string &model) {
        return fields(mb::identity_request(mb::profile(model)));
    });
    m.def("identity_probes", [] {
        std::vector<std::tuple<uint16_t, uint16_t, std::string_view>> probes;
        for (const auto &[model, request] : mb::identity_probes())
            probes.emplace_back(request.address, request.count, linkerbot::hand::model_spelling(model));
        return probes;
    });
    m.def("command_request", [fields](const std::string &model, const std::string &name, const mb::Words &values) {
        return fields(mb::command_request(mb::profile(model), name, values));
    });
    m.def("clear_faults_request", [fields](const std::string &model) {
        return fields(mb::clear_faults_request(mb::profile(model)));
    });
    m.def("read_request", [fields](const std::string &model, const std::string &name) {
        return fields(mb::read_request(mb::profile(model), name));
    });
    m.def("decode_read", [](const std::string &model, const std::string &name, const mb::Words &words) {
        return py::tuple(py::cast(mb::decode_read(mb::profile(model), name, words)));
    });
    py::class_<mb::MatrixRound>(m, "MatrixRound")
        .def(py::init([](uint16_t selector, uint16_t matrix, uint16_t max_cells,
                         std::optional<uint16_t> size_address, uint16_t cell_max, uint8_t selector_function,
                         bool variable, std::optional<mb::Shape> size) {
            mb::RegisterProfile profile{};
            profile.selector = selector;
            profile.matrix = matrix;
            profile.max_cells = max_cells;
            profile.size = size_address;
            profile.cell_max = cell_max;
            profile.selector_function = selector_function;
            profile.variable = variable;
            return mb::MatrixRound(std::move(profile), size);
        }))
        .def("max_exchanges", &mb::MatrixRound::max_exchanges)
        .def("stage", [fields](const mb::MatrixRound &round) {
            if (round.done())
                throw std::invalid_argument("matrix round already complete");
            const auto sensor = round.sensor();
            const auto &plan = round.requests();
            py::list requests;
            for (size_t i = 0; i < plan.size(); ++i) {
                py::tuple key;
                if (round.chunk())
                    key = py::make_tuple("matrix-data", sensor, round.offset());
                else if (!i)
                    key = py::make_tuple("matrix-select", sensor);
                else if (i + 1 < plan.size())
                    key = py::make_tuple("matrix-size", sensor);
                else
                    key = py::make_tuple(round.variable() ? "matrix-metadata" : "matrix", sensor);
                requests.append(py::make_tuple(key, fields(plan[i])));
            }
            return py::make_tuple(requests, round.last_chunk() && sensor < 5, round.last_chunk() && sensor == 5);
        })
        .def("offer", [](mb::MatrixRound &round, const mb::Words &words) -> py::object {
            round.offer(words);
            if (!round.done())
                return py::none();
            py::tuple result(5);
            for (size_t i = 0; i < result.size(); ++i) {
                const auto &matrix = round.matrices()[i];
                py::tuple rows(matrix.size());
                for (size_t r = 0; r < matrix.size(); ++r)
                    rows[r] = py::tuple(py::cast(matrix[r]));
                result[i] = std::move(rows);
            }
            return result;
        });
    m.def("matrix_plan", [fields](const std::string &model, uint16_t sensor, std::optional<mb::Shape> size) {
        py::list requests;
        for (const auto &r : mb::matrix_plan(model, sensor, size))
            requests.append(fields(r));
        return requests;
    });
    m.def("matrix_chunk", [fields](const std::string &model, mb::Shape shape, unsigned offset) {
        return fields(mb::matrix_chunk(model, shape, offset));
    });
    m.def("geometry", &mb::geometry);
    m.def("matrix_rows", [](const mb::Words &words, size_t offset, mb::Shape size, uint16_t max) {
        auto rows = mb::matrix_rows(words, offset, size, max);
        py::tuple out(rows.size());
        for (size_t i = 0; i < rows.size(); ++i)
            out[i] = py::tuple(py::cast(rows[i]));
        return out;
    });
    m.def("register_bytes", [](const mb::Words &words, bool little) {
        return py::bytes(mb::register_bytes(words, little));
    });
}
