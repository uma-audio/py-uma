"""Provider media behavior over the reviewed UDP transport."""

import asyncio
from collections import OrderedDict
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress
from dataclasses import dataclass

import pytest
from test_transport import CLIENT_ID, NODE_ID, OTHER_ID, Peer

from py_uma import (
    AckStatus,
    Availability,
    CommandRejected,
    CommandUncertain,
    MediaKind,
    MediaOperation,
    MediaState,
    NodeUnavailable,
    Role,
    UmaClient,
    conductor,
    device_control,
)
from py_uma._generated import bridge_device_pb2 as bridge
from py_uma._generated import conductor_control_pb2 as wire

URL = "https://player.local:8097/track.flac?signature=a%2Fb%3D"
CLIP = "http://player.local/clip.wav"


@dataclass
class Operation:
    action: str
    url: str
    gain: int | None
    state: str = "accepted"
    position: int = 0
    error: str = ""
    stopping_polls: int = 0


class MediaBoard:
    """Firmware-contract fixture with two independent workers and eight history slots."""

    def __init__(self):
        self.history = OrderedDict()
        self.executions = []
        self.starts = []
        self.terminal_readbacks = []
        self.refusal = None
        self.before_action = None
        self.stop_polls = 2

    def handle(self, speaker, command):
        action = command.WhichOneof("action")
        request = getattr(command, action)
        is_start = action.startswith("play_")
        identifier = request.id if is_start else request
        self.executions.append((action, identifier))
        if self.before_action is not None:
            self.before_action(speaker, action)
        if self.refusal is not None:
            return self.refusal
        op = self.history.get(identifier)

        if is_start:
            gain = (
                request.gain if action == "play_announcement" and request.HasField("gain") else None
            )
            if op is not None:
                if (op.action, op.url, op.gain) != (action, request.url, gain):
                    return self.error(259)
            else:
                if action == "play_music" and speaker.leader_id != speaker.node_id:
                    return wire.ACK_STATUS_NOT_LEADER, bridge.DeviceReply(error=259)
                if any(
                    entry.action == action
                    and entry.state not in ("finished", "failed", "cancelled")
                    for entry in self.history.values()
                ):
                    return self.error(259)
                if len(self.history) >= 8:
                    oldest_completed = next(
                        key
                        for key, value in self.history.items()
                        if value.state in ("finished", "failed", "cancelled")
                    )
                    del self.history[oldest_completed]
                op = self.history[identifier] = Operation(action, request.url, gain)
                self.starts.append(identifier)
        elif op is None:
            return self.error(261)
        elif action == "media_pause":
            op.state = "paused"
        elif action == "media_resume":
            op.state = "rendering"
        elif action == "media_stop" and op.state not in ("cancelled", "finished", "failed"):
            op.state = "stopping"
            op.stopping_polls = self.stop_polls
        elif action == "media_status":
            if op.state == "stopping":
                op.stopping_polls -= 1
                if op.stopping_polls <= 0:
                    op.state = "cancelled"
                    self.terminal_readbacks.append(identifier)
            elif op.action == "play_announcement" and op.state == "rendering":
                op.state = "finished"
            elif op.state == "accepted":
                op.state = "buffering"
            elif op.state == "buffering":
                op.state = "rendering"
        return wire.ACK_STATUS_OK, bridge.DeviceReply(
            media_status=bridge.MediaStatus(
                state=op.state,
                position_frames=op.position,
                error=op.error,
            )
        )

    @staticmethod
    def error(code):
        return wire.ACK_STATUS_FAILED, bridge.DeviceReply(error=code)


