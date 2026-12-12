"""Offline concurrency contract tests for comsol_mcp._state._write_status.

Context (kept non-sensitive): the T34 force34 handoff recorded three stdio
frontends starting against one shared COMSOL_SERVER_MCP_HOME and crashing
with FileNotFoundError from os.replace(<fixed tmp> -> status.json) inside
_state._write_status: every writer used the same fixed temporary file name,
so the first successful rename removed the file the other writer was about
to rename.

These tests pin the repair contract:

* every _write_status call renames a private, uniquely named temporary file
  inside the status file's directory (never a shared fixed name);
* the temporary file is fully written and closed before os.replace;
* a failed write leaves the previous status.json byte-identical and removes
  only the failing writer's own temporary file;
* payload format, extra merging, and the final file permission behaviour are
  unchanged.

Pure software fixtures: threads and local subprocesses only, no COMSOL, no
native runtime, and no shared state outside pytest tmp_path.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from comsol_mcp import _server as _server_module
from comsol_mcp import _state as _state_module


@pytest.fixture()
def isolated_home(tmp_path, monkeypatch):
    """Redirect every status/workflow side-file of both modules into tmp_path."""
    legacy_home = tmp_path / "legacy-server-home"
    legacy_home.mkdir()
    for module in (_state_module, _server_module):
        monkeypatch.setattr(module, "COMSOL_SERVER_MCP_HOME", legacy_home)
        monkeypatch.setattr(module, "LOGS_DIR", legacy_home / "logs")
        monkeypatch.setattr(module, "OUTPUTS_DIR", legacy_home / "outputs")
        monkeypatch.setattr(module, "STATUS_FILE", legacy_home / "status.json")
        monkeypatch.setattr(module, "WORKFLOW_FILE", legacy_home / "workflow_state.json")
        monkeypatch.setattr(module, "OPERATIONS_FILE", legacy_home / "logs" / "operations.jsonl")
        monkeypatch.setattr(module, "SERVER_LOG", legacy_home / "logs" / "server.log")
    return legacy_home


def test_two_writers_replace_race_never_loses_writer(isolated_home, monkeypatch):
    """Deterministic two-writer race in the os.replace window.

    Both writers finish their temporary file, wait at a barrier, and only
    then enter os.replace. With one shared fixed temporary name the second
    rename deterministically raises FileNotFoundError (the reproduced
    frontend crash). With a private temporary file both renames succeed.
    """
    status_file = isolated_home / "status.json"
    real_replace = os.replace
    both_tmp_ready = threading.Barrier(2, timeout=20)
    failures = {}
    writers_at_replace = []

    def barriered_replace(src, dst):
        if Path(dst) == status_file:
            both_tmp_ready.wait()
            try:
                writers_at_replace.append(
                    str(json.loads(Path(src).read_text(encoding="utf-8"))["writer"])
                )
            except Exception:
                writers_at_replace.append("<unreadable>")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", barriered_replace)

    def writer(name):
        try:
            _state_module._write_status({"writer": name})
        except BaseException as exc:
            failures[name] = exc

    threads = [threading.Thread(target=writer, args=(name,)) for name in ("A", "B")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive(), "writer thread deadlocked"

    assert failures == {}, "writer crashed: " + repr(failures)
    assert sorted(writers_at_replace) == ["A", "B"], (
        "each writer must rename its own complete private temporary file"
    )
    payload = json.loads(status_file.read_text(encoding="utf-8"))
    assert payload["writer"] in {"A", "B"}


def test_failed_write_keeps_old_status_and_only_removes_own_tmp(isolated_home, monkeypatch):
    """os.replace failure must not damage old status.json or foreign files."""
    status_file = isolated_home / "status.json"
    _state_module._write_status({"writer": "old"})
    before_bytes = status_file.read_bytes()

    decoy = isolated_home / "status.json.tmp"
    decoy_bytes = b"decoy temporary file owned by someone else; must survive"
    decoy.write_bytes(decoy_bytes)
    snapshot = {child.name: (child.read_bytes() if child.is_file() else None)
                for child in isolated_home.iterdir()}

    def failing_replace(src, dst):
        if Path(dst) != status_file:
            raise AssertionError("unexpected replace target: " + repr(dst))
        raise OSError("simulated os.replace failure")

    monkeypatch.setattr(os, "replace", failing_replace)

    with pytest.raises(OSError, match="simulated os.replace failure"):
        _state_module._write_status({"writer": "new"})

    assert status_file.read_bytes() == before_bytes
    assert decoy.read_bytes() == decoy_bytes
    after = {child.name: (child.read_bytes() if child.is_file() else None)
             for child in isolated_home.iterdir()}
    assert after == snapshot, "failed write left residue or removed foreign files"


def test_payload_format_extra_merge_and_mode_preserved(isolated_home):
    status_file = isolated_home / "status.json"
    _state_module._write_status({"last_command": "demo_tool", "last_error": "boom"})

    raw = status_file.read_text(encoding="utf-8")
    payload = json.loads(raw)
    assert json.dumps(payload, indent=2, ensure_ascii=False) == raw
    for key in ("version", "timestamp", "datetime", "status", "server_running",
                "server_host", "desktop_client_role", "workflow",
                "recommended_desktop_flow", "desktop_should_connect"):
        assert key in payload
    assert payload["status"] == "disconnected"
    assert payload["last_command"] == "demo_tool"
    assert payload["last_error"] == "boom"

    umask_probe = os.umask(0o022)
    os.umask(umask_probe)
    assert status_file.stat().st_mode & 0o777 == 0o666 & ~umask_probe


_CHILD = (
    "import sys\n"
    "from comsol_mcp import _state\n"
    "for i in range(15):\n"
    "    _state._write_status({'writer': sys.argv[1], 'seq': i})\n"
    "print('ok', sys.argv[1])\n"
)


def test_three_processes_shared_home_all_write(isolated_home):
    """Subprocess stress matching the frontend scenario (three writers, one home)."""
    env = os.environ.copy()
    env["COMSOL_SERVER_MCP_HOME"] = str(isolated_home)
    repo_root = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = repo_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    processes = [
        subprocess.Popen(
            [sys.executable, "-B", "-c", _CHILD, name],
            cwd=str(isolated_home), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for name in ("p1", "p2", "p3")
    ]
    results = []
    for proc in processes:
        stdout, stderr = proc.communicate(timeout=120)
        results.append((proc.returncode, stdout, stderr))

    failures = [(code, stderr) for code, _, stderr in results if code != 0]
    assert failures == [], "child writers failed: " + repr(failures)

    payload = json.loads((isolated_home / "status.json").read_text(encoding="utf-8"))
    assert payload["writer"] in {"p1", "p2", "p3"}
    assert list(isolated_home.glob("*.tmp")) == [], "temporary-file residue"
