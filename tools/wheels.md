# Building the 2.1.1 Transport wheel

The full source distribution includes the Transport, Hand and Arm C++
inputs under `native/`. To build a wheel directly from that archive, run
`python -m pip wheel --no-deps --wheel-dir wheelhouse linkerbot_transport-2.1.1.tar.gz`.
No sibling repositories or SDK path variables are needed.

For development, use the [source checkout layout](../docs/source-install.md) with matching
Transport, Hand and Arm C++ sources. For custom layouts, use absolute paths
in `LINKERBOT_TRANSPORT_CPP`, `LINKERBOT_HAND_CPP` and `LINKERBOT_ARM_CPP`.
Build with a C++17 compiler and the development headers for the target Python.
The isolated build installs CMake, pybind11 and Eigen from the declared
build requirements.

```bash
python -m pip wheel --no-deps --wheel-dir wheelhouse .
python -m pip install --find-links wheelhouse "linkerbot-transport[all]==2.1.1"
python -I tools/check_installed.py
python -m pip check
```

Keep each candidate build in its own wheel directory, identified by its source
revisions or checksums. Two local builds can share a version even when their
native methods differ. The installed checks exercise the ticket collector
signature and verify replacement session cleanup, deadline-aware Hand shutdown
and generation-aware CAN configuration. Require `hand_operation_generation`
for discrete operations and `arm_pro_control_revision >= 2` for H75 Pro stop
guards and pending status. A successful import or `pip check`
alone cannot verify these. For A7 Lite, configure against Arm C++ with
`LINKERBOT_ARM_HAS_A7_LITE_AXIS_CODEC`. The full-wheel check exercises MIT
encoding and feedback on both arms, including rejection of Type 2 version
replies. It also requires the H75 Pro PP, profile, fault reset and drive-zero
methods. The full wheel must also expose `hand_hop_tactile_pages` for
Hand 2.1.1. Rebuild with the pinned Hand C++ sources if that check fails.

Run these commands in a clean environment. Verify the full wheel before
installing it alongside Hand and Arm. The partial build option is for
standalone Transport development only. Never distribute partial wheels.

## CI and release inputs

CI normally resolves the default branch of each dependency once per run.
For a pull request from a `release/*` branch in the official Transport
repository, CI first looks for the same branch in each official dependency.
Only a missing branch falls back to the default; a failed lookup stops CI.
Pull requests from forks always use the default branches.

Each platform uses the same commits, recorded in the
`consumer-source-revisions` artifact. In **Run workflow**, use
`dependency_ref` for a shared branch, tag or SHA, or override individual
repositories with `hand_ref`, `arm_ref`, `arm_ros_ref`, `transport_cpp_ref`,
`hand_cpp_ref` and `arm_cpp_ref`. Individual refs take precedence.

Release rehearsals use the [pinned C++ inputs](../.github/actions/native-sources/action.yml)
and build their own source archive. A release tag promotes the verified
candidate for the same commit; it does not publish the daily CI wheel.

To prepare a release from the three reviewed checkouts, run
`python -m build --sdist`. Use that archive as the sole input for every
cibuildwheel job. Each installed wheel is checked with
`tools/check_installed.py` from the same archive.
