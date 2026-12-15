"""T35 job.list page inline-result budget: identity and projection regressions.

Offline synthetic-store tests only.  A page budget caps how many stored operation
results one job.list page selects and JSON-decodes.  An entry past the cap keeps
every durable job column plus the complete operation record (only the two result
placements become None) and reuses the job_for_status_wait omission shape that
names the formal job.result.read entry.  No daemon process, transport, socket,
COMSOL product or real ledger is touched; the daemon read is exercised by
calling the real unbound _control_read helper with an inert receiver, exactly as
the sibling T35 job.log tests do.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from comsol_mcp._control_daemon import (  # noqa: E402
    ControlDaemon,
    _JOB_STATUS_WAIT_INLINE_RESULT_MAX_BYTES,
)
from comsol_mcp._operation_store import (  # noqa: E402
    JOB_RESULT_READ_MAX_PAGE_BYTES,
    OperationStore,
)

KIB = 1024
MIB = 1024 * KIB
SMALL_RESULT_CHARS = 256 * KIB
LARGE_RESULT_CHARS = MIB
RESULT_MARKER = "T35-JLIST-PAGE-PROJECTION-MARKER"
HINT_KEYS = ("result_omitted", "result_size_bytes", "result_available_via")
OPERATION_COLUMNS = (
    "operation_id", "request_id", "idempotency_key", "request_hash", "operation",
    "status", "metadata", "created_at", "started_at", "finished_at",
    "effective_timeouts",
)
LIST_RESPONSE_KEYS = {"jobs", "total", "offset", "limit", "has_more"}


def _project(tag: str) -> str:
    return "project-" + hashlib.sha256(tag.encode("utf-8")).hexdigest()[:12]


PROJECT = _project("t35-list-page-own")
FOREIGN = _project("t35-list-page-foreign")


def _seed(tmp_path: Path, own_count: int, result_chars: int) -> tuple[OperationStore, list[str]]:
    """Write a synthetic ledger: own_count finished jobs plus one foreign job."""
    store = OperationStore(tmp_path / "ledger.sqlite3")
    payload = RESULT_MARKER + "p" * (result_chars - len(RESULT_MARKER))
    job_ids: list[str] = []
    for index in range(own_count):
        record, _reused = store.begin(
            request_id="req-" + str(index),
            idempotency_key="idem-" + str(index),
            request_hash=hashlib.sha256(str(index).encode("utf-8")).hexdigest(),
            operation="t35.probe",
            metadata={"project_id": PROJECT, "arguments": {"project_id": PROJECT}},
        )
        store.finish(record["operation_id"], status="SUCCEEDED",
                     result={"ok": True, "index": index, "payload": payload})
        job_ids.append(record["job_id"])
    foreign, _reused = store.begin(
        request_id="req-foreign", idempotency_key="idem-foreign",
        request_hash=hashlib.sha256(b"foreign").hexdigest(), operation="t35.probe",
        metadata={"project_id": FOREIGN, "arguments": {"project_id": FOREIGN}},
    )
    store.finish(foreign["operation_id"], status="SUCCEEDED",
                 result={"ok": True, "payload": payload})
    return store, job_ids


def _traced(store: OperationStore) -> list[str]:
    statements: list[str] = []
    store.db.set_trace_callback(lambda sql: statements.append(" ".join(sql.split())))
    return statements


def _unbounded_result_reads(statements: list[str]) -> int:
    """Count the legacy whole-row operations reads (_job / get_operation shape)."""
    return sum(1 for sql in statements if sql.upper().startswith("SELECT * FROM OPERATIONS"))


def _stored_result_sizes(store: OperationStore) -> list[int | None]:
    """Stored result byte sizes in the same rowid DESC page order, NULL for empty."""
    rows = store.db.execute(
        "SELECT length(o.result) AS n FROM jobs j "
        "JOIN operations o ON o.operation_id=j.operation_id "
        "ORDER BY j.rowid DESC"
    ).fetchall()
    return [row["n"] for row in rows]


def _assert_page_budget_walk(store: OperationStore, page: list[dict[str, Any]], budget: int) -> None:
    """Every page entry matches the declared budget rule in page order."""
    sizes = _stored_result_sizes(store)
    assert len(page) == len(sizes)
    remaining = budget
    for item, size in zip(page, sizes):
        if size is None:
            assert not (set(item) & set(HINT_KEYS)), item["job_id"]
            assert item["result"] is None and item["operation"]["result"] is None
            continue
        if size <= remaining:
            remaining -= size
            assert item.get("result_omitted") is None, item["job_id"]
            assert item["result"] is not None, item["job_id"]
        else:
            assert item["result_omitted"] is True, item["job_id"]
            assert item["result_size_bytes"] == size, item["job_id"]
            assert item["result"] is None and item["operation"]["result"] is None


def test_over_budget_entry_keeps_the_whole_operation_record(tmp_path):
    store, _own = _seed(tmp_path, 4, SMALL_RESULT_CHARS)
    budget = 3 * SMALL_RESULT_CHARS
    statements = _traced(store)
    page = store.list_jobs(offset=0, limit=6, max_inline_result_bytes=budget)
    unbounded = _unbounded_result_reads(statements)
    inlined = [item for item in page if item.get("result") is not None]
    omitted = [item for item in page if item.get("result_omitted") is True]
    assert len(page) == 5 and len(inlined) >= 1 and len(omitted) >= 1
    # An omitted entry is never selected and decoded just to be thrown away.
    assert unbounded == len(inlined)
    _assert_page_budget_walk(store, list(page), budget)
    for item in omitted:
        reference = store.job(item["job_id"])
        assert reference is not None and reference["result"] is not None
        assert set(item) == set(reference) | set(HINT_KEYS)
        for key, expected in reference.items():
            if key in ("result", "operation"):
                continue
            assert item[key] == expected, key
        assert set(item["operation"]) == set(reference["operation"])
        for key in OPERATION_COLUMNS:
            assert item["operation"][key] == reference["operation"][key], key
        assert item["result_available_via"] == "job.result.read"


def test_small_page_projection_and_pagination_stay_identical(tmp_path):
    store, _own = _seed(tmp_path, 6, SMALL_RESULT_CHARS)
    default = store.list_jobs(offset=0, limit=3)
    bounded = store.list_jobs(offset=0, limit=3, max_inline_result_bytes=8 * MIB)
    assert [item["job_id"] for item in default] == [item["job_id"] for item in bounded]
    for left, right in zip(default, bounded):
        assert left == right
    pages = [store.list_jobs(offset=off, limit=3, max_inline_result_bytes=SMALL_RESULT_CHARS)
             for off in (0, 3, 6)]
    assert [page.total for page in pages] == [7, 7, 7]
    assert [page.has_more for page in pages] == [True, True, False]
    assert [len(page) for page in pages] == [3, 3, 1]
    assert len({item["job_id"] for page in pages for item in page}) == 7
    for page in list(pages) + [bounded, default]:
        assert set(page.as_dict()) == LIST_RESPONSE_KEYS


class _ReadReceiver:
    """Inert receiver binding the REAL unbound daemon read for job.list."""

    def __init__(self, store: OperationStore) -> None:
        self.store = store

    def _error(self, code: str, message: str, **_extra: Any) -> dict[str, Any]:
        return {"success": False, "error": {"code": code, "message": message}}

    def _exception(self, exc: BaseException) -> dict[str, Any]:
        raise exc


def test_real_daemon_job_list_route_applies_the_existing_budget(tmp_path):
    store, _own = _seed(tmp_path, 5, LARGE_RESULT_CHARS)
    receiver = _ReadReceiver(store)
    unscoped = ControlDaemon._control_read(receiver, "job.list", {"limit": 10})
    assert unscoped["success"] is True
    jobs = unscoped["data"]["jobs"]
    assert len(jobs) == 6
    inlined = [item for item in jobs if item.get("result") is not None]
    omitted = [item for item in jobs if item.get("result_omitted") is True]
    assert not inlined and len(omitted) == 6
    assert _JOB_STATUS_WAIT_INLINE_RESULT_MAX_BYTES == 256 * KIB
    _assert_page_budget_walk(store, jobs, _JOB_STATUS_WAIT_INLINE_RESULT_MAX_BYTES)
    for item in omitted:
        original = store.job(item["job_id"])
        reference = original["operation"]
        assert item["operation"] == {**reference, "result": None}
        assert item["result_available_via"] == "job.result.read"
        assert item["result_size_bytes"] > MIB
        args = {"job_id": item["job_id"], "offset": 0}
        result = bytearray()
        while len(result) < item["result_size_bytes"]:
            reply = ControlDaemon._control_read(
                receiver, item["result_available_via"], args,
                scoped_project_id=original["metadata"]["project_id"],
            )
            assert reply["success"], reply.get("error")
            page = reply["data"]
            assert args.setdefault("result_sha256", page["result_sha256"]) == page["result_sha256"]
            chunk = base64.b64decode(page["chunk_base64"], validate=True)
            assert 0 < len(chunk) <= JOB_RESULT_READ_MAX_PAGE_BYTES
            result.extend(chunk)
            assert page["next_offset"] == len(result)
            assert page["complete"] == (len(result) == item["result_size_bytes"])
            args["offset"] = len(result)
        assert len(result) == item["result_size_bytes"]
        assert hashlib.sha256(result).hexdigest() == args["result_sha256"]
        assert json.loads(result) == original["result"]
        for key in OPERATION_COLUMNS:
            assert item["operation"][key] == reference[key], key
    assert set(unscoped["data"]) == LIST_RESPONSE_KEYS
    scoped = ControlDaemon._control_read(receiver, "job.list", {"limit": 10},
                                         scoped_project_id=PROJECT)
    assert scoped["success"] is True
    scoped_jobs = scoped["data"]["jobs"]
    assert len(scoped_jobs) == 5
    assert {(item["metadata"] or {}).get("project_id") for item in scoped_jobs} == {PROJECT}
    assert scoped_jobs == [item for item in jobs if item["job_id"] in _own]
    assert set(scoped["data"]) == LIST_RESPONSE_KEYS
    rejected = ControlDaemon._control_read(receiver, "job.list", {"limit": 0})
    assert rejected["success"] is False
    assert rejected["error"]["code"] == "INVALID_REQUEST"


def test_sql_null_result_stays_inline_and_budget_input_fails_closed(tmp_path):
    store = OperationStore(tmp_path / "ledger.sqlite3")
    pending, _reused = store.begin(
        request_id="req-pending", idempotency_key="idem-pending",
        request_hash=hashlib.sha256(b"pending").hexdigest(), operation="t35.probe",
        metadata={"project_id": PROJECT, "arguments": {"project_id": PROJECT}},
    )
    record, _reused = store.begin(
        request_id="req-done", idempotency_key="idem-done",
        request_hash=hashlib.sha256(b"done").hexdigest(), operation="t35.probe",
        metadata={"project_id": PROJECT, "arguments": {"project_id": PROJECT}},
    )
    store.finish(record["operation_id"], status="SUCCEEDED",
                 result={"ok": True, "payload": "p" * SMALL_RESULT_CHARS})
    page = store.list_jobs(offset=0, limit=10, max_inline_result_bytes=1024)
    _assert_page_budget_walk(store, list(page), 1024)
    empty = next(item for item in page if item["job_id"] == pending["job_id"])
    # A SQL NULL result is the ordinary empty result, not an omission.
    assert empty == store.job(pending["job_id"])
    assert empty["operation"]["status"] == "QUEUED"
    oversized = next(item for item in page if item["job_id"] == record["job_id"])
    assert oversized["result_omitted"] is True
    for bad in ("1024", -1, 1.5, True):
        try:
            store.list_jobs(offset=0, limit=5, max_inline_result_bytes=bad)
        except ValueError:
            assert store.db.in_transaction is False
            continue
        raise AssertionError("budget value accepted: " + repr(bad))
    legacy = store.list_jobs(offset=0, limit=10)
    done = next(item for item in legacy if item["job_id"] == record["job_id"])
    assert done["result"] is not None and not (set(done) & set(HINT_KEYS))


def test_non_null_result_without_a_probe_size_is_never_read_unbounded(tmp_path, monkeypatch):
    """A probe that cannot size a non-null result must not unlock a SELECT *."""
    store, _own = _seed(tmp_path, 2, SMALL_RESULT_CHARS)
    real = store.job_result_metadata

    def probe(job_id: str) -> dict[str, Any]:
        value = real(job_id)
        value["result_size_bytes"] = None
        return value

    monkeypatch.setattr(store, "job_result_metadata", probe)
    statements = _traced(store)
    page = store.list_jobs(offset=0, limit=5, max_inline_result_bytes=8 * MIB)
    assert len(page) == 3
    assert _unbounded_result_reads(statements) == 0
    for item in page:
        assert item["result_omitted"] is True
        assert item["result"] is None and item["operation"]["result"] is None
        assert item["result_size_bytes"] is None
        assert item["operation"]["idempotency_key"] and item["operation"]["request_hash"]



def test_omitted_result_is_still_readable_through_the_named_entry(tmp_path):
    """The omission hint must point at a reader that returns the whole result."""
    store, own = _seed(tmp_path, 2, SMALL_RESULT_CHARS)
    page = store.list_jobs(offset=0, limit=4, max_inline_result_bytes=1024)
    omitted = [item for item in page
               if item.get("result_omitted") is True and item["job_id"] in own]
    assert len(omitted) == 2 and omitted[0]["result_available_via"] == "job.result.read"
    job_id = omitted[0]["job_id"]
    with store.project_job_read_snapshot(job_id, PROJECT) as bound:
        assert bound is True
        first = store.job_result_page_bounded(job_id, 0, JOB_RESULT_READ_MAX_PAGE_BYTES)
        collected = bytearray(first["chunk"])
        follow = first
        while not follow["complete"]:
            follow = store.job_result_page_bounded(
                job_id, follow["next_offset"], JOB_RESULT_READ_MAX_PAGE_BYTES,
                expected_sha256=first["result_sha256"],
            )
            collected.extend(follow["chunk"])
    assert len(collected) == first["total_bytes"]
    assert hashlib.sha256(bytes(collected)).hexdigest() == first["result_sha256"]
    assert RESULT_MARKER in bytes(collected).decode("utf-8")


def test_list_shares_one_inline_budget_across_jobs(tmp_path):
    store, _ = _seed(tmp_path, 2, 150 * KIB)
    try:
        for scope in (None, PROJECT):
            reply = ControlDaemon._control_read(_ReadReceiver(store), "job.list", {"limit": 10},
                                                scoped_project_id=scope)
            jobs = reply["data"]["jobs"]
            assert len(jobs) == (3 if scope is None else 2)
            assert jobs[0] == store.job(jobs[0]["job_id"])
            assert jobs[0]["result"] is not None
            for item in jobs[1:]:
                assert item["result_available_via"] == "job.result.read"
                assert item["result_omitted"] and item["result_size_bytes"] > 150 * KIB
                original = store.job(item["job_id"])["operation"]
                assert item["operation"] == {**original, "result": None}
    finally:
        store.close()
