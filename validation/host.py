"""Build and test the library and console against the pinned native protocols."""

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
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

CONSOLE_PROJECT = ROOT / "tools" / "uma_console"
BRIDGE = Path("ESP/esp32-comms-bridge")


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


class HostChecks:
    def __init__(self, report: Path):
        self.report = report.resolve()
        self.report.mkdir(parents=True, exist_ok=False)
        self.work = self.report / "outside"
        self.work.mkdir()
        self.conductor = path_env("CONDUCTOR_SOURCE", ROOT.parent / "conductor")
        self.firmware = path_env("FIRMWARE_SOURCE", ROOT.parent / "firmware")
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
            require("4 subtests passed" in output.splitlines()[-1],
                    f"{label}: all four required subtests must pass")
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
            self.record(built=path.name, sha256=sha256(path))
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
                 self.firmware / BRIDGE / "tools/generate_proto.py", "--check"])

    def validate(self, interpreters: dict[str, Path]) -> None:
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
        check_install = ROOT / "validation/check_core_install.py"
        for series, python in interpreters.items():
            build = self.venv(python, f"build-{series}", "-r", ROOT / "requirements-dev.txt")
            core_wheel, sdist = self.package(build, series, ROOT, SOURCE_CORE)
            console_wheel, c_sdist = self.package(build, series, CONSOLE_PROJECT, SOURCE_CONSOLE)
            inspect_console_archive(console_wheel, c_sdist)
            test = self.venv(python, f"tools-{series}", "-r", ROOT / "requirements-dev.txt", core_wheel)
            self.run(f"ruff-{series}", [test, "-I", "-m", "ruff", "check", "--no-cache", "."], cwd=ROOT)
            self.run(f"mypy-{series}", [test, "-I", "-m", "mypy", "--cache-dir",
                     self.report / f"mypy-{series}"], cwd=ROOT)
            self.pytest(test, f"core-{series}", [ROOT / "tests"], 331, fixture=fixture,
                        path=test_paths)
            self.pytest(test, f"native-interop-{series}", [ROOT / "tests/test_conductor_control.py"],
                        38, fixture=fixture, path=test_paths)

            runtime = self.venv(python, f"runtime-{series}", core_wheel, "ifaddr==0.2.0",
                                "protobuf==7.36.2", "zeroconf==0.151.5")
            self.run(f"core-install-{series}", [runtime, "-I", check_install, core_wheel, sdist],
                     env={"PATH": str(runtime.parent)})
            self.run(f"provider-{series}", [test, "-m", "validation.installed_provider",
                     runtime, self.work], cwd=ROOT, env={"PYTHONPATH": str(ROOT / "tests")})

            minimum = self.venv(python, f"min-protobuf-{series}", "-r",
                                self.minimum_requirements(), core_wheel)
            self.run(f"min-runtime-version-{series}", [minimum, "-I", "-c",
                     "import google.protobuf; assert google.protobuf.__version__ == '6.33.5'"])
            self.pytest(minimum, f"min-interop-{series}", [ROOT / "tests/test_conductor_control.py"],
                        38, fixture=fixture, path=test_paths)

            console = self.venv(python, f"console-{series}", "-r",
                                CONSOLE_PROJECT / "requirements-dev.txt", core_wheel, console_wheel)
            self.run(f"console-ruff-{series}", [console, "-I", "-m", "ruff", "check", "--no-cache", "."],
                     cwd=CONSOLE_PROJECT)
            self.run(f"console-mypy-{series}", [console, "-I", "-m", "mypy", "--cache-dir",
                     self.report / f"console-mypy-{series}"], cwd=CONSOLE_PROJECT)
            self.pytest(console, f"console-pilot-cli-{series}", [CONSOLE_PROJECT / "tests"],
                        58, config=CONSOLE_PROJECT / "pyproject.toml", fixture=fixture,
                        path=test_paths, console=True)
            self.pytest(console, f"installed-device-client-{series}",
                        [ROOT / "tests/test_device_control_client.py"], 15)
            self.pytest(console, f"installed-golden-cli-{series}",
                        [ROOT / "validation/test_console_bridge_state.py",
                         ROOT / "tests/test_device_state.py"], 7, console=True)
            self.pytest(console, f"installed-trace-parity-{series}", [
                f"{CONSOLE_PROJECT}/tests/test_cli.py::test_trace_udp_two_speakers_deduplication_and_missing_address",
                f"{CONSOLE_PROJECT}/tests/test_cli.py::test_trace_http_is_persistent_and_recovers_from_bad_response",
            ], 2, path=test_paths, console=True)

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
            and metadata["License-Expression"] == "Apache-2.0"
            and metadata.get_all("License-File") == ["LICENSE"]
            and f"{SOURCE_CONSOLE}.dist-info/licenses/LICENSE" in names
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
    require({"README.md", "pyproject.toml", "LICENSE", "PKG-INFO",
             "requirements-dev.txt", "tests/test_app.py", "tests/test_cli.py"} <= files
            and all(name.startswith(("src/uma_console/", "tests/"))
                    or "/" not in name for name in files), "unexpected console sdist layout")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    require_isolated_network()
    checks = HostChecks(args.evidence)
    print(f"Evidence in {checks.report}", flush=True)
    try:
        checks.verify_inputs()
        checks.validate({
            "312": checks.python("312", "3.12.3"),
            "314": checks.python("314", "3.14.10"),
        })
    except BaseException as error:
        checks.record(phase="host", result="failed", reason=str(error))
        raise
    checks.record(phase="host", result="passed")
    print(f"Host checks passed. Evidence in {checks.report}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from None
