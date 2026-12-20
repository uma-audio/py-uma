"""Exercise installed entry points against simulated UDP speakers and Debug HTTP."""

import asyncio
import json
import os
import secrets
import signal
import sys
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from py_uma import conductor, device_control
from py_uma.device_state import pb as bridge
from validation.udp_group import UdpGroup, open_udp_group, pb

pytestmark = pytest.mark.asyncio

MODULES = {
    "uma-console": "uma_console.app",
    "uma-device-control": "uma_console.device_control",
    "uma-conductor-monitor": "uma_console.conductor_monitor",
    "uma-audio-trace": "uma_console.audio_trace",
    "uma-bridge-state": "uma_console.bridge_state",
}
URL = "https://player.local:8097/track.wav?signature=a%2Fb%3D&token=abcd"
TRACK = "test_track-0"
HOST = "127.0.0.1"


def invocations(tool):
    executable = Path(sys.executable).parent / tool
    assert executable.is_file(), f"install the console wheel before running tests ({executable})"
    yield (str(executable),)
    yield (sys.executable, "-m", MODULES[tool])


@asynccontextmanager
async def child(entry, *options, overrides=None):
    env = os.environ.copy()
    for name in tuple(env):
        if name.upper() in ("PYTHONPATH", "HIL_BRIDGE", "HIL_VOLUME_CAP") or name.lower().endswith(
            "_proxy"
        ):
            del env[name]
    env.update(overrides or {})
    process = await asyncio.create_subprocess_exec(
        *entry,
        *options,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd="/tmp",
        env=env,
    )
    try:
        yield process
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()


async def result(process, *, timeout=10):
    stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    return process.returncode, stdout.decode(), stderr.decode()


async def run(entry, *options, overrides=None):
    async with child(entry, *options, overrides=overrides) as process:
        return await result(process)


@pytest.mark.parametrize("tool", tuple(MODULES))
async def test_entry_point_and_module_help_have_the_same_arguments(tool):
    outputs = []
    for entry in invocations(tool):
        status, text, stderr = await run(entry, "--help")
        assert status == 0 and text.startswith("usage: ") and not stderr
        # argparse renders the program name differently under python -m.
        assert "[-h]" in text
        outputs.append(text.split("[-h]", 1)[1].split())
    assert all(text == outputs[0] for text in outputs)


@pytest.mark.parametrize(
    ("tool", "flags", "error"),
    [
        ("uma-device-control", (HOST, "unknown-command"), "invalid choice"),
        ("uma-device-control", (HOST, "set-name", "--port", "foo"), "invalid int value"),
        ("uma-audio-trace", (HOST, "--duration", "nan"), "--duration must be finite and positive"),
        ("uma-audio-trace", (HOST, "--interval-ms", "99"), "--interval-ms must be at least 100"),
    ],
)
async def test_argparse_errors_stay_on_stderr_with_status_two(tool, flags, error):
    for entry in invocations(tool):
        code, stdout, stderr = await run(entry, *flags)
        assert code == 2 and not stdout and stderr.startswith("usage: ") and error in stderr


# Each canonical parser action and its non-default flags. The expected field checks both
# oneof presence and the distinction between optional zero and absence.
DEVICE_ACTIONS = [
    ("pairing-on", (), "bluetooth_pairing"),
    ("pairing-off", (), "bluetooth_pairing"),
    ("devices", (), "bluetooth_devices"),
    ("forget", ("--address", "00-01-02-03-04-05"), "bluetooth_forget"),
    ("forget-all", (), "bluetooth_forget_all"),
    ("restart", (), "restart"),
    ("wifi-clear", (), "wifi_clear"),
    ("stm32-log-levels", (), "stm32_log_levels"),
    ("esp-log-level", ("--tag", "audio", "--level", "verbose"), "esp_log_level"),
    ("stm32-log-level", ("--module", "4", "--level", "off"), "stm32_log_level"),
    ("check-for-updates", (), "check_for_updates"),
    ("factory-reset", (), "factory_reset"),
    ("set-name", ("--name", "Küche"), "set_name"),
    ("play-music", ("--url", URL, "--id", TRACK), "play_music"),
    ("play-announcement", ("--url", URL, "--id", TRACK, "--gain", "0"), "play_announcement"),
    ("media-status", ("--id", TRACK), "media_status"),
    ("media-stop", ("--id", TRACK), "media_stop"),
    ("media-pause", ("--id", TRACK), "media_pause"),
    ("media-resume", ("--id", TRACK), "media_resume"),
]

