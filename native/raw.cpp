#include "raw.hpp"
#include "drivers.hpp"

#include <linkerbot/can/dispatcher.hpp>
#include <linkerbot/can/frame.hpp>
#include <linkerbot/can/pcan_transport.hpp>
#include <linkerbot/can/vendor_canfd_transport.hpp>
#include <pybind11/stl.h>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <limits>
#include <condition_variable>
#include <deque>
#include <iterator>
#include <memory>
#include <mutex>
#include <tuple>
#include <utility>
#include <vector>

#ifdef __linux__
#include <cerrno>
#include <cstring>
#include <net/if.h>
#include <linux/if_arp.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <unistd.h>
#endif

namespace py = pybind11;
namespace can = linkerbot::can;

namespace native_can {
    can::Message make_frame(uint32_t id, bool extended, const std::string &data, uint8_t flags) {
        if ((flags & ~(can::kFrameTypeFd | can::kFrameTypeBrs)) != 0)
            throw can::ValidationError("Only CAN FD and BRS frame flags are supported");
        const auto format = can::decode_frame_type(flags);
        can::validate_arbitration_id(id, extended);
        if (data.size() > can::kMaxDataLen)
            throw can::ValidationError("CAN frame exceeds 64 bytes");
        const auto length = static_cast<uint8_t>(data.size());
        can::validate_payload_length(length, format.is_fd ? can::LinkKind::kCanFd
                                                          : can::LinkKind::kClassic);
        if (can::vendor_dlc_to_length(can::vendor_length_to_dlc(length)) != length)
            throw can::ValidationError("CAN FD data must be padded to its wire length");
        can::Message message;
        message.id = id;
        message.is_extended = extended;
        message.is_fd = format.is_fd;
        message.is_brs = format.is_brs;
        message.format = format.is_fd ? can::FrameFormat::kFd : can::FrameFormat::kClassic;
        message.dlc = length;
        std::copy(data.begin(), data.end(), message.data.begin());
        return message;
    }

    uint8_t frame_flags(const can::Message &message) {
        return can::encode_frame_type(message.is_fd, message.is_brs);
    }

    std::optional<uint64_t> frame_timestamp(const can::Message &message) {
        if (!message.timestamp)
            return {};
        const auto &stamp = *message.timestamp;
        // The FD API uses microseconds, except MiniCANFD's raw device counter.
        return stamp.unit == can::TimestampUnit::kNanoseconds ? stamp.value / 1000 : stamp.value;
    }
} // namespace native_can

namespace {
    using Options = std::map<std::string, std::string>;
    using RawFrame = std::tuple<uint32_t, bool, std::string, uint8_t>;

    py::tuple enumerate_pcan() {
        can::PcanEnumeration result;
        {
            py::gil_scoped_release unlock;
            result = can::enumerate_pcan_channels();
        }
        py::list channels, failures;
        for (const auto &channel : result.channels) {
            channels.append(py::make_tuple(channel.native_name, channel.supports_fd,
                                           py::bytes(channel.hardware_name), channel.device_id,
                                           channel.controller, channel.condition,
                                           channel.owned_by_process));
        }
        for (const auto &error : result.failures) {
            std::optional<std::string> name;
            if (error.channel)
                name = can::pcan_channel_name(*error.channel);
            failures.append(py::make_tuple(error.stage, error.message, name, error.native_status));
        }
        return py::make_tuple(channels, failures);
    }

    py::tuple enumerate_minicanfd(const std::optional<std::string> &path,
                                  const std::optional<can::VendorCanFdLayout> &layout) {
        can::VendorCanFdEnumeration result;
        {
            py::gil_scoped_release unlock;
            result = can::discover_vendor_canfd_channels(can::load_vendor_canfd_api(path), layout);
        }
        py::list channels, failures;
        for (const auto &channel : result.channels) {
            channels.append(
                py::make_tuple(channel.device_index, channel.channel_index, channel.library_path));
        }
        for (const auto &error : result.failures) {
            failures.append(py::make_tuple(error.stage, error.code, error.message,
                                           error.device_index, error.channel_index,
                                           error.native_status));
        }
        return py::make_tuple(channels, failures);
    }

