# J release validation

Run `make validate` for the host matrix, `make validate-consumers` for upstream
consumer validation and `make validate-release` for both phases followed by
the live two-speaker qualification. Each invocation makes a fresh evidence
directory. Set `EVIDENCE_DIR` to place it elsewhere. It contains command logs,
package and source hashes, test selections and, when run, the per-room physical
evidence.

The nonphysical phases run as your UID in a Docker container with
`--network none`. Both controller and simulated speakers use the same
loopback-only namespace. The advertising test fixtures refuse any namespace
with an interface other than loopback, including during a direct pytest run.
An independent DNS-SD check resolved a nonce-tagged service in the isolated
namespace. The observer there captured 11 matching UDP/5353 packets, and
the simultaneous passive host observer captured zero. The direct host
advertising fixture refused before constructing Zeroconf.

## Prepare the inputs

Use clean checkouts with complete Git object stores at these revisions. Initialize the original
firmware's Conductor submodule for the CLI comparisons. Initialize the current
firmware's Conductor, contracts and ESP-IDF submodules and ESP-IDF's Wi-Fi
library. Actual consumer builds run in another fresh checkout under the
evidence directory.

| Environment variable | Checkout |
| --- | --- |
| `CONDUCTOR_SOURCE` | Conductor `c7d25692d5a092c5e50a9c0cef18b3d841f4769e` |
| `FIRMWARE_SOURCE` | Firmware `b199d617ccff74c3aca2d4b5bdb8bf06fb8b31f3` |
| `LEGACY_FIRMWARE_SOURCE` | Firmware `3d26eaeaecad7ae9a33a1241ec08d3eff3357b45` with Conductor `21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7` |
| `NANOPB_SOURCE` | nanopb `cad3c18ef15a663e30e3e43e3a752b66378adec1` |
| `PROTOC` | Absolute path to the executable in the unpacked protoc 33.5 distribution |

```sh
git -C "$LEGACY_FIRMWARE_SOURCE" submodule update --init -- ESP/conductor
git -C "$FIRMWARE_SOURCE" submodule update --init -- ESP/conductor ESP/esp-idf contracts
git -C "$FIRMWARE_SOURCE/ESP/esp-idf" submodule update --init -- components/esp_wifi/lib
```

Place the published files below in `ARTIFACT_DIR` (default `dist/`). Fetch each
asset by ID through the private release repository and save it with its
published filename. The gate checks all five SHA-256 values.

| File | GitHub asset ID | SHA-256 |
| --- | ---: | --- |
| `py_uma-0.1.0rc1-py3-none-any.whl` | 801138727 | `12faaeb706a55c4009aae0fc2dc44dd61a40c9369d810de09e2613963c33034b` |
| `py_uma-0.1.0rc1.tar.gz` | 801138726 | `b66eadd7324c2ad6863182203e4088ead238bf06e2fdffc23780ca42c7237ef9` |
| `py_uma-0.1.0rc1-interop.tar.gz` | 801138733 | `168cc2799bc93ae11af9db2d6a1968505d2ef7fe96f54aeb1fcf2329940e3352` |
| `uma_console-0.1.0rc2-py3-none-any.whl` | 801270205 | `36d5e185f26e50bbcc300c03892d761585089fae835d0b3a5ec9f5c1e9977b77` |
| `uma_console-0.1.0rc2.tar.gz` | 801270206 | `6c2897356c068358a0da296c6b259ffac25545a69611e5260027a6f96673ec8a` |

```sh
gh api -H 'Accept: application/octet-stream'   "repos/uma-audio/py-uma/releases/assets/$asset" > "$filename"
docker build --build-context python314=/path/to/relocatable-cpython-3.14.10 \
  -f validation/Dockerfile -t py-uma-validation:3.12.3-3.14.10 validation
```

The image needs both exact Python patch versions. Set `VALIDATION_IMAGE` to
use a locally built image with the same interpreters and tools. Preload binary
wheels for both interpreters from the core and console `requirements-dev.txt`,
plus protobuf 6.33.5 and the hash-locked firmware HIL requirements (Python
3.12.3). Set `WHEELHOUSE` to the wheel directory or a shell-quoted list of
directories. Pass the pinned native dependency directories via
`VALIDATION_CMAKE_ARGS` using `-DFETCHCONTENT_SOURCE_DIR_<NAME>=<dir>`.
Firmware's `tools/build/fetch_sources.py unpack --cache DIR --into DIR`
fetches and expands the pinned sources and prints those definitions. For
consumer runs, set `VALIDATION_PRE_COMMIT_HOME` to a dedicated absolute path
and preload the hooks from a full Conductor clone using the same image and UID.
The preload fetches dependencies without starting tests.

