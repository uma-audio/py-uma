"""Reproduce and check both Python bindings against their canonical source pins."""

import argparse
import hashlib
import shutil
import subprocess
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory

GENERATED = Path(__file__).resolve().parents[1] / "src" / "py_uma" / "_generated"


def git_blob(repository: Path, revision: str, path: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", repository, "show", f"{revision}:{path}"], capture_output=True
    )
    if result.returncode:
        error = result.stderr.decode(errors="replace").strip()
        raise ValueError(f"{repository} cannot supply {revision}:{path}. {error}")
    return result.stdout


def verify(content: bytes, expected: str, label: str) -> None:
    actual = hashlib.sha256(content).hexdigest()
    if actual != expected:
        raise ValueError(f"{label} has SHA-256 {actual}, expected {expected}")


def check_input(repository: Path, revision: str, path: str, expected: str) -> bytes:
    canonical = git_blob(repository, revision, path)
    verify(canonical, expected, f"{repository} {revision}:{path}")
    verify(git_blob(repository, "HEAD", path), expected, f"{repository} HEAD:{path}")
    current = repository / path
    verify(current.read_bytes(), expected, str(current))
    return canonical


def check_bindings(conductor: Path, firmware: Path, protoc: Path, generated: Path) -> None:
    with (generated / "source-pins.toml").open("rb") as source:
        pins = tomllib.load(source)

    version = subprocess.check_output([protoc, "--version"], text=True).strip()
    if version != f"libprotoc {pins['protoc']}":
        raise ValueError(f"protoc {pins['protoc']} is required, {protoc} reports {version!r}")

    for owner, repository in (("conductor", conductor), ("bridge", firmware)):
        pin = pins[owner]
        revision = pin["revision"]
        schema = check_input(repository, revision, pin["schema"], pin["schema_sha256"])
        check_input(repository, revision, pin["options"], pin["options_sha256"])

        binding = Path(pin["generated"]).name
        verify((generated / binding).read_bytes(), pin["generated_sha256"], binding)
        with TemporaryDirectory(prefix=f"py-uma-{owner}-") as temporary:
            directory = Path(temporary)
            schema_name = Path(pin["schema"]).name
            (directory / schema_name).write_bytes(schema)
            subprocess.run(
                [protoc, "--proto_path=.", "--python_out=.", schema_name],
                cwd=directory,
                check=True,
            )
            verify(
                (directory / binding).read_bytes(), pin["generated_sha256"], f"regenerated {binding}"
            )
        print(f"{binding} matches the pinned and current {owner} schema")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for checkout in ("conductor", "firmware"):
        parser.add_argument(f"--{checkout}", type=Path, required=True, help=f"{checkout} Git checkout")
    parser.add_argument("--protoc", default="protoc", help="path to the pinned protoc binary")
    args = parser.parse_args()
    try:
        protoc = shutil.which(args.protoc)
        if protoc is None:
            raise ValueError(f"could not find executable {args.protoc!r}")
        check_bindings(args.conductor, args.firmware, Path(protoc).resolve(), GENERATED)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Python bindings check failed. {error}\n")


if __name__ == "__main__":
    main()
