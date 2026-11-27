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