class MediaPeer(Peer):
    def __init__(self, node_id, *, board=None):
        super().__init__(node_id)
        self.leader_id = node_id
        self.board = board if board is not None else MediaBoard()
        self.sequence = 0
        self.clients = {}
        self.last_rpc = {}
        self.omit_acks = set()
        self.busy_announcements = 0
        self.wire_requests = []
        self.update_requested = asyncio.Event()
        self.update_keepalive = asyncio.Event()
        self.admin = False
        self.online = True
        self.send_state = True

    async def serve(self):
        sender_required = not self.admin
        while True:
            packet, address = await asyncio.get_running_loop().sock_recvfrom(self.sock, 2048)
            if not self.online:
                continue
            kind, sender, payload = conductor.decode_header(packet)
            assert not sender_required or sender == CLIENT_ID
            if kind == conductor.SUBSCRIBE:
                request = wire.Subscribe.FromString(payload)
                if address in self.clients and self.update_requested.is_set():
                    self.update_keepalive.set()
                self.clients[address] = request.topics
                self.accept(address, request.session, topics=request.topics)
                if self.send_state:
                    self.publish()
            elif kind == conductor.COMMAND:
                request = wire.Command.FromString(payload)
                assert request.WhichOneof("kind") == "application"
                self.wire_requests.append(request)
                action = bridge.DeviceCommand.FromString(request.application)
                action_name = action.WhichOneof("action")
                if action_name == "play_announcement" and self.busy_announcements:
                    # The endpoint refuses this copy without executing or caching it.
                    self.busy_announcements -= 1
                    self.ack(address, request.request_id, status=wire.ACK_STATUS_BUSY)
                    continue
                if action_name == "check_for_updates":
                    self.update_requested.set()
                    if not self.update_keepalive.is_set():
                        continue
                    status, reply = (
                        wire.ACK_STATUS_OK,
                        bridge.DeviceReply(
                            update_check=bridge.UpdateCheck(
                                status=bridge.UPDATE_CHECK_NO_NEW_UPDATE
                            )
                        ),
                    )
                else:
                    cached = self.last_rpc.get(address)
                    if cached is not None and request.request_id == cached[0]:
                        assert cached[1] == packet
                        status, reply = cached[2:]
                    else:
                        status, reply = self.board.handle(self, action)
                        self.last_rpc[address] = (request.request_id, packet, status, reply)
                if action_name not in self.omit_acks:
                    self.send(
                        address,
                        conductor.ACK,
                        wire.Ack(
                            request_id=request.request_id,
                            status=status,
                            revision=self.sequence,
                            application=reply.SerializeToString(),
                        ),
                    )
            elif kind == conductor.UNSUBSCRIBE:
                self.clients.pop(address, None)
                self.last_rpc.pop(address, None)

    def publish(self):
        self.sequence += 1
        for address, topics in self.clients.items():
            state = wire.State(sequence=self.sequence, revision=self.sequence)
            if topics & conductor.TOPICS["node"]:
                state.node.CopyFrom(
                    wire.Node(
                        leader_id=self.leader_id,
                        single_speaker=False,
                        sink_channels=2,
                        role=wire.ROLE_LEADER
                        if self.leader_id == self.node_id
                        else wire.ROLE_FOLLOWER,
                        subscribed=self.leader_id != self.node_id,
                    )
                )
            if topics & conductor.TOPICS["now_playing"]:
                state.now_playing.SetInParent()
            if topics & conductor.TOPICS["sources"]:
                state.sources.SetInParent()
            if topics & conductor.TOPICS["group"]:
                state.group.SetInParent()
            self.send(address, conductor.STATE, state)


class MediaLan:
    def __init__(self, stack, client):
        self.stack = stack
        self.client = client
        self.speakers = {}

    def start(self, node_id, *, board=None):
        speaker = self.stack.enter_context(MediaPeer(node_id, board=board))
        old = self.speakers.get(node_id)
        if old is not None:
            old.online = False
        self.speakers[node_id] = speaker
        task = asyncio.create_task(speaker.serve())
        self.stack.push_async_callback(self.stop, task)
        return speaker

    async def add(self, node_id, *, board=None):
        previous = self.client._directory.observe(node_id)
        speaker = self.start(node_id, board=board)
        await self.client.connect(speaker.endpoint, expected_node_id=node_id, timeout=5)
        # An alternate address may have sent State before becoming the current
        # route. Wait for its first State after the registry has routed to it.
        await self.client._directory.wait_for(
            node_id,
            after=previous.generation if previous is not None else 0,
            predicate=lambda observation: (
                observation.snapshot.endpoint == speaker.endpoint
                and (previous is None or observation.watch != previous.watch)
            ),
            timeout=5,
        )
        return speaker

    @staticmethod
    async def stop(task):
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def wait_node(client, node_id, predicate):
    async with asyncio.timeout(5), aclosing(client.watch_nodes()) as changes:
        async for snapshots in changes:
            for node in snapshots:
                if node.node_id == node_id and predicate(node):
                    return node
    raise AssertionError("client closed while waiting for speaker state")


