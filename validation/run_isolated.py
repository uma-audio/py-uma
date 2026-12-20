"""Run checkout validation inside a loopback-only Docker container."""

import argparse
import os
import shlex
import subprocess
from pathlib import Path

from validation.host import ROOT, checkout, git, path_env, require

IMAGE = "py-uma-validation:3.12.3-3.14.10"


def bind(command: list[str], path: Path, *, write: bool = False) -> None:
    require(path.exists(), f"missing validation input {path}")
    require("," not in str(path), f"Docker bind path cannot contain a comma: {path}")
    mode = "" if write else ",readonly"
    command.extend(("--mount", f"type=bind,source={path},target={path}{mode}"))


def isolated(report: Path) -> None:
    image = os.environ.get("VALIDATION_IMAGE", IMAGE)
    revision = git(ROOT, "rev-parse", "HEAD")
    checkout(ROOT, revision)
    core = report / "core-source"
    subprocess.run(["git", "clone", "--no-hardlinks", "--no-checkout", ROOT, core], check=True)
    subprocess.run(["git", "-C", core, "checkout", "--detach", revision], check=True)
    worktrees = {
        "CONDUCTOR_SOURCE": path_env("CONDUCTOR_SOURCE", ROOT.parent / "conductor"),
        "FIRMWARE_SOURCE": path_env("FIRMWARE_SOURCE", ROOT.parent / "firmware"),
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
    protoc = path_env("PROTOC").resolve()
    command.extend(("--env", f"PROTOC={protoc}", "--env", f"WHEELHOUSE={shlex.join(map(str, wheelhouse))}"))
    readonly = set(wheelhouse) | {protoc.parent.parent}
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
    firmware = worktrees["FIRMWARE_SOURCE"]
    repositories.append(firmware / "ESP/conductor")
    for tree in repositories:
        for option in ("--absolute-git-dir", "--git-common-dir"):
            readonly.add(Path(git(tree, "rev-parse", "--path-format=absolute", option)))
    for path in sorted(readonly):
        if not any(parent in readonly for parent in path.parents):
            bind(command, path)
    bind(command, report, write=True)
    command.extend((image, "/usr/bin/python3.12", "-m", "validation.host",
                    "--evidence", str(report / "isolated")))
    result = subprocess.run(command)
    require(result.returncode == 0, f"Docker validation exited {result.returncode}; see {report}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    report = args.evidence.resolve()
    report.mkdir(parents=True, exist_ok=False)
    isolated(report)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from None
