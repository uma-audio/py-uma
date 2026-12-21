"""Loopback voice subscriptions over the advertised native endpoint."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest
from test_diagnostics import connected
from test_speaker import answer, info
from test_transport import NODE_ID, Peer

from py_uma import NodeUnavailable, UmaError, voice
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
                yield reader, writer, task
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

    async with listening(on_wake, ack) as (reader, writer, _):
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

    async with listening(on_wake) as (reader, writer, task):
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

    async with listening(on_wake) as (reader, writer, _):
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
        WAKE,
    ],
)
async def test_invalid_handshake_never_dispatches_a_wake(packet):
    handler = AsyncMock()
    async with listening(handler) as (_, writer, task):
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

    async with listening(on_wake) as (reader, writer, task):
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
    async with listening(AsyncMock(), ack) as (reader, writer, task):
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