    struct ReceivedFrame {
        can::Message message;
        double epoch;
    };

    double receive_epoch(const can::Message &message) {
        if (message.timestamp && message.timestamp->clock == can::TimestampClock::kSystemRealtime) {
            const auto &stamp = *message.timestamp;
            if (stamp.unit == can::TimestampUnit::kNanoseconds)
                return static_cast<double>(stamp.value) * 1e-9;
            else if (stamp.unit == can::TimestampUnit::kMicroseconds)
                return static_cast<double>(stamp.value) * 1e-6;
        }
        // Device ticks have no wall-clock origin. Stamp now, never at Python dequeue time.
        const auto now = std::chrono::system_clock::now();
        return std::chrono::duration<double>(now.time_since_epoch()).count();
    }

    py::tuple packet(const ReceivedFrame &frame) {
        const auto &message = frame.message;
        return py::make_tuple(
            message.id, message.is_extended,
            py::bytes(reinterpret_cast<const char *>(message.data.data()), message.dlc),
            native_can::frame_flags(message), native_can::frame_timestamp(message),
            message.is_rx.value_or(true), frame.epoch);
    }

    // Direct adapters and discovery probes have no session routes. Keep their RX
    // path entirely native, including while Python is paused or draining a batch.
    class RawCAN {
        static constexpr size_t capacity = 4096;
        const bool fd_;
        std::timed_mutex writer_;
        std::mutex mutex_;
        std::condition_variable ready_;
        std::deque<ReceivedFrame> inbox_;
        std::optional<std::string> fault_;
        bool closed_ = false;
        bool overflow_ = false;
        // Borrowed from the dispatcher, which retains the transport even after stop().
        can::VendorCanFdTransport *vendor_ = nullptr;
        // Destroy first, joining the receiver before any of its callback state.
        std::unique_ptr<can::CANDispatcher> dispatcher_;

        std::vector<ReceivedFrame> take(size_t count, int timeout_ms) {
            if (count == 0 || timeout_ms < 0)
                throw can::ValidationError(
                    "Expected positive max_frames and nonnegative timeout_ms");
            std::unique_lock lock(mutex_);
            ready_.wait_for(lock, std::chrono::milliseconds(timeout_ms),
                            [this] { return closed_ || !inbox_.empty() || overflow_ || fault_; });
            if (closed_)
                throw can::ClosedError("CAN adapter is closed");
            // Deliver the already accepted prefix before exposing a stream gap or a fault.
            if (inbox_.empty()) {
                if (std::exchange(overflow_, false))
                    throw can::QueueFullError("Native CAN receive queue overflowed");
                if (fault_)
                    throw can::FaultedError(*fault_);
                return {};
            }
            count = std::min(count, inbox_.size());
            std::vector<ReceivedFrame> batch(inbox_.begin(), inbox_.begin() + count);
            inbox_.erase(inbox_.begin(), inbox_.begin() + count);
            return batch;
        }

        can::Message frame(uint32_t id, bool extended, const std::string &data,
                           uint8_t flags) const {
            if (!fd_ && flags != 0)
                throw can::ValidationError("A classic CAN channel cannot send FD frames");
            return native_can::make_frame(id, extended, data, flags);
        }

        // The per-call budget covers contention. Once accepted by a physical driver,
        // a write has the driver's own timeout and cannot safely be replayed.
        std::unique_lock<std::timed_mutex> reserve(std::optional<int> timeout_ms) {
            std::unique_lock lock(writer_, std::defer_lock);
            if (!timeout_ms)
                lock.lock();
            else if (*timeout_ms < 0)
                throw can::ValidationError("timeout_ms must be nonnegative");
            else if (!lock.try_lock_for(std::chrono::milliseconds(*timeout_ms)))
                throw can::TimeoutError("Timed out waiting for the CAN transmitter");
            return lock;
        }

