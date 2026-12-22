"""Loopback Conductor peers for testing the installed public provider API."""

import asyncio
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from secrets import randbits
from typing import Any, cast

from zeroconf import IPVersion, ServiceInfo
from zeroconf.asyncio import AsyncZeroconf

from py_uma import Endpoint, NodeId, conductor
from validation.network_isolation import require_isolated_network

pb = conductor.pb
_HOST = "127.0.0.1"
_SERVICE_TYPE = "_conductor._udp.local."
_MAX_U32 = 0xFFFFFFFF
_MAX_U64 = 0xFFFFFFFFFFFFFFFF


class FakeNode(asyncio.DatagramProtocol):
    def __init__(self, group: "UdpGroup", node_id: NodeId, audio_port: int) -> None:
        self.group = group
        self.node_id = node_id
        self.audio_port = audio_port
        self.transport: asyncio.DatagramTransport
        self.endpoint: Endpoint
        self.node = pb.Node(
            name=f"Test {node_id:x}",
            leader_id=node_id,
            publisher_id=node_id,
            publisher_instance=1,
            leader_instance=1,
            single_speaker=False,
            sink_channels=1,
            latency_ms=100,
            level=16384,
            codec=pb.CodecSettings(
                opus_bitrate_kbps=256, opus_complexity=5, opus_loss_percent=20, fallback=True
            ),
        )
        self.members: dict[NodeId, Any] = {}
        self.sources = pb.Sources()
        self.playing: Any = None
        self.sequence = 0
        self.revision = 0
        self.core_topics = conductor.PLAYER_TOPICS
        self.topology: Any = None
        self.cookie = 1
        self.online = True
        self.push_state = True
        self.push_ack = True
        self.accept_join = True
        self.command_hook: Callable[[Any], int | None] | None = None
        self.commands: list[Any] = []
        self._sessions: dict[tuple[str, int], tuple[int, int]] = {}
        self._acks: dict[tuple[str, int], Any] = {}

    @property
    def leader_id(self) -> NodeId:
        return self.node.leader_id

    @property
    def volume(self) -> Any:
        return pb.Volume(level=self.node.level, muted=self.node.muted)

    def add_source(
        self, source_id: int, *, latency_ms: int = 500, capabilities: int = 0, **fields: Any
    ) -> None:
        self.sources.sources.add(
            id=source_id,
            latency_ms=latency_ms,
            capabilities=pb.CAPABILITY_PLAY | pb.CAPABILITY_PAUSE | capabilities,
            **fields,
        )

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = cast(asyncio.DatagramTransport, transport)
        host, port = transport.get_extra_info("sockname")
        self.endpoint = Endpoint(host, port, self.audio_port)

    def datagram_received(self, data: bytes, address: tuple[str, int]) -> None:
        if not self.online:
            return
        decoded = conductor.decode_header(data)
        assert decoded is not None
        kind, _, payload = decoded
        if kind == conductor.SUBSCRIBE:
            self._subscribe(pb.Subscribe.FromString(payload), address)
        elif kind == conductor.UNSUBSCRIBE:
            self._sessions.pop(address, None)
            self._acks.pop(address, None)
        elif kind == conductor.COMMAND:
            self._command(pb.Command.FromString(payload), address)

    def _send(self, kind: int, message: Any, address: tuple[str, int]) -> None:
        if self.online:
            self.transport.sendto(
                conductor.encode(self.node_id, kind, message.SerializeToString()), address
            )

    def _subscribe(self, request: Any, address: tuple[str, int]) -> None:
        reply = pb.SubscribeReply(session=request.session, cookie=self.cookie)
        if request.cookie != self.cookie:
            reply.status = pb.SUBSCRIBE_STATUS_COOKIE_REQUIRED
            self._send(conductor.SUBSCRIBE_REPLY, reply, address)
            return
        if self._sessions.get(address, (0, 0))[0] != request.session:
            self._acks.pop(address, None)
        reply.topics = request.topics & self.core_topics
        self._sessions[address] = request.session, reply.topics
        self._send(conductor.SUBSCRIBE_REPLY, reply, address)
        if self.push_state:
            self._state(address, reply.topics)

    def _command(self, request: Any, address: tuple[str, int]) -> None:
        if address not in self._sessions:
            self._send(
                conductor.ACK,
                pb.Ack(request_id=request.request_id, status=pb.ACK_STATUS_NOT_SUBSCRIBED),
                address,
            )
            return
        reply = self._acks.get(address)
        if reply is None or reply.request_id != request.request_id:
            self.commands.append(request)
            status = self.command_hook(request) if self.command_hook else None
            application = b""
            if status is None:
                status, application = self.group.execute(self, request)
            reply = pb.Ack(
                request_id=request.request_id,
                status=status,
                revision=self.revision,
                application=application,
            )
            self._acks[address] = reply
        if self.push_ack:
            self._send(conductor.ACK, reply, address)

    def send_ack(self) -> None:
        for address, ack in self._acks.items():
            self._send(conductor.ACK, ack, address)

    def changed(self) -> None:
        self.revision = (self.revision + 1) & _MAX_U32
        if self.push_state:
            self.heartbeat()

    def heartbeat(self) -> None:
        for address, (_, topics) in self._sessions.items():
            self._state(address, topics)

    def reboot(self) -> None:
        self.cookie += 1
        self._sessions.clear()
        self._acks.clear()
        self.sequence = self.revision = 0

    def _state(self, address: tuple[str, int], topics: int) -> None:
        if not topics & conductor.STATE_TOPICS:
            return
        self.sequence = (self.sequence + 1) & _MAX_U32
        state = pb.State(sequence=self.sequence, revision=self.revision)
        if topics & pb.TOPIC_NODE:
            state.node.CopyFrom(self.node)
        if topics & pb.TOPIC_NOW_PLAYING and self.playing is not None and not self.node.subscribed:
            state.now_playing.CopyFrom(self.playing)
        if topics & pb.TOPIC_SOURCES:
            state.sources.CopyFrom(self.sources)
        if topics & pb.TOPIC_GROUP:
            state.group.SetInParent()
            for node_id, volume in self.members.items():
                entry = state.group.followers.add(id=node_id)
                if volume is not None:
                    entry.volume.CopyFrom(volume)
        if self.topology is not None and topics & pb.TOPIC_GROUP_TOPOLOGY:
            self.topology.sequence = self.sequence
            self._send(conductor.GROUP_TOPOLOGY, self.topology, address)
        self._send(conductor.STATE, state, address)


