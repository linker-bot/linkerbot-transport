#include <linkerbot/modbus/dispatcher.hpp>
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstring>
#include <mutex>
#include <optional>
#include <thread>
#include <utility>

namespace py = pybind11;
namespace mb = linkerbot::modbus;
namespace ser = linkerbot::serial;
using linkerbot::transport::Clock;
using linkerbot::transport::Deadline;
using namespace std::chrono_literals;

namespace {
    ser::Config line_config(std::string port, uint32_t baud, const std::string &parity, int stopbits) {
        ser::Config config;
        config.port = std::move(port);
        config.baud_rate = baud;
        config.parity = parity == "N"   ? ser::Parity::kNone
                        : parity == "E" ? ser::Parity::kEven
                                        : ser::Parity::kOdd;
        config.stop_bits = stopbits == 1 ? ser::StopBits::kOne : ser::StopBits::kTwo;
        return config;
    }

    Deadline after(double seconds) {
        const auto now = Clock::now();
        if (!std::isfinite(seconds) || seconds < 0)
            throw std::invalid_argument("invalid serial timeout");
        if (seconds >= std::chrono::duration<double>(Deadline::max() - now).count())
            return Deadline::max();
        return now +
               std::chrono::duration_cast<Clock::duration>(std::chrono::duration<double>(seconds));
    }

    // ByteStream permits short transfers. Keep prefetched bytes for the public
    // SerialPort.in_waiting/read interface; close interrupts an in-flight read.
    class SerialPort {
        std::unique_ptr<ser::ByteStream> stream_;
        double read_timeout_, write_timeout_;
        std::timed_mutex rx_, tx_;
        std::string staged_;

        std::string read_chunk(size_t count, Deadline until) {
            std::string data(std::min(count, size_t{4096}), '\0');
            data.resize(
                stream_->read_some(reinterpret_cast<uint8_t *>(data.data()), data.size(), until));
            return data;
        }

      public:
        SerialPort(ser::Config config, double read_timeout, double write_timeout)
            : stream_(ser::open_serial(config)), read_timeout_(read_timeout),
              write_timeout_(write_timeout) {}

        size_t waiting() {
            // A concurrent reader owns the next bytes, not this probe.
            std::unique_lock lock(rx_, std::try_to_lock);
            if (!lock.owns_lock())
                return 0;
            if (staged_.empty())
                staged_ = read_chunk(4096, Clock::now() + 1ms);
            return staged_.size();
        }

        std::string read(size_t count, Deadline until) {
            if (staged_.empty())
                return read_chunk(count, until);
            auto data = staged_.substr(0, count);
            staged_.erase(0, data.size());
            return data;
        }

        py::bytes read_bytes(size_t count) {
            std::string data;
            {
                py::gil_scoped_release release;
                const auto until = after(read_timeout_);
                std::unique_lock lock(rx_, std::defer_lock);
                const bool acquired = lock.try_lock_until(until);
                while (acquired && data.size() < count) {
                    auto chunk = read(count - data.size(), until);
                    if (chunk.empty())
                        break;
                    data += chunk;
                }
            }
            return py::bytes(data);
        }

        size_t write(const std::string &data) {
            const auto until = after(write_timeout_);
            std::unique_lock lock(tx_, std::defer_lock);
            if (!lock.try_lock_until(until) || Clock::now() >= until)
                throw ser::TimeoutError("serial write timed out waiting for another writer");
            size_t written = 0;
            while (written < data.size()) {
                const auto n =
                    stream_->write_some(reinterpret_cast<const uint8_t *>(data.data()) + written,
                                        data.size() - written, until);
                if (!n)
                    throw ser::TimeoutError("serial write timed out");
                written += n;
            }
            return written;
        }

        void reset() {
            std::lock_guard lock(rx_);
            staged_.clear();
            // Do not allow continuous traffic to pin the admission lock.
            const auto until = Clock::now() + 10ms;
            while (!read_chunk(4096, Clock::now() + 1ms).empty())
                if (Clock::now() >= until)
                    throw ser::TimeoutError("serial input did not become idle");
        }

        ser::ByteStream &stream() {
            return *stream_;
        }
        void close() {
            stream_->close();
            std::lock_guard lock(rx_);
            staged_.clear();
        }
    };

    mb::Request as_request(const py::object &request) {
        return {request.attr("slave_id").cast<uint8_t>(), request.attr("function").cast<uint8_t>(),
                request.attr("address").cast<uint16_t>(), request.attr("count").cast<uint16_t>(),
                request.attr("values").cast<std::vector<uint16_t>>()};
    }

