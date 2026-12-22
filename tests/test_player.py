import asyncio
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing
from dataclasses import FrozenInstanceError
from math import floor, isclose

import pytest

from py_uma import (
    AckStatus,
    Availability,
    ChannelSelection,
    ClockSyncMode,
    Codec,
    CodecSettings,
    CommandRejected,
    CommandUncertain,
    GroupConvergenceError,
    GroupMember,
    NodeSettings,
    NodeSnapshot,
    NodeUnavailable,
    PlaybackState,
    Role,
    SourceAction,
    SourceCapability,
    UmaClient,
    Volume,
    conductor,
)
from validation.provider_smoke import discover_pair
from validation.udp_group import FakeNode, UdpGroup, open_udp_group, pb

pytestmark = pytest.mark.asyncio


async def observed(
    client: UmaClient,
    node: FakeNode,
    predicate: Callable[[NodeSnapshot], bool],
) -> NodeSnapshot:
    async with asyncio.timeout(3), aclosing(client.watch_nodes()) as changes:
        async for snapshots in changes:
            for snapshot in snapshots:
                if snapshot.node_id == node.node_id and predicate(snapshot):
                    return snapshot
    raise AssertionError("Uma observation stream closed")


async def commands(node: FakeNode, count: int) -> None:
    async with asyncio.timeout(2):
        while len(node.commands) < count:
            await asyncio.sleep(0.005)


async def connect(client: UmaClient, *nodes: FakeNode) -> tuple[NodeSnapshot, ...]:
    return tuple(
        await asyncio.gather(
            *(
                client.connect(node.endpoint, expected_node_id=node.node_id, timeout=3)
                for node in nodes
            )
        )
    )


def leader_topology(leader: FakeNode, *bonds: tuple[FakeNode, ...], revision: int = 1):
    rooms = {node.node_id: bond[0].node_id for bond in bonds for node in bond}
    members = [peer for peer, rep in rooms.items() if rep == leader.node_id]
    ids = dict.fromkeys((leader.node_id, *leader.members, *rooms))
    return pb.GroupTopology(
        revision=revision,
        capacity=5,
        free_slots=5 - len(ids),
        leader_id=leader.node_id,
        leader_instance=leader.node.leader_instance,
        representative=rooms.get(leader.node_id, 0),
        members=members,
        playback=[pb.GroupPeer(id=node, representative=rooms.get(node, 0)) for node in ids],
    )


async def pending(task: asyncio.Task, timeout: float = 0.06) -> None:
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(task), timeout)


async def test_public_discovery_and_projected_updates_are_ordered_and_immutable():
    async with open_udp_group() as group, group.advertise() as zeroconf:
        leader, follower = group.nodes
        leader.node.level = 0
        leader.node.playing = False
        leader.add_source(
            6,
            name="Bluetooth",
            kind=pb.SOURCE_KIND_BLUETOOTH,
            selected=True,
            capabilities=pb.CAPABILITY_METADATA,
        )
        leader.node.selected_source = 6
        leader.playing = pb.NowPlaying(
            source=6,
            title="Test track",
            duration_ms=0,
            position_ms=0,
            artwork=pb.Artwork(revision=0, url="http://example.invalid/cover"),
        )
        async with UmaClient(zeroconf=zeroconf) as client:
            first, second = await discover_pair(client, leader.node_id, follower.node_id, timeout=5)
            assert first.endpoint == leader.endpoint
            assert second.endpoint == follower.endpoint
            assert first.role is Role.STANDALONE and first.members == ()
            assert first.leader_id == leader.node_id
            assert first.volume == Volume(0, False)
            assert first.playing is False
            assert first.subscribed_to_leader is False
            assert first.selected_source_id == 6
            assert first.sources is not None
            assert (
                first.sources[0].capabilities
                == SourceCapability.PLAY | SourceCapability.PAUSE | SourceCapability.METADATA
            )
            with pytest.raises(FrozenInstanceError):
                first.sources[0].priority = 8
            assert first.now_playing is not None
            assert first.now_playing.state is PlaybackState.STOPPED
            assert first.now_playing.duration_ms == first.now_playing.position_ms == 0
            assert first.now_playing.artwork is not None
            assert first.now_playing.artwork.revision == 0
            assert first.now_playing.artwork.size is None

            def pair(snapshots: tuple[NodeSnapshot, ...]) -> dict[int, NodeSnapshot]:
                return {
                    node.node_id: node
                    for node in snapshots
                    if node.node_id in (leader.node_id, follower.node_id)
                }

            async with aclosing(client.watch_nodes()) as slow:
                assert pair(await anext(slow)) == {first.node_id: first, second.node_id: second}
                leader.node.name = "Renamed"
                leader.playing = pb.NowPlaying(source=6)
                leader.changed()
                group.join(follower, leader)
                latest = await observed(client, follower, lambda node: node.role is Role.FOLLOWER)
                # A later observation of the new leader membership arrives after the
                # earlier name and position changes. The slow consumer sees one update.
                current = await observed(client, leader, lambda node: node.role is Role.LEADER)
                assert pair(await anext(slow)) == {current.node_id: current, latest.node_id: latest}
                assert client.get_node(leader.node_id) is current
                assert current.name == "Renamed"
                assert current.now_playing is not None
                assert current.now_playing.duration_ms is None
                assert current.now_playing.position_ms is None
                assert first.name != current.name
        assert not zeroconf.zeroconf.done


