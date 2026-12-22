# linkerbot-transport

`linkerbot-transport` is the physical communication layer shared by Linkerbot
device SDKs. It provides classic CAN, CAN FD, RS485 / Modbus RTU, exact receive routing, observable
send results, shared connection leases, and bounded transmit scheduling.

[简体中文](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/README_zh.md)

The package is independent of ROS, hand models, arm models, and kinematics.
This README and the [guides](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/docs/README.md) describe version 1.0.2.

## Install from PyPI

Use Python 3.10 or newer in a virtual environment:

```bash
python -m pip install --upgrade "linkerbot-transport[all]"
python -m pip check
```

Select `[can]`, `[canfd]` or `[rs485]` for a specific backend; `[all]` includes all Python adapter dependencies. Vendor drivers and libraries are installed separately.

For SDK development, see [Installing from source](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/docs/source-install.md).

## Select a backend

| Bus | Entry point | Typical channel | Platform |
| --- | --- | --- | --- |
| Classic CAN | `CANTransport` | `can0`, `PCAN_USBBUS1` | Linux SocketCAN, Windows PCAN |
| Vendor CAN FD | `CANFDTransport` | MiniCANFD device/channel | Windows and Linux |
| python-can CAN FD | `PythonCANFDTransport` | `COM5`, `/dev/ttyACM0` | SLCAN FD and python-can backends |
| Linux SocketCAN FD | `SocketCANFDTransport` | `can0` | Linux |
| RS485 / Modbus RTU | `ModbusRTUTransport` | `/dev/ttyUSB0`, `COM5` | Linux and Windows |

Backend configuration, adapter prerequisites, frame conversion and validation
are documented in [Backend configuration](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/docs/python-can.md),
[MiniCANFD](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/docs/minicanfd.md), and [Adapter enumeration](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/docs/adapter-enumeration.md).

## Minimal lifecycle

Construction is side-effect free. `open()` acquires the backend and starts the
transport; always close it in `finally`:

```python
from linkerbot_transport.can import CANTransport

transport = CANTransport("can0")
try:
    transport.open()
    health = transport.get_health()
    print(health.state, health.generation)
finally:
    transport.close()
```

PCAN and SLCAN use the same lifecycle with their backend-specific channel and
options. MiniCANFD setup and channel enumeration use the APIs in the linked
backend guides.

## Public API at a glance

Import transports from `linkerbot_transport.can` and
`linkerbot_transport.canfd`; shared contracts, errors, routes, receipts,
`SharedTransportPool`, and `TransmitArbiter` are exported from
`linkerbot_transport`. A send receipt confirms backend acceptance; it does not
confirm device execution. Receive routes are exact, bounded, and tied to one
connection generation.

Read [Transport runtime](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/docs/runtime.md) for route subscriptions, health
metrics, receipts, latest-wins/FIFO arbitration, batch admission, and caller
draining. The [documentation index](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/docs/README.md) lists all guides.

## RS485 / Modbus RTU

Install `linkerbot-transport[rs485]` for lazy serial support. See [RS485 transport](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/docs/rs485.md).

## Contributing and license

English and Chinese contributions are welcome. Follow the
[Linkerbot contribution guide](https://github.com/linker-bot/.github/blob/main/CONTRIBUTING.md).
Report vulnerabilities privately using the
[organization security policy](https://github.com/linker-bot/.github/blob/main/SECURITY.md).

Licensed under the [MIT License](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/LICENSE).
