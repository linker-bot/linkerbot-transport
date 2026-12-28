# RS485 与 Modbus RTU

沿用 `linkerbot-transport[rs485]` 安装入口。构造阶段不打开串口，只有 `open()` 才获取物理资源。默认后端使用 C++ 原生串口，仍可通过 `serial_factory` 注入自定义适配器。

## 读取寄存器

```python
from linkerbot_transport.modbus import (
    ModbusRequest, ModbusRouteKey, ModbusRTUTransport,
)

transport = ModbusRTUTransport("/dev/ttyUSB0")  # Windows 可用 COM5
route = None
try:
    transport.open()
    route = transport.subscribe_route(ModbusRouteKey(1))
    request = ModbusRequest(1, 0x04, 0, 30, response_timeout_s=0.2)
    transport.send(request).result(timeout=1)  # 仅表示物理发送已提交
    response = route.receive(timeout_s=1).message
    response.raise_for_exception()
    assert response.request is request
    print(response.registers)
finally:
    if route is not None:
        route.close()
    transport.close()
```

总线采用单主站，支持 1..247 的单播从站地址，不执行广播或扫描。地址是从 0 开始的线上地址，不是 40001 一类显示编号。FC03 读保持寄存器、FC04 读输入寄存器、FC06 写单寄存器、FC10 写连续寄存器：

```python
single = ModbusRequest(1, 0x06, 198, values=(1,))
block = ModbusRequest(1, 0x10, 0, 2, values=(100, 200))
```

寄存器是大端无符号 16 位数；CRC 初始值 0xFFFF、多项式 0xA001，低字节先发。编解码层校验标准上限：读 125 个、批量写 123 个寄存器，设备可能有更低的限制。设备异常通过 `ModbusExceptionError` 保留从站地址、功能码和异常码。

## 串口配置

默认 115200 8N1，适配自动收发方向控制的 USB-RS485 设备。必须关闭发送回显：FC06 回显与设备确认完全相同，软件无法可靠区分。

```python
from linkerbot_transport.rs485 import RS485Mode, SerialConfig
from linkerbot_transport.modbus import ModbusRTUTransport

transport = ModbusRTUTransport(SerialConfig(
    port="/dev/ttyUSB0",
    baudrate=115200,
    parity="N",
    stopbits=1,
    # 自动方向控制适配器不需要该项；启用时要求驱动原生支持。
    rs485_mode=RS485Mode(rts_level_for_tx=True, rts_level_for_rx=False),
))
```

原生 RTS 配置不受驱动支持时明确报错并关闭端口；默认后端独占打开串口。适配器方向控制、接线与终端电阻均需实机确认。

## 总线独占、超时与生命周期

RTU 工作线程因 `SystemExit` 等中断退出时，连接立即进入 `FAULTED`，路由失效，
原始中断仍传给线程异常钩子。可读通知回调的普通异常只会停用该回调。

原生 `open_serial()` 的读写超时包含同方向的排队时间。读超时可以只返回已读到的
部分，写超时不会撤销已发送的字节。其他线程正在读取时，`in_waiting` 返回 0，
不会排队等待这次读取；该值不能用来判断 Modbus 事务是否已完成。

同一物理端口的所有从站共用一个按响应释放的 dispatcher。`send()` 在估算的发送完成后返回物理发送回执；如果先收到有效响应，也可据此提前完成回执。下一次发送等待当前请求的有效响应或超时。接收线程结合当前请求的从站地址、功能码和读取长度保留尚未收全的响应，避免寄存器载荷中恰好通过 CRC 校验的字节被误切成另一帧；验证 CRC 和写入回显字段后，才按 `ModbusRouteKey(slave_id)` 发布 `ModbusResponse`。写入确认不代表运动完成。

默认帧间静默时间在高于 19200 波特率时为 1.75ms，否则为 3.5 个字符时间；`inter_frame_s` 可调大。操作系统写入返回后，按报文线速时间加上已配置的 `delay_before_tx` / `delay_before_rx` 估算发送完成时间，再开始响应超时；回执使用相同时序，避免 SDK 在请求仍在发送时提前计算响应窗口。这是保守估算，不是硬件发送排空测量；有效响应可提前结束发送等待，等待期间仍可接收和关闭。`send()` 同步等待至发送提交完成；`bus_acquire_timeout_s=1` 只限制获取总线发送权的等待，与请求的 `response_timeout_s`、调用者的接收等待时间不同。

发送权等待期限包括串口 I/O 锁竞争、当前请求的响应等待及静默期。期限届满时，发送回执以 `TimeoutError` 失败，不发送该请求，也不改变当前持有者的请求。

注入 `serial_factory` 时，等待 Python GIL 和执行 `reset_input_buffer()` 的时间也计入写入
预算。C++ 在取得 GIL 后及调用 `write()` 前检查取消状态，并按 `write_timeout_s` 和事务
时限中先到者判定超时。写入前超时，回执报 `TimeoutError`，不调用 `write()`，连接仍可
使用。进入 `write()` 后由适配器自行限制 I/O 时间，SDK 无法抢占自定义 Python 代码，
不会重试结果不明的写操作。

打开串口后及响应超时后，默认隔离 `late_response_guard_s=0.2` 秒；隔离期间收到流量会重新计时，迟到帧丢弃，不向业务发布，不自动重放写入。同一 transport 关闭再打开或 `recover()` 时，保留尚未完成请求的剩余响应窗口及隔离期限。新 transport 对象只能从打开时重新隔离，无法继承其他对象的请求历史。发送权等待上限应足以容纳所需隔离时间。

RTU 没有事务号：本地请求对象关联可防止旧队列响应匹配新事务，但无法绝对区分超过隔离窗口的线上迟到响应，应根据实测延迟调整隔离时间。C++ 循环按请求的响应截止时间读取，不依赖独立串口读取的 `read_timeout_s`。Python 将完成的响应发布到路由；回调应快速返回，以免延迟下一次发送。

每条总线复用一个物理 transport 或相同的 `SharedTransportPool` key。规范化端口名、串口参数和时序参数相同时 key 相同；从站地址和型号不参与 key，自定义串口 factory 参与 key。Hand SDK 已使用该连接池。不要在同一总线上开启独立主站。关闭会唤醒等待发送者、关闭端口并回收接收线程；恢复会新建连接，不重放请求。启动回滚或关闭失败时保留端口所有权供再次 `close()` 清理，清理完成前拒绝重复打开。

健康指标中的字节数包含已提交请求/有效响应的完整 RTU 地址和 CRC，不包含物理线路编码或静默间隔。噪声和损坏帧由组帧器丢弃，不作为接收消息发布。

## 扩展与验证边界

`linkerbot_transport.rs485` 独立提供 `SerialConfig`、可选 `RS485Mode`、`SerialPort`、`SerialFactory` 和惰性打开函数 `open_serial`，可供其他 485 协议复用。`linkerbot_transport.modbus` 不含手部型号寄存器，新 Modbus 型号在 SDK 提供自己的寄存器配置即可复用编解码、路由、生命周期和整条总线独占逻辑。

离线测试覆盖 CRC 标准向量、分包/粘包、噪声、长度校验、异常响应、多从站串行化、超时隔离和生命周期故障。设备支持的批量长度、固件版本、物理延迟和方向/回显行为仍需实机验证。
