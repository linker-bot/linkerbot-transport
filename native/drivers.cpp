#include "drivers.hpp"

#include <linkerbot/can/fake_transport.hpp>
#include <linkerbot/can/pcan_transport.hpp>
#include <linkerbot/can/slcan_transport.hpp>
#include <linkerbot/can/vendor_canfd_transport.hpp>
#ifdef __linux__
#include <linkerbot/can/socketcan_transport.hpp>
#endif

#include <charconv>
#include <chrono>
#include <cmath>
#include <locale>
#include <memory>
#include <sstream>
#include <string_view>
#include <system_error>

namespace native_can {
    namespace can = linkerbot::can;

    namespace {
        // No Python callbacks and no unbounded history of transmitted frames.
        class Loopback final : public can::FakeTransport {
          public:
            void write(const can::Message &message) override {
                auto reply = message;
                reply.is_rx = true;
                inject(reply);
            }
            void write_batch(const std::vector<can::Message> &messages) override {
                for (const auto &message : messages)
                    write(message);
            }
        };

        template <typename T = uint32_t>
        T number(std::string_view value, const std::string &key) {
            T result{};
            const auto *end = value.data() + value.size();
            const auto parsed = std::from_chars(value.data(), end, result);
            if (parsed.ec != std::errc{} || parsed.ptr != end)
                throw can::ValidationError("Invalid unsigned integer for " + key);
            return result;
        }
    } // namespace

    linkerbot::transport::Session::Factory
    driver_factory(const std::string &backend, const std::string &endpoint, uint32_t bitrate,
                   bool receive_own_messages, const std::map<std::string, std::string> &options,
                   bool fd, uint32_t data_bitrate) {
        if (endpoint.empty() || endpoint.find('\0') != std::string::npos || bitrate == 0 ||
            (fd && data_bitrate == 0)) {
            throw can::ValidationError("Native CAN requires a valid channel and positive bitrate");
        }
        if (backend == "minicanfd") {
            const auto index = endpoint.find(':');
            if (!fd || index == std::string::npos || receive_own_messages)
                throw can::ValidationError("MiniCANFD requires device:channel, FD and no echo");
            can::VendorCanFdTransport::Config config;
            config.device_index = number(endpoint.substr(0, index), "device_index");
            config.channel_index = number(endpoint.substr(index + 1), "channel_index");
            config.nom_baud = bitrate;
            config.dat_baud = data_bitrate;
            for (const auto &[key, value] : options) {
                if (key == "library_path") {
                    if (value.empty() || value.find('\0') != std::string::npos)
                        throw can::ValidationError("Invalid MiniCANFD library_path");
                    config.library_path = value;
                } else if (key == "config") {
                    config.config_flags = number<uint8_t>(value, key);
                } else if (key == "model") {
                    config.model = number<uint8_t>(value, key);
                } else if (key == "cantype") {
                    config.cantype = number<uint8_t>(value, key);
                } else {
                    throw can::ValidationError("Unsupported MiniCANFD option: " + key);
                }
            }
            return [config] { return can::make_vendor_canfd_transport(config); };
        }
        if (backend == "slcan") {
            can::SlcanConfig config;
            config.port = can::slcan_port_name(endpoint);
            config.nominal_bitrate = bitrate;
            config.receive_own_messages = receive_own_messages;
            if (fd) {
                config.fd = true;
                config.protocol = can::SlcanProtocol::kCanableFd;
                config.data_bitrate = data_bitrate;
            } else {
                // Lawicel TX waits for an in-flight read before parsing its ACK.
                config.receive_timeout = std::chrono::milliseconds(1);
            }
            // Preserve python-can's USB reset delay. The native driver defaults to zero.
            config.startup_delay = std::chrono::seconds(2);
            for (const auto &[key, value] : options) {
                if (key == "tty_baudrate") {
                    config.serial_baud = number(value, key);
                } else if (key == "sleep_after_open") {
                    std::istringstream input(value);
                    input.imbue(std::locale::classic());
                    double seconds = 0;
                    if (!(input >> std::noskipws >> seconds) || !input.eof() ||
                        !std::isfinite(seconds) || seconds < 0 || seconds > 5) {
                        throw can::ValidationError("sleep_after_open must be 0..5 seconds");
                    }
                    config.startup_delay = std::chrono::ceil<std::chrono::milliseconds>(
                        std::chrono::duration<double>(seconds));
                } else {
                    throw can::ValidationError("Unsupported native SLCAN option: " + key);
                }
            }
            can::validate_slcan_config(config);
            return [config] {
                // A failed startup can leave a serial handle owned by the driver's cleanup queue.
                can::retry_slcan_cleanup();
                return std::make_unique<can::SlcanTransport>(config);
            };
        }
        if (backend == "pcan") {
            can::PcanConfig config;
            config.channel = can::pcan_channel_handle(endpoint);
            config.nominal_bitrate = bitrate;
            config.receive_own_messages = receive_own_messages;
            if (fd) {
                config.mode = can::PcanMode::kFd;
                config.data_bitrate = data_bitrate;
            }
            if (!options.empty()) {
                if (!fd || options.size() != 9)
                    throw can::ValidationError("PCAN options must specify complete FD timing");
                const auto timing = [&](const std::string &key) {
                    const auto it = options.find(key);
                    if (it == options.end())
                        throw can::ValidationError("Missing PCAN FD timing field: " + key);
                    return number(it->second, key);
                };
                config.fd_timing = {timing("f_clock"), timing("nom_brp"), timing("nom_tseg1"),
                                    timing("nom_tseg2"), timing("nom_sjw"), timing("data_brp"),
                                    timing("data_tseg1"), timing("data_tseg2"), timing("data_sjw")};
            }
            can::validate_pcan_config(config);
            return [config] { return std::make_unique<can::PcanTransport>(config); };
        }
        if (!options.empty()) {
            throw can::ValidationError("Unsupported native " + backend + " option: " +
                                       options.begin()->first);
        }
        if (backend == "fake")
            return [] { return std::make_unique<Loopback>(); };
        if (backend == "socketcan") {
#ifdef __linux__
            // The network interface already owns the bitrate configuration.
            can::SocketCANOptions config;
            config.fd_mode = fd;
            config.receive_own_messages = receive_own_messages;
            config.timestamp_mode = can::SocketCANTimestampMode::kSoftware;
            return [config, endpoint] {
                return std::make_unique<can::SocketCANTransport>(config, endpoint);
            };
#else
            throw can::ValidationError("Native SocketCAN requires Linux");
#endif
        }
        throw can::ValidationError("Unsupported native CAN backend: " + backend);
    }
} // namespace native_can
