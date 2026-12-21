"""Exercise the Voice Assistant tab over loopback UDP and TCP."""

import asyncio
import wave
from contextlib import asynccontextmanager

import pytest
from py_uma import UmaClient, conductor, device_state
from py_uma.device_state import pb as bridge
from test_app import fill, until
from test_speaker import TEMPERATURE, info, page, sample
from test_voice import frame, receive
from textual.widgets import Button, Checkbox, DataTable, Static
from validation.udp_group import open_udp_group, pb

from uma_console.app import UmaConsole

pytestmark = pytest.mark.asyncio


def voice(**fields):
    return bridge.VoicePacket(version=1, **fields)


def displayed(app, field):
    return str(app.query_one(f"#voice-{field}", Static).content)


def privacy(node, private):
    (address,) = node._sessions
    node.sequence += 1
    node._send(
        conductor.DEVICE,
        pb.Device(
            sequence=node.sequence,
            parts=1,
            schema=device_state.BRIDGE_DEVICE_SCHEMA,
            body=sample(microphone_privacy=private),
        ),
        address,
    )


@asynccontextmanager
async def panel(*, supported=True):
    connections = asyncio.Queue()
    server = await asyncio.start_server(
        lambda reader, writer: connections.put_nowait((reader, writer)), "127.0.0.1", 0
    )
    speaker = info()
    if supported:
        speaker.speaker_info.voice_port = server.sockets[0].getsockname()[1]

    def application(node, payload):
        command = bridge.DeviceCommand.FromString(payload)
        reply = speaker if command.HasField("speaker_info") else page(TEMPERATURE)
        return pb.ACK_STATUS_OK, reply.SerializeToString()

    async with asyncio.timeout(12), server, open_udp_group(application=application) as group:
        node = group.leader
        node.core_topics |= pb.TOPIC_DEVICE
        app = UmaConsole(UmaClient(discover=False))
        async with app.run_test(size=(80, 24)) as pilot:
            await app.client.connect(node.endpoint)
            await until(lambda: app.query_one(DataTable).row_count == 1)
            assert not node.commands
            assert await pilot.click("#--content-tab-voice-tab")
            await until(lambda: len(node.commands) == 2)
            yield pilot, node, connections
        await until(lambda: not node._sessions)


