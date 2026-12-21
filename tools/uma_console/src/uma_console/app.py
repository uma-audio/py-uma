"""Interactive terminal controls for Uma speakers."""

import argparse
import asyncio
from contextlib import aclosing, suppress

from py_uma import (
    Availability,
    CommandUncertain,
    Endpoint,
    MediaKind,
    MediaOperation,
    NodeId,
    NodeSnapshot,
    Role,
    UmaClient,
    UmaError,
)
from py_uma.diagnostics import DiagnosticSnapshot, DiagnosticTopic
from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Select,
    Static,
    TabbedContent,
    TabPane,
)
from textual.worker import Worker, WorkerCancelled

from .voice import VoicePanel

DIAGNOSTIC_TOPICS = tuple(DiagnosticTopic)


class UmaConsole(App[None]):
    TITLE = "Uma"
    BINDINGS = [("q", "quit", "Quit")]
    CSS = """
    #workspace { height: 1fr; }
    #speaker-panel { width: 33%; min-width: 23; border-right: solid $primary; }
    #speakers { height: 1fr; }
    #speaker-state { height: auto; min-height: 6; max-height: 10; padding: 0 1; }
    TabbedContent { width: 1fr; height: 1fr; }
    TabPane { padding: 0 1; }
    .row { height: auto; }
    .row Button { width: auto; min-width: 8; margin-right: 1; }
    .row Input { width: 1fr; }
    Input, Select, .row { margin-bottom: 1; }
    #voice-tab .row, #voice-delay { margin-bottom: 0; }
    #voice-tab Label { margin-top: 1; }
    #voice-status, #voice-level { margin-bottom: 1; }
    #feedback { height: auto; min-height: 1; max-height: 3; padding: 0 1; }
    """

    def __init__(self, client: UmaClient | None = None) -> None:
        super().__init__()
        self.client = client if client is not None else UmaClient()
        self._node_view: dict[NodeId, NodeSnapshot] = {}
        self._selected_id: NodeId | None = None
        self._leader_options: dict[NodeId, str] = {}
        self._media_operations: dict[MediaOperation, None] = {}
        self._watch: Worker[None] | None = None
        self._control: Worker[None] | None = None
        self._diagnostics: Worker[None] | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="workspace"):
            with Vertical(id="speaker-panel"):
                yield DataTable(cursor_type="row", id="speakers")
                yield Static("Waiting for speakers…", id="speaker-state", markup=False)
            with TabbedContent():
                with TabPane("Speaker", id="speaker-tab"), VerticalScroll():
                    yield Input(placeholder="Volume (%)", type="number", id="volume")
                    with Horizontal(classes="row"):
                        yield Button("Set volume", id="set-volume")
                        yield Button("Mute", id="mute")
                        yield Button("Unmute", id="unmute")
                    yield Input(placeholder="IPv4 address or hostname", id="host")
                    with Horizontal(classes="row"):
                        yield Input(placeholder="Control port (4011)", type="integer", id="port")
                        yield Input(
                            placeholder="Audio port (optional)", type="integer", id="audio-port"
                        )
                    yield Button("Connect", id="connect", variant="primary")
                with TabPane("Group", id="group-tab"), VerticalScroll():
                    yield Select[NodeId]([], prompt="Choose a leader", id="leader")
                    with Horizontal(classes="row"):
                        yield Button("Join", id="join")
                        yield Button("Leave / dissolve", id="leave")
                    yield Input(placeholder="Group volume (%)", type="number", id="group-volume")
                    yield Button("Set group volume", id="set-group-volume")
                with TabPane("Media", id="media-tab"), VerticalScroll():
                    yield Input(placeholder="HTTP(S) media URL", id="url")
                    with Horizontal(classes="row"):
                        yield Button("Play music", id="play-music", variant="primary")
                        yield Button("Announce here", id="announce")
                    yield Select[MediaOperation](
                        [], prompt="Choose a media operation", id="operation"
                    )
                    with Horizontal(classes="row"):
                        yield Button("Status", id="media-status")
                        yield Button("Pause", id="media-pause")
                        yield Button("Resume", id="media-resume")
                        yield Button("Stop", id="media-stop")
                with TabPane("Diagnostics", id="diagnostics-tab"), VerticalScroll():
                    with Horizontal(classes="row"):
                        yield Button("Inspect speaker", id="start-diagnostics")
                        yield Button("Stop feed", id="stop-diagnostics")
                    yield Static("Select a speaker to inspect.", id="diagnostics", markup=False)
                yield VoicePanel(self.client)
        yield Static("", id="feedback", markup=False)
        yield Footer()

    async def on_mount(self) -> None:
        table = self.query_one("#speakers", DataTable)
        table.add_column("Speaker", key="name")
        table.add_column("State", key="state")
        table.focus()
        try:
            await self.client.__aenter__()
        except (UmaError, OSError, ValueError) as error:
            self._feedback(str(error))
            return
        self._watch = self.run_worker(self._watch_nodes(), name="speakers")

    async def on_unmount(self) -> None:
        if self._watch is not None:
            # Textual cancels the workers before unmount. Let their contexts close
            # before closing the transport shared by those workers.
            await asyncio.gather(
                *(
                    worker.wait()
                    for worker in (self._watch, self._control, self._diagnostics)
                    if worker is not None
                ),
                return_exceptions=True,
            )
            await self.client.__aexit__(None, None, None)

    def _feedback(self, message: str) -> None:
        self.query_one("#feedback", Static).update(message)

    async def _watch_nodes(self) -> None:
        async with aclosing(self.client.watch_nodes()) as changes:
            async for snapshots in changes:
                self._show_nodes(snapshots)

    def _show_nodes(self, snapshots: tuple[NodeSnapshot, ...]) -> None:
        table = self.query_one("#speakers", DataTable)
        previous = self._node_view
        self._node_view = {node.node_id: node for node in snapshots}
        for node_id in previous.keys() - self._node_view.keys():
            table.remove_row(f"{node_id:016x}")
        for node in snapshots:
            key = f"{node.node_id:016x}"
            old = previous.get(node.node_id)
            if old is None:
                table.add_row(Text(node.name or key), str(node.availability), key=key)
            elif (old.name, old.availability) != (node.name, node.availability):
                table.update_cell(key, "name", Text(node.name or key), update_width=True)
                table.update_cell(key, "state", str(node.availability))
        if self._selected_id not in self._node_view:
            row = (
                table.coordinate_to_cell_key(table.cursor_coordinate).row_key
                if table.row_count
                else None
            )
            self._selected_id = int(row.value, 16) if row is not None and row.value else None
        self._show_selection()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        row_key = event.row_key
        if row_key is not None and row_key.value is not None:
            self._selected_id = int(row_key.value, 16)
            self._show_selection()

    def _show_selection(self) -> None:
        node = self._node_view.get(self._selected_id) if self._selected_id is not None else None
        details = "Waiting for speakers…"
        if node is not None:
            lines = [
                f"{node.node_id:016x} · {node.availability}",
                f"Role {node.role or 'unknown'}",
            ]
            if node.endpoint is not None:
                lines.insert(1, f"{node.endpoint.host}:{node.endpoint.control_port}")
            if node.leader_id is not None and node.leader_id != node.node_id:
                lines.append(f"Leader {self._node_label(node.leader_id)}")
            if node.members:
                lines.append(
                    "Members "
                    + ", ".join(self._node_label(member.node_id) for member in node.members)
                )
            if node.volume is not None:
                suffix = " (muted)" if node.volume.muted else ""
                lines.append(f"Volume {node.volume.level:.1%}{suffix}")
            if node.sources is not None:
                for source in node.sources:
                    if source.source_id == node.selected_source_id:
                        lines.append(f"Source {source.name}")
                        break
            if node.now_playing is not None:
                title = f" · {node.now_playing.title}" if node.now_playing.title else ""
                lines.append(f"{node.now_playing.state.value.title()}{title}")
            details = "\n".join(lines)
        self.query_one("#speaker-state", Static).update(details)
        self._show_voice()
        options = {
            candidate.node_id: (
                f"{candidate.name} · {candidate.node_id:016x}"
                if candidate.name
                else f"{candidate.node_id:016x}"
            )
            for candidate in self._node_view.values()
            if candidate.node_id != self._selected_id
            and candidate.availability is Availability.ONLINE
            and candidate.role in (Role.STANDALONE, Role.LEADER)
        }
        if options != self._leader_options:
            self._leader_options = options
            select = self.query_one("#leader", Select)
            value = select.value
            select.set_options((Text(label), node_id) for node_id, label in options.items())
            if value in options:
                select.value = value

    def on_tabbed_content_tab_activated(self) -> None:
        self._show_voice()

    def _show_voice(self) -> None:
        panel = self.query_one(VoicePanel)
        node = self._node_view.get(self._selected_id) if self._selected_id is not None else None
        if self.query_one(TabbedContent).active_pane is not panel:
            node = None
        panel.select(node.node_id if node and node.availability is Availability.ONLINE else None)

    def _node_label(self, node_id: NodeId) -> str:
        node = self._node_view.get(node_id)
        return node.name if node is not None and node.name else f"{node_id:016x}"

    def _input(self, widget: str) -> str:
        return self.query_one(f"#{widget}", Input).value

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        if action is None or self._watch is None:
            return
        if action == "stop-diagnostics":
            if self._diagnostics is not None and not self._diagnostics.is_finished:
                self._diagnostics.cancel()
                with suppress(WorkerCancelled):
                    await self._diagnostics.wait()
                self.query_one("#diagnostics", Static).update("Feed stopped.")
            return
        if action == "start-diagnostics":
            if self._selected_id is None:
                self._feedback("Select a speaker first.")
            elif self._diagnostics is not None and not self._diagnostics.is_finished:
                self._feedback("Stop the current diagnostic feed to inspect another speaker.")
            else:
                self._diagnostics = self.run_worker(
                    self._inspect(self._selected_id), name="diagnostics"
                )
            return
        if self._control is not None and not self._control.is_finished:
            self._feedback("A command is in progress.")
            return
        self._feedback("Working…")
        self._control = self.run_worker(self._perform(action, self._selected_id), name=action)

    async def _perform(self, action: str, node_id: NodeId | None) -> None:
        try:
            message = await self._command(action, node_id)
        except TimeoutError as error:
            message = str(error) or f"{action.replace('-', ' ').capitalize()} timed out."
        except (UmaError, OSError, ValueError) as error:
            message = str(error)
            if isinstance(error, CommandUncertain) and error.operation is not None:
                self._remember(error.operation)
                message = (
                    f"{message} · {error.operation.operation_id} on {error.operation.node_id:016x}"
                )
        self._feedback(message)

    async def _command(self, action: str, node_id: NodeId | None) -> str:
        if action == "connect":
            endpoint = Endpoint(
                self._input("host").strip(),
                int(self._input("port") or "4011"),
                int(audio_port) if (audio_port := self._input("audio-port")) else None,
            )
            try:
                node = await self.client.connect(endpoint)
            except TimeoutError as error:
                raise TimeoutError(
                    f"Connection to {endpoint.host}:{endpoint.control_port} timed out."
                ) from error
            return f"Connected to {node.name or f'{node.node_id:016x}'}"
        if action in ("media-status", "media-stop", "media-pause", "media-resume"):
            return await self._control_media(action)
        if node_id is None:
            return "Select a speaker first."
        match action:
            case "set-volume":
                await self.client.set_volume(node_id, level=float(self._input("volume")) / 100)
            case "mute" | "unmute":
                await self.client.set_volume(node_id, muted=action == "mute")
            case "set-group-volume":
                await self.client.set_group_volume(
                    node_id, float(self._input("group-volume")) / 100
                )
            case "join":
                leader_id = self.query_one("#leader", Select).value
                if not isinstance(leader_id, int):
                    return "Choose a leader."
                change = await self.client.join(node_id, leader_id)
                if change.former_member_ids:
                    names = ", ".join(
                        self._node_label(member) for member in change.former_member_ids
                    )
                    return f"Joined {self._node_label(leader_id)}. Former members: {names}"
            case "leave":
                await self.client.leave(node_id)
            case "play-music" | "announce":
                url = self._input("url")
                operation = await (
                    self.client.play_music(node_id, url)
                    if action == "play-music"
                    else self.client.announce(node_id, url)
                )
                self._remember(operation)
                return f"Accepted {operation.operation_id} on {self._node_label(operation.node_id)}"
        return f"{self._node_label(node_id)} · {action.replace('-', ' ')} confirmed"

    def _remember(self, operation: MediaOperation) -> None:
        self._media_operations[operation] = None
        select = self.query_one("#operation", Select)
        select.set_options(
            (Text(f"{op.kind} · {self._node_label(op.node_id)} · {op.operation_id}"), op)
            for op in reversed(self._media_operations)
        )
        select.value = operation

    async def _control_media(self, action: str) -> str:
        operation = self.query_one("#operation", Select).value
        if not isinstance(operation, MediaOperation):
            return "Choose a media operation."
        if action in ("media-pause", "media-resume") and operation.kind is MediaKind.ANNOUNCEMENT:
            return "Pause and resume are available for music."
        method = {
            "media-status": self.client.media_status,
            "media-stop": self.client.stop_media,
            "media-pause": self.client.pause_music,
            "media-resume": self.client.resume_music,
        }[action]
        status = await method(operation)
        error = f" · {status.error}" if status.error else ""
        return f"{status.state} · {status.position_frames / 48_000:.2f} s{error}"

    async def _inspect(self, node_id: NodeId) -> None:
        pane = self.query_one("#diagnostics", Static)
        label = self._node_label(node_id)
        pane.update(f"{label}\nWaiting for diagnostic grant…")
        try:
            async with self.client.diagnostics.subscribe(node_id, *DIAGNOSTIC_TOPICS) as feed:
                async for _ in feed.updates():
                    pane.update(self._diagnostic_text(label, feed.snapshot))
        except (UmaError, OSError, ValueError) as error:
            pane.update(f"{label}\n{error}")

    @staticmethod
    def _diagnostic_text(label: str, snapshot: DiagnosticSnapshot) -> str:
        lines = [label]
        if snapshot.grant is None:
            lines.append("Waiting for diagnostic grant…")
        else:
            granted = ", ".join(
                str(topic.name).lower()
                for topic in DIAGNOSTIC_TOPICS
                if topic & snapshot.grant.granted
            )
            denied = ", ".join(
                str(topic.name).lower()
                for topic in DIAGNOSTIC_TOPICS
                if topic & snapshot.grant.denied
            )
            lines.append(f"Granted {granted or 'none'}")
            if denied:
                lines.append(f"Denied {denied}")
        if snapshot.debug is not None:
            clock = snapshot.debug.clock
            lines.append(f"Clock {clock.state}, offset {clock.offset_ns} ns")
        if snapshot.monitor is not None:
            loads = ", ".join(f"{load:.1%}" for load in snapshot.monitor.cores)
            lines.append(f"CPU {loads or 'unknown'}")
        if snapshot.device is not None:
            device = snapshot.device
            lines.append(f"{device.schema} · {len(device.parts)}/{device.part_count} parts")
        lines.extend(
            f"{line.unit} {line.level} {line.tag} · {line.text}"
            for line in snapshot.log_lines()[-5:]
        )
        return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-discovery", action="store_true", help="connect to speakers manually")
    args = parser.parse_args(argv)
    UmaConsole(UmaClient(discover=not args.no_discovery)).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
