# Uma Console

Terminal controls and diagnostic capture for Uma speakers. Requires Python 3.12
or later and the matching private py-uma wheel.

## Install

Use a dedicated environment for the console. Authenticate GitHub CLI with read
access to `uma-audio/py-uma`. Run this from the directory containing this README
to install the console and its pinned core wheel. [Private core wheel asset](https://api.github.com/repos/uma-audio/py-uma/releases/assets/801138727)

```sh
python3.12 -m venv .venv
wheel=py_uma-0.1.0rc1-py3-none-any.whl
(
    set -o noclobber
    gh api --hostname github.com -H 'Accept: application/octet-stream' \
        "repos/uma-audio/py-uma/releases/assets/801138727" > "$wheel"
) &&
    printf '%s  %s\n' 12faaeb706a55c4009aae0fc2dc44dd61a40c9369d810de09e2613963c33034b "$wheel" | sha256sum --check - &&
    .venv/bin/python -m pip install "./$wheel" .
```

Run `.venv/bin/uma-console`. The left pane lists discovered speakers and shows
the selected speaker's latest state. Select a speaker with the arrow keys or the
mouse. Use Tab to move between controls and Q to quit. The Speaker tab allows
manual connection by IPv4 address or hostname. The control port defaults to
4011. Supply the speaker's audio port when you want a manual endpoint to serve
as a group leader. Use `uma-console --no-discovery` for manual-only connections.

- **Speaker** sets the selected speaker's volume or mute state.
- **Group** joins the selected speaker to another speaker. Leave removes the
  selected follower or dissolves the selected leader's group. Group volume
  scales member volumes through the leader.
- **Media** plays music on the current leader or plays an announcement on the
  selected physical speaker. Select a media operation to check status or stop
  it. Music also supports pause and resume. Operations stay associated with
  the speaker that accepted them.
- **Diagnostics** opens a live feed on the selected speaker and shows its
  granted topics, resource use, clock, device parts and recent logs. Stop the
  feed to release the diagnostic topics or switch to another speaker.

Media URLs must be directly reachable from the speaker. Use stereo 48 kHz
16-bit native FLAC or PCM WAV for music and mono 48 kHz 16-bit PCM WAV for
announcements. Use direct HTTP(S) URLs up to 1200 ASCII bytes without credentials,
fragments or redirects.

## Script commands

```text
uma-device-control HOST ACTION [--port PORT] [--node-id HEX] [OPTIONS]
uma-conductor-monitor HOST [--port PORT] [--json]
uma-audio-trace HOST [HOST ...] [--duration SECONDS] [--interval-ms MS]
uma-bridge-state [ADDRESS]
```

- `uma-device-control --help` lists actions and options for Bluetooth pairing and
  bonds, naming, restart and reset, Wi-Fi clear, log levels, update checks and
  media. Each command prints a JSON reply on success. Set `--node-id` to
  verify the addressed speaker before dispatch.
- `uma-conductor-monitor` prints each resource sample in a table or as JSON
  Lines. Press Ctrl-C to end the stream.
- `uma-audio-trace` records one or more speakers as JSON Lines. By default it
  listens for Conductor UDP device samples. Use `--interval-ms` (100 or more) to
  poll the audio snapshot from Debug firmware over HTTP. Press Ctrl-C to finish
  an open-ended capture.
- `uma-bridge-state` reads a Debug build's HTTP state and prints the decoded
  JSON. The address defaults to `HIL_BRIDGE`.

```sh
. .venv/bin/activate
uma-device-control kitchen.local devices
uma-conductor-monitor kitchen.local --json
uma-audio-trace kitchen.local studio.local --duration 10
HIL_BRIDGE=kitchen.local uma-bridge-state
```

## Test

Test the installed console wheel and matching core wheel in the same isolated
environment. From the py-uma checkout root, add the checkout and its core test
fixtures to the test runner's import path. The CLI subprocesses run outside the
checkout against the installed packages. Set `CONDUCTOR_CONTROL_FIXTURE` to the
pinned native test executable. Set `UMA_LEGACY_FIRMWARE` to the pinned firmware
checkout with its pinned Conductor submodule to run the same cases with the
original scripts.

```sh
python -m pip install -r tools/uma_console/requirements-dev.txt
python -m build --no-isolation tools/uma_console
python -m pip install tools/uma_console/dist/uma_console-0.1.0rc2-py3-none-any.whl
PYTHONPATH="$PWD:$PWD/tests" python -m pytest tools/uma_console/tests
```

## Source and notices

The CLI adapters retain behavior from `tools/cli/conductor_monitor.py` at
Conductor `21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7` and these paths at firmware
`3d26eaeaecad7ae9a33a1241ec08d3eff3357b45`:

- `ESP/esp32-comms-bridge/tools/device_control.py`
- `tools/hil/audio_trace.py` and `tools/hil/hil/audio_http.py`
- `tools/hil/bridge_state.py`

The firmware notice is included in [FIRMWARE-LICENSE](FIRMWARE-LICENSE).
