"""Portable WAV fixtures and media operation waits used by firmware's bench."""

import io
import struct
import subprocess
import wave
from pathlib import Path

import pytest

from py_uma import bench_media


def pcm(wav, channels):
    with wave.open(io.BytesIO(wav), "rb") as stream:
        assert (stream.getframerate(), stream.getsampwidth(), stream.getnchannels()) == (48000, 2, channels)
        return stream.readframes(stream.getnframes())


def test_fixtures_keep_stereo_pcm_and_make_a_quieter_mono_clip(tmp_path):
    frame = struct.pack("<hh", 3200, -640)
    track = tmp_path / "track.wav"
    track.write_bytes(bench_media.wave_bytes(frame * 97000, 2))

    assets, music_frames, clip_frames = bench_media.fixtures(track)
    assert (music_frames, clip_frames) == (96000, 96000)
    assert pcm(assets["track"], 2) == frame * 96000
    assert pcm(assets["clip"], 1) == struct.pack("<h", 320) * 96000
    assert pcm(assets["clip-tail"], 1) == struct.pack("<h", 2000)

    clip = tmp_path / "clip.wav"
    clip.write_bytes(bench_media.wave_bytes(b"\x01\x00" * 57, 1))
    explicit, _, clip_frames = bench_media.fixtures(track, clip)
    assert clip_frames == 57
    assert pcm(explicit["clip"], 1) == b"\x01\x00" * 57

    clip.write_bytes(bench_media.wave_bytes(bytes(2 * 480001), 1))
    with pytest.raises(RuntimeError, match="at most 10 seconds"):
        bench_media.fixtures(track, clip)
    track.write_bytes(bench_media.wave_bytes(bytes(80), 2)[:-4])
    with pytest.raises(RuntimeError, match="truncated PCM"):
        bench_media.fixtures(track)


def test_finite_flac_preserves_whole_blocks_and_live_flags(monkeypatch):
    def encode(args, *, input, capture_output, timeout):
        assert args[:-1] == [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
            "-c:a", "flac", "-frame_size", "4608", "-f", "flac",
        ]
        assert pcm(input, 2) == bytes(4 * 8 * 4608)
        assert capture_output and timeout == 10
        Path(args[-1]).write_bytes(b"fLaC")
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(bench_media.subprocess, "run", encode)
    wav = bench_media.wave_bytes(bytes(4 * 96000), 2)
    assert bench_media.finite_flac(wav, 96000) == (b"fLaC", 8 * 4608)
    assert bench_media.flac_encoder("track.wav", "pipe:1", live=True)[5:9] == [
        "-re", "-stream_loop", "-1", "-i",
    ]


def test_operation_wait_stops_at_a_terminal_outcome_and_reports_last_value(monkeypatch):
    times = iter((0, 0.1, 0.3, 0.5))
    monkeypatch.setattr(bench_media.time, "monotonic", lambda: next(times))
    slept = []
    monkeypatch.setattr(bench_media.time, "sleep", slept.append)
    replies = iter(({"state": "buffering"}, {"state": "rendering", "position_frames": 48000}))
    assert bench_media.wait_for_media_state(lambda: next(replies), "track", "rendering", label="speaker") == {
        "state": "rendering", "position_frames": 48000,
    }
    assert slept == [0.2]

    times = iter((0, 0.1, 0.3, 0.5))
    with pytest.raises(RuntimeError, match="speaker expected rendering: .*failed"):
        bench_media.wait_for_media_state(
            lambda: {"state": "failed", "error": 42}, "track", "rendering", label="speaker"
        )
    assert slept == [0.2]

    times = iter((0, 0.1, 0.3, 0.5))
    with pytest.raises(RuntimeError, match="track to reach rendering timed out after 0.4 s; last value: .*buffering"):
        bench_media.wait_for_media_state(
            lambda: {"state": "buffering"}, "track", "rendering", label="speaker", timeout=0.4
        )
    assert slept == [0.2, 0.2, 0.2]
