"""Check the installed bridge-state command against the pinned firmware fixture."""

import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import py_uma
from py_uma.bench_diagnostics import decode_state
from validation.device_state_fixture import FIXTURES, differences

FIRMWARE_REVISION = "3d26eaeaecad7ae9a33a1241ec08d3eff3357b45"
ADDRESS = "127.0.0.1"
STATE_URL = f"http://{ADDRESS}:80/api/system/state"


def test_installed_bridge_state_prints_the_full_pinned_fixture(tmp_path: Path) -> None:
    assert py_uma.__file__ and Path(py_uma.__file__).resolve().is_relative_to(sys.prefix), (
        "Install the py-uma wheel in the test environment and run pytest with -o pythonpath="
    )
    executable = Path(sys.executable).parent / "uma-bridge-state"
    assert executable.is_file(), "Install the console wheel in the test environment"
    commands: list[list[str | Path]] = [[executable, ADDRESS]]

    golden_json = (FIXTURES / "full.json").read_bytes()
    golden_protobuf = (FIXTURES / "full.pb").read_bytes()
    if legacy := os.environ.get("UMA_LEGACY_FIRMWARE"):
        checkout = Path(legacy).resolve()
        revision = subprocess.check_output(["git", "-C", checkout, "rev-parse", "HEAD"], text=True)
        assert revision.strip() == FIRMWARE_REVISION
        fixtures = checkout / "tools/hil/tests/fixtures/device-state"
        assert (fixtures / "full.json").read_bytes() == golden_json
        assert (fixtures / "full.pb").read_bytes() == golden_protobuf
        commands.append([sys.executable, checkout / "tools/hil/bridge_state.py", ADDRESS])

    requests: list[str] = []

    class FixtureProxy(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            if self.path != STATE_URL:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(golden_protobuf)))
            self.end_headers()
            self.wfile.write(golden_protobuf)

    env = {
        name: value for name, value in os.environ.items()
        if name not in {"PYTHONPATH", "PYTHONHOME", "HIL_VOLUME_CAP"}
        and not name.lower().endswith("_proxy")
    }
    outputs = []
    with HTTPServer((ADDRESS, 0), FixtureProxy) as proxy:
        # The CLI uses port 80. A loopback proxy keeps the fixture on an unprivileged port.
        env["http_proxy"] = f"http://{ADDRESS}:{proxy.server_port}"
        serving = Thread(target=proxy.serve_forever, args=(0.01,))
        serving.start()
        try:
            for command in commands:
                result = subprocess.run(
                    command, cwd=tmp_path, env=env, capture_output=True, timeout=10
                )
                assert result.returncode == 0 and not result.stderr, result.stderr.decode()
                actual = json.loads(result.stdout)
                assert actual == decode_state(golden_protobuf)
                assert differences(actual, json.loads(golden_json)) == []
                outputs.append(result.stdout)
        finally:
            proxy.shutdown()
            serving.join()

    assert requests == [STATE_URL] * len(commands)
    assert len(set(outputs)) == 1
