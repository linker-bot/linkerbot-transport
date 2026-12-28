# Changelog

## [Unreleased]

- Check the paired Arm C++ codec at build time and verify per-axis A7 Lite commands and feedback on installed wheels.
- Expose H75 Pro PP enable, drive profiles, fault reset and drive zero calibration through the existing native ArmDevice.
- Snapshot each yielded native CAN frame and collect single replacements or cancellations without scanning unrelated FIFO traffic.
- Drain claimed classic CAN and CAN FD writes on stop. Publish confirmed batches outside I/O locks and release idle callback references.
- Fault RTU routes on worker interruption. Expose generation-checked Hand operations and H75 Pro stop status in the full wheel.
- Preserve CAN and CAN FD fault notifications when receipt cleanup is interrupted or logging fails. Release idle notifier references and limit incremental completion scans.
- Close the active native Hand session after recovery even when an exception traceback retains the runtime.
- Bind Hand configuration writes to a verified connection generation and check native wheel compatibility before use.
- Keep mutable CAN frames stable after admission, fault on unexpected dispatcher exit and wait for actual notifier cleanup before reopening.
- Skip unchanged native receipt scans and cached Hand snapshots. Include serial lock contention in raw read and write deadlines.
- Share the updated Hand and Arm native bindings. Count in-flight frames per device, including direct C++ submissions.
- Isolate injected CAN factories, recover from failed thread startup, notify receipt callbacks outside transition locks and bound traceback growth on closed routes.
- Recheck deadlines and cancellation before injected serial writes. Verify shared H75 Pro/O6B operation on virtual CAN.

## [2.0.0] - 2026-12-26

### Changed
- Run built-in CAN, CAN FD and Modbus RTU communication in C++. Matching Hand and Arm sessions share one channel, reader and writer. Closing a device leaves its peers connected.
- Include the native Hand and Arm bindings in the full Transport wheel. The package name, import name and installation extras are unchanged.

### Fixed
- Align Windows receive, recovery and shutdown timing with native event timestamps even when Python uses a coarse system clock.
- Prevent a late RTU reply from satisfying the next read after a short timeout.
- Preserve receive sequence numbers if recovery times out before resetting the channel, and notify observation-only subscribers when frames arrive.
- Reject HOP response callbacks after their discovery exchange ends.

### Migration
- Upgrade Hand and Arm together with Transport when they share an environment. Use a full 2.x wheel for your Python version, operating system and architecture. A partial development build cannot run both device SDKs.

## [1.0.2] - 2026-12-22

### Fixed
- Reject queued sends from an earlier connection when `TransmitArbiter` uses a managed transport's bound `send` method. The check also covers single-frame batches and each frame of a FIFO batch sent without explicit batch dispatch.

## [1.0.1] - 2026-12-14

### Added
- Add shared RS485 serial and Modbus RTU transports, with lazy pyserial loading, validated requests, exact response routing, framing, CRC checking and transaction timeouts.
- Add the `rs485` optional dependency; include serial support in `all`.

### Fixed
- Wait for CAN and CAN FD worker threads to terminate after their cleanup handoff, preventing shutdown races on Windows with Python 3.13.
- Wake an idle CAN FD send worker during shutdown instead of waiting for its queue timeout.
- Normalize Windows COM aliases and resolve serial filesystem aliases consistently.
- Make serial setup failure tests independent of pyserial module import order.
- Allow cancelling queued sends by receipt while preserving unrelated work on the same endpoint.

### Changed
- Set the source and distribution version to 1.0.1 and synchronize the development lockfile.
- Document PyPI installation and refresh package documentation links.

## 1.0.0 — 2026-12-13

首次独立发布 `linkerbot-transport`，支持 Python 3.10 及以上版本，导入名为 `linkerbot_transport`。

- 提供经典 CAN 与 CAN FD 通信、适配器枚举和按接收标识分发报文的能力。
- 提供共享连接管理、发送调度和发送回执。发送回执表示后端接受请求，不代表设备已执行。
- 缓存总线健康状态，区分通信故障、协议错误和内部异常。后端无法提供的错误计数不作为零报告。
- 可按需安装 `[can]`、`[canfd]` 或 `[all]`。MiniCANFD 厂商库需另行安装。
