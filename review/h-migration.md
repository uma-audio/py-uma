# H consumer migration

Core starts at `4cb792907cc82551ae071c5a4ac68b559547efde`. Firmware starts at
`3d26eaeaecad7ae9a33a1241ec08d3eff3357b45` with its Conductor submodule at
`21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7`. Astra approved the following
selections and adaptations before transfer. The original hash-locked Python
3.12.3 host selection passed all 106 cases listed in the migration inventory.

| Firmware source at the pin | Destination and consumers | Behavior and assertions |
| --- | --- | --- |
| `tools/hil/hil/__init__.py` | `py_uma.bench_helpers` for HIL API reads, sampling windows, and group and timing tests | Preserve separate waits for first State, State with Debug, and the next Debug sequence. Preserve State field names, optional Debug-only fields and overlays, and close the owned slot on construction failure and context exit. The firmware wrapper supplies its guarded client and default address. |
| `tools/hil/hil/soak.py`, `followers.py`, `media.py` | `py_uma.bench_helpers` for fresh State and group readbacks | Keep the State age boundary, expected leader and lock/subscription checks, and full refusal with no admission. Firmware owns board identity, group command sequencing, cleanup and admission spacing, the null-follower process, group-change log oracle, and the timing/measurement windows. |
| `tools/hil/hil/media.py` | `py_uma.bench_media` for operation waits and deterministic PCM/WAV/FLAC fixtures | Preserve media poll cadence, last value/terminal reporting, stereo and mono 48 kHz S16 fixtures, PCM downmix and truncation checks, two-second and ten-second limits, one-frame tail, and finite/live FLAC flags and block sizes. Firmware owns input selection, clip and music orchestration, board guards, origins and physical audio measurements. |
| `tools/hil/hil/device.py`, `api.py`, `audio_http.py`, `logfeed.py` | Reuse E's `py_uma.device_control`, B's `py_uma.bench` and F's `py_uma.bench_diagnostics`; the bridge binding is supported via `py_uma.bench_diagnostics.pb`. HIL consumes these APIs through its helpers, trace/state scripts and time-sync bench. | Reuse command and result decoding, state/defaults and protobuf presence, control packets, and merged Device parts. Log/Monitor wire decoding comes from the installed bench client and F's async diagnostics provide bounded packet history and gap tracking. Firmware's synchronous `LogFeed`/`LogPackets` adapters keep the alternate-bind/slot handling, inter-test detach delay, wall-clock heartbeat and arrival times used by physical measurements. HTTP/board oracles and HTTP path specifics stay in firmware at this stage; console capture and state commands belong to G. |
| `tools/hil/tests/test_node_values.py` | `tests/test_bench_helpers.py` | Adapt both standalone State/Debug projection and subscription cases and their wire-state/debug fixtures. Exercise endpoint/timeout, debug arrival, freshness cutoff and cleanup. API/window integration cases remain in firmware. |
| `tools/hil/tests/test_state_decode.py`, `tools/hil/tests/fixtures/device-state/full.{json,pb}` | `tests/test_bench_state.py`, `tests/fixtures/device-state/full.{json,pb}` | Preserve strict field/type comparison, flattened defaults and numeric precision, explicit Ethernet, and malformed body failure. Copy the pinned golden inputs byte for byte. The firmware CLI assertion stays with the firmware entry point for old/new parity. |
| `tools/hil/tests/test_media_checks.py` | `tests/test_bench_helpers.py` and `tests/test_bench_media.py` | Preserve all four full/non-admitted cases in the shared wait and the original cleanup assertion in firmware. Add locked/wrong leader, fixture PCM/limit/FLAC option and media terminal/timeout checks. Firmware retains origin, board, audio and progress assertions. |

The packaged `src/py_uma/_generated/FIRMWARE-LICENSE` is byte-identical to
firmware's proprietary notice. The adapted source and tests carry its SPDX
identifier and source reference. Keep this notice with any archive of those
sources or fixtures. The core distribution allowlist stays unchanged.

FFmpeg encoded and decoded the finite fixture byte for byte, returning 36,864
stereo frames from a 48,000-frame input. The complete core gate with the pinned
native fixture exercises the new portable tests alongside B through F. The
firmware consumer gate keeps the old Conductor pin and all original test cases
before retiring the old clients and duplicate assertions in I.
