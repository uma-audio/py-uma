"""Monitor a selected speaker's local wakes and optional microphone recordings."""

import asyncio
import math
import struct
import wave
from collections import deque
from contextlib import aclosing, suppress
from datetime import datetime
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile

from py_uma import NodeId, UmaClient, UmaError, VoiceRun
from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Button, Checkbox, Input, Label, Static, TabPane
from textual.worker import Worker, get_current_worker

_RATE = 16_000
_CAPTURE_SECONDS = 10
_ACCEPT_DEADLINE_MS = 5_000


def _meter(peak: int, duration: float) -> str:
    db = 20 * math.log10(peak / 32_768) if peak else -math.inf
    bars = round(max(0, 60 + db) / 3)
    return f"Peak {'█' * bars}{'·' * (20 - bars)} {db:.1f} dBFS · {duration:.1f} s"


def _save_wav(node_id: NodeId, audio: bytearray) -> str:
    file = NamedTemporaryFile(prefix=f"uma-{node_id:016x}-", suffix=".wav", dir=".", delete=False)
    path = Path(file.name)
    try:
        with file, wave.open(file, "wb") as output:
            output.setparams((1, 2, _RATE, 0, "NONE", "not compressed"))
            output.writeframes(audio)
    except (OSError, wave.Error):
        path.unlink(missing_ok=True)
        raise
    return path.name