type Application = Callable[[FakeNode, bytes], tuple[int, bytes]]


class UdpGroup:
    def __init__(self, count: int, application: Application | None) -> None:
        # Multicast reaches other fixture instances on the same loopback interface.
        # Distinct stable IDs prevent their speakers from sharing a discovery route.
        first_id = randbits(64)
        self.nodes = tuple(
            FakeNode(self, (first_id + index) % _MAX_U64 + 1, 4200 + index)
            for index in range(count)
        )
        self.leader, self.follower = self.nodes[:2]
        self._application = application

    def _peer(self, node_id: NodeId) -> FakeNode | None:
        return next((node for node in self.nodes if node.node_id == node_id), None)

    def leave(self, node: FakeNode) -> None:
        leader = self._peer(node.leader_id)
        if leader is not None and leader is not node:
            leader.members.pop(node.node_id, None)
            leader.changed()
        for member_id in node.members:
            member = self._peer(member_id)
            if member is not None and member.online:
                member.node.role = pb.ROLE_LEADER
                member.node.leader_id = member.node_id
                member.node.publisher_id = member.node_id
                member.node.subscribed = False
                member.changed()
        node.members.clear()
        node.node.role = pb.ROLE_LEADER
        node.node.leader_id = node.node_id
        node.node.publisher_id = node.node_id
        node.node.subscribed = False
        node.changed()

    def join(self, node: FakeNode, leader: FakeNode) -> None:
        self.leave(node)
        node.node.role = pb.ROLE_FOLLOWER
        node.node.leader_id = leader.node_id
        node.node.publisher_id = leader.node.publisher_id
        node.node.publisher_instance = leader.node.publisher_instance
        node.node.subscribed = (
            node.accept_join and leader.online and leader.node.role == pb.ROLE_LEADER
        )
        node.changed()
        if node.node.subscribed:
            leader.members[node.node_id] = node.volume
            leader.changed()

    def _set_group_volume(self, leader: FakeNode, level: int) -> None:
        volumes = [leader.volume, *(vol for vol in leader.members.values() if vol is not None)]
        loudest = max(volume.level for volume in volumes)
        target = max(level, round(conductor.LEVEL_SCALE / 256))

        def scaled(old: int) -> int:
            return round(old * target / loudest) if loudest else target

        leader.node.level = scaled(leader.node.level)
        for node_id, volume in leader.members.items():
            if volume is None:
                continue
            member = self._peer(node_id)
            if member is not None and member.online:
                member.node.level = scaled(volume.level)
                volume.level = member.node.level
                member.changed()
        leader.changed()

    def _playback(self, node: FakeNode, request: Any) -> int:
        target = self._peer(node.leader_id) or node
        if target.playing is not None:
            if request.action == pb.PLAYBACK_ACTION_PLAY:
                target.playing.state = pb.PLAYBACK_STATE_PLAYING
            elif request.action == pb.PLAYBACK_ACTION_PAUSE:
                target.playing.state = pb.PLAYBACK_STATE_PAUSED
            elif request.action == pb.PLAYBACK_ACTION_NEXT:
                target.playing.title = "Next track"
            elif request.action == pb.PLAYBACK_ACTION_PREVIOUS:
                target.playing.title = "Previous track"
            target.changed()
        return pb.ACK_STATUS_OK if target is node else pb.ACK_STATUS_FORWARDED

    def execute(self, node: FakeNode, request: Any) -> tuple[int, bytes]:
        match request.WhichOneof("kind"):
            case "application":
                if self._application is not None:
                    return self._application(node, request.application)
                return pb.ACK_STATUS_NOT_SUPPORTED, b""
            case "join":
                endpoint = request.join.leader
                assert endpoint.address == int.from_bytes(socket.inet_aton(_HOST), "big")
                leader = next(peer for peer in self.nodes if peer.audio_port == endpoint.port)
                self.join(node, leader)
            case "leave":
                self.leave(node)
            case "set_volume":
                volume = request.set_volume
                if volume.HasField("level"):
                    node.node.level = volume.level
                if volume.HasField("muted"):
                    node.node.muted = volume.muted
                node.changed()
                current_leader = self._peer(node.leader_id)
                if (
                    current_leader is not None
                    and current_leader is not node
                    and node.node.subscribed
                ):
                    current_leader.members[node.node_id] = node.volume
                    current_leader.changed()
            case "set_group_volume":
                if node.node.role == pb.ROLE_FOLLOWER:
                    return pb.ACK_STATUS_NOT_LEADER, b""
                self._set_group_volume(node, request.set_group_volume.level)
            case "playback":
                return self._playback(node, request.playback), b""
            case "set_source_priority":
                for source in node.sources.sources:
                    if source.id == request.set_source_priority.source:
                        source.priority = request.set_source_priority.priority
                        node.changed()
                        break
                else:
                    return pb.ACK_STATUS_UNKNOWN_SOURCE, b""
            case "set_source_latency":
                for source in node.sources.sources:
                    if source.id == request.set_source_latency.source:
                        source.latency_ms = request.set_source_latency.latency_ms
                        node.changed()
                        break
                else:
                    return pb.ACK_STATUS_UNKNOWN_SOURCE, b""
            case "set_codec":
                node.node.codec.CopyFrom(request.set_codec.codec)
                node.node.stream_codec = node.node.codec.codec
                node.changed()
            case "set_settings":
                settings = request.set_settings
                if settings.HasField("channel_selection") and node.node.sink_channels != 1:
                    return pb.ACK_STATUS_NOT_SUPPORTED, b""
                for wire, snapshot in (
                    ("channel_selection", "channel_selection"),
                    ("clock_sync", "clock_sync_preference"),
                ):
                    if settings.HasField(wire):
                        setattr(node.node, snapshot, getattr(settings, wire))
                node.changed()
            case "flush":
                if node.node.role == pb.ROLE_FOLLOWER:
                    return pb.ACK_STATUS_NOT_LEADER, b""
            case kind:
                raise AssertionError(f"unexpected command kind {kind}")
        return pb.ACK_STATUS_OK, b""

    def service(self, node: FakeNode, name: str | None = None) -> ServiceInfo:
        instance = name or f"Uma test {node.node_id:016x}"
        return ServiceInfo(
            _SERVICE_TYPE,
            f"{instance}.{_SERVICE_TYPE}",
            addresses=[socket.inet_aton(node.endpoint.host)],
            port=node.audio_port,
            properties={
                b"v": b"4",
                b"cv": b"1",
                b"id": f"{node.node_id:016x}".encode(),
                b"ctl": str(node.endpoint.control_port).encode(),
            },
            server=f"uma-{node.node_id:016x}.local.",
        )

    @asynccontextmanager
    async def advertise(self) -> AsyncIterator[AsyncZeroconf]:
        """Advertise the peers and provide a separate borrowed browser connection."""
        require_isolated_network()
        async with (
            AsyncZeroconf(interfaces=[_HOST], ip_version=IPVersion.V4Only) as publisher,
            AsyncZeroconf(interfaces=[_HOST], ip_version=IPVersion.V4Only) as browser,
        ):
            for node in self.nodes:
                await publisher.async_register_service(self.service(node))
            yield browser


@asynccontextmanager
async def open_udp_group(
    *,
    application: Application | None = None,
    count: int = 2,
) -> AsyncIterator[UdpGroup]:
    group = UdpGroup(count, application)
    opened: list[asyncio.BaseTransport] = []
    try:
        for node in group.nodes:
            transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: node, local_addr=(_HOST, 0)
            )
            opened.append(transport)
        yield group
    finally:
        for socket_transport in opened:
            socket_transport.close()
