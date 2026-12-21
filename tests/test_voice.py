"""Loopback voice subscriptions over the advertised native endpoint."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock, patch

import pytest
from test_diagnostics import connected
from test_speaker import answer, info
from test_transport import NODE_ID, Peer

from py_uma import AckStatus, CommandRejected, CommandUncertain, NodeUnavailable, UmaError, voice
from py_uma._generated.bridge_device_pb2 import VoicePacket

pytestmark = pytest.mark.asyncio

SUBSCRIBE = VoicePacket(version=1, node_id=NODE_ID, subscribe=True)
WAKE = VoicePacket(version=1, run_id=5, wake="Hey Jarvis")


def frame(packet):
    data = packet.SerializeToString()
    return len(data).to_bytes(4, "little") + data


async def receive(reader):
    size = int.from_bytes(await reader.readexactly(4), "little")
    return VoicePacket.FromString(await reader.readexactly(size))


@asynccontextmanager
async def listening(handler, on_connected=None):
    connection = asyncio.get_running_loop().create_future()
    server = await asyncio.start_server(
        lambda reader, writer: connection.set_result((reader, writer)), "127.0.0.1", 0
    )
    with Peer() as peer:
        async with asyncio.timeout(3), server, connected(peer) as (client, _, _):
            task = asyncio.create_task(
                client.listen_voice(peer.node_id, handler, on_connected=on_connected)
            )
            speaker = info()
            speaker.speaker_info.voice_port = server.sockets[0].getsockname()[1]
            await answer(peer, "speaker_info", speaker)
            reader, writer = await connection
            try:
                assert await receive(reader) == SUBSCRIBE
                yield client, reader, writer, task
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                writer.close()
                await writer.wait_closed()


async def test_accept_only_on_read_and_finish_after_reply():
    ready = asyncio.Event()
    release = asyncio.Event()
    started = asyncio.Event()
    ack = Mock()
    chunks = []

    async def on_wake(run):
        assert run.wake_word == WAKE.wake
        started.set()
        await ready.wait()
        async for chunk in run.audio():
            chunks.append(chunk)
            if len(chunks) == 2:
                run.stop()
                run.stop()
        await release.wait()

    async with listening(on_wake, ack) as (_, reader, writer, _):
        assert not ack.called
        writer.write(frame(SUBSCRIBE) + frame(WAKE)[:3])
        await writer.drain()
        writer.write(frame(WAKE)[3:])
        await started.wait()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await receive(reader)
        ready.set()
        assert await receive(reader) == VoicePacket(version=1, run_id=5, accept=True)
        for data in (b"\x00\x80", bytes(1024), bytes(64)):
            writer.write(frame(VoicePacket(version=1, run_id=5, pcm=data)))
        assert await receive(reader) == VoicePacket(version=1, run_id=5, stop=True)
        assert chunks == [b"\x00\x80", bytes(1024)]
        release.set()
        assert await receive(reader) == VoicePacket(version=1, run_id=5, finish=True)
        ack.assert_called_once_with()


async def test_declined_wake_then_abort_during_capture():
    aborted = asyncio.Event()
    wakes = []

    async def on_wake(run):
        wakes.append(run)
        if len(wakes) > 1:
            try:
                await anext(run.audio())
            finally:
                aborted.set()

    async with listening(on_wake) as (_, reader, writer, task):
        writer.write(frame(SUBSCRIBE) + frame(WAKE))
        assert await receive(reader) == VoicePacket(version=1, run_id=5, finish=True)
        writer.write(frame(VoicePacket(version=1, run_id=6, wake="Hey Jarvis")))
        assert await receive(reader) == VoicePacket(version=1, run_id=6, accept=True)
        writer.write(frame(VoicePacket(version=1, run_id=6, finish=True)))
        await aborted.wait()
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not await reader.read()


async def test_delayed_consumer_receives_full_five_second_backlog(monkeypatch):
    monkeypatch.setattr(voice, "_RENEW", 0.25)
    consume = asyncio.Event()
    chunks = [i.to_bytes(2, "little") * 128 for i in range(625)]
    received = []

    async def on_wake(run):
        async for chunk in run.audio():
            await consume.wait()
            received.append(chunk)
            if len(received) == len(chunks):
                run.stop()

    async with listening(on_wake) as (_, reader, writer, _):
        writer.write(frame(SUBSCRIBE) + frame(WAKE))
        assert await receive(reader) == VoicePacket(version=1, run_id=5, accept=True)
        for chunk in chunks:
            writer.write(frame(VoicePacket(version=1, run_id=5, pcm=chunk)))
        # Renew even when the consumer is blocked on the first buffered frame.
        assert await receive(reader) == SUBSCRIBE
        writer.write(frame(SUBSCRIBE))
        consume.set()
        assert await receive(reader) == VoicePacket(version=1, run_id=5, stop=True)
        assert received == chunks


@pytest.mark.parametrize(
    "packet",
    [
        VoicePacket(node_id=NODE_ID, subscribe=True),
        VoicePacket(version=2, node_id=NODE_ID, subscribe=True),
        VoicePacket(version=1, node_id=NODE_ID + 1, subscribe=True),
        VoicePacket(version=1, node_id=NODE_ID, run_id=1, subscribe=True),
        VoicePacket(version=1, node_id=NODE_ID, subscribe=False),
        VoicePacket(version=1, node_id=NODE_ID, request_id=1, subscribe=True),
        WAKE,
    ],
)
async def test_invalid_handshake_never_dispatches_a_wake(packet):
    handler = AsyncMock()
    async with listening(handler) as (_, _, writer, task):
        writer.write(frame(packet))
        with pytest.raises(UmaError):
            await task
        handler.assert_not_called()


@pytest.mark.parametrize(
    "data",
    [
        b"",
        bytes(4),
        (1057).to_bytes(4, "little"),
        b"\x01\x00\x00\x00\xff",
        frame(VoicePacket(run_id=5, pcm=b"aa")),
        frame(VoicePacket(version=2, run_id=5, pcm=b"aa")),
        frame(VoicePacket(version=1, run_id=5, pcm=b"a")),
        frame(VoicePacket(version=1, run_id=5, pcm=bytes(1026))),
        frame(VoicePacket(version=1, run_id=7, pcm=b"aa")),
        frame(VoicePacket(version=1, run_id=5, finish=False)),
        frame(VoicePacket(version=1, run_id=5, request_id=1, pcm=b"aa")),
        frame(VoicePacket(version=1, run_id=5, request_id=1, finish=True)),
    ],
)
async def test_disconnect_or_bad_audio_cancels_the_run(data):
    aborted = asyncio.Event()

    async def on_wake(run):
        try:
            await anext(run.audio())
            pytest.fail("unexpected PCM")
        finally:
            aborted.set()

    async with listening(on_wake) as (_, reader, writer, task):
        writer.write(frame(SUBSCRIBE) + frame(WAKE))
        assert await receive(reader) == VoicePacket(version=1, run_id=5, accept=True)
        if data:
            writer.write(data)
        else:
            writer.close()
        with pytest.raises(UmaError):
            await task
        assert aborted.is_set()


async def test_renewal_and_expiry(monkeypatch):
    monkeypatch.setattr(voice, "_RENEW", 0.02)
    monkeypatch.setattr(voice, "_TIMEOUT", 0.15)
    ack = Mock()
    async with listening(AsyncMock(), ack) as (_, reader, writer, task):
        writer.write(frame(SUBSCRIBE))
        assert await receive(reader) == SUBSCRIBE
        writer.write(frame(SUBSCRIBE))
        assert await receive(reader) == SUBSCRIBE
        with pytest.raises(NodeUnavailable):
            await task
        ack.assert_called_once_with()


async def test_no_voice_port():
    with Peer() as peer:
        async with connected(peer) as (client, _, _):
            task = asyncio.create_task(client.listen_voice(peer.node_id, AsyncMock()))
            await answer(peer, "speaker_info", info())
            with pytest.raises(NodeUnavailable):
                await task


@asynccontextmanager
async def subscribed(handler):
    ready = asyncio.Event()
    async with listening(handler, ready.set) as (client, reader, writer, task):
        writer.write(frame(SUBSCRIBE))
        await ready.wait()
        yield client, reader, writer, task


async def request(client, reader):
    task = asyncio.create_task(client.request_voice_input(NODE_ID))
    packet = await receive(reader)
    assert packet.request_id
    assert packet == VoicePacket(version=1, request_id=packet.request_id, request_voice_input=True)
    return task, packet.request_id


def requested_wake(request_id, run_id=6):
    return frame(VoicePacket(version=1, request_id=request_id, run_id=run_id, wake=""))


async def test_request_requires_confirmed_subscription_for_this_node():
    ready = asyncio.Event()
    async with listening(AsyncMock(), ready.set) as (client, _, writer, listener):
        with pytest.raises(NodeUnavailable):
            await client.request_voice_input(NODE_ID)
        writer.write(frame(SUBSCRIBE))
        await ready.wait()
        with pytest.raises(NodeUnavailable):
            await client.request_voice_input(NODE_ID + 1)
        listener.cancel()
        with pytest.raises(asyncio.CancelledError):
            await listener
        with pytest.raises(NodeUnavailable):
            await client.request_voice_input(NODE_ID)


async def test_requested_wake_uses_the_same_handler_and_pcm_handshake():
    ready = asyncio.Event()
    started = asyncio.Event()

    async def on_wake(run):
        assert run.wake_word == ""
        started.set()
        await ready.wait()
        assert await anext(run.audio()) == b"ab"
        run.stop()

    async with subscribed(on_wake) as (client, reader, writer, _):
        task, request_id = await request(client, reader)
        with pytest.raises(CommandRejected) as exc:
            await client.request_voice_input(NODE_ID)
        assert exc.value.status is AckStatus.BUSY
        writer.write(requested_wake(request_id))
        await task
        await started.wait()
        with pytest.raises(CommandRejected) as exc:
            await client.request_voice_input(NODE_ID)
        assert exc.value.status is AckStatus.BUSY
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await receive(reader)
        ready.set()
        assert await receive(reader) == VoicePacket(version=1, run_id=6, accept=True)
        writer.write(frame(VoicePacket(version=1, run_id=6, pcm=b"ab")))
        assert await receive(reader) == VoicePacket(version=1, run_id=6, stop=True)
        assert await receive(reader) == VoicePacket(version=1, run_id=6, finish=True)


@pytest.mark.parametrize("local_first", [False, True])
async def test_local_wake_never_confirms_an_inflight_request(local_first):
    handler = AsyncMock()
    async with subscribed(handler) as (client, reader, writer, listener):
        task, request_id = await request(client, reader)
        rejection = frame(VoicePacket(version=1, request_id=request_id, rejected=True))
        writer.write(frame(WAKE) + rejection if local_first else rejection + frame(WAKE))
        with pytest.raises(CommandRejected, match="rejected voice input"):
            await task
        assert await receive(reader) == VoicePacket(version=1, run_id=5, finish=True)
        handler.assert_awaited_once()
        assert handler.call_args.args[0].wake_word == WAKE.wake
        assert not listener.done()


@pytest.mark.parametrize("cancel", [False, True])
async def test_abandoned_request_cannot_start_capture_or_resolve_next_request(monkeypatch, cancel):
    handler = AsyncMock()
    async with subscribed(handler) as (client, reader, writer, listener):
        with monkeypatch.context() as settings:
            settings.setattr(voice, "_REQUEST_TIMEOUT", 0.05)
            first, old_id = await request(client, reader)
            if cancel:
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
            else:
                with pytest.raises(CommandUncertain, match="timed out"):
                    await first
        second, new_id = await request(client, reader)
        assert new_id != old_id
        writer.write(frame(VoicePacket(version=1, request_id=old_id, rejected=True)))
        writer.write(
            requested_wake(old_id, 7) + frame(VoicePacket(version=1, run_id=7, finish=True))
        )
        assert await receive(reader) == VoicePacket(version=1, run_id=7, finish=True)
        handler.assert_not_called()
        assert not second.done()
        writer.write(requested_wake(new_id))
        await second
        assert await receive(reader) == VoicePacket(version=1, run_id=6, finish=True)
        handler.assert_awaited_once()
        assert not listener.done()


async def test_queued_wake_processed_after_deadline_before_timer(monkeypatch):
    handler = AsyncMock()
    handle = voice.VoiceSubscription._handle
    loop = asyncio.get_running_loop()

    def delayed(subscription, packet):
        with patch.object(loop, "time", return_value=loop.time() + voice._REQUEST_TIMEOUT):
            handle(subscription, packet)

    monkeypatch.setattr(voice.VoiceSubscription, "_handle", delayed)
    async with subscribed(handler) as (client, reader, writer, listener):
        task, request_id = await request(client, reader)
        writer.write(requested_wake(request_id))
        with pytest.raises(CommandUncertain, match="timed out"):
            await task
        assert await receive(reader) == VoicePacket(version=1, run_id=6, finish=True)
        handler.assert_not_called()
        assert not listener.done()


@pytest.mark.parametrize("disconnect", [True, False])
async def test_pending_request_fails_when_listener_ends(disconnect):
    handler = AsyncMock()
    async with subscribed(handler) as (client, reader, writer, listener):
        task, _ = await request(client, reader)
        if disconnect:
            writer.close()
        else:
            listener.cancel()
        with pytest.raises(NodeUnavailable):
            await task
        handler.assert_not_called()


async def test_route_lost_while_waiting_for_requested_wake():
    handler = AsyncMock()
    async with subscribed(handler) as (client, reader, writer, listener):
        task, request_id = await request(client, reader)
        client._directory.unbind(NODE_ID, client._directory.resolve(NODE_ID))
        writer.write(requested_wake(request_id))
        with pytest.raises(NodeUnavailable):
            await task
        with pytest.raises(NodeUnavailable):
            await listener
        handler.assert_not_called()


@pytest.mark.parametrize(
    "packet",
    [
        VoicePacket(request_id=1, run_id=6, wake=""),
        VoicePacket(version=2, request_id=1, rejected=True),
        VoicePacket(version=1, request_id=1, rejected=False),
        VoicePacket(version=1, rejected=True),
        VoicePacket(version=1, request_id=1, run_id=6, rejected=True),
        VoicePacket(version=1, request_id=1, node_id=NODE_ID, rejected=True),
        VoicePacket(version=1, request_id=1, run_id=6),
        VoicePacket(version=1, request_id=1, wake=""),
        VoicePacket(version=1, run_id=6, wake=""),
        VoicePacket(version=1, request_id=1, run_id=6, wake="Hey Jarvis"),
        VoicePacket(version=1, request_id=1, run_id=6, node_id=NODE_ID, wake=""),
    ],
)
async def test_invalid_response_ends_subscription_without_capture(packet):
    handler = AsyncMock()
    async with subscribed(handler) as (client, reader, writer, listener):
        task, _ = await request(client, reader)
        writer.write(frame(packet))
        with pytest.raises(UmaError):
            await listener
        with pytest.raises(NodeUnavailable):
            await task
        handler.assert_not_called()