@asynccontextmanager
async def lan():
    async with AsyncExitStack() as stack:
        client = await stack.enter_async_context(
            UmaClient(discover=False, installation_id=CLIENT_ID)
        )
        network = MediaLan(stack, client)
        yield client, await network.add(NODE_ID), await network.add(OTHER_ID), network


@pytest.mark.asyncio
async def test_routing_refreshes_once_and_announcement_remains_physical():
    async with lan() as (client, first, second, _):
        # Change the device without publishing. The freshest client view is still standalone.
        first.leader_id = second.node_id
        music = await client.play_music(first.node_id, URL, operation_id="track", timeout=2)
        assert music == MediaOperation(second.node_id, "track", MediaKind.MUSIC)
        assert first.board.executions == [("media_status", "track"), ("play_music", "track")]
        assert second.board.starts == ["track"]
        clip = await client.announce(first.node_id, CLIP, gain=0, operation_id="clip")
        assert clip == MediaOperation(first.node_id, "clip", MediaKind.ANNOUNCEMENT)
        assert first.board.history["clip"].gain == 0
        assert (await client.media_status(music)).state is MediaState.BUFFERING
        assert (await client.media_status(clip)).state is MediaState.BUFFERING
        assert (await client.media_status(music)).state is MediaState.RENDERING
        assert (await client.media_status(clip)).state is MediaState.RENDERING
        assert (await client.media_status(clip)).state is MediaState.FINISHED
        assert (await client.media_status(music)).state is MediaState.RENDERING

        assert (await client.pause_music(music)).state is MediaState.PAUSED
        assert (await client.resume_music(music)).state is MediaState.RENDERING
        with pytest.raises(ValueError, match="music operation"):
            await client.pause_music(clip)
        assert (await client.stop_media(music)).state is MediaState.CANCELLED
        assert (await client.stop_media(clip)).state is MediaState.FINISHED


@pytest.mark.asyncio
@pytest.mark.parametrize("occupied", [False, True])
async def test_busy_announcement_retries_the_same_rpc_until_a_definitive_reply(occupied):
    async with lan() as (client, first, second, _):
        first.busy_announcements = 2
        if occupied:
            first.board.history["current"] = Operation("play_announcement", CLIP, 35)

        def delayed_busy(peer, action):
            # A duplicate BUSY may arrive just before the final Ack for the same ID.
            if action == "play_announcement":
                peer.ack(
                    next(iter(peer.clients)),
                    peer.wire_requests[-1].request_id,
                    status=wire.ACK_STATUS_BUSY,
                )

        first.board.before_action = delayed_busy
        start = client.announce(first.node_id, CLIP, gain=35)
        if occupied:
            with pytest.raises(CommandRejected) as refused:
                await start
            assert (refused.value.status, refused.value.device_error) == (AckStatus.FAILED, 259)
            assert first.board.starts == []
        else:
            clip = await start
            assert first.board.starts == [clip.operation_id]
            assert first.board.history[clip.operation_id].gain == 35
        assert first.wire_requests == [first.wire_requests[0]] * 3
        assert len(first.board.executions) == 1
        assert not second.wire_requests


@pytest.mark.asyncio
async def test_busy_announcement_preserves_time_for_status_readback():
    async with lan() as (client, first, _, _):
        first.busy_announcements = 100
        with pytest.raises(CommandUncertain) as unresolved:
            await client.announce(first.node_id, CLIP, timeout=0.7)
        operation = unresolved.value.operation
        assert first.board.executions == [("media_status", operation.operation_id)]
        assert first.board.starts == []
        assert len(first.wire_requests) >= 3
        assert all(rpc == first.wire_requests[0] for rpc in first.wire_requests[:-1])


