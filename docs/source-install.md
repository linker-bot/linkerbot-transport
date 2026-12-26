# Installing from source

Use Python 3.10 or newer. The examples assume the checkout is under `~/src`
and use an environment named `py-linkerbot`. Editable installation uses the
checkout's code.

First clone the repository; skip this step if you already have a local checkout:

Use matching 2.0.x sources and a C++17 compiler. The directory names below are used by the native build.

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

On Windows PowerShell, activate with `./py-linkerbot/Scripts/Activate.ps1`.
Replace `[all]` with `[can]` for classic python-can backends or `[canfd]` for
python-can CAN FD; use `[rs485]` for Modbus RTU serial support or omit extras for the base package.
Vendor drivers and libraries are installed separately; see the [backend guides](README.md).

Verify that imports resolve to the checkout:

```bash
python -c "import linkerbot_transport; print(linkerbot_transport.__file__)"
```

