"""Launch the nonphysical release checks in Docker's private network namespace."""

import argparse
import os
import shlex
import subprocess
from pathlib import Path

from validation.release_gate import ROOT, checkout, git, path_env, require
from validation.release_gate import main as release_main

IMAGE = "py-uma-validation:3.12.3-3.14.10"


def bind(command: list[str], path: Path, *, write: bool = False) -> None:
    require(path.exists(), f"missing validation input {path}")
    require("," not in str(path), f"Docker bind path cannot contain a comma: {path}")
    mode = "" if write else ",readonly"
    command.extend(("--mount", f"type=bind,source={path},target={path}{mode}"))


def isolated(phase: str, report: Path) -> None:
    image = os.environ.get("VALIDATION_IMAGE", IMAGE)
    revision = git(ROOT, "rev-parse", "HEAD")
    checkout(ROOT, revision)
    core = report / "core-source"
    subprocess.run(["git", "clone", "--no-hardlinks", "--no-checkout", ROOT, core], check=True)
    subprocess.run(["git", "-C", core, "checkout", "--detach", revision], check=True)
    worktrees = {
        "CONDUCTOR_SOURCE": path_env("CONDUCTOR_SOURCE", ROOT.parent / "conductor"),
        "FIRMWARE_SOURCE": path_env("FIRMWARE_SOURCE", ROOT.parent / "firmware"),
        "LEGACY_FIRMWARE_SOURCE": path_env("LEGACY_FIRMWARE_SOURCE"),
        "NANOPB_SOURCE": path_env("NANOPB_SOURCE"),
    }
    container_home = report / "container-home"
    container_home.mkdir()
    command = ["docker", "run", "--rm", "--network", "none", "--pull", "never",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               "--user", f"{os.getuid()}:{os.getgid()}",
               "--env", f"HOME={container_home}", "--env", "PYTHONDONTWRITEBYTECODE=1",
               "--env", f"VALIDATION_JOBS={os.environ.get('VALIDATION_JOBS', '4')}",
               "--workdir", str(core)]
    wheelhouse = [Path(value).resolve() for value in shlex.split(os.environ.get("WHEELHOUSE", ""))]
    require(wheelhouse and all(path.is_dir() for path in wheelhouse),
            "set WHEELHOUSE to preloaded wheel directories for offline validation")
    assets = path_env("ARTIFACT_DIR", ROOT / "dist").resolve()
    protoc = path_env("PROTOC").resolve()
    command.extend(("--env", f"ARTIFACT_DIR={assets}", "--env", f"PROTOC={protoc}",
                    "--env", f"WHEELHOUSE={shlex.join(map(str, wheelhouse))}"))
    readonly = set(wheelhouse) | {assets, protoc.parent.parent}
    cmake = os.environ.get("VALIDATION_CMAKE_ARGS", "")
    command.extend(("--env", f"VALIDATION_CMAKE_ARGS={cmake}"))
    for option in shlex.split(cmake):
        name, sep, value = option.partition("=")
        if sep and name.startswith("-DFETCHCONTENT_SOURCE_DIR_"):
            readonly.add(Path(value).resolve())
    for name, path in worktrees.items():
        command.extend(("--env", f"{name}={path}"))
        readonly.add(path)
    repositories = list(worktrees.values())
    for name in ("FIRMWARE_SOURCE", "LEGACY_FIRMWARE_SOURCE"):
        base = worktrees[name]
        subs = ("ESP/conductor", "ESP/esp-idf", "contracts",
                "ESP/esp-idf/components/esp_wifi/lib") if name == "FIRMWARE_SOURCE" else (
                    "ESP/conductor",)
        repositories.extend(base / sub for sub in subs)
    for tree in repositories:
        for option in ("--absolute-git-dir", "--git-common-dir"):
            readonly.add(Path(git(tree, "rev-parse", "--path-format=absolute", option)))
    for path in sorted(readonly):
        if not any(parent in readonly for parent in path.parents):
            bind(command, path)
    bind(command, report, write=True)
    if cache := os.environ.get("VALIDATION_PRE_COMMIT_HOME"):
        cache_path = Path(cache).resolve()
        bind(command, cache_path, write=True)
        command.extend(("--env", f"PRE_COMMIT_HOME={cache_path}"))

    command.extend((image, "/usr/bin/python3.12", "-m", "validation.release_gate",
                    phase, "--evidence", str(report / "isolated")))
    result = subprocess.run(command)
    require(result.returncode == 0, f"Docker {phase} phase exited {result.returncode}; see {report}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("host", "consumers", "release"))
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    report = args.evidence.resolve()
    report.mkdir(parents=True, exist_ok=False)
    subprocess_phase = "host-consumers" if args.phase == "release" else args.phase
    isolated(subprocess_phase, report)
    if args.phase == "release":
        release_main(["hardware", "--evidence", str(report / "hardware")])
        print(f"Release qualification passed. Evidence in {report}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from None
