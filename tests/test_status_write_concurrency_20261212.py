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
* Windows-only bounded retry for the transient target-side denial reproduced
  in the private isolated-diagnosis round 8: an os.replace onto status.json
  denied with PermissionError [WinError 5] (ERROR_ACCESS_DENIED) is retried
  briefly for the same private temporary file; every other error class and
  every denial observed on a non-Windows platform propagates immediately.

Pure software fixtures: threads and local subprocesses only, no COMSOL, no
native runtime, and no shared state outside pytest tmp_path.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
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
    first_attempt_by_tmp: dict[str, str] = {}
    first_attempt_lock = threading.Lock()

    def barriered_replace(src, dst):
        if Path(dst) == status_file:
            key = Path(src).name
            with first_attempt_lock:
                first = key not in first_attempt_by_tmp
                if first:
                    try:
                        first_attempt_by_tmp[key] = str(
                            json.loads(Path(src).read_text(encoding="utf-8"))["writer"]
                        )
                    except Exception:
                        first_attempt_by_tmp[key] = "<unreadable>"
            if first:
                # Only each writer's FIRST attempt synchronizes.  A retry of
                # the same private temporary file (the WinError 5 path this
                # repair adds) must never wait on a barrier whose partner
                # already renamed and left.
                both_tmp_ready.wait()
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
    assert sorted(first_attempt_by_tmp.values()) == ["A", "B"], (
        "each writer must rename its own complete private temporary file "
        "(checked per private temporary file, not per rename attempt)"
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


# --- Windows transient replace denial (WinError 5) ---------------------------
#
# The private isolated-diagnosis round 8 receipt shows three frontends
# starting inside one millisecond window against one shared status.json, and
# one startup os.replace(private tmp -> status.json) raised PermissionError
# [WinError 5] (ERROR_ACCESS_DENIED): the destination was momentarily held
# open by another party. The retry repair must stay narrow, and these tests
# pin the boundary:
#
# * Windows only, PermissionError with winerror 5 exactly: bounded retries of
#   the rename for the same private temporary file, short sleeps between
#   attempts (no busy waiting), success once the denial clears;
# * persistent denial: re-raises the denial after the bound, keeps the
#   previous status.json bytes, unlinks only this call's own temporary file;
# * PermissionError without winerror 5, other OSError classes, and any
#   denial seen on a non-Windows platform: no retry, single rename attempt.

_WIN_ACCESS_DENIED = 5


class _WindowsAccessDenied(PermissionError):
    """Windows-shaped PermissionError for cross-host injection.

    CPython only sets winerror natively on Windows, so this double carries
    winerror=5 as a class attribute exactly like a real ERROR_ACCESS_DENIED
    rename failure does on Windows.
    """

    winerror = _WIN_ACCESS_DENIED


def _windows_denial(status_file: Path) -> PermissionError:
    return _WindowsAccessDenied(
        13, "Access is denied", str(status_file), _WIN_ACCESS_DENIED, None
    )


def _collect_sleeps(monkeypatch) -> list:
    sleeps: list = []
    monkeypatch.setattr(time, "sleep", lambda seconds: sleeps.append(seconds))
    return sleeps


def _counting_denial_replacer(status_file: Path, real_replace, denials):
    """Rename stub: the first 'denials' target renames raise the Windows
    denial; later renames delegate to the real os.replace. denials=None
    denies every target rename."""
    calls = {"replace": 0}

    def replace(src, dst):
        if Path(dst) != status_file:
            raise AssertionError("unexpected replace target: " + repr(dst))
        calls["replace"] += 1
        if denials is None or calls["replace"] <= denials:
            raise _windows_denial(status_file)
        return real_replace(src, dst)

    return replace, calls


def _patch_retry_bounds(monkeypatch, max_attempts) -> None:
    monkeypatch.setattr(
        _state_module, "_STATUS_REPLACE_MAX_ATTEMPTS", max_attempts, raising=False
    )
    monkeypatch.setattr(
        _state_module, "_STATUS_REPLACE_RETRY_DELAY_SECONDS", 0.0, raising=False
    )


def test_windows_transient_denial_once_then_succeeds(isolated_home, monkeypatch):
    """One injected WinError 5 denial, then the same rename succeeds."""
    status_file = isolated_home / "status.json"
    _state_module._write_status({"writer": "old"})

    monkeypatch.setattr(sys, "platform", "win32")
    sleeps = _collect_sleeps(monkeypatch)
    _patch_retry_bounds(monkeypatch, 5)
    replace, calls = _counting_denial_replacer(status_file, os.replace, 1)
    monkeypatch.setattr(os, "replace", replace)

    _state_module._write_status({"writer": "new"})

    payload = json.loads(status_file.read_text(encoding="utf-8"))
    assert payload["writer"] == "new"
    assert calls["replace"] == 2
    assert sleeps == [0.0]
    assert list(isolated_home.glob("*.tmp")) == []


def test_windows_transient_denials_below_bound_then_succeeds(isolated_home, monkeypatch):
    """Three transient denials stay inside the bound and end in success."""
    status_file = isolated_home / "status.json"
    monkeypatch.setattr(sys, "platform", "win32")
    sleeps = _collect_sleeps(monkeypatch)
    _patch_retry_bounds(monkeypatch, 5)
    replace, calls = _counting_denial_replacer(status_file, os.replace, 3)
    monkeypatch.setattr(os, "replace", replace)

    _state_module._write_status({"writer": "new"})

    payload = json.loads(status_file.read_text(encoding="utf-8"))
    assert payload["writer"] == "new"
    assert calls["replace"] == 4
    assert sleeps == [0.0, 0.0, 0.0]
    assert list(isolated_home.glob("*.tmp")) == []


def test_windows_persistent_denial_raises_keeps_old_and_cleans_own_tmp(
    isolated_home, monkeypatch
):
    """Persistent denial propagates after the bound with no state damage."""
    status_file = isolated_home / "status.json"
    _state_module._write_status({"writer": "old"})
    before_bytes = status_file.read_bytes()

    decoy = isolated_home / "status.json.foreigner.tmp"
    decoy_bytes = b"another writer's file; must survive and never be renamed"
    decoy.write_bytes(decoy_bytes)
    snapshot = {child.name: (child.read_bytes() if child.is_file() else None)
                for child in isolated_home.iterdir()}

    monkeypatch.setattr(sys, "platform", "win32")
    sleeps = _collect_sleeps(monkeypatch)
    _patch_retry_bounds(monkeypatch, 4)
    replace, calls = _counting_denial_replacer(status_file, os.replace, None)
    monkeypatch.setattr(os, "replace", replace)

    with pytest.raises(PermissionError) as excinfo:
        _state_module._write_status({"writer": "new"})

    assert excinfo.value.winerror == _WIN_ACCESS_DENIED
    assert calls["replace"] == 4, "rename attempts must stop at the bound"
    assert sleeps == [0.0, 0.0, 0.0], "bounded sleeps, never busy waiting"
    assert status_file.read_bytes() == before_bytes, "old status.json must be intact"
    after = {child.name: (child.read_bytes() if child.is_file() else None)
             for child in isolated_home.iterdir()}
    assert after == snapshot, "failed writer left residue or removed foreign files"


def test_windows_denial_without_winerror5_is_not_retried(isolated_home, monkeypatch):
    """A PermissionError that is not the WinError 5 class fails at once."""
    status_file = isolated_home / "status.json"
    monkeypatch.setattr(sys, "platform", "win32")
    sleeps = _collect_sleeps(monkeypatch)
    _patch_retry_bounds(monkeypatch, 5)

    calls = {"replace": 0}

    def replace(src, dst):
        calls["replace"] += 1
        raise PermissionError(13, "some other permission failure", str(dst))

    monkeypatch.setattr(os, "replace", replace)

    with pytest.raises(PermissionError):
        _state_module._write_status({"writer": "new"})

    assert calls["replace"] == 1
    assert sleeps == []
    assert list(isolated_home.glob("*.tmp")) == []


def test_other_oserror_on_windows_is_not_retried(isolated_home, monkeypatch):
    """Only the Windows denial class is eligible; other OSErrors raise once."""
    status_file = isolated_home / "status.json"
    monkeypatch.setattr(sys, "platform", "win32")
    sleeps = _collect_sleeps(monkeypatch)
    _patch_retry_bounds(monkeypatch, 5)

    calls = {"replace": 0}

    def replace(src, dst):
        calls["replace"] += 1
        raise OSError(16, "Resource busy", str(dst))

    monkeypatch.setattr(os, "replace", replace)

    with pytest.raises(OSError, match="Resource busy"):
        _state_module._write_status({"writer": "new"})

    assert calls["replace"] == 1
    assert sleeps == []
    assert list(isolated_home.glob("*.tmp")) == []


def test_denial_on_non_windows_platform_is_not_retried(isolated_home, monkeypatch):
    """The retry never widens beyond Windows, even for a winerror-5 denial.

    The guard is exercised through the same controlled platform substitute
    the Windows cases use, so this negative control also runs on Windows
    instead of asserting the host shape.
    """
    monkeypatch.setattr(sys, "platform", "linux")
    status_file = isolated_home / "status.json"
    sleeps = _collect_sleeps(monkeypatch)
    _patch_retry_bounds(monkeypatch, 5)
    replace, calls = _counting_denial_replacer(status_file, os.replace, None)
    monkeypatch.setattr(os, "replace", replace)

    with pytest.raises(PermissionError) as excinfo:
        _state_module._write_status({"writer": "new"})

    assert excinfo.value.winerror == _WIN_ACCESS_DENIED
    assert calls["replace"] == 1, "no retries outside Windows"
    assert sleeps == []
    assert list(isolated_home.glob("*.tmp")) == []


def test_one_writer_denied_once_other_completes_then_retry_publishes(
    isolated_home, monkeypatch
):
    """Deterministic interaction with the barrier-compatible contract.

    Isolated doubles inject the diagnosed interleaving: one writer's first
    rename lands after the other writer has already published and is denied
    once with WinError 5; that writer's retry of its SAME private temporary
    file must then publish.  The denied retry never rejoins first-attempt
    synchronization, so no barrier or latch can strand either writer.
    """
    status_file = isolated_home / "status.json"
    real_replace = os.replace
    fast_published = threading.Event()
    attempt_lock = threading.Lock()
    attempt_counts: dict[str, int] = {}
    first_seen: set[str] = set()
    failures: dict[str, BaseException] = {}

    monkeypatch.setattr(sys, "platform", "win32")
    sleeps = _collect_sleeps(monkeypatch)
    _patch_retry_bounds(monkeypatch, 5)

    def guarded_replace(src, dst):
        if Path(dst) != status_file:
            raise AssertionError("unexpected replace target: " + repr(dst))
        src_path = Path(src)
        writer = str(json.loads(src_path.read_text(encoding="utf-8"))["writer"])
        with attempt_lock:
            first = src_path.name not in first_seen
            if first:
                first_seen.add(src_path.name)
            attempt_counts[writer] = attempt_counts.get(writer, 0) + 1
        if writer == "fast":
            result = real_replace(src, dst)
            fast_published.set()
            return result
        if first:
            # Deny the slow writer only after the other writer has
            # published, pinning the exact injected interleaving.
            assert fast_published.wait(timeout=20), "fast writer never published"
            raise _windows_denial(status_file)
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", guarded_replace)

    def writer(name):
        try:
            _state_module._write_status({"writer": name})
        except BaseException as exc:
            failures[name] = exc

    threads = [
        threading.Thread(target=writer, args=(name,))
        for name in ("fast", "slow")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive(), "writer thread deadlocked"

    assert failures == {}, "writer crashed: " + repr(failures)
    assert attempt_counts == {"fast": 1, "slow": 2}, (
        "one denial for the slow writer plus one successful retry"
    )
    assert sleeps == [0.0], "exactly one bounded sleep between the retry attempts"
    payload = json.loads(status_file.read_text(encoding="utf-8"))
    assert payload["writer"] == "slow", "the retried rename must publish afterwards"
    assert list(isolated_home.glob("*.tmp")) == [], "temporary-file residue"
