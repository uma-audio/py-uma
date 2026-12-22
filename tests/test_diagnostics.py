import asyncio
import io
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from test_discovery import Browser, Mdns, _info, _until
from test_transport import CLIENT_ID, Peer
from zeroconf import ServiceStateChange

from py_uma import Artwork, Availability, UmaClient, conductor, device_state
from py_uma import _discovery as discovery
from py_uma._generated import conductor_control_pb2 as pb
from py_uma.diagnostics import (
    ArtworkUnavailable,
    DebugSample,
    DevicePart,
    DiagnosticGrant,
    DiagnosticTopic,
    LogPacket,
    MonitorSample,
)

CORE = conductor.PLAYER_TOPICS
DEVICE = DiagnosticTopic.DEVICE
DEBUG = DiagnosticTopic.DEBUG
LOG = DiagnosticTopic.LOG
MONITOR = DiagnosticTopic.MONITOR


@asynccontextmanager
async def connected(peer):
    async with UmaClient(installation_id=CLIENT_ID, discover=False) as client:
        waiting = asyncio.create_task(client.connect(peer.endpoint))
        subscribed, address = await peer.subscribe(CORE)
        peer.accept(address, subscribed.session)
        peer.state(address)
        assert (await waiting).node_id == peer.node_id
        yield client, address, subscribed.session


async def grant(peer, requested, granted=None):
    subscribed, address = await peer.subscribe(CORE | requested)
    peer.accept(address, subscribed.session, topics=CORE | (requested if granted is None else granted))
    return subscribed


async def next_sample(updates, sample_type):
    async with asyncio.timeout(2):
        while not isinstance(sample := await anext(updates), sample_type):
            pass
        return sample


def push_part(peer, address, sequence, part, body=b"", *, count=2,
              schema=device_state.BRIDGE_DEVICE_SCHEMA, sender=None):
    peer.send(address, conductor.DEVICE, pb.Device(
        sequence=sequence, part=part, parts=count, schema=schema, body=body,
    ), sender=sender)


def push_log(peer, address, first_line, *, unit="esp", tag="audio", text="line", dropped=0):
    peer.send(address, conductor.LOG, pb.Log(
        first_line=first_line, dropped=dropped,
        lines=[pb.LogLine(unit=unit, tag=tag, text=text, uptime_us=0)],
    ))


def test_public_bridge_state_json_decoder_and_http_get(monkeypatch):
    state = device_state.DeviceState(
        firmware={"target": "bridge", "version": "v1"},
        memory={"free_heap": 321, "min_free_heap": 32},
        clock={"now_ns": 2**63 + 7},
        log={"tags": [{"tag": "audio", "level": "verbose"}]},
    )
    calls = []

    def urlopen(url, *, timeout):
        calls.append((url, timeout))
        return io.BytesIO(state.SerializeToString())

    monkeypatch.setattr(device_state, "urlopen", urlopen)
    decoded = device_state.read_http_state("bridge.local", port=8080, timeout=1.5)
    assert calls == [("http://bridge.local:8080/api/system/state", 1.5)]
    assert decoded == device_state.decode_state(state.SerializeToString())
    assert decoded["firmware"] == "v1"
    assert (decoded["free_heap"], decoded["min_free_heap"]) == (321, 32)
    assert decoded["clock"]["now_ns"] == str(2**63 + 7)
    assert decoded["log"]["tags"] == ["audio"]
    assert decoded["log"]["levels"] == {"audio": "verbose"}
    assert device_state.decode_state(b"")["clock"]["now_ns"] == "0"
    with pytest.raises(ValueError, match="does not decode"):
        device_state.decode_state(b"\x80")


