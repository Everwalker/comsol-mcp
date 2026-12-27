import hashlib
import json
import subprocess
import sys

import pytest

from comsol_mcp._lan_transfer import transfer_client


@pytest.fixture
def session(tmp_path):
    root = tmp_path.resolve() / "remote"
    project = root / "中文 项目"
    project.mkdir(parents=True)
    command = [sys.executable, "-B", "-c",
               "from pathlib import Path; import sys; "
               "from comsol_mcp._lan_transfer import transfer_server; "
               "sys.exit(transfer_server(Path(sys.argv[1])))", str(root)]
    return command, project


def record(**data):
    return json.dumps(data).encode() + b"\n"


def payload(body=b"abcEND\n", digest=hashlib.sha256(b"abc").hexdigest()):
    return record(size=3, sha256=digest) + body


def test_roundtrip(session):
    command, project = session
    local = project.parent.parent / "源 文件.mph"
    data = bytes(range(256)) * 8193
    local.write_bytes(data)
    remote = "中文 项目/计算 模型.mph"
    expected = dict(size=len(data), sha256=hashlib.sha256(data).hexdigest())
    assert transfer_client(command, "put", local, remote) == expected
    assert (project / "计算 模型.mph").read_bytes() == data
    output = local.with_name("结果 文件.mph")
    assert transfer_client(command, "get", output, remote) == expected
    assert output.read_bytes() == data
    local.write_bytes(b"changed")
    with pytest.raises((ValueError, BrokenPipeError)):
        transfer_client(command, "put", local, remote)
    assert (project / "计算 模型.mph").read_bytes() == data
    with pytest.raises(RuntimeError, match="already exists"):
        transfer_client(command, "get", local, remote)
    assert local.read_bytes() == b"changed"


@pytest.mark.parametrize("remote", [
    "file", "../escape", "中文 项目/../escape", "/absolute", "C:/data",
    "中文 项目/a:ads", "中文 项目/NUL.txt", "中文 项目/COM¹", "中文 项目/a.",
    "中文 项目/CON .txt", "中文 项目/.git", "中文 项目/secret.key",
    "中文 项目/venv/x", "中文 项目/a\\b", "missing/x", "中文 项目/linked/x",
])
def test_server_refuses_paths(session, remote):
    command, project = session
    (project / "venv").mkdir()
    (project / "linked").symlink_to(project.parent.parent, target_is_directory=True)
    result = subprocess.run(command, input=record(direction="put", remote=remote) + payload(),
                            capture_output=True, timeout=10)
    assert result.returncode == 1 and not result.stdout
    assert not list((project / "venv").iterdir())
    assert not (project.parent.parent / "x").exists()


@pytest.mark.parametrize("frame", [
    payload(b"a"), payload(b"abc"), payload(b"abcEND\nx"), payload(digest="0" * 64),
    record(size=True, sha256="a" * 64) + b"aEND\n",
])
def test_bad_stream_both_directions(session, frame):
    command, project = session
    request = record(direction="put", remote="中文 项目/input.csv")
    result = subprocess.run(command, input=request + frame, capture_output=True, timeout=10)
    assert result.returncode == 1 and not result.stdout
    fake = [sys.executable, "-B", "-c",
            f"import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write({frame!r})"]
    with pytest.raises((RuntimeError, ValueError, EOFError)):
        transfer_client(fake, "get", project / "out.csv", "project/input.csv")
    assert not list(project.iterdir())


def test_nonzero_exit_and_wrong_receipt(session):
    _, project = session
    local = project / "out.csv"
    fake = [sys.executable, "-B", "-c",
            f"import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write({payload()!r}); sys.exit(1)"]
    with pytest.raises(RuntimeError, match="command failed"):
        transfer_client(fake, "get", local, "project/data.csv")
    assert not list(project.iterdir())
    local.write_bytes(b"abc")
    fake[-1] = f"import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write({payload(b'', '0'*64)!r})"
    with pytest.raises(ValueError, match="receipt mismatch"):
        transfer_client(fake, "put", local, "project/data.csv")


def test_get_protected_and_linked_sources(session):
    command, project = session
    secret = project / "secret.key"
    secret.write_bytes(b"private")
    (project / "linked").symlink_to(secret)
    (project / "alias").hardlink_to(secret)
    for name in ("secret.key", "linked", "alias"):
        request = record(direction="get", remote=f"中文 项目/{name}")
        result = subprocess.run(command, input=request, capture_output=True, timeout=10)
        assert result.returncode == 1 and not result.stdout


def test_changed_source_aborts_before_commit(session, monkeypatch):
    from comsol_mcp import _lan_transfer

    command, project = session
    local = project.parent.parent / "input.csv"
    local.write_bytes(b"abc")

    def changed(*args):
        yield b"abd"

    monkeypatch.setattr(_lan_transfer, "_pinned_artifact_blocks", changed)
    with pytest.raises(ValueError, match="source changed"):
        transfer_client(command, "put", local, "中文 项目/input.csv")
    assert not list(project.iterdir())
