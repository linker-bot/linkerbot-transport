#include "raw.hpp"
#include <linkerbot/transport/transaction_cycle.hpp>
#ifdef LINKERBOT_HAS_HAND_CPP
#include <linkerbot/hand/runtime/command_queue.hpp>
#include <linkerbot/hand/hand_cycle.hpp>
#endif
#include <pybind11/stl.h>
#include <type_traits>

namespace py = pybind11;
namespace tr = linkerbot::transport;

namespace {
    using namespace tr::cycle;
#ifdef LINKERBOT_HAS_HAND_CPP
    namespace hc = linkerbot::hand::cycle;
    using hc::HandCycle;
    using hc::FrameCounter;
    using hc::Matrix;
    using hc::Hop;
#endif
    using Frame = std::tuple<uint32_t, bool, std::string, uint8_t>;
    double seconds(Time t) {
        return std::chrono::duration<double>(t.time_since_epoch()).count();
    }

#ifdef LINKERBOT_HAS_HAND_CPP
    // Keep the existing stage representation for third-party transports.
    // The SDK owns all CAN identifiers, masks, selector and counter rules.
    py::object response_match(py::tuple key, py::object identity, py::object request) {
        namespace hc = linkerbot::hand::cycle;
        if (key.empty() || !py::isinstance<py::str>(key[0]))
            return py::none();
        const auto kind = key[0].cast<std::string>();
        if (kind == "hop") {
            if (!py::isinstance<py::tuple>(identity))
                return py::none();
            const auto tag = identity.cast<py::tuple>();
            const auto is = [&](size_t i, const char *value) {
                return i < tag.size() && py::isinstance<py::str>(tag[i]) && tag[i].cast<std::string>() == value;
            };
            const bool force = is(0, "read") && is(1, "force");
            const bool selector = force && is(2, "select_data");
            if (!(is(0, "hop_vector") || (tag.size() == 2 && (is(0, "command") || is(0, "read"))) ||
                  is(0, "hop_save") || selector || (force && is(2, "data"))))
                return py::none();
            auto h = hc::hop_reply(key[1].cast<uint32_t>(), request.attr("data").cast<std::string>(), selector);
            if (selector)
                return py::make_tuple(h.id, h.control, h.start, h.length, py::bytes(h.echo));
            return py::make_tuple(h.id, h.control, h.start, h.length);
        }
        py::list matches;
        const auto append = [&](const Match &match) {
            const auto &[id, ext, mask, data] = match;
            matches.append(py::make_tuple(id, ext, py::bytes(mask), py::bytes(data)));
        };
        if (kind == "l30_tactile" || kind == "l30_write" || kind == "l30_z") {
            const auto id = request.attr("arbitration_id").cast<uint32_t>();
            if (kind == "l30_tactile" || (kind == "l30_z" && hc::torque_tactile(id)))
                return py::make_tuple(id, kind == "l30_z", "l30_tactile");
            if (kind == "l30_write")
                return py::make_tuple(id, py::none(), "l30_ack");
            if (py::isinstance<py::tuple>(identity)) {
                const auto tag = identity.cast<py::tuple>();
                if (tag.size() == 2 && py::isinstance<py::str>(tag[0]) && tag[0].cast<std::string>() == "operation") {
                    const auto payload = request.attr("data").cast<std::string>();
                    if (payload.size() < 3)
                        throw std::invalid_argument("short L30 torque write");
                    return py::make_tuple(id, static_cast<uint8_t>(payload[1]), "l30_ack");
                }
            }
        }
        if (kind == "l30_read" || kind == "l30_z") {
            const auto id = request.attr("arbitration_id").cast<uint32_t>();
            const auto replies = kind == "l30_z"
                ? hc::torque_reply(id, request.attr("data").cast<std::string>())
                : hc::l30_reply(id, key[1].cast<uint8_t>());
            for (const auto &reply : replies)
                append(reply);
            return matches;
        }
        const bool tactile = kind == "tactile" || kind == "l20_tactile";
        if (key.size() < 3 || (!tactile && kind != "opcode" && kind != "classic_object" && kind != "l20lite_stall"))
            return py::none();
        const auto id = key[1].attr("arbitration_id").cast<uint32_t>();
        const auto ext = key[1].attr("is_extended_id").cast<bool>();
        if (tactile) {
            auto m = hc::tactile_reply(id, ext, key[2].cast<uint8_t>(), request.attr("data").cast<std::string>(),
                                       kind == "l20_tactile" ? key[3].cast<std::optional<bool>>() : std::nullopt);
            return py::make_tuple(m.id, m.extended, m.opcode, m.rows, m.columns, m.resultant);
        }
        if (kind == "classic_object") {
            for (auto opcode : key[2])
                append(hc::opcode_reply(id, ext, py::cast<uint8_t>(opcode)));
        } else {
            append(hc::opcode_reply(id, ext, key[2].cast<uint8_t>()));
        }
        return matches;
    }

