"""File-backed control diagnostics with a synthetic writer, never a COMSOL daemon."""
import os
import stat
import subprocess
import sys
import traceback
from types import SimpleNamespace

import pytest

from comsol_mcp import _control_client as client
from comsol_mcp import _control_privacy as privacy
from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._operation_store import OperationStore


LIMIT = 4 * 1024 * 1024


def _private(path, data):
    path.write_bytes(data)
    path.chmod(0o600)
    return path


def _auto(monkeypatch, home):
    monkeypatch.delenv("COMSOL_SERVER_MCP_SCM_ENDPOINT_CONFIG", raising=False)
    monkeypatch.delenv("COMSOL_SERVER_MCP_CONTROL_MODE", raising=False)
    monkeypatch.setattr(client, "control_home", lambda: home)
    endpoint = {"pid": 11, "process_start_epoch_ms": 22}
    reads = iter([None, endpoint])
    monkeypatch.setattr(client, "_read_endpoint", lambda _: next(reads))
    monkeypatch.setattr(client, "_request", lambda *args: {"success": True, "data": {
        "code_identity": client.LOADED_CODE_IDENTITY, "control_pid": 11,
        "control_start_epoch_ms": 22}})


def _emit(monkeypatch, home, program):
    _auto(monkeypatch, home)
    original = subprocess.Popen
    writers, others = [], []

    def spawn(cmd, **kwargs):
        if cmd[1:3] == ["-m", "comsol_mcp._control_daemon"]:
            child = original([sys.executable, "-B", "-c", program], **kwargs)
            writers.append(child)
        else:
            assert "comsol_mcp._control_privacy" in cmd
            child = original(cmd, **kwargs)
            others.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", spawn)
    assert client.ensure_control()["pid"] == 11
    assert len(writers) == 1
    assert writers[0].wait(timeout=20) == 0
    return [child.wait(timeout=20) for child in others]


@pytest.mark.skipif(os.name == "nt", reason="POSIX launch and file modes")
def test_one_open_writer_rolls_repeatedly_and_preserves_project_terminal(tmp_path, monkeypatch):
    live = _private(tmp_path / "control.log", b"")
    inode = live.stat().st_ino
    store = OperationStore(tmp_path / "operations.sqlite3")
    try:
        job, reused = store.begin(request_id="r", idempotency_key="k", request_hash="h",
                                  operation="synthetic", metadata={"execution": {"project_id": "a"}})
        assert not reused
        store.add_event(job["job_id"], "before", {"evidence": 1})
        exits = _emit(monkeypatch, tmp_path, f"""
import os
for byte in (b"A", b"B", b"C"):
    for _ in range({LIMIT // 16384}):
        os.write(1, byte * 16384)
os.write(2, b"latest evidence\\n")
""")
        assert store.finish(job["operation_id"], status="SUCCEEDED",
                            result={"success": True}) == (True, "SUCCEEDED")
        store.add_event(job["job_id"], "terminal", {"status": "SUCCEEDED"})
        assert store.job(job["job_id"])["status"] == "SUCCEEDED"
        with store.job_log_read_snapshot(job["job_id"], "a", max_binding_bytes=LIMIT) as bound:
            assert bound is True
            page = store.job_log_page_bounded(job["job_id"], 0, 2, max_response_bytes=LIMIT)
            assert [item["event"] for item in page] == ["before", "terminal"]
        assert live.stat().st_size <= LIMIT
        assert live.stat().st_ino == inode and live.read_bytes() == b"latest evidence\n"
        archive = tmp_path / "control.log.1"
        assert archive.read_bytes().endswith(b"C" * LIMIT)
        assert archive.stat().st_size <= LIMIT + 128
        assert set(tmp_path.glob("control.log*")) == {live, archive}
        assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in (live, archive))
        assert exits == [0]
    finally:
        store.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX launch and file modes")
@pytest.mark.parametrize("kind", ["hardlink", "symlink", "public"])
def test_unsafe_live_log_refuses_before_spawn(tmp_path, monkeypatch, kind):
    _auto(monkeypatch, tmp_path)
    victim = _private(tmp_path / "unrelated", b"untouched")
    live = tmp_path / "control.log"
    if kind == "hardlink":
        os.link(victim, live)
    elif kind == "symlink":
        live.symlink_to(victim)
    else:
        _private(live, b"old").chmod(0o644)
    launches = []
    monkeypatch.setattr(client, "_spawn_control_daemon", lambda *args: launches.append(args))
    result = client.dispatch("job.status", {}, {"request_id": "r", "idempotency_key": "k"})
    assert launches == []
    assert result["error"]["code"] == "CONTROL_REQUEST_NOT_SUBMITTED"
    assert result["data"]["operation_dispatched"] is False
    assert victim.read_bytes() == b"untouched"