@pytest.mark.asyncio
async def test_ambiguous_start_queries_original_acceptor_despite_leader_change():
    async with lan() as (client, first, second, _):
        first.omit_acks.add("play_music")

        def change_leader(peer, action):
            if action == "media_status" and "same" in peer.board.history:
                peer.leader_id = second.node_id
                peer.publish()

        first.board.before_action = change_leader
        music = await client.play_music(first.node_id, URL, operation_id="same", timeout=0.7)
        assert music.node_id == first.node_id
        assert first.board.executions == [
            ("media_status", "same"),
            ("play_music", "same"),
            ("media_status", "same"),
        ]
        submit_id = next(
            packet.request_id
            for packet in first.wire_requests
            if bridge.DeviceCommand.FromString(packet.application).HasField("play_music")
        )
        assert len([cmd for cmd in first.wire_requests if cmd.request_id == submit_id]) > 1
        assert second.board.executions == []


@pytest.mark.asyncio
async def test_unresolved_start_is_never_replayed_and_blocks_replacement_until_confirmed():
    async with lan() as (client, first, second, _):
        first.omit_acks.update(("play_music", "media_stop"))

        def lose_readbacks_after_submission(peer, action):
            if action == "play_music":
                peer.omit_acks.add("media_status")

        first.board.before_action = lose_readbacks_after_submission
        with pytest.raises(CommandUncertain) as lost:
            await client.play_music(first.node_id, URL, operation_id="old", timeout=0.38)
        operation = lost.value.operation
        assert operation == MediaOperation(first.node_id, "old", MediaKind.MUSIC)
        first.leader_id = second.node_id
        first.publish()
        with pytest.raises(CommandUncertain):
            await client.play_music(first.node_id, URL, operation_id="old", timeout=0.25)
        with pytest.raises(CommandUncertain):
            await client.play_music(first.node_id, URL, operation_id="replacement", timeout=0.3)
        assert first.board.starts == ["old"]
        assert second.board.starts == []

        first.omit_acks.clear()
        first.board.before_action = None
        replacement = await client.play_music(first.node_id, URL, operation_id="replacement")
        assert replacement.node_id == second.node_id
        assert first.board.terminal_readbacks == ["old"]
        assert second.board.starts == ["replacement"]


@pytest.mark.asyncio
async def test_explicit_stop_after_reconnect_and_concurrent_replacements_across_aliases():
    async with lan() as (client, first, second, network):
        first.leader_id = second.node_id
        first.publish()
        async with asyncio.timeout(2):
            async for changes in client.watch_nodes():
                if any(
                    node.node_id == first.node_id and node.role is Role.FOLLOWER for node in changes
                ):
                    break
        old = await client.play_music(first.node_id, URL, operation_id="old")
        reconnected = await network.add(second.node_id, board=second.board)

        with pytest.raises(CommandRejected) as active:
            await client.play_music(first.node_id, URL, operation_id="occupied")
        assert active.value.device_error == 259
        assert ("media_stop", "old") not in reconnected.board.executions
        assert (await client.stop_media(old)).state is MediaState.CANCELLED

        def check_preceding_stop(peer, action):
            if action == "play_music":
                assert peer.board.terminal_readbacks == peer.board.starts

        reconnected.board.before_action = check_preceding_stop
        a, b = await asyncio.gather(
            client.play_music(first.node_id, URL, operation_id="a"),
            client.play_music(second.node_id, URL, operation_id="b"),
        )
        assert a.node_id == b.node_id == second.node_id
        assert reconnected.board.starts in (["old", "a", "b"], ["old", "b", "a"])
        assert (await client.media_status(old)).state is MediaState.CANCELLED


