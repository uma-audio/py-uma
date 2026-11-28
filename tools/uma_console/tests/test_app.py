"""Drive the Textual app with real keyboard and mouse events over loopback UDP."""

import asyncio
import json
import socket
from collections import defaultdict

import pytest
from py_uma import MediaKind, MediaOperation, UmaClient, conductor
from py_uma.device_state import pb as bridge
from test_media import MediaBoard
from textual.widgets import DataTable, Input, OptionList, Select, Static
from validation.udp_group import open_udp_group, pb

from uma_console.app import UmaConsole

MUSIC = "https://player.local/track.wav?sig=a%2Fb"
CLIP = "http://player.local/clip.wav"


async def until(predicate, *, timeout=5):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.02)


async def fill(pilot, widget, value):
    assert await pilot.click(f"#{widget}", offset=(2, 1)), widget
    await pilot.press("home", "shift+end", *value)
    assert pilot.app.query_one(f"#{widget}", Input).value == value


@pytest.mark.asyncio
async def test_pilot_discovers_connects_controls_and_releases(monkeypatch, tmp_path):
    boards = defaultdict(MediaBoard)

    def application(node, payload):
        command = bridge.DeviceCommand.FromString(payload)
        status, reply = boards[node.node_id].handle(node, command)
        return status, reply.SerializeToString()

    async with open_udp_group(application=application) as group, open_udp_group() as manual_group:
        leader, follower = group.nodes
        manual = manual_group.leader
        leader.node.name, follower.node.name = "Kitchen [A]", "Studio"
        manual.node.name = "Manual"
        follower.core_topics |= pb.TOPIC_MONITOR | pb.TOPIC_LOG
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
        app_data = tmp_path / "audio.uma.app"
        app_data.mkdir()
        speaker_names = json.dumps({f"{follower.node_id:016x}": "Local nickname"})
        (app_data / "shared_preferences.json").write_text(
            json.dumps({"conductor.speakerNames": speaker_names}),
            encoding="utf-8",
        )

        async with group.advertise() as zeroconf:
            app = UmaConsole(UmaClient(zeroconf=zeroconf))
            async with app.run_test(size=(100, 30)) as pilot:
                table = app.query_one("#speakers", DataTable)

                def displayed(widget):
                    return str(app.query_one(f"#{widget}", Static).content)

                async def click(widget, *, offset=(0, 0)):
                    assert await pilot.click(f"#{widget}", offset=offset), widget

                async def select_node(node):
                    key = f"{node.node_id:016x}"
                    await click("speakers", offset=(2, table.get_row_index(key) + 1))
                    await until(lambda: key in displayed("speaker-state"))

                async def tab(name):
                    await click(f"--content-tab-{name}-tab")
                    await pilot.pause()

                async def choose(widget, label, value):
                    select = app.query_one(f"#{widget}", Select)
                    menu = select.query_one(OptionList)
                    region = select.region
                    await pilot.click(offset=(region.x + 1, region.y + 1))
                    await until(lambda: menu.has_focus)

                    def highlighted_label():
                        option = menu.highlighted_option
                        return str(option.prompt) if option is not None else None

                    assert any(str(option.prompt) == label for option in menu.options)
                    async with asyncio.timeout(5):
                        while (current := highlighted_label()) != label:
                            await pilot.press("down")
                            await until(lambda: highlighted_label() != current)
                    await pilot.press("enter")
                    await until(lambda: select.value == value)

                async def command(button, text):
                    await click(button)
                    await until(lambda: text in displayed("feedback"))

                def contains(node):
                    return any(row.value == f"{node.node_id:016x}" for row in table.rows)

                await until(lambda: contains(leader) and contains(follower))
                assert not contains(manual)
                assert table.get_cell(f"{follower.node_id:016x}", "name").plain == "Studio"
                await select_node(leader)
                assert "standalone" in displayed("speaker-state")
                assert table.get_cell(f"{leader.node_id:016x}", "name").plain == "Kitchen [A]"
                leader.node.name = "Kitchen"
                leader.changed()
                await until(
                    lambda: table.get_cell(f"{leader.node_id:016x}", "name").plain == "Kitchen"
                )
                assert f"{leader.node_id:016x}" in displayed("speaker-state")

                await fill(pilot, "host", manual.endpoint.host)
                await fill(pilot, "port", str(manual.endpoint.control_port))
                await fill(pilot, "audio-port", str(manual.endpoint.audio_port))
                await command("connect", "Connected to Manual")
                await until(lambda: contains(manual))
                await select_node(manual)
                assert str(manual.endpoint.control_port) in displayed("speaker-state")

                await select_node(follower)
                await fill(pilot, "volume", "30")
                await command("set-volume", "set volume confirmed")
                assert follower.node.level == round(0.3 * conductor.LEVEL_SCALE)
                assert leader.node.level == 16_384
                await command("mute", "mute confirmed")
                await until(lambda: "(muted)" in displayed("speaker-state"))
                assert follower.node.muted and not leader.node.muted
                await command("unmute", "unmute confirmed")
                assert not follower.node.muted

                # DNS-SD can also see other fixtures. Choose the exact visible
                # node ID when several online speakers share a display name.
                manual.node.name = "Kitchen"
                manual.changed()
                await until(
                    lambda: table.get_cell(f"{manual.node_id:016x}", "name").plain == "Kitchen"
                )
                await tab("group")
                await choose("leader", f"Kitchen · {leader.node_id:016x}", leader.node_id)
                await command("join", "join confirmed")
                assert follower.leader_id == leader.node_id
                assert follower.node_id in leader.members
                await until(lambda: "Leader Kitchen" in displayed("speaker-state"))

                await fill(pilot, "group-volume", "40")
                await command("set-group-volume", "set group volume confirmed")
                assert leader.commands[-1].HasField("set_group_volume")
                assert follower.commands[-1].HasField("join")
                assert follower.node.level == round(0.4 * conductor.LEVEL_SCALE)
                assert leader.node.level > 16_384

                await tab("media")
                await fill(pilot, "url", "bad")
                await command("play-music", "direct HTTP(S) URL")
                assert not boards
                await fill(pilot, "url", MUSIC)
                await command("play-music", " on Kitchen")
                ((music_id, music),) = boards[leader.node_id].history.items()
                music_operation = MediaOperation(leader.node_id, music_id, MediaKind.MUSIC)
                assert app.query_one("#operation", Select).value == music_operation
                assert music.url == MUSIC and music.action == "play_music"
                assert not boards.get(follower.node_id)
                await command("media-status", "buffering")
                await command("media-pause", "paused")
                await command("media-resume", "rendering")

                await fill(pilot, "url", CLIP)
                await command("announce", " on Studio")
                (announcement,) = boards[follower.node_id].history.values()
                assert announcement.url == CLIP and announcement.action == "play_announcement"
                assert music.state == "rendering"
                await command("media-stop", "cancelled")
                assert announcement.state == "cancelled" and music.state == "rendering"
                await choose("operation", f"music · Kitchen · {music_id}", music_operation)
                await command("media-stop", "cancelled")
                assert music.state == "cancelled"

                await tab("diagnostics")
                await click("start-diagnostics")
                await until(lambda: "Denied debug, device" in displayed("diagnostics"))
                topics = pb.TOPIC_MONITOR | pb.TOPIC_LOG
                (address,) = (
                    peer
                    for peer, (_, granted) in follower._sessions.items()
                    if granted & topics == topics
                )
                follower._send(
                    conductor.MONITOR,
                    pb.Monitor(sequence=1, interval_ms=1000, core_load=[1250]),
                    address,
                )
                follower._send(
                    conductor.LOG,
                    pb.Log(first_line=1, lines=[pb.LogLine(unit="esp", text="Audio ready")]),
                    address,
                )
                await until(lambda: "Audio ready" in displayed("diagnostics"))
                assert "CPU 12.5%" in displayed("diagnostics")
                await click("stop-diagnostics")
                await until(lambda: "Feed stopped." in displayed("diagnostics"))
                await until(
                    lambda: follower._sessions.get(address, (None, None))[1] == conductor.STATE_TOPICS
                )

                await tab("group")
                await command("leave", "leave confirmed")
                assert follower.leader_id == follower.node_id and not leader.members
                await tab("diagnostics")
                await click("start-diagnostics")
                await until(lambda: "Granted monitor, log" in displayed("diagnostics"))
                await pilot.press("q")
            await until(
                lambda: all(address not in node._sessions for node in (leader, follower, manual))
            )
            assert not zeroconf.zeroconf.done
            with pytest.raises(RuntimeError, match="async context"):
                app.client.nodes()


@pytest.mark.asyncio
async def test_pilot_manual_connection_timeout_reports_destination():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as silent:
        silent.bind(("127.0.0.1", 0))
        host, port = silent.getsockname()
        app = UmaConsole(UmaClient(discover=False))
        async with app.run_test(size=(80, 24)) as pilot:
            table = app.query_one("#speakers", DataTable)
            assert table.has_focus
            assert table.row_count == 0
            await pilot.press("up")
            assert app.query_one("#speaker-state", Static).content == "Waiting for speakers…"

            await fill(pilot, "host", host)
            await fill(pilot, "port", str(port))
            assert await pilot.click("#connect")
            feedback = app.query_one("#feedback", Static)
            expected = f"Connection to {host}:{port} timed out."
            await until(lambda: feedback.content == expected, timeout=10)
            assert table.row_count == 0
            await pilot.press("q")
