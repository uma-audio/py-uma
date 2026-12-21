import asyncio
import os
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from py_uma import Endpoint, conductor
from py_uma._generated import conductor_control_pb2 as pb
from py_uma._transport import AsyncTransport, GrantUpdate, LivenessUpdate, SampleUpdate, StateUpdate
from py_uma.errors import AckStatus, CommandUncertain, NodeUnavailable
from py_uma.models import Availability

CLIENT_ID = 0x12345678
NODE_ID = 0xF1C5
OTHER_ID = 0xF00D
STATE_TOPICS = conductor.STATE_TOPICS


class Peer:
    def __init__(self, node_id=NODE_ID):
        self.node_id = node_id
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.setblocking(False)
        self.endpoint = Endpoint(*self.sock.getsockname(), audio_port=4191)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.sock.close()

    async def receive(self, expected_type, *, timeout=2):
        async with asyncio.timeout(timeout):
            while True:
                packet, address = await asyncio.get_running_loop().sock_recvfrom(self.sock, 2048)
                kind, sender, payload = conductor.decode_header(packet)
                assert sender == CLIENT_ID
                if kind == expected_type:
                    return payload, packet, address

    def send(self, address, kind, message, *, sender=None):
        sender = self.node_id if sender is None else sender
        self.sock.sendto(conductor.encode(sender, kind, message.SerializeToString()), address)

    async def subscribe(self, expected_topics=STATE_TOPICS):
        payload, _, address = await self.receive(conductor.SUBSCRIBE)
        subscribe = pb.Subscribe.FromString(payload)
        assert subscribe.session
        assert subscribe.HasField("cookie") and subscribe.HasField("topics")
        assert subscribe.topics == expected_topics
        return subscribe, address

    def accept(self, address, session, *, topics=STATE_TOPICS, cookie=1, sender=None):
        self.send(address, conductor.SUBSCRIBE_REPLY, pb.SubscribeReply(
            session=session, cookie=cookie, topics=topics,
        ), sender=sender)

    def state(self, address, *, sequence=1, revision=1, name="speaker", topics=STATE_TOPICS, sender=None):
        state = pb.State(sequence=sequence, revision=revision)
        if topics & conductor.TOPICS["node"]:
            state.node.CopyFrom(pb.Node(name=name, leader_id=self.node_id, sink_channels=2, single_speaker=False))
        if topics & conductor.TOPICS["now_playing"]:
            state.now_playing.CopyFrom(pb.NowPlaying(duration_ms=0))
        if topics & conductor.TOPICS["group"]:
            state.group.SetInParent()
        if topics & conductor.TOPICS["sources"]:
            state.sources.SetInParent()
        self.send(address, conductor.STATE, state, sender=sender)

    async def command(self):
        payload, packet, address = await self.receive(conductor.COMMAND)
        return pb.Command.FromString(payload), packet, address

    def ack(self, address, request_id, *, status=pb.ACK_STATUS_OK, revision=0, sender=None):
        self.send(address, conductor.ACK, pb.Ack(request_id=request_id, status=status, revision=revision), sender=sender)


class Updates:
    def __init__(self, transport):
        self.queue = asyncio.Queue()
        self.loop = asyncio.get_running_loop()
        self.history = []
        self.detach = transport.subscribe(self.add)

    def add(self, update):
        assert asyncio.get_running_loop() is self.loop
        self.history.append(update)
        self.queue.put_nowait(update)

    async def next(self, update_type, predicate=lambda _: True):
        async with asyncio.timeout(2):
            while True:
                candidate = await self.queue.get()
                if isinstance(candidate, update_type) and predicate(candidate):
                    return candidate


async def watch(transport, updates, peer, *, initial_state=True):
    generation = transport.watch(peer.endpoint, expected_node_id=peer.node_id)
    subscribe, address = await peer.subscribe()
    peer.accept(address, subscribe.session)
    grant = await updates.next(GrantUpdate, lambda update: update.generation == generation)
    assert (grant.status, grant.topics, grant.node_id) == ("accepted", STATE_TOPICS, peer.node_id)
    assert grant.session == subscribe.session
    if initial_state:
        peer.state(address)
        await updates.next(StateUpdate, lambda update: update.generation == generation)
    return generation, subscribe, address