@pytest.mark.asyncio
async def test_media_history_and_details_remain_authoritative():
    async with lan() as (client, first, _, network):
        music = await client.play_music(first.node_id, URL, operation_id="track")
        assert await client.play_music(first.node_id, URL, operation_id="track") == music
        with pytest.raises(CommandRejected) as changed:
            await client.play_music(first.node_id, URL + "&changed=1", operation_id="track")
        assert changed.value.status is AckStatus.FAILED
        assert changed.value.detail == "conflict" and changed.value.device_error == 259
        assert changed.value.operation == music
        assert first.board.starts == ["track"]

        # Local-source takeover ends HTTP music without any controller command.
        entry = first.board.history["track"]
        entry.state, entry.error, entry.position = "failed", "source_taken_over", 2**32
        failed = await client.media_status(music)
        assert failed.state is MediaState.FAILED
        assert failed.error == "source_taken_over" and failed.position_frames == 2**32
        for index in range(8):
            clip = await client.announce(first.node_id, CLIP, operation_id=f"clip-{index}")
            await client.stop_media(clip)
        with pytest.raises(CommandRejected) as evicted:
            await client.media_status(music)
        assert evicted.value.status is AckStatus.FAILED and evicted.value.device_error == 261
        assert evicted.value.detail == "not_found"

        # The same stable node ID reconnects after reboot with empty RAM history.
        rebooted = await network.add(first.node_id)
        with pytest.raises(CommandRejected) as lost:
            await client.media_status(clip)
        assert lost.value.operation == clip and lost.value.device_error == 261
        assert rebooted.board.starts == []


@pytest.mark.asyncio
async def test_refusals_keep_device_details_and_ok_still_requires_media_result():
    async with lan() as (client, first, _, _):
        first.board.refusal = (
            wire.ACK_STATUS_FAILED,
            bridge.DeviceReply(
                error=262,
                media_status=bridge.MediaStatus(state="failed", error="no clock"),
            ),
        )
        with pytest.raises(CommandRejected) as refused:
            await client.announce(first.node_id, CLIP, operation_id="unavailable")
        assert (refused.value.status, refused.value.device_error, refused.value.detail) == (
            AckStatus.FAILED,
            262,
            "no clock",
        )
        first.board.refusal = wire.ACK_STATUS_OK, bridge.DeviceReply()
        operation = MediaOperation(first.node_id, "empty", MediaKind.MUSIC)
        with pytest.raises(CommandUncertain) as missing:
            await client.play_music(first.node_id, URL, operation_id=operation.operation_id)
        assert missing.value.status is AckStatus.OK
        assert (
            missing.value.operation == operation and missing.value.detail == "invalid media reply"
        )
        assert first.board.executions[-2:] == [("play_music", "empty"), ("media_status", "empty")]


@pytest.mark.asyncio
async def test_update_keeps_verified_udp_subscription_while_waiting_for_reply():
    with MediaPeer(NODE_ID) as speaker:
        speaker.admin = True
        task = asyncio.create_task(speaker.serve())
        try:
            async with asyncio.timeout(5):
                result = await asyncio.to_thread(
                    device_control.run,
                    speaker.endpoint.host,
                    "check-for-updates",
                    port=speaker.endpoint.control_port,
                    expected_node=f"{NODE_ID:x}",
                    timeout=0.1,
                )
            assert result["update_check"]["status"] == "UPDATE_CHECK_NO_NEW_UPDATE"
            assert speaker.update_requested.is_set() and speaker.update_keepalive.is_set()
            assert len({rpc.request_id for rpc in speaker.wire_requests}) == 1
        finally:
            await MediaLan.stop(task)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "ftp://example.com/t",
        "HTTP://example.com/t",
        "https:///t",
        "https://:80/t",
        "http://example.com:0/t",
        "http://example.com:/t",
        "http://example.com:99999/t",
        "http://example.com:no/t",
        "https://user:pass@example.com/",
        "https://@example.com/",
        "https://example.com/path#frag",
        "https://example.com/path#",
        "https://example.com/café",
        " https://example.com/",
        "https://example.com/a b",
        "https://example.com/a\t",
        "https://example.com/a\x7f",
        "https://[::1]junk:90/",
        URL.ljust(1201, "x"),
    ],
)
def test_url_validation_rejects_invalid_direct_urls(url):
    with pytest.raises(ValueError, match="media URL"):
        device_control.media_command("play-music", operation="a-B_9", url=url)


@pytest.mark.parametrize("identifier", ["", "a" * 65, "a.b", "a/b", "a b", "id\n", "ä"])
def test_id_must_match_firmware_grammar(identifier):
    with pytest.raises(ValueError, match="operation ID"):
        device_control.media_command("play-music", operation=identifier, url=URL)