      public:
        RawCAN(const std::string &backend, const std::string &endpoint, uint32_t bitrate,
               bool receive_own_messages, const Options &options, bool fd, uint32_t data_bitrate,
               uint32_t max_consecutive_errors)
            : fd_(fd) {
            if (!max_consecutive_errors)
                throw can::ValidationError("max_consecutive_errors must be positive");
            can::CANDispatcher::Options dispatch;
            dispatch.max_consecutive_errors = max_consecutive_errors;
            dispatch.on_fault = [this](const can::CANError &error) {
                std::lock_guard lock(mutex_);
                fault_ = error.what();
                ready_.notify_all();
            };
            auto factory = native_can::driver_factory(
                backend, endpoint, bitrate, receive_own_messages, options, fd, data_bitrate);
            auto driver = factory();
            vendor_ = dynamic_cast<can::VendorCanFdTransport *>(driver.get());
            auto enqueue = [this](const can::Message &message) {
                const auto epoch = receive_epoch(message);
                std::lock_guard lock(mutex_);
                if (closed_ || overflow_)
                    return;
                if (inbox_.size() == capacity)
                    overflow_ = true;
                else
                    inbox_.push_back({message, epoch});
                ready_.notify_one();
            };
            dispatcher_ = std::make_unique<can::CANDispatcher>(
                std::move(driver), std::move(dispatch), std::move(enqueue));
        }

        py::object read(int timeout_ms) {
            std::vector<ReceivedFrame> result;
            {
                py::gil_scoped_release unlock;
                result = take(1, timeout_ms);
            }
            if (result.empty())
                return py::none();
            return packet(result.front());
        }

        std::optional<can::Message> read_frame(int timeout_ms) {
            const auto result = take(1, timeout_ms);
            if (result.empty()) return {};
            return result.front().message;
        }

        py::list receive(size_t max_frames, int timeout_ms) {
            std::vector<ReceivedFrame> result;
            {
                py::gil_scoped_release unlock;
                result = take(max_frames, timeout_ms);
            }
            py::list packets;
            for (const auto &message : result)
                packets.append(packet(message));
            return packets;
        }

        void write(uint32_t id, bool extended, const std::string &data, uint8_t flags,
                   std::optional<int> timeout_ms) {
            const auto message = frame(id, extended, data, flags);
            const auto lock = reserve(timeout_ms);
            dispatcher_->send(message);
        }

        void write_batch(const std::vector<RawFrame> &frames, std::optional<int> timeout_ms) {
            std::vector<can::Message> batch;
            batch.reserve(frames.size());
            for (const auto &[id, extended, data, flags] : frames)
                batch.push_back(frame(id, extended, data, flags));
            const auto lock = reserve(timeout_ms);
            dispatcher_->send_batch(batch);
        }

        py::dict read_dev_info() {
            if (!vendor_)
                throw can::ValidationError("Device information requires a MiniCANFD adapter");
            can::CanFDDevInfo info;
            {
                py::gil_scoped_release unlock;
                info = vendor_->read_dev_info();
            }
            const auto field = [](const auto &data) {
                const auto end = std::find(std::begin(data), std::end(data), '\0');
                return py::bytes(data, end - std::begin(data));
            };
            using namespace pybind11::literals;
            return py::dict("hw_type"_a = field(info.HW_Type), "hw_serial"_a = field(info.HW_Ser),
                            "hw_version"_a = field(info.HW_Ver),
                            "fw_version"_a = field(info.FW_Ver),
                            "manufacture_date"_a = field(info.MF_Date));
        }

        void close() {
            {
                std::lock_guard lock(mutex_);
                closed_ = true;
                inbox_.clear();
                ready_.notify_all();
            }
            // Re-enter stop after a failed close so the same owner can retry cleanup.
            dispatcher_->stop();
        }
    };
} // namespace

