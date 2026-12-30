# Changelog

## [Unreleased]

## [2.1.1] - 2026-12-30

### Changed
- Expose the native HOP tactile page reader to Hand 2.1.1. Remove the O30 batch option and the obsolete end-of-read selector check. Selector replies still have to match the requested finger.

### Migration
- Upgrade Hand and Transport together to 2.1.1. Hand 2.1.0 still sets the removed option and cannot use Transport 2.1.1, even if the resolver accepts the pair. To roll back, pin both packages to 2.1.0. Arm can remain on 2.1.0.

## [2.1.0] - 2026-12-28

### Added
- Include O6B on classic CAN and CAN FD, A30 product variants and H75 Pro in the full native wheel. A7 Lite now uses per-axis command limits and feedback decoding.
- Expose H75 Pro PP enable, profile settings, alarm reset, drive zero calibration and stop status. Recheck drive state that expires while another register is being read.

### Changed
- Bind Hand operations and configuration writes to the connection that accepted them. Reject incompatible native builds before opening a device.
- Share the same channel across Arm and Hand. Account for all in-flight frames, including C++ submissions, and avoid rescanning unchanged receipts and snapshots.
- Include time spent waiting for the serial lock in the I/O deadline. Check cancellation and remaining time again before writing.

### Fixed
- Snapshot mutable CAN frames on admission, drain claimed writes on shutdown and preserve confirmed results across worker and callback failures.
- Deliver callbacks outside I/O locks and release idle references. Close replacement sessions during recovery even if an exception traceback retains the previous runtime.
- Report interrupted serial workers and clean up failed dispatcher startup before reopening a route.

### Migration
- Install the full 2.1 wheel alongside Hand or Arm 2.1. Existing Python imports and installation extras are unchanged. Select H75 Pro explicitly; automatic identification still returns H75.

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