def command(transport, peer, request=None, *, timeout=2):
    return asyncio.create_task(transport.command(
        peer.node_id, peer.endpoint, request or conductor.command_flush(), timeout=timeout,
    ))


def test_control_codec_enforces_header_bounds_and_proto_presence():
    header = conductor.HEADER.pack(b"CNDR", 1, conductor.ACK, 0, 0, NODE_ID)
    assert conductor.decode_header(header + bytes(conductor.MAX_PAYLOAD)) is not None
    assert conductor.decode_header(header + bytes(conductor.MAX_PAYLOAD + 1)) is None
    for offset, value in [(4, 2), (6, 1), (7, 1)]:
        assert conductor.decode_header(header[:offset] + bytes([value]) + header[offset + 1:]) is None
    assert conductor.decode_header(header[:8] + bytes(8)) is None
    assert conductor.decode_ack(b"") is None
    assert conductor.decode_ack(pb.Ack(request_id=3, status=-1).SerializeToString()) is None
    assert conductor.decode_ack(pb.Ack(request_id=3, application=b"x" * 257).SerializeToString()) is None
    assert conductor.decode_subscribe_reply(pb.SubscribeReply(session=3).SerializeToString()) is None
    assert conductor.decode_subscribe_reply(pb.SubscribeReply(cookie=3).SerializeToString()) is None
    assert conductor.decode_device(pb.Device(parts=9, schema="app.Device").SerializeToString()) is None
    oversized_node = pb.State(node=pb.Node(name="é" * 16, single_speaker=False))
    assert conductor.decode_state(NODE_ID, oversized_node.SerializeToString()) is None
    sources = [pb.Source(id=i, latency_ms=500, capabilities=3) for i in range(1, 10)]
    assert conductor.decode_state(NODE_ID, pb.State(sources=pb.Sources(sources=sources)).SerializeToString()) is None
    oversized = pb.State(group=pb.Group(followers=[pb.GroupMember()] * 11)).SerializeToString()
    assert conductor.decode_state(NODE_ID, oversized) is None
    assert conductor.decode_artwork_chunk(pb.ArtworkChunk(data=bytes(1025)).SerializeToString()) is None
    for monitor in (
        pb.Monitor(tasks=[pb.Task()] * 43),
        pb.Monitor(core_load=[10_001]),
        pb.Monitor(tasks=[pb.Task(cpu=10_001)]),
    ):
        assert conductor.decode_monitor(NODE_ID, monitor.SerializeToString()) is None
    with pytest.raises(ValueError, match="datagram exceeds"):
        conductor.encode(NODE_ID, conductor.STATE, bytes(conductor.MAX_PAYLOAD + 1))
    with pytest.raises(ValueError, match="application command exceeds"):
        conductor.command_application(bytes(conductor.MAX_APPLICATION_COMMAND + 1))
    _, payload = conductor.command_set_volume(level=0, muted=False)
    volume = pb.SetVolume.FromString(payload)
    assert volume.HasField("level") and volume.level == 0
    assert volume.HasField("muted") and not volume.muted


@pytest.mark.asyncio
async def test_partial_grant_and_first_valid_ack_require_endpoint_sender_and_id():
    async with AsyncTransport.open(CLIENT_ID) as transport:
        with Peer() as peer, Peer(OTHER_ID) as outsider:
            updates = Updates(transport)
            generation = transport.watch(peer.endpoint, expected_node_id=peer.node_id)
            subscribe, address = await peer.subscribe()
            node_only = conductor.TOPICS["node"]
            outsider.accept(address, subscribe.session, sender=peer.node_id)
            peer.accept(address, subscribe.session, sender=OTHER_ID)
            peer.accept(address, subscribe.session ^ 0x10)
            peer.state(address, name="before grant", topics=node_only)
            with pytest.raises(NodeUnavailable):
                await command(transport, peer)
            assert not updates.history
            peer.accept(address, subscribe.session, topics=node_only)
            grant = await updates.next(GrantUpdate)
            assert (grant.node_id, grant.generation, grant.topics) == (peer.node_id, generation, node_only)
            peer.state(address, name="ungranted topics")
            peer.state(address, topics=node_only, name="wrong sender", sender=OTHER_ID)
            peer.state(address, topics=node_only, name="verified")
            state = await updates.next(StateUpdate)
            assert (state.name, state.endpoint) == ("verified", peer.endpoint)
            pending = command(transport, peer, conductor.command_set_volume(0, False))
            rpc, first, address = await peer.command()
            assert rpc.request_id and rpc.WhichOneof("kind") == "set_volume"
            outsider.ack(address, rpc.request_id, sender=peer.node_id)
            peer.ack(address, rpc.request_id, sender=OTHER_ID)
            peer.ack(address, rpc.request_id ^ 1)
            peer.ack(address, rpc.request_id, status=-1)
            _, retry, _ = await peer.command()
            assert retry == first
            assert not pending.done()
            peer.ack(address, rpc.request_id, revision=0)
            peer.ack(address, rpc.request_id, status=pb.ACK_STATUS_BUSY)
            result = await pending
            assert (result.status, result.request_id, result.revision) == (AckStatus.OK, rpc.request_id, 0)
            requested = STATE_TOPICS | conductor.TOPICS["device"]
            assert not transport.set_topics(peer.endpoint, generation=generation + 1, topics=requested)
            assert transport.set_topics(peer.endpoint, generation=generation, topics=requested)
            changed, _ = await peer.subscribe(requested)
            assert changed.session == subscribe.session