```sh
mkdir -p "$VALIDATION_PRE_COMMIT_HOME"
docker run --rm --user "$(id -u):$(id -g)" \
  --mount "type=bind,src=$CONDUCTOR_SOURCE,dst=/conductor,readonly" \
  --mount "type=bind,src=$VALIDATION_PRE_COMMIT_HOME,dst=$VALIDATION_PRE_COMMIT_HOME" \
  --env HOME=/tmp --env "PRE_COMMIT_HOME=$VALIDATION_PRE_COMMIT_HOME" \
  --workdir /conductor "${VALIDATION_IMAGE:-py-uma-validation:3.12.3-3.14.10}" \
  /usr/bin/python3.12 pre-commit.pyz install-hooks
```

## Physical qualification

Use the existing leased firmware research bench with two idle, standalone
inventory boards, their identified CMSIS-DAP probes and reachable bench
network interfaces. Supply both exact flashed Release ELFs with DWARF.
The bench needs OpenOCD, ARM binutils, GDB and FFmpeg. Export
`HIL_RELEASE_LEADER`, `HIL_RELEASE_FOLLOWER`, `HIL_RELEASE_LEADER_ELF` and
`HIL_RELEASE_FOLLOWER_ELF` and run `make validate-release`. Set the host
`PYTHON312` and `PYTHON314` if those pinned interpreters are outside PATH.

After the container passes, the host runs the actual provider in a fresh
runtime-only environment. The firmware supervisor independently confirms
inventory identity, image, readiness and capped volume. It measures stereo
WAV and native FLAC on both rooms' postmix DMA, the mono announcement only in
the follower, and level/mute applied by each amplifier. It records the original
operation across controller process loss, validates playback and topology
changes, stops tracked operations and verifies both restored volumes.

The physical phase is pending by request. The host-only bench tests exercise
tone discrimination, guard refusal and restoration, and lost child replies.
They provide no physical audio or hardware qualification.

## Source selection

No upstream contents moved into py-uma in J. The pinned protocol schemas,
nanopb options, C manifests, generator tests and C++ fixture are consumed
in place. The original firmware scripts remain in their archived checkout
for executable CLI comparison. The published package inputs and firmware
notice are unchanged. The firmware bench additions remain with their physical
guards, identity data and SWD tools. Row I records the ten retired HIL cases
and their replacement checks. J adds eleven host-only firmware checks.

## Host result

The 2026-11-27 run at py-uma
`44cd8107feb01de6aa51e479d925b75008af6c0f` passed `make validate` in the
loopback-only image with Python 3.12.3 and 3.14.10. Each interpreter passed
207 core tests and two subtests, 35 Conductor adapter cases including eight
native exchanges at each of protobuf 7.36.2 and 6.33.5, and 45 installed
console cases including the Textual Pilot and legacy executable comparisons.
The 15 shared device cases, six full-fixture bridge-state cases and four
portable HIL checks also passed on each interpreter. Ruff and mypy passed.
Both runtime-only environments ran the installed-wheel provider smoke and
the README example outside the checkout against two isolated UDP peers.
Each direct build and offline sdist rebuild matched the published hashes.

The host fixture was built from Conductor `21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7`
using GNU C++ 13.3.0. The release check used libprotoc 33.5 and the nanopb
revision above. The wheel and sdist versions and hashes are recorded above.

## Consumer result

The 2026-11-27 run at py-uma
`04c2a4af45241fa974c818adaf3846550edb0d48` passed
`make validate-consumers` in the same isolated Docker image. The image
manifest is `sha256:8f6ee11fc14f598c47f66384af05dc07cc87f6612f764ae5f58e07830df293d8`.
The run checked out the firmware, Conductor, contracts, ESP-IDF and Wi-Fi
gitlinks afresh and installed the hash-locked core wheel.

- Conductor passed all 600 CTests, including the published Python archive's
  35 cases and all eight exchanges with the fixture built from the
  source under test. The sorted CTest IDs retain SHA-256
  `92c88ccff4fd3a405d05e639e782bd2087d62e4d623f0fff1a8b60b8c74fe540`.
- The bridge passed its native suite and all 23 ingress cases. The twelve
  migrated device tests passed from the installed wheel, and the independent
  firmware `Spkr.hpp` log-ID assertion passed.
- All 1,512 HIL host cases passed. All-tier collection returned 1,779 cases.
  The sorted host and all-tier selections have SHA-256
  `1d97bdac33b6f3b53c52fad00bf4892b5d1f4fdd973f634532350f988178c2e3` and
  `bac1b8e3a4414e97f1f17e9382ce0d1a553180ef9519e0b27e3a625a9dff4a7f`.
  The comparison to A recovered both original digests after reversing the
  ten mapped removals and eleven new bench cases.
- Both canonical Python bindings and upstream C outputs regenerated byte
  for byte with protoc 33.5 and pinned nanopb. Both native generator checks
  and active-reference scans passed.

Physical IDs, flashed versions, PCM, positions and restored-state evidence
remain pending on the two-speaker bench.