async def test_concurrent_udp_groups_keep_discovery_identities_and_state_distinct():
    async with open_udp_group() as first, open_udp_group() as second:
        groups = (first, second)
        peers = first.nodes + second.nodes
        assert len({peer.node_id for peer in peers}) == len(peers)
        assert len({group.service(peer).name for group in groups for peer in group.nodes}) == 4
        for index, peer in enumerate(peers):
            peer.node.name = "Same speaker name"
            peer.node.level = index

        async with (
            first.advertise() as first_dns,
            second.advertise() as second_dns,
            UmaClient(zeroconf=first_dns) as first_client,
            UmaClient(zeroconf=second_dns) as second_client,
        ):
            expected_ids = {peer.node_id for peer in peers}

            async def all_peers(client: UmaClient) -> tuple[NodeSnapshot, ...]:
                async with asyncio.timeout(5), aclosing(client.watch_nodes()) as changes:
                    async for snapshots in changes:
                        verified = tuple(node for node in snapshots if node.role is Role.STANDALONE)
                        if expected_ids <= {node.node_id for node in verified}:
                            return verified
                raise AssertionError("Uma observation stream closed")

            first_states, second_states = await asyncio.gather(
                all_peers(first_client), all_peers(second_client)
            )
            for states in (first_states, second_states):
                by_id = {state.node_id: state for state in states}
                for index, peer in enumerate(peers):
                    assert by_id[peer.node_id].name == "Same speaker name"
                    assert by_id[peer.node_id].endpoint == peer.endpoint
                    assert by_id[peer.node_id].volume == Volume(
                        index / conductor.LEVEL_SCALE, False
                    )


async def test_manual_connect_filters_partial_grants_and_late_state_after_loss(monkeypatch):
    monkeypatch.setattr(conductor, "STALE_AFTER", 0.12)
    monkeypatch.setattr(conductor, "OFFLINE_AFTER", 0.24)
    monkeypatch.setattr(conductor, "KEEPALIVE", 0.04)
    async with open_udp_group() as group:
        node = group.leader
        node.core_topics = pb.TOPIC_GROUP
        node.members[99] = None
        async with UmaClient(discover=False, endpoints=[group.follower.endpoint]) as client:
            (first,) = await connect(client, node)
            assert first.members == (GroupMember(99),)
            assert first.availability is Availability.ONLINE
            assert (first.role, first.volume, first.sources, first.codec, first.settings) == (
                None,
                None,
                None,
                None,
                None,
            )
            await observed(client, group.follower, lambda state: state.role is Role.STANDALONE)
            node.online = False
            stale = await observed(
                client, node, lambda state: state.availability is Availability.STALE
            )
            assert stale.members == first.members
            lost = await observed(
                client, node, lambda state: state.availability is Availability.OFFLINE
            )
            assert lost.members == first.members


async def test_dns_sd_uses_srv_port_for_join_and_reports_publisher():
    async with open_udp_group() as group:
        leader, follower = group.nodes
        leader.node.publisher_id = leader.node_id
        leader.node.publisher_instance = 23
        leader.node.publisher_source = 4
        async with group.advertise() as zeroconf, UmaClient(zeroconf=zeroconf) as client:
            first, second = await discover_pair(client, leader.node_id, follower.node_id, timeout=5)
            assert first.endpoint == leader.endpoint and second.endpoint == follower.endpoint
            assert first.publisher_id == leader.node_id
            assert first.publisher_instance == 23 and first.publisher_source == 4
            joined = await client.join(follower.node_id, leader.node_id, timeout=2)
            assert joined.node.role is Role.FOLLOWER
            assert follower.commands[0].join.leader.port == leader.audio_port


@pytest.mark.parametrize("missing", ["single_speaker", "latency_ms", "capabilities"])
async def test_manual_connection_requires_current_state_fields(missing):
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        peer = group.leader
        peer.add_source(1)
        message = peer.node if missing == "single_speaker" else peer.sources.sources[0]
        message.ClearField(missing)
        with pytest.raises(TimeoutError):
            await client.connect(peer.endpoint, expected_node_id=peer.node_id, timeout=0.25)
        assert not peer.commands


async def test_latency_without_local_inputs_is_unavailable():
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        peer = group.leader
        (snapshot,) = await connect(client, peer)
        assert snapshot.settings.latency_ms is None
        with pytest.raises(CommandRejected) as refused:
            await client.set_settings(peer.node_id, NodeSettings(150, ChannelSelection.LEFT))
        assert refused.value.status is AckStatus.NOT_SUPPORTED
        assert not peer.commands


async def test_join_and_leave_converge_on_both_sides_and_repeat_without_rpc():
    async with open_udp_group(count=3) as group, UmaClient(discover=False) as client:
        leader, follower, other = group.nodes
        await connect(client, *group.nodes)
        with pytest.raises(ValueError, match="itself"):
            await client.join(leader.node_id, leader.node_id)
        assert not leader.commands
        leader.push_state = False
        joining = asyncio.create_task(client.join(follower.node_id, leader.node_id, timeout=2))
        await observed(client, follower, lambda state: state.subscribed_to_leader is True)
        await pending(joining)
        leader.heartbeat()
        joined = await joining
        assert joined.node.role is Role.FOLLOWER
        assert joined.leader is not None
        assert joined.leader.members == (GroupMember(follower.node_id, joined.node.volume),)
        assert follower.commands[0].join.leader.port == leader.endpoint.audio_port
        assert await client.join(follower.node_id, leader.node_id) == joined
        assert len(follower.commands) == 1
        with pytest.raises(CommandRejected) as rejected:
            await client.join(other.node_id, follower.node_id)
        assert rejected.value.status is AckStatus.NOT_LEADER
        assert not other.commands

        leader.push_state = True
        await client.join(other.node_id, leader.node_id)
        left = await client.leave(follower.node_id)
        assert left.node.role is Role.STANDALONE
        assert left.leader is not None
        assert [member.node_id for member in left.leader.members] == [other.node_id]
        dissolved = await client.leave(leader.node_id)
        assert dissolved.node.role is Role.STANDALONE
        assert dissolved.former_member_ids == (other.node_id,)
        assert client.get_node(other.node_id).role is Role.STANDALONE
        assert [command.WhichOneof("kind") for command in leader.commands] == ["leave"]