@pytest.mark.asyncio
async def test_wrap_reordering_and_reboot_reset_state_epoch():
    async with AsyncTransport.open(CLIENT_ID) as transport:
        with Peer() as peer:
            updates = Updates(transport)
            _, subscribed, address = await watch(transport, updates, peer, initial_state=False)
            peer.state(address, sequence=0xFFFFFFFF, revision=0xFFFFFFFF, name="before wrap")
            before = await updates.next(StateUpdate)
            peer.state(address, sequence=0, revision=0, name="wrapped")
            peer.state(address, sequence=0, revision=0, name="duplicate")
            peer.state(address, sequence=1, revision=0xFFFFFFFF, name="old revision")
            peer.state(address, sequence=0xFFFFFFFF, revision=0, name="old sequence")
            peer.state(address, sequence=1, revision=1, name="fresh")
            assert (await updates.next(StateUpdate)).name == "wrapped"
            fresh = await updates.next(StateUpdate)
            assert fresh.name == "fresh"
            payload = pb.State.FromString(fresh.payload)
            assert payload.now_playing.HasField("duration_ms") and payload.now_playing.duration_ms == 0
            assert not payload.now_playing.HasField("position_ms")
            peer.send(address, conductor.SUBSCRIBE_REPLY, pb.SubscribeReply(
                status=pb.SUBSCRIBE_STATUS_COOKIE_REQUIRED, session=subscribed.session, cookie=22,
            ))
            lost = await updates.next(GrantUpdate, lambda event: event.status == "cookie_required")
            assert lost.epoch > before.epoch
            recovery, _ = await peer.subscribe()
            assert recovery.cookie == 22
            peer.accept(address, recovery.session, cookie=22)
            peer.state(address, sequence=0, revision=0, name="after reboot")
            rebooted = await updates.next(StateUpdate)
            assert (rebooted.name, rebooted.revision, rebooted.epoch) == ("after reboot", 0, lost.epoch)


@pytest.mark.asyncio
async def test_reachability_uses_validated_packets_and_slow_retries():
    clock = SimpleNamespace(now=1000.0)
    monotonic = SimpleNamespace(monotonic=lambda: clock.now)
    with patch.object(conductor, "time", monotonic):
        async with AsyncTransport.open(CLIENT_ID) as transport:
            with Peer() as peer:
                updates = Updates(transport)
                _, subscribed, address = await watch(transport, updates, peer)
                clock.now += conductor.STALE_AFTER
                peer.state(address, sender=OTHER_ID)
                peer.sock.sendto(conductor.encode(peer.node_id, conductor.STATE, b"\x20"), address)
                stale = await updates.next(LivenessUpdate, lambda event: event.availability == Availability.STALE)
                assert stale.node_id == peer.node_id
                clock.now = 1000.0 + conductor.OFFLINE_AFTER
                offline = await updates.next(LivenessUpdate, lambda event: event.availability == Availability.OFFLINE)
                assert (offline.received_at, offline.node_id) == (clock.now, peer.node_id)
                while True:
                    retry, address = await peer.subscribe()
                    if retry.session != subscribed.session:
                        break
                with pytest.raises(TimeoutError):
                    await peer.receive(conductor.SUBSCRIBE, timeout=0.12)
                clock.now += 5
                next_retry, _ = await peer.subscribe()
                assert next_retry.session == retry.session and not next_retry.cookie
                peer.accept(address, next_retry.session)
                recovered = await updates.next(GrantUpdate, lambda event: event.session == next_retry.session)
                assert recovered.status == "accepted" and recovered.epoch > stale.epoch


