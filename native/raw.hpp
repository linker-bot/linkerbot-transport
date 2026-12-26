#pragma once

#include <linkerbot/can/message.hpp>
#include <pybind11/pybind11.h>

#include <cstdint>
#include <functional>
#include <optional>
#include <string>
#include <tuple>
#include <vector>

namespace linkerbot::transport {
    class DeviceSession;
    struct RoutedMessage;
    struct SendOptions;
}

namespace native_can {
    // Non-owning synchronous access to an open RawCAN, for native probes.
    // The binding must keep the Python handle alive throughout both calls.
    struct BorrowedCAN {
        std::function<void(const linkerbot::can::Message &, double)> send;
        std::function<std::optional<linkerbot::can::Message>(double)> receive;
    };
    BorrowedCAN borrow_can(pybind11::handle raw);
    linkerbot::transport::SendOptions send_options(std::string family, int priority,
                                                   std::optional<double> until,
                                                   std::optional<int64_t> max_age_us);
    linkerbot::can::Message make_frame(uint32_t id, bool extended, const std::string &data,
                                       uint8_t flags);
    uint8_t frame_flags(const linkerbot::can::Message &message);
    std::optional<uint64_t> frame_timestamp(const linkerbot::can::Message &message);
    pybind11::object routed_packet(const linkerbot::transport::RoutedMessage &packet,
                                   const pybind11::object &decode);
} // namespace native_can

void bind_raw(pybind11::module_ &m);