    struct Command {
        uint64_t number;
        std::string family;
        bool forced;
        py::object handle;
        uint64_t sequence() const { return number; }
    };
    using Queue = linkerbot::hand::runtime::CommandQueue<std::string, Command>;

    // Only the caller that owns the ingress lock and GIL may touch handles.
    // The bus worker never calls into Python.
    bool can_replace(const Queue &q, const std::string &family) {
        auto it = q.latest.find(family);
        if (it == q.latest.end())
            return false;
        for (const auto &job : q.fifo) {
            if (job.number >= it->second.number)
                break;
            if (job.family == "torque_target" || (family == "angle_target" && job.forced))
                return false;
        }
        return true;
    }

    void bind_commands(py::module_ &m) {
        py::class_<Queue>(m, "HandCommandQueue")
            .def(py::init<>())
            .def("__len__", &Queue::size)
            .def_property_readonly("depth", [](const Queue &q) { return q.fifo.size(); })
            .def("push", [](Queue &q, uint64_t seq, const std::string &key, bool latest,
                            bool forced, py::object handle) {
                auto old = q.push(key, latest, {seq, key, forced, std::move(handle)});
                return old ? std::move(old->handle) : py::object(py::none());
            })
            .def("pop", [](Queue &q) {
                return q.size() ? q.pop().handle : py::object(py::none());
            })
            .def("can_replace", &can_replace)
            .def("take", [](Queue &q, const std::string &family) -> py::object {
                if (!can_replace(q, family))
                    return py::none();
                return std::move(q.latest.extract(family).mapped().handle);
            })
            .def("restore", [](Queue &q, const std::string &key, uint64_t seq, py::object handle) {
                auto [it, added] = q.latest.try_emplace(key, Command{seq, key, false, std::move(handle)});
                if (!added && it->second.number <= seq)
                    throw std::runtime_error("latest command sequence moved backwards");
                return added;
            })
            .def("drain", [](Queue &q) {
                py::list items;
                while (q.size())
                    items.append(q.pop().handle);
                return items;
            })
            .def("count", [](const Queue &q, const std::string &family) {
                return q.latest.count(family) + std::count_if(q.fifo.begin(), q.fifo.end(),
                    [&](const Command &c) { return c.family == family; });
            });
    }

#endif
    Plan parse(py::iterable stages, const py::object &encode, bool ranges) {
        Plan plan;
        for (auto item : stages) {
            auto args = py::tuple(py::reinterpret_borrow<py::object>(item));
            if (args.size() < 4 || args.size() > 9)
                throw std::invalid_argument("invalid cycle stage");
            auto &s = plan.emplace_back();
            for (auto msg : args[0]) {
                auto [id, ext, payload, flags] =
                    encode.is_none() ? msg.cast<Frame>() : encode(msg).cast<Frame>();
                s.batch.frames.push_back(native_can::make_frame(id, ext, payload, flags));
            }
            s.batch.gap =
                std::chrono::ceil<std::chrono::microseconds>(duration(args[1].cast<double>()));
            s.timeout = duration(args[2].cast<double>());
            s.guard = duration(args.size() >= 5 ? args[4].cast<double>() : .010);
            s.yield_after = args.size() >= 7 && args[6].cast<bool>();
            if (args.size() >= 6 && !args[5].is_none()) {
                hc::stamp_counter(s, args[5].cast<std::shared_ptr<FrameCounter>>());
            }
            if (args.size() == 9)
                s.initial_delay = duration(args[8].cast<double>());
            const bool explicit_range = args.size() >= 8 && !args[7].is_none();
            if (py::isinstance<py::tuple>(args[3])) {
                const auto spec = args[3].cast<py::tuple>();
                if (spec.size() == 3 && py::isinstance<py::str>(spec[2]) && spec[2].cast<std::string>() == "l30_ack") {
                    if (explicit_range)
                        throw std::invalid_argument("range delivery requires a HOP stage");
                    hc::match_l30_ack(s, spec[0].cast<uint32_t>(), spec[1].cast<std::optional<uint8_t>>());
                } else if (spec.size() == 3 && py::isinstance<py::str>(spec[2]) &&
                           spec[2].cast<std::string>() == "l30_tactile") {
                    if (explicit_range)
                        throw std::invalid_argument("range delivery requires a HOP stage");
                    hc::match_l30_tactile(s, spec[0].cast<uint32_t>(), spec[1].cast<bool>());
                } else if (spec.size() == 6) {
                    const auto [id, ext, op, rows, cols, trailer] =
                        spec.cast<std::tuple<uint32_t, bool, uint8_t, uint8_t, uint8_t,
                                             std::optional<bool>>>();
                    if (explicit_range)
                        throw std::invalid_argument("range delivery requires a HOP stage");
                    hc::match_matrix(s, Matrix{id, ext, op, rows, cols, trailer});
                } else {
                    if (spec.size() != 4 && spec.size() != 5)
                        throw std::invalid_argument("invalid HOP match");
                    const auto start = spec[2].cast<uint8_t>(), len = spec[3].cast<uint8_t>();
                    auto echo = spec.size() == 5 ? spec[4].cast<std::string>() : std::string{};
                    const bool deliver = explicit_range ? args[7].cast<bool>() : ranges && args.size() >= 7;
                    hc::match_hop(s, Hop{spec[0].cast<uint32_t>(), spec[1].cast<uint8_t>(), start, len,
                                         std::move(echo), deliver});
                }
            } else {
                if (explicit_range)
                    throw std::invalid_argument("range delivery requires a HOP stage");
                s.matches = args[3].cast<std::vector<Match>>();
            }
        }
        return plan;
    }
    py::object take(HandCycle &worker, const py::object &decode, const py::object &range_type,
                    double offset) {
        auto event = worker.take();
        if (!event)
            return py::none();
        auto &e = *event;
        auto sent = seconds(e.dispatched) + offset, done = seconds(e.completed) + offset;
        if (e.decoded)
            return py::make_tuple(e.key, e.token, e.status, e.sent, sent, done, py::list(),
                                  py::make_tuple(py::bytes(e.decoded->raw), e.decoded->feedback,
                                                 e.decoded->received));
        py::list groups;
        for (const auto &[id, bytes] : e.ranges) {
            if (range_type.is_none()) {
                groups.append(py::make_tuple(id, py::bytes(bytes)));
            } else {
                py::list group;
                group.append(range_type(id, py::bytes(bytes)));
                groups.append(group);
            }
        }
        for (auto &group : e.replies) {
            py::list packets;
            for (auto &msg : group)
                packets.append(native_can::routed_packet(msg, decode));
            groups.append(packets);
        }
        if (e.expanded)
            return py::make_tuple(e.key, e.token, e.status, e.sent, sent, done, groups, py::none(), true);
        return py::make_tuple(e.key, e.token, e.status, e.sent, sent, done, groups);
    }
} // namespace

