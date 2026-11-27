"""Check the core archives and import from an isolated package installation."""

import asyncio
import importlib.metadata
import importlib.util
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path

import py_uma
from py_uma import UmaClient


def check_contents(wheel: Path, sdist: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        wheel_names = archive.namelist()
    with tarfile.open(sdist) as archive:
        sdist_names = [member.name.split("/", 1)[1] for member in archive if member.isfile()]
    assert all(name.startswith("py_uma/") or ".dist-info/" in name for name in wheel_names)
    assert all(
        name in {".gitignore", "README.md", "pyproject.toml", "PKG-INFO"}
        or name.startswith("src/py_uma/")
        for name in sdist_names
    )
    for required in ("py.typed", "_generated/source-pins.toml"):
        assert f"py_uma/{required}" in wheel_names
        assert f"src/py_uma/{required}" in sdist_names


async def check_facade() -> None:
    async with UmaClient(discover=False) as client:
        assert not client.nodes()
        assert 0 < client.installation_id < 2**64


def main() -> None:
    wheel, sdist = map(Path, sys.argv[1:])
    check_contents(wheel, sdist)
    package = Path(py_uma.__file__).resolve().parent
    assert package.is_relative_to(Path(sys.prefix).resolve())
    for module in ("textual", "uma_console", "music_assistant", "hil", "conductor_control"):
        assert importlib.util.find_spec(module) is None, module

    distribution = importlib.metadata.distribution("py-uma")
    assert set(distribution.requires or ()) == {
        "protobuf<8,>=6.33.5",
        "zeroconf<1,>=0.151.5",
    }
    assert not distribution.entry_points
    with (package / "_generated" / "source-pins.toml").open("rb") as source:
        pins = tomllib.load(source)
    assert pins["protoc"] == "33.5"
    asyncio.run(check_facade())


if __name__ == "__main__":
    main()