@pytest.mark.asyncio
async def test_lost_ack_across_reboot_is_uncertain_and_is_never_replayed():
    async with AsyncTransport.open(CLIENT_ID) as transport:
        with Peer() as peer:
            updates = Updates(transport)
            _, subscribed, address = await watch(transport, updates, peer)
            pending = command(transport, peer, conductor.command_playback("next"))
            executed, original, _ = await peer.command()
            retry, retransmission, _ = await peer.command()
            assert retransmission == original
            peer.ack(address, retry.request_id, status=pb.ACK_STATUS_NOT_SUBSCRIBED)
            with pytest.raises(CommandUncertain) as raised:
                await pending
            assert raised.value.status == AckStatus.NOT_SUBSCRIBED
            recovering, _ = await peer.subscribe()
            assert recovering.session == subscribed.session and not recovering.cookie
            peer.accept(address, recovering.session, cookie=31)
            await updates.next(GrantUpdate, lambda event: event.status == "accepted")
            with pytest.raises(TimeoutError):
                await peer.receive(conductor.COMMAND, timeout=0.2)
            with pytest.raises(NodeUnavailable):
                await command(transport, peer)
            peer.state(address)
            await updates.next(StateUpdate)
            stale_call = command(transport, peer)
            rpc, _, _ = await peer.command()
            assert rpc.request_id != executed.request_id
            peer.ack(address, rpc.request_id, status=pb.ACK_STATUS_STALE)
            stale_ack = await stale_call
            assert stale_ack.status == AckStatus.STALE and stale_ack.revision is None
            new_session, _ = await peer.subscribe()
            assert new_session.session != recovering.session
            peer.accept(address, new_session.session, cookie=32)
            await updates.next(GrantUpdate, lambda event: event.status == "accepted")
            with pytest.raises(TimeoutError):
                await peer.receive(conductor.COMMAND, timeout=0.2)


@pytest.mark.asyncio
async def test_removed_device_parts_stay_removed_when_old_packets_arrive():
    async with AsyncTransport.open(CLIENT_ID) as transport:
        with Peer() as peer:
            updates = Updates(transport)
            topics = conductor.TOPICS["device"]
            transport.watch(peer.endpoint, topics=topics)
            subscription, address = await peer.subscribe(topics)
            peer.accept(address, subscription.session, topics=topics)
            await updates.next(GrantUpdate)
            for sequence, index, count in ((10, 1, 2), (11, 0, 1), (10, 1, 2), (12, 0, 2)):
                peer.send(address, conductor.DEVICE, pb.Device(
                    sequence=sequence, part=index, parts=count, schema="app.Device", body=b"",
                ))
            for sequence in (10, 11, 12):
                event = await updates.next(SampleUpdate)
                assert pb.Device.FromString(event.payload).sequence == sequence
            retained = transport._client.subscription(peer.endpoint.host, peer.endpoint.control_port)
            assert retained.device["parts"] == {0: b""}


@pytest.mark.asyncio
async def test_queued_and_inflight_cancellation_keep_per_node_dispatch_order():
    async with AsyncTransport.open(CLIENT_ID) as transport:
        with Peer() as peer, Peer(OTHER_ID) as independent:
            updates = Updates(transport)
            await watch(transport, updates, peer)
            await watch(transport, updates, independent)
            first = command(transport, peer, conductor.command_playback("next"))
            rpc, first_bytes, address = await peer.command()
            queued = command(transport, peer, conductor.command_leave())
            await asyncio.sleep(0)
            queued.cancel()
            first.cancel()
            for cancelled in (queued, first):
                with pytest.raises(asyncio.CancelledError):
                    await cancelled
            successor = command(transport, peer, conductor.command_set_volume(0.3))
            other_call = command(transport, independent)
            other_rpc, _, other_address = await independent.command()
            independent.ack(other_address, other_rpc.request_id)
            assert (await other_call).status == AckStatus.OK
            _, retry, _ = await peer.command()
            assert retry == first_bytes and not successor.done()
            peer.ack(address, rpc.request_id)
            newer, _, address = await peer.command()
            assert newer.WhichOneof("kind") == "set_volume"
            peer.ack(address, newer.request_id)
            assert (await successor).status == AckStatus.OK


