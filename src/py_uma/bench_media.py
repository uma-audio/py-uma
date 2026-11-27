# SPDX-License-Identifier: LicenseRef-Proprietary

"""Media fixtures and synchronous operation waits for bench tests.

Adapted from tools/hil/hil/media.py in firmware at
3d26eaeaecad7ae9a33a1241ec08d3eff3357b45. See _generated/FIRMWARE-LICENSE.
"""

from __future__ import annotations

import io
import struct
import subprocess
import tempfile
import time
import wave
from collections.abc import Callable
from pathlib import Path

RATE = 48_000
FLAC_BLOCK = 4608
TERMINAL = frozenset({"finished", "failed", "cancelled"})
POLL_S = 0.2


def wait_for[T](read: Callable[[], T], predicate: Callable[[T], bool], timeout: float, description: str) -> T:
    """Poll a bench readback until the predicate holds, keeping the last value on timeout."""
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        last = read()
        if predicate(last):
            return last
        time.sleep(POLL_S)
    raise RuntimeError(f"{description} timed out after {timeout:g} s; last value: {last}")


def wait_for_media_state(
    read: Callable[[], dict], operation: str, state: str, *, label: str, timeout: float = 30.0
) -> dict:
    """Wait for the requested operation state or report an earlier terminal outcome."""
    result = wait_for(
        read, lambda reply: reply["state"] == state or reply["state"] in TERMINAL,
        timeout, f"{label} operation {operation} to reach {state}",
    )
    if result["state"] != state:
        raise RuntimeError(f"{label} expected {state}: {result}")
    return result


def pcm_wave(path: str | Path, channels: int) -> int:
    """Check for nonempty 48 kHz PCM S16 WAV with the requested channels and return frames."""
    with wave.open(str(path), "rb") as source:
        if (
            (source.getframerate(), source.getsampwidth(), source.getnchannels()) != (RATE, 2, channels)
            or source.getnframes() == 0
        ):
            raise RuntimeError(f"{path} must be a nonempty {channels}-channel 48 kHz PCM S16 WAV")
        return source.getnframes()


def wave_bytes(pcm: bytes, channels: int) -> bytes:
    """Wrap signed 16-bit PCM in a 48 kHz WAV container."""
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(RATE)
        wav.writeframes(pcm)
    return output.getvalue()


def fixtures(
    music: str | Path, announcement: str | Path | None = None
) -> tuple[dict[str, bytes], int, int]:
    """Build a two-second music excerpt and an announcement, with their frame counts."""
    music_frames = min(pcm_wave(music, 2), 2 * RATE)
    with wave.open(str(music), "rb") as source:
        music_bytes = source.readframes(music_frames)
    if len(music_bytes) != 4 * music_frames:
        raise RuntimeError(f"{music} has truncated PCM")
    if announcement:
        clip_frames = pcm_wave(announcement, 1)
        if clip_frames > 10 * RATE:
            raise RuntimeError("the bench announcement must be at most 10 seconds")
        with wave.open(str(announcement), "rb") as source:
            clip_bytes = source.readframes(clip_frames)
        if len(clip_bytes) != 2 * clip_frames:
            raise RuntimeError(f"{announcement} has truncated PCM")
    else:
        clip_frames = music_frames
        clip_bytes = b"".join(
            struct.pack("<h", (left + right) // 8)
            for left, right in struct.iter_unpack("<hh", music_bytes)
        )
    assets = {
        "track": wave_bytes(music_bytes, 2),
        "clip": wave_bytes(clip_bytes, 1),
        "clip-tail": wave_bytes(struct.pack("<h", 2000), 1),
    }
    return assets, music_frames, clip_frames


def flac_encoder(source: str | Path, destination: str, *, live: bool = False) -> list[str]:
    """Build the ffmpeg command for finite or paced continuous FLAC at the bench block size."""
    pacing = ["-re", "-stream_loop", "-1"] if live else []
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *pacing,
        "-i", str(source), "-c:a", "flac", "-frame_size", str(FLAC_BLOCK),
        "-f", "flac", destination,
    ]


def finite_flac(wav: bytes, frames: int) -> tuple[bytes, int]:
    """Encode a WAV excerpt with ffmpeg, aligned to whole FLAC blocks when long enough."""
    frames = min(frames, 8 * FLAC_BLOCK)
    frames = frames - frames % FLAC_BLOCK or frames
    with wave.open(io.BytesIO(wav), "rb") as stream:
        pcm = stream.readframes(frames)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "track.flac"
        encoded = subprocess.run(
            flac_encoder("pipe:0", str(path)), input=wave_bytes(pcm, 2),
            capture_output=True, timeout=10,
        )
        if encoded.returncode != 0:
            raise RuntimeError(f"finite FLAC encoding failed: {encoded.stderr.decode(errors='replace')}")
        return path.read_bytes(), frames
