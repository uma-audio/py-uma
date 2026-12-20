# Checkout validation

Run `make validate` from a clean py-uma checkout. It builds the committed
version of both packages on Python 3.12.3 and 3.14.10 and compares each wheel
to a rebuild from its source archive.

- A fresh environment installs `py-uma` alone. The checks verify that the
  library has no console modules, entry points or Textual dependency, then
  run the provider example against two simulated speakers.
- A separate environment installs `uma-console` with the matching library and
  tests the terminal UI and all four companion commands.
- Both Python versions run lint, type checks, native interoperability tests
  and checks with the minimum supported protobuf runtime.

The tests run in Docker as your UID with
`--network none` so simulated speakers and controllers share only loopback.

For a schema-only check, use [`make validate-schemas`](python-binding-check.md).
Both targets use the [source and compiler pins](../src/py_uma/_generated/source-pins.toml).

Each full run requires a fresh evidence directory. Make chooses a
temporary one by default. Set `EVIDENCE_DIR` to an unused path to collect
logs and results, including `isolated/results.jsonl`.

## Host inputs

Export `CONDUCTOR_SOURCE`, `FIRMWARE_SOURCE` and `NANOPB_SOURCE` as absolute
paths to clean checkouts at the pinned revisions. Set `PROTOC` to the absolute
path to `bin/protoc` in the unpacked compiler distribution. Initialize
the firmware's pinned Conductor submodule and build the validation image.

```sh
git -C "$FIRMWARE_SOURCE" submodule update --init -- ESP/conductor
docker build --build-context python314=/path/to/relocatable-cpython-3.14.10 \
  -f validation/Dockerfile -t py-uma-validation:3.12.3-3.14.10 validation
```

Set `VALIDATION_IMAGE` to use a different local image with the same tools
and exact Python versions. Set `WHEELHOUSE` to a directory or a shell-quoted
list of directories containing binary wheels for both image interpreters.
Include the [core requirements](../requirements-dev.txt),
[console requirements](../tools/uma_console/requirements-dev.txt) and
`protobuf==6.33.5` for the minimum-runtime checks.

Use the firmware checkout's FetchContent helper to prepare the offline
CMake dependencies, then run validation.

```sh
VALIDATION_CMAKE_ARGS=$(python3 "$FIRMWARE_SOURCE/tools/build/fetch_sources.py" \
  unpack --cache /path/to/download-cache --into /path/to/source-deps) &&
export VALIDATION_CMAKE_ARGS
make validate
```

## Source notices

See the firmware notices for the [library](../src/py_uma/_generated/FIRMWARE-LICENSE)
and [console](../tools/uma_console/FIRMWARE-LICENSE) and the
[pinned Conductor dependency licenses](https://github.com/uma-audio/conductor/blob/548fb7cfef88dc4c1d2582bfaa53c10261966e91/docs/licenses.md).