@asynccontextmanager
async def listen(pilot, node, connections):
    assert await pilot.click("#start-voice")
    reader, writer = await connections.get()
    try:
        subscription = voice(node_id=node.node_id, subscribe=True)
        assert await receive(reader) == subscription
        assert displayed(pilot.app, "status") == "Connecting…"
        writer.write(frame(subscription))
        await until(lambda: "Connected" in displayed(pilot.app, "status"))
        assert pilot.app.query_one("#start-voice", Button).disabled
        yield reader, writer
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.parametrize("private", [True, None])
async def test_privacy_blocks_start_and_cancels_pending_acceptance(private, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    async with panel() as (pilot, node, connections):
        start = pilot.app.query_one("#start-voice", Button)
        assert start.disabled
        privacy(node, private)
        await until(lambda: ("muted" if private else "unknown") in displayed(pilot.app, "privacy"))
        assert start.disabled
        privacy(node, False)
        await until(lambda: not start.disabled)
        await fill(pilot, "voice-delay", "4000")
        assert await pilot.click("#voice-record")
        async with listen(pilot, node, connections) as (reader, writer):
            writer.write(frame(voice(run_id=1, wake="Hey Jarvis")))
            await until(lambda: "4000 ms" in displayed(pilot.app, "status"))
            privacy(node, private)
            assert not await reader.read()
            await until(lambda: displayed(pilot.app, "status") == "Disconnected")
            assert start.disabled
            privacy(node, False)
            await until(lambda: not start.disabled)
            assert not pilot.app.query_one("#voice-record", Checkbox).value
            assert connections.empty() and not list(tmp_path.iterdir())


async def test_abort_before_first_audio_does_not_save_a_wav(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    async with panel() as (pilot, node, connections):
        app = pilot.app
        privacy(node, False)
        await until(lambda: not app.query_one("#start-voice", Button).disabled)
        assert await pilot.click("#voice-record")
        async with listen(pilot, node, connections) as (reader, writer):
            writer.write(frame(voice(run_id=1, wake="Wake")))
            assert await receive(reader) == voice(run_id=1, accept=True)
            writer.write(frame(voice(run_id=1, finish=True)))
            await until(lambda: "no audio received" in displayed(app, "history"))
            assert "waiting for a wake" in displayed(app, "status")
            assert not list(tmp_path.iterdir())


async def test_delayed_wakes_meter_and_bounded_separate_wavs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    async with panel() as (pilot, node, connections):
        app = pilot.app
        privacy(node, False)
        await until(lambda: not app.query_one("#start-voice", Button).disabled)
        await fill(pilot, "voice-delay", "5000")
        assert await pilot.click("#start-voice")
        assert "4999" in displayed(app, "status") and connections.empty()
        await fill(pilot, "voice-delay", "150")
        assert await pilot.click("#voice-record")
        async with listen(pilot, node, connections) as (reader, writer):
            writer.write(frame(voice(run_id=1, wake="Hey Jarvis")))
            await until(lambda: "Hey Jarvis" in displayed(app, "history"))
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.03):
                    await receive(reader)
            assert await receive(reader) == voice(run_id=1, accept=True)
            data = b"\x00\xc0" * 512
            packet = frame(voice(run_id=1, pcm=data))
            writer.write(packet)
            await until(lambda: "-6.0 dBFS" in displayed(app, "level"))
            writer.write(packet * 312)
            assert await receive(reader) == voice(run_id=1, stop=True)
            assert await receive(reader) == voice(run_id=1, finish=True)
            writer.write(frame(voice(run_id=2, wake="Second wake")))
            assert await receive(reader) == voice(run_id=2, accept=True)
            writer.write(frame(voice(run_id=2, pcm=b"\x00\x80")))
            await until(lambda: "0.0 dBFS" in displayed(app, "level"))
            assert await pilot.click("#stop-voice")
            assert not await reader.read()
            await until(lambda: displayed(app, "status") == "Disconnected")
            assert displayed(app, "level") == "Peak —"
            history = displayed(app, "history")
            assert "Second wake" in history and "Hey Jarvis" in history
            recordings = []
            for path in tmp_path.glob("*.wav"):
                assert path.name in history
                with wave.open(str(path), "rb") as wav:
                    assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (
                        16000,
                        1,
                        2,
                    )
                    recordings.append(wav.readframes(wav.getnframes()))
            assert sorted(recordings, key=len) == [b"\x00\x80", (data * 313)[:320_000]]


@pytest.mark.parametrize("reason", ["speaker", "tab", "quit", "muted", "feed loss"])
async def test_monitor_only_releases_active_voice_session(reason, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    async with panel() as (pilot, node, connections):
        app = pilot.app
        privacy(node, False)
        await until(lambda: not app.query_one("#start-voice", Button).disabled)
        async with listen(pilot, node, connections) as (reader, writer):
            writer.write(frame(voice(run_id=1, wake="Wake")))
            assert await receive(reader) == voice(run_id=1, accept=True)
            writer.write(frame(voice(run_id=1, pcm=bytes(256))))
            await until(lambda: "dBFS" in displayed(app, "level"))
            if reason == "speaker":
                other = node.group.nodes[1]
                await app.client.connect(other.endpoint)
                await until(lambda: app.query_one(DataTable).row_count == 2)
                assert await pilot.click("#speakers", offset=(2, 2))
            elif reason == "tab":
                assert await pilot.click("#--content-tab-speaker-tab")
            elif reason == "quit":
                await pilot.press("q")
            elif reason == "feed loss":
                ((address, (session, _)),) = node._sessions.items()
                node._send(
                    conductor.SUBSCRIBE_REPLY,
                    pb.SubscribeReply(
                        session=session, cookie=node.cookie, topics=conductor.STATE_TOPICS
                    ),
                    address,
                )
                await until(lambda: "unknown" in displayed(app, "privacy"))
                assert app.query_one("#start-voice", Button).disabled
            else:
                privacy(node, True)
            assert not await reader.read()
            assert not list(tmp_path.iterdir())


async def test_unsupported_speaker_cannot_listen():
    async with panel(supported=False) as (pilot, node, connections):
        privacy(node, False)
        await until(lambda: "privacy off" in displayed(pilot.app, "privacy"))
        assert "voice unavailable" in displayed(pilot.app, "privacy")
        assert pilot.app.query_one("#start-voice", Button).disabled
        assert connections.empty()


async def test_refused_connection_does_not_claim_voice_or_retry():
    async with panel() as (pilot, node, connections):
        start = pilot.app.query_one("#start-voice", Button)
        privacy(node, False)
        await until(lambda: not start.disabled)
        assert await pilot.click("#start-voice")
        reader, writer = await connections.get()
        assert (await receive(reader)).subscribe
        writer.close()
        await writer.wait_closed()
        await until(lambda: not start.disabled)
        assert "only one voice client" in displayed(pilot.app, "status")
        assert connections.empty()