@pytest.mark.asyncio
async def test_cancelling_a_worker_queued_in_the_executor_never_sends():
    class Executor(ThreadPoolExecutor):
        submissions = 0

        def submit(self, fn, /, *args, **kwargs):
            self.submissions += 1
            return super().submit(fn, *args, **kwargs)

    loop = asyncio.get_running_loop()
    executor = Executor(max_workers=1)
    loop.set_default_executor(executor)
    async with AsyncTransport.open(CLIENT_ID) as transport:
        with Peer() as peer:
            await watch(transport, Updates(transport), peer)
            release = threading.Event()
            busy = loop.run_in_executor(None, release.wait, 2)
            count = executor.submissions
            queued = command(transport, peer, conductor.command_leave())
            try:
                async with asyncio.timeout(1):
                    while executor.submissions == count:
                        await asyncio.sleep(0)
                queued.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await queued
            finally:
                release.set()
                await busy
            next_call = command(transport, peer)
            next_rpc, _, address = await peer.command()
            assert next_rpc.WhichOneof("kind") == "flush"
            peer.ack(address, next_rpc.request_id)
            assert (await next_call).status == AckStatus.OK


@pytest.mark.asyncio
async def test_cancelled_inflight_call_expires_before_its_successor_sends():
    async with AsyncTransport.open(CLIENT_ID) as transport:
        with Peer() as peer:
            await watch(transport, Updates(transport), peer)
            first = command(transport, peer, conductor.command_leave(), timeout=0.25)
            expired, original_bytes, address = await peer.command()
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            second = command(transport, peer, conductor.command_set_volume(0.5))
            _, retry_bytes, _ = await peer.command()
            assert retry_bytes == original_bytes and not second.done()
            active, _, _ = await peer.command()
            assert active.WhichOneof("kind") == "set_volume"
            assert expired.request_id != active.request_id
            peer.ack(address, expired.request_id)
            # The retired request's Ack does not answer the active call.
            _, repeat, _ = await peer.command()
            assert pb.Command.FromString(conductor.decode_header(repeat)[2]).request_id == active.request_id
            assert not second.done()
            peer.ack(address, active.request_id)
            assert (await second).status == AckStatus.OK


@pytest.mark.asyncio
async def test_rebind_interrupts_old_dispatch_and_drops_queued_and_old_updates():
    async with AsyncTransport.open(CLIENT_ID) as transport:
        with Peer() as original, Peer() as replacement:
            updates = Updates(transport)
            original_generation, subscribe, old_address = await watch(transport, updates, original)
            first = command(transport, original)
            await original.command()
            old_queued = command(transport, original, conductor.command_leave())
            await asyncio.sleep(0)
            transport.unwatch(original.endpoint, generation=original_generation)
            replacement_generation, _, _ = await watch(transport, updates, replacement)
            assert replacement_generation != original_generation
            with pytest.raises(CommandUncertain):
                await first
            with pytest.raises(NodeUnavailable):
                await old_queued
            updates.history.clear()
            original.accept(old_address, subscribe.session)
            original.state(old_address)
            replacement_call = command(transport, replacement)
            new_rpc, _, new_address = await replacement.command()
            replacement.ack(new_address, new_rpc.request_id)
            assert (await replacement_call).status == AckStatus.OK
            assert not any(isinstance(update, StateUpdate) and update.endpoint == original.endpoint
                           for update in updates.history)


