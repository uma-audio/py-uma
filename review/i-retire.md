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
and nanopb runtime; real regeneration produced identical C and runtime files.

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
  -o pythonpath= -q "$repo/validation/test_console_bridge_state.py" "$repo/tests/test_bench_state.py"
```

The validation lives outside both distributions. It uses a loopback HTTP proxy
to let the command use port 80 in the target URL while the fixture listens on an
unprivileged local port. The console subprocess runs outside the checkout.
