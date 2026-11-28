# I retire upstream Python copies

The bindings in the release candidate are the originals regenerated at the source
pins. The `generated` paths in `src/py_uma/_generated/source-pins.toml` record
historical provenance. Conductor owns `proto/conductor_control.{proto,options}`
and firmware owns `ESP/esp32-comms-bridge/proto/bridge_device.{proto,options}`.
Their native generators retain the C code and use the vendored nanopb runtime.
The Python check reads Git blobs from these checkouts and creates only temporary
files. It checks the pinned SHA-256 values, the schema and options at current
`HEAD` and in the working tree, and reproduction with the pinned `protoc`.

```sh
make validate-schemas \
  CONDUCTOR_SOURCE=/path/to/conductor FIRMWARE_SOURCE=/path/to/firmware \
  PROTOC=/path/to/protoc-33.5/bin/protoc
```

Both repositories must have the original source revisions in their local Git
history. Fetch the revisions before running the check if the checkouts are
shallow. The distribution continues to build from the checked-in bindings and
includes the original firmware license with those files.

The reviewer approved validating against Conductor `21239c8` and firmware
`3d26eae` before the new validator was written. The baseline regenerated the
bindings with protoc 33.5 and checked the firmware notice against the original.
The new check runs the same validation on the former source revisions and their
migrated checkouts. Its tests cover unchanged schemas after an upstream commit,
a wrong canonical revision, upstream changes in `HEAD` and in the worktree,
an edited binding, different compiler output and a compiler version mismatch.

## Conductor cutover

Astra approved retiring the client, binding, monitor, requirements and client
test in `tools/cli` before those files were removed. The Conductor CTest
`cli_unit_tests` runs the published py-uma test archive with the installed wheel
and the native endpoint built from the checkout under test. The installed
`uma-conductor-monitor` took over table and JSON Lines samples and interrupt
handling. The C generator keeps the canonical schema, options, native bindings
and nanopb runtime. Regeneration produced identical C and runtime files.

Conductor `c7d25692d5a092c5e50a9c0cef18b3d841f4769e` passed the same 600 CTest
IDs as the original pin, including 35 Python cases, eight with the native
endpoint and zero skips. The SHA-256 of the sorted CTest names is
`92c88ccff4fd3a405d05e639e782bd2087d62e4d623f0fff1a8b60b8c74fe540`.
Its own CI retrieves the unmodified private test assets mirrored by the
coordinator, verifies both SHA-256 values, and exercises `cli_unit_tests`.

## Full-fixture bridge-state parity

The original firmware CLI test compared the complete decoded JSON and the exact
Debug HTTP request, using the original `full.pb`. Run the equivalent assertion
with the installed private console and core wheels and the original firmware
checkout before retiring the firmware test. The CLI check compares the exact
request, the complete decoded JSON with types intact, and the original legacy
stdout. It also compares both fixture files with their originals. The separate
bench-state tests check the decoded fields and types against `full.json`.

```sh
repo=/path/to/py-uma
legacy=/path/to/firmware-at-3d26eae
console_python=/path/to/installed-console-env/bin/python
cd /tmp
env -u PYTHONPATH UMA_LEGACY_FIRMWARE="$legacy" "$console_python" -m pytest \
  -o pythonpath= -q "$repo/validation/test_console_bridge_state.py" "$repo/tests/test_device_state.py"
```

The validation lives outside both distributions. It uses a loopback HTTP proxy
to let the command use port 80 in the target URL while the fixture listens on an
unprivileged local port. The console subprocess runs outside the checkout.

## Firmware cutover

Firmware `6dab7aced0b6722bd8562ca74d6e97dabeb0f282` first advanced its Conductor
gitlink to `c7d2569` from the Conductor main branch. It used Conductor's C-only
generator while keeping the former bridge CLI executable with installed
`py_uma.bench`. Pinned regeneration reproduced the original C output. The
retained CLI's `--help` and read-only `devices` produced the same arguments,
request bytes and JSON as the installed command on loopback. All four firmware
Make targets passed from this intermediate revision. The HIL host and all-tier
selections retained their original 1,511 and 1,778 IDs, respectively. The
bridge ran its 13 Python client tests and 23 ingress tests, and Conductor ran
all 600 CTests. Astra approved this exact pair before retirement.