    uint16_t crc(const std::string &s) {
        return mb::crc16(reinterpret_cast<const uint8_t *>(s.data()), s.size());
    }

    py::object as_response(const std::optional<mb::RtuReply> &reply) {
        if (!reply)
            return py::none();
        return py::make_tuple(py::bytes(reply->frame), py::tuple(py::cast(reply->registers)),
                              reply->exception);
    }

    // Explicit serial_factory injection (emulators, custom adapters). The
    // built-in SerialPort is passed straight to C++ without a Python read loop.
    class InjectedPort final : public ser::ByteStream {
        py::object port_;
        std::atomic<bool> cancelled_{false};

      public:
        explicit InjectedPort(py::object port) : port_(std::move(port)) {}

        size_t read_some(uint8_t *dst, size_t capacity, Deadline until,
                         ser::CancellationToken token) override {
            while (Clock::now() < until) {
                token.throw_if_cancelled();
                if (cancelled_)
                    throw ser::ClosedError("RTU connection stopped");
                {
                    py::gil_scoped_acquire acquire;
                    const auto n = std::min(capacity, port_.attr("in_waiting").cast<size_t>());
                    if (n) {
                        const auto data = port_.attr("read")(n).cast<std::string>();
                        if (data.size() > n)
                            throw ser::IOError("serial backend exceeded read capacity");
                        if (!data.empty()) {
                            std::memcpy(dst, data.data(), data.size());
                            return data.size();
                        }
                    }
                }
                std::this_thread::sleep_until(std::min(until, Clock::now() + 1ms));
            }
            return 0;
        }

        size_t write_some(const uint8_t *src, size_t count, Deadline until,
                          ser::CancellationToken token) override {
            auto check_admission = [&] {
                token.throw_if_cancelled();
                if (cancelled_)
                    throw ser::ClosedError("RTU connection stopped");
                if (Clock::now() >= until)
                    throw mb::AdmissionTimeout("RTU transaction expired before transmission");
            };
            py::gil_scoped_acquire acquire;
            check_admission();
            port_.attr("reset_input_buffer")();
            const auto data = py::bytes(reinterpret_cast<const char *>(src), count);
            py::object write = port_.attr("write");
            // Both the GIL and adapter callbacks can consume the remaining
            // budget. Only report admission timeout before attempting I/O.
            check_admission();
            auto written = write(data).cast<size_t>();
            if (written != count)
                throw ser::IOError("short serial write: " + std::to_string(written) + " of " +
                                   std::to_string(count) + " bytes");
            return written;
        }

        void drain_output_until(Deadline, ser::CancellationToken) override {}
        void cancel() noexcept override {
            cancelled_ = true;
        }
        void close() override {
            cancel(); // The caller owns the injected port and retries failed close().
        }
    };

    class Dispatcher {
        std::shared_ptr<mb::RtuSchedule> schedule_;
        std::shared_ptr<SerialPort> native_;
        std::unique_ptr<InjectedPort> injected_;
        mb::RtuDispatcher bus_;
        // Only the GIL touches these references. Never hold a Python object
        // inside the native I/O state machine, including on cancellation.
        py::dict requests_;
        uint64_t sequence_ = 0;

      public:
        Dispatcher(py::object port, std::shared_ptr<mb::RtuSchedule> schedule,
                   double write_timeout, double acquire_timeout)
            : schedule_(std::move(schedule)),
              native_(py::isinstance<SerialPort>(port) ? port.cast<std::shared_ptr<SerialPort>>()
                                                       : nullptr),
              injected_(native_ ? nullptr : std::make_unique<InjectedPort>(std::move(port))),
              bus_(native_ ? native_->stream() : *injected_, *schedule_, write_timeout,
                   acquire_timeout) {}

        void send(const py::object &request, std::optional<double> deadline_s) {
            auto deadline = Deadline::max();
            if (deadline_s) {
                if (!std::isfinite(*deadline_s))
                    throw std::invalid_argument("invalid RTU deadline");
                const auto stamp = std::chrono::duration<double>(*deadline_s);
                if (stamp <= Clock::now().time_since_epoch())
                    throw mb::AdmissionTimeout("RTU transaction expired before transmission");
                if (stamp < Deadline::max().time_since_epoch())
                    deadline = Deadline(std::chrono::floor<Clock::duration>(stamp));
            }
            const auto spec = as_request(request);
            const auto timeout = request.attr("response_timeout_s").cast<double>();
            const auto id = ++sequence_;
            requests_[py::int_(id)] = request;
            try {
                py::gil_scoped_release release;
                bus_.send(spec, timeout, id, deadline);
            } catch (...) {
                requests_.attr("pop")(id, py::none());
                throw;
            }
        }

