# py-uma

Python 3.12+ library for local control of Uma speakers.

## Install from the private release

Sign in to GitHub CLI with `gh auth login --hostname github.com` using an account
with read access to `uma-audio/py-uma`. Set `UMA_WHEEL_ASSET_ID` and
`UMA_WHEEL_SHA256` to the wheel asset ID and SHA-256 recorded for the private
`v0.1.0rc2` prerelease. Download to a fresh directory and install in the
provider's Python environment. [GitHub release asset API](https://docs.github.com/en/rest/releases/assets#get-a-release-asset)

```sh
wheel=py_uma-0.1.0rc2-py3-none-any.whl
(
    set -o noclobber
    gh api --hostname github.com -H 'Accept: application/octet-stream' \
        "repos/uma-audio/py-uma/releases/assets/${UMA_WHEEL_ASSET_ID:?Set the release asset ID}" > "$wheel"
) &&
    printf '%s  %s\n' "${UMA_WHEEL_SHA256:?Set the wheel SHA-256}" "$wheel" | sha256sum --check - &&
    python -m pip install "./$wheel"
```

Use one async `UmaClient` context per controller and persist its
`installation_id` to identify the same installation across restarts. The
client discovers compatible speakers via DNS-SD. Use stable node IDs to address
speakers. For a manual connection, pass an `Endpoint` with the speaker's IPv4
address or hostname and control port.

## Provider example

This coroutine takes the IDs of two standalone speakers and URLs reachable
from the speakers. It groups the speakers, sends music through the follower ID
and plays an announcement in the follower's room. It stops playback, ungroups
and restores the follower's volume on exit.

```python
import asyncio
from contextlib import AsyncExitStack, aclosing

from py_uma import Availability, Role, UmaClient


async def play_rooms(leader_id, follower_id, track_url, clip_url, *, zeroconf=None):
    async with UmaClient(zeroconf=zeroconf) as uma, AsyncExitStack() as cleanup:
        async with asyncio.timeout(30), aclosing(uma.watch_nodes()) as updates:
            async for nodes in updates:
                ready = {
                    node.node_id: node for node in nodes
                    if node.availability is Availability.ONLINE
                    and node.role is Role.STANDALONE and node.volume is not None
                }
                if {leader_id, follower_id} <= ready.keys():
                    break

        volume = ready[follower_id].volume
        cleanup.push_async_callback(
            uma.set_volume, follower_id, level=volume.level, muted=volume.muted
        )
        cleanup.push_async_callback(uma.leave, follower_id)
        await uma.join(follower_id, leader_id)
        music = await uma.play_music(follower_id, track_url)
        cleanup.push_async_callback(uma.stop_media, music)

        await uma.set_volume(follower_id, level=0.25, muted=False)
        announcement = await uma.announce(follower_id, clip_url, gain=75)
        cleanup.push_async_callback(uma.stop_media, announcement)
        async with asyncio.timeout(125):
            while True:
                status = await uma.media_status(announcement)
                if status.state.terminal:
                    return status
                await asyncio.sleep(0.1)
```

## Network media

The speaker fetches a direct HTTP or HTTPS URL of up to 1200 ASCII bytes.
Percent-encode non-ASCII path and query bytes. URLs must omit credentials and
fragments, and the origin must serve media without redirects. The client
preserves signed paths and queries byte for byte. Supply stereo 48 kHz, 16-bit
native FLAC or PCM WAV for music and mono 48 kHz, 16-bit PCM WAV for
announcements. The provider owns track selection, transcoding and seeking.
Announcements use physical volume and mute, and can play alongside music.
Their optional gain ranges from 0 to 100 and defaults to 100.

`play_music` submits to the current leader. `announce` submits to the selected
physical speaker. Both return a `MediaOperation` containing its accepting node
ID, operation ID and kind. Supply an operation ID of 1–64 ASCII letters, digits,
underscores or hyphens, or let the client generate one. The firmware returns an
existing operation for identical arguments and refuses changed arguments under
the same ID. Keep the handle to query or stop the same speaker after reconnect
or group changes. Each speaker retains eight operations in RAM and evicts
completed entries first. A reboot clears the history.

`media_status` reports accepted, buffering, rendering, paused, stopping,
finished, cancelled or failed. Position is a count of 48 kHz frames. Failed
playback can include an error string. Use `pause_music` and `resume_music` for
music, and `stop_media` for either kind. Stopping waits for a terminal
readback. The client automatically stops tracked music before starting a
replacement when it can still verify the original acceptance. After a new
control session or a new client, use the saved handle to check the previous
operation and confirm any necessary stop before submitting a replacement.

`CommandRejected` carries the wire Ack status, device error and associated
operation for definitive refusals. An unknown or evicted media ID is a failed
Ack with device error 261. On an ambiguous start, the client queries its
original target by operation ID. An existing history entry identifies the ID,
so the client also needs evidence that it matches the submitted arguments.
If confirmation fails, `CommandUncertain`
carries the operation handle so the provider can query that speaker later.

## Operator console

For local development, install the repository and start the console:

```sh
python3.12 -m venv .venv
. .venv/bin/activate
pip install -e .
uma-console
```

Use arrow keys to select a speaker, Tab to move between controls, and Q to quit.
Use `uma-console --no-discovery` for manual connections. The separate
`uma-console` package also provides the console and these commands.

| Command | Purpose |
| --- | --- |
| `uma-device-control HOST ACTION …` | Run a device command over the production UDP control channel. |
| `uma-conductor-monitor HOST [--port PORT] [--json]` | Stream monitor samples as a table or JSON Lines. |
| `uma-audio-trace HOST [HOST …] [--duration S] [--interval-ms MS]` | Capture timing traces. |
| `uma-bridge-state [ADDRESS]` | Read bridge state. |

## Development

`python -m pip install -r requirements-dev.txt` installs the pinned host tools.
Run `make validate` for lint, type and host tests. Use `py_uma.conductor` for
synchronous Conductor control, `py_uma.device_state` to decode bridge state,
and `py_uma.device_control` for operator commands. The firmware HIL suite owns
bench readbacks and media fixtures.
Canonical protocol schemas and the native interoperability fixture live in the
source repositories recorded in `py_uma/_generated/source-pins.toml`.