async def test_single_speaker_protects_the_existing_group():
    async with open_udp_group(count=4) as group, UmaClient(discover=False) as client:
        leader, left, right, other = group.nodes
        group.join(left, leader)
        group.join(right, leader)
        current, *_ = await connect(client, *group.nodes)
        assert current.single_speaker is False
        with pytest.raises(CommandRejected) as follower:
            await client.set_single_speaker(right.node_id, True)
        assert follower.value.status is AckStatus.NOT_LEADER

        def toggle(command):
            if command.WhichOneof("kind") == "set_single_speaker":
                for peer in (leader, left, right):
                    enabled = command.set_single_speaker.enabled
                    if peer is leader:
                        peer.topology = (
                            leader_topology(leader, (leader, left, right))
                            if enabled else leader_topology(leader)
                        )
                    else:
                        peer.topology = pb.GroupTopology(
                            revision=1, capacity=5, leader_id=leader.node_id,
                            leader_instance=1, representative=leader.node_id if enabled else 0,
                            members=[leader.node_id, left.node_id, right.node_id] if enabled else [],
                        )
                    peer.node.single_speaker = enabled
                    peer.changed()
                return pb.ACK_STATUS_OK

        leader.command_hook = toggle
        bonded = await client.set_single_speaker(leader.node_id, True)
        assert bonded.single_speaker and bonded.members == current.members
        await observed(client, left, lambda node: node.single_speaker)
        for source, target in ((left, other), (leader, other), (other, leader)):
            with pytest.raises(CommandRejected) as refused:
                await client.join(source.node_id, target.node_id)
            assert refused.value.status is AckStatus.NOT_SUPPORTED
        assert not left.commands and not right.commands and not other.commands
        quiet = await client.set_group_volume(left.node_id, 0)
        assert quiet.volume == Volume(0, False)
        assert leader.commands[-1].WhichOneof("kind") == "set_volume"
        leader.members.clear()
        leader.changed()
        alone = await observed(client, leader, lambda node: node.members == ())
        assert alone.role is Role.LEADER and alone.single_speaker
        released = await client.set_single_speaker(leader.node_id, False)
        assert released.single_speaker is False and released.role is Role.STANDALONE


async def test_orphaned_single_speaker_can_leave_without_a_leader_readback():
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        leader, follower = group.nodes
        leader.online = False
        group.join(follower, leader)
        follower.node.single_speaker = True
        follower.topology = pb.GroupTopology(
            revision=1, capacity=5, leader_id=leader.node_id, leader_instance=1,
            representative=leader.node_id, members=[leader.node_id, follower.node_id],
        )
        (waiting,) = await connect(client, follower)
        assert waiting.role is Role.FOLLOWER and not waiting.subscribed_to_leader

        def release(command):
            assert command.edit_group.action == pb.GROUP_ACTION_RELEASE
            follower.node.single_speaker = False
            follower.topology = leader_topology(follower, revision=2)
            follower.topology.operation = command.edit_group.operation
            follower.topology.status = pb.GROUP_OPERATION_SUCCEEDED
            group.leave(follower)
            return pb.ACK_STATUS_OK

        follower.command_hook = release
        with pytest.raises(CommandRejected):
            await client.leave(follower.node_id)
        detached = await client.release_orphan(follower.node_id, timeout=1)
        assert detached.role is Role.STANDALONE and detached.single_speaker is False


async def test_topology_does_not_prevent_ordinary_follower_or_leader_moves():
    async with open_udp_group(count=3) as group, UmaClient(discover=False) as client:
        first, moving, second = group.nodes
        for peer in group.nodes:
            peer.topology = leader_topology(peer)
        await connect(client, *group.nodes)

        async def move(node, leader):
            def execute(request):
                assert request.WhichOneof("kind") == "join"
                for peer in group.nodes:
                    peer.push_state = False
                group.join(node, leader)
                for peer in group.nodes:
                    peer.topology = (
                        leader_topology(peer, revision=peer.revision + 1)
                        if peer.node.role == pb.ROLE_LEADER
                        else pb.GroupTopology(
                            revision=peer.revision + 1, capacity=5,
                            leader_id=peer.leader_id, leader_instance=1,
                        )
                    )
                    peer.push_state = True
                    peer.heartbeat()
                return pb.ACK_STATUS_OK

            node.command_hook = execute
            result = await client.join(node.node_id, leader.node_id, timeout=2)
            assert result.node.topology.leader_id == leader.node_id
            assert node.commands[-1].join.leader.port == leader.audio_port
            return result

        await move(moving, first)
        await move(moving, second)
        assert client.get_node(first.node_id).role is Role.STANDALONE
        result = await move(second, first)
        assert result.former_member_ids == (moving.node_id,)
        assert client.get_node(moving.node_id).role is Role.STANDALONE