Firmware `db6a17014a6abbca9cd113cb149240c5d6bfcab4` retires the superseded Python
copies after those checks. The C generation, board test boundaries,
physical guards and measurement helpers keep their owners. The following
replacements ran against installed release wheels on Python 3.12 and 3.14.

| Original selection | Replacement and retained behavior |
| --- | --- |
| Bridge `tests/test_device_control_client.py` | The 12 portable methods run under the same names in py-uma `tests/test_device_control_client.py`. The live comparison with `Spkr.hpp` stays in firmware `tests/test_stm32_log_ids.py::Stm32LogIds::test_stm32_log_names_match_the_spkr_ids` and runs in `make test-bridge`. |
| HIL `test_node_values.py::test_the_node_values_come_from_state_and_debug_under_the_names_readers_take`, `test_a_node_subscription_reads_the_latest_state_and_when_fresh_the_next_debug` | Same names in py-uma `tests/test_bench_helpers.py`. Firmware keeps the four API and sampler cases and the fixture helpers that the other firmware tests import. |
| HIL `test_state_decode.py::test_the_state_reads_as_the_bridges_json_did`, `test_an_empty_state_has_the_populated_states_fields_at_their_defaults`, `test_the_state_reads_ethernet_fields_from_the_wire`, `test_the_comparison_sees_a_wrong_type_a_lost_key_and_a_key_out_of_place`, `test_a_body_that_does_not_decode_is_a_value_error` | Same names in py-uma `tests/test_bench_state.py` with the original binary and JSON fixtures. Firmware still keeps `full.pb` for `test_esp_flash.py`. |
| HIL `test_state_decode.py::test_the_command_prints_the_state_the_suite_reads` | `validation/test_console_bridge_state.py::test_installed_bridge_state_prints_the_full_pinned_fixture` checks the full output and exact request URL against the original executable. |
| HIL `test_audio_trace.py::test_raw_clock_offset_presence_and_units`, JSON Lines in `test_udp_capture` | Console `test_cli.py::test_trace_udp_two_speakers_deduplication_and_missing_address` verifies the absence of an unreported offset, explicit zero, negative values and buffer fields from both speakers. Firmware keeps `test_udp_capture` and its exact installed-client callback snapshots for malformed, missing and late parts. |
| HIL `test_audio_trace.py::test_debug_http_reuses_connection_and_recovers_from_old_firmware` | Console `test_cli.py::test_trace_http_is_persistent_and_recovers_from_bad_response` checks the audio query path, recovery and reuse of the subsequent connection. |

The 12 same-name bridge methods cover the independent import, explicit action
presence, UTF-8 name size, command and reply wire encoding, wrong speaker,
subscribe timeout, error reply, factory-reset result, log and update inputs,
signed media URLs and gain, media frame counts and error reasons, and the
validated update result with its extended timeout. Firmware also retains all
four `test_media_checks.py::test_a_refusal_needs_a_full_reply_and_no_admission`
cases for the firmware adapter's join and leave cleanup.

The final four Make checks ran with Conductor at the same gitlink and the
hash-locked installed wheel, and both upstream schema checks passed from fresh
checkouts. The final selection contains 600 unchanged Conductor CTest IDs, 23
bridge ingress cases, 1,501 passing HIL host cases and 1,768 collected HIL cases.
The HIL ID sets differ from the original exactly by the ten moved cases above.
The sorted host and all-tier ID SHA-256 values are
`82969844f84a86c780efb3f7ca955d3b08ef488e553666abd4dc0ca216c93891` and
`fd95b4ab6ec43fb36ca85d64086a255923f9e2640b6b1d19bbe2742d9fa71391`.
Fresh checkout searches found no consumers of the removed paths or imports.

Keep each rollback at a tested pair. Firmware `3ac43608` restores the old
gitlink together with the old generator wrapper and callers. Firmware
`6dab7ace` keeps the new gitlink with the retained firmware scripts. The wheel
and test archive remain at the original immutable hashes for both pairs.
Hardware validation was deferred.