@pytest.mark.asyncio
async def test_definitive_refusal_never_retries_without_new_state_or_more_than_once():
    async with lan() as (client, first, second, _):
        first.board.refusal = wire.ACK_STATUS_NOT_LEADER, bridge.DeviceReply(error=259)
        with pytest.raises(CommandRejected) as unconfirmed:
            await client.play_music(first.node_id, URL, operation_id="unconfirmed", timeout=0.2)
        assert unconfirmed.value.status is AckStatus.NOT_LEADER
        assert unconfirmed.value.operation.node_id == first.node_id
        assert second.board.executions == []

        def publish_follower(peer, action):
            if action == "play_music":
                peer.leader_id = second.node_id
                peer.publish()

        first.board.before_action = publish_follower
        second.board.refusal = wire.ACK_STATUS_NOT_LEADER, bridge.DeviceReply(error=259)
        with pytest.raises(CommandRejected) as refused:
            await client.play_music(first.node_id, URL, operation_id="once")
        assert refused.value.status is AckStatus.NOT_LEADER
        assert refused.value.operation.node_id == second.node_id
        assert [entry for entry in first.board.executions if entry[0] == "play_music"] == [
            ("play_music", "unconfirmed"),
            ("play_music", "once"),
        ]
        assert second.board.executions == [("media_status", "once"), ("play_music", "once")]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["play_music", "play_announcement"])
async def test_cancelled_inflight_start_is_confirmed_with_the_original_acceptor(action):
    async with lan() as (client, first, second, _):
        started = asyncio.Event()
        first.omit_acks.add(action)
        if action == "play_announcement":
            first.busy_announcements = 1
            submit, url = client.announce, CLIP
        else:
            submit, url = client.play_music, URL

        def set_started(peer, received):
            if received == action:
                started.set()

        first.board.before_action = set_started
        starting = asyncio.create_task(
            submit(first.node_id, url, operation_id="cancelled-call", timeout=0.8)
        )
        await asyncio.wait_for(started.wait(), timeout=1)
        starting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await starting
        first.leader_id = second.node_id
        first.publish()

        operation = await submit(first.node_id, url, operation_id="cancelled-call")
        assert operation.node_id == first.node_id
        assert first.board.executions == [
            ("media_status", "cancelled-call"),
            (action, "cancelled-call"),
            ("media_status", "cancelled-call"),
        ]
        assert second.board.executions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["url", "kind", "gain"])
async def test_lost_conflict_ack_cannot_confirm_changed_arguments(change):
    async with lan() as (client, first, _, _):
        if change == "gain":
            original = await client.announce(first.node_id, CLIP, operation_id="bound", gain=75)
        else:
            original = await client.play_music(first.node_id, URL, operation_id="bound")
        if change == "url":
            first.omit_acks.add("play_music")
            attempt = client.play_music(first.node_id, URL + "&new=1", operation_id="bound")
        else:
            first.omit_acks.add("play_announcement")
            attempt = client.announce(
                first.node_id, CLIP, operation_id="bound", gain=100, timeout=0.6
            )
        with pytest.raises(CommandUncertain, match="does not identify") as failure:
            await attempt
        assert failure.value.operation.node_id == original.node_id
        assert failure.value.operation.operation_id == original.operation_id
        assert failure.value.status is None and failure.value.device_error is None
        assert first.board.starts == ["bound"]
        assert first.board.history["bound"].gain == (75 if change == "gain" else None)
        assert first.board.history["bound"].url == (CLIP if change == "gain" else URL)


@pytest.mark.asyncio
@pytest.mark.parametrize(("gain", "changed"), [(None, 100), (100, None)])
async def test_pending_announcement_distinguishes_omitted_gain_from_full_volume(gain, changed):
    async with lan() as (client, first, _, _):

        def drop_after_submit(peer, action):
            if action == "play_announcement":
                peer.omit_acks.update(("play_announcement", "media_status"))

        first.board.before_action = drop_after_submit
        with pytest.raises(CommandUncertain) as original:
            await client.announce(first.node_id, CLIP, operation_id="clip", gain=gain, timeout=0.6)

        first.omit_acks.clear()
        with pytest.raises(CommandUncertain, match="does not identify"):
            await client.announce(first.node_id, CLIP, operation_id="clip", gain=changed)
        recovered = await client.announce(first.node_id, CLIP, operation_id="clip", gain=gain)
        assert recovered == original.value.operation
        assert first.board.starts == ["clip"]
        assert first.board.history["clip"].gain == gain