class VoicePanel(TabPane):
    def __init__(self, client: UmaClient) -> None:
        super().__init__("Voice Assistant", id="voice-tab")
        self._client = client
        self._node_id: NodeId | None = None
        self._watch: Worker[None] | None = None
        self._listener: asyncio.Task[None] | None = None
        self._available = False
        self._events: deque[str] = deque(maxlen=12)
        self._privacy = Static("Select an online speaker.", id="voice-privacy", markup=False)
        self._status = Static("Disconnected", id="voice-status", markup=False)
        self._delay = Input("0", type="integer", max_length=4, id="voice-delay")
        self._record = Checkbox("Record WAVs in current directory", id="voice-record")
        self._start = Button("Start listening", id="start-voice", variant="primary", disabled=True)
        self._stop = Button("Stop", id="stop-voice", disabled=True)
        self._level = Static("Peak —", id="voice-level", markup=False)
        self._history = Static("No wakes yet.", id="voice-history", markup=False)

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield self._privacy
            yield self._status
            with Horizontal(classes="row"):
                yield Label(f"Accept delay (0–{_ACCEPT_DEADLINE_MS - 1} ms) ")
                yield self._delay
            yield self._record
            with Horizontal(classes="row"):
                yield self._start
                yield self._stop
            yield Static(f"Up to {_CAPTURE_SECONDS} s of audio per wake")
            yield self._level
            yield Static("Recent wakes")
            yield self._history

    def select(self, node_id: NodeId | None) -> None:
        if node_id == self._node_id:
            return
        if self._watch is not None:
            self._watch.cancel()
            self._watch = None
        self._node_id = node_id
        self._record.value = False
        self._set_privacy(None, 0)
        self._status.update("Disconnected")
        if node_id is None:
            self._privacy.update("Select an online speaker.")
        else:
            self._watch = self.run_worker(partial(self._watch_privacy, node_id), name="privacy")

    async def on_unmount(self) -> None:
        self._disconnect()
        if self._watch is not None:
            if not self._watch.is_cancelled:
                self._watch.cancel()
            await asyncio.gather(self._watch.wait(), return_exceptions=True)
        if self._listener is not None:
            await asyncio.gather(self._listener, return_exceptions=True)

    async def _watch_privacy(self, node_id: NodeId) -> None:
        while True:
            try:
                async with aclosing(self._client.watch_speaker(node_id)) as updates:
                    async for sample in updates:
                        self._set_privacy(sample.microphone_privacy, sample.catalog.info.voice_port)
            except (UmaError, OSError, ValueError):
                pass
            finally:
                if self._watch is get_current_worker():
                    self._set_privacy(None, 0)
            self._privacy.update("Microphone privacy unknown · retrying speaker feed…")
            await asyncio.sleep(2)

    def _set_privacy(self, private: bool | None, port: int) -> None:
        state = {True: "on (muted)", False: "off", None: "unknown"}[private]
        endpoint = f"TCP {port}" if port else "voice unavailable"
        self._privacy.update(f"Microphone privacy {state} · {endpoint}")
        self._available = private is False and bool(port)
        if not self._available:
            self._disconnect()
        self._controls()

    def _controls(self) -> None:
        active = self._listener is not None
        self._start.disabled = active or not self._available
        self._stop.disabled = not active
        self._record.disabled = self._delay.disabled = active

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button is self._stop:
            self._disconnect()
            return
        if self._listener is not None or not self._available or self._node_id is None:
            return
        value = self._delay.value
        if not value.isdecimal() or int(value) >= _ACCEPT_DEADLINE_MS:
            self._status.update(f"Enter a delay from 0 to {_ACCEPT_DEADLINE_MS - 1} ms.")
            return
        self._status.update("Connecting…")
        self._listener = asyncio.create_task(
            self._listen(self._node_id, int(value), self._record.value)
        )
        self._listener.add_done_callback(self._disconnected)
        self._controls()

    def _disconnect(self) -> None:
        if self._listener is not None and not self._listener.cancelling():
            self._listener.cancel()

    def _listening(self) -> bool:
        return self._available and self._listener is not None and not self._listener.cancelling()

    def _disconnected(self, task: asyncio.Task[None]) -> None:
        self._listener = None
        self._record.value = False
        self._controls()
        self._status.update("Disconnected")
        if not task.cancelled() and (error := task.exception()):
            self._status.update(f"Disconnected · {error} (only one voice client can connect)")

    def _log(self, message: str) -> None:
        self._events.appendleft(f"{datetime.now():%H:%M:%S} · {message}")
        self._history.update("\n".join(self._events))

    async def _listen(self, node_id: NodeId, delay: int, record: bool) -> None:
        def connected() -> None:
            self._status.update("Connected · waiting for a wake")

        async def wake(run: VoiceRun) -> None:
            self._log(f"{node_id:016x} · {run.wake_word}")
            try:
                if delay:
                    self._status.update(f"Connected · accepting after {delay} ms")
                    await asyncio.sleep(delay / 1_000)
                if self._listening():
                    await self._capture(run, node_id, record)
            finally:
                self._level.update("Peak —")
                connected()

        await self._client.listen_voice(node_id, wake, on_connected=connected)

    async def _capture(self, run: VoiceRun, node_id: NodeId, record: bool) -> None:
        self._status.update("Connected · recording WAV" if record else "Connected · monitoring")
        limit = _RATE * _CAPTURE_SECONDS * 2
        received = peak = 0
        refresh = 0.0
        recording = bytearray()
        loop = asyncio.get_running_loop()
        try:
            # Buffered audio can arrive faster than real time. Bound both bytes and time.
            with suppress(TimeoutError):
                async with asyncio.timeout(_CAPTURE_SECONDS):
                    async for chunk in run.audio():
                        if not self._listening():
                            return
                        data = chunk[: limit - received]
                        if record:
                            recording.extend(data)
                        received += len(data)
                        peak = max(peak, max(abs(n) for (n,) in struct.iter_unpack("<h", data)))
                        now = loop.time()
                        if now >= refresh:
                            self._level.update(_meter(peak, received / (2 * _RATE)))
                            refresh, peak = now + 0.1, 0
                        if received >= limit:
                            break
            run.stop()
        finally:
            result = "audio received" if received else "no audio received"
            try:
                if recording:
                    result = _save_wav(node_id, recording)
            except (OSError, wave.Error) as error:
                result = f"WAV recording failed · {error}"
            self._log(f"{received / (2 * _RATE):.3f} s · {result}")