@pytest.mark.asyncio
async def test_default_topics_and_reference_counted_diagnostic_requests():
    with Peer() as peer:
        async with connected(peer) as (client, address, session):
            async with client.diagnostics.subscribe(peer.node_id, DEBUG) as debug:
                changed = await grant(peer, DEBUG)
                assert changed.session == session
                assert await debug.wait_for_grant() == DiagnosticGrant(DEBUG, DEBUG)
                async with client.diagnostics.subscribe(peer.node_id, DEBUG, MONITOR) as monitor:
                    await grant(peer, DEBUG | MONITOR, DEBUG)
                    assert (await monitor.wait_for_grant()).denied == MONITOR
                    assert debug.snapshot.grant.denied == 0
                    peer.send(address, conductor.MONITOR, pb.Monitor(sequence=1))
                    peer.send(address, conductor.DEBUG, pb.Debug(
                        sequence=2, clock=pb.Clock(raw_offset_ns=0, sync_diff_ns=-102),
                        counters=pb.Counters(values=[9]),
                    ))
                    update = await next_sample(debug.updates(), DebugSample)
                    assert update.sequence == 2
                    assert update.clock.raw_offset_ns == 0 and update.clock.sync_diff_ns == -102
                    assert update.counters[conductor.COUNTER_NAMES[0]] == 9
                    assert monitor.snapshot.monitor is None
                still_debug, _ = await peer.subscribe(CORE | DEBUG)
                assert still_debug.session == session
                # The remaining lease did not lose its existing grant or latest sample.
                assert debug.snapshot.debug == update
            core_again, _ = await peer.subscribe(CORE)
            assert core_again.session == session


@pytest.mark.asyncio
async def test_individual_device_parts_and_fresh_merge_with_loss_reordering_and_invalid_body():
    body = device_state.DeviceState
    with Peer() as peer:
        async with connected(peer) as (client, address, _):
            async with client.diagnostics.subscribe(peer.node_id, DEVICE) as diagnostics:
                await grant(peer, DEVICE)
                assert (await diagnostics.wait_for_grant()).granted == DEVICE
                updates = diagnostics.updates()
                now, wall = time.monotonic(), time.time()

                ethernet = body(ethernet={"running": True, "speed_mbps": 100}).SerializeToString()
                memory = body(memory={"free_heap": 1024}).SerializeToString()
                push_part(peer, address, 10, 0, ethernet)
                push_part(peer, address, 11, 0, b"\x08", sender=peer.node_id ^ 1)
                push_part(peer, address, 12, 0, b"\x08")  # truncated protobuf varint
                push_part(peer, address, 11, 1, memory)
                push_part(peer, address, 9, 0, memory)  # older than retained part 0
                first = await next_sample(updates, DevicePart)
                second = await next_sample(updates, DevicePart)
                assert (first.sequence, second.sequence, second.part) == (10, 11, 1)
                assert now <= first.received_at <= second.received_at
                assert wall <= first.received_wall_time <= second.received_wall_time

                device = diagnostics.snapshot.device
                assert device.sequence == 11 and not device.complete
                retained = device_state.merge_device_state(device.bodies)
                assert retained.ethernet.speed_mbps == 100 and retained.memory.free_heap == 1024

                push_part(peer, address, 11, 0)  # a valid late part clears its old fields
                empty = await next_sample(updates, DevicePart)
                assert empty.sequence == 11 and empty.body == b""
                assert diagnostics.snapshot.device.complete
                merged = device_state.merge_device_state(diagnostics.snapshot.device.bodies)
                assert merged is not retained and not merged.HasField("ethernet")
                assert merged.memory.free_heap == 1024 and retained.ethernet.running

                push_part(peer, address, 13, 1, b"\x08")
                push_part(peer, address, 12, 1, ethernet, schema="app.Other")
                push_part(peer, address, 11, 0, memory)  # previous schema, too old to switch back
                other = await next_sample(updates, DevicePart)
                assert other.schema == "app.Other"
                assert diagnostics.snapshot.device.parts == (other,)

                push_part(peer, address, 13, 0, ethernet, count=1)
                changed = await next_sample(updates, DevicePart)
                assert changed.part == 0 and diagnostics.snapshot.device.complete
                assert device_state.merge_device_state(
                    diagnostics.snapshot.device.bodies
                ).HasField("ethernet")