@pytest.mark.asyncio
async def test_existing_remote_id_needs_ack_to_confirm_arguments():
    async with lan() as (client, first, _, _):
        first.board.history["other-controller"] = Operation("play_announcement", CLIP, 75)
        first.omit_acks.add("play_announcement")
        with pytest.raises(CommandUncertain, match="does not identify"):
            await client.announce(
                first.node_id,
                CLIP,
                operation_id="other-controller",
                gain=100,
                timeout=0.6,
            )
        assert first.board.history["other-controller"].gain == 75
        assert first.board.starts == []


@pytest.mark.asyncio
async def test_refreshed_route_uses_selected_room_when_former_leader_joins_another_group():
    async with lan() as (client, selected, former_leader, network):
        third = await network.add(0x1919)
        selected.leader_id = former_leader.node_id
        selected.publish()
        await wait_node(client, selected.node_id, lambda node: node.role is Role.FOLLOWER)

        def regroup(peer, action):
            if action == "play_music":
                selected.leader_id = selected.node_id
                former_leader.leader_id = third.node_id
                former_leader.publish()
                selected.publish()

        former_leader.board.before_action = regroup
        operation = await client.play_music(selected.node_id, URL, operation_id="track", timeout=2)
        assert operation.node_id == selected.node_id
        assert former_leader.board.starts == []
        assert selected.board.starts == ["track"]
        assert third.board.executions == []


@pytest.mark.asyncio
async def test_music_requires_state_from_the_selected_nodes_current_watch():
    async with lan() as (client, selected, leader, network):
        selected.leader_id = leader.node_id
        selected.publish()
        await wait_node(client, selected.node_id, lambda node: node.role is Role.FOLLOWER)
        original = await client.play_music(selected.node_id, URL)
        selected.online = False
        await wait_node(
            client, selected.node_id, lambda node: node.availability is Availability.STALE
        )

        with pytest.raises(NodeUnavailable):
            await client.play_music(selected.node_id, URL)
        assert leader.board.executions == [("play_music", original.operation_id)]

        returned = network.start(selected.node_id)
        returned.send_state = False
        connecting = asyncio.create_task(
            client.connect(returned.endpoint, expected_node_id=selected.node_id)
        )
        try:
            async with asyncio.timeout(2):
                while not returned.clients:
                    await asyncio.sleep(0.01)
            assert client.get_node(selected.node_id).availability is Availability.STALE
            assert not connecting.done()
            with pytest.raises(NodeUnavailable):
                await client.play_music(selected.node_id, URL)
            assert leader.board.executions == [("play_music", original.operation_id)]
            assert returned.board.executions == []

            returned.send_state = True
            returned.publish()
            await connecting
            replacement = await client.play_music(selected.node_id, URL)
            assert replacement.node_id == selected.node_id
            assert returned.board.starts == [replacement.operation_id]
            assert (await client.media_status(original)).state is MediaState.CANCELLED
        finally:
            await network.stop(connecting)


@pytest.mark.asyncio
async def test_unconfirmed_kind_conflict_does_not_stop_the_announcement():
    async with lan() as (client, first, _, network):
        original = await client.announce(first.node_id, CLIP, operation_id="same")
        first.omit_acks.add("play_music")
        with pytest.raises(CommandUncertain):
            await client.play_music(first.node_id, URL, operation_id="same", timeout=0.6)

        reconnected = await network.add(first.node_id, board=first.board)
        new = await client.play_music(reconnected.node_id, URL, operation_id="actual-music")
        assert new.kind is MediaKind.MUSIC
        assert ("media_stop", "same") not in reconnected.board.executions
        assert (await client.media_status(original)).state is not MediaState.CANCELLED


