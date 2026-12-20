"""Run the pinned host, consumer and guarded physical release phases."""

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from collections.abc import Iterable
from email.parser import BytesParser
from pathlib import Path
from xml.etree import ElementTree

from validation.network_isolation import require_isolated_network

ROOT = Path(__file__).resolve().parents[1]
with (ROOT / "src/py_uma/_generated/source-pins.toml").open("rb") as pins:
    SOURCE_PINS = tomllib.load(pins)
CONDUCTOR = SOURCE_PINS["conductor"]["revision"]
FIRMWARE = SOURCE_PINS["bridge"]["revision"]
NANOPB = SOURCE_PINS["nanopb_revision"]
with (ROOT / "pyproject.toml").open("rb") as project:
    SOURCE_VERSION = tomllib.load(project)["project"]["version"]
SOURCE_CORE = f"py_uma-{SOURCE_VERSION}"
SOURCE_CONSOLE = f"uma_console-{SOURCE_VERSION}"

# Published assets belong to release and consumer qualification only.
CORE_VERSION = "0.1.0rc2"
CORE = f"py_uma-{CORE_VERSION}"
CONSOLE = "uma_console-0.1.0rc3"
ASSETS = {
    f"{CORE}-py3-none-any.whl": (804628943,
        "50a4f9a9d79eb3770341cc64f078f4615eefc1a818375e26beda3adf796ab2a0"),
    f"{CORE}.tar.gz": (804628941,
        "4cbbdeece612a2b7516982755806caa68a0cc1ea874eeeaeb7e2c1465b1738b7"),
    f"{CORE}-interop.tar.gz": (804628944,
        "285ef72d3578ad41f5aae2176dc87e9d5477671e58b529c0753e4881d25018a8"),
    f"{CONSOLE}-py3-none-any.whl": (804639856,
        "545a914ac46ba9b96bd4f2fee6db486bfb01bef48697e8176c05c3c2d5f449ae"),
    f"{CONSOLE}.tar.gz": (804639857,
        "4fa62f4ef71160e177d288e3153acb9d8b72c0ff2d7e283b0ce0b24236f65c52"),
}
CONSOLE_PROJECT = ROOT / "tools" / "uma_console"
BRIDGE = Path("ESP/esp32-comms-bridge")
BENCH_CASES = {
    "test_postmix_requires_music_in_both_and_clip_only_in_follower",
    "test_confirmed_original_acceptor_may_report_missing_over_udp",
    "test_ambiguous_stop_requires_terminal_readback",
    "test_resume_child_cannot_succeed_when_process_lost",
    "test_bench_missing_prerequisite_stops_before_any_device",
    "test_amplifier_command_alone_does_not_prove_gain_was_applied",
    "test_late_response_cannot_claim_restoration",
    "test_guard_latches_excursion_even_if_pullback_is_rejected",
    "test_readiness_waits_for_address_part_and_then_accepts",
    "test_cleanup_still_restores_both_after_operation_failure",
    "test_cleanup_restores_prejoin_and_late_guard_pullbacks",
}
MOVED_HIL = {
    "test_audio_trace.py": (
        "test_debug_http_reuses_connection_and_recovers_from_old_firmware",
        "test_raw_clock_offset_presence_and_units",
    ),
    "test_node_values.py": (
        "test_a_node_subscription_reads_the_latest_state_and_when_fresh_the_next_debug",
        "test_the_node_values_come_from_state_and_debug_under_the_names_readers_take",
    ),
    "test_state_decode.py": (
        "test_a_body_that_does_not_decode_is_a_value_error",
        "test_an_empty_state_has_the_populated_states_fields_at_their_defaults",
        "test_the_command_prints_the_state_the_suite_reads",
        "test_the_comparison_sees_a_wrong_type_a_lost_key_and_a_key_out_of_place",
        "test_the_state_reads_as_the_bridges_json_did",
        "test_the_state_reads_ethernet_fields_from_the_wire",
    ),
}
RETURNED_HIL = {
    "test_bench_helpers.py": (
        *MOVED_HIL["test_node_values.py"],
        "test_watch_requires_debug_at_the_requested_endpoint",
        "test_missing_endpoint_and_freshness_cutoff",
        "test_a_refusal_needs_a_full_reply_and_no_admission[full-False-True]",
        "test_a_refusal_needs_a_full_reply_and_no_admission[cookie_required-False-False]",
        "test_a_refusal_needs_a_full_reply_and_no_admission[accepted-True-False]",
        "test_a_refusal_needs_a_full_reply_and_no_admission[full-True-False]",
        "test_join_readback_requires_subscription_lock_and_the_right_leader",
    ),
    "test_bench_media.py": (
        "test_fixtures_keep_stereo_pcm_and_make_a_quieter_mono_clip",
        "test_finite_flac_preserves_whole_blocks_and_live_flags",
        "test_operation_wait_stops_at_a_terminal_outcome_and_reports_last_value",
    ),
}
RETURNED_HIL_IDS = {f"tests/{path}::{name}" for path, names in RETURNED_HIL.items() for name in names}
MOVED_DEVICE = (
    "test_imports_without_the_bench_package",
    "test_actions_have_explicit_presence_including_false",
    "test_set_name_preserves_utf8_and_checks_the_byte_limit",
    "test_command_uses_udp_and_decodes_the_private_reply",
    "test_wrong_node_is_refused_before_any_mutation",
    "test_subscription_timeout_sends_no_command",
    "test_failed_operation_surfaces_the_device_error",
    "test_factory_reset_reports_whether_it_was_recorded",
    "test_log_and_update_check_requests_validate_inputs",
    "test_media_actions_encode_signed_urls_and_preserve_optional_gain",
    "test_media_reply_keeps_frame_count_and_reasons_for_refusal",
    "test_check_returns_validated_status_and_surfaces_error",
)


