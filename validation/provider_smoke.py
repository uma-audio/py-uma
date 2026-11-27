"""Exercise the public provider API against two standalone test speakers."""

import argparse
import asyncio
import math
from contextlib import AsyncExitStack, aclosing

from py_uma import (
    Availability,
    MediaKind,
    MediaOperation,
    MediaState,
    NodeId,
    NodeSnapshot,
    Role,
    UmaClient,
    Volume,
)


async def discover_pair(
    client: UmaClient, leader_id: NodeId, follower_id: NodeId, timeout: float
) -> tuple[NodeSnapshot, NodeSnapshot]:
    async with asyncio.timeout(timeout), aclosing(client.watch_nodes()) as changes:
        async for snapshots in changes:
            online = {
                node.node_id: node
                for node in snapshots
                if node.availability is Availability.ONLINE and node.role is not None
            }
            if leader_id in online and follower_id in online:
                return online[leader_id], online[follower_id]
    raise RuntimeError("client closed during discovery")


async def wait_media(
    client: UmaClient, operation: MediaOperation, state: MediaState, timeout: float
) -> None:
    async with asyncio.timeout(timeout):
        while True:
            status = await client.media_status(operation, timeout=timeout)
            if status.state is state:
                return
            if status.state.terminal:
                raise RuntimeError(f"{operation.kind} ended in {status.state}: {status.error}")
            await asyncio.sleep(0.05)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def matches_volume(volume: Volume | None, level: float, *, muted: bool) -> bool:
    return (
        volume is not None
        and volume.muted is muted
        and math.isclose(volume.level, level, abs_tol=2 / 65535)
    )


async def wait_follower_volume(
    client: UmaClient,
    follower_id: NodeId,
    level: float,
    timeout: float,
    *,
    leader_id: NodeId | None = None,
) -> None:
    async with asyncio.timeout(timeout), aclosing(client.watch_nodes()) as changes:
        async for snapshots in changes:
            for node in snapshots:
                if leader_id is None and node.node_id == follower_id:
                    if matches_volume(node.volume, level, muted=False):
                        return
                if leader_id is not None and node.node_id == leader_id:
                    if any(
                        member.node_id == follower_id
                        and matches_volume(member.volume, level, muted=False)
                        for member in node.members or ()
                    ):
                        return
    raise RuntimeError("client closed before follower volume was confirmed")


async def run_provider_smoke(
    client: UmaClient,
    leader_id: NodeId,
    follower_id: NodeId,
    music_url: str,
    announcement_url: str,
    *,
    timeout: float = 15.0,
) -> None:
    if leader_id == follower_id:
        raise ValueError("the scenario requires two distinct node IDs")
    leader, follower = await discover_pair(client, leader_id, follower_id, timeout)
    for node in (leader, follower):
        if node.role is not Role.STANDALONE or node.volume is None:
            raise RuntimeError(f"start with standalone node {node.node_id:016x} and known volume")

    async with AsyncExitStack() as cleanup:
        for node in (leader, follower):
            assert node.volume is not None
            cleanup.push_async_callback(
                client.set_volume, node.node_id, level=node.volume.level, muted=node.volume.muted
            )

        cleanup.push_async_callback(client.leave, follower_id, timeout=timeout)
        joined = await client.join(follower_id, leader_id, timeout=timeout)
        require(
            joined.node.leader_id == leader_id and joined.node.subscribed_to_leader is True,
            "follower did not confirm the leader",
        )
        require(
            joined.leader is not None
            and any(member.node_id == follower_id for member in joined.leader.members or ()),
            "leader did not confirm the follower",
        )

        changed = await client.set_volume(leader_id, level=0.25, muted=False)
        require(matches_volume(changed.volume, 0.25, muted=False), "leader level was not confirmed")
        changed = await client.set_volume(follower_id, level=0.125, muted=True)
        require(
            matches_volume(changed.volume, 0.125, muted=True),
            "member level and mute were not confirmed",
        )
        changed = await client.set_volume(follower_id, muted=False)
        require(
            matches_volume(changed.volume, 0.125, muted=False), "member unmute was not confirmed"
        )

        # Wait for the leader to observe the independent volume before it
        # computes its group scale from the members' reported levels.
        await wait_follower_volume(client, follower_id, 0.125, timeout, leader_id=leader_id)
        scaled = await client.set_group_volume(leader_id, 0.5)
        require(
            matches_volume(scaled.volume, 0.5, muted=False),
            "group volume was not confirmed on the leader",
        )
        await wait_follower_volume(client, follower_id, 0.25, timeout)

        # Route from a follower ID while preserving the actual accepting node.
        music = await client.play_music(follower_id, music_url, timeout=timeout)
        cleanup.push_async_callback(client.stop_media, music, timeout=timeout)
        require(
            music.node_id == leader_id and music.kind is MediaKind.MUSIC,
            "music was not submitted to the leader",
        )
        await wait_media(client, music, MediaState.RENDERING, timeout)

        announcement = await client.announce(follower_id, announcement_url, timeout=timeout)
        require(
            announcement.node_id == follower_id and announcement.kind is MediaKind.ANNOUNCEMENT,
            "announcement was not accepted by the selected speaker",
        )
        try:
            await wait_media(client, announcement, MediaState.FINISHED, timeout)
        except BaseException:
            await client.stop_media(announcement, timeout=timeout)
            raise
        status = await client.media_status(music, timeout=timeout)
        require(status.state is MediaState.RENDERING, "group music stopped during the announcement")

    follower_after = client.get_node(follower_id)
    leader_after = client.get_node(leader_id)
    require(
        follower_after is not None and follower_after.role is Role.STANDALONE,
        "follower did not return to standalone",
    )
    require(
        leader_after is not None and leader_after.role is Role.STANDALONE,
        "leader did not return to standalone",
    )


async def run(args: argparse.Namespace) -> None:
    async with UmaClient() as client:
        await run_provider_smoke(
            client,
            args.leader,
            args.follower,
            args.music_url,
            args.announcement_url,
            timeout=args.timeout,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("leader", type=lambda value: int(value, 16), help="leader's hex node ID")
    parser.add_argument(
        "follower", type=lambda value: int(value, 16), help="follower's hex node ID"
    )
    parser.add_argument("music_url", help="reachable long-running stereo WAV or FLAC")
    parser.add_argument("announcement_url", help="reachable short mono WAV")
    parser.add_argument("--timeout", type=float, default=15.0)
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
