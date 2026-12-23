# py-uma

`py-uma` is a Python 3.12+ library for discovering and controlling Uma speakers
on your local network. Use `py_uma.UmaClient` to read speaker state, adjust
volume, form groups, play media and watch diagnostics.

## Install the Python library

From the repository root, install the library in a fresh environment.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
```

To read a speaker's player state, replace `kitchen.local` with its address.

```python
import asyncio

from py_uma import Endpoint, UmaClient


async def main():
    async with UmaClient(discover=False) as uma:
        speaker = await uma.connect(Endpoint("kitchen.local"))
        print(await uma.player_state(speaker.node_id))


asyncio.run(main())
```

The [operator console](#operator-console) is a separate, optional package.

Use firmware with the
[native speaker protocol](https://github.com/uma-audio/firmware/blob/ddc7b9eaa73f6d59758801b73445cf711172544b/ESP/esp32-comms-bridge/docs/speaker-control.md).
DNS-SD discovery requires Conductor audio v4 (`v=4`) and control v1 (`cv=1`).
It reads the audio port from SRV and the control port from TXT `ctl`. A
conflicting version for the same speaker and control address disables that
route, including manual entries, until the record changes or expires.

For a manual connection, pass an `Endpoint` with the speaker's IPv4 address
or hostname and control port. Include `audio_port` for a manual group leader.
The client checks the control header and state on manual and discovered
connections. Speakers check the audio header when joining a group.

Use one async `UmaClient` context per controller and persist its
`installation_id` across restarts. Address speakers by stable node ID.

## Native speaker control

```python
from contextlib import aclosing

from py_uma import Endpoint, PlayerAction, UmaClient


async def inspect_speaker(host: str, node_id: int):
    async with UmaClient(discover=False) as uma:
        await uma.connect(Endpoint(host), expected_node_id=node_id)
        async with aclosing(uma.watch_speaker(node_id)) as samples:
            sample = await anext(samples)
            info = sample.catalog.info
            print(info.manufacturer, info.model, info.player_actions, info.formats)
            print(sample.player)
            for key, feature in sample.catalog.features.items():
                print(key, sample.values[key], feature.unit, feature.choices)


async def set_controls(uma: UmaClient, node_id: int):
    catalog = await uma.speaker_catalog(node_id)
    if "panel_heater" in catalog.features:
        await uma.set_feature(node_id, "panel_heater", "off", catalog=catalog)
    if PlayerAction.SET_VOLUME in catalog.info.player_actions:
        await uma.player_command(node_id, PlayerAction.SET_VOLUME, volume=0.25)
    return await uma.player_state(node_id)