async def test_joining_another_leader_dissolves_old_group_and_preserves_unknown_ids():
    async with open_udp_group(count=3) as group, UmaClient(discover=False) as client:
        old, former_follower, new = group.nodes
        group.join(former_follower, old)
        old.members[42] = None
        await connect(client, *group.nodes)
        former_follower.push_state = False
        joining = asyncio.create_task(client.join(old.node_id, new.node_id, timeout=2))
        await observed(client, old, lambda state: state.subscribed_to_leader is True)
        await observed(client, new, lambda state: state.role is Role.LEADER)
        await pending(joining)
        former_follower.heartbeat()
        joined = await joining
        assert joined.former_member_ids == (former_follower.node_id, 42)
        assert joined.node.members == ()
        assert client.get_node(former_follower.node_id).role is Role.STANDALONE
        assert len(old.commands) == 1


@pytest.mark.parametrize("leader_only", [False, True])
async def test_join_timeout_reports_partial_topology(leader_only, monkeypatch):
    monkeypatch.setattr(conductor, "STALE_AFTER", 0.10)
    monkeypatch.setattr(conductor, "OFFLINE_AFTER", 0.20)
    monkeypatch.setattr(conductor, "KEEPALIVE", 0.03)
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        leader, follower = group.nodes
        await connect(client, *group.nodes)

        def partial(_):
            follower.node.role = pb.ROLE_FOLLOWER
            follower.node.leader_id = leader.node_id
            follower.node.subscribed = not leader_only
            follower.changed()
            if leader_only:
                leader.members[follower.node_id] = None
                leader.changed()
            else:
                leader.online = False
            return pb.ACK_STATUS_OK

        follower.command_hook = partial
        with pytest.raises(GroupConvergenceError) as exc_info:
            await client.join(follower.node_id, leader.node_id, timeout=0.40)
        partial_state = exc_info.value.observed
        assert partial_state.node.subscribed_to_leader is not leader_only
        assert partial_state.leader is not None
        assert bool(partial_state.leader.members) is leader_only
        assert partial_state.leader.availability is (
            Availability.ONLINE if leader_only else Availability.OFFLINE
        )
        assert len(follower.commands) == 1


async def test_join_does_not_combine_nonoverlapping_confirmations():
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        leader, follower = group.nodes
        await connect(client, *group.nodes)

        def partial(_):
            follower.node.role = pb.ROLE_FOLLOWER
            follower.node.leader_id = leader.node_id
            follower.node.subscribed = True
            follower.changed()
            return pb.ACK_STATUS_OK

        follower.command_hook = partial
        joining = asyncio.create_task(client.join(follower.node_id, leader.node_id, timeout=2))
        await observed(client, follower, lambda state: state.subscribed_to_leader is True)
        follower.node.subscribed = False
        follower.changed()
        await observed(client, follower, lambda state: state.subscribed_to_leader is False)
        leader.members[follower.node_id] = follower.volume
        leader.changed()
        await observed(client, leader, lambda state: state.role is Role.LEADER)
        await pending(joining)
        follower.node.subscribed = True
        follower.changed()
        assert (await joining).node.subscribed_to_leader is True


async def test_volume_requires_properties_and_wrap_safe_ack_revision():
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        node = group.leader
        node.revision = 0xFFFFFFFE
        node.node.level = 400
        node.node.muted = True
        await connect(client, node)
        node.push_state = False

        def ack_ahead(command):
            assert command.set_volume.HasField("level") and command.set_volume.level == 0
            assert command.set_volume.HasField("muted") and not command.set_volume.muted
            node.revision = 0
            return pb.ACK_STATUS_OK

        node.command_hook = ack_ahead
        changing = asyncio.create_task(client.set_volume(node.node_id, level=0, muted=False))
        await commands(node, 1)
        # This newer State is accepted by transport, but is before the Ack's
        # wrapped revision even though its physical values match.
        node.node.level, node.node.muted = 0, False
        node.revision = 0xFFFFFFFF
        node.heartbeat()
        await pending(changing)
        node.node.level, node.node.muted = 400, True
        node.revision = 0
        node.heartbeat()  # Correct revision, wrong physical volume.
        await pending(changing)
        node.node.level, node.node.muted = 0, False
        node.heartbeat()
        assert (await changing).volume == Volume(0, False)
        node.command_hook = None
        node.push_state = True
        assert (await client.set_volume(node.node_id, muted=True)).volume == Volume(0, True)
        assert not node.commands[-1].set_volume.HasField("level")
        assert len(node.commands) == 2


async def test_group_volume_routes_once_and_checks_follower_physical_readback():
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        leader, follower = group.nodes
        leader.node.level = 10_000
        follower.node.level = 20_000
        follower.node.muted = True
        group.join(follower, leader)
        await connect(client, *group.nodes)
        follower.push_state = False
        scaling = asyncio.create_task(client.set_group_volume(follower.node_id, 0.6))
        await commands(leader, 1)
        await pending(scaling)
        follower.heartbeat()
        scaled = await scaling
        assert scaled.volume == Volume(19660 / 65535, False)
        assert client.get_node(follower.node_id).volume == Volume(39321 / 65535, True)
        assert leader.commands[0].set_group_volume.level == 39321
        assert not follower.commands

        follower.push_state = True
        floor = await client.set_group_volume(leader.node_id, 0)
        assert floor.members is not None and floor.members[0].volume is not None
        assert isclose(floor.members[0].volume.level, 1 / 256, abs_tol=1 / 65535)
        assert floor.members[0].volume.muted
        assert len(leader.commands) == 2


