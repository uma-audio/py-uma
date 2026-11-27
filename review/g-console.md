# G console and operator commands

Astra approved the selection and adaptations against core `4cb7929` before
transfer. G integrated on core `da0859ed9249cacd3f839c4279a372a2bfe90255`
and used the matching private wheel for installed-package validation.

| Pinned source | Console destination and consumers | Retained behavior and parity |
| --- | --- | --- |
| Firmware `ESP/esp32-comms-bridge/tools/device_control.py` | `uma_console.device_control` for bridge operators | Keep all 19 argparse actions and flags. Delegate request construction, identity checks, reply decoding and the 65 s update allowance to `py_uma.device_control`. Test each action's wire payload and JSON, missing values, parser errors, refusals and node mismatch. |
| Conductor `tools/cli/conductor_monitor.py` | `uma_console.conductor_monitor` for Conductor operators | Keep resource units, table and streaming JSON Lines, denied/no-sample messages and Ctrl-C. Use the native fixture for table and stream output and loopback peers for the grant cases. |
| Firmware `tools/hil/audio_trace.py` and `tools/hil/hil/audio_http.py` | `uma_console.audio_trace` for HIL and capture operators | Keep per-address, self-contained UDP parts and persistent per-speaker Debug HTTP. Compare the original recorder's deduplication, sample ordering, omitted and explicit zero fields, 64-bit JSON, errors and missing-speaker statuses. The test-only HTTP port remap permits a regular user to exercise the original port 80 interface with a loopback server. |
| Firmware `tools/hil/bridge_state.py` | `uma_console.bridge_state` for bench operators | Keep explicit address and `HIL_BRIDGE`, the HTTP request path, legacy JSON via `py_uma.bench_diagnostics` and error status. Compare explicit and default addresses, Unicode, clock precision and bad replies. |
| Firmware `LICENSE` | `tools/uma_console/FIRMWARE-LICENSE` for console distributions | Preserve the exact LicenseRef-Proprietary text in both console archives. |

Conductor is pinned at `21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7`.
Firmware is pinned at `3d26eaeaecad7ae9a33a1241ec08d3eff3357b45`.
Conductor's `docs/licenses.md` identifies no project license. The release
inventory records the baseline suite and firmware distribution terms.
The console project embeds the matching core asset and SHA-256 in its install
instructions. Wheel metadata pins Textual in the separate console environment.

The Textual Pilot scenario exercises DNS-SD, manual connection, live rename
and volume readbacks, join, group volume, leave, URL playback on the leader,
local announcement, music status/pause/resume/stop, URL validation errors and
diagnostic grant, sample and release. The scenario checks that quitting
releases the controller's UDP subscriptions and preserves borrowed Zeroconf.
A second scenario checks timeout feedback with a silent manual endpoint and
verifies that the status displays the selected host and control port.

The console suite uses the root UDP and firmware-contract fixtures without
putting the core source directory on its import path. It executes the installed
entry points outside the checkout and repeats CLI cases against the pinned
original scripts when `UMA_LEGACY_FIRMWARE` is set.

## Validation

The installed console and private core wheel passed on Python 3.12.3 and
3.14.10. Each interpreter passed 43 executable CLI cases, 15 core device
client cases (including the 65 s update allowance) and two Textual Pilot
scenarios. The CLI run set `UMA_LEGACY_FIRMWARE` to the pinned original checkout
and `CONDUCTOR_CONTROL_FIXTURE` to the executable built from the pinned source.
The trace assertions adapt the three pinned `tools/hil/tests/test_audio_trace.py`
cases to subprocesses and add CLI duration and missing-speaker coverage.

The core wheel (asset 801138727) had SHA-256
`12faaeb706a55c4009aae0fc2dc44dd61a40c9369d810de09e2613963c33034b`.
The console wheel rebuilt from its sdist had SHA-256
`e1b0367e631d816edeb290db2abc5bb4a004ad3dc1152b2ac17f7ff815dc2be4`.
Archive inspection verified the exact firmware notice, five console entry
points and independent dependencies. The core wheel and sdist excluded the
console. Ruff and mypy passed. The validation ran on simulated speakers and
the pinned native fixture.