@pytest.mark.asyncio
async def test_device_schema_and_shape_resets_reject_delayed_parts_across_wrap():
    old = device_state.DeviceState(memory={"free_heap": 123}).SerializeToString()
    with Peer() as peer:
        async with connected(peer) as (client, address, _):
            async with client.diagnostics.subscribe(peer.node_id, DEVICE) as diagnostics:
                await grant(peer, DEVICE)
                await diagnostics.wait_for_grant()
                updates = diagnostics.updates()

                push_part(peer, address, 0xFFFFFFFE, 1, old, count=3)
                push_part(peer, address, 0xFFFFFFFF, 0, schema="app.Other")
                push_part(peer, address, 0, 0, count=3)
                for sequence in (0xFFFFFFFE, 0xFFFFFFFF, 0):
                    assert (await next_sample(updates, DevicePart)).sequence == sequence

                push_part(peer, address, 0xFFFFFFFE, 1, old, count=3)
                push_part(peer, address, 1, 0, count=3)
                assert (await next_sample(updates, DevicePart)).sequence == 1
                assert diagnostics.snapshot.device.bodies == {0: b""}
                # Another part of the valid schema from the boundary can still arrive late.
                push_part(peer, address, 0, 1, old, count=3)
                assert (await next_sample(updates, DevicePart)).sequence == 0

                push_part(peer, address, 2, 0, count=1)
                push_part(peer, address, 3, 0, count=3)
                for sequence in (2, 3):
                    assert (await next_sample(updates, DevicePart)).sequence == sequence
                push_part(peer, address, 1, 1, old, count=3)
                push_part(peer, address, 1, 2, old, count=3)  # never retained in the earlier shape
                push_part(peer, address, 4, 0, count=3)
                assert (await next_sample(updates, DevicePart)).sequence == 4
                assert diagnostics.snapshot.device.bodies == {0: b""}
                push_part(peer, address, 3, 2, count=3)
                assert (await next_sample(updates, DevicePart)).sequence == 3
                assert diagnostics.snapshot.device.bodies == {0: b"", 2: b""}


@pytest.mark.asyncio
async def test_monitor_units_and_bounded_ordered_log_with_gap_and_wrap():
    with Peer() as peer:
        async with connected(peer) as (client, address, _):
            async with client.diagnostics.subscribe(peer.node_id, LOG | MONITOR) as diagnostics:
                await grant(peer, LOG | MONITOR)
                updates = diagnostics.updates()
                peer.send(address, conductor.MONITOR, pb.Monitor(
                    sequence=3, uptime_ms=128, interval_ms=1001, sample_us=427,
                    core_load=[2500, 10_000], total_tasks=21,
                    memory=[pb.MemoryRegion(total=4000, free=113, min_free=65, largest_free=110)],
                    tasks=[pb.Task(id=1, name="highest", cpu=3750, core=0, stack_free=171),
                           pb.Task(id=2, name="unpinned")],
                ))
                monitor = await next_sample(updates, MonitorSample)
                assert monitor.cores == (0.25, 1.0) and monitor.interval_ms == 1001
                assert monitor.uptime_ms == 128 and monitor.sample_us == 427
                assert monitor.memory[0].largest_free == 110
                assert (monitor.tasks[0].cpu, monitor.tasks[0].stack_free) == (0.375, 171)
                assert (monitor.tasks[0].core, monitor.tasks[1].core) == (0, None)
                assert monitor.total_tasks == 21

                push_log(peer, address, 0xFFFFFFFE)
                push_log(peer, address, 0, unit="stm32", dropped=8)
                push_log(peer, address, 0xFFFFFFFF, text="reordered")
                push_log(peer, address, 0, text="duplicate")
                push_log(peer, address, 1, tag="wifi", text="connected", dropped=9)
                first, wrapped, next_ = [await next_sample(updates, LogPacket) for _ in range(3)]
                assert (first.missing_lines, wrapped.missing_lines, next_.missing_lines) == (0, 1, 0)
                assert (wrapped.first_line, next_.first_line, next_.dropped) == (0, 1, 9)
                filtered = diagnostics.snapshot.log_lines(since=wrapped.received_at, unit="esp", tag="wifi")
                assert [line.text for line in filtered] == ["connected"]
                assert filtered[0].uptime_us == 0

                # Batch the datagrams so this also works with small kernel receive buffers.
                for first_line in range(2, 302, 10):
                    for line in range(first_line, first_line + 10):
                        push_log(peer, address, line)
                    await _until(lambda: diagnostics.snapshot.logs[-1].first_line == line)
                snapshot = diagnostics.snapshot
                assert len(snapshot.logs) == 256 and snapshot.evicted_log_packets == 47
                assert snapshot.logs[0].first_line == 46
                assert diagnostics.evicted_updates == 44