async def test_group_volume_confirms_ratio_after_scaling_from_the_wire_floor():
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        leader, follower = group.nodes
        retained = 0.3
        leader.node.level = 19661
        follower.node.level = conductor.LEVEL_SCALE
        group.join(follower, leader)
        await connect(client, *group.nodes)

        def report_follower(level: int) -> None:
            follower.node.level = level
            leader.members[follower.node_id].level = level
            follower.changed()
            leader.changed()

        def scale(command):
            nonlocal retained
            target = max(command.set_group_volume.level / conductor.LEVEL_SCALE, 1 / 256)
            # Only the follower's level goes over the audio wire. The leader
            # keeps its local fractional value across both commands.
            retained *= target / (follower.node.level / conductor.LEVEL_SCALE)
            leader.node.level = floor(retained * conductor.LEVEL_SCALE + 0.5)
            report_follower(256 if target < 1 else 65400)
            return pb.ACK_STATUS_OK

        leader.command_hook = scale
        quiet = await client.set_group_volume(leader.node_id, 0)
        assert quiet.volume == Volume(77 / conductor.LEVEL_SCALE, False)
        assert client.get_node(follower.node_id).volume == Volume(
            256 / conductor.LEVEL_SCALE, False
        )

        restoring = asyncio.create_task(client.set_group_volume(leader.node_id, 1))
        await commands(leader, 2)
        await pending(restoring)  # Close to the ratio range but below the loudest target.
        correct_leader = leader.node.level
        leader.node.level = 21000
        report_follower(conductor.LEVEL_SCALE)
        await pending(restoring)  # The loudest is right, but the leader's ratio is wrong.
        leader.node.level = correct_leader
        leader.changed()
        restored = await restoring
        assert restored.volume == Volume(19660 / conductor.LEVEL_SCALE, False)
        assert client.get_node(follower.node_id).volume == Volume(1, False)
        assert len(leader.commands) == 2 and not follower.commands


async def test_queued_flush_needs_same_revision_heartbeat_after_its_first_send():
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        node = group.leader
        await connect(client, node)
        node.push_state = node.push_ack = False
        first = asyncio.create_task(client.flush(node.node_id))
        await commands(node, 1)
        second = asyncio.create_task(client.flush(node.node_id))
        await asyncio.sleep(0)
        node.heartbeat()
        node.push_ack = True
        node.send_ack()
        assert (await first).role is Role.STANDALONE
        await commands(node, 2)
        await pending(second)
        node.heartbeat()
        assert (await second).role is Role.STANDALONE
        assert node.revision == 0


async def test_new_epoch_cannot_satisfy_old_ack_readback(monkeypatch):
    monkeypatch.setattr(conductor, "KEEPALIVE", 0.04)
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        node = group.leader
        await connect(client, node)
        node.push_state = False
        flushing = asyncio.create_task(client.flush(node.node_id, timeout=0.5))
        await commands(node, 1)
        await pending(flushing)
        node.reboot()
        node.node.name = "Rebooted"
        node.push_state = True
        await observed(client, node, lambda state: state.name == "Rebooted")
        with pytest.raises(CommandUncertain) as result:
            await flushing
        assert result.value.status is AckStatus.OK
        assert len(node.commands) == 1


async def test_reboot_requires_fresh_valid_state_before_control_resumes(monkeypatch):
    monkeypatch.setattr(conductor, "KEEPALIVE", 0.04)
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        peer = group.leader
        peer.add_source(1)
        await connect(client, peer)
        peer.node.ClearField("single_speaker")
        peer.node.name = "Restarted"
        peer.reboot()
        await observed(client, peer, lambda node: node.availability is Availability.STALE)
        async with asyncio.timeout(2):
            while peer.sequence < 2:
                await asyncio.sleep(0.01)
        assert client.get_node(peer.node_id).availability is Availability.STALE
        with pytest.raises(NodeUnavailable):
            await client.set_volume(peer.node_id, level=0.15)
        with pytest.raises(NodeUnavailable):
            await client.speaker_info(peer.node_id)
        assert not peer.commands

        peer.node.single_speaker = False
        peer.heartbeat()
        current = await observed(client, peer, lambda node: node.availability is Availability.ONLINE)
        assert current.name == "Restarted" and current.single_speaker is False
        await client.set_volume(peer.node_id, level=0.15)
        assert len(peer.commands) == 1


async def test_source_capabilities_and_forwarded_confirmation_use_leader_track():
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        leader, follower = group.nodes
        leader.add_source(2, priority=9, capabilities=pb.CAPABILITY_NEXT)
        # A source can remain the current playback target after losing selection.
        leader.playing = pb.NowPlaying(source=2, title="First track", position_ms=0)
        group.join(follower, leader)
        await connect(client, *group.nodes)
        assert client.active_source(follower.node_id) == client.get_node(leader.node_id).sources[0]
        with pytest.raises(CommandRejected) as rejected:
            await client.source_action(follower.node_id, SourceAction.PREVIOUS)
        assert rejected.value.status is AckStatus.NOT_SUPPORTED
        assert not follower.commands and not leader.commands

        played = await client.source_action(follower.node_id, SourceAction.PLAY)
        assert played.node_id == leader.node_id
        assert played.now_playing.state is PlaybackState.PLAYING
        assert not leader.commands
        skipped = await client.source_action(follower.node_id, SourceAction.NEXT)
        assert skipped.now_playing.title == "Next track"

        follower.command_hook = lambda _: pb.ACK_STATUS_FORWARDED
        next_track = asyncio.create_task(
            client.source_action(follower.node_id, SourceAction.NEXT, timeout=0.22)
        )
        await commands(follower, 3)
        leader.playing.position_ms = 123
        leader.heartbeat()
        with pytest.raises(CommandUncertain) as unconfirmed:
            await next_track
        assert unconfirmed.value.status is AckStatus.FORWARDED

        paused = await client.source_action(leader.node_id, SourceAction.PAUSE)
        assert paused.now_playing.state is PlaybackState.PAUSED
        assert len(leader.commands) == 1