DEFAULT_REPLY = {"error": 0, "wifi_cleared": False, "factory_reset": False, "devices": []}


def admin_reply(request, field, action):
    reply = bridge.DeviceReply()
    expected = DEFAULT_REPLY.copy()
    if field == "bluetooth_pairing":
        assert request.bluetooth_pairing is (action == "pairing-on")
    elif field == "bluetooth_forget":
        assert request.bluetooth_forget.address == bytes(range(6))
    elif field == "bluetooth_devices":
        reply.devices.add(address=bytes(range(6)), connected=True)
        expected["devices"] = [{"address": "00:01:02:03:04:05", "connected": True}]
    elif field == "set_name":
        assert request.set_name == "Küche"
    elif field in ("wifi_clear", "factory_reset"):
        key = "wifi_cleared" if field == "wifi_clear" else field
        setattr(reply, key, True)
        expected[key] = True
    elif field == "esp_log_level":
        assert request.esp_log_level == bridge.EspLogLevel(tag="audio", level="verbose")
        reply.esp_log_level.CopyFrom(request.esp_log_level)
        expected[field] = {"tag": "audio", "level": "verbose"}
    elif field == "stm32_log_levels":
        reply.stm32_log_levels.levels.add(module=0, level=0)
        expected[field] = {"levels": [{"module": 0, "level": 0}]}
    elif field == "stm32_log_level":
        assert request.stm32_log_level == bridge.Stm32LogLevel(module=4, level=6)
        reply.stm32_log_level.CopyFrom(request.stm32_log_level)
        expected[field] = {"module": 4, "level": 6}
    elif field == "check_for_updates":
        reply.update_check.status = bridge.UPDATE_CHECK_NO_NEW_UPDATE
        expected["update_check"] = {"status": "UPDATE_CHECK_NO_NEW_UPDATE"}
    return reply, expected


@pytest.mark.parametrize(
    ("action", "flags", "field"), DEVICE_ACTIONS, ids=[row[0] for row in DEVICE_ACTIONS]
)
async def test_device_actions_dispatch_and_emit_json(action, flags, field):
    observed = []

    def application(_, body):
        request = bridge.DeviceCommand.FromString(body)
        if request.WhichOneof("action") != field:
            raise AssertionError(request)
        if action in device_control.MEDIA_ACTIONS:
            value = getattr(request, field)
            if action in device_control.MEDIA_SUBMIT:
                assert (value.id, value.url) == (TRACK, URL)
                if action == "play-announcement":
                    assert value.HasField("gain") and value.gain == 0
            else:
                assert value == TRACK
            reply = bridge.DeviceReply(
                media_status=bridge.MediaStatus(
                    state="rendering", position_frames=2**32, error="fixture detail"
                )
            )
            expected = {
                "status": "ok",
                "device_error": 0,
                "state": "rendering",
                "position_frames": 2**32,
                "error": "fixture detail",
                "id": TRACK,
            }
        else:
            reply, expected = admin_reply(request, field, action)
        observed.append((body, expected))
        return pb.ACK_STATUS_OK, reply.SerializeToString()

    async with open_udp_group(application=application) as group:
        node = group.leader
        for entry in invocations("uma-device-control"):
            status, stdout, stderr = await run(
                entry,
                "localhost",
                action,
                "--port",
                str(node.endpoint.control_port),
                "--node-id",
                f"{node.node_id:x}",
                *flags,
            )
            assert status == 0 and not stderr
            assert json.loads(stdout) == observed[-1][1]
        assert len(observed) == len(tuple(invocations("uma-device-control")))
        assert all(body == observed[0][0] for body, _ in observed)


