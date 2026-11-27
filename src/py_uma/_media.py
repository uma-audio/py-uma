"""Route bridge media operations and keep their physical acceptor stable."""

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from math import isfinite
from uuid import uuid4

from google.protobuf.message import DecodeError  # type: ignore[import-untyped]

from ._device import MEDIA_ERRORS, media_command, pb, validate_operation_id
from ._nodes import NodeDirectory, NodeObservation
from ._runtime import Transport
from .errors import (
    AckStatus,
    CommandRejected,
    CommandUncertain,
    NodeUnavailable,
    UmaError,
    UnknownNode,
)
from .models import Availability, MediaKind, MediaOperation, MediaState, MediaStatus, NodeId, Role

_POLL_INTERVAL = 0.05
_TRANSIENT_ACKS = (AckStatus.BUSY, AckStatus.STALE, AckStatus.NOT_SUBSCRIBED)


type _OperationKey = tuple[NodeId, str]
type _Arguments = tuple[MediaKind, str, int]
type _Claim = tuple[MediaKind, NodeId] | _OperationKey
type _Watch = tuple[int, int]


@dataclass(frozen=True, slots=True)
class _Submission:
    selected: NodeId
    operation: MediaOperation
    signature: _Arguments
    can_confirm: bool


def _key(operation: MediaOperation) -> _OperationKey:
    return operation.node_id, operation.operation_id