@pytest.mark.skipif(os.name == "nt", reason="POSIX launch")
@pytest.mark.parametrize("conflict", ["foreign", "symlink", "hardlink", "temporary"])
def test_archive_collisions_leave_live_and_foreign_bytes_and_drain_pipe(tmp_path, monkeypatch, conflict):
    live = _private(tmp_path / "control.log", b"e" * LIMIT)
    destination = tmp_path / "control.log.1"
    other = _private(tmp_path / "other", b"foreign evidence")
    if conflict == "foreign":
        _private(destination, other.read_bytes())
    elif conflict == "symlink":
        destination.symlink_to(other)
    elif conflict == "hardlink":
        os.link(other, destination)
    else:
        destination = _private(tmp_path / "control.log.1.tmp", other.read_bytes())
    exits = _emit(monkeypatch, tmp_path, "import os\nfor _ in range(256): os.write(2, b'x' * 8192)")
    assert live.stat().st_size == LIMIT and live.read_bytes() == b"e" * LIMIT
    assert other.read_bytes() == destination.read_bytes() == b"foreign evidence"
    assert exits == [1]


@pytest.mark.skipif(os.name == "nt", reason="real POSIX descriptors")
def test_oversized_legacy_log_keeps_tail_with_bounded_io(tmp_path, monkeypatch):
    live = _private(tmp_path / "control.log", b"")
    with live.open("ab") as old:
        for _ in range(7):
            old.write(b"x" * LIMIT)
        old.write(b"z" * LIMIT)
    original = os.read
    reads = []

    def bounded(fd, size):
        assert 0 < size <= 65536
        reads.append(size)
        return original(fd, size)

    with monkeypatch.context() as patch:
        patch.setattr(os, "read", bounded)
        privacy.with_log(tmp_path, lambda file: privacy._append_log(file, b"new"))
    assert sum(reads) <= LIMIT + 1024
    assert live.read_bytes() == b"new"
    assert (tmp_path / "control.log.1").read_bytes().endswith(b"z" * LIMIT)


@pytest.mark.skipif(os.name == "nt", reason="POSIX advisory lock")
def test_busy_log_owner_prevents_writes_without_blocking_child(tmp_path, monkeypatch):
    import fcntl
    live = _private(tmp_path / "control.log", b"owner")
    with live.open("rb") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        assert _emit(monkeypatch, tmp_path, "import os\nfor _ in range(128): os.write(1, b'x'*8192)") == [1]
    assert live.read_bytes() == b"owner"
    assert not (tmp_path / "control.log.1").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX locks and failure injection")
@pytest.mark.parametrize("fault", ["fsync", "replace", "append", "link"])
def test_failed_rotation_keeps_both_generations_and_releases_lock(tmp_path, monkeypatch, fault):
    import fcntl
    monkeypatch.setattr(privacy, "_LOG_BYTES", 16)
    live = _private(tmp_path / "control.log", b"a" * 16)
    archive = tmp_path / "control.log.1"
    original = os.fsync

    def disrupt(*args):
        if fault in ("fsync", "replace"):
            raise OSError("synthetic disk failure")
        if fault == "append":
            with live.open("ab") as concurrent:
                concurrent.write(b"legacy")
        else:
            os.link(live, tmp_path / "alias")
        original(*args)

    def exercise(file):
        privacy._append_log(file, b"b" * 16)
        previous = archive.read_bytes()
        assert previous.endswith(b"a" * 16)
        monkeypatch.setattr(os, "replace" if fault == "replace" else "fsync", disrupt)
        with pytest.raises((privacy.ControlPrivacyError, OSError)):
            privacy._append_log(file, b"c")
        assert live.read_bytes() == b"b" * 16 + (b"legacy" if fault == "append" else b"")
        assert archive.read_bytes() == previous
        with live.open("rb") as contender:
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)

    privacy.with_log(tmp_path, exercise)


