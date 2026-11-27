import asyncio
from contextlib import aclosing, asynccontextmanager
from dataclasses import FrozenInstanceError, replace

import pytest

from py_uma import (
    Availability,
    Endpoint,
    NodeSnapshot,
    NodeUnavailable,
    NowPlaying,
    PlaybackState,
    UmaClient,
    UnknownNode,
    Volume,
)
from py_uma._nodes import NodeDirectory
from py_uma._runtime import Runtime


def test_snapshot_preserves_explicit_zero_false_and_empty_values():
    empty = NodeSnapshot(1)
    state = NodeSnapshot(
        1,
        subscribed_to_leader=False,
        volume=Volume(0, False),
        members=(),
        sources=(),
        now_playing=NowPlaying(PlaybackState.STOPPED, position_ms=0, duration_ms=0),
    )
    assert empty.volume is None
    assert empty.members is None
    assert empty.subscribed_to_leader is None
    assert state.volume == Volume(0, False)
    assert state.members == ()
    assert state.sources == ()
    assert state.subscribed_to_leader is False
    assert state.now_playing.position_ms == 0
    assert state.now_playing.duration_ms == 0
    with pytest.raises(FrozenInstanceError):
        state.node_id = 2


def test_route_move_uses_id_and_late_unbind_cannot_drop_current_route():
    nodes = NodeDirectory()
    original = Endpoint("192.0.2.1")
    renamed = NodeSnapshot(100, name="Kitchen", endpoint=original)
    with pytest.raises(UnknownNode):
        nodes.resolve(100)
    nodes.publish(renamed)
    with pytest.raises(NodeUnavailable):
        nodes.resolve(100)
    nodes.bind(100, original)
    nodes.publish(replace(renamed, name="Office"))
    moved = Endpoint("192.0.2.2")
    nodes.bind(100, moved)
    nodes.unbind(100, original)
    assert nodes.resolve(100) == moved
    assert nodes.lookup(100).name == "Office"


def test_verified_endpoint_reassignment_invalidates_previous_node_route():
    nodes = NodeDirectory()
    original = Endpoint("192.0.2.1", audio_port=4000)
    updated = Endpoint("192.0.2.1", audio_port=4001)
    nodes.bind(100, original)
    nodes.publish(NodeSnapshot(100, endpoint=original, availability=Availability.ONLINE))
    nodes.bind(200, updated)
    nodes.unbind(100, original)
    with pytest.raises(NodeUnavailable):
        nodes.resolve(100)
    assert nodes.lookup(100).availability is Availability.OFFLINE
    assert nodes.resolve(200) == updated


@pytest.mark.asyncio
async def test_watchers_coalesce_independently_and_close_wakes_waiters():
    nodes = NodeDirectory()
    async with aclosing(nodes.changes()) as fast, aclosing(nodes.changes()) as slow:
        assert await anext(fast) == await anext(slow) == ()
        first = NodeSnapshot(1)
        nodes.publish(first)
        assert await anext(fast) == (first,)
        latest = replace(first, volume=Volume(0.5, True))
        other = NodeSnapshot(2)
        nodes.publish(other)
        nodes.publish(latest)
        assert await anext(slow) == await anext(fast) == (latest, other)
        nodes.forget(1)
        assert await anext(fast) == (other,)
        waiting = asyncio.create_task(anext(fast))
        await asyncio.sleep(0)
        nodes.close()
        async with asyncio.timeout(1):
            with pytest.raises(StopAsyncIteration):
                await waiting


@pytest.mark.asyncio
async def test_cancelling_a_watcher_leaves_other_consumers_active():
    nodes = NodeDirectory()
    async with aclosing(nodes.changes()) as cancelled, aclosing(nodes.changes()) as active:
        assert await anext(cancelled) == await anext(active) == ()
        waiting = asyncio.create_task(anext(cancelled))
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        node = NodeSnapshot(1)
        nodes.publish(node)
        async with asyncio.timeout(1):
            assert await anext(active) == (node,)


@pytest.mark.asyncio
async def test_client_closes_its_runtime_and_subscriptions():
    lifecycle = []

    class Client(UmaClient):
        @asynccontextmanager
        async def _open_runtime(self):
            lifecycle.append("start")
            self._directory.publish(NodeSnapshot(7, name="Kitchen"))
            try:
                yield Runtime()
            finally:
                lifecycle.append("stop")

    client = Client(installation_id=0xFEDCBA9876543210)
    assert client.installation_id == 0xFEDCBA9876543210
    with pytest.raises(RuntimeError):
        client.nodes()
    async with client:
        assert client.get_node(7) == NodeSnapshot(7, name="Kitchen")
        watcher = client.watch_nodes()
        assert await anext(watcher) == client.nodes()
    with pytest.raises(StopAsyncIteration):
        await anext(watcher)
    assert lifecycle == ["start", "stop"]
    with pytest.raises(RuntimeError):
        async with client:
            pass


@pytest.mark.parametrize("installation_id", [0, -1, 1 << 64])
def test_installation_ids_must_fit_the_protocol(installation_id):
    with pytest.raises(ValueError):
        UmaClient(installation_id=installation_id)


@pytest.mark.parametrize(
    "args", [("",), ("bad host",), ("192.0.2.1", 0), ("localhost", 4011, 65536)]
)
def test_endpoint_validation(args):
    with pytest.raises(ValueError):
        Endpoint(*args)


@pytest.mark.asyncio
async def test_wait_for_requires_a_fresher_wire_observation():
    nodes = NodeDirectory()
    snapshot = NodeSnapshot(3, volume=Volume(0, False))
    nodes.publish(snapshot, revision=0)
    old = nodes.observe(3)
    assert old.revision == 0
    waiting = asyncio.create_task(
        nodes.wait_for(
            3, after=old.generation, predicate=lambda state: state.revision == 0, timeout=1
        )
    )
    nodes.publish(replace(snapshot, name="Discovery rename"))
    await asyncio.sleep(0)
    assert not waiting.done()
    nodes.publish(snapshot, revision=0)
    current = await waiting
    assert current.generation > old.generation
    assert current.snapshot == snapshot
