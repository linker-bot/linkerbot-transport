#pragma once

#include <linkerbot/can/transport.hpp>
#include <linkerbot/transport/session.hpp>

#include <cstdint>
#include <map>
#include <string>

namespace native_can {
    // Validate now. Each invocation opens a fresh link for the shared session or its recovery.
    linkerbot::transport::Session::Factory
    driver_factory(const std::string &backend, const std::string &endpoint, uint32_t bitrate,
                   bool receive_own_messages, const std::map<std::string, std::string> &options,
                   bool fd = false, uint32_t data_bitrate = 0);
} // namespace native_can
