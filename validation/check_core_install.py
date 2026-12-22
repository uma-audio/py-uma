"""Check the core archives and import from an isolated package installation."""

import asyncio
import importlib.metadata
import importlib.util
import sys
import tarfile
import tomllib
import zipfile
from fnmatch import fnmatchcase
from pathlib import Path

import py_uma
from py_uma import UmaClient

PRODUCTION_MODULES = ("conductor", "device_control", "device_state", "voice")
RETIRED_MODULES = ("bench", "bench_diagnostics", "bench_helpers", "bench_media")


def check_contents(wheel: Path, sdist: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        wheel_names = archive.namelist()
    with tarfile.open(sdist) as archive:
        sdist_members = archive.getmembers()
    sdist_names = [member.name.partition("/")[2] for member in sdist_members]
    sdist_files = [member.name.partition("/")[2] for member in sdist_members if member.isfile()]
    assert all(name.startswith("py_uma/") or ".dist-info/" in name for name in wheel_names)
    assert all(
        name in {".gitignore", "LICENSE", "README.md", "pyproject.toml", "PKG-INFO"}
        or name.startswith("src/py_uma/")
        for name in sdist_files
    )
    assert "LICENSE" in sdist_files
    assert any(name.endswith(".dist-info/licenses/LICENSE") for name in wheel_names)
    for required in ("py.typed", "_speaker.py", "_generated/source-pins.toml",
                     *(f"{name}.py" for name in PRODUCTION_MODULES)):
        assert f"py_uma/{required}" in wheel_names
        assert f"src/py_uma/{required}" in sdist_files
    for artifact, names, prefix in (
        (wheel, wheel_names, "py_uma/"), (sdist, sdist_names, "src/py_uma/")
    ):
        bench_modules = [
            path for path in names
            if path.startswith(prefix) and fnmatchcase(path.rsplit("/", 1)[-1], "bench*.py")
        ]
        assert not bench_modules, f"{artifact} contains bench Python modules {bench_modules}"


async def check_facade() -> None:
    async with UmaClient(discover=False) as client:
        assert not client.nodes()
        assert 0 < client.installation_id < 2**64


def main() -> None:
    wheel, sdist = map(Path, sys.argv[1:])
    check_contents(wheel, sdist)
    package = Path(py_uma.__file__).resolve().parent
    assert package.is_relative_to(Path(sys.prefix).resolve())
    for name in PRODUCTION_MODULES:
        module = importlib.import_module(f"py_uma.{name}")
        assert module.__file__ and Path(module.__file__).resolve().parent == package, name
    for name in RETIRED_MODULES:
        assert importlib.util.find_spec(f"py_uma.{name}") is None, name
    for excluded in ("uma_console", "textual", "music_assistant", "hil", "conductor_control"):
        assert importlib.util.find_spec(excluded) is None, excluded

    with (Path(__file__).resolve().parents[1] / "pyproject.toml").open("rb") as source:
        project = tomllib.load(source)["project"]
    distribution = importlib.metadata.distribution("py-uma")
    assert distribution.version == project["version"]
    assert distribution.metadata["License-Expression"] == "Apache-2.0"
    assert distribution.metadata.get_all("License-File") == ["LICENSE"]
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
