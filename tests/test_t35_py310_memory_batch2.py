"""T35 file-backed memory and SQLite result-byte regressions.

All databases are synthetic and owned by pytest's task-local tmp_path. The
no-blobopen checks are compatibility simulations: this test process uses its
actual SQLite library unless a test explicitly mocks the version below
3.43.0. RSS claims are limited to the fresh-process SQLite >=3.43 path.
"""
from __future__ import annotations

import gc
import json
import os
import resource
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from comsol_mcp import _operation_store as operation_store_module
from comsol_mcp._operation_store import (
    JOB_EVENT_MAX_ROW_BYTES,
    OperationStore,
    SCHEMA_VERSION,
)


PROJECT_ID = "t35-py310-memory-batch2-project"
TMP_ROOT = Path(os.environ.get("TMPDIR", "/private/tmp"))
REPO_ROOT = Path(__file__).resolve().parents[1]
MIB = 1024 * 1024


class _WithoutBlobopen:
    """Delegate to a real connection while simulating Python 3.10's API."""

    def __init__(self, connection: sqlite3.Connection):
        self._connection = connection

    def __getattr__(self, name: str):
        if name == "blobopen":
            raise AttributeError(name)
        return getattr(self._connection, name)


def _begin(store: OperationStore, tag: str) -> dict:
    record, reused = store.begin(
        request_id=f"t35-memory-request-{tag}",
        idempotency_key=f"t35-memory-idempotency-{tag}",
        request_hash=f"t35-memory-hash-{tag}",
        operation="synthetic.t35_py310_memory_batch2",
        metadata={
            "project_id": PROJECT_ID,
            "execution": {"project_id": PROJECT_ID},
        },
    )
    assert reused is False
    return record


def _store_with_encoding(path: Path, encoding: str | None = None) -> OperationStore:
    if encoding is not None:
        connection = sqlite3.connect(path)
        try:
            connection.execute(f"PRAGMA encoding='{encoding}'")
            connection.execute("CREATE TABLE schema_meta(version INTEGER NOT NULL)")
            connection.execute("INSERT INTO schema_meta VALUES(?)", (SCHEMA_VERSION,))
            connection.commit()
        finally:
            connection.close()
    return OperationStore(path)


def _result_metadata(store: OperationStore, job_id: str) -> dict:
    store.db.execute("BEGIN")
    try:
        value = store.job_result_metadata(job_id)
        assert value is not None
        return value
    finally:
        if store.db.in_transaction:
            store.db.execute("ROLLBACK")


def _mock_sqlite_version(monkeypatch, version: tuple[int, int, int]) -> None:
    monkeypatch.setattr(sqlite3, "sqlite_version_info", version)
    monkeypatch.setattr(sqlite3, "sqlite_version", ".".join(map(str, version)))


@pytest.mark.parametrize(
    ("prior_status", "expected_accepted"),
    [("UNKNOWN", True), ("SUCCEEDED", False)],
)
def test_finish_does_not_read_large_prior_result(
    tmp_path: Path, prior_status: str, expected_accepted: bool,
) -> None:
    """A column-level authorizer forbids reading the old result in finish."""
    store = OperationStore(tmp_path / f"finish-{prior_status.lower()}.sqlite3")
    try:
        record = _begin(store, f"finish-{prior_status.lower()}")
        prior_result = {
            "success": prior_status == "SUCCEEDED",
            "payload": "p" * (4 * MIB),
        }
        accepted, status = store.finish(
            record["operation_id"], status=prior_status, result=prior_result,
        )
        assert accepted is True
        assert status == prior_status
        assert Path(store.path).is_file()

        denied_reads: list[tuple[str, str]] = []

        def deny_result_column(action, table, column, _database, _trigger):
            if (action == sqlite3.SQLITE_READ and table == "operations"
                    and column == "result"):
                denied_reads.append((table, column))
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        store.db.set_authorizer(deny_result_column)
        replacement = {"success": True, "marker": "t35-memory-replacement"}
        try:
            accepted, actual_status = store.finish(
                record["operation_id"], status="SUCCEEDED", result=replacement,
            )
        finally:
            store.db.set_authorizer(None)

        assert denied_reads == []
        assert accepted is expected_accepted
        assert actual_status == ("SUCCEEDED" if prior_status == "UNKNOWN" else prior_status)
        operation = store.db.execute(
            "SELECT status,result FROM operations WHERE operation_id=?",
            (record["operation_id"],),
        ).fetchone()
        job = store.db.execute(
            "SELECT status FROM jobs WHERE job_id=?", (record["job_id"],),
        ).fetchone()
        assert operation["status"] == job["status"] == actual_status
        if prior_status == "UNKNOWN":
            assert json.loads(operation["result"]) == replacement
        else:
            assert json.loads(operation["result"]) == prior_result
            assert any(
                event["event"] == "LateResultRecorded"
                for event in store.events(record["job_id"])
            )
    finally:
        store.close()


@pytest.mark.parametrize("terminal_status", [
    "SUCCEEDED", "FAILED", "CANCELLED", "EXPIRED", "LOST",
])
def test_terminal_job_and_operation_states_are_immune(
    tmp_path: Path, terminal_status: str,
) -> None:
    store = OperationStore(tmp_path / f"terminal-{terminal_status.lower()}.sqlite3")
    try:
        record = _begin(store, f"terminal-{terminal_status.lower()}")
        original = {"success": terminal_status == "SUCCEEDED", "marker": "original"}
        assert store.finish(
            record["operation_id"], status=terminal_status, result=original,
        ) == (True, terminal_status)

        store.update_job(
            record["job_id"], "RUNNING", {"late_update": True},
            result={"success": True, "marker": "must-not-replace"},
        )
        conflicting_status = "FAILED" if terminal_status != "FAILED" else "SUCCEEDED"
        assert store.finish(
            record["operation_id"], status=conflicting_status,
            result={"success": False, "marker": "late-finish"},
        ) == (False, terminal_status)

        operation = store.db.execute(
            "SELECT status,result FROM operations WHERE operation_id=?",
            (record["operation_id"],),
        ).fetchone()
        job = store.db.execute(
            "SELECT status,metadata FROM jobs WHERE job_id=?", (record["job_id"],),
        ).fetchone()
        assert operation["status"] == job["status"] == terminal_status
        assert json.loads(operation["result"]) == original
        assert "late_update" not in json.loads(job["metadata"])
        event_names = [event["event"] for event in store.events(record["job_id"])]
        assert "LateTransitionRejected" in event_names
        assert "LateResultRecorded" in event_names
    finally:
        store.close()