        void serve(const py::function &publish) {
            py::gil_scoped_release release;
            bus_.serve([&](uint64_t id, const std::optional<mb::RtuReply> &reply) {
                py::gil_scoped_acquire acquire;
                auto request = requests_.attr("pop")(id, py::none());
                if (!request.is_none())
                    publish(request, as_response(reply));
            });
        }

        void stop() {
            {
                py::gil_scoped_release release;
                bus_.stop();
            }
            requests_.clear();
        }
    };
} // namespace

void bind_serial(py::module_ &m) {
    auto errors = py::module_::import("linkerbot_transport.errors");
    py::register_exception<ser::IOError>(m, "SerialError", errors.attr("TransportError").ptr());
    py::register_exception<ser::ClosedError>(m, "SerialClosedError",
                                             errors.attr("ClosedError").ptr());
    py::register_exception<ser::TimeoutError>(m, "SerialTimeoutError",
                                              errors.attr("TimeoutError").ptr());
    py::class_<SerialPort, std::shared_ptr<SerialPort>>(m, "SerialPort")
        .def(py::init([](std::string port, uint32_t baud, const std::string &parity, int stopbits,
                         double read_timeout, double write_timeout, std::optional<bool> tx_high) {
            auto config = line_config(std::move(port), baud, parity, stopbits);
            if (tx_high) {
                config.rs485 = ser::Rs485Mode::kKernel;
                config.rts_high_during_send = *tx_high;
            }
            py::gil_scoped_release release;
            return std::make_shared<SerialPort>(config, read_timeout, write_timeout);
        }))
        .def_property_readonly("in_waiting",
                               [](SerialPort &port) {
                                   py::gil_scoped_release release;
                                   return port.waiting();
                               })
        .def("read", &SerialPort::read_bytes, py::arg("size") = 1)
        .def("write", &SerialPort::write, py::call_guard<py::gil_scoped_release>())
        .def("reset_input_buffer", &SerialPort::reset, py::call_guard<py::gil_scoped_release>())
        .def("close", &SerialPort::close, py::call_guard<py::gil_scoped_release>());
    m.def("modbus_crc", &crc);
    m.def("modbus_validate", [](const py::object &request) {
        mb::validate_request(as_request(request));
    });
    m.def("modbus_encode", [](const py::object &request) {
        const auto frame = mb::encode_request(as_request(request));
        return py::bytes(reinterpret_cast<const char *>(frame.data()), frame.size());
    });
    m.def("modbus_decode", [](const py::object &request, const std::string &frame) {
        return as_response(mb::match_reply(as_request(request), frame));
    });
    py::class_<mb::ResponseFramer>(m, "RTUFramer")
        .def(py::init<>())
        .def("feed", [](mb::ResponseFramer &framer, const std::string &data, const py::object &request) {
            const auto spec =
                request.is_none() ? std::nullopt : std::make_optional(as_request(request));
            py::list frames;
            for (const auto &frame : framer.feed(data, spec ? &*spec : nullptr))
                frames.append(py::bytes(frame));
            return py::tuple(frames);
        });
    py::register_exception<mb::AdmissionTimeout>(m, "RTUAdmissionTimeout",
                                                 errors.attr("TimeoutError").ptr());
    py::class_<mb::RtuSchedule, std::shared_ptr<mb::RtuSchedule>>(m, "RTUTiming")
        .def(py::init([](const py::object &config, double guard, std::optional<double> gap) {
            auto line = line_config(config.attr("port").cast<std::string>(),
                                    config.attr("baudrate").cast<uint32_t>(),
                                    config.attr("parity").cast<std::string>(),
                                    config.attr("stopbits").cast<int>());
            auto mode = config.attr("rs485_mode");
            const double turnaround = mode.is_none() ? 0.0
                : mode.attr("delay_before_tx").cast<double>() +
                  mode.attr("delay_before_rx").cast<double>();
            return std::make_shared<mb::RtuSchedule>(line, guard, gap, turnaround);
        }))
        .def_property_readonly("inter_frame_s", &mb::RtuSchedule::inter_frame_s);
    py::class_<Dispatcher>(m, "RTUDispatcher")
        .def(py::init<py::object, std::shared_ptr<mb::RtuSchedule>, double, double>(),
             py::arg("port").none(false), py::arg("timing").none(false), py::arg("write_timeout"),
             py::arg("acquire_timeout"))
        .def("send", &Dispatcher::send, py::arg("request"), py::arg("deadline_s") = py::none())
        .def("serve", &Dispatcher::serve)
        .def("stop", &Dispatcher::stop);
}