```

`speaker_info` reads capabilities alone. `speaker_catalog` follows every page
for one revision. `watch_speaker` shares the device subscription, refreshes the
catalog on revision changes and yields complete samples at about 1 Hz. A denied
feed or a timeout without a fresh sample raises `NodeUnavailable`. Identify a
feature by node ID and key. An absent key means unsupported hardware, while
`None` means an advertised feature has no current reading. Zero, `False` and
the first choice are real values.

`feature.quantity` describes what a numeric sensor reports, such as
`Quantity.TEMPERATURE`. It is independent of the `measurement` flag. Sensors
with unspecified or unrecognized quantities have `feature.quantity` set to `None`.

`set_feature` accepts a selector token or zero-based index. It can fetch the
catalog if omitted. A write returns `SpeakerResult.ACCEPTED` once queued.
Use later samples for the applied choice. On `CommandRejected`, inspect
`status`, `device_error` and `speaker_result`. For `SpeakerResult.STALE_CATALOG`,
read a new catalog and check the choices before preparing another write. The
client never replays an index against a new revision.

On packet loss or `BUSY`, the client retries the same request ID within the
deadline. After a retry, a delayed or duplicate `BUSY` can belong to an earlier
attempt. Without a definitive reply the async API raises `CommandUncertain`
and the synchronous API reports a timeout. Check state before repeating an
action such as a volume step.

| `PlayerAction` | Arguments and effect on the addressed speaker |
| --- | --- |
| `PLAY`, `PAUSE` | Firmware routes transport to the current publisher. |
| `STOP` | Stops local music and announcements, including provider operations. Requests pause for a remote publisher or another selected input. |
| `STOP_ANNOUNCEMENT` | Ends only the local announcement. |
| `SET_VOLUME`, `SET_MUTED` | Pass `volume=` in [0, 1] or `muted=` with an explicit boolean. |
| `VOLUME_UP`, `VOLUME_DOWN` | Adjust local volume by one 0.05 step. |
| `PLAY_URL`, `ANNOUNCE` | Pass `url=` using the formats below. The addressed member offers music to its group. Announcements play locally. |

Use `watch_nodes` for fast volume, mute, publisher and track updates.
`NodeSnapshot.publisher_id`, `publisher_instance` and
`publisher_source` identify the publishing speaker, stream and input.
`uma.active_source(node_id)` returns the publisher's source and capabilities,
or `None` if the latest snapshots cannot identify it. Use `source_action` with
`SourceAction.PLAY`, `PAUSE`, `NEXT` or `PREVIOUS` from any group member.
Forwarded skips require a track change on the same stream. A source without
track metadata can accept the skip while the client raises `CommandUncertain`.
Check playback before retrying.

For short transitions such as announcements, `player_state` can be polled every
250 ms. Give writes priority. Native URL actions have no operation ID or
history. A new accepted request of the same kind replaces the previous native
request. Active provider operations take precedence. For operation tracking,
use the provider API below. Control packets carry URLs in clear text, so use
a trusted LAN and keep signed URLs out of logs.

## Native voice

`SpeakerInfo.voice_port` is the TCP port for voice, or zero when unavailable.
`SpeakerSnapshot.microphone_privacy` is `True` when the physical switch mutes
the microphones and `None` if the speaker has no current switch reading.
Subscribe only while privacy is explicitly `False`. Cancel the listening task
on a missing reading, privacy change or lost speaker feed.

```python
from py_uma import VoiceRun


async def on_wake(run: VoiceRun):
    print(run.wake_word)
    async for pcm in run.audio():
        if await recognizer.feed(pcm):
            run.stop()
    # Play any reply with uma.announce and wait for its terminal media_status.


await uma.listen_voice(node_id, on_wake)
```

The speaker accepts one voice client. Reading the first chunk accepts the wake
and starts the unencrypted 16 kHz mono S16LE stream. Return without reading to
decline. `run.stop()` stops capture while the handler prepares its reply.
Returning releases the run. A speaker abort or disconnection cancels the handler.
The optional `on_connected` callback runs once after the speaker confirms the
subscription. Back off before retrying a failed connection.

Once connected, call `await uma.request_voice_input(node_id)` from another
task to wake that speaker. The same handler receives a run with an empty
`wake_word`. The call returns when the speaker confirms the wake. A busy
speaker or a refusal raises `CommandRejected`, and no response within two
seconds raises `CommandUncertain`. Cancelling a pending request or timing it
out prevents a late response from starting capture.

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
        announcement = await uma.announce(follower_id, clip_url, gain=35)
        cleanup.push_async_callback(uma.stop_media, announcement)
        async with asyncio.timeout(125):
            while True:
                status = await uma.media_status(announcement)
                if status.state.terminal:
                    return status
                await asyncio.sleep(0.1)
```

## Single-speaker groups

Call `await uma.set_single_speaker(leader_id, True)` on an ordinary group.
Its leader becomes the room representative. `NodeSnapshot.single_speaker` stays
true on every bonded device even while another room leads playback. Each
`NodeSnapshot.topology` lists the saved members and current playback leader.
On a leader, group the physical `playback` entries by `representative` (or
`node_id` for a standalone) to show one control per room. `free_slots` counts
unreserved physical places.

