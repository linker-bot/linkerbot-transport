# 源码安装教程

使用 Python 3.10 或更新版本。以下示例假设源码仓库位于 `~/src`，使用名为
`py-linkerbot` 的虚拟环境；editable 安装会直接使用源码目录的代码。

请使用 C++17 编译器。构建 Transport 2.1.1 时，Hand C++ 使用 2.1.1，
Transport C++ 和 Arm C++ 均使用 2.1.0。具体提交见[原生构建依赖](../.github/actions/native-sources/action.yml)。
原生扩展会按以下目录名查找依赖。

```bash
mkdir -p ~/src
cd ~/src
git clone https://github.com/linker-bot/linkerbot-transport.git
git clone https://github.com/linker-bot/linkerbot-transport-cpp.git
git clone https://github.com/linker-bot/linkerbot-hand-cpp-sdk.git
git clone https://github.com/linker-bot/linkerbot-arm-cpp-sdk.git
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

