"""One local wake at a time over the speaker's native TCP voice stream."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from typing import Any

from google.protobuf.message import DecodeError  # type: ignore[import-untyped]

from ._device import pb
from .errors import NodeUnavailable, UmaError
from .models import SpeakerInfo

_VERSION = 1
_RENEW = 1.0
_TIMEOUT = 3.0
_MAX_PACKET = 1056
# Allow a full five-second pre-roll plus a second of live speech at 8 ms per frame.
_MAX_CHUNKS = 750


def _send(writer: asyncio.StreamWriter, **fields: int) -> None:
    data = pb.VoicePacket(version=_VERSION, **fields).SerializeToString()
    writer.write(len(data).to_bytes(4, "little") + data)


async def _receive(reader: asyncio.StreamReader) -> Any:
    size = int.from_bytes(await reader.readexactly(4), "little")
    if not 0 < size <= _MAX_PACKET:
        raise UmaError("Invalid voice frame size")
    packet = pb.VoicePacket.FromString(await reader.readexactly(size))
    if packet.version != _VERSION:
        raise UmaError("Missing or incompatible voice version")
    return packet


class VoiceRun:
    """A local wake and its optional 16 kHz mono S16LE microphone stream."""

    def __init__(self, wake_word: str, run_id: int, writer: asyncio.StreamWriter) -> None:
        self.wake_word = wake_word
        self._id = run_id
        self._writer = writer
        self._audio: asyncio.Queue[bytes] = asyncio.Queue(maxsize=_MAX_CHUNKS)
        self._accepted = False
        self._stopped = False

    async def audio(self) -> AsyncIterator[bytes]:
        """Accept on first read and yield raw PCM until capture stops."""
        if self._accepted or self._stopped:
            raise RuntimeError("Voice audio can only be opened once per wake")
        self._accepted = True
        _send(self._writer, run_id=self._id, accept=True)
        while chunk := await self._audio.get():
            yield chunk

    def stop(self) -> None:
        """End microphone capture while keeping the run open for a reply."""
        if self._accepted and not self._stopped:
            _send(self._writer, run_id=self._id, stop=True)
            self._discard_audio()

    def _discard_audio(self) -> None:
        self._stopped = True
        while not self._audio.empty():
            self._audio.get_nowait()
        self._audio.put_nowait(b"")

    def _feed(self, pcm: bytes) -> None:
        if not self._accepted or not 0 < len(pcm) <= 1024 or len(pcm) % 2:
            raise UmaError("Invalid voice audio")
        if not self._stopped:  # Frames already in flight can cross stop.
            if self._audio.full():
                raise UmaError("Voice consumer fell behind")
            self._audio.put_nowait(pcm)


async def listen(
    host: str,
    info: SpeakerInfo,
    on_wake: Callable[[VoiceRun], Awaitable[None]],
    on_connected: Callable[[], None] | None,
    current: Callable[[], bool],
) -> None:
    """Keep reading control frames while a handler consumes audio or plays a reply."""
    loop = asyncio.get_running_loop()
    writer = None
    receiving: asyncio.Task[Any] | None = None
    handler: asyncio.Future[None] | None = None
    run: VoiceRun | None = None
    subscribed = False
    try:
        async with asyncio.timeout(_TIMEOUT):
            reader, writer = await asyncio.open_connection(host, info.voice_port)
        renew = loop.time()
        expires = renew + _TIMEOUT
        while True:
            now = loop.time()
            if now >= expires or not current():
                raise NodeUnavailable(info.node_id)
            if now >= renew:
                _send(writer, subscribe=True, node_id=info.node_id)
                async with asyncio.timeout_at(expires):
                    await writer.drain()
                renew = now + _RENEW

            if receiving is None:
                receiving = asyncio.create_task(_receive(reader))
            pending: set[asyncio.Future[Any]] = {receiving}
            if handler is not None:
                pending.add(handler)
            await asyncio.wait(
                pending,
                timeout=min(renew, expires) - loop.time(),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if receiving.done():
                packet = receiving.result()
                receiving = None
                if packet.subscribe:
                    if packet.run_id or packet.node_id != info.node_id:
                        raise UmaError("Invalid voice subscription")
                    if not subscribed and on_connected:
                        on_connected()
                    subscribed = True
                    expires = loop.time() + _TIMEOUT
                elif not subscribed or packet.node_id or not packet.run_id:
                    raise UmaError("Invalid voice identity")
                elif packet.wake:
                    if handler is not None or len(packet.wake.encode()) > 31:
                        raise UmaError("Invalid voice wake")
                    run = VoiceRun(packet.wake, packet.run_id, writer)
                    handler = asyncio.ensure_future(on_wake(run))
                elif run is None or packet.run_id != run._id:
                    raise UmaError("Unexpected voice run")
                elif packet.pcm:
                    run._feed(packet.pcm)
                elif packet.finish:
                    run._discard_audio()
                    run = None
                    if handler is not None:
                        handler.cancel()
                else:
                    raise UmaError("Invalid voice payload")

            if handler is not None and handler.done():
                if run is not None:
                    # Keep the stopped ID until the next wake to drain in-flight frames.
                    run._discard_audio()
                    _send(writer, run_id=run._id, finish=True)
                if not handler.cancelled():
                    handler.result()
                handler = None
    except (OSError, asyncio.IncompleteReadError, DecodeError) as exc:
        raise NodeUnavailable(info.node_id) from exc
    finally:
        if writer is not None:
            writer.close()
        if run is not None:
            run._discard_audio()
        tasks = [task for task in (receiving, handler) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if writer is not None:
            with suppress(OSError):
                await writer.wait_closed()
