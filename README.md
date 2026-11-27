# py-uma

Python 3.12+ library for local control of Uma speakers. Install the core wheel
into the provider environment with `python -m pip install ./py_uma-*.whl`.
Use one async `UmaClient` context per controller and persist its
`installation_id` to identify the same installation across restarts. The
client discovers compatible speakers via DNS-SD. Use its stable node IDs to
address speakers. For a manual connection, pass an `Endpoint` with the
speaker's IPv4 address or hostname and control port.

## Provider example

This coroutine takes IDs of two discovered speakers and URLs reachable from
the speakers. It groups the speakers, sends music through the follower ID,
plays an announcement in the follower's room, and restores standalone
playback topology on exit.

```python
import asyncio
from contextlib import aclosing

from py_uma import Availability, UmaClient


async def play_rooms(leader_id, follower_id, track_url, clip_url):
    async with UmaClient() as uma:
        async with aclosing(uma.watch_nodes()) as updates:
            async for nodes in updates:
                ready = {
                    node.node_id for node in nodes
                    if node.availability is Availability.ONLINE and node.role is not None
                }
                if {leader_id, follower_id} <= ready:
                    break

        await uma.join(follower_id, leader_id)
        try:
            music = await uma.play_music(follower_id, track_url)
            try:
                await uma.set_volume(follower_id, level=0.25)
                announcement = await uma.announce(follower_id, clip_url, gain=75)
                try:
                    async with asyncio.timeout(125):
                        while True:
                            status = await uma.media_status(announcement)
                            if status.state.terminal:
                                return status
                            await asyncio.sleep(0.1)
                finally:
                    await uma.stop_media(announcement)
            finally:
                await uma.stop_media(music)
        finally:
            await uma.leave(follower_id)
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
readback. Replacing music in the same client stops its tracked music before
sending another start. After creating a new client, use the saved handle to
confirm the previous stop before submitting a replacement.

`CommandRejected` carries the wire Ack status, device error and associated
operation for definitive refusals. An unknown or evicted media ID is a failed
Ack with device error 261. On an ambiguous start, the client queries its
original target by operation ID. If confirmation fails, `CommandUncertain`
carries the operation handle so the provider can query that speaker later.

## Development

`python -m pip install -r requirements-dev.txt` installs the pinned host tools.
Run `make validate` for lint, type and host tests. The optional operator console
has separate packaging. Its core operator API is `py_uma.device_control`.
Canonical protocol schemas and the native interoperability fixture live in the
source repositories recorded in `py_uma/_generated/source-pins.toml`.
