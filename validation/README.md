# Release validation

Run the Make targets from a clean py-uma checkout. `make validate` runs the
host matrix, `make validate-consumers` checks the upstream consumers, and
`make validate-release` runs both before qualifying two live speakers.
The host and consumer phases run as your UID in Docker with `--network none`.
The simulated speakers and controller share its loopback interface.
For schema-only validation, see the [Python binding check](python-binding-check.md).

Each invocation requires a fresh evidence directory. Make chooses a temporary
one by default. Set `EVIDENCE_DIR` to an unused path to choose where the gate
writes logs and results, including `isolated/results.jsonl` and, for the live phase,
`hardware/physical/physical.jsonl`.

## Prepare the offline inputs

Use clean checkouts at the revisions specified by the gate, with complete
Git object stores. Export the checkout paths as `CONDUCTOR_SOURCE`,
`FIRMWARE_SOURCE`, `LEGACY_FIRMWARE_SOURCE` and `NANOPB_SOURCE`. Set `PROTOC`
to the absolute path to `bin/protoc` in the unpacked compiler distribution.
[Release pins](release_gate.py) · [Compiler pin](../src/py_uma/_generated/source-pins.toml)

```sh
git -C "$LEGACY_FIRMWARE_SOURCE" submodule update --init -- ESP/conductor
git -C "$FIRMWARE_SOURCE" submodule update --init -- ESP/conductor ESP/esp-idf contracts
git -C "$FIRMWARE_SOURCE/ESP/esp-idf" submodule update --init -- components/esp_wifi/lib
```

Put the published core and console wheels and source distributions and the
Conductor interop archive in `ARTIFACT_DIR` (default `dist/`). For each
entry in `ASSETS`, set `asset_id` and `filename` to its ID and published name.
The gate verifies the SHA-256 of every file. [Asset IDs and hashes](release_gate.py)

```sh
mkdir -p "${ARTIFACT_DIR:-dist}"
gh api -H 'Accept: application/octet-stream' \
  "repos/uma-audio/py-uma/releases/assets/$asset_id" > "${ARTIFACT_DIR:-dist}/$filename"
docker build --build-context python314=/path/to/relocatable-cpython-3.14.10 \
  -f validation/Dockerfile -t py-uma-validation:3.12.3-3.14.10 validation
```

Set `VALIDATION_IMAGE` to use a different local image with the same
tools and exact Python versions. Set `WHEELHOUSE` to a directory or a
shell-quoted list of directories containing preloaded binary wheels. For
both image interpreters, use the core and console dev requirements and
include the minimum protobuf version checked by the gate. For Python 3.12.3,
also stage the hash-locked firmware `tools/hil/requirements.txt` dependencies.
[Core requirements](../requirements-dev.txt) · [Console requirements](../tools/uma_console/requirements-dev.txt) · [Gate](release_gate.py)

Use the firmware checkout's FetchContent helper to prepare the pinned CMake
sources. For consumer and full release runs, preload the Conductor hooks
with the same image and UID. Use a standalone Conductor clone containing
its `.git` directory for the hook preload. Set `VALIDATION_PRE_COMMIT_HOME`
to a dedicated absolute cache path first.

```sh
VALIDATION_CMAKE_ARGS=$(python3 "$FIRMWARE_SOURCE/tools/build/fetch_sources.py" \
  unpack --cache /path/to/download-cache --into /path/to/source-deps) &&
export VALIDATION_CMAKE_ARGS

mkdir -p "$VALIDATION_PRE_COMMIT_HOME"
docker run --rm --user "$(id -u):$(id -g)" \
  --mount "type=bind,src=$CONDUCTOR_SOURCE,dst=/conductor,readonly" \
  --mount "type=bind,src=$VALIDATION_PRE_COMMIT_HOME,dst=$VALIDATION_PRE_COMMIT_HOME" \
  --env HOME=/tmp --env "PRE_COMMIT_HOME=$VALIDATION_PRE_COMMIT_HOME" \
  --workdir /conductor "${VALIDATION_IMAGE:-py-uma-validation:3.12.3-3.14.10}" \
  /usr/bin/python3.12 pre-commit.pyz install-hooks
```

## Live speaker qualification

The maintainer has validated the hardware and reports it working.
For future release qualification, use the leased firmware research bench with
two idle, standalone inventory speakers, their CMSIS-DAP probes, reachable
bench interfaces and the exact flashed Release ELFs with DWARF. The host
needs OpenOCD, ARM binutils, GDB and FFmpeg. Export the firmware inventory
names as `HIL_RELEASE_LEADER` and `HIL_RELEASE_FOLLOWER` and their ELF paths
as `HIL_RELEASE_LEADER_ELF` and `HIL_RELEASE_FOLLOWER_ELF`.
Set `PYTHON312` and `PYTHON314` if the pinned host interpreters are outside PATH,
then run `make validate-release`.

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
