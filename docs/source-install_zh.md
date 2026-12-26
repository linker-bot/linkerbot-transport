# 源码安装教程

使用 Python 3.10 或更新版本。以下示例假设源码仓库位于 `~/src`，使用名为
`py-linkerbot` 的虚拟环境；editable 安装会直接使用源码目录的代码。

先获取源码；如果已有本地仓库，可以跳过此步骤：

请使用配套的 2.0.x 源码和 C++17 编译器，原生扩展会按以下目录名查找依赖。

```bash
mkdir -p ~/src
cd ~/src
git clone https://github.com/linker-bot/linkerbot-transport.git
git clone https://github.com/linker-bot/linkerbot-transport-cpp.git
git clone https://github.com/linker-bot/linkerbot-hand-cpp-sdk.git linkerbot-hand-cpp
git clone https://github.com/linker-bot/linkerbot-arm-cpp-sdk.git linkerbot-arm-cpp
```

## uv

```bash
cd ~/src
uv venv py-linkerbot --python 3.12
source py-linkerbot/bin/activate
uv pip install -e "./linkerbot-transport[all]"
```

## pip

```bash
cd ~/src
python3.12 -m venv py-linkerbot
source py-linkerbot/bin/activate
python -m pip install --upgrade pip setuptools wheel
python -m pip install -e "./linkerbot-transport[all]"
```

Windows PowerShell 使用 `./py-linkerbot/Scripts/Activate.ps1` 激活环境。
经典 python-can 后端可将 `[all]` 改为 `[can]`，python-can CAN FD 可改为 `[canfd]`，Modbus RTU 串口可改为 `[rs485]`，基础包省略 extras。
厂商驱动和动态库另行安装，见[后端指南](README.md)。

确认导入路径来自源码目录：

```bash
python -c "import linkerbot_transport; print(linkerbot_transport.__file__)"
```