@pytest.mark.parametrize(
    ("action", "flags", "expected"),
    [
        ("forget", ("--address", "01:02"), "forget requires a six-byte Bluetooth address"),
        ("media-status", (), "media-status requires an operation ID"),
        ("play-music", (), "play-music requires a media URL"),
        (
            "play-announcement",
            ("--url", URL, "--gain", "101"),
            "announcement gain must be between 0 and 100",
        ),
        ("set-name", ("--name", " "), "set-name requires a nonblank name"),
        ("stm32-log-level", ("--module", "9"), "invalid STM32 module or level"),
        ("esp-log-level", ("--level", "trace"), "invalid ESP tag or level"),
    ],
)
async def test_device_input_error_returns_one_on_stderr(action, flags, expected):
    outputs = []
    for entry in invocations("uma-device-control"):
        code, out, stderr = await run(entry, HOST, action, *flags)
        assert code == 1 and not out and expected in stderr
        outputs.append(stderr)
    assert all(error == outputs[0] for error in outputs)


async def test_device_node_mismatch_and_refusals():
    def application(_, body):
        request = bridge.DeviceCommand.FromString(body)
        if request.HasField("factory_reset"):
            return pb.ACK_STATUS_NOT_SUPPORTED, bridge.DeviceReply(error=0x103).SerializeToString()
        if request.HasField("media_status"):
            return pb.ACK_STATUS_FAILED, bridge.DeviceReply(error=261).SerializeToString()
        return pb.ACK_STATUS_OK, b""

    async with open_udp_group(application=application) as group:
        node = group.leader
        args = (HOST,)
        port = ("--port", str(node.endpoint.control_port))
        for entry in invocations("uma-device-control"):
            before = len(node.commands)
            assert await run(entry, *args, "wifi-clear", *port, "--node-id", "0") == (
                1,
                "",
                "device command: wrong_node (error 0)\n",
            )
            assert len(node.commands) == before
            assert await run(entry, *args, "factory-reset", *port) == (
                1,
                "",
                "device command: not_supported (error 259)\n",
            )
            assert await run(entry, *args, "media-status", *port, "--id", TRACK) == (
                1,
                "",
                f"device command: not_found (error 261, operation {TRACK})\n",
            )
            assert await run(entry, *args, "check-for-updates", *port) == (
                1,
                "",
                "device command: invalid_update_check_reply (error 0)\n",
            )


async def test_device_generates_operation_id_and_preserves_absent_announcement_gain():
    submitted = []

    def application(_, body):
        request = bridge.DeviceCommand.FromString(body)
        assert request.HasField("play_announcement")
        assert request.play_announcement.url == URL
        assert not request.play_announcement.HasField("gain")
        submitted.append(request.play_announcement.id)
        reply = bridge.DeviceReply(media_status=bridge.MediaStatus(state="accepted"))
        return pb.ACK_STATUS_OK, reply.SerializeToString()

    async with open_udp_group(application=application) as group:
        port = str(group.leader.endpoint.control_port)
        for entry in invocations("uma-device-control"):
            code, stdout, stderr = await run(
                entry, HOST, "play-announcement", "--port", port, "--url", URL
            )
            assert code == 0 and not stderr
            operation = json.loads(stdout)["id"]
            assert operation == submitted[-1]
            assert len(operation) == 32 and int(operation, 16) > 0
        assert len(submitted) == len(set(submitted))


@pytest.mark.parametrize("use_json", [False, True], ids=["table", "jsonl"])
async def test_monitor_streams_samples_from_native_fixture(use_json):
    fixture = os.environ.get("CONDUCTOR_CONTROL_FIXTURE")
    assert fixture, "set CONDUCTOR_CONTROL_FIXTURE to the pinned native executable"
    views = []
    for entry in invocations("uma-conductor-monitor"):
        native = await asyncio.create_subprocess_exec(
            fixture, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE
        )
        try:
            listener = (await asyncio.wait_for(native.stdout.readline(), 3)).decode()
            assert listener.startswith("port ")
            flags = ("--json",) if use_json else ()
            async with child(entry, HOST, "--port", listener.split()[1], *flags) as process:
                if use_json:
                    parsed = []
                    for _ in range(2):
                        line = await asyncio.wait_for(process.stdout.readline(), 5)
                        sample = json.loads(line)
                        assert sample["cores"] == [0.25, 0.75]
                        assert sample["memory"]["internal"]["total"] == 400_000
                        assert sample["tasks"][1]["stack_free"] == 900
                        assert sample["total_tasks"] == 30
                        parsed.append(sample)
                    assert parsed[1]["sequence"] > parsed[0]["sequence"]
                    views.append(parsed)
                else:
                    table = (await asyncio.wait_for(process.stdout.readuntil(b"\n\n"), 5)).decode()
                    assert (
                        "over 1000 ms  core 0  25.0%  core 1  75.0%  sampling took 120 us" in table
                    )
                    assert "341.8 of    390.6 KiB used" in table
                    assert "75.00%    900 ext" in table
                    assert "(28 more tasks not in the packet)" in table
                    views.append(table)
                process.send_signal(signal.SIGINT)
                status, _, stderr = await result(process)
                assert status == 0 and not stderr
        finally:
            native.stdin.close()
            await asyncio.wait_for(native.wait(), 5)
            assert native.returncode == 0
    assert all(view == views[0] for view in views)


