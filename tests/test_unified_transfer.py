import hashlib
import json
import sys

import pytest

from comsol_mcp import _unified_transfer as client


@pytest.fixture
def pair(tmp_path):
    root = tmp_path.resolve()
    (root / "mac" / "源").mkdir(parents=True)
    (root / "peer" / "target").mkdir(parents=True)
    command = [sys.executable, "-B", "-c",
               "import sys; from pathlib import Path; "
               "from comsol_mcp._lan_transfer import transfer_server; "
               "sys.exit(transfer_server(Path(sys.argv[1])))", str(root / "peer")]
    return command, root / "mac", root / "peer"


def test_cross_project(pair):
    command, root, peer = pair
    data = bytes(range(256)) * 4097
    (root / "源/a.mph").write_bytes(data)
    expected = dict(size=len(data), sha256=hashlib.sha256(data).hexdigest())
    remote = "target/b.MPH"
    assert client.transfer(command, "put", root, "源/a.mph", remote) == expected
    assert (peer / remote).read_bytes() == data
    assert client.transfer(command, "get", root, "源/c.mph", remote) == expected
    assert (root / "源/c.mph").read_bytes() == data
    (root / "源/a.mph").write_bytes(b"new")
    with pytest.raises((ValueError, BrokenPipeError)):
        client.transfer(command, "put", root, "源/a.mph", remote)
    with pytest.raises(RuntimeError, match="already exists"):
        client.transfer(command, "get", root, "源/a.mph", remote)
    assert (peer / remote).read_bytes() == data
    assert (root / "源/a.mph").read_bytes() == b"new"


@pytest.mark.parametrize("bad", [
    "a.txt", "/p/a.txt", "C:/p/a.txt", "p/../a.txt", "p//a.txt", "p/.a.txt",
    ".p/a.txt", "p/a\\b.txt", "p/NUL.txt", "p/a:ads.txt", "p/run.exe", "p/run.exe.txt",
    "p/credentials.json", "p/Api_Key.txt", "p/transactions.json", "venv/a.csv",
    "p/.git/data.json", "p/secret_model.mph", "p/config.json", "p/token-backup.dat",
])
def test_reject_before_launch(bad, monkeypatch):
    monkeypatch.setattr(client.subprocess, "Popen", lambda *a, **k: pytest.fail("launched"))
    for local, remote in [(bad, "p/a.txt"), ("p/a.txt", bad)]:
        with pytest.raises(ValueError):
            client.transfer([], "get", None, local, remote)


def test_parent_swap(pair, monkeypatch):
    command, root, peer = pair
    (peer / "target/a.txt").write_bytes(b"data")
    receive = client._receive

    def swap(*args):
        (root / "源").rename(root / "old")
        (root / "源").symlink_to(peer, target_is_directory=True)
        return receive(*args)

    monkeypatch.setattr(client, "_receive", swap)
    with pytest.raises((RuntimeError, OSError, ValueError)):
        client.transfer(command, "get", root, "源/out.txt", "target/a.txt")
    assert not (peer / "out.txt").exists()


@pytest.mark.parametrize("direction", ["put", "get"])
def test_corrupt_metadata(pair, direction):
    _, root, _ = pair
    (root / "源/in.csv").write_bytes(b"abc")
    frame = json.dumps(dict(size=3, sha256="0"*64)).encode() + b"\n"
    if direction == "get":
        frame += b"abcEND\n"
    command = [sys.executable, "-B", "-c",
               f"import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write({frame!r})"]
    with pytest.raises((ValueError, RuntimeError)):
        client.transfer(command, direction, root,
                        "源/in.csv" if direction == "put" else "源/out.csv", "p/a.csv")
    assert not (root / "源/out.csv").exists()


def test_timeout(pair, monkeypatch):
    _, root, _ = pair
    monkeypatch.setattr(client, "_TIMEOUT_SECONDS", 0.2)
    with pytest.raises(TimeoutError):
        client.transfer([sys.executable, "-B", "-c", "import time; time.sleep(10)"],
                        "get", root, "源/out.csv", "p/a.csv")
    assert not (root / "源/out.csv").exists()


def test_upload_parent_swap(pair, monkeypatch):
    command, root, peer = pair
    (root / "源/a.txt").write_bytes(b"original")
    (peer / "a.txt").write_bytes(b"outside")
    send = client._send

    def swap(*args):
        (root / "源").rename(root / "old")
        (root / "源").symlink_to(peer, target_is_directory=True)
        return send(*args)

    monkeypatch.setattr(client, "_send", swap)
    with pytest.raises((RuntimeError, OSError, ValueError)):
        client.transfer(command, "put", root, "源/a.txt", "target/out.txt")
    assert not (peer / "target/out.txt").exists()


def test_peer_symlink(pair):
    command, root, peer = pair
    (root / "源/a.txt").write_bytes(b"outside")
    (peer / "link").symlink_to(root / "源", target_is_directory=True)
    with pytest.raises(ValueError, match="record"):
        client.transfer(command, "get", root, "源/out.txt", "link/a.txt")
    assert not (root / "源/out.txt").exists()