#ifdef LINKERBOT_HAS_HAND_CLASSIC
void bind_hand_classic(py::module_ &parent);
#endif

void bind_hand_cycle(py::module_ &m) {
#ifdef LINKERBOT_HAS_HAND_CPP
    bind_commands(m);
    m.def("hand_response_match", &response_match);
    // A wheel can be built against a separately pinned Hand C++ checkout.
    // Only the new sensor poll signature omits the batch policy argument.
    m.attr("hand_hop_tactile_pages") = py::bool_(
        std::is_invocable_v<decltype(&HandCycle::set_hop_sensor_poll), HandCycle &,
                            std::optional<double>, uint32_t, bool, bool, bool, double, double>);
#endif
    m.attr("_hop_ranges") = true;
#ifdef LINKERBOT_HAS_HAND_CLASSIC
    bind_hand_classic(m);
    auto classic = m.attr("hand_classic").cast<py::module_>();
    py::class_<Matrix>(classic, "Matrix")
        .def(py::init([](uint8_t opcode, uint8_t rows, uint8_t columns, std::optional<bool> resultant) {
            if (!rows || rows > 16 || !columns || columns > 6)
                throw std::invalid_argument("invalid tactile shape");
            return Matrix{0, false, opcode, rows, columns, resultant};
        }), py::arg("opcode"), py::arg("rows"), py::arg("columns"), py::arg("resultant") = py::none())
        .def("offer", [](Matrix &matrix, const std::string &data) -> std::optional<bool> {
            auto result = matrix.accept(native_can::make_frame(0, false, data, 0));
            if (result == Progress::unrelated)
                return std::nullopt;
            if (result == Progress::invalid)
                throw std::invalid_argument("malformed or conflicting tactile row or resultant");
            return matrix.count == matrix.rows + matrix.resultant.value_or(false);
        })
        .def("raw", [](const Matrix &matrix) {
            if (matrix.count != matrix.rows + matrix.resultant.value_or(false))
                throw std::invalid_argument("incomplete tactile matrix");
            std::string data;
            data.reserve(matrix.rows * matrix.columns + 2);
            for (int i = 0; i < matrix.count; ++i)
                data.append(*matrix.received[i]);
            return py::bytes(data);
        })
        .def("rows", [](const Matrix &matrix) {
            if (matrix.count != matrix.rows + matrix.resultant.value_or(false))
                throw std::invalid_argument("incomplete tactile matrix");
            py::tuple result(matrix.rows);
            for (size_t i = 0; i < matrix.rows; ++i)
                result[i] = py::bytes(*matrix.received[i]);
            return result;
        });
#endif
    using Unlock = py::call_guard<py::gil_scoped_release>;
    py::class_<FrameCounter, std::shared_ptr<FrameCounter>>(m, "FrameCounter")
        .def(py::init<unsigned>())
        .def("__next__", &FrameCounter::next);
    py::class_<HandCycle>(m, "HandCycle", py::release_gil_before_calling_cpp_dtor())
        .def(
            py::init<std::shared_ptr<tr::DeviceSession>, std::shared_ptr<tr::RouteInbox>, double>())
        .def("set_poll", [](HandCycle &worker, const std::string &key, double period,
                            py::iterable stages, bool angle, const py::object &encode, bool ranges) {
            worker.set_poll(key, period, parse(stages, encode, ranges), angle);
        }, py::arg("key"), py::arg("period"), py::arg("stages"), py::arg("angle"),
           py::arg("encode") = py::none(), py::arg("ranges") = false)
        .def("query", [](HandCycle &worker, const std::string &key, py::iterable stages,
                         const py::object &encode, bool ranges) {
            worker.query(key, parse(stages, encode, ranges));
        })
        .def("reserve_command", &HandCycle::reserve_command)
        .def("reset_poll_failures", &HandCycle::reset_poll_failures)
        .def("wait_polls", &HandCycle::wait_polls, Unlock())
        .def("command", [](HandCycle &worker, uint64_t token, py::iterable stages,
                           bool angle, uint64_t replace_token, const py::object &encode, bool ranges) {
            return worker.command(token, parse(stages, encode, ranges), angle, replace_token);
        }, py::arg("token"), py::arg("stages"), py::arg("angle"), py::arg("replace_token"),
           py::arg("encode") = py::none(), py::arg("ranges") = false)
#ifdef LINKERBOT_HAS_HAND_CPP
        .def("set_l6_poll", &HandCycle::set_l6_poll)
        .def("set_l20_probe_poll", &HandCycle::set_l20_probe_poll)
        .def("set_hop_sensor_poll", &HandCycle::set_hop_sensor_poll)
        .def("l6_command", &HandCycle::l6_command)
#endif
        .def("discard_pending", &HandCycle::discard_pending)
        .def("pause", &HandCycle::pause, Unlock())
        .def("yield_once", &HandCycle::yield_once, Unlock())
        .def("resume", &HandCycle::resume, Unlock())
        .def("take", &take, py::arg("decode") = py::none(), py::arg("range_type") = py::none(),
             py::arg("offset") = 0.)
        .def("take_receipt", [](HandCycle &worker, double offset) -> py::object {
            while (auto e = worker.take()) {
                if (e->key.empty() && e->token)
                    return py::make_tuple(e->token, e->status, e->sent, seconds(e->completed) + offset);
            }
            return py::none();
        })
        .def("wait", &HandCycle::wait, Unlock())
        .def("wake", &HandCycle::wake)
        .def("stop", &HandCycle::stop, Unlock());
}