@pytest.mark.asyncio
async def test_rebooted_watch_cannot_confirm_pending_music_by_reused_id():
    async with lan() as (client, first, _, network):
        first.omit_acks.add("play_music")

        def drop_after_submit(peer, action):
            if action == "play_music":
                peer.omit_acks.add("media_status")

        first.board.before_action = drop_after_submit
        with pytest.raises(CommandUncertain) as original:
            await client.play_music(first.node_id, URL, operation_id="reused", timeout=0.6)

        # A reboot erased old operations. Another controller used that ID for a clip.
        history = MediaBoard()
        history.history["reused"] = Operation("play_announcement", CLIP, 100)
        rebooted = await network.add(first.node_id, board=history)
        with pytest.raises(CommandUncertain, match="does not identify") as recovered:
            await client.play_music(first.node_id, URL, operation_id="reused")
        assert recovered.value.operation == original.value.operation
        assert (
            await client.media_status(original.value.operation)
        ).operation == original.value.operation
        assert rebooted.board.executions == [
            ("media_status", "reused"),
            ("media_status", "reused"),
        ]

        music = await client.play_music(first.node_id, URL, operation_id="different")
        assert music.node_id == first.node_id
        assert ("media_stop", "reused") not in rebooted.board.executions
        assert rebooted.board.history["reused"].state != "cancelled"


@pytest.mark.asyncio
async def test_evicted_id_reused_externally_needs_current_submit_ack():
    async with lan() as (client, first, _, _):
        original = await client.announce(first.node_id, CLIP, operation_id="reused", gain=50)
        first.board.history["reused"].state = "finished"
        assert (await client.media_status(original)).state is MediaState.FINISHED
        for index in range(8):
            first.board.history[f"external-{index}"] = Operation(
                "play_announcement",
                CLIP,
                100,
                state="finished",
            )
            if len(first.board.history) > 8:
                first.board.history.popitem(last=False)
        with pytest.raises(CommandRejected) as evicted:
            await client.media_status(original)
        assert evicted.value.device_error == 261

        first.board.history.popitem(last=False)
        first.board.history["reused"] = Operation("play_announcement", CLIP, 5)
        first.omit_acks.add("play_announcement")
        with pytest.raises(CommandUncertain, match="does not identify"):
            await client.announce(first.node_id, CLIP, operation_id="reused", gain=50, timeout=0.6)
        assert first.board.history["reused"].gain == 5


@pytest.mark.asyncio
async def test_authoritatively_evicted_music_is_not_stopped_after_id_reuse():
    async with lan() as (client, first, _, _):
        original = await client.play_music(first.node_id, URL, operation_id="reused")
        first.board.history["reused"].state = "finished"
        for index in range(8):
            first.board.history[f"external-{index}"] = Operation(
                "play_announcement",
                CLIP,
                100,
                state="finished",
            )
            if len(first.board.history) > 8:
                first.board.history.popitem(last=False)
        with pytest.raises(CommandRejected) as evicted:
            await client.media_status(original)
        assert evicted.value.device_error == 261
        first.board.history.popitem(last=False)
        first.board.history["reused"] = Operation("play_announcement", CLIP, 5)

        replacement = await client.play_music(first.node_id, URL, operation_id="fresh")
        assert replacement.node_id == first.node_id
        assert ("media_stop", "reused") not in first.board.executions
        assert first.board.history["reused"].state == "accepted"


@pytest.mark.asyncio
async def test_rebooted_watch_cannot_stop_a_reused_previously_acknowledged_id():
    async with lan() as (client, first, second, network):
        original = await client.play_music(first.node_id, URL, operation_id="reuse")
        history = MediaBoard()
        history.history["reuse"] = Operation("play_announcement", CLIP, 75)
        rebound = await network.add(first.node_id, board=history)

        rebound.leader_id = second.node_id
        rebound.publish()
        await wait_node(client, rebound.node_id, lambda node: node.role is Role.FOLLOWER)
        with pytest.raises(CommandUncertain) as cross_peer:
            await client.play_music(first.node_id, URL, operation_id="different-room")
        assert cross_peer.value.operation == original
        assert second.board.starts == []

        rebound.leader_id = rebound.node_id
        rebound.publish()
        await wait_node(client, rebound.node_id, lambda node: node.role is Role.STANDALONE)
        new = await client.play_music(first.node_id, URL, operation_id="same-room")
        assert new.node_id == original.node_id
        assert ("media_stop", "reuse") not in history.executions
        assert history.history["reuse"].state != "cancelled"