@pytest.mark.parametrize("simulated_old_sqlite", [False, True], ids=[
    "sqlite-3.53-no-blobopen", "mocked-sqlite-3.42-fallback",
])
def test_no_blobopen_metadata_status_log_and_reconciliation_paths(
    tmp_path: Path, monkeypatch, simulated_old_sqlite: bool,
) -> None:
    """Exercise result metadata, status wait, bounded logs, and both reconcilers."""
    if simulated_old_sqlite:
        _mock_sqlite_version(monkeypatch, (3, 42, 0))
    else:
        assert sqlite3.sqlite_version_info >= (3, 43, 0)

    store = OperationStore(tmp_path / f"no-blob-{simulated_old_sqlite}.sqlite3")
    try:
        record = _begin(store, f"no-blob-{simulated_old_sqlite}")
        result = {"success": False, "payload": "r" * (4 * MIB)}
        assert store.finish(record["operation_id"], status="UNKNOWN", result=result) == (
            True, "UNKNOWN",
        )
        store.add_event(record["job_id"], "T35MemoryProgress", {"step": 1})

        real_connection = store.db
        traces: list[str] = []
        real_connection.set_trace_callback(traces.append)
        store.db = _WithoutBlobopen(real_connection)

        metadata = _result_metadata(store, record["job_id"])
        expected_size = len(
            operation_store_module._dumps_canonical(result).encode("utf-8")
        )
        assert metadata["result_size_bytes"] == expected_size
        assert metadata["result_type"] == "text"

        waited = store.job_for_status_wait(
            record["job_id"], max_inline_result_bytes=0,
        )
        assert waited is not None
        assert waited["status"] == "UNKNOWN"
        assert waited["result_omitted"] is True
        assert waited["result_size_bytes"] == expected_size
        assert waited["result_available_via"] == "job.result.read"
        assert "payload" not in waited

        real_connection.execute("BEGIN")
        try:
            page = store.job_log_page_bounded(
                record["job_id"], 0, 10, max_response_bytes=64 * 1024,
            )
        finally:
            if real_connection.in_transaction:
                real_connection.execute("ROLLBACK")
        assert [item["event"] for item in page] == ["T35MemoryProgress"]

        denied_reads: list[tuple[str, str]] = []

        def deny_result_column(action, table, column, _database, _trigger):
            if (action == sqlite3.SQLITE_READ and table == "operations"
                    and column == "result"):
                denied_reads.append((table, column))
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        real_connection.set_authorizer(deny_result_column)
        try:
            assert store.reconcile_after_restart() == []
        finally:
            real_connection.set_authorizer(None)
        assert denied_reads == []
        assert store.job(record["job_id"])["status"] == "UNKNOWN"

        job_row = real_connection.execute(
            "SELECT job_id,operation_id,status,metadata FROM jobs WHERE job_id=?",
            (record["job_id"],),
        ).fetchone()
        observed = {
            "job_id": job_row["job_id"],
            "operation_id": job_row["operation_id"],
            "status": job_row["status"],
            "metadata": json.loads(job_row["metadata"] or "{}"),
        }
        fold = store.fold_job_event_prefix(
            record["job_id"], snapshot_count=None, snapshot_last_id=None,
            max_row_bytes=1024 * 1024, visitor=lambda _event: None,
        )
        assert fold["complete"] is True
        row_count = fold["fetched_event_count"]
        last_event_id = fold["snapshot_last_id"] if row_count else None
        outcome, reconciled = store.update_reconciliation_scoped(
            observed, PROJECT_ID, "UNKNOWN", {"reconciled_quiescent": True},
            event_count=row_count, last_event_id=last_event_id,
            events_sha256=fold["events_sha256"], max_inline_result_bytes=0,
        )
        assert outcome == "UPDATED"
        assert reconciled is not None
        assert reconciled["status"] == "UNKNOWN"
        assert reconciled["metadata"]["reconciled_quiescent"] is True
        assert reconciled["result_omitted"] is True
        assert reconciled["result_size_bytes"] == expected_size

        result_queries = [
            " ".join(query.lower().split())
            for query in traces
            if query.lstrip().lower().startswith("select")
            and "operations" in query.lower() and "result" in query.lower()
        ]
        assert result_queries
        if simulated_old_sqlite:
            assert any(
                "length(cast(" in query and "result as blob))" in query
                for query in result_queries
            ), result_queries
            assert not any("octet_length(" in query for query in result_queries)
        else:
            assert any("octet_length(" in query for query in result_queries), result_queries
            assert not any(
                "length(cast(" in query and "result as blob))" in query
                for query in result_queries
            ), result_queries
    finally:
        store.close()


@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le"])
@pytest.mark.parametrize("strategy", ["blobopen", "octet_length", "old_fallback"])
def test_result_byte_lengths_match_sqlite_storage_bytes(
    tmp_path: Path, monkeypatch, encoding: str, strategy: str,
) -> None:
    if strategy == "old_fallback":
        _mock_sqlite_version(monkeypatch, (3, 42, 0))
    elif strategy == "octet_length":
        assert sqlite3.sqlite_version_info >= (3, 43, 0)

    store = _store_with_encoding(
        tmp_path / f"byte-length-{encoding.lower()}-{strategy}.sqlite3", encoding,
    )
    try:
        record = _begin(store, f"byte-length-{encoding.lower()}-{strategy}")
        assert store.finish(
            record["operation_id"], status="SUCCEEDED", result={"seed": True},
        ) == (True, "SUCCEEDED")
        if strategy != "blobopen":
            store.db = _WithoutBlobopen(store.db)

        encoding_name = "utf-8" if encoding.upper() == "UTF-8" else "utf-16le"
        values = [
            ("ascii", "ASCII", "text", len("ASCII".encode(encoding_name))),
            ("cjk", "漢字", "text", len("漢字".encode(encoding_name))),
            ("embedded-nul", "a\0b", "text", len("a\0b".encode(encoding_name))),
            ("blob", sqlite3.Binary(b"\x00\xff\x80"), "blob", 3),
            ("null", None, "null", None),
            ("integer", 12345, "text", len("12345".encode(encoding_name))),
        ]
        for label, value, expected_type, expected_length in values:
            store.db.execute(
                "UPDATE operations SET result=? WHERE operation_id=?",
                (value, record["operation_id"]),
            )
            metadata = _result_metadata(store, record["job_id"])
            assert metadata["database_encoding"].lower() == encoding.lower()
            assert metadata["result_type"] == expected_type, label
            assert metadata["result_size_bytes"] == expected_length, label
    finally:
        store.close()


@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le"])
@pytest.mark.parametrize("strategy", ["octet_length", "old_fallback"])
def test_byte_length_expression_preserves_untyped_integer_storage(
    tmp_path: Path, monkeypatch, encoding: str, strategy: str,
) -> None:
    """Exercise the production byte-length expression on a no-affinity column."""
    if strategy == "old_fallback":
        _mock_sqlite_version(monkeypatch, (3, 42, 0))
    else:
        assert sqlite3.sqlite_version_info >= (3, 43, 0)

    connection = sqlite3.connect(tmp_path / f"untyped-{encoding}-{strategy}.sqlite3")
    try:
        connection.execute(f"PRAGMA encoding='{encoding}'")
        connection.execute("CREATE TABLE untyped_values(value)")
        actual_encoding = connection.execute("PRAGMA encoding").fetchone()[0]
        assert actual_encoding.lower() == encoding.lower()
        connection.executemany(
            "INSERT INTO untyped_values(value) VALUES(?)",
            [
                ("ASCII",),
                ("漢字",),
                ("a\0b",),
                (sqlite3.Binary(b"\x00\xff\x80"),),
                (None,),
                (12345,),
            ],
        )
        byte_length_expr = operation_store_module._sqlite_byte_length_expr("value")
        rows = connection.execute(
            "SELECT typeof(value), " + byte_length_expr + " AS byte_length, "
            "CAST(value AS BLOB) AS cast_bytes FROM untyped_values ORDER BY rowid"
        ).fetchall()

        assert [row[0] for row in rows] == [
            "text", "text", "text", "blob", "null", "integer",
        ]
        for storage_type, byte_length, cast_bytes in rows:
            expected_length = None if cast_bytes is None else len(cast_bytes)
            assert byte_length == expected_length, storage_type
    finally:
        connection.close()