@pytest.mark.asyncio
async def test_close_wakes_waiters_and_unsubscribes_with_single_executor_worker():
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
    with Peer() as peer:
        async with AsyncTransport.open(CLIENT_ID) as transport:
            updates = Updates(transport)
            _, subscription, _ = await watch(transport, updates, peer)
            first = command(transport, peer, timeout=65)
            await peer.command()
            queued = command(transport, peer, timeout=65)
            await asyncio.sleep(0)
            async with asyncio.timeout(2):
                await transport.close()
                with pytest.raises(CommandUncertain):
                    await first
                with pytest.raises(NodeUnavailable):
                    await queued
            payload, _, _ = await peer.receive(conductor.UNSUBSCRIBE)
            assert pb.Unsubscribe.FromString(payload).session == subscription.session
            assert not transport._workers and not transport._lanes
            assert all(not thread.is_alive() for thread in transport._client._threads)


@pytest.mark.asyncio
async def test_async_transport_on_native_endpoint():
    path = os.environ.get("CONDUCTOR_CONTROL_FIXTURE")
    if not path and os.environ.get("CONDUCTOR_CONTROL_FIXTURE_REQUIRED") != "1":
        pytest.skip("needs the C++ control fixture")
    assert path, "CONDUCTOR_CONTROL_FIXTURE must point to the native fixture"
    fixture = await asyncio.create_subprocess_exec(
        path, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(5):
            port = int((await fixture.stdout.readline()).split()[1])
            async with AsyncTransport.open(CLIENT_ID) as transport:
                updates = Updates(transport)
                endpoint = Endpoint("127.0.0.1", port)
                generation = transport.watch(endpoint, expected_node_id=NODE_ID)
                grant = await updates.next(GrantUpdate, lambda update: update.status == "accepted")
                assert grant.generation == generation and grant.topics == STATE_TOPICS
                assert (await updates.next(StateUpdate)).name == "Fixture"
                receive_ack = transport._client._receive_ack
                dropped = threading.Event()

                def drop_first_ack(*args):
                    if not dropped.is_set():
                        dropped.set()
                        return
                    receive_ack(*args)

                with patch.object(transport._client, "_receive_ack", drop_first_ack):
                    ack = await transport.command(
                        NODE_ID, endpoint, conductor.command_application(b"echo"), timeout=3,
                    )
                assert dropped.is_set()
                assert (ack.status, ack.application) == (AckStatus.OK, b"\x01echo")
                following = await transport.command(
                    NODE_ID, endpoint, conductor.command_application(b"again"), timeout=3,
                )
                assert (following.status, following.application) == (AckStatus.OK, b"\x02again")
    finally:
        fixture.stdin.close()
        assert await asyncio.wait_for(fixture.wait(), 5) == 0


@pytest.mark.asyncio
async def test_watch_bound_command_cannot_dispatch_after_peer_epoch_changes():
    class Executor(ThreadPoolExecutor):
        submissions = 0

        def submit(self, fn, /, *args, **kwargs):
            self.submissions += 1
            return super().submit(fn, *args, **kwargs)

    loop = asyncio.get_running_loop()
    executor = Executor(max_workers=1)
    loop.set_default_executor(executor)
    async with AsyncTransport.open(CLIENT_ID) as transport:
        with Peer() as peer:
            updates = Updates(transport)
            generation, subscription, address = await watch(transport, updates, peer)
            original = next(update for update in updates.history if isinstance(update, GrantUpdate))
            release = threading.Event()
            busy = loop.run_in_executor(None, release.wait, 3)
            count = executor.submissions
            queued = asyncio.create_task(transport.command(
                peer.node_id, peer.endpoint, conductor.command_application(b"watch-bound"),
                timeout=1, expected_watch=(generation, original.epoch),
            ))
            try:
                async with asyncio.timeout(1):
                    while executor.submissions == count:
                        await asyncio.sleep(0)
                peer.send(address, conductor.SUBSCRIBE_REPLY, pb.SubscribeReply(
                    status=pb.SUBSCRIBE_STATUS_COOKIE_REQUIRED,
                    session=subscription.session, cookie=22,
                ))
                recovery, _ = await peer.subscribe()
                assert recovery.cookie == 22
                peer.accept(address, recovery.session, cookie=22)
                updated = await updates.next(
                    GrantUpdate, lambda update: update.status == "accepted" and update.epoch > original.epoch,
                )
                assert updated.generation == generation
                peer.state(address)
                await updates.next(StateUpdate)
            finally:
                release.set()
                await busy
            with pytest.raises(NodeUnavailable):
                await queued
            with pytest.raises(TimeoutError):
                await peer.receive(conductor.COMMAND, timeout=0.15)