@pytest.mark.asyncio
async def test_diagnostics_rebind_with_same_id_and_clear_on_reboot_and_loss(monkeypatch):
    monkeypatch.setattr(discovery, "AsyncServiceBrowser", Browser)
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(conductor, "time", SimpleNamespace(monotonic=lambda: clock.now))
    mdns = Mdns()
    label = "Diagnostics"

    def announce(peer, change):
        mdns.record(label, _info(label, addresses=(peer.endpoint.host,), port=peer.endpoint.audio_port,
                                 txt={b"id": f"{peer.node_id:016x}".encode(), b"v": b"4", b"cv": b"1",
                                      b"ctl": str(peer.endpoint.control_port).encode()}), change)

    with Peer() as old, Peer() as new:
        async with UmaClient(installation_id=CLIENT_ID, zeroconf=mdns) as client:
            announce(old, ServiceStateChange.Added)
            first, old_address = await old.subscribe(CORE)
            old.accept(old_address, first.session)
            old.state(old_address)
            await _until(lambda: client.get_node(old.node_id) is not None)
            async with client.diagnostics.subscribe(old.node_id, LOG | DEVICE) as diagnostics:
                await grant(old, LOG | DEVICE)
                updates = diagnostics.updates()
                push_log(old, old_address, 500)
                initial = await next_sample(updates, LogPacket)

                announce(new, ServiceStateChange.Updated)
                moved, new_address = await new.subscribe(CORE)
                new.accept(new_address, moved.session)
                new.state(new_address)
                moved = await grant(new, LOG | DEVICE)
                push_log(old, old_address, 501)
                push_log(new, new_address, 45)
                remapped = await next_sample(updates, LogPacket)
                assert remapped.first_line == 45 and remapped.endpoint != initial.endpoint
                assert diagnostics.snapshot.logs == (remapped,)

                push_part(new, new_address, 101, 1, count=2)
                before = await next_sample(updates, DevicePart)
                new.send(new_address, conductor.SUBSCRIBE_REPLY, pb.SubscribeReply(
                    status=pb.SUBSCRIBE_STATUS_COOKIE_REQUIRED, session=moved.session, cookie=22,
                ))
                recovery, _ = await new.subscribe(CORE | LOG | DEVICE)
                assert recovery.cookie == 22
                await _until(lambda: diagnostics.snapshot.grant is None)
                assert diagnostics.snapshot.device is None and not diagnostics.snapshot.logs
                new.accept(new_address, recovery.session, topics=CORE | DEVICE | LOG, cookie=22)
                new.state(new_address)
                push_part(new, new_address, 1, 0, count=2)
                after = await next_sample(updates, DevicePart)
                assert after.epoch > before.epoch and after.sequence == 1
                assert diagnostics.snapshot.device.parts == (after,)

                clock.now += conductor.STALE_AFTER
                await _until(lambda: client.get_node(new.node_id).availability == Availability.STALE)
                assert diagnostics.snapshot.grant is None and diagnostics.snapshot.device is None
                clock.now += conductor.OFFLINE_AFTER - conductor.STALE_AFTER
                await _until(lambda: client.get_node(new.node_id).availability == Availability.OFFLINE)
                assert diagnostics.snapshot.endpoint is None
                while recovery.session == moved.session:
                    recovery, _ = await new.subscribe(CORE | LOG | DEVICE)
                new.accept(new_address, recovery.session, topics=CORE | DEVICE | LOG)
                assert (await diagnostics.wait_for_grant()).granted == (DEVICE | LOG)
                push_log(new, new_address, 1)
                assert (await next_sample(updates, LogPacket)).missing_lines == 0


async def artwork_request(peer):
    payload, _, address = await peer.receive(conductor.ARTWORK_REQUEST)
    return pb.ArtworkRequest.FromString(payload), address


def answer_artwork(peer, address, request, image, *, sender=None):
    peer.send(address, conductor.ARTWORK_CHUNK, pb.ArtworkChunk(
        source=request.source, revision=request.revision, offset=request.offset,
        total_size=len(image), data=image[request.offset:request.offset + request.length],
    ), sender=sender)


