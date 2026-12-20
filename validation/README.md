# Validation

## Current checkout

Run `make validate` from a clean py-uma checkout. The host gate builds the
current core and console on Python 3.12.3 and 3.14.10, compares each wheel
to a rebuild from its source archive, and tests both installed packages
against the pinned Conductor fixture. It checks generated bindings and
manifests, lint, types, native interoperability, minimum protobuf support,
the provider example and CLI commands. It runs in Docker as your UID with
`--network none` so simulated speakers and controllers share only loopback.

For a schema-only check, use [`make validate-schemas`](python-binding-check.md).
Both development checks use the [current source and compiler pins](../src/py_uma/_generated/source-pins.toml).
Neither needs published artifacts.

Each gate invocation requires a fresh evidence directory. Make chooses a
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
CMake dependencies, then run the gate.

```sh
VALIDATION_CMAKE_ARGS=$(python3 "$FIRMWARE_SOURCE/tools/build/fetch_sources.py" \
  unpack --cache /path/to/download-cache --into /path/to/source-deps) &&
export VALIDATION_CMAKE_ARGS
make validate
```

## Published release and consumer checks

`make validate-consumers` and `make validate-release` retain the historical
published-asset checks in [the release gate](release_gate.py). Its artifact
IDs, hashes and qualification expectations refer to the published release
candidates. A successful current host run does not qualify a development
wheel for release. To reproduce historical results, use the corresponding
release checkout and its instructions.

For published checks, initialize the extra firmware submodules and stage
the hash-locked `tools/hil/requirements.txt` dependencies for Python 3.12.3.
Put the published core and console wheels and source distributions and
the Conductor interop archive in `ARTIFACT_DIR` (default `dist/`). For each
entry in `ASSETS`, set `asset_id` and `filename` to its ID and published name.
The gate verifies the SHA-256 of every file.

```sh
git -C "$FIRMWARE_SOURCE" submodule update --init -- ESP/esp-idf contracts
git -C "$FIRMWARE_SOURCE/ESP/esp-idf" submodule update --init -- components/esp_wifi/lib
mkdir -p "${ARTIFACT_DIR:-dist}"
gh api -H 'Accept: application/octet-stream' \
  "repos/uma-audio/py-uma/releases/assets/$asset_id" > "${ARTIFACT_DIR:-dist}/$filename"
```

Preload the Conductor hooks with the same image and UID. Use a standalone
Conductor clone containing its `.git` directory. Set
`VALIDATION_PRE_COMMIT_HOME` to a dedicated absolute cache path first.

```sh
mkdir -p "$VALIDATION_PRE_COMMIT_HOME"
docker run --rm --user "$(id -u):$(id -g)" \
  --mount "type=bind,src=$CONDUCTOR_SOURCE,dst=/conductor,readonly" \
  --mount "type=bind,src=$VALIDATION_PRE_COMMIT_HOME,dst=$VALIDATION_PRE_COMMIT_HOME" \
  --env HOME=/tmp --env "PRE_COMMIT_HOME=$VALIDATION_PRE_COMMIT_HOME" \
  --workdir /conductor "${VALIDATION_IMAGE:-py-uma-validation:3.12.3-3.14.10}" \
  /usr/bin/python3.12 pre-commit.pyz install-hooks
```

## Live speaker qualification

For future release qualification, use the leased firmware research bench with
two idle, standalone inventory speakers, their CMSIS-DAP probes, reachable
bench interfaces and the exact flashed Release ELFs with DWARF. The host
needs OpenOCD, ARM binutils, GDB and FFmpeg. Export the firmware inventory
names as `HIL_RELEASE_LEADER` and `HIL_RELEASE_FOLLOWER` and their ELF paths
as `HIL_RELEASE_LEADER_ELF` and `HIL_RELEASE_FOLLOWER_ELF`.
Set `PYTHON312` and `PYTHON314` if the pinned host interpreters are outside PATH,
then run `make validate-release` for the matching release checkout. Physical
evidence is written to `hardware/physical/physical.jsonl`.

## Release provenance

The RC2 interop archive includes the Conductor migration note as provenance.
The Conductor runner extracts `py-uma-interop/tests/test_conductor_control.py`.
With the `v0.1.0rc2` tag in the local Git object store, reproduce and verify
the published archive from the repository root.

```sh
archive=py_uma-0.1.0rc2-interop.tar.gz
git archive --format=tar.gz --prefix=py-uma-interop/ --output="$archive" \
  v0.1.0rc2 -- tests/test_conductor_control.py review/b-conductor.md
expected=$(python3 -c 'import sys; from validation.release_gate import ASSETS; print(ASSETS[sys.argv[1]][1])' "$archive")
printf '%s  %s\n' "$expected" "$archive" | sha256sum --check -
```

The original transfer decisions, source inventory, and host and consumer
results remain in the [release review history](https://github.com/uma-audio/py-uma/tree/ae1a2a349b2cc389c39d0873d88ae049195510a5/review).
See the packaged firmware notices for the [core](../src/py_uma/_generated/FIRMWARE-LICENSE)
and [console](../tools/uma_console/FIRMWARE-LICENSE) and the
[pinned Conductor dependency licenses](https://github.com/uma-audio/conductor/blob/21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7/docs/licenses.md).