@pytest.mark.parametrize("granted", [False, True], ids=["refused", "no-sample"])
async def test_monitor_reports_conditions_and_still_accepts_interrupt(granted):
    async with open_udp_group() as group:
        node = group.leader
        node.core_topics = pb.TOPIC_MONITOR if granted else conductor.STATE_TOPICS

        async def inspect(entry):
            async with child(
                entry, HOST, "--port", str(node.endpoint.control_port), "--json"
            ) as process:
                notice = await asyncio.wait_for(process.stderr.readline(), 7)
                reason = b"no sample" if granted else b"the node has no resource monitor"
                assert notice == b"127.0.0.1: " + reason + b"\n"
                assert process.returncode is None
                process.send_signal(signal.SIGINT)
                assert await result(process) == (0, "", "")

        await asyncio.gather(*(inspect(entry) for entry in invocations("uma-conductor-monitor")))


def trace_body(node_id, sample, *, raw=None, fill=None):
    state = bridge.DeviceState()
    state.audio_trace.node_id = node_id
    state.audio_trace.sample_us = sample
    state.audio_trace.clock_offset_ns = -100
    state.audio_trace.buffers.ingress_frames = 80
    if raw is not None:
        state.audio_trace.raw_clock_offset_ns = raw
    if fill is not None:
        state.audio_trace.stm32.fill_frames = fill
    return state.SerializeToString()


def trace_rows(stdout):
    rows = [json.loads(line) for line in stdout.splitlines()]
    for row in rows:
        assert row.pop("host_time_ns") > 0
        trace = row["audio_trace"]
        assert trace["clock_offset_ns"] == "-100" and trace["buffers"]["ingress_frames"] == 80
    return sorted(rows, key=lambda row: row["address"])