@pytest.mark.asyncio
async def test_artwork_window_identity_retry_and_exact_last_chunk():
    image = bytes(range(256)) * 16 + b"!"
    artwork = Artwork(revision=45, size=len(image), content_type="image/jpeg")
    with Peer() as peer, Peer() as outsider:
        async with connected(peer) as (client, _, _):
            read = asyncio.create_task(client.fetch_artwork(peer.node_id, 2, artwork))
            requests = [(await artwork_request(peer))[0] for _ in range(3)]
            fourth, address = await artwork_request(peer)
            requests.append(fourth)
            assert [request.offset for request in requests] == [0, 1024, 2048, 3072]
            assert all(request.length == 1024 for request in requests)
            with pytest.raises(TimeoutError):
                await peer.receive(conductor.ARTWORK_REQUEST, timeout=0.05)
            first = requests[0]
            answer_artwork(outsider, address, first, image)
            answer_artwork(peer, address, first, image, sender=peer.node_id ^ 1)
            unsolicited = pb.ArtworkRequest(source=2, revision=45, offset=4096, length=1)
            answer_artwork(peer, address, unsolicited, bytes(len(image)))
            for request in reversed(requests[1:]):
                answer_artwork(peer, address, request, image)
            last, _ = await artwork_request(peer)
            assert (last.offset, last.length) == (4096, 1)
            answer_artwork(peer, address, last, image)
            retry, _ = await artwork_request(peer)
            assert retry == first
            answer_artwork(peer, address, retry, image)
            assert await read == image


@pytest.mark.asyncio
async def test_artwork_queued_deadline_cancellation_and_url_metadata(monkeypatch):
    url = "https://images.example/artwork?x=one%2Btwo&v=2"
    now_playing = pb.NowPlaying(artwork=pb.Artwork(
        url=url, revision=450, content_type="image/png"
    ))
    decoded = conductor.decode_state(1, pb.State(now_playing=now_playing).SerializeToString())
    assert decoded["now_playing"]["artwork"] == {
        "kind": "url", "revision": 450, "size": 0, "url": url, "content_type": "image/png",
    }

    with Peer() as peer:
        async with connected(peer) as (client, _, _):
            with pytest.raises(ValueError, match="already identifies"):
                await client.fetch_artwork(peer.node_id, 1, Artwork(1, url=url))
            with pytest.raises(ValueError, match="64 KiB"):
                await client.fetch_artwork(peer.node_id, 1, Artwork(1, size=65537))
            first = asyncio.create_task(client.fetch_artwork(peer.node_id, 1, Artwork(1, size=1024)))
            request, _ = await artwork_request(peer)
            assert request.source == 1
            with pytest.raises(ArtworkUnavailable):
                await client.fetch_artwork(peer.node_id, 2, Artwork(1, size=1024), timeout=0.05)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            with pytest.raises(TimeoutError):
                await peer.receive(conductor.ARTWORK_REQUEST, timeout=conductor.ARTWORK_RETRY + 0.05)

            assert conductor.ARTWORK_TIMEOUT == 5.0
            monkeypatch.setattr(conductor, "ARTWORK_TIMEOUT", 0.12)
            started = time.monotonic()
            with pytest.raises(ArtworkUnavailable):
                await client.fetch_artwork(peer.node_id, 3, Artwork(1, size=65536), timeout=30)
            assert time.monotonic() - started < 0.5


@pytest.mark.asyncio
async def test_diagnostic_readers_exit_when_client_closes():
    with Peer() as peer:
        async with connected(peer) as (client, _, _):
            context = client.diagnostics.subscribe(peer.node_id, LOG)
            lease = await context.__aenter__()
            grant_waiter = asyncio.create_task(lease.wait_for_grant())
            sample_waiter = asyncio.create_task(anext(lease.updates()))
            await peer.subscribe(CORE | LOG)
        try:
            with pytest.raises(RuntimeError, match="diagnostic subscription is closed"):
                await grant_waiter
            with pytest.raises(StopAsyncIteration):
                await sample_waiter
        finally:
            await context.__aexit__(None, None, None)