def test_error_log_rolls_independently_and_keeps_original_chain(tmp_path):
    log = _private(tmp_path / "control.log", b"stdout evidence")
    prior = _private(tmp_path / "control.log.1", b"previous stdout evidence")
    errors = _private(tmp_path / "control-errors.log", b"a" * (LIMIT - 3))
    inode = errors.stat().st_ino
    try:
        try:
            raise ValueError("original cause")
        except ValueError as cause:
            raise RuntimeError("traceback 证据") from cause
    except RuntimeError as original:
        expected = traceback.format_exc()
        ControlDaemon._log_exception(SimpleNamespace(home=tmp_path))
        assert sys.exc_info()[1] is original
    assert errors.stat().st_size <= LIMIT and errors.stat().st_ino == inode
    assert errors.read_text(encoding="utf-8") == expected
    saved = tmp_path / "control-errors.log.1"
    header, contents = saved.read_bytes().split(b"\n", 1)
    assert b"control-errors.log" in header and contents == b"a" * (LIMIT - 3)
    assert log.read_bytes() == b"stdout evidence" and prior.read_bytes() == b"previous stdout evidence"


def test_error_log_large_utf8_trace_is_readable_in_bounded_files(tmp_path):
    errors = tmp_path / "control-errors.log"
    archived = tmp_path / "control-errors.log.1"
    try:
        raise ValueError("多字节" * (LIMIT // 8) + "尾部")
    except ValueError:
        expected = traceback.format_exc()
        ControlDaemon._log_exception(SimpleNamespace(home=tmp_path))
    assert 0 < errors.stat().st_size <= LIMIT
    assert 0 < archived.stat().st_size <= LIMIT + 128
    assert archived.read_text(encoding="utf-8").split("\n", 1)[1] + errors.read_text(encoding="utf-8") == expected
    assert not (tmp_path / "control.log").exists()
    if os.name != "nt":
        assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in (errors, archived))


@pytest.mark.skipif(os.name == "nt", reason="POSIX link fixtures")
@pytest.mark.parametrize("hardlink", [True, False])
def test_error_log_never_writes_linked_target(tmp_path, hardlink):
    live = tmp_path / "control-errors.log"
    other = _private(tmp_path / "control.log", b"unchanged")
    if hardlink:
        os.link(other, live)
    else:
        live.symlink_to(other)
    try:
        raise ValueError("must stay private")
    except ValueError:
        with pytest.raises(privacy.ControlPrivacyError):
            ControlDaemon._log_exception(SimpleNamespace(home=tmp_path))
    assert other.read_bytes() == b"unchanged"


def test_error_log_publish_failure_preserves_audit_and_post_commit_causes(tmp_path, monkeypatch):
    live = _private(tmp_path / "control-errors.log", b"e" * LIMIT)
    store = OperationStore(tmp_path / "operations.sqlite3")
    receiver = SimpleNamespace(home=tmp_path, store=store)
    receiver._log_exception = lambda: ControlDaemon._log_exception(receiver)
    releases = []
    receiver._release_terminal_resource_reservations = lambda job_id: releases.append(job_id)
    try:
        record, _ = store.begin(request_id="r", idempotency_key="k", request_hash="h",
                                operation="synthetic", metadata={"execution": {"project_id": "a"}})
        job_id = record["job_id"]
        store.add_event(job_id, "audit", {"prior": True})

        def fail_event(*args):
            raise RuntimeError("event write")

        def fail_publish(source, target):
            assert target == tmp_path / "control-errors.log.1"
            raise PermissionError("diagnostic publish")

        monkeypatch.setattr(store, "add_event", fail_event)
        monkeypatch.setattr(privacy.os, "replace", fail_publish)
        result = ControlDaemon._finish(receiver, record, {"success": True}, "SUCCEEDED")
        warning = result["execution"]["post_commit_warning"]
        assert warning["failure_types"] == {
            "terminal_event_write": "RuntimeError", "control_errors_log_write": "PermissionError"}
        assert warning["diagnostic_durable"] is False and releases == [job_id]
        assert store.job(job_id)["status"] == "SUCCEEDED"
        assert "post_commit_warning" not in store.job(job_id)["result"]["execution"]
        assert [item["event"] for item in store.events(job_id)] == ["audit"]
        assert live.read_bytes() == b"e" * LIMIT
    finally:
        store.close()