@pytest.mark.parametrize("missing", ["publisher_id", "publisher_instance"])
async def test_playback_never_assumes_the_leader_publishes(missing):
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        leader = group.leader
        leader.add_source(2, selected=True)
        leader.node.selected_source = 2
        leader.playing = pb.NowPlaying(source=2)
        leader.node.ClearField(missing)
        await connect(client, leader)
        assert client.active_source(leader.node_id) is None
        with pytest.raises(NodeUnavailable):
            await client.source_action(leader.node_id, SourceAction.PLAY)
        assert not leader.commands


def remote_source(group: UdpGroup) -> None:
    leader, publisher = group.leader, group.follower
    for member in group.nodes[1:]:
        group.join(member, leader)
    for member in group.nodes:
        member.node.publisher_id = publisher.node_id
        member.node.publisher_instance = 23
        member.node.publisher_source = 7
    publisher.node.selected_source = 7
    publisher.add_source(7, capabilities=pb.CAPABILITY_NEXT)
    # Source IDs are local. Only the publisher's capabilities apply.
    leader.add_source(7, capabilities=pb.CAPABILITY_PREVIOUS)
    leader.playing = pb.NowPlaying(source=7, title="First track")


async def test_remote_source_uses_publisher_capabilities_and_confirms_on_leader():
    async with open_udp_group(count=3) as group, UmaClient(discover=False) as client:
        leader, publisher, other = group.nodes
        remote_source(group)
        other.node.publisher_source = 0  # Receivers may not yet know the selected source.
        await connect(client, *group.nodes)
        source = client.get_node(publisher.node_id).sources[0]
        for member in group.nodes:
            assert client.active_source(member.node_id) == source
        with pytest.raises(CommandRejected) as rejected:
            await client.source_action(leader.node_id, SourceAction.PREVIOUS)
        assert rejected.value.status is AckStatus.NOT_SUPPORTED
        assert rejected.value.node_id == publisher.node_id
        assert not leader.commands

        def forward(command):
            assert command.playback.action == pb.PLAYBACK_ACTION_NEXT
            leader.playing.title = "Next track"
            leader.changed()
            return pb.ACK_STATUS_FORWARDED

        leader.command_hook = forward
        skipped = await client.source_action(leader.node_id, SourceAction.NEXT)
        assert skipped.node_id == leader.node_id and skipped.now_playing.title == "Next track"
        playing = await client.source_action(other.node_id, SourceAction.PLAY)
        assert (
            playing.node_id == leader.node_id and playing.now_playing.state is PlaybackState.PLAYING
        )
        assert len(leader.commands) == len(other.commands) == 1
        assert not publisher.commands


@pytest.mark.parametrize("mismatch", ["publisher_id", "publisher_instance", "publisher_source"])
async def test_remote_source_disagreement_prevents_dispatch(mismatch):
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        leader, publisher = group.nodes
        remote_source(group)
        setattr(publisher.node, mismatch, 99)
        await connect(client, *group.nodes)
        assert client.active_source(leader.node_id) is None
        with pytest.raises(NodeUnavailable) as failure:
            await client.source_action(leader.node_id, SourceAction.NEXT)
        assert failure.value.node_id == publisher.node_id
        assert not leader.commands and not publisher.commands


@pytest.mark.parametrize("stale", ["local", "publisher_instance", "publisher_source"])
async def test_stale_third_member_cannot_dispatch_playback(stale):
    async with open_udp_group(count=3) as group, UmaClient(discover=False) as client:
        leader, publisher, other = group.nodes
        remote_source(group)
        if stale == "local":
            # A follower that still owns its old stream would execute the skip locally.
            other.node.publisher_id = other.node_id
            other.node.publisher_instance = 22
        else:
            setattr(other.node, stale, 99)
        await connect(client, *group.nodes)
        assert client.active_source(other.node_id) is None
        with pytest.raises(NodeUnavailable) as failure:
            await client.source_action(other.node_id, SourceAction.NEXT)
        assert failure.value.node_id == other.node_id
        assert not other.commands and not leader.commands and not publisher.commands


async def test_third_member_stream_change_invalidates_forwarded_skip():
    async with open_udp_group(count=3) as group, UmaClient(discover=False) as client:
        leader, _, other = group.nodes
        remote_source(group)
        await connect(client, *group.nodes)
        other.command_hook = lambda _: pb.ACK_STATUS_FORWARDED
        skip = asyncio.create_task(
            client.source_action(other.node_id, SourceAction.NEXT, timeout=0.4)
        )
        await commands(other, 1)
        other.node.publisher_instance += 1
        other.changed()
        await observed(client, other, lambda node: node.publisher_instance == 24)
        leader.playing.title = "Next track"
        leader.changed()
        with pytest.raises(CommandUncertain) as failure:
            await skip
        assert failure.value.status is AckStatus.FORWARDED
        assert len(other.commands) == 1


async def test_publisher_executes_its_own_playback_command_locally():
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        leader, publisher = group.nodes
        remote_source(group)
        await connect(client, *group.nodes)

        def execute(command):
            assert command.playback.action == pb.PLAYBACK_ACTION_NEXT
            publisher.changed()
            return pb.ACK_STATUS_OK

        publisher.command_hook = execute
        result = await client.source_action(publisher.node_id, SourceAction.NEXT)
        assert result.node_id == publisher.node_id
        assert len(publisher.commands) == 1 and not leader.commands