native_can::BorrowedCAN native_can::borrow_can(py::handle raw) {
    auto &bus = py::cast<RawCAN &>(raw);
    auto ms = [](double timeout_s) {
        return static_cast<int>(std::min<double>(std::ceil(timeout_s * 1000.),
                                                 std::numeric_limits<int>::max()));
    };
    return {
        [&bus, ms](const can::Message &frame, double timeout_s) {
            bus.write(frame.id, frame.is_extended,
                      std::string(reinterpret_cast<const char *>(frame.data.data()), frame.dlc),
                      frame_flags(frame), ms(timeout_s));
        },
        [&bus, ms](double timeout_s) { return bus.read_frame(ms(timeout_s)); }
    };
}

void bind_raw(py::module_ &m) {
    using namespace pybind11::literals;
    using Unlocked = py::call_guard<py::gil_scoped_release>;
    m.def("socketcan_links", []() -> py::dict {
#ifdef __linux__
        // List links and read their flags in the same namespace as the CAN
        // socket. A CAN link can have no address reported by getifaddrs().
        const auto fail = [] {
            PyErr_SetFromErrno(PyExc_OSError);
            throw py::error_already_set();
        };
        const std::unique_ptr<struct if_nameindex, decltype(&if_freenameindex)> list(
            if_nameindex(), if_freenameindex);
        if (!list) fail();
        struct Socket {
            int fd;
            ~Socket() { if (fd >= 0) ::close(fd); }
        } socket{::socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC, 0)};
        if (socket.fd < 0) fail();
        py::dict links;
        for (const auto *item = list.get(); item->if_name; ++item) {
            ifreq request{};
            std::strncpy(request.ifr_name, item->if_name, sizeof(request.ifr_name) - 1);
            if (::ioctl(socket.fd, SIOCGIFHWADDR, &request) < 0) {
                if (errno != ENODEV && errno != ENXIO) fail();
                continue;
            }
            const auto can = request.ifr_hwaddr.sa_family == ARPHRD_CAN;
            if (::ioctl(socket.fd, SIOCGIFFLAGS, &request) < 0) {
                if (errno != ENODEV && errno != ENXIO) fail();
                continue;
            }
            auto name = py::reinterpret_steal<py::object>(PyUnicode_DecodeFSDefault(item->if_name));
            if (!name) throw py::error_already_set();
            links[name] = py::make_tuple(can, bool(request.ifr_flags & IFF_UP));
        }
        return links;
#else
        PyErr_SetString(PyExc_OSError, "SocketCAN discovery is only available on Linux");
        throw py::error_already_set();
#endif
    });
    m.def("pcan_channel_handle", &can::pcan_channel_handle);
    m.def("pcan_channel_name", &can::pcan_channel_name);
    m.def("enumerate_pcan", &enumerate_pcan);
    m.def("enumerate_minicanfd", &enumerate_minicanfd, "library_path"_a = py::none(),
          "linux_channels"_a = py::none());
    py::class_<RawCAN>(m, "RawCAN", py::release_gil_before_calling_cpp_dtor())
        .def(py::init<const std::string &, const std::string &, uint32_t, bool, const Options &,
                      bool, uint32_t, uint32_t>(),
             "backend"_a, "endpoint"_a, "bitrate"_a, "receive_own_messages"_a, "options"_a,
             "fd"_a = false, "data_bitrate"_a = 0, "max_consecutive_errors"_a = 10, Unlocked{})
        .def("read", &RawCAN::read, "timeout_ms"_a = 10)
        .def("receive", &RawCAN::receive, "max_frames"_a = 64, "timeout_ms"_a = 10)
        .def("write", &RawCAN::write, "id"_a, "extended"_a, "data"_a, "flags"_a = 0,
             "timeout_ms"_a = py::none(), Unlocked{})
        .def("write_batch", &RawCAN::write_batch, "frames"_a, "timeout_ms"_a = py::none(),
             Unlocked{})
        .def("read_dev_info", &RawCAN::read_dev_info)
        .def("close", &RawCAN::close, Unlocked{});
}