def require(condition: object, reason: str) -> None:
    if not condition:
        raise RuntimeError(reason)


def sha256(path: Path) -> str:
    with path.open("rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()


def git(path: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", path, *args], text=True, timeout=30).strip()


def checkout(path: Path, revision: str) -> None:
    require(git(path, "rev-parse", "HEAD") == revision, f"{path}: checkout {revision}")
    require(not git(path, "status", "--porcelain", "--untracked-files=no"),
            f"{path}: start with a clean tracked checkout")


def path_env(name: str, default: str | Path | None = None) -> Path:
    value = os.environ.get(name) or default
    if value is None:
        raise RuntimeError(f"set {name}")
    return Path(value).expanduser().absolute()


class Gate:
    def __init__(self, report: Path, *, published: bool = True):
        self.published = published
        self.report = report.resolve()
        self.report.mkdir(parents=True, exist_ok=False)
        self.work = self.report / "outside"
        self.work.mkdir()
        self.assets = path_env("ARTIFACT_DIR", ROOT / "dist")
        self.conductor = path_env("CONDUCTOR_SOURCE", ROOT.parent / "conductor")
        self.firmware = path_env("FIRMWARE_SOURCE", ROOT.parent / "firmware")
        self.bridge_generator = "tools/generate_proto.py"
        self.bridge_generator_test = "tests/test_generate_proto.py"
        self.protoc = path_env("PROTOC", shutil.which("protoc"))
        self.nanopb = path_env("NANOPB_SOURCE")
        self.jobs = os.environ.get("VALIDATION_JOBS", "4")
        require(self.jobs.isdecimal() and int(self.jobs) > 0, "VALIDATION_JOBS must be positive")
        self.cmake = shlex.split(os.environ.get("VALIDATION_CMAKE_ARGS", ""))
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("PYTHON", "PIP_", "PYTEST_"))
                    and key not in {"SOURCE_DATE_EPOCH", "CMAKE_ARGS", "MAKEFLAGS", "MFLAGS"}}
        self.env.update(PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1",
                        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
        if published:
            self.env["PY_UMA_WHEEL_DIR"] = str(self.assets)
        if wheelhouse := os.environ.get("WHEELHOUSE"):
            locations = [Path(path).resolve() for path in shlex.split(wheelhouse)]
            require(all(location.is_dir() for location in locations), "WHEELHOUSE directory missing")
            self.env.update(PIP_NO_INDEX="1", PIP_FIND_LINKS=shlex.join(map(str, locations)))
        self.record(core_revision=git(ROOT, "rev-parse", "HEAD"),
                    core_tracked_diff=bool(git(ROOT, "status", "--porcelain", "--untracked-files=no")))

    def record(self, **data: object) -> None:
        with (self.report / "results.jsonl").open("a") as stream:
            print(json.dumps(data), file=stream)

    def run(self, label: str, command: Iterable[str | Path], *, cwd: Path | None = None,
            env: dict[str, str] | None = None, timeout: int = 480) -> str:
        log = self.report / f"{label}.log"
        print(f"{label}", flush=True)
        argv = list(map(str, command))
        self.record(command=argv, cwd=str(cwd or self.work), log=log.name)
        with log.open("w") as output:
            result = subprocess.run(argv, cwd=cwd or self.work, env={**self.env, **(env or {})},
                                    stdout=output, stderr=subprocess.STDOUT, timeout=timeout)
        contents = log.read_text(errors="replace")
        if result.returncode:
            print("\n".join(contents.splitlines()[-35:]), file=sys.stderr)
            raise RuntimeError(f"{label} exited {result.returncode}; see {log}")
        return contents

    def verify_inputs(self) -> None:
        checkout(self.conductor, CONDUCTOR)
        checkout(self.firmware / "ESP/conductor", CONDUCTOR)
        checkout(self.nanopb, NANOPB)
        checkout(self.firmware, FIRMWARE)
        self.record(conductor_revision=CONDUCTOR, firmware_revision=FIRMWARE, nanopb=NANOPB)
        self.run("protoc", [self.protoc, "--version"])
        if not self.published:
            return
        for name, (asset, digest) in ASSETS.items():
            path = self.assets / name
            require(path.is_file(), f"missing published asset {asset} at {path}")
            require(sha256(path) == digest, f"published asset {asset} at {path} has wrong SHA-256")
            self.record(asset=asset, archive=name, sha256=digest)

    def python(self, series: str, requested: str) -> Path:
        name = os.environ.get(f"PYTHON{series}", f"python{requested.rsplit('.', 1)[0]}")
        selected = shutil.which(name)
        require(selected, f"install Python {requested} and set PYTHON{series}")
        assert selected is not None
        python = Path(selected).absolute()
        version = self.run(f"python-{series}", [python, "-I", "--version"]).strip()
        require(version == f"Python {requested}", f"{python}: expected {requested}, got {version}")
        return python

    def venv(self, python: Path, label: str, *requirements: str | Path) -> Path:
        folder = self.report / label
        self.run(f"{label}-venv", [python, "-I", "-m", "venv", folder])
        installed = folder / "bin" / "python"
        self.run(f"{label}-install", [installed, "-I", "-m", "pip", "install",
                                    "--only-binary=:all:", *requirements])
        self.run(f"{label}-metadata", [installed, "-I", "-m", "pip", "list", "--format=json"])
        return installed

    def pytest(self, python: Path, label: str, targets: list[Path | str], expected: int,
               *, config: Path = ROOT / "pyproject.toml", fixture: Path | None = None,
               path: tuple[Path, ...] = (), console: bool = False) -> None:
        xml = self.report / f"{label}.xml"
        modules = ("py_uma", "uma_console") if console else ("py_uma",)
        self.run(f"{label}-locations", [python, "-I", "-c",
                 "import importlib, pathlib, sys; "
                 "assert all(pathlib.Path(importlib.import_module(m).__file__).resolve()"
                 ".is_relative_to(pathlib.Path(sys.prefix).resolve()) for m in sys.argv[1:]); "
                 "print(sys.prefix, sys.argv[1:])", *modules])
        env = {"PATH": os.pathsep.join((str(python.parent), self.env["PATH"]))}
        if fixture is not None:
            env.update(CONDUCTOR_CONTROL_FIXTURE=str(fixture),
                       CONDUCTOR_CONTROL_FIXTURE_REQUIRED="1")
        output = self.run(label, [python, "-m", "pytest", "-p", "pytest_asyncio.plugin", "-c",
                         config, "-o", f"pythonpath={shlex.join(map(str, path))}",
                         "--junitxml", xml, "-q", *targets], env=env)
        tree = ElementTree.parse(xml)
        cases = tree.findall(".//testcase")
        require(len(cases) == expected and all(len(case) == 0 for case in cases),
                f"{label}: expected {expected} executed, successful cases; see {xml}")
        require(not re.search(r"\b(?:skipped|xfailed|xpassed)\b", output.splitlines()[-1]),
                f"{label}: a required case did not pass")
        if label.startswith("core-"):
            require("2 subtests passed" in output.splitlines()[-1],
                    f"{label}: both required subtests must pass")
        if fixture is not None and "interop" in label:
            count = sum(case.get("classname", "").endswith(".Interop") for case in cases)
            require(count == 8, f"{label}: expected all eight native tests; found {count}")
        self.record(suite=label, passed=len(cases))

    def package(self, python: Path, series: str, project: Path, dist: str) -> tuple[Path, Path]:
        output = self.report / f"{series}-{dist}-direct"
        self.run(f"{series}-{dist}-build", [python, "-I", "-m", "build",
                 "--wheel", "--sdist", "--no-isolation", "--outdir", output, project])
        files = [output / f"{dist}{suffix}" for suffix in ("-py3-none-any.whl", ".tar.gz")]
        require(set(output.iterdir()) == set(files), f"unexpected output in {output}")
        wheel, sdist = files
        for path in files:
            digest = sha256(path)
            if self.published:
                require(path.name in ASSETS and digest == ASSETS[path.name][1],
                        f"{path} differs from published artifact")
            self.record(built=path.name, sha256=digest)
        unpacked = self.report / f"{series}-{dist}-unpacked"
        with tarfile.open(sdist) as archive:
            require(all(member.name.startswith(f"{dist}/") or member.name == dist
                        for member in archive.getmembers()), f"unexpected sdist root in {sdist}")
            archive.extractall(unpacked, filter="data")
        rebuilt = self.report / f"{series}-{dist}-rebuilt"
        self.run(f"{series}-{dist}-rebuild", [python, "-I", "-m", "build", "--wheel",
                 "--no-isolation", "--outdir", rebuilt, unpacked / dist],
                 env={"PIP_NO_INDEX": "1"})
        require(sha256(rebuilt / wheel.name) == sha256(wheel),
                f"wheel rebuilt from {sdist} differs from the direct build")
        return wheel, sdist

    def schemas(self, python: Path) -> None:
        self.run("python-schema-freshness", [python, "-I", ROOT / "validation/check_python_bindings.py",
                 "--protoc", self.protoc, "--conductor", self.conductor, "--firmware", self.firmware])
        self.run("conductor-c-manifest", [python, "-I",
                 self.conductor / "tools/proto/generate.py", "--check"])
        self.run("bridge-c-manifest", [python, "-I",
                 self.firmware / BRIDGE / self.bridge_generator, "--check"])

    def host(self, interpreters: dict[str, Path]) -> Path:
        native = self.report / "pinned-native"
        self.run("pinned-native-config", ["cmake", "-S", self.conductor, "-B", native,
                 "-DCMAKE_BUILD_TYPE=Debug", "-DCONDUCTOR_BUILD_TESTS=ON",
                 "-DCONDUCTOR_BUILD_EXAMPLES=OFF", "-DCONDUCTOR_SANITIZE=OFF", *self.cmake])
        self.run("pinned-native-build", ["cmake", "--build", native, "--target",
                 "conductor_control_fixture", "--parallel", self.jobs], timeout=900)
        fixture = native / "tests/conductor_control_fixture"
        require(fixture.is_file() and os.access(fixture, os.X_OK), "missing built native fixture")
        self.record(host_fixture=str(fixture), fixture_sha256=sha256(fixture))
        self.schemas(interpreters["312"])

        test_paths = (ROOT, ROOT / "tests")
        provider = ROOT / "validation/check_core_install.py"
        for series, python in interpreters.items():
            build = self.venv(python, f"build-{series}", "-r", ROOT / "requirements-dev.txt")
            core_wheel, sdist = self.package(build, series, ROOT, SOURCE_CORE)
            console_wheel, c_sdist = self.package(build, series, CONSOLE_PROJECT, SOURCE_CONSOLE)
            inspect_console_archive(console_wheel, c_sdist)
            test = self.venv(python, f"tools-{series}", "-r", ROOT / "requirements-dev.txt", core_wheel)
            self.run(f"ruff-{series}", [test, "-I", "-m", "ruff", "check", "--no-cache", "."], cwd=ROOT)
            self.run(f"mypy-{series}", [test, "-I", "-m", "mypy", "--cache-dir",
                     self.report / f"mypy-{series}"], cwd=ROOT)
            self.pytest(test, f"core-{series}", [ROOT / "tests"], 247, fixture=fixture,
                        path=test_paths)
            self.pytest(test, f"native-interop-{series}", [ROOT / "tests/test_conductor_control.py"],
                        35, fixture=fixture, path=test_paths)

            runtime = self.venv(python, f"runtime-{series}", core_wheel, "ifaddr==0.2.0",
                                "protobuf==7.36.2", "zeroconf==0.151.5")
            self.run(f"core-install-{series}", [runtime, "-I", provider, core_wheel, sdist],
                     env={"PATH": str(runtime.parent)})
            self.run(f"provider-{series}", [test, "-m", "validation.installed_provider",
                     runtime, self.work], cwd=ROOT, env={"PYTHONPATH": str(ROOT / "tests")})

            minimum = self.venv(python, f"min-protobuf-{series}", "-r",
                                self.minimum_requirements(), core_wheel)
            self.run(f"min-runtime-version-{series}", [minimum, "-I", "-c",
                     "import google.protobuf; assert google.protobuf.__version__ == '6.33.5'"])
            self.pytest(minimum, f"min-interop-{series}", [ROOT / "tests/test_conductor_control.py"],
                        35, fixture=fixture, path=test_paths)

            console = self.venv(python, f"console-{series}", "-r",
                                CONSOLE_PROJECT / "requirements-dev.txt", core_wheel, console_wheel)
            self.run(f"console-ruff-{series}", [console, "-I", "-m", "ruff", "check", "--no-cache", "."],
                     cwd=CONSOLE_PROJECT)
            self.run(f"console-mypy-{series}", [console, "-I", "-m", "mypy", "--cache-dir",
                     self.report / f"console-mypy-{series}"], cwd=CONSOLE_PROJECT)
            self.pytest(console, f"console-pilot-cli-{series}", [CONSOLE_PROJECT / "tests"],
                        46, config=CONSOLE_PROJECT / "pyproject.toml", fixture=fixture,
                        path=test_paths, console=True)
            self.pytest(console, f"installed-device-client-{series}",
                        [ROOT / "tests/test_device_control_client.py"], 15)
            self.pytest(console, f"installed-golden-cli-{series}",
                        [ROOT / "validation/test_console_bridge_state.py",
                         ROOT / "tests/test_device_state.py"], 6, console=True)
            self.pytest(console, f"installed-trace-parity-{series}", [
                f"{CONSOLE_PROJECT}/tests/test_cli.py::test_trace_udp_two_speakers_deduplication_and_missing_address",
                f"{CONSOLE_PROJECT}/tests/test_cli.py::test_trace_http_is_persistent_and_recovers_from_bad_response",
            ], 2, path=test_paths, console=True)
        return self.report / "runtime-314/bin/python"

    def minimum_requirements(self) -> Path:
        path = self.report / "requirements-min-protobuf.txt"
        pins = (ROOT / "requirements-dev.txt").read_text()
        require(pins.count("protobuf==7.36.2\n") == 1, "update minimum protobuf proof for lock changes")
        path.write_text(pins.replace("protobuf==7.36.2\n", "protobuf==6.33.5\n"))
        return path


def inspect_console_archive(wheel: Path, sdist: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        metadata = BytesParser().parsebytes(archive.read(f"{SOURCE_CONSOLE}.dist-info/METADATA"))
        scripts = archive.read(f"{SOURCE_CONSOLE}.dist-info/entry_points.txt").decode()
    require(all(name.startswith(("uma_console/", f"{SOURCE_CONSOLE}.dist-info/")) for name in names),
            "console wheel contains an unexpected package or file")
    expected_dependencies = {f"py-uma=={SOURCE_VERSION}", "textual==8.2.8"}
    require(metadata["Name"] == "uma-console" and metadata["Version"] == SOURCE_VERSION
            and metadata["Requires-Python"] == ">=3.12"
            and set(metadata.get_all("Requires-Dist", [])) == expected_dependencies,
            "unexpected console metadata")
    actual = {line.strip() for line in scripts.splitlines() if "=" in line}
    expected = {f"uma-{command} = uma_console.{module}:main" for command, module in {
        "console": "app", "device-control": "device_control", "conductor-monitor": "conductor_monitor",
        "audio-trace": "audio_trace", "bridge-state": "bridge_state",
    }.items()}
    require(actual == expected, "console CLI entry points changed")
    with tarfile.open(sdist) as archive:
        files = {member.name.removeprefix(f"{SOURCE_CONSOLE}/")
                 for member in archive.getmembers() if member.isfile()}
    require({"README.md", "pyproject.toml", "FIRMWARE-LICENSE", "PKG-INFO",
             "requirements-dev.txt", "tests/test_app.py", "tests/test_cli.py"} <= files
            and all(name.startswith(("src/uma_console/", "tests/"))
                    or "/" not in name for name in files), "unexpected console sdist layout")


def names_digest(selection: set[str]) -> str:
    return hashlib.sha256("".join(f"{item}\n" for item in sorted(selection)).encode()).hexdigest()


def native_tests(gate: Gate, build: Path) -> None:
    conductor = build / "conductor"
    # A CTest listing rewrites LastTest.log. Capture the executed report first.
    log = (conductor / "Testing/Temporary/LastTest.log").read_text()
    (gate.report / "ctest-run.log").write_text(log)
    selection = json.loads(gate.run("ctest-selection", [
        "ctest", "--test-dir", conductor, "--show-only=json-v1"
    ]))["tests"]
    names = {case["name"] for case in selection}
    require(len(selection) == len(names) == 600 and names_digest(names) ==
            "92c88ccff4fd3a405d05e639e782bd2087d62e4d623f0fff1a8b60b8c74fe540",
            "Conductor CTest selection differs from A's 600 cases")
    native_fixture = build / "conductor/tests/conductor_control_fixture"
    require(native_fixture.is_file(), "integrated Conductor native endpoint missing")
    require(len(re.findall(r"^Test (?:Passed\.|Pass Reason:)$", log, re.M)) == 600
            and '"cli_unit_tests" time elapsed' in log and "Ran 35 tests" in log
            and "Passed 35 tests including 8 native, with zero skips." in log,
            "CTest did not execute all 600 cases and the published 35/8 interop suite")
    ingress_log = (build / "Testing/Temporary/LastTest.log").read_text()
    require(len(re.findall(r"^Test (?:Passed\.|Pass Reason:)$", ingress_log, re.M)) == 23,
            "expected 23 bridge ingress passes")
    gate.record(conductor_ctest=600, native_python=35, native_exchanges=8, bridge_ingress=23,
                ctest_names_sha256=names_digest(names), fixture_sha256=sha256(native_fixture))


def hil_collection(gate: Gate, python: Path, collected: str,
                   env: dict[str, str]) -> None:
    moved = {f"tests/{path}::{name}" for path, names in MOVED_HIL.items() for name in names}
    bench = {f"tests/test_provider_release.py::{name}" for name in BENCH_CASES}
    added = bench | RETURNED_HIL_IDS
    host = gate.run("hil-host-selection", [python, "-m", "pytest", "--collect-only", "-q",
                    "-m", "host"], cwd=gate.firmware / "tools/hil", env=env)
    for scope, output, count, retired, original, baseline in (
        ("host", host, 1501, "82969844f84a86c780efb3f7ca955d3b08ef488e553666abd4dc0ca216c93891",
         "74009b741609cca46ea2a5b986b441d614055dade99a3e31b805203daaa1413f",
         "1d97bdac33b6f3b53c52fad00bf4892b5d1f4fdd973f634532350f988178c2e3"),
        ("all", collected, 1768, "fd95b4ab6ec43fb36ca85d64086a255923f9e2640b6b1d19bbe2742d9fa71391",
         "e5e4718c5ac4f03aac8a18ff5375f7d2300ab672411e24fc89e3eaf55663992c",
         "bac1b8e3a4414e97f1f17e9382ce0d1a553180ef9519e0b27e3a625a9dff4a7f"),
    ):
        cases = output.split("\n")
        ids = [line for line in cases if line.startswith("tests/") and "::" in line]
        selected = set(ids)
        require(len(ids) == len(selected) == count + len(added) and added <= selected,
                f"HIL {scope} selection size or added test names differ")
        before_return = selected - RETURNED_HIL_IDS
        require(names_digest(before_return) == baseline,
                f"HIL {scope} selection differs from J after removing the returned cases")
        retained = before_return - bench
        require(not selected & moved and names_digest(retained) == retired
                and names_digest(retained | moved) == original,
                f"HIL {scope} cases do not match A with only the ten migrated cases removed")
        (gate.report / f"hil-{scope}-ids.txt").write_text("\n".join(sorted(selected)) + "\n")
        gate.record(hil_selection=scope, count=len(selected), sha256=names_digest(selected),
                    before_retirement_sha256=original, before_return_sha256=baseline,
                    retired=sorted(moved), added=sorted(added), returned=sorted(RETURNED_HIL_IDS))


def archives(gate: Gate, python: Path) -> None:
    """Regenerate in disposable copies of the clean tracked inputs."""
    root = gate.report / "schema-source"
    conductor_copy = root / "ESP/conductor"
    bridge_copy = root / BRIDGE
    # The bridge generator also emits a descriptor outside the bridge tree.
    descriptor = Path("tools/hil/hil/conductor_control.pb")
    (root / descriptor).parent.mkdir(parents=True, exist_ok=True)
    for original, copy, prefix in (
        (gate.conductor, conductor_copy, ""),
        (gate.firmware, root, str(BRIDGE)),
    ):
        copy.mkdir(parents=True, exist_ok=True)
        data = subprocess.check_output(["git", "-C", original, "archive", "--format=tar",
                                        "HEAD", *([prefix] if prefix else [])], timeout=60)
        tar = gate.report / f"schema-{copy.name}.tar"
        tar.write_bytes(data)
        with tarfile.open(tar) as archive:
            archive.extractall(copy, filter="data")
        tar.unlink()
    for label, before, after, tool, outputs in (
        ("conductor", gate.conductor, conductor_copy, "tools/proto/generate.py",
         ("src/generated", "third_party/nanopb")),
        ("bridge", gate.firmware / BRIDGE, bridge_copy, gate.bridge_generator,
         ("main/Diagnostics/generated",)),
    ):
        generator = after / tool
        gate.run(f"{label}-regen", [python, "-I", generator, "--protoc", gate.protoc,
                 "--nanopb", gate.nanopb])
        gate.run(f"{label}-regen-manifest", [python, "-I", generator, "--check"])
        for output in outputs:
            expected = {path.relative_to(before): sha256(path) for path in (before / output).rglob("*")
                        if path.is_file()}
            found = {path.relative_to(after): sha256(path) for path in (after / output).rglob("*")
                     if path.is_file()}
            require(expected and found == expected, f"{label} regenerated {output} differs")
            gate.record(regenerated=label, files={str(path): sha for path, sha in found.items()})
    digest = sha256(gate.firmware / descriptor)
    require((root / descriptor).is_file() and sha256(root / descriptor) == digest,
            f"bridge regenerated {descriptor} differs")
    gate.record(regenerated="bridge", files={str(descriptor): digest})


def retired_references(gate: Gate) -> None:
    retired_modules = (r"py_uma\.bench(_diagnostics|_helpers|_media)?\b|"
                       r"from py_uma import [[:alnum:]_, (]*\bbench(_diagnostics|_helpers|_media)?\b")
    retired_wheel = r"py[_-]uma[-=]+0\.1\.0rc1\b"
    for source, pattern, retired in (
        (gate.conductor, r"tools/cli/|import conductor_control\b|conductor_control_pb2\.py",
         ("tools/cli",)),
        (gate.firmware, r"tools/cli/|import conductor_control\b|tools/device_control\.py|"
                        r"tools/hil/(audio_trace|bridge_state)\.py|test_state_decode\.py|"
                        r"bridge_device_pb2\.py|test_device_control_client\.py",
         ("ESP/esp32-comms-bridge/tools/device_control.py",
          "ESP/esp32-comms-bridge/tools/bridge_device_pb2.py",
          "ESP/esp32-comms-bridge/tests/test_device_control_client.py",
          "tools/hil/audio_trace.py", "tools/hil/bridge_state.py", "tools/hil/tests/test_state_decode.py")),
    ):
        require(not git(source, "ls-files", "--", *retired), f"retired paths in {source}")
        # Existing migration tests name the old paths explicitly to reject their return.
        result = subprocess.run(["git", "-C", source, "grep", "-nI", "-E",
                                 f"{retired_modules}|{retired_wheel}|{pattern}", "--"],
                                capture_output=True, text=True, timeout=30)
        require(result.returncode in (0, 1), result.stderr)
        permitted = {"tools/proto/test_generate.py", str(BRIDGE / gate.bridge_generator_test)}
        active = [line for line in result.stdout.splitlines()
                  if line.partition(":")[0] not in permitted]
        require(not active, f"active retired paths/imports in {source}: {active}")
        (gate.report / f"retired-{source.name}.txt").write_text(result.stdout)


def disposable_firmware(gate: Gate) -> Path:
    """Run upstream Make targets in a fresh Git checkout of the same tracked trees."""
    target = gate.report / "firmware-source"
    trees = (
        ("", ""), ("", "ESP/conductor"), ("", "contracts"), ("", "ESP/esp-idf"),
        ("ESP/esp-idf", "components/esp_wifi/lib"),
    )
    for parent, child in trees:
        relative = Path(parent) / child
        source = gate.firmware / relative
        destination = target / relative
        label = relative.name or "firmware"
        if child:
            gate.run(f"init-{label}", ["git", "-C", target / parent, "submodule", "init", "--", child])
        require(source.resolve() == Path(git(source, "rev-parse", "--show-toplevel")).resolve(),
                f"initialize tracked repository at {source}")
        revision = git(source, "rev-parse", "HEAD")
        gate.run(f"clone-{label}", ["git", "clone", "--shared", "--no-checkout", source, destination])
        gate.run(f"checkout-{label}", ["git", "-C", destination, "checkout", "--detach", revision])
        if child:
            expected = git(target / parent, "ls-tree", "HEAD", child).split()
            require(expected[:3] == ["160000", "commit", revision],
                    f"{source} differs from the checked-out gitlink")
    checkout(target, FIRMWARE)
    return target


def hil_env(gate: Gate, python: Path) -> Path:
    wheel = gate.assets / f"{CORE}-py3-none-any.whl"
    return gate.venv(python, "firmware-hil", "--require-hashes", "-r",
                     gate.firmware / "tools/hil/requirements.txt",
                     f"{wheel.as_uri()}#sha256={ASSETS[wheel.name][1]}")


def consumers(gate: Gate, python: Path) -> Path:
    submodules = git(gate.firmware, "submodule", "status", "--",
                     "ESP/conductor", "ESP/esp-idf", "contracts")
    require(len(submodules.splitlines()) == 3 and not re.search(r"^[-+U]", submodules, re.M),
            "initialize firmware's tracked ESP/conductor, ESP/esp-idf and contracts gitlinks")
    checkout(gate.firmware / "ESP/conductor", CONDUCTOR)
    idf = gate.firmware / "ESP/esp-idf"
    wifi_path = "components/esp_wifi/lib"
    wifi_gitlink = git(idf, "ls-tree", "HEAD", wifi_path).split()
    require(len(wifi_gitlink) == 4 and wifi_gitlink[:2] == ["160000", "commit"],
            "ESP-IDF esp_wifi/lib has no tracked gitlink")
    wifi_checkout = idf / wifi_path
    require(git(wifi_checkout, "rev-parse", "--show-toplevel") == str(wifi_checkout.resolve()),
            "initialize ESP-IDF esp_wifi/lib")
    checkout(wifi_checkout, wifi_gitlink[2])
    gate.record(submodules=submodules, wifi_gitlink=wifi_gitlink[2])
    wheel = gate.assets / f"{CORE}-py3-none-any.whl"
    hil_python = hil_env(gate, python)
    tools = gate.venv(python, "consumer-tools", "-r", ROOT / "requirements-dev.txt", wheel)
    gate.schemas(tools)
    archives(gate, tools)
    for label, test, success in (
        ("conductor-generator-tests", gate.conductor / "tools/proto/test_generate.py", "Ran 6 tests"),
        ("bridge-generator-tests", gate.firmware / BRIDGE / gate.bridge_generator_test,
         "Bridge generator wrapper checks passed."),
        ("firmware-spkr-log-ids", gate.firmware / BRIDGE / "tests/test_stm32_log_ids.py", "Ran 1 test"),
    ):
        output = gate.run(label, [hil_python, test], cwd=test.parent)
        require(success in output and not re.search(r"skipped|xfail", output),
                f"incomplete {label}")
    build = gate.report / "consumer-native"
    env = {
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "",
        "PATH": os.pathsep.join((str(hil_python.parent), gate.env["PATH"])),
    }
    make = ["make", f"HIL_PY={hil_python}", f"PY={python}", f"JOBS={gate.jobs}",
            f"INGRESS_BUILD={build}", f"CMAKE_ARGS={shlex.join(gate.cmake)}"]
    gate.run("make-test-conductor", [*make, "test-conductor"], cwd=gate.firmware, env=env,
             timeout=1800)
    gate.run("make-test-bridge", [*make, "test-bridge"], cwd=gate.firmware, env=env,
             timeout=1800)
    native_tests(gate, build)
    host = gate.run("make-test-hil-host", [*make, "test-hil-host"], cwd=gate.firmware, env=env)
    expected_host = 1501 + len(BENCH_CASES) + len(RETURNED_HIL_IDS)
    require(re.search(rf"^{expected_host} passed\b", host, re.M)
            and not re.search(r"\b\d+ (skipped|xfailed|xpassed|failed)\b", host),
            f"HIL host run must pass all {expected_host} selected cases")
    all_tiers = gate.run("make-test-collect", [*make, "test-collect"], cwd=gate.firmware, env=env)
    hil_collection(gate, hil_python, all_tiers, env)
    retired_references(gate)
    gate.pytest(tools, "installed-twelve-device-assertions", [
        f"{ROOT}/tests/test_device_control_client.py::DeviceClient::{name}" for name in MOVED_DEVICE
    ], 12)
    checkout(gate.firmware, FIRMWARE)
    return hil_python


def physical(gate: Gate, hil_python: Path, provider: Path) -> None:
    arguments = [(name.replace("_", "-").lower(), os.environ.get(f"HIL_RELEASE_{name}"))
                 for name in ("LEADER", "FOLLOWER", "LEADER_ELF", "FOLLOWER_ELF")]
    require(all(arg for _, arg in arguments),
            "set HIL_RELEASE_LEADER, HIL_RELEASE_FOLLOWER, HIL_RELEASE_LEADER_ELF "
            "and HIL_RELEASE_FOLLOWER_ELF for two ready inventory boards")
    report = gate.report / "physical"
    command = [str(hil_python), str(gate.firmware / "tools/hil/provider_release.py"),
               "--evidence", str(report), "--provider-python", str(provider)]
    for name, value in arguments:
        assert value is not None
        command.extend((f"--{name}", str(Path(value).absolute()) if name.endswith("elf") else value))
    log = gate.report / "physical.log"
    gate.record(command=command, cwd=str(gate.work), log=log.name)
    def terminated(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt("release gate terminated")

    prior_term = signal.signal(signal.SIGTERM, terminated)
    try:
        with log.open("w") as output:
            process = subprocess.Popen(command, cwd=gate.work, env=gate.env, stdout=output,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            try:
                status = process.wait()
            except BaseException:
                process.terminate()  # Allow the bench to stop exact operations and restore both.
                process.wait()
                raise
    finally:
        signal.signal(signal.SIGTERM, prior_term)
    require(status == 0, f"physical qualification failed; see {log}")
    record = report / "physical.jsonl"
    require(record.is_file() and json.loads(record.read_text().splitlines()[-1]).get("physical") ==
            "passed", f"no completed guarded qualification in {report}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("host", "consumers", "host-consumers", "hardware"))
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.phase != "hardware":
        require_isolated_network()
    gate = Gate(args.evidence, published=args.phase != "host")
    print(f"Evidence in {gate.report}", flush=True)
    try:
        gate.verify_inputs()
        python = gate.python("312", "3.12.3")
        if args.phase == "hardware":
            python314 = gate.python("314", "3.14.10")
            wheel = gate.assets / f"{CORE}-py3-none-any.whl"
            provider = gate.venv(python314, "runtime-314", wheel, "ifaddr==0.2.0",
                                 "protobuf==7.36.2", "zeroconf==0.151.5")
            physical(gate, hil_env(gate, python), provider)
        if args.phase in ("host", "host-consumers"):
            gate.host({"312": python, "314": gate.python("314", "3.14.10")})
        if args.phase in ("consumers", "host-consumers"):
            gate.firmware = disposable_firmware(gate)
            consumers(gate, python)
    except BaseException as error:
        gate.record(phase=args.phase, result="failed", reason=str(error))
        raise
    gate.record(phase=args.phase, result="passed")
    print(f"{args.phase} passed. Evidence in {gate.report}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from None