@pytest.mark.parametrize("handover", [False, True])
async def test_leader_forwarded_skip_requires_changed_metadata_on_the_same_stream(handover):
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        leader, publisher = group.nodes
        remote_source(group)
        await connect(client, *group.nodes)

        def forward(_):
            leader.playing.position_ms = 10
            if handover:
                for member in group.nodes:
                    member.node.publisher_instance += 1
                publisher.changed()
                leader.playing.title = "Different stream"
            leader.changed()
            return pb.ACK_STATUS_FORWARDED

        leader.command_hook = forward
        with pytest.raises(CommandUncertain) as failure:
            await client.source_action(leader.node_id, SourceAction.NEXT, timeout=0.2)
        assert failure.value.status is AckStatus.FORWARDED
        assert len(leader.commands) == 1


async def test_forwarded_skip_does_not_use_track_change_before_dispatch():
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        leader, follower = group.nodes
        leader.add_source(2, capabilities=pb.CAPABILITY_NEXT)
        leader.playing = pb.NowPlaying(source=2, title="First track")
        group.join(follower, leader)
        await connect(client, *group.nodes)

        follower.push_ack = False

        def hook(command):
            if command.WhichOneof("kind") == "set_volume":
                return None
            return pb.ACK_STATUS_FORWARDED

        follower.command_hook = hook
        volume = asyncio.create_task(client.set_volume(follower.node_id, muted=True))
        await commands(follower, 1)
        skip = asyncio.create_task(client.source_action(follower.node_id, SourceAction.NEXT))
        await asyncio.sleep(0)
        leader.playing.title = "External track"
        leader.changed()
        await observed(client, leader, lambda node: node.now_playing.title == "External track")
        follower.push_ack = True
        follower.send_ack()
        await volume
        await commands(follower, 2)
        leader.heartbeat()
        await pending(skip)
        leader.playing.title = "Next track"
        leader.changed()
        assert (await skip).now_playing.title == "Next track"


async def test_latency_on_local_inputs_is_independent_of_the_running_segment():
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        leader, follower = group.nodes
        group.join(follower, leader)
        follower.add_source(1, latency_ms=75)
        follower.add_source(3)
        (before,) = await connect(client, follower)
        assert before.settings.latency_ms is None
        assert [s.latency_ms for s in before.sources] == [75, 500]

        for invalid in (0, 49, 65536):
            with pytest.raises(ValueError):
                await client.set_settings(
                    follower.node_id, NodeSettings(invalid, ChannelSelection.LEFT)
                )
        assert not follower.commands

        updated = await client.set_settings(
            follower.node_id, NodeSettings(200, ChannelSelection.LEFT)
        )
        assert updated.settings.channel_selection is ChannelSelection.LEFT
        assert updated.settings.latency_ms == 200
        assert [s.latency_ms for s in updated.sources] == [200, 200]
        assert follower.node.latency_ms == 100
        assert not leader.commands
        settings, first, second = follower.commands
        assert settings.set_settings == pb.SetSettings(channel_selection=pb.CHANNEL_SELECTION_LEFT)
        assert first.set_source_latency == pb.SetSourceLatency(source=1, latency_ms=200)
        assert second.set_source_latency == pb.SetSourceLatency(source=3, latency_ms=200)


async def test_latency_requires_readback_from_every_local_input():
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        node = group.leader
        node.add_source(1)
        node.add_source(2)
        await connect(client, node)
        node.command_hook = lambda command: (
            pb.ACK_STATUS_OK if command.set_source_latency.source == 1 else None
        )
        with pytest.raises(CommandUncertain):
            await client.set_settings(node.node_id, NodeSettings(latency_ms=100), timeout=0.25)
        assert [command.set_source_latency.source for command in node.commands] == [1, 2]


async def test_queued_latency_cannot_cross_a_reboot_with_identical_inputs(monkeypatch):
    monkeypatch.setattr(conductor, "KEEPALIVE", 0.04)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        node = group.leader
        node.add_source(1)
        await connect(client, node)
        release = threading.Event()
        busy = loop.run_in_executor(None, release.wait, 5)
        queued = asyncio.create_task(client.set_settings(node.node_id, NodeSettings(150)))
        try:
            await pending(queued)
            node.reboot()
            node.node.name = "Rebooted"
            await observed(client, node, lambda snapshot: snapshot.name == "Rebooted")
        finally:
            release.set()
            await busy
        with pytest.raises(NodeUnavailable):
            await queued
        assert not node.commands


async def test_latency_stops_if_local_inputs_change_between_commands():
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        node = group.leader
        node.add_source(1)
        node.add_source(2)
        await connect(client, node)
        node.push_ack = False
        batch = asyncio.create_task(client.set_settings(node.node_id, NodeSettings(150)))
        await commands(node, 1)
        node.sources.sources[1].id = 3
        node.changed()
        await observed(client, node, lambda snapshot: snapshot.sources[1].source_id == 3)
        node.push_ack = True
        node.send_ack()
        with pytest.raises(CommandUncertain):
            await batch
        assert len(node.commands) == 1


