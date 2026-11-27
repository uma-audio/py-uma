"""Run the public smoke and the README example in the runtime-only environment."""

import asyncio
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

from py_uma.bench_diagnostics import pb as bridge
from validation.udp_group import open_udp_group

CHILD = """
import asyncio
import json
import runpy
import sys
from pathlib import Path

import py_uma
from zeroconf import IPVersion
from zeroconf.asyncio import AsyncZeroconf

assert Path(py_uma.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
mode, source, arguments = sys.argv[1:]
leader, follower, music, clip = json.loads(arguments)
async def exercise():
    async with AsyncZeroconf(interfaces=["127.0.0.1"], ip_version=IPVersion.V4Only) as zc:
        if mode == "smoke":
            smoke = runpy.run_path(source)["run_provider_smoke"]
            async with py_uma.UmaClient(zeroconf=zc) as client:
                await smoke(client, leader, follower, music, clip, timeout=10)
        else:
            code = Path(source).read_text().split("## Provider example", 1)[1].split("```python", 1)[1]
            code = code.split("```", 1)[0]
            scope = {}
            exec(compile(code, source, "exec"), scope)
            status = await scope["play_rooms"](leader, follower, music, clip, zeroconf=zc)
            assert status.state is py_uma.MediaState.FINISHED, status
asyncio.run(exercise())
"""
ROOT = Path(__file__).resolve().parents[1]
MUSIC = "https://player.local/track.flac?signature=a%2Fb%3D"
CLIP = "http://player.local/clip.wav"


async def execute(python: Path, work: Path, mode: str, source: Path) -> None:
    from test_media import MediaBoard  # type: ignore[import-not-found]

    boards: defaultdict[int, MediaBoard] = defaultdict(MediaBoard)

    def application(node, payload):
        command = bridge.DeviceCommand.FromString(payload)
        status, reply = boards[node.node_id].handle(node, command)
        return status, reply.SerializeToString()

    async with open_udp_group(application=application) as group, group.advertise():
        leader, follower = group.nodes
        initial = leader.volume, follower.volume
        child = await asyncio.create_subprocess_exec(
            python, "-I", "-c", CHILD, mode, source,
            json.dumps([leader.node_id, follower.node_id, MUSIC, CLIP]),
            cwd=work, env={**os.environ, "PATH": str(python.parent)},
        )
        try:
            if await asyncio.wait_for(child.wait(), timeout=40) != 0:
                raise RuntimeError(f"installed provider {mode} exited {child.returncode}")
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()
        (track,) = boards[leader.node_id].history.values()
        (clip,) = boards[follower.node_id].history.values()
        assert (track.action, track.url, track.state) == ("play_music", MUSIC, "cancelled")
        assert (clip.action, clip.url, clip.state) == ("play_announcement", CLIP, "finished")
        assert (leader.volume, follower.volume) == initial
        assert follower.leader_id == follower.node_id and not leader.members
        print(f"{mode}: installed provider passed the two-peer UDP scenario")


async def main() -> None:
    runtime, work = map(Path, sys.argv[1:])
    await execute(runtime, work, "smoke", ROOT / "validation" / "provider_smoke.py")
    await execute(runtime, work, "readme", ROOT / "README.md")


if __name__ == "__main__":
    asyncio.run(main())