def test_event_bound_trigger_tracks_sqlite_version_on_reopen(
    tmp_path: Path, monkeypatch,
) -> None:
    """Reopen one database across new -> old -> new trigger SQL selection."""
    actual_version = tuple(sqlite3.sqlite_version_info)
    assert actual_version >= (3, 43, 0)
    path = tmp_path / "trigger-version-reopen.sqlite3"
    store = OperationStore(path)
    try:
        record = _begin(store, "trigger-version-reopen")
        oversized_metadata = "x" * (JOB_EVENT_MAX_ROW_BYTES + 1)

        def assert_trigger_and_insert(expected: str, label: str) -> None:
            row = store.db.execute(
                "SELECT sql FROM sqlite_schema WHERE type='trigger' "
                "AND name='job_events_job_log_bound_v1'"
            ).fetchone()
            assert row is not None and row["sql"]
            trigger_sql = row["sql"].lower()
            if expected == "octet_length":
                assert "octet_length(" in trigger_sql
                assert "length(cast(" not in trigger_sql
            else:
                assert "length(cast(" in trigger_sql
                assert "octet_length(" not in trigger_sql

            store.add_event(record["job_id"], f"T35TriggerVersion-{label}", {"v": label})
            with pytest.raises(sqlite3.IntegrityError, match="exceeds the bounded raw byte limit"):
                store.db.execute(
                    "INSERT INTO job_events(job_id,event,metadata,created_at) "
                    "VALUES(?,?,?,?)",
                    (record["job_id"], "T35TriggerOversize", oversized_metadata, "now"),
                )
            assert store.db.execute(
                "SELECT COUNT(*) FROM job_events WHERE job_id=? AND event='T35TriggerOversize'",
                (record["job_id"],),
            ).fetchone()[0] == 0

        assert_trigger_and_insert("octet_length", "new-initial")
        store.close()

        _mock_sqlite_version(monkeypatch, (3, 42, 0))
        store = OperationStore(path)
        assert_trigger_and_insert("cast", "old-reopened")
        store.close()

        _mock_sqlite_version(monkeypatch, actual_version)
        store = OperationStore(path)
        assert_trigger_and_insert("octet_length", "new-reopened")
    finally:
        store.close()


def test_historical_cast_trigger_is_upgraded_on_modern_no_blobopen_reopen(
    tmp_path: Path, monkeypatch,
) -> None:
    """Upgrade the exact v1 CAST trigger already stored in an existing DB."""
    actual_version = tuple(sqlite3.sqlite_version_info)
    assert actual_version >= (3, 43, 0)
    path = tmp_path / "historical-cast-trigger.sqlite3"
    legacy_trigger_sql = (
        "CREATE TRIGGER IF NOT EXISTS job_events_job_log_bound_v1 "
        "BEFORE INSERT ON job_events "
        "WHEN COALESCE(length(CAST(NEW.job_id AS BLOB)),0) + "
        "COALESCE(length(CAST(NEW.event AS BLOB)),0) + "
        "COALESCE(length(CAST(NEW.metadata AS BLOB)),0) + "
        "COALESCE(length(CAST(NEW.created_at AS BLOB)),0) > "
        f"{JOB_EVENT_MAX_ROW_BYTES} "
        "BEGIN SELECT RAISE(ABORT, 'job event row exceeds the bounded raw byte limit'); END"
    )
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA encoding='UTF-8'")
        connection.execute("CREATE TABLE schema_meta(version INTEGER NOT NULL)")
        connection.execute("INSERT INTO schema_meta VALUES(?)", (SCHEMA_VERSION,))
        connection.execute(
            "CREATE TABLE job_events("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,job_id TEXT,event TEXT,metadata TEXT,"
            "created_at TEXT DEFAULT CURRENT_TIMESTAMP)"
        )
        connection.execute(legacy_trigger_sql)
        connection.commit()
        old_row = connection.execute(
            "SELECT sql FROM sqlite_schema WHERE type='trigger' "
            "AND name='job_events_job_log_bound_v1'"
        ).fetchone()
        assert old_row is not None
        old_sql = " ".join(old_row[0].lower().split())
        assert "create trigger job_events_job_log_bound_v1" in old_sql
        assert old_sql.count("length(cast(new.") == 4
        assert "octet_length(" not in old_sql
    finally:
        connection.close()

    # Reopen the existing v1 database under a modern SQLite-version selection,
    # then hide blobopen to model the Python 3.10 connection surface.
    _mock_sqlite_version(monkeypatch, actual_version)
    store = OperationStore(path)
    try:
        store.db = _WithoutBlobopen(store.db)
        trigger_row = store.db.execute(
            "SELECT sql FROM sqlite_schema WHERE type='trigger' "
            "AND name='job_events_job_log_bound_v1'"
        ).fetchone()
        assert trigger_row is not None
        modern_sql = " ".join(trigger_row[0].lower().split())
        assert modern_sql.count("octet_length(new.") == 4
        assert "length(cast(new." not in modern_sql

        record = _begin(store, "historical-cast-trigger-upgrade")
        event = "T35HistoricalTriggerExactLimit"
        created_at = "now"
        prefix_bytes = (
            len(record["job_id"].encode("utf-8"))
            + len(event.encode("utf-8"))
            + len(created_at.encode("utf-8"))
        )
        metadata = "x" * (JOB_EVENT_MAX_ROW_BYTES - prefix_bytes)
        assert prefix_bytes + len(metadata.encode("utf-8")) == JOB_EVENT_MAX_ROW_BYTES
        store.db.execute(
            "INSERT INTO job_events(job_id,event,metadata,created_at) VALUES(?,?,?,?)",
            (record["job_id"], event, metadata, created_at),
        )
        measured = store.db.execute(
            "SELECT octet_length(job_id)+octet_length(event)+"
            "octet_length(metadata)+octet_length(created_at) "
            "FROM job_events WHERE job_id=? AND event=?",
            (record["job_id"], event),
        ).fetchone()[0]
        assert measured == JOB_EVENT_MAX_ROW_BYTES

        with pytest.raises(sqlite3.IntegrityError, match="exceeds the bounded raw byte limit"):
            store.db.execute(
                "INSERT INTO job_events(job_id,event,metadata,created_at) VALUES(?,?,?,?)",
                (record["job_id"], event, metadata + "x", created_at),
            )
        assert store.db.execute(
            "SELECT COUNT(*) FROM job_events WHERE job_id=? AND event=?",
            (record["job_id"], event),
        ).fetchone()[0] == 1
    finally:
        store.close()


_FRESH_PROCESS_PROBE = r'''
import gc, json, os, resource, sqlite3, sys, tracemalloc
from comsol_mcp._operation_store import OperationStore

class WithoutBlobopen:
    def __init__(self, connection): self.connection = connection
    def __getattr__(self, name):
        if name == "blobopen": raise AttributeError(name)
        return getattr(self.connection, name)

def rss_bytes():
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(value if sys.platform == "darwin" else value * 1024)

assert sqlite3.sqlite_version_info >= (3, 43, 0), sqlite3.sqlite_version
store = OperationStore(sys.argv[1])
real = store.db
queries = []
real.set_trace_callback(queries.append)
store.db = WithoutBlobopen(real)
job_id = real.execute("SELECT job_id FROM jobs LIMIT 1").fetchone()[0]
gc.collect()
rss_before = rss_bytes()
tracemalloc.start()
tracemalloc.reset_peak()
real.execute("BEGIN")
try:
    metadata = store.job_result_metadata(job_id)
finally:
    real.execute("ROLLBACK")
waited = store.job_for_status_wait(job_id, max_inline_result_bytes=0)
_current, trace_peak = tracemalloc.get_traced_memory()
rss_after = rss_bytes()
tracemalloc.stop()
assert metadata is not None and waited is not None
assert waited["result_omitted"] is True
assert waited["result_size_bytes"] == metadata["result_size_bytes"]
assert any("octet_length(" in query.lower() for query in queries), queries
store.close()
print(json.dumps({
    "pid": os.getpid(),
    "sqlite_version": sqlite3.sqlite_version,
    "result_size_bytes": metadata["result_size_bytes"],
    "tracemalloc_peak_bytes": trace_peak,
    "ru_maxrss_delta_bytes": max(0, rss_after - rss_before),
}))
'''