async def test_trace_udp_two_speakers_deduplication_and_missing_address():
    prefix = f"127.{1 + secrets.randbelow(250)}.{secrets.randbelow(256)}"
    addresses = [f"{prefix}.{number}" for number in (1, 2, 3)]
    group = UdpGroup(2, None)
    transports = []
    all_views = []
    try:
        for node, address in zip(group.nodes, addresses):
            node.core_topics = conductor.TOPICS["device"]
            transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: node, local_addr=(address, conductor.DEFAULT_PORT)
            )
            transports.append(transport)
        for entry in invocations("uma-audio-trace"):
            for missing in [False, True]:
                args = addresses if missing else [*addresses[:2], addresses[0]]
                async with child(entry, *args, "--duration", "0.8") as process:
                    async with asyncio.timeout(2):
                        while not all(node._sessions for node in group.nodes):
                            await asyncio.sleep(0.005)
                    for index, node in enumerate(group.nodes):
                        node_id = node.node_id
                        parts = (
                            [
                                (1, 0, b"\xff"),
                                (1, 1, trace_body(node_id, 100)),
                                (
                                    2,
                                    0,
                                    bridge.DeviceState(
                                        sink=bridge.Sink(submitted=22)
                                    ).SerializeToString(),
                                ),
                                (3, 1, trace_body(node_id, 300, raw=-112, fill=17)),
                                (1, 1, trace_body(node_id, 100)),
                            ]
                            if index == 0
                            else [(1, 1, trace_body(node_id, 100, raw=0, fill=0))]
                        )
                        for seq, part, body in parts:
                            for address, (_, topics) in tuple(node._sessions.items()):
                                assert topics == pb.TOPIC_DEVICE
                                node._send(
                                    conductor.DEVICE,
                                    pb.Device(
                                        sequence=seq,
                                        part=part,
                                        parts=2,
                                        schema="bridge.DeviceState",
                                        body=body,
                                    ),
                                    address,
                                )
                    code, stdout, stderr = await result(process)
                    expected_error = (
                        f"No audio_trace received from {addresses[2]}\n" if missing else ""
                    )
                    assert (code, stderr) == (int(missing), expected_error)
                rows = trace_rows(stdout)
                first, second, third = [row["audio_trace"] for row in rows]
                assert [row["address"] for row in rows] == [
                    addresses[0],
                    addresses[0],
                    addresses[1],
                ]
                assert [trace["sample_us"] for trace in (first, second, third)] == [
                    "100",
                    "300",
                    "100",
                ]
                assert "sink" not in rows[1] and "stm32" not in first
                assert "raw_clock_offset_ns" not in first
                assert (
                    second["raw_clock_offset_ns"] == "-112" and third["raw_clock_offset_ns"] == "0"
                )
                assert second["stm32"]["fill_frames"] == 17 and third["stm32"]["fill_frames"] == 0
                all_views.append(rows)
                for node in group.nodes:
                    node._sessions.clear()
    finally:
        for transport in transports:
            transport.close()
    assert all(view == all_views[0] for view in all_views)


