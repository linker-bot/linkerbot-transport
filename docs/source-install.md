# Installing from source

Use Python 3.10 or newer. The examples assume the checkout is under `~/src`
and use an environment named `py-linkerbot`. Editable installation uses the
checkout's code.

Use a C++17 compiler. Build Transport 2.1.1 with Hand C++ 2.1.1 and
Transport C++ and Arm C++ 2.1.0. For the exact source revisions, see the
[native build inputs](../.github/actions/native-sources/action.yml).
The native build looks for the directory names below.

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

On Windows PowerShell, activate with `./py-linkerbot/Scripts/Activate.ps1`.
Replace `[all]` with `[can]` for classic python-can backends or `[canfd]` for
python-can CAN FD; use `[rs485]` for Modbus RTU serial support or omit extras for the base package.
Vendor drivers and libraries are installed separately; see the [backend guides](README.md).

Verify that imports resolve to the checkout:

```bash
python -c "import linkerbot_transport; print(linkerbot_transport.__file__)"
```

