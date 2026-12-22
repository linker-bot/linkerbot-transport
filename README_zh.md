# linkerbot-transport

`linkerbot-transport` 是 Linkerbot 设备 SDK 共用的物理通信层，提供经典 CAN、
CAN FD、RS485 / Modbus RTU、精确接收路由、可观测发送回执、共享连接租约和有界发送调度。

[English](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/README.md)

本包不依赖 ROS、灵巧手型号、机械臂型号或运动学库。
本 README 和[使用指南](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/docs/README.md)对应 1.0.2 版本。

## 从 PyPI 安装

使用 Python 3.10 或更新版本，在虚拟环境中执行：

```bash
python -m pip install --upgrade "linkerbot-transport[all]"
python -m pip check
```

可按后端选择 `[can]`、`[canfd]` 或 `[rs485]`；`[all]` 安装所有 Python 适配器依赖。厂商驱动与动态库需另行安装。

需要从源码开发或调试时，参阅[源码安装教程](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/docs/source-install_zh.md)。

## 后端选择

| 总线 | 入口 | 常见通道 | 平台 |
| --- | --- | --- | --- |
| 经典 CAN | `CANTransport` | `can0`、`PCAN_USBBUS1` | Linux SocketCAN、Windows PCAN |
| 厂商 CAN FD | `CANFDTransport` | MiniCANFD 设备/通道 | Windows、Linux |
| python-can CAN FD | `PythonCANFDTransport` | `COM5`、`/dev/ttyACM0` | SLCAN FD 与 python-can 后端 |
| Linux SocketCAN FD | `SocketCANFDTransport` | `can0` | Linux |
| RS485 / Modbus RTU | `ModbusRTUTransport` | `/dev/ttyUSB0`、`COM5` | Linux、Windows |

后端配置、适配器依赖、帧转换和验证见[后端配置](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/docs/python-can.md)、
[MiniCANFD](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/docs/minicanfd.md)和[适配器枚举](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/docs/adapter-enumeration.md)。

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
[传输运行时](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/docs/runtime_zh.md)，完整文档列表见[文档索引](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/docs/README.md)。

## RS485 / Modbus RTU

安装 `linkerbot-transport[rs485]` 即可使用按需加载的串口支持。 参见 [RS485 传输](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/docs/rs485_zh.md)。

## 贡献与许可证

欢迎用中文或英文参与贡献，请遵循[Linkerbot 贡献指南](https://github.com/linker-bot/.github/blob/main/CONTRIBUTING.md)。
安全问题请按[组织安全策略](https://github.com/linker-bot/.github/blob/main/SECURITY.md)私下报告。

本项目采用 [MIT 许可证](https://github.com/linker-bot/linkerbot-transport/blob/1.0.2/LICENSE)。