Read `topology.group_name` on the playback leader and `topology.bond_name` on
the bond representative, even while that room follows another leader. One
speaker can report both. An absent custom name reads as `None`.

With the synchronous `py_uma.conductor` client, watch the owner with
`PLAYER_TOPICS` and use its current topology revision. For example, pass
`*command_set_group_name("bond", topology.revision, "Living Room")` to
`ControlClient.command` after the address and control port. Use `"playback"`
for a group. Names allow 31 UTF-8 bytes after trimming. An empty string clears
the name. An `ok` acknowledges runtime acceptance. Confirm the value in
`Subscription.topology` and review any changes before retrying a stale edit.

Use `await uma.join(representative_id, playback_leader_id)` to move the room.
The destination can be a standalone speaker, another representative or an
existing playback leader. The speakers complete the join even after the
client disconnects. The client waits for the matching operation to succeed.
After a timeout, refresh the topology before sending another edit.

Use `set_volume` on any bonded member to adjust shared level and mute.
`set_group_volume` scales the playback group while keeping rooms muted.
`await uma.leave(representative_id)` detaches a visiting room.
`await uma.leave(playback_leader_id)` dissolves multiroom playback.
Both keep the bonds intact. Use `await uma.unpair(representative_id)`
to release a bond, or `await uma.release_orphan(member_id)` to release one
disconnected member when its representative is unavailable. On an independent
bond `set_single_speaker(leader_id, False)` restores ordinary grouping.

## Playout latency

`Source.latency_ms` reports the configured latency of a local input.
`NodeSettings.latency_ms` is the shared value or `None` if inputs differ or
none are reported. Calling `await uma.set_settings(node_id, NodeSettings(latency_ms=200))`
updates every local input on that speaker, including on a follower. Each
input uses the new value from its next segment. The client sends separate
commands, so check the individual settings if a write fails. Each input
accepts 50 ms up to the speaker's playout limit, at most 65535 ms.

## Network media

The speaker fetches a direct HTTP or HTTPS URL of up to 1200 ASCII bytes.
Percent-encode non-ASCII path and query bytes. URLs must omit credentials and
fragments, and the origin must serve media without redirects. The client
preserves signed paths and queries byte for byte. Supply stereo 48 kHz, 16-bit
native FLAC or PCM WAV for music and mono 48 kHz, 16-bit PCM WAV for
announcements. The provider owns track selection, transcoding and seeking.
Announcements can play alongside music. Set `gain` to an absolute volume from
0 to 100, or omit it to use the speaker's local volume at playback start.
The clip keeps that level as music volume changes. Mute silences both.
When retrying an announcement, omit `gain` again if the first request omitted it.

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

The `uma-console` distribution depends on the matching `py-uma` library
and provides the terminal UI and four command-line tools. To install both
from this checkout, run these commands at the repository root.

```sh
python -m pip install -e . -e ./tools/uma_console
uma-console
```

See the [console guide](tools/uma_console/README.md) for manual connections,
device commands, monitoring, audio traces and bridge state.

## Development

`python -m pip install -r requirements-dev.txt` installs the pinned host tools.
Run `python -m ruff check .` and `python -m mypy` from the checkout root.
Run `python -m pytest` in a loopback-only network with
`CONDUCTOR_CONTROL_FIXTURE` set to the current native test executable.
See the [schema check](validation/python-binding-check.md) for regeneration
and [checkout validation](validation/README.md) to build and test both packages.

Use `py_uma.conductor` for
synchronous Conductor control, `py_uma.device_state` to decode bridge state,
and `py_uma.device_control` for operator commands.
Canonical protocol schemas and the native interoperability fixture live in the
source repositories recorded in `py_uma/_generated/source-pins.toml`.

## License

Copyright 2026 x-tech UG (haftungsbeschränkt).

The Python library, generated protocol bindings, and operator console in this
repository are licensed under the [Apache License 2.0](LICENSE).
