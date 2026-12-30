# linkerbot-transport

`linkerbot-transport` is the physical communication layer shared by Linkerbot
device SDKs. It provides classic CAN, CAN FD, exact receive routing, observable
send results, shared connection leases, and bounded transmit scheduling.

[简体中文](https://github.com/linker-bot/linkerbot-transport/blob/2.1.1/README_zh.md)

## Install

Use Python 3.10 or newer. Installing a released device SDK pulls in the
matching Transport wheel automatically. No compiler or separate C++ SDK is
needed on supported platforms. Adapter drivers are still installed separately.

```bash
python -m pip install linkerbot-hand
python -m pip install "linkerbot-arm[kinetix]"
```

Pick the SDK you need. For Transport alone, install
`"linkerbot-transport[all]"` or choose `[can]`, `[canfd]` or `[rs485]`.

The full 2.1.1 wheel includes O6B, H75 Pro and per-axis A7 Lite MIT
commands and feedback. H75 Pro supports PP profiles, fault reset and drive
zero calibration. All seven axes default to zero offsets. Choose H75 Pro
explicitly; discovery cannot distinguish it from H75.

Use `arm_protocol.mit_axis_limits` for A7 Lite's seven ranges. Transport
counts all seven frames of an active batch as in flight through cooldown.

### Install matching wheels

Hand 2.1.1 requires Transport `>=2.1.1,<3` for the new HOP tactile bindings.
**Upgrade Hand and Transport together.** Hand 2.1.0 uses a removed native
option and cannot run with Transport 2.1.1, even if `pip check` succeeds.
To roll back, pin both packages to 2.1.0. Arm can stay on 2.1.0.

```bash
python -m pip install --only-binary=linkerbot-transport "linkerbot-hand==2.1.1" "linkerbot-arm[kinetix]==2.1.0" "linkerbot-transport==2.1.1"
python -m pip check
```

### Building from source

The published source archive includes all three C++ SDKs. To build from a
Git checkout instead, place the matching
`linkerbot-transport-cpp`, `linkerbot-hand-cpp-sdk`, and `linkerbot-arm-cpp-sdk`
checkouts beside this repository, or set `LINKERBOT_TRANSPORT_CPP`,
`LINKERBOT_HAND_CPP`, and `LINKERBOT_ARM_CPP` to their absolute paths.
Existing sibling directories named `linkerbot-hand-cpp` or `linkerbot-arm-cpp`
take precedence over the corresponding `-sdk` directory.
Use the same reviewed revisions as the wheel build. The compiler must support
C++17 and have the Python development headers. pip installs CMake, pybind11
and Eigen headers in its temporary build environment.

```bash
python -m pip install -e ".[all]"
```

Rebuild after changing native sources. Only for standalone Transport development,
`LINKERBOT_ALLOW_PARTIAL_NATIVE=1` permits missing device checkouts. Do not
distribute such a build. See [wheel verification](https://github.com/linker-bot/linkerbot-transport/blob/main/tools/wheels.md).

## C++ Transport and shared Arm and Hand channels

Built-in SocketCAN, PCAN, SLCAN, MiniCANFD and RS485 drivers run in C++.
The native Modbus RTU serial path reads and assembles replies in C++.
Python exposes message types, protocol APIs, application tasks and callbacks.
Explicit `virtual` channels connect to the python-can simulator. Tests may also
inject adapters. Missing native support or unsupported physical configurations
fail explicitly. There is no fallback to a Python hardware driver.

Complete discovery before opening matching Arm and Hand SDKs. No backend
environment variable is required. In one process, matching interface, channel,
bitrate, frame mode and bus options share one native handle, reader and writer.
Each device has its own receive routes and Python callback worker. Channels on
one adapter remain separate. Separate processes and independently linked C++
SDKs do not share this runtime. Driver I/O and submitted frame spacing run
without the GIL. The matching Arm and Hand SDKs also run periodic CAN
feedback, queued position trajectories and fixed hand transactions in
native workers. Commands and polls use the same session and writer. A late
poll skips missed ticks. The worker never fabricates new application targets.
The extension collects completed sends in batches. A single replacement or
cancellation can be collected directly behind an unrelated FIFO backlog. It returns
hand cycle replies without rebuilding per-frame route envelopes. Python publishes
Futures and snapshots, supplies application targets, invokes user callbacks
and handles follow-up requests that depend on Python-decoded sensor data.
User-supplied frame converters run on the calling thread, outside the native
bus workers. A Python virtual driver or peer can still stall the simulated bus
during GC.

- Arm and Hand choose their own update rates. The writer rotates between
  ready domains by batch. Each arm has a 2,000-frame FIFO budget. Hands
  share a FIFO budget in batches (default 256, same limit required). Each
  domain has 64 latest slots. A channel allows 5,000 pending batches of
  up to 32 frames each.
- A batch holds the writer across frame gaps. The final arm cooldown and
  waits for hand replies leave it available to other devices. These policies
  do not guarantee bandwidth shares or hard real-time deadlines.
- At open, the SDKs check standard transmit IDs against the other native
  devices on this channel. A custom HOP request ID can collide with a motor
  even when reply IDs differ. Check addresses on the physical bus separately,
  including before discovery and address changes.
- Closing a device releases its own work. The last close releases the bus.
  A live arm blocks a channel reset. Hand recovery checks before disconnecting,
  preserving a running hand if an arm is already present. If an arm joins during
  recovery, the runtime can still refuse the reset after the hand disconnects.
  In that case close and reopen the hand. Detach all arms before a physical reset.
- The runtime validates classic frames before delivery. Ten consecutive receive
  errors fault the shared native channel. A closed endpoint reports its last
  health snapshot with stopped queues, excluding subsequent peer traffic.

Use `python -m pytest tests/test_native_can.py` for virtual checks. With both
matching SDKs and integration fixtures available, also run
`python -m pytest integration/tests/test_native_shared.py`.

## Select a backend

| Bus | Entry point | Typical channel | Platform |
| --- | --- | --- | --- |
| Classic CAN | `CANTransport` | `can0`, `PCAN_USBBUS1` | Linux SocketCAN, Windows PCAN |
| Vendor CAN FD | `CANFDTransport` | MiniCANFD device/channel | Windows and Linux |
| CAN FD | `PythonCANFDTransport` | `COM5`, `/dev/ttyACM0` | SLCAN FD and PCAN FD |
| Linux SocketCAN FD | `SocketCANFDTransport` | `can0` | Linux |

Backend configuration, adapter prerequisites, frame conversion and validation
are documented in [Backend configuration](https://github.com/linker-bot/linkerbot-transport/blob/main/docs/python-can.md),
[MiniCANFD](https://github.com/linker-bot/linkerbot-transport/blob/main/docs/minicanfd.md), and [Adapter enumeration](https://github.com/linker-bot/linkerbot-transport/blob/main/docs/adapter-enumeration.md).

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

Read [Transport runtime](https://github.com/linker-bot/linkerbot-transport/blob/main/docs/runtime.md) for route subscriptions, health
metrics, receipts, latest-wins/FIFO arbitration, batch admission, and caller
draining. The [documentation index](https://github.com/linker-bot/linkerbot-transport/blob/main/docs/README.md) lists all guides.

## RS485 / Modbus RTU

Install `linkerbot-transport[rs485]` for lazy serial support. See [RS485 transport](https://github.com/linker-bot/linkerbot-transport/blob/main/docs/rs485.md).
