# linkerbot-transport

`linkerbot-transport` 是 Linkerbot 设备 SDK 共用的物理通信层，提供经典 CAN、
CAN FD、精确接收路由、可观测发送回执、共享连接租约和有界发送调度。

[English](https://github.com/linker-bot/linkerbot-transport/blob/main/README.md)

## 安装

在 Python 3.10 或更高版本的虚拟环境中按需安装已发布的 SDK。支持的平台会自动安装匹配的 Transport wheel，无需安装编译器或 C++ SDK。适配器驱动和厂商库仍需单独准备。

```bash
python -m pip install linkerbot-hand
python -m pip install "linkerbot-arm[kinetix]"
```

只使用通信层时，安装 `"linkerbot-transport[all]"`，或按需选择 `[can]`、`[canfd]`、`[rs485]`。

本地 2.1.0 完整 wheel 包含 O6B 和 H75 Pro 支持。Hand 和 Arm 2.1 需要 Transport >=2.1.0,<3。七轴发送批次在冷却结束前均计为在途 7 帧。

A7 Lite 的 MIT 指令与反馈按轴编解码。构建时使用配套的 Arm C++，完整 wheel 通过 `arm_protocol.mit_axis_limits` 提供七轴量程。

H75 Pro 的 PP 使能、驱动速度曲线、清错与驱动标零需要配套的 Arm C++。更新 Arm C++ 后请重建完整 wheel：早期 2.1 构建在 J2 使用现场偏移，当前版本七轴默认零偏均为 0。

### 安装配套的 2.1.0 wheel

将配套的 wheel 放入 `./wheels`，在新建的虚拟环境中安装。臂手同装时请同时升级，避免混用 1.x 和 2.x。
每个目录只保留同一轮构建的配套文件；相同版本号不能区分不同批次的本地候选包。

```bash
python -m pip install --only-binary=linkerbot-transport --find-links ./wheels "linkerbot-hand==2.1.0" "linkerbot-arm[kinetix]==2.1.0" "linkerbot-transport==2.1.0"
python -m pip check
```

### 从源码开发

发布的源码包已包含三个 C++ SDK。编译原生扩展时需要 C++17 编译器和 Python 开发头文件。
如果使用 Git 仓库开发，把配套的
`linkerbot-transport-cpp`、`linkerbot-hand-cpp-sdk`、`linkerbot-arm-cpp-sdk` 放到本仓库同级，或分别用
`LINKERBOT_TRANSPORT_CPP`、`LINKERBOT_HAND_CPP`、`LINKERBOT_ARM_CPP` 指定绝对路径。版本选择见[构建说明](https://github.com/linker-bot/linkerbot-transport/blob/main/tools/wheels.md)。
若同级已有 `linkerbot-hand-cpp` 或 `linkerbot-arm-cpp`，会优先使用这些目录，再查找带 `-sdk` 后缀的目录。
pip 的隔离构建环境会安装 CMake、pybind11 和 Eigen 头文件。在本仓库执行：

```bash
python -m pip install -e ".[all]"
```

更改原生源码后须重新编译。仅限底层开发时，可设置 `LINKERBOT_ALLOW_PARTIAL_NATIVE=1` 跳过缺少的设备仓库，禁止分发这类构建产物。

## C++ Transport 与臂手共享通道

内置 SocketCAN、PCAN、SLCAN、MiniCANFD 和 RS485 由 C++ 驱动。Modbus RTU 的生产串口在 C++ 中读取和组帧。
Python 保留消息类型、协议接口、上层任务和回调。显式选择的 `virtual` 仍连接 python-can 模拟器，
测试也可以注入自己的适配器。缺少扩展或不支持的物理配置会报错，无法切换回 Python 驱动。

先完成探测，再打开配套版本的臂和手。无需设置后端环境变量。同一进程中，内置设备使用相同的
接口、通道、波特率、帧模式和总线选项时，共用一个 C++ 句柄、一个读线程和一个写线程。
每台设备独立接收消息并在 Python 线程上发布回调。同盒不同通道分别管理，跨进程及独立链接的 C++ SDK 不共享。
原生收发和已提交批次的发送间隔不依赖 Python GIL。配套臂手 SDK 将 CAN 周期反馈、已提交的位置轨迹和固定手部事务交给 C++ 工作线程，命令与轮询复用设备会话和通道写线程。轮询错过节拍会跳过，应用未提供新目标时不会自动生成指令。

原生扩展批量收集发送回执，单次替换或取消可以直接定位到队尾的回执，无需逐项检查前面无关的 FIFO。手部周期回复直接返回消息，省去逐帧重建路由信息的开销。
Python 负责提供应用目标、发布 Future 和快照、调用用户回调，并处理依赖 Python 解码传感器结果的后续请求。
自定义帧转换函数在调用线程执行，不进入原生总线工作线程。用 Python 模拟驱动或对端时，垃圾回收也会暂停模拟总线。

- 臂手各自指定更新频率。写线程按批次在就绪的调度域之间轮转。每条臂的 FIFO 容量为 2000 帧，同通道所有手共享 FIFO 容量，默认 256 批，各手配置须一致。每个域有 64 个 latest 槽位，每通道最多排队 5000 批，每批最多 32 帧。
- 批次内的帧间等待会占用写线程。臂的批末冷却和手等待回包期间，其他设备可以发。轮转没有固定带宽配额，也不保证硬实时。
- 打开设备时，SDK 会检查同进程同通道内其他原生设备已登记的标准帧发送 ID。即使回包 ID 不同，自定义 HOP 请求 ID 也可能与电机冲突。探测或改地址前仍需单独核对总线上的实际地址。
- 关闭设备只清理自身任务，最后一台关闭后释放总线。臂已在线时，手调用恢复接口会在断开前被拒，原会话可继续使用。若有臂在预检后才接入，运行时仍会拒绝重置，此时手可能已断开，可关闭后重新打开该手。确需重置通道时先关闭所有臂。
- 在投递前校验经典 CAN 帧。连续 10 次接收错误会使整个原生通道进入故障状态。端点关闭后可查询停机时的健康快照，队列已停止，其他设备后续流量不再计入。

虚拟通道测试使用 `python -m pytest tests/test_native_can.py`。准备好配套的两套 SDK 和集成测试环境后，可再运行
`python -m pytest integration/tests/test_native_shared.py`。

## 后端选择

| 总线 | 入口 | 常见通道 | 平台 |
| --- | --- | --- | --- |
| 经典 CAN | `CANTransport` | `can0`、`PCAN_USBBUS1` | Linux SocketCAN、Windows PCAN |
| 厂商 CAN FD | `CANFDTransport` | MiniCANFD 设备/通道 | Windows、Linux |
| CAN FD | `PythonCANFDTransport` | `COM5`、`/dev/ttyACM0` | SLCAN FD、PCAN FD |
| Linux SocketCAN FD | `SocketCANFDTransport` | `can0` | Linux |

后端配置、适配器依赖、帧转换和验证见[后端配置](https://github.com/linker-bot/linkerbot-transport/blob/main/docs/python-can.md)、
[MiniCANFD](https://github.com/linker-bot/linkerbot-transport/blob/main/docs/minicanfd.md)和[适配器枚举](https://github.com/linker-bot/linkerbot-transport/blob/main/docs/adapter-enumeration.md)。

## 最小生命周期

构造阶段不产生设备副作用。`open()` 获取后端并启动传输，使用 `finally` 关闭：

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

PCAN 和 SLCAN 使用相同的生命周期，只需替换通道和后端参数。MiniCANFD 的配置和
通道枚举使用对应后端文档中的入口。

## 公共 API 概览

Transport 从 `linkerbot_transport.can` 和 `linkerbot_transport.canfd` 导入；
公共契约、异常、路由、回执、`SharedTransportPool` 和 `TransmitArbiter` 从
`linkerbot_transport` 导入。发送回执表示后端已接收发送请求，不表示设备已经执行。
接收路由是精确、有界的，并绑定到一个连接代次。

路由订阅、健康指标、发送回执、latest-wins/FIFO 仲裁、批量准入和调用方排空方式见
[传输运行时](https://github.com/linker-bot/linkerbot-transport/blob/main/docs/runtime_zh.md)，完整文档列表见[文档索引](https://github.com/linker-bot/linkerbot-transport/blob/main/docs/README.md)。

## RS485 / Modbus RTU

安装 `linkerbot-transport[rs485]` 即可使用按需加载的串口支持。 参见 [RS485 传输](https://github.com/linker-bot/linkerbot-transport/blob/main/docs/rs485_zh.md)。
