"""Route bridge media operations and keep their physical acceptor stable."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from math import isfinite
from uuid import uuid4

from google.protobuf.message import DecodeError  # type: ignore[import-untyped]

from ._device import MEDIA_ERRORS, media_command, pb, validate_operation_id
from ._nodes import NodeDirectory
from ._runtime import Transport
from .errors import (
    AckStatus,
    CommandRejected,
    CommandUncertain,
    NodeUnavailable,
    UmaError,
    UnknownNode,
)
from .models import MediaKind, MediaOperation, MediaState, MediaStatus, NodeId, Role

_POLL_INTERVAL = 0.05
_READ_RETRY_STATUSES = (AckStatus.BUSY, AckStatus.STALE, AckStatus.NOT_SUBSCRIBED)


@dataclass(frozen=True, slots=True)
class _Submission:
    selected: NodeId
    operation: MediaOperation
    arguments: tuple[int, bytes]
    signature: tuple[str, int]


class DeviceMedia:
    def __init__(self, transport: Transport, nodes: NodeDirectory) -> None:
        self._transport = transport
        self._nodes = nodes
        self._pending: dict[MediaOperation, _Submission] = {}
        self._music: dict[NodeId, MediaOperation] = {}
        self._selected: dict[NodeId, MediaOperation] = {}
        self._claimed: set[tuple[MediaKind, NodeId]] = set()
        self._released = asyncio.Event()

    @staticmethod
    def _deadline(timeout: float) -> float:
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("media timeout must be finite and positive")
        return asyncio.get_running_loop().time() + timeout

    @staticmethod
    def _remaining(deadline: float) -> float:
        return deadline - asyncio.get_running_loop().time()

    @asynccontextmanager
    async def _reserve(
        self, kind: MediaKind, *node_ids: NodeId, deadline: float
    ) -> AsyncIterator[None]:
        claims = {(kind, node_id) for node_id in node_ids}
        async with asyncio.timeout_at(deadline):
            while claims & self._claimed:
                await self._released.wait()
        self._claimed.update(claims)
        try:
            yield
        finally:
            self._claimed.difference_update(claims)
            self._released.set()
            self._released = asyncio.Event()

    def _previous(self, node_id: NodeId, acceptor: NodeId) -> tuple[MediaOperation, ...]:
        selected = self._selected.get(node_id)
        physical = self._music.get(acceptor)
        pending = (
            operation
            for operation, submission in self._pending.items()
            if operation.kind is MediaKind.MUSIC
            and (submission.selected == node_id or operation.node_id == acceptor)
        )
        return tuple(dict.fromkeys(op for op in (selected, physical, *pending) if op is not None))

    def _leader(self, node_id: NodeId) -> NodeId:
        self._nodes.resolve(node_id)
        snapshot = self._nodes.lookup(node_id)
        if snapshot is None or snapshot.role is None:
            raise NodeUnavailable(node_id)
        if snapshot.role is Role.FOLLOWER:
            if snapshot.leader_id is None:
                raise NodeUnavailable(node_id)
            return snapshot.leader_id
        return node_id

    async def play_music(
        self, node_id: NodeId, url: str, *, operation_id: str | None, timeout: float
    ) -> MediaOperation:
        identifier = uuid4().hex if operation_id is None else operation_id
        arguments = media_command("play-music", operation=identifier, url=url)
        deadline = self._deadline(timeout)
        acceptor = self._pending_music_acceptor(node_id, identifier)
        if acceptor is None:
            acceptor = self._leader(node_id)

        refusal: CommandRejected | None = None
        while True:
            operation = MediaOperation(acceptor, identifier, MediaKind.MUSIC)
            older = self._previous(node_id, acceptor)
            try:
                async with self._reserve(
                    MediaKind.MUSIC,
                    node_id,
                    acceptor,
                    *(op.node_id for op in older),
                    deadline=deadline,
                ):
                    pending = self._pending_music_acceptor(node_id, identifier)
                    current = pending or (self._leader(node_id) if refusal is None else acceptor)
                    if current != acceptor or self._previous(node_id, acceptor) != older:
                        acceptor = current
                        continue
                    await self._prepare_music(operation, older, deadline)
                    observed = self._nodes.observe(acceptor)
                    generation = observed.generation if observed is not None else 0
                    try:
                        await self._submit(
                            _Submission(node_id, operation, arguments, (url, 100)), deadline
                        )
                    except CommandRejected as error:
                        if (
                            error.status is not AckStatus.NOT_LEADER
                            or error.operation != operation
                            or refusal is not None
                        ):
                            raise
                        # Firmware replays an existing ID even on a follower.
                        # A definitive routing refusal also clears any vanished entry.
                        self._forget_music(operation)
                        refusal = error
                    else:
                        return operation
            except TimeoutError:
                raise CommandUncertain(acceptor, operation=operation) from None
            acceptor = await self._refresh_leader(operation, generation, refusal, deadline)

    def _pending_music_acceptor(self, selected: NodeId, identifier: str) -> NodeId | None:
        for operation, submission in self._pending.items():
            if (
                submission.selected == selected
                and operation.operation_id == identifier
                and operation.kind is MediaKind.MUSIC
            ):
                return operation.node_id
        # Repeating a music request through its original physical leader must
        # also find it after that leader becomes a follower.
        direct = MediaOperation(selected, identifier, MediaKind.MUSIC)
        if direct in self._pending or self._music.get(selected) == direct:
            return selected
        previous = self._selected.get(selected)
        if previous is not None and previous.operation_id == identifier:
            return previous.node_id
        return None

    async def _refresh_leader(
        self, operation: MediaOperation, generation: int, refusal: CommandRejected, deadline: float
    ) -> NodeId:
        try:
            observation = await self._nodes.wait_for(
                operation.node_id,
                after=generation,
                timeout=self._remaining(deadline),
                predicate=lambda current: (
                    current.snapshot.role is Role.FOLLOWER
                    and current.snapshot.leader_id not in (None, operation.node_id)
                ),
            )
        except (TimeoutError, NodeUnavailable):
            raise refusal from None
        leader_id = observation.snapshot.leader_id
        assert leader_id is not None
        return leader_id

    async def _prepare_music(
        self, operation: MediaOperation, older: tuple[MediaOperation, ...], deadline: float
    ) -> None:
        if not older or operation in older or operation in self._pending:
            return
        # The firmware checks its ID history before its active slot. An
        # existing ID should reach that check without stopping unrelated music.
        try:
            await self._read(operation, deadline)
        except CommandRejected as error:
            if not self._missing(error):
                raise
        else:
            return
        for previous in older:
            try:
                await self._stop(previous, deadline)
            except CommandRejected as error:
                if not self._missing(error):
                    raise
                # An active worker always keeps its history entry. Absence on
                # the original verified speaker establishes it is no longer active.
                self._forget_music(previous)

    async def announce(
        self,
        node_id: NodeId,
        url: str,
        *,
        operation_id: str | None,
        gain: int | None,
        timeout: float,
    ) -> MediaOperation:
        operation = MediaOperation(
            node_id,
            uuid4().hex if operation_id is None else operation_id,
            MediaKind.ANNOUNCEMENT,
        )
        arguments = media_command(
            "play-announcement",
            operation=operation.operation_id,
            url=url,
            gain=gain,
        )
        deadline = self._deadline(timeout)
        try:
            async with self._reserve(MediaKind.ANNOUNCEMENT, node_id, deadline=deadline):
                signature = (url, 100 if gain is None else gain)
                await self._submit(_Submission(node_id, operation, arguments, signature), deadline)
        except TimeoutError:
            raise CommandUncertain(node_id, operation=operation) from None
        return operation

    async def _submit(self, submission: _Submission, deadline: float) -> None:
        operation = submission.operation
        previous = self._pending.get(operation)
        if previous is None:
            self._pending[operation] = submission
            try:
                # Retain time to query the original node if every submit Ack is lost.
                now = asyncio.get_running_loop().time()
                dispatch_deadline = deadline - min(1.0, (deadline - now) / 2)
                status = await self._wire(operation, submission.arguments, dispatch_deadline)
            except CommandUncertain as error:
                status = await self._recover(operation, error, deadline)
            except (CommandRejected, NodeUnavailable, UnknownNode):
                del self._pending[operation]
                raise
        else:
            status = await self._recover(
                operation,
                CommandUncertain(operation.node_id, operation=operation),
                deadline,
            )

        self._pending.pop(operation, None)
        if operation.kind is MediaKind.MUSIC:
            if status.state.terminal:
                self._forget_music(operation)
            else:
                self._music[operation.node_id] = operation
                self._selected[submission.selected] = operation
        if previous is not None and previous.signature != submission.signature:
            raise CommandRejected(
                operation.node_id,
                AckStatus.FAILED,
                detail="conflict",
                device_error=259,
                operation=operation,
            )

    async def _recover(
        self, operation: MediaOperation, uncertainty: CommandUncertain, deadline: float
    ) -> MediaStatus:
        try:
            return await self._read(operation, deadline)
        except UmaError as error:
            raise uncertainty from error

    def _forget_music(self, operation: MediaOperation) -> None:
        if self._music.get(operation.node_id) == operation:
            del self._music[operation.node_id]
        for selected, previous in tuple(self._selected.items()):
            if previous == operation:
                del self._selected[selected]
        self._pending.pop(operation, None)

    async def _wire(
        self, operation: MediaOperation, arguments: tuple[int, bytes], deadline: float
    ) -> MediaStatus:
        node_id = operation.node_id
        endpoint = self._nodes.resolve(node_id)
        try:
            remaining = self._remaining(deadline)
            if remaining <= 0:
                raise TimeoutError
            async with asyncio.timeout_at(deadline):
                ack = await self._transport.command(node_id, endpoint, arguments, timeout=remaining)
        except TimeoutError:
            raise CommandUncertain(node_id, operation=operation) from None
        except CommandUncertain as error:
            raise CommandUncertain(
                node_id,
                status=error.status,
                detail=error.detail,
                device_error=error.device_error,
                operation=operation,
            ) from error

        try:
            reply = pb.DeviceReply.FromString(ack.application)
        except DecodeError:
            reply = None
        device_error = reply.error if reply is not None else None
        media = reply.media_status if reply is not None and reply.HasField("media_status") else None
        if ack.status is not AckStatus.OK or device_error:
            detail = media.error if media is not None else None
            if not detail and ack.status is AckStatus.FAILED and device_error is not None:
                detail = MEDIA_ERRORS.get(device_error)
            raise CommandRejected(
                node_id,
                ack.status,
                detail=detail or None,
                device_error=device_error,
                operation=operation,
            )
        try:
            state = MediaState(media.state) if media is not None else None
        except ValueError:
            state = None
        if media is None or state is None:
            raise CommandUncertain(
                node_id,
                status=ack.status,
                detail="invalid media reply",
                device_error=device_error,
                operation=operation,
            )
        return MediaStatus(operation, state, media.position_frames, media.error or None)

    @staticmethod
    def _missing(error: CommandRejected) -> bool:
        return error.status is AckStatus.FAILED and error.device_error == 261

    async def _read(self, operation: MediaOperation, deadline: float) -> MediaStatus:
        arguments = media_command("media-status", operation=operation.operation_id)
        while True:
            try:
                return await self._wire(operation, arguments, deadline)
            except CommandRejected as error:
                if error.status not in _READ_RETRY_STATUSES or self._remaining(deadline) <= 0:
                    raise
            except CommandUncertain as error:
                if error.status is AckStatus.OK or self._remaining(deadline) <= 0:
                    raise
            except (NodeUnavailable, UnknownNode):
                if self._remaining(deadline) <= 0:
                    raise
            await asyncio.sleep(max(0, min(_POLL_INTERVAL, self._remaining(deadline))))

    async def media_status(self, operation: MediaOperation, *, timeout: float) -> MediaStatus:
        return await self._read(operation, self._deadline(timeout))

    async def _stop(self, operation: MediaOperation, deadline: float) -> MediaStatus:
        arguments = media_command("media-stop", operation=operation.operation_id)
        while True:
            try:
                now = asyncio.get_running_loop().time()
                dispatch_deadline = deadline - min(1.0, (deadline - now) / 2)
                status = await self._wire(operation, arguments, dispatch_deadline)
                break
            except CommandUncertain as error:
                status = await self._recover(operation, error, deadline)
                break
            except CommandRejected as error:
                if error.status not in _READ_RETRY_STATUSES or self._remaining(deadline) <= 0:
                    raise
            except (NodeUnavailable, UnknownNode):
                if self._remaining(deadline) <= 0:
                    raise
            await asyncio.sleep(max(0, min(_POLL_INTERVAL, self._remaining(deadline))))
        while not status.state.terminal:
            remaining = self._remaining(deadline)
            if remaining <= 0:
                raise CommandUncertain(operation.node_id, operation=operation)
            await asyncio.sleep(min(_POLL_INTERVAL, remaining))
            status = await self._read(operation, deadline)
        if operation.kind is MediaKind.MUSIC:
            self._forget_music(operation)
        return status

    async def stop_media(self, operation: MediaOperation, *, timeout: float) -> MediaStatus:
        validate_operation_id(operation.operation_id)
        return await self._stop(operation, self._deadline(timeout))

    async def _music_control(
        self, action: str, operation: MediaOperation, timeout: float
    ) -> MediaStatus:
        if operation.kind is not MediaKind.MUSIC:
            raise ValueError("pause and resume require a music operation")
        arguments = media_command(action, operation=operation.operation_id)
        return await self._wire(operation, arguments, self._deadline(timeout))

    async def pause_music(self, operation: MediaOperation, *, timeout: float) -> MediaStatus:
        return await self._music_control("media-pause", operation, timeout)

    async def resume_music(self, operation: MediaOperation, *, timeout: float) -> MediaStatus:
        return await self._music_control("media-resume", operation, timeout)
