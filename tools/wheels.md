# Building the 2.0.0 Transport wheel

The published source distribution includes the Transport, Hand and Arm C++
inputs under `native/`. To build a wheel directly from that archive, run
`python -m pip wheel --no-deps --wheel-dir wheelhouse linkerbot_transport-2.0.0.tar.gz`.
No sibling repositories or SDK path variables are needed.

For development, use the [source checkout layout](../docs/source-install.md) with matching
Transport, Hand and Arm C++ sources. For custom layouts, use absolute paths
in `LINKERBOT_TRANSPORT_CPP`, `LINKERBOT_HAND_CPP` and `LINKERBOT_ARM_CPP`.
Build with a C++17 compiler and the development headers for the target Python.
The isolated build installs CMake, pybind11 and Eigen from the declared
build requirements.

```bash
python -m pip wheel --no-deps --wheel-dir wheelhouse .
python -m pip install --find-links wheelhouse "linkerbot-transport[all]==2.0.0"
python -I tools/check_installed.py
python -m pip check
```

Run these commands in a clean environment. Verify the full wheel before
installing it alongside Hand and Arm. The partial build option is for
standalone Transport development only. Never distribute partial wheels.

To prepare a release from the three reviewed checkouts, run
`python -m build --sdist`. Use that archive as the sole input for every
cibuildwheel job. Each installed wheel is checked with
`tools/check_installed.py` from the same archive.
