import hashlib
import subprocess
from pathlib import Path

import pytest

from validation.check_python_bindings import check_bindings


def git(repository: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", repository, "-c", "user.email=test@example.com", "-c", "user.name=Test", *args],
        text=True,
    ).strip()


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


@pytest.fixture
def sources(tmp_path):
    generated = tmp_path / "generated"
    generated.mkdir()
    pins = ['protoc = "33.5"']

    for owner, prefix in (("conductor", "proto"), ("bridge", "component/proto")):
        repository = tmp_path / owner
        repository.mkdir()
        git(repository, "init", "--quiet")
        schema = repository / f"{prefix}/{owner}.proto"
        schema.parent.mkdir(parents=True)
        schema.write_bytes(f"schema {owner}\n".encode())
        options = schema.with_suffix(".options")
        options.write_bytes(b"options\n")
        binding = generated / f"{owner}_pb2.py"
        binding.write_bytes(b"# " + schema.read_bytes())
        git(repository, "add", ".")
        git(repository, "commit", "--quiet", "-m", "Pin schema")
        revision = git(repository, "rev-parse", "HEAD")
        git(repository, "commit", "--quiet", "--allow-empty", "-m", "Advance upstream")
        pins += [
            f"[{owner}]",
            f'revision = "{revision}"',
            f'schema = "{schema.relative_to(repository).as_posix()}"',
            f'schema_sha256 = "{digest(schema.read_bytes())}"',
            f'options = "{options.relative_to(repository).as_posix()}"',
            f'options_sha256 = "{digest(options.read_bytes())}"',
            f'generated = "old-tools/{binding.name}"',
            f'generated_sha256 = "{digest(binding.read_bytes())}"',
        ]

    (generated / "source-pins.toml").write_text("\n".join(pins), encoding="utf-8")
    protoc = tmp_path / "protoc"
    protoc.write_text(
        '#!/usr/bin/env python3\n'
        'import sys\n'
        'from pathlib import Path\n'
        'if sys.argv[1:] == ["--version"]:\n'
        '    print("libprotoc 33.5")\n'
        'else:\n'
        '    assert sys.argv[1:3] == ["--proto_path=.", "--python_out=."]\n'
        '    schema = Path(sys.argv[3])\n'
        '    Path(f"{schema.stem}_pb2.py").write_bytes(b"# " + schema.read_bytes())\n',
        encoding="utf-8",
    )
    protoc.chmod(0o755)
    return tmp_path / "conductor", tmp_path / "bridge", protoc, generated


def test_both_bindings_match_their_canonical_and_current_schemas(sources, capsys):
    check_bindings(*sources)
    assert capsys.readouterr().out.splitlines() == [
        "conductor_pb2.py matches the pinned and current conductor schema",
        "bridge_pb2.py matches the pinned and current bridge schema",
    ]


def test_wrong_canonical_revision_is_rejected(sources):
    conductor, _, _, generated = sources
    original = (conductor / "proto/conductor.proto").read_bytes()
    (conductor / "proto/conductor.proto").write_bytes(b"different canonical schema\n")
    git(conductor, "commit", "--quiet", "-am", "Alternate schema")
    wrong = git(conductor, "rev-parse", "HEAD")
    (conductor / "proto/conductor.proto").write_bytes(original)
    git(conductor, "commit", "--quiet", "-am", "Restore current schema")
    pins = generated / "source-pins.toml"
    canonical = git(conductor, "rev-parse", "HEAD~3")
    pins.write_text(pins.read_text().replace(canonical, wrong), encoding="utf-8")
    with pytest.raises(ValueError, match=f"{wrong}:proto/conductor.proto"):
        check_bindings(*sources)


def test_stale_current_commit_is_rejected_even_with_restored_working_file(sources):
    _, bridge, _, _ = sources
    schema = bridge / "component/proto/bridge.proto"
    original = schema.read_bytes()
    schema.write_bytes(b"new upstream schema\n")
    git(bridge, "commit", "--quiet", "-am", "Change schema")
    schema.write_bytes(original)
    with pytest.raises(ValueError, match="HEAD:component/proto/bridge.proto"):
        check_bindings(*sources)


def test_working_copy_options_edit_is_rejected(sources):
    conductor, _, _, _ = sources
    (conductor / "proto/conductor.options").write_bytes(b"modified options\n")
    with pytest.raises(ValueError, match="/proto/conductor.options has SHA-256"):
        check_bindings(*sources)


def test_edited_packaged_binding_is_rejected(sources):
    _, _, _, generated = sources
    (generated / "bridge_pb2.py").write_bytes(b"# edited\n")
    with pytest.raises(ValueError, match="bridge_pb2.py has SHA-256"):
        check_bindings(*sources)


@pytest.mark.parametrize(
    ("original", "replacement", "error"),
    [
        ("33.5", "33.4", "protoc 33.5 is required"),
        ('b"# "', 'b"# different binding "', "regenerated conductor_pb2.py has SHA-256"),
    ],
)
def test_wrong_protoc_or_a_different_generated_binding_is_rejected(
    sources, original, replacement, error
):
    _, _, protoc, _ = sources
    protoc.write_text(protoc.read_text().replace(original, replacement), encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        check_bindings(*sources)
