"""Private assembly point and operation contracts for the async facade."""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Protocol

from zeroconf import Zeroconf
from zeroconf.asyncio import AsyncZeroconf

from ._nodes import NodeDirectory
from .diagnostics import Diagnostics
from .errors import AckStatus
from .models import (
    CodecSettings,
    Endpoint,
    GroupChange,
    MediaOperation,
    MediaStatus,
    NodeId,
    NodeSettings,
    NodeSnapshot,
    SourceAction,
)


@dataclass(frozen=True, slots=True)
class ClientConfig:
    installation_id: NodeId
    discover: bool
    endpoints: tuple[Endpoint, ...]
    zeroconf: AsyncZeroconf | Zeroconf | None


@dataclass(frozen=True, slots=True)
class CommandAck:
    request_id: int
    status: AckStatus
    revision: int | None
    application: bytes


class Transport(Protocol):
    async def command(
        self,
        node_id: NodeId,
        endpoint: Endpoint,
        request: tuple[int, bytes],
        *,
        timeout: float,
    ) -> CommandAck: ...


class Discovery(Protocol):
    async def connect(
        self, endpoint: Endpoint, *, expected_node_id: NodeId | None, timeout: float
    ) -> NodeSnapshot: ...


class Player(Protocol):
    async def join(self, node_id: NodeId, leader_id: NodeId, *, timeout: float) -> GroupChange: ...

    async def leave(self, node_id: NodeId, *, timeout: float) -> GroupChange: ...

    async def set_volume(
        self, node_id: NodeId, *, level: float | None, muted: bool | None, timeout: float
    ) -> NodeSnapshot: ...

    async def set_group_volume(
        self, node_id: NodeId, level: float, *, timeout: float
    ) -> NodeSnapshot: ...

    async def source_action(
        self, node_id: NodeId, action: SourceAction, *, timeout: float
    ) -> NodeSnapshot: ...

    async def set_source_priority(
        self, node_id: NodeId, source_id: int, priority: int, *, timeout: float
    ) -> NodeSnapshot: ...

    async def set_codec(
        self, node_id: NodeId, settings: CodecSettings, *, timeout: float
    ) -> NodeSnapshot: ...

    async def set_settings(
        self, node_id: NodeId, settings: NodeSettings, *, timeout: float
    ) -> NodeSnapshot: ...

    async def flush(self, node_id: NodeId, *, timeout: float) -> NodeSnapshot: ...


class Media(Protocol):
    async def play_music(
        self, node_id: NodeId, url: str, *, operation_id: str | None, timeout: float
    ) -> MediaOperation: ...

    async def announce(
        self,
        node_id: NodeId,
        url: str,
        *,
        operation_id: str | None,
        gain: int | None,
        timeout: float,
    ) -> MediaOperation: ...

    async def media_status(self, operation: MediaOperation, *, timeout: float) -> MediaStatus: ...

    async def stop_media(self, operation: MediaOperation, *, timeout: float) -> MediaStatus: ...

    async def pause_music(self, operation: MediaOperation, *, timeout: float) -> MediaStatus: ...

    async def resume_music(self, operation: MediaOperation, *, timeout: float) -> MediaStatus: ...


@dataclass(frozen=True, slots=True)
class Runtime:
    transport: Transport | None = None
    discovery: Discovery | None = None
    player: Player | None = None
    media: Media | None = None
    diagnostics: Diagnostics | None = None


@asynccontextmanager
async def open_runtime(config: ClientConfig, nodes: NodeDirectory) -> AsyncIterator[Runtime]:
    """Open the shared Conductor transport in the client's runtime scope."""
    from ._diagnostics import DiagnosticsController
    from ._discovery import open_discovery
    from ._transport import AsyncTransport

    async with AsyncExitStack() as stack:
        transport = await stack.enter_async_context(AsyncTransport.open(config.installation_id))
        discovery = await stack.enter_async_context(open_discovery(config, nodes, transport))
        diagnostics = DiagnosticsController(transport, nodes, discovery.accepts)
        stack.callback(diagnostics.close)
        yield Runtime(transport=transport, discovery=discovery, diagnostics=diagnostics)