@pytest.mark.parametrize("payload_bytes", [4 * MIB, 16 * MIB], ids=["4MiB", "16MiB"])
def test_octet_length_metadata_has_bounded_fresh_process_memory(
    tmp_path: Path, payload_bytes: int,
) -> None:
    """Measure the no-blobopen >=3.43 metadata path in an isolated process."""
    store = OperationStore(tmp_path / f"fresh-memory-{payload_bytes}.sqlite3")
    try:
        record = _begin(store, f"fresh-memory-{payload_bytes}")
        result = {"success": False, "payload": "m" * payload_bytes}
        assert store.finish(
            record["operation_id"], status="UNKNOWN", result=result,
        ) == (True, "UNKNOWN")
        expected_size = len(
            operation_store_module._dumps_canonical(result).encode("utf-8")
        )
    finally:
        store.close()
    del result
    gc.collect()

    environment = os.environ.copy()
    environment["TMPDIR"] = str(TMP_ROOT)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONPATH"] = str(REPO_ROOT)
    completed = subprocess.run(
        [sys.executable, "-c", _FRESH_PROCESS_PROBE,
         str(tmp_path / f"fresh-memory-{payload_bytes}.sqlite3")],
        cwd=TMP_ROOT, env=environment, capture_output=True, text=True, timeout=90,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    measurement = json.loads(completed.stdout)
    assert measurement["pid"] != os.getpid()
    assert measurement["sqlite_version"] == sqlite3.sqlite_version
    assert measurement["result_size_bytes"] == expected_size
    assert measurement["tracemalloc_peak_bytes"] <= 1024 * 1024
    assert measurement["ru_maxrss_delta_bytes"] <= 8 * MIB


@pytest.mark.parametrize("simulated_old_sqlite", [False, True], ids=["octet-length", "legacy-cast"])
@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le"])
def test_compaction_witness_uses_compatible_sqlite_byte_length(
    tmp_path: Path, monkeypatch, simulated_old_sqlite: bool, encoding: str,
) -> None:
    from comsol_mcp import _g3_solver_ops as ops

    store = _store_with_encoding(tmp_path / "witness-length.sqlite3", encoding)
    try:
        record = _begin(store, "witness-length")
        store.add_event(record["job_id"], "JobCacheCompactee", {"marker": "same-length-nonmatch"})
        store.add_event(record["job_id"], "JobCacheCompacted", {"marker": "small"})
        store.add_event(record["job_id"], "JobCacheCompacted-more", {"marker": "long-nonmatch"})
        if simulated_old_sqlite:
            _mock_sqlite_version(monkeypatch, (3, 42, 0))
        else:
            assert sqlite3.sqlite_version_info >= (3, 43, 0)
        statements: list[str] = []
        store.db.set_trace_callback(statements.append)
        witnesses = ops._compaction_witnesses_in_snapshot(store, record["job_id"])
        assert len(witnesses) == 1 and witnesses[0]["metadata"] == {"marker": "small"}
        statement, = [s.lower() for s in statements if "jobcachecompacted" in s.lower()]
        expected_bytes = len("JobCacheCompacted".encode(encoding))
        assert expected_bytes == (17 if encoding == "UTF-8" else 34)
        assert f"= {expected_bytes} then event = 'jobcachecompacted' else 0 end" in statement
        if simulated_old_sqlite:
            assert "length(cast(metadata as blob))" in statement
            assert "case when length(cast(event as blob))" in statement
            assert "octet_length(metadata)" not in statement
        else:
            assert "octet_length(metadata)" in statement
            assert "case when octet_length(event)" in statement
            assert "length(cast(metadata as blob))" not in statement

        # EXPLAIN QUERY PLAN identifies the table access; the VM program proves
        # that the length mismatch jumps past the full event-name comparison.
        plan = store.db.execute("EXPLAIN QUERY PLAN " + statement).fetchall()
        assert any("job_events" in row[3].lower() for row in plan)
        program = store.db.execute("EXPLAIN " + statement).fetchall()
        event_length = next(
            i for i, row in enumerate(program)
            if row[1] == "Function"
            and row[5] == ("length(1)" if simulated_old_sqlite else "octet_length(1)")
            and any(previous[1] == "Column" and previous[3] == 2
                    for previous in program[max(0, i - 2):i])
        )
        guard = next(i for i in range(event_length + 1, len(program))
                     if program[i][1] == "Ne")
        event_load = next(i for i in range(guard + 1, len(program))
                          if program[i][1] == "Column"
                          and program[i][3] == 2 and program[i][6] == 0)
        assert event_load < program[guard][3]
    finally:
        store.close()


@pytest.mark.parametrize("simulated_old_sqlite", [False, True], ids=["octet-length", "legacy-cast"])
@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le"])
def test_store_event_comparison_guard_preserves_equality(
    tmp_path: Path, monkeypatch, simulated_old_sqlite: bool, encoding: str,
) -> None:
    store = _store_with_encoding(tmp_path / "store-event-guard.sqlite3", encoding)
    try:
        record = _begin(store, "store-event-guard")
        for event in ("HostControlMutationJournalV1", "HostControlMutationJournalV2",
                      "SessionRecoveryResolution", "SessionRecoveryResolutioN",
                      "SessionRecoveryResolution-more"):
            store.add_event(record["job_id"], event, {"marker": event})
        if simulated_old_sqlite:
            _mock_sqlite_version(monkeypatch, (3, 42, 0))
        for target in ("HostControlMutationJournalV1", "HostControlMutationJournalV2",
                       "SessionRecoveryResolution", "missing"):
            args = (record["job_id"], target)
            direct = store.db.execute(
                "SELECT id FROM job_events WHERE job_id=? AND event=? ORDER BY id", args,
            ).fetchall()
            guarded = store.db.execute(
                "SELECT id FROM job_events WHERE job_id=? AND "
                + operation_store_module._job_event_equals_expr("?2") + " ORDER BY id", args,
            ).fetchall()
            assert [row[0] for row in guarded] == [row[0] for row in direct]
        resolution = store.session_recovery_resolution(record["job_id"])
        assert resolution["metadata"] == {"marker": "SessionRecoveryResolution"}
    finally:
        store.close()


_FRESH_WITNESS_PROBE = r'''
import gc, json, os, resource, sqlite3, sys, tracemalloc
from comsol_mcp import _g3_solver_ops as ops
from comsol_mcp._operation_store import OperationStore

def rss_bytes():
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(value if sys.platform == "darwin" else value * 1024)

assert sqlite3.sqlite_version_info >= (3, 43, 0), sqlite3.sqlite_version
store = OperationStore(sys.argv[1])
store.db.execute("PRAGMA cache_size=-64")
store.db.execute("PRAGMA mmap_size=0")
queries = []
store.db.set_trace_callback(queries.append)
gc.collect()
rss_before = rss_bytes()
tracemalloc.start()
tracemalloc.reset_peak()
page = ops.solver_log_read(store, sys.argv[2], {"job_id": sys.argv[3], "cursor": sys.argv[4]})
_current, trace_peak = tracemalloc.get_traced_memory()
rss_after = rss_bytes()
tracemalloc.stop()
witness_queries = [q.lower() for q in queries if "jobcachecompacted" in q.lower()]
assert len(witness_queries) == 1 and "octet_length(metadata)" in witness_queries[0], witness_queries
assert page["solver_output_log"]["status"] == "UNKNOWN"
assert page["solver_output_log"]["reason"] == (
    "compaction witness does not match the durable job and operation cleanup binding")
assert all(event["event"] != "JobCacheCompacted" for event in page["events"])
assert "T35-WITNESS-OVERSIZE" not in json.dumps(page)
store.close()
print(json.dumps({
    "pid": os.getpid(), "sqlite_version": sqlite3.sqlite_version,
    "tracemalloc_peak_bytes": trace_peak,
    "ru_maxrss_delta_bytes": max(0, rss_after - rss_before),
}))
'''


def test_oversized_legacy_compaction_witness_has_bounded_fresh_process_memory(tmp_path: Path) -> None:
    """Read a frozen pre-compaction cursor with a 32 MiB post-prefix witness."""
    from comsol_mcp import _g3_solver_ops as ops
    from tests.test_t35_progress_compaction_witness_20261113 import (
        FAILED_RESULT, PROJECT_A, _add_progress_capture, _finish, _start_job,
    )

    assert sqlite3.sqlite_version_info >= (3, 43, 0)
    path = tmp_path / "oversized-legacy-witness.sqlite3"
    store = OperationStore(path)
    try:
        record = _start_job(store, project=PROJECT_A, tag="memory-legacy-witness")
        _add_progress_capture(store, record, project=PROJECT_A)
        _finish(store, record, status="FAILED", result=FAILED_RESULT)
        first = ops.solver_log_read(store, PROJECT_A, {"job_id": record["job_id"], "limit": 1})
        assert first["solver_output_log"]["status"] == "CAPTURED" and first["next_cursor"]
        assert store.compact_terminal_job_metadata([record["job_id"]], project_id=PROJECT_A) == [record["job_id"]]
    finally:
        store.close()

    # Reconstruct an untriggered historical fixture before reopening/migration.
    connection = sqlite3.connect(path)
    try:
        connection.execute("DROP TRIGGER job_events_job_log_bound_v1")
        assert connection.execute("SELECT COUNT(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == 0
        metadata = json.dumps({"marker": "T35-WITNESS-OVERSIZE", "payload": "w" * (32 * MIB)})
        assert connection.execute(
            "UPDATE job_events SET metadata=? WHERE job_id=? AND event='JobCacheCompacted'",
            (metadata, record["job_id"]),
        ).rowcount == 1
        connection.commit()
    finally:
        connection.close()
    del metadata
    gc.collect()

    environment = os.environ.copy()
    environment["TMPDIR"] = str(TMP_ROOT)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONPATH"] = str(REPO_ROOT)
    completed = subprocess.run(
        [sys.executable, "-c", _FRESH_WITNESS_PROBE, str(path), PROJECT_A,
         record["job_id"], first["next_cursor"]],
        cwd=TMP_ROOT, env=environment, capture_output=True, text=True, timeout=90,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    measurement = json.loads(completed.stdout)
    assert measurement["pid"] != os.getpid()
    assert measurement["sqlite_version"] == sqlite3.sqlite_version
    assert measurement["tracemalloc_peak_bytes"] <= 4 * MIB
    assert measurement["ru_maxrss_delta_bytes"] <= 8 * MIB


_FRESH_EVENT_NAME_PROBE = r'''
import gc, json, os, resource, sqlite3, sys, tracemalloc
from comsol_mcp import _g3_solver_ops as ops
from comsol_mcp._operation_store import OperationStore

def rss_bytes():
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(value if sys.platform == "darwin" else value * 1024)

assert sqlite3.sqlite_version_info >= (3, 43, 0), sqlite3.sqlite_version
store = OperationStore(sys.argv[1])
queries = []
store.db.set_trace_callback(queries.append)
gc.collect()
rss_before = rss_bytes()
tracemalloc.start()
tracemalloc.reset_peak()
page = ops.solver_log_read(store, sys.argv[2], {"job_id": sys.argv[3], "cursor": sys.argv[4]})
_current, trace_peak = tracemalloc.get_traced_memory()
rss_after = rss_bytes()
tracemalloc.stop()
witness_queries = [q.lower() for q in queries if "jobcachecompacted" in q.lower()]
assert len(witness_queries) == 1, witness_queries
assert "case when octet_length(job_id)" in witness_queries[0]
assert "case when octet_length(event) = 17 then event = 'jobcachecompacted' else 0 end" in witness_queries[0]
assert "octet_length(metadata)" in witness_queries[0]
assert page["solver_output_log"]["status"] == "CAPTURED"
store.close()
print(json.dumps({
    "pid": os.getpid(), "sqlite_version": sqlite3.sqlite_version,
    "status": page["solver_output_log"]["status"],
    "tracemalloc_peak_bytes": trace_peak,
    "rss_delta_bytes": max(0, rss_after - rss_before),
}))
'''


_FRESH_BOUNDED_JOB_LOG_PROBE = r'''
import gc, json, os, resource, sqlite3, sys, tracemalloc
from comsol_mcp._operation_store import OperationStore

def rss_bytes():
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(value if sys.platform == "darwin" else value * 1024)

assert sqlite3.sqlite_version_info >= (3, 43, 0), sqlite3.sqlite_version
store = OperationStore(sys.argv[1])
queries = []
store.db.set_trace_callback(queries.append)
store.db.execute("BEGIN")
gc.collect()
rss_before = rss_bytes()
tracemalloc.start()
tracemalloc.reset_peak()
page = store.job_log_page_bounded(sys.argv[2], int(sys.argv[3]), 1,
                                 max_response_bytes=4 * 1024 * 1024)
_current, trace_peak = tracemalloc.get_traced_memory()
rss_after = rss_bytes()
tracemalloc.stop()
assert len(page) == 1 and page[0]["event"] == "JobCacheCompacted", page
assert any("case when octet_length(job_id)" in q.lower() for q in queries), queries
store.db.execute("ROLLBACK")
store.close()
print(json.dumps({
    "pid": os.getpid(), "event": page[0]["event"],
    "tracemalloc_peak_bytes": trace_peak,
    "rss_delta_bytes": max(0, rss_after - rss_before),
}))
'''


@pytest.mark.parametrize(
    ("legacy_field", "field_bytes"),
    [("event", 128), ("event", 32 * MIB), ("job_id", 32 * MIB)],
    ids=["small-control", "32MiB-legacy-event", "32MiB-unrelated-job-id"],
)
def test_post_cursor_legacy_event_has_bounded_fresh_process_memory(
    tmp_path: Path, legacy_field: str, field_bytes: int,
) -> None:
    """A pre-trigger row beyond the frozen cursor cannot inflate witness scans."""
    from comsol_mcp import _g3_solver_ops as ops
    from tests.test_t35_progress_compaction_witness_20261113 import (
        FAILED_RESULT, PROJECT_A, _add_progress_capture, _finish, _start_job,
    )

    assert sqlite3.sqlite_version_info >= (3, 43, 0)
    path = tmp_path / "post-cursor-legacy-event.sqlite3"
    store = OperationStore(path)
    try:
        record = _start_job(store, project=PROJECT_A, tag=f"memory-{legacy_field}-{field_bytes}")
        _add_progress_capture(store, record, project=PROJECT_A)
        _finish(store, record, status="FAILED", result=FAILED_RESULT)
        first = ops.solver_log_read(store, PROJECT_A, {"job_id": record["job_id"], "limit": 1})
        assert first["solver_output_log"]["status"] == "CAPTURED" and first["next_cursor"]
        frozen = ops._decode_log_cursor(first["next_cursor"])
        last_frozen_id = frozen["snapshot_last_id"]
    finally:
        store.close()

    # Model a pre-trigger database: reopen migrates the guard but keeps the
    # already existing post-cursor row, then real compaction appends a witness.
    connection = sqlite3.connect(path)
    try:
        connection.execute("DROP TRIGGER job_events_job_log_bound_v1")
        legacy_job_id = "J" * field_bytes if legacy_field == "job_id" else record["job_id"]
        legacy_event = "X" * field_bytes if legacy_field == "event" else "legacy"
        cursor = connection.execute(
            "INSERT INTO job_events(job_id,event,metadata) VALUES(?,?,?)",
            (legacy_job_id, legacy_event, "{}"),
        )
        assert cursor.lastrowid > last_frozen_id
        connection.commit()
    finally:
        connection.close()
    del legacy_job_id, legacy_event
    gc.collect()
    store = OperationStore(path)
    try:
        assert store.compact_terminal_job_metadata([record["job_id"]], project_id=PROJECT_A) == [record["job_id"]]
    finally:
        store.close()

    environment = os.environ.copy()
    environment["TMPDIR"] = str(TMP_ROOT)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONPATH"] = str(REPO_ROOT)
    completed = subprocess.run(
        [sys.executable, "-c", _FRESH_EVENT_NAME_PROBE, str(path), PROJECT_A,
         record["job_id"], first["next_cursor"]],
        cwd=TMP_ROOT, env=environment, capture_output=True, text=True, timeout=90,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    measurement = json.loads(completed.stdout)
    assert measurement["pid"] != os.getpid()
    assert measurement["sqlite_version"] == sqlite3.sqlite_version
    assert measurement["status"] == "CAPTURED"
    assert measurement["rss_delta_bytes"] <= 8 * MIB
    assert measurement["tracemalloc_peak_bytes"] <= 4 * MIB

    if legacy_field == "job_id":
        completed = subprocess.run(
            [sys.executable, "-c", _FRESH_BOUNDED_JOB_LOG_PROBE, str(path),
             record["job_id"], str(frozen["snapshot_count"])],
            cwd=TMP_ROOT, env=environment, capture_output=True, text=True, timeout=90,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        measurement = json.loads(completed.stdout)
        assert measurement["pid"] != os.getpid()
        assert measurement["event"] == "JobCacheCompacted"
        assert measurement["rss_delta_bytes"] <= 8 * MIB
        assert measurement["tracemalloc_peak_bytes"] <= 4 * MIB


_FRESH_CODE_INSPECT_PROBE = r'''
import gc, json, os, resource, sqlite3, sys, tracemalloc
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._managed_backend import ManagedBackend
from comsol_mcp._operation_store import OperationStore

def rss_bytes():
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(value if sys.platform == "darwin" else value * 1024)

store = OperationStore(sys.argv[1])
backend = ManagedBackend.__new__(ManagedBackend)
backend.store, backend.service = store, None
def forbidden(*args, **kwargs):
    raise AssertionError("unbounded job/events reader was called")
store.job = forbidden
store.events = forbidden
queries = []
store.db.set_trace_callback(queries.append)
operation, arguments, execution = json.loads(sys.argv[2])
# ManagedBackend.invoke's first call imports comsol_mcp._java_worker, which
# pulls in asyncio, ssl, secrets, tempfile and random. That one-time interpreter
# import cost (measured at 4.9 MiB RSS / 2.7 MiB traced on this runtime) is not
# part of the bounded store read path, so run the identical request once and
# drop its queries before the sampled window opens.
def invoke_probe(tag):
    try:
        return backend.invoke(operation, arguments, execution, tag, None)
    except ExecutionContractError as exc:
        return {"success": False, "data": {}, "error": exc.as_dict()}

warmup = invoke_probe("inspect-warmup")
del warmup
measured_query_start = len(queries)
gc.collect()
rss_before = rss_bytes()
tracemalloc.start()
tracemalloc.reset_peak()
response = invoke_probe("inspect-probe")
_, trace_peak = tracemalloc.get_traced_memory()
rss_after = rss_bytes()
tracemalloc.stop()
for event in response.get("data", {}).get("events", []):
    assert len(str(event.get("event", ""))) < 4096, "oversized event was returned"
store.close()
print(json.dumps({
    "pid": os.getpid(), "sqlite_version": sqlite3.sqlite_version,
    "rss_delta_bytes": max(0, rss_after - rss_before),
    "tracemalloc_peak_bytes": trace_peak, "response": response,
    "used_bounded_binding": any(
        "octet_length(j.metadata)" in q.lower() for q in queries[measured_query_start:]),
    "used_bounded_event": any(
        "octet_length(event)" in q.lower() for q in queries[measured_query_start:]),
}))
'''


def _inspect_probe(path: Path, operation: str, arguments: dict, execution: dict) -> dict:
    environment = os.environ.copy()
    environment.update({
        "TMPDIR": str(TMP_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(REPO_ROOT),
    })
    completed = subprocess.run(
        [sys.executable, "-c", _FRESH_CODE_INSPECT_PROBE, str(path),
         json.dumps([operation, arguments, execution])],
        cwd=TMP_ROOT, env=environment, capture_output=True, text=True,
        timeout=90, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    measurement = json.loads(completed.stdout)
    assert measurement["pid"] != os.getpid()
    assert measurement["sqlite_version"] == sqlite3.sqlite_version
    return measurement


def _inspect_fixture(path: Path, tag: str) -> tuple[dict, dict, list]:
    store = OperationStore(path)
    try:
        record = _begin(store, tag)
        store.add_event(record["job_id"], "small-event", {"private": "PROJECT_A_SECRET"})
        return record, store.job(record["job_id"]), store.events(record["job_id"])
    finally:
        store.close()


@pytest.mark.parametrize("operation", ["code.inspect_run", "code_inspect_run", "registry_call", "operation_call"])
def test_code_inspect_small_row_and_project_isolation_in_fresh_process(
    tmp_path: Path, operation: str,
) -> None:
    path = tmp_path / "inspect-small.sqlite3"
    record, job, events = _inspect_fixture(path, operation)
    body = {"job_id": record["job_id"]}
    arguments = {"operation_id": "code.inspect_run", "arguments": body} if operation in {
        "registry_call", "operation_call"
    } else body
    measurement = _inspect_probe(path, operation, arguments, {"project_id": PROJECT_ID})
    assert measurement["response"] == {
        "success": True, "data": {"job": job, "events": events},
        "execution": {"operation_id": "inspect-probe"},
    }
    assert measurement["used_bounded_binding"] and measurement["used_bounded_event"]
    assert measurement["rss_delta_bytes"] <= 8 * MIB
    assert measurement["tracemalloc_peak_bytes"] <= 4 * MIB

    other = _inspect_probe(path, operation, arguments, {"project_id": "other-project"})
    assert other["response"]["success"] is False
    assert other["response"]["error"]["code"] == "NODE_NOT_FOUND"
    assert other["response"]["data"] == {}
    assert "PROJECT_A_SECRET" not in json.dumps(other["response"])
    assert record["job_id"] not in json.dumps(other["response"])
    assert not other["used_bounded_event"]


@pytest.mark.parametrize("operation", ["code.inspect_run", "code_inspect_run", "registry_call", "operation_call"])
def test_code_inspect_preserves_simulated_old_sqlite_fallback(
    tmp_path: Path, monkeypatch, operation: str,
) -> None:
    from comsol_mcp._managed_backend import ManagedBackend

    _mock_sqlite_version(monkeypatch, (3, 42, 0))
    path = tmp_path / "inspect-legacy-sqlite.sqlite3"
    record, job, events = _inspect_fixture(path, operation)
    store = OperationStore(path)
    backend = ManagedBackend.__new__(ManagedBackend)
    backend.store, backend.service = store, None
    body = {"job_id": record["job_id"]}
    arguments = {"operation_id": "code.inspect_run", "arguments": body} if operation in {
        "registry_call", "operation_call"
    } else body
    queries: list[str] = []
    store.db.set_trace_callback(queries.append)
    try:
        allowed = backend.invoke(operation, arguments, {"project_id": PROJECT_ID}, "inspect-legacy", None)
        denied = backend.invoke(operation, arguments, {"project_id": "other-project"}, "inspect-legacy", None)
    finally:
        store.close()

    assert allowed == {
        "success": True, "data": {"job": job, "events": events},
        "execution": {"operation_id": "inspect-legacy"},
    }
    assert denied["success"] is False
    assert denied["error"]["code"] == "NODE_NOT_FOUND"
    assert denied["data"] == {}
    for secret in (record["job_id"], record["operation_id"], PROJECT_ID, "small-event", "PROJECT_A_SECRET"):
        assert secret not in json.dumps(denied)
    assert any("length(cast(j.metadata as blob))" in query.lower() for query in queries)
    assert any("length(cast(event as blob))" in query.lower() for query in queries)
    assert not any("octet_length(" in query.lower() for query in queries)


@pytest.mark.parametrize("table", ["jobs", "operations"])
def test_code_inspect_simulated_old_sqlite_rejects_oversized_job_row(
    tmp_path: Path, monkeypatch, table: str,
) -> None:
    from comsol_mcp._managed_backend import ManagedBackend

    _mock_sqlite_version(monkeypatch, (3, 42, 0))
    store = OperationStore(tmp_path / "inspect-legacy-oversized.sqlite3")
    backend = ManagedBackend.__new__(ManagedBackend)
    backend.store, backend.service = store, None
    try:
        record = _begin(store, table)
        key = "job_id" if table == "jobs" else "operation_id"
        store.db.execute(
            f"UPDATE {table} SET effective_timeouts=? WHERE {key}=?",
            (json.dumps({"payload": "X" * (4 * MIB)}), record[key]),
        )
        store.db.commit()
        response = backend.invoke(
            "code.inspect_run", {"job_id": record["job_id"]},
            {"project_id": PROJECT_ID}, "inspect-legacy-oversized", None,
        )
    finally:
        store.close()
    assert response["success"] is False
    assert response["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert response["data"] == {}


@pytest.mark.parametrize("project_id", [None, "", "   ", 42, {}])
@pytest.mark.parametrize("operation", ["code.inspect_run", "code_inspect_run", "registry_call", "operation_call"])
def test_code_inspect_requires_outer_project_in_fresh_process(
    tmp_path: Path, operation: str, project_id,
) -> None:
    path = tmp_path / "inspect-project-required.sqlite3"
    record, _, _ = _inspect_fixture(path, operation)
    # A body project claim must never promote a missing outer execution id.
    body = {"job_id": record["job_id"], "project_id": PROJECT_ID}
    arguments = {"operation_id": "code.inspect_run", "arguments": body} if operation in {
        "registry_call", "operation_call"
    } else body
    execution = {} if project_id is None else {"project_id": project_id}
    measurement = _inspect_probe(path, operation, arguments, execution)
    assert measurement["response"]["success"] is False
    assert measurement["response"]["error"]["code"] == "PROJECT_IDENTITY_REQUIRED"
    assert measurement["response"]["data"] == {}
    assert not measurement["used_bounded_binding"]
    assert not measurement["used_bounded_event"]


@pytest.mark.parametrize("legacy_field", [
    "event", "event_metadata", "job_metadata", "operation_metadata", "job_timeouts", "operation_timeouts",
])
def test_code_inspect_32mib_legacy_row_has_bounded_fresh_process_memory(
    tmp_path: Path, legacy_field: str,
) -> None:
    assert sqlite3.sqlite_version_info >= (3, 43, 0)
    path = tmp_path / f"inspect-legacy-{legacy_field}.sqlite3"
    record, _, _ = _inspect_fixture(path, legacy_field)
    connection = sqlite3.connect(path)
    try:
        payload = "X" * (32 * MIB)
        if legacy_field in {"event", "event_metadata"}:
            connection.execute("DROP TRIGGER job_events_job_log_bound_v1")
            connection.execute(
                "INSERT INTO job_events(job_id,event,metadata) VALUES(?,?,?)",
                (record["job_id"], payload if legacy_field == "event" else "legacy",
                 json.dumps({"payload": payload}) if legacy_field == "event_metadata" else "{}"),
            )
        elif legacy_field in {"job_metadata", "operation_metadata"}:
            value = json.dumps({"project_id": PROJECT_ID, "execution": {"project_id": PROJECT_ID},
                                "payload": payload})
            if legacy_field == "job_metadata":
                connection.execute("UPDATE jobs SET metadata=? WHERE job_id=?", (value, record["job_id"]))
            else:
                connection.execute("UPDATE operations SET metadata=? WHERE operation_id=?", (value, record["operation_id"]))
        else:
            value = json.dumps({"payload": payload})
            if legacy_field == "job_timeouts":
                connection.execute("UPDATE jobs SET effective_timeouts=? WHERE job_id=?", (value, record["job_id"]))
            else:
                connection.execute("UPDATE operations SET effective_timeouts=? WHERE operation_id=?", (value, record["operation_id"]))
        connection.commit()
    finally:
        connection.close()
    del payload
    gc.collect()

    measurement = _inspect_probe(
        path, "registry_call", {"operation_id": "code.inspect_run", "arguments": {"job_id": record["job_id"]}},
        {"project_id": PROJECT_ID},
    )
    assert measurement["used_bounded_binding"]
    assert measurement["rss_delta_bytes"] <= 8 * MIB, measurement
    assert measurement["tracemalloc_peak_bytes"] <= 4 * MIB, measurement
    response = measurement["response"]
    if legacy_field in {"event", "event_metadata"}:
        assert response["success"] is True
        assert measurement["used_bounded_event"]
        assert response["data"]["events"][-1]["record_type"] == "event_gap"
        assert response["data"]["events"][-1]["reason"] == "legacy_row_exceeds_raw_row_bound"
        assert response["data"]["events"][-1]["stored_row_bytes"] >= 32 * MIB
    else:
        assert response["success"] is False
        assert response["error"]["code"] == (
            "EXECUTION_STATE_UNKNOWN" if legacy_field.endswith("timeouts") else "NODE_NOT_FOUND"
        )
        assert response["data"] == {}
        assert not measurement["used_bounded_event"]


def test_code_inspect_unreadable_database_fails_closed(tmp_path: Path, monkeypatch) -> None:
    from comsol_mcp._managed_backend import ManagedBackend

    path = tmp_path / "inspect-failure.sqlite3"
    record, _, _ = _inspect_fixture(path, "failure")
    store = OperationStore(path)
    backend = ManagedBackend.__new__(ManagedBackend)
    backend.store, backend.service = store, None
    try:
        def fail(*args, **kwargs):
            raise sqlite3.DatabaseError("PRIVATE_DATABASE_CONTENT")

        monkeypatch.setattr(store, "job_log_page_bounded", fail)
        result = backend.invoke("code.inspect_run", {"job_id": record["job_id"]},
                                {"project_id": PROJECT_ID}, "inspect-failure", None)
        assert result["success"] is False
        assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        assert result["data"] == {}
        assert "PRIVATE_DATABASE_CONTENT" not in json.dumps(result)
        assert not store.db.in_transaction
    finally:
        store.close()


@pytest.fixture
def daemon_projects(tmp_path: Path):
    from comsol_mcp._control_daemon import ControlDaemon
    from tests.test_control_daemon_projects import _create_project

    daemon = ControlDaemon(tmp_path / "control", project_root=tmp_path, registry={})
    try:
        first = _create_project(daemon, "first")
        second = _create_project(daemon, "second")
        project_id = first["project_id"]
        record, reused = daemon.store.begin(
            request_id="dispatch-memory-request", idempotency_key="dispatch-memory-key",
            request_hash="dispatch-memory-hash", operation="synthetic.code_run",
            metadata={"project_id": project_id, "execution": {"project_id": project_id}},
        )
        assert not reused
        daemon.store.add_event(record["job_id"], "private-event", {"marker": "PROJECT_A_SECRET"})
        yield daemon, first, second, record
    finally:
        daemon.close()


@pytest.mark.parametrize(("operation", "nested"), [
    ("code.inspect_run", None),
    ("code_inspect_run", None),
    ("registry_call", "code.inspect_run"),
    ("registry_call", "code_inspect_run"),
    ("operation_call", "code.inspect_run"),
    ("operation_call", "code_inspect_run"),
])
def test_daemon_dispatch_code_inspect_requires_project(
    daemon_projects, operation: str, nested: str | None,
) -> None:
    daemon, first, second, record = daemon_projects
    body = {"job_id": record["job_id"], "project_id": first["project_id"]}
    arguments = {"operation_id": nested, "arguments": body} if nested else body

    for project_id in (None, "", "   ", 42, {}):
        execution = {} if project_id is None else {"project_id": project_id}
        response = daemon.dispatch({"operation": operation, "arguments": arguments, "execution": execution})
        assert response["success"] is False
        assert response["error"]["code"] == "PROJECT_IDENTITY_REQUIRED"
        assert response["data"] == {}


@pytest.mark.parametrize("operation", ["registry_call", "operation_call"])
def test_daemon_dispatch_code_inspect_isolates_cross_project_job(daemon_projects, operation: str) -> None:
    daemon, first, second, record = daemon_projects
    arguments = {"job_id": record["job_id"]}
    arguments = {"operation_id": "code.inspect_run", "arguments": arguments}
    request = {"operation": operation, "arguments": arguments,
               "execution": {"project_id": first["project_id"]}}
    allowed = daemon.dispatch(request)
    assert allowed["success"] is True, allowed
    assert allowed["data"]["job"]["job_id"] == record["job_id"]
    assert allowed["data"]["events"][0]["event"] == "private-event"

    request["execution"] = {"project_id": second["project_id"]}
    denied = daemon.dispatch(request)
    assert denied["success"] is False
    assert denied["error"]["code"] == "NODE_NOT_FOUND"
    assert denied["data"] == {}
    surface = json.dumps(denied)
    for secret in (record["job_id"], record["operation_id"], first["project_id"],
                   "private-event", "PROJECT_A_SECRET"):
        assert secret not in surface


def test_daemon_job_log_preserves_simulated_old_sqlite_fallback(daemon_projects, monkeypatch) -> None:
    daemon, first, _, record = daemon_projects
    _mock_sqlite_version(monkeypatch, (3, 42, 0))
    queries: list[str] = []
    daemon.store.db.set_trace_callback(queries.append)
    try:
        response = daemon.dispatch({
            "operation": "job.log", "arguments": {"job_id": record["job_id"]},
            "execution": {"project_id": first["project_id"]},
        })
    finally:
        daemon.store.db.set_trace_callback(None)
    assert response["success"] is True, response
    assert response["data"]["events"][0]["event"] == "private-event"
    assert any("length(cast(j.metadata as blob))" in query.lower() for query in queries)
    assert any("length(cast(event as blob))" in query.lower() for query in queries)
    assert not any("octet_length(" in query.lower() for query in queries)


_FRESH_DAEMON_JOB_LOG_PROBE = r'''
import gc, json, os, resource, sqlite3, sys, tracemalloc
from pathlib import Path
from comsol_mcp._control_daemon import ControlDaemon

def rss_bytes():
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(value if sys.platform == "darwin" else value * 1024)

root, project_id, job_id = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
daemon = ControlDaemon(root / "control", project_root=root, registry={})
queries = []
daemon.store.db.set_trace_callback(queries.append)
try:
    gc.collect()
    before = rss_bytes()
    tracemalloc.start()
    response = daemon.dispatch({
        "operation": "job.log", "arguments": {"job_id": job_id},
        "execution": {"project_id": project_id},
    })
    _, trace_peak = tracemalloc.get_traced_memory()
    after = rss_bytes()
    tracemalloc.stop()
    print(json.dumps({
        "pid": os.getpid(), "sqlite_version": sqlite3.sqlite_version,
        "rss_before_bytes": before, "rss_after_bytes": after,
        "rss_delta_bytes": max(0, after - before), "tracemalloc_peak_bytes": trace_peak,
        "used_bounded_binding": any("octet_length(j.metadata)" in q.lower() for q in queries),
        "used_bounded_event": any("octet_length(event)" in q.lower() for q in queries),
        "response": response,
    }))
finally:
    daemon.close()
'''


def test_daemon_job_log_32mib_legacy_event_has_bounded_fresh_process_memory(
    tmp_path: Path, daemon_projects,
) -> None:
    assert sqlite3.sqlite_version_info >= (3, 43, 0)
    daemon, first, _, record = daemon_projects
    assert daemon.store.finish(
        record["operation_id"], status="SUCCEEDED", result={"success": True},
    )[0]
    daemon.close()

    connection = sqlite3.connect(tmp_path / "control" / "operations.sqlite3")
    try:
        connection.execute("DROP TRIGGER job_events_job_log_bound_v1")
        connection.execute(
            "INSERT INTO job_events(job_id,event,metadata) VALUES(?,?,?)",
            (record["job_id"], "X" * (32 * MIB), "{}"),
        )
        connection.commit()
    finally:
        connection.close()
    gc.collect()

    environment = os.environ.copy()
    environment.update({"TMPDIR": str(TMP_ROOT), "PYTHONDONTWRITEBYTECODE": "1",
                        "PYTHONPATH": str(REPO_ROOT)})
    completed = subprocess.run(
        [sys.executable, "-c", _FRESH_DAEMON_JOB_LOG_PROBE, str(tmp_path),
         first["project_id"], record["job_id"]],
        cwd=TMP_ROOT, env=environment, capture_output=True, text=True, timeout=90, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    measurement = json.loads(completed.stdout)
    (tmp_path / "daemon-job-log-measurement.json").write_text(json.dumps(measurement, indent=2) + "\n")
    assert measurement["pid"] != os.getpid()
    assert measurement["sqlite_version"] == sqlite3.sqlite_version
    response = measurement["response"]
    assert response["success"] is True, response
    gaps = [event for event in response["data"]["events"] if event.get("record_type") == "event_gap"]
    assert len(gaps) == 1
    assert gaps[0]["reason"] == "legacy_row_exceeds_raw_row_bound"
    assert gaps[0]["stored_row_bytes"] >= 32 * MIB
    assert measurement["used_bounded_binding"], measurement
    assert measurement["used_bounded_event"], measurement
    assert measurement["rss_delta_bytes"] <= 8 * MIB, measurement