class DeviceMedia:
    def __init__(
        self,
        transport: Transport,
        nodes: NodeDirectory,
        current_watch: Callable[[NodeId], _Watch | None],
    ) -> None:
        self._transport = transport
        self._nodes = nodes
        self._current_watch = current_watch
        self._pending: dict[_OperationKey, _Submission] = {}
        self._confirmed: dict[NodeId, OrderedDict[str, tuple[_Arguments, _Watch]]] = {}
        self._music: dict[NodeId, MediaOperation] = {}
        self._selected: dict[NodeId, MediaOperation] = {}
        self._claimed: set[_Claim] = set()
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
        self, operation: MediaOperation, *nodes: NodeId, deadline: float
    ) -> AsyncIterator[None]:
        claims: set[_Claim] = {_key(operation)}
        claims.update((operation.kind, node_id) for node_id in (*nodes, operation.node_id))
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
            op
            for pending in self._pending.values()
            if (op := pending.operation).kind is MediaKind.MUSIC
            and (pending.selected == node_id or op.node_id == acceptor)
        )
        return tuple(dict.fromkeys(op for op in (selected, physical, *pending) if op is not None))

    def _current(self, observation: NodeObservation | None) -> bool:
        return (
            observation is not None
            and observation.watch is not None
            and observation.watch == self._current_watch(observation.snapshot.node_id)
            and observation.snapshot.availability is Availability.ONLINE
            and observation.snapshot.role is not None
        )

    def _leader(self, node_id: NodeId) -> NodeId:
        self._nodes.resolve(node_id)
        observed = self._nodes.observe(node_id)
        if observed is None or not self._current(observed):
            raise NodeUnavailable(node_id)
        snapshot = observed.snapshot
        if snapshot.role is not Role.FOLLOWER:
            return node_id
        leader_id = snapshot.leader_id
        if leader_id is None or leader_id == node_id:
            raise NodeUnavailable(node_id)
        self._nodes.resolve(leader_id)
        leader = self._nodes.observe(leader_id)
        if leader is None or not self._current(leader) or leader.snapshot.role is Role.FOLLOWER:
            raise NodeUnavailable(leader_id)
        return leader_id

    def _music_acceptor(self, selected: NodeId, identifier: str) -> NodeId:
        for pending in self._pending.values():
            operation = pending.operation
            if (
                operation.operation_id == identifier
                and operation.kind is MediaKind.MUSIC
                and selected in (pending.selected, operation.node_id)
            ):
                return operation.node_id
        return self._leader(selected)

    async def play_music(
        self, node_id: NodeId, url: str, *, operation_id: str | None, timeout: float
    ) -> MediaOperation:
        identifier = uuid4().hex if operation_id is None else operation_id
        arguments = media_command("play-music", operation=identifier, url=url)
        deadline = self._deadline(timeout)
        signature = (MediaKind.MUSIC, url, 100)
        refreshed = False
        while True:
            acceptor = self._music_acceptor(node_id, identifier)
            operation = MediaOperation(acceptor, identifier, MediaKind.MUSIC)
            older = self._previous(node_id, acceptor)
            try:
                async with self._reserve(
                    operation, node_id, *(op.node_id for op in older), deadline=deadline
                ):
                    if self._music_acceptor(node_id, identifier) != acceptor or (
                        self._previous(node_id, acceptor) != older
                    ):
                        continue
                    key = _key(operation)
                    can_confirm = True
                    if key not in self._pending:
                        existing, can_confirm = await self._inspect(
                            operation,
                            signature,
                            older,
                            operation_id is not None,
                            deadline,
                        )
                        if not existing:
                            for previous in older:
                                if previous == operation:
                                    continue
                                if self._leader(node_id) != acceptor:
                                    break
                                await self._retire_music(previous, deadline)
                        if self._leader(node_id) != acceptor:
                            continue
                    selected = self._nodes.observe(node_id)
                    generation = selected.generation if selected is not None else 0
                    try:
                        await self._submit(
                            _Submission(node_id, operation, signature, can_confirm),
                            arguments,
                            deadline,
                        )
                    except CommandRejected as error:
                        if error.status is not AckStatus.NOT_LEADER or refreshed:
                            raise
                        refusal = error
                    else:
                        return operation
            except TimeoutError:
                raise CommandUncertain(acceptor, operation=operation) from None
            await self._refresh_leader(node_id, acceptor, generation, refusal, deadline)
            refreshed = True

    async def _refresh_leader(
        self,
        selected: NodeId,
        old_leader: NodeId,
        generation: int,
        refusal: CommandRejected,
        deadline: float,
    ) -> None:
        def has_leader(observation: NodeObservation) -> bool:
            if not self._current(observation):
                return False
            try:
                return self._leader(selected) != old_leader
            except (NodeUnavailable, UnknownNode):
                return False

        try:
            await self._nodes.wait_for(
                selected,
                after=generation,
                timeout=self._remaining(deadline),
                predicate=has_leader,
            )
        except (TimeoutError, NodeUnavailable):
            raise refusal from None

    async def _inspect(
        self,
        operation: MediaOperation,
        signature: _Arguments,
        older: tuple[MediaOperation, ...],
        explicit_id: bool,
        deadline: float,
    ) -> tuple[bool, bool]:
        history = self._confirmed.get(operation.node_id)
        record = history.get(operation.operation_id) if history is not None else None
        watch = self._current_watch(operation.node_id)
        known = record[0] if record is not None and record[1] == watch else None
        needs_replacement = any(previous != operation for previous in older)
        if not needs_replacement and (known is not None or not explicit_id):
            return False, known is None or known == signature

        # A status reply identifies an existing operation by ID but has no URL, kind or gain.
        # If this ID was not created here, first check whether its history entry already exists.
        remaining = self._remaining(deadline)
        probe_deadline = deadline if needs_replacement else deadline - remaining * 2 / 3
        try:
            await self._read(operation, probe_deadline)
        except CommandRejected as error:
            if self._missing(error):
                return False, True
            if needs_replacement:
                raise
        except (CommandUncertain, NodeUnavailable, UnknownNode):
            if needs_replacement:
                raise
        else:
            return True, known == signature
        return False, False

    async def _retire_music(self, operation: MediaOperation, deadline: float) -> None:
        try:
            await self._stop(operation, deadline)
        except CommandRejected as error:
            if not self._missing(error):
                raise
            # Active workers keep their history entries on their accepting speaker.
            self._forget(operation)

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
        signature = (MediaKind.ANNOUNCEMENT, url, 100 if gain is None else gain)
        try:
            async with self._reserve(operation, deadline=deadline):
                _, can_confirm = (
                    await self._inspect(
                        operation,
                        signature,
                        (),
                        operation_id is not None,
                        deadline,
                    )
                    if _key(operation) not in self._pending
                    else (False, False)
                )
                await self._submit(
                    _Submission(node_id, operation, signature, can_confirm),
                    arguments,
                    deadline,
                )
        except TimeoutError:
            raise CommandUncertain(node_id, operation=operation) from None
        return operation

    async def _submit(
        self, submission: _Submission, arguments: tuple[int, bytes], deadline: float
    ) -> None:
        operation = submission.operation
        key = _key(operation)
        previous = self._pending.get(key)
        watch = self._current_watch(operation.node_id)
        if previous is None:
            self._pending[key] = submission
            try:
                # Allow time for a readback if the submit Ack is lost.
                now = asyncio.get_running_loop().time()
                dispatch_deadline = deadline - min(1.0, (deadline - now) / 2)
                status = await self._wire(operation, arguments, dispatch_deadline)
            except CommandUncertain as error:
                status = await self._recover(operation, error, deadline)
                if not submission.can_confirm:
                    raise self._unconfirmed(operation, error) from error
            except (CommandRejected, NodeUnavailable, UnknownNode):
                self._pending.pop(key, None)
                raise
        else:
            uncertainty = CommandUncertain(operation.node_id, operation=operation)
            status = await self._recover(previous.operation, uncertainty, deadline)
            if not previous.can_confirm or previous.signature != submission.signature:
                raise self._unconfirmed(operation, uncertainty)

        self._pending.pop(key, None)
        if watch is not None and watch == self._current_watch(operation.node_id):
            confirmed = self._confirmed.setdefault(operation.node_id, OrderedDict())
            confirmed[operation.operation_id] = (submission.signature, watch)
            confirmed.move_to_end(operation.operation_id)
            if len(confirmed) > 8:
                confirmed.popitem(last=False)
        if operation.kind is MediaKind.MUSIC:
            if status.state.terminal:
                self._forget(operation)
            else:
                self._music[operation.node_id] = operation
                self._selected[submission.selected] = operation

    @staticmethod
    def _unconfirmed(operation: MediaOperation, error: CommandUncertain) -> CommandUncertain:
        return CommandUncertain(
            operation.node_id,
            status=error.status,
            device_error=error.device_error,
            detail="media readback does not identify the submitted arguments",
            operation=operation,
        )

    async def _recover(
        self, operation: MediaOperation, uncertainty: CommandUncertain, deadline: float
    ) -> MediaStatus:
        try:
            return await self._read(operation, deadline)
        except UmaError as error:
            raise uncertainty from error

    def _forget(self, operation: MediaOperation) -> None:
        if self._music.get(operation.node_id) == operation:
            del self._music[operation.node_id]
        for selected, previous in tuple(self._selected.items()):
            if previous == operation:
                del self._selected[selected]
        self._pending.pop(_key(operation), None)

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
                if error.status not in _TRANSIENT_ACKS or self._remaining(deadline) <= 0:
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
                if error.status not in _TRANSIENT_ACKS or self._remaining(deadline) <= 0:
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
        self._forget(operation)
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
