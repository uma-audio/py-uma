# Uma Console

Terminal controls and diagnostic capture for Uma speakers. Requires Python 3.12
or later and firmware with Conductor audio v4 and control v1.

## Install from this checkout

The `uma-console` package depends on the matching `py-uma` library and Textual.
From the py-uma repository root, install both local projects together.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -e . -e ./tools/uma_console
```

Run `uma-console`. The left pane lists discovered speakers and shows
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
- **Voice Assistant** shows the physical microphone privacy switch, voice
  connection status, recent wakes and a live peak meter.

Media URLs must be directly reachable from the speaker. Use stereo 48 kHz
16-bit native FLAC or PCM WAV for music and mono 48 kHz 16-bit PCM WAV for
announcements. Use direct HTTP(S) URLs up to 1200 ASCII bytes without credentials,
fragments or redirects.

## Voice Assistant

Select an online speaker and open **Voice Assistant**. Only one voice client can
connect, so disconnect Home Assistant or any other listener first. Use a trusted
LAN because microphone audio travels unencrypted. **Start listening** is available
when the speaker advertises voice and reports microphone privacy off.

Each wake starts up to ten seconds of audio, including buffered speech from the
wake block. **Accept delay** defaults to 0 ms. Set it before starting, for example
to 2000 ms, to hear the speech buffered in ESP32 PSRAM in a recording. The input
accepts 0–4999 ms. Allow for network latency within the speaker's five-second
acceptance window.

Recording is off by default. Check **Record WAVs in current directory** before
starting to save a separate 16 kHz mono 16-bit PCM WAV for each wake that
delivers audio. The history shows the filename and duration when the session
ends. Stopping early saves only the audio already received.

**Stop**, changing speakers, leaving the tab or quitting releases the voice
connection. The console also disconnects if privacy turns on, its reading is
unknown or the speaker feed is lost. Recording resets when disconnected.
Start listening again explicitly to resume.

## Script commands

```text
uma-device-control HOST ACTION [--port PORT] [--node-id HEX] [OPTIONS]
uma-conductor-monitor HOST [--port PORT] [--json]
uma-audio-trace HOST [HOST ...] [--duration SECONDS] [--interval-ms MS]
uma-bridge-state [ADDRESS]
```

- `uma-device-control --help` lists actions and options for Bluetooth pairing and
  bonds, naming, restart and reset, Wi-Fi clear, log levels, update checks,
  media and native speaker controls. Each command prints a JSON reply on success.
  Set `--node-id` to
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

## Native speaker commands

```sh
uma-device-control kitchen.local speaker-info
uma-device-control kitchen.local player-state
uma-device-control kitchen.local player-command --player-action set_volume --volume 0.25
uma-device-control kitchen.local player-command --player-action set_muted --no-muted
```

Copy `speaker_info.catalog_revision` into `revision` exactly as printed. JSON
represents this 64-bit value as a decimal string. Start with cursor zero and
repeat with each `next_cursor` until it is zero. Set `selector_id` to a
`SELECT` feature's numeric ID from those pages. Check its ordered choices
before sending the first choice (index zero).

```sh
uma-device-control kitchen.local feature-page --catalog-revision "$revision" --cursor 0
uma-device-control kitchen.local set-feature --catalog-revision "$revision" \
    --feature-id "$selector_id" --choice 0
```

A successful write means accepted. Check applied values with
`UmaClient.watch_speaker`. On `stale_catalog`, restart discovery and check
the new choices. Use `--node-id HEX` to verify the speaker before each write.
Native `play_url` and `announce` take `--url` without `--id` or `--gain`.
Use a trusted LAN since control packets carry the URL in clear text.

## Test

Test the installed CLI and Python modules against simulated speakers. Run in a
loopback-only network with `CONDUCTOR_CONTROL_FIXTURE` set to the native test
executable. From the repository root, build and install both wheels together
in a fresh environment.

```sh
python -m pip install -r tools/uma_console/requirements-dev.txt
python -m build --wheel --no-isolation
python -m build --wheel --no-isolation tools/uma_console
python -m pip install dist/py_uma-0.1.0rc4.dev4-py3-none-any.whl \
    tools/uma_console/dist/uma_console-0.1.0rc4.dev4-py3-none-any.whl
PYTHONPATH="$PWD:$PWD/tests" python -m pytest tools/uma_console/tests
```

## Source and notices

The CLI adapters retain behavior from `tools/cli/conductor_monitor.py` at
Conductor `21239c86647ca47f5045d73ca5b1f9b8e8b0d7e7` and these paths at firmware
`3d26eaeaecad7ae9a33a1241ec08d3eff3357b45`:

- `ESP/esp32-comms-bridge/tools/device_control.py`
- `tools/hil/audio_trace.py` and `tools/hil/hil/audio_http.py`
- `tools/hil/bridge_state.py`

The console is licensed under the [Apache License 2.0](LICENSE).