@pytest.fixture
def debug_http(tmp_path):
    # The tools' default HTTP port is 80. Redirect only this loopback fixture's
    # connection in the child interpreter so the test runs as a regular user.
    shim = tmp_path / "sitecustomize.py"
    shim.write_text(
        "from http.client import HTTPConnection\n"
        "from os import environ\n"
        "original = HTTPConnection.__init__\n"
        "def redirected(self, host, port=None, *args, **kwargs):\n"
        "    if host in ('127.0.0.1', '127.0.0.1:80') and port in (None, 80):\n"
        "        return original(self, '127.0.0.1', int(environ['UMA_TEST_HTTP_PORT']), *args, **kwargs)\n"
        "    return original(self, host, port, *args, **kwargs)\n"
        "HTTPConnection.__init__ = redirected\n"
    )
    requests = []
    replies = []

    class Speaker(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            requests.append((self.path, self.client_address))
            status, body = replies.pop(0) if replies else (503, b"")
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer((HOST, 0), Speaker) as server:
        serving = Thread(target=server.serve_forever, daemon=True, args=(0.01,))
        serving.start()
        try:
            yield (
                {"PYTHONPATH": str(tmp_path), "UMA_TEST_HTTP_PORT": str(server.server_port)},
                requests,
                replies,
            )
        finally:
            server.shutdown()
            serving.join()


async def test_trace_http_is_persistent_and_recovers_from_bad_response(debug_http):
    env, requests, replies = debug_http
    outputs = []
    for entry in invocations("uma-audio-trace"):
        requests.clear()
        node_id = 2**63 + 1
        sample = trace_body(node_id, 100, raw=0)
        later = trace_body(node_id, 2**38, raw=-112, fill=17)
        replies[:] = [(200, b""), (200, sample), (200, sample), (200, later)] + [(200, later)] * 10
        code, stdout, stderr = await run(
            entry, HOST, "--interval-ms", "100", "--duration", "0.8", overrides=env
        )
        assert (code, stderr) == (0, "127.0.0.1: firmware returned no audio_trace\n")
        assert len(requests) >= 4 and all(
            path == "/api/system/state?part=audio" for path, _ in requests
        )
        assert requests[0][1] != requests[1][1] == requests[2][1] == requests[3][1]
        rows = trace_rows(stdout)
        assert [row["audio_trace"]["sample_us"] for row in rows] == ["100", str(2**38)]
        assert all(row["audio_trace"]["node_id"] == str(node_id) for row in rows)
        outputs.append(rows)
    assert all(rows == outputs[0] for rows in outputs)


async def test_bridge_state_explicit_default_and_bad_responses(debug_http):
    env, requests, replies = debug_http
    state = bridge.DeviceState(
        firmware=bridge.Firmware(version="Küche", target="esp32"),
        memory=bridge.Memory(free_heap=42),
    )
    state.clock.now_ns = 2**63 + 5
    views = []
    for entry in invocations("uma-bridge-state"):
        requests.clear()
        replies[:] = [(200, state.SerializeToString())] * 2 + [(200, b"\xff"), (403, b"")]
        explicit = await run(entry, HOST, overrides={**env, "HIL_BRIDGE": "ignored.invalid"})
        default = await run(entry, overrides={**env, "HIL_BRIDGE": HOST})
        assert explicit == default
        code, stdout, stderr = explicit
        assert code == 0 and not stderr
        assert '"firmware": "Küche"' in stdout and stdout.endswith("\n")
        decoded = json.loads(stdout)
        views.append(decoded)
        assert decoded["target"] == "esp32" and decoded["free_heap"] == 42
        assert decoded["clock"]["now_ns"] == str(2**63 + 5)
        code, stdout, stderr = await run(entry, HOST, overrides=env)
        assert (
            code == 1
            and not stdout
            and stderr.startswith("bridge_state: the state does not decode")
        )
        assert await run(entry, HOST, overrides=env) == (
            1,
            "",
            "bridge_state: HTTP Error 403: Forbidden\n",
        )
        assert await run(entry, overrides=env) == (
            1,
            "",
            "set HIL_BRIDGE to the bridge's address\n",
        )
        assert [path for path, _ in requests] == ["/api/system/state"] * 4
    assert all(view == views[0] for view in views)


async def test_native_speaker_commands_preserve_revision_and_argument_presence():
    revision = 2**64 - 17
    seen = []

    def application(_, body):
        command = bridge.DeviceCommand.FromString(body)
        seen.append(command)
        if command.HasField("speaker_info"):
            reply = bridge.DeviceReply(
                speaker_info={
                    "manufacturer": "Uma",
                    "model": "Test",
                    "catalog_revision": revision,
                }
            )
        elif command.HasField("feature_page"):
            reply = bridge.DeviceReply(
                feature_page={
                    "catalog_revision": revision,
                    "features": [
                        {"id": 7, "key": "panel_heater", "kind": "SELECT", "choices": ["off"]}
                    ],
                }
            )
        elif command.HasField("player_state"):
            reply = bridge.DeviceReply(player_state={"playback": "IDLE"})
        else:
            reply = bridge.DeviceReply(speaker_result=bridge.SPEAKER_ACCEPTED)
        return pb.ACK_STATUS_OK, reply.SerializeToString()

    async with open_udp_group(application=application) as group:
        node = group.follower
        entry = next(invocations("uma-device-control"))

        async def invoke(action, *args):
            code, out, err = await run(
                entry,
                HOST,
                action,
                "--port",
                str(node.endpoint.control_port),
                "--node-id",
                f"{node.node_id:x}",
                *args,
            )
            assert code == 0 and not err
            return json.loads(out)

        info = (await invoke("speaker-info"))["speaker_info"]
        assert info["catalog_revision"] == str(revision)
        page = (
            await invoke(
                "feature-page", "--catalog-revision", info["catalog_revision"], "--cursor", "0"
            )
        )["feature_page"]
        assert page["catalog_revision"] == str(revision)
        assert seen[-1].feature_page.catalog_revision == revision
        assert (
            await invoke(
                "set-feature",
                "--catalog-revision",
                page["catalog_revision"],
                "--feature-id",
                "7",
                "--choice",
                "0",
            )
        )["speaker_result"] == "accepted"
        assert seen[-1].set_feature == bridge.FeatureWrite(
            catalog_revision=revision, id=7, choice=0
        )
        assert (await invoke("player-state"))["player_state"]["muted"] is False
        await invoke("player-command", "--player-action", "set_muted", "--no-muted")
        assert seen[-1].player_command == bridge.PlayerCommand(action="SET_MUTED", muted=False)
        await invoke("player-command", "--player-action", "set_volume", "--volume", "0")
        assert seen[-1].player_command == bridge.PlayerCommand(action="SET_VOLUME", volume=0)
        assert not group.leader.commands