async def test_priority_flush_codec_settings_and_wire_refusals():
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        leader, follower = group.nodes
        leader.add_source(3, name="Input", priority=10)
        group.join(follower, leader)
        await connect(client, *group.nodes)
        priority = await client.set_source_priority(leader.node_id, 3, 0)
        assert priority.sources[0].priority == 0
        assert priority.sources[0].latency_ms == 500
        with pytest.raises(CommandRejected) as missing:
            await client.set_source_priority(leader.node_id, 77, 0)
        assert missing.value.status is AckStatus.UNKNOWN_SOURCE

        with pytest.raises(CommandRejected) as rejected:
            await client.flush(follower.node_id)
        assert rejected.value.status is AckStatus.NOT_LEADER
        assert (await client.flush(leader.node_id)).node_id == leader.node_id

        requested = CodecSettings(Codec.OPUS, 128, 0, 0, False)
        configured = await client.set_codec(leader.node_id, requested)
        assert configured.codec == requested
        assert configured.stream_codec is Codec.OPUS
        switched = await client.set_codec(leader.node_id, CodecSettings(Codec.FLAC))
        assert switched.codec == CodecSettings(Codec.FLAC, 128, 0, 0, False)

        settings = NodeSettings(125, ChannelSelection.MONO, ClockSyncMode.BEATLOCK_FIXED)
        saved = await client.set_settings(leader.node_id, settings)
        assert saved.settings == settings
        command = leader.commands[-2].set_settings
        assert command.HasField("channel_selection") and command.channel_selection == 0
        assert leader.commands[-1].set_source_latency == pb.SetSourceLatency(
            source=3, latency_ms=125
        )
        assert leader.node.clock_sync_mode == pb.CLOCK_SYNC_MODE_BEATLOCK_FLOAT
        assert saved.settings.clock_sync is ClockSyncMode.BEATLOCK_FIXED

        leader.node.sink_channels = 2
        leader.changed()
        with pytest.raises(CommandRejected) as stereo:
            await client.set_settings(
                leader.node_id, NodeSettings(channel_selection=ChannelSelection.LEFT)
            )
        assert stereo.value.status is AckStatus.NOT_SUPPORTED


async def test_bond_join_waits_for_the_matching_operation_and_only_contacts_the_representative():
    async with open_udp_group(count=3) as group, UmaClient(discover=False) as client:
        rep, mate, kitchen = group.nodes
        group.join(mate, rep)
        ids = [rep.node_id, mate.node_id]
        rep.node.single_speaker = mate.node.single_speaker = True
        rep.topology = leader_topology(rep, (rep, mate), revision=7)
        mate.topology = pb.GroupTopology(
            revision=7, capacity=5, leader_id=rep.node_id, leader_instance=1,
            representative=rep.node_id, members=ids,
        )
        kitchen.topology = leader_topology(kitchen, revision=3)
        await connect(client, *group.nodes)

        def reserve(command):
            edit = command.edit_group
            assert edit.action == pb.GROUP_ACTION_JOIN
            assert edit.revision == 7 and edit.operation
            assert edit.leader_id == kitchen.node_id and edit.leader.port == kitchen.audio_port
            assert edit.leader_instance == 1
            rep.topology.operation = edit.operation
            rep.topology.status = pb.GROUP_OPERATION_PENDING
            rep.changed()
            return pb.ACK_STATUS_PENDING

        rep.command_hook = reserve
        joining = asyncio.create_task(client.join(rep.node_id, kitchen.node_id, timeout=3))
        await commands(rep, 1)
        await pending(joining)
        rep.node.role = pb.ROLE_FOLLOWER
        rep.node.leader_id = rep.topology.leader_id = kitchen.node_id
        rep.node.subscribed = True
        rep.members.clear()
        rep.topology.ClearField("playback")
        rep.topology.free_slots = 0
        operation = rep.topology.operation
        rep.topology.status = pb.GROUP_OPERATION_SUCCEEDED
        rep.topology.operation = operation % 0xffffffff + 1
        rep.changed()
        await pending(joining)
        rep.topology.operation = operation
        rep.changed()
        await pending(joining)
        kitchen.members[rep.node_id] = rep.volume
        kitchen.topology = leader_topology(kitchen, (rep, mate), revision=4)
        kitchen.changed()
        await pending(joining)  # The second physical subscription has not arrived.
        kitchen.members[mate.node_id] = mate.volume
        kitchen.changed()
        result = await joining
        assert result.leader.members == (
            GroupMember(rep.node_id, result.node.volume),
            GroupMember(mate.node_id, result.node.volume),
        )
        assert await client.join(rep.node_id, kitchen.node_id) == result
        assert result.node.topology.members == tuple(ids)
        assert not mate.commands and not kitchen.commands and len(rep.commands) == 1

        def reject(command):
            assert command.edit_group.action == pb.GROUP_ACTION_DETACH
            rep.topology.operation = command.edit_group.operation
            rep.topology.status = pb.GROUP_OPERATION_FAILED
            rep.changed()
            return pb.ACK_STATUS_PENDING

        rep.command_hook = reject
        with pytest.raises(CommandRejected) as refused:
            await client.leave(rep.node_id)
        assert refused.value.status is AckStatus.FAILED


async def test_standalone_room_detaches_by_ticket_when_no_bonds_remain():
    async with open_udp_group() as group, UmaClient(discover=False) as client:
        speaker, leader = group.nodes
        group.join(speaker, leader)
        speaker.topology = pb.GroupTopology(
            revision=3, capacity=5, leader_id=leader.node_id, leader_instance=1,
        )
        await connect(client, *group.nodes)

        def detach(request):
            edit = request.edit_group
            assert edit.action == pb.GROUP_ACTION_DETACH and edit.revision == 3
            speaker.topology = leader_topology(speaker, revision=4)
            speaker.topology.operation = edit.operation
            speaker.topology.status = pb.GROUP_OPERATION_SUCCEEDED
            group.leave(speaker)
            return pb.ACK_STATUS_OK

        speaker.command_hook = detach
        change = await client.leave(speaker.node_id)
        assert change.node.role is Role.STANDALONE and not leader.commands
