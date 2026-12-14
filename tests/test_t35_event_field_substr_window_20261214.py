"""T35 substr-fallback event-field paging (2026-12-14 rework, stdlib only).

Every page is served from its own authorized read snapshot, which is how the
project-scoped daemon calls OperationStore.job_event_field_page_bounded.  No part
of a value may be remembered between requests: SQLite cannot show that a digested
value is still current, because a same-connection ROLLBACK leaves total_changes
advanced while the stored bytes revert, and a commit by another connection is
invisible to an already open WAL snapshot.  The only change pinned here is the
fixed internal read batch on the stdlib path that has no incremental blob handle;
the page cap and every rejection code stay as they were, and the incremental blob
branch keeps its original page-sized reads.  Assertions count SQL round trips and
bytes; no wall-clock expectation appears anywhere.

Runtime:
    python -B -m unittest tests.test_t35_event_field_substr_window_20261214
"""
from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from comsol_mcp import _operation_store
from comsol_mcp._operation_store import (
    JOB_EVENT_FIELD_READ_MAX_PAGE_BYTES,
    JobEventFieldReadError,
    OperationStore,
)

SUBSTR_SQL_MARK = "substr(CAST(metadata AS BLOB)"
# The store takes the incremental blob branch whenever the stdlib connection
# factory exposes blobopen, so the substr fallback is only reachable on older
# stdlib builds.  Capability checks below follow that same rule.
SUBSTR_BRANCH_REACHABLE = not callable(getattr(sqlite3.Connection, "blobopen", None))


def _text(size: int) -> str:
    """ASCII text of an exact byte length; byte and char counts stay equal."""
    return "a" * size


class _FakeBlobHandle:
    """Enough of the sqlite3.blob protocol that the incremental branch uses.

    Only used to reach the branch stdlib 3.10 cannot reach, so the test can
    observe the read sizes the production code asks for.  The bytes still come
    from the same synthetic database row.
    """

    def __init__(self, data: bytes, sink=None):
        self.data = data
        self.position = 0
        self.sink = sink

    def __len__(self) -> int:
        return len(self.data)

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def read(self, length: int) -> bytes:
        if self.sink is not None:
            self.sink.append(length)
        chunk = self.data[self.position:self.position + length]
        self.position += len(chunk)
        return chunk


class _BlobopenProxy:
    """Connection view that exposes a read-only blob handle for one row.

    A fresh handle is returned for every blobopen call, which is what the real
    stdlib API does, and the requested read lengths are recorded.
    """

    def __init__(self, connection, sink):
        self._connection = connection
        self.sink = sink

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def blobopen(self, table, column, rowid, readonly=False):
        row = self._connection.execute(
            "SELECT " + column + " FROM " + table + " WHERE rowid=?", (rowid,)).fetchone()
        data = row[0] if row is not None else b""
        if isinstance(data, str):
            data = data.encode("utf-8")
        return _FakeBlobHandle(bytes(data), self.sink)


class SubstrWindowEventFieldTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db_path = Path(self.directory.name) / "substr-window.sqlite3"
        self.store = OperationStore(self.db_path)
        self.addCleanup(self.store.close)
        self.substr_window = _operation_store._JOB_EVENT_FIELD_SUBSTR_WINDOW_BYTES
        self._substr_reads = 0

    def tearDown(self):
        _operation_store._JOB_EVENT_FIELD_SUBSTR_WINDOW_BYTES = self.substr_window

    def _job(self) -> str:
        token = "t35sw-" + uuid4().hex[:12]
        job, reused = self.store.begin(
            request_id=token + "-req", idempotency_key=token + "-key",
            request_hash="h", operation="synthetic.history_fixture",
            metadata={"project_id": token, "execution": {"project_id": token}},
        )
        self.assertTrue(job)
        self.assertFalse(reused)
        return job["job_id"]

    def _event(self, job_id, value) -> int:
        if isinstance(value, (bytes, bytearray)):
            value = bytes(value)
        cursor = self.store.db.execute(
            "INSERT INTO job_events(job_id,event,metadata,created_at) VALUES(?,?,?,?)",
            (job_id, "FAILED", value, "2026-12-14T00:00:00Z"))
        return int(cursor.lastrowid)

    def _page(self, job_id, event_id, offset, limit, expected=None, field="metadata",
              count_substr=False):
        """One request: its own snapshot, exactly as the daemon does per call."""
        self._substr_reads = 0
        if count_substr:
            def trace(*args):
                if SUBSTR_SQL_MARK in str(args[0]):
                    self._substr_reads += 1
            self.store.db.set_trace_callback(trace)
        self.store.db.execute("BEGIN")
        try:
            return self.store.job_event_field_page_bounded(
                job_id, event_id, field, offset, limit, expected_sha256=expected)
        finally:
            if count_substr:
                self.store.db.set_trace_callback(None)
            self.store.db.execute("ROLLBACK")

    def _sweep(self, job_id, event_id, raw, limit=JOB_EVENT_FIELD_READ_MAX_PAGE_BYTES,
               count_substr=False):
        chunks, offset, expected, requests = [], 0, None, 0
        substr_reads = 0
        while True:
            page = self._page(job_id, event_id, offset, limit, expected,
                              count_substr=count_substr)
            if count_substr:
                substr_reads += self._substr_reads
            requests += 1
            expected = page["sha256"]
            chunks.append(page["chunk"])
            if page["complete"]:
                self.assertEqual(b"".join(chunks), raw)
                self.assertEqual(expected, hashlib.sha256(raw).hexdigest())
                return expected, (substr_reads if count_substr else requests), page
            self.assertFalse(page["complete"])
            offset = page["next_offset"]
            self.assertLess(offset, len(raw))

    def test_whole_value_digest_is_re_derived_for_every_request(self):
        raw = _text(1024 * 1024 + 1234).encode("utf-8")
        job_id = self._job()
        event_id = self._event(job_id, raw.decode("utf-8"))
        sha, requests, last = self._sweep(job_id, event_id, raw)
        self.assertEqual(last["byte_length"], len(raw))
        self.assertEqual(last["storage_type"], "text")
        self.assertEqual(last["database_encoding"], "UTF-8")
        self.assertGreater(requests, 1)
        # No cross-request field cache may exist on the shipped path.
        self.assertIsNone(getattr(self.store, "_event_field_index", None))
        self.assertNotIn("_event_field_index", vars(self.store))

    def test_same_connection_rollback_rejects_the_in_transaction_digest(self):
        base = _text(1024 * 1024 + 700)
        base_bytes = base.encode("utf-8")
        changed = base[:-32] + "Z" * 32
        changed_bytes = changed.encode("utf-8")
        self.assertEqual(len(changed_bytes), len(base_bytes))
        job_id = self._job()
        event_id = self._event(job_id, base)
        base_sha = hashlib.sha256(base_bytes).hexdigest()
        first = self._page(job_id, event_id, 0, 4096)
        self.assertEqual(first["sha256"], base_sha)
        self.store.db.execute("BEGIN")
        changes_inside = None
        try:
            self.store.db.execute("UPDATE job_events SET metadata=? WHERE id=?",
                                  (changed, event_id))
            mid = self.store.job_event_field_page_bounded(job_id, event_id, "metadata", 0, 4096)
            mid_sha = mid["sha256"]
            self.assertEqual(mid_sha, hashlib.sha256(changed_bytes).hexdigest())
            self.assertNotEqual(mid_sha, base_sha)
            changes_inside = self.store.db.total_changes
            self.store.db.execute("ROLLBACK")
        finally:
            if self.store.db.in_transaction:
                self.store.db.execute("ROLLBACK")
        self.assertIsNotNone(changes_inside)
        # total_changes stays advanced after ROLLBACK, so counter-only reuse
        # would keep serving the rolled-back digest.
        self.assertEqual(self.store.db.total_changes, changes_inside)
        with self.assertRaises(JobEventFieldReadError) as caught:
            self._page(job_id, event_id, 4096, 4096, mid_sha)
        self.assertEqual(caught.exception.code, "EVENT_FIELD_CHANGED")
        page = self._page(job_id, event_id, 4096, 4096, base_sha)
        self.assertEqual(page["chunk"], base_bytes[4096:8192])
        self.assertEqual(page["sha256"], base_sha)

    def test_other_connection_tail_write_keeps_snapshot_and_rejects_old_sha(self):
        base = _text(1024 * 1024 + 512)
        base_bytes = base.encode("utf-8")
        written = base[:-40] + "Y" * 40
        written_bytes = written.encode("utf-8")
        self.assertEqual(len(written_bytes), len(base_bytes))
        job_id = self._job()
        event_id = self._event(job_id, base)
        base_sha = hashlib.sha256(base_bytes).hexdigest()
        self.store.db.execute("BEGIN")
        try:
            first = self.store.job_event_field_page_bounded(
                job_id, event_id, "metadata", 0, 4096)
            self.assertEqual(first["sha256"], base_sha)
            writer = sqlite3.connect(self.db_path, isolation_level=None)
            try:
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("UPDATE job_events SET metadata=? WHERE id=?",
                         (written, event_id))
                writer.execute("COMMIT")
            finally:
                writer.close()
            chunks = [first["chunk"]]
            offset = first["next_offset"]
            expected = base_sha
            seen = 1
            while True:
                page = self.store.job_event_field_page_bounded(
                    job_id, event_id, "metadata", offset, 49152, expected_sha256=expected)
                chunks.append(page["chunk"])
                expected = page["sha256"]
                offset = page["next_offset"]
                seen += 1
                if page["complete"]:
                    break
            self.assertEqual(b"".join(chunks), base_bytes)
            self.assertEqual(expected, base_sha)
            self.assertGreater(seen, 1)
        finally:
            if self.store.db.in_transaction:
                self.store.db.execute("ROLLBACK")
        fresh = self._page(job_id, event_id, 0, 4096)
        self.assertEqual(fresh["sha256"], hashlib.sha256(written_bytes).hexdigest())
        with self.assertRaises(JobEventFieldReadError) as caught:
            self._page(job_id, event_id, 1024 * 1024, 4096, base_sha)
        self.assertEqual(caught.exception.code, "EVENT_FIELD_CHANGED")

    def test_batch_size_does_not_change_pages_or_rejections(self):
        raw = _text(3 * 1024 * 1024 + 999).encode("utf-8")
        job_id = self._job()
        event_id = self._event(job_id, raw.decode("utf-8"))
        references = None
        for window in (49152, 65536, 262144, 524288, 4 * 1024 * 1024):
            _operation_store._JOB_EVENT_FIELD_SUBSTR_WINDOW_BYTES = window
            sha, requests, last = self._sweep(job_id, event_id, raw)
            if references is None:
                references = (sha, last)
            self.assertEqual(sha, references[0])
            self.assertEqual(last["byte_length"], references[1]["byte_length"])
        _operation_store._JOB_EVENT_FIELD_SUBSTR_WINDOW_BYTES = self.substr_window
        with self.assertRaises(JobEventFieldReadError) as caught:
            self._page(job_id, event_id, len(raw) + 1, 64, references[0])
        self.assertEqual(caught.exception.code, "EVENT_OFFSET_OUT_OF_RANGE")
        exact = self._page(job_id, event_id, len(raw) - 8, 8, references[0])
        self.assertEqual(exact["chunk"], raw[-8:])
        self.assertTrue(exact["complete"])

    def test_blob_storage_nul_and_utf8_split_keep_projection(self):
        unit = "a" + chr(0xB5) + chr(0x4E00) + chr(0) + chr(0x1F9EA)
        text_value = unit * 20000
        raw = text_value.encode("utf-8")
        job_id = self._job()
        text_event = self._event(job_id, text_value)
        blob_event = self._event(job_id, raw)
        sha_text, _, page_text = self._sweep(job_id, text_event, raw, limit=4096)
        sha_blob, _, page_blob = self._sweep(job_id, blob_event, raw, limit=4096)
        self.assertEqual(sha_text, sha_blob)
        self.assertEqual(page_text["storage_type"], "text")
        self.assertEqual(page_blob["storage_type"], "blob")
        self.assertEqual(page_text["sha256"], hashlib.sha256(raw).hexdigest())
        split = self._page(job_id, text_event, 1, 3, sha_text)
        self.assertEqual(split["chunk"], raw[1:4])
        self.assertEqual(split["sha256"], sha_text)

    def test_small_and_sql_null_values_keep_codes(self):
        job_id = self._job()
        event_id = self._event(job_id, "tiny")
        page = self._page(job_id, event_id, 0, 4096)
        self.assertEqual(page["chunk"], b"tiny")
        self.assertTrue(page["complete"])
        self.store.db.execute("BEGIN IMMEDIATE")
        self.store.db.execute("UPDATE job_events SET metadata=NULL WHERE id=?", (event_id,))
        self.store.db.execute("COMMIT")
        null_page = self._page(job_id, event_id, 0, 4096)
        self.assertEqual(null_page["storage_type"], "null")
        self.assertTrue(null_page["is_sql_null"])
        self.assertEqual(null_page["sha256"], hashlib.sha256(b"").hexdigest())
        with self.assertRaises(JobEventFieldReadError) as caught:
            self._page(job_id, event_id, 1, 8, null_page["sha256"])
        self.assertEqual(caught.exception.code, "EVENT_OFFSET_OUT_OF_RANGE")

    @staticmethod
    def _page_count(size: int) -> int:
        return (size + JOB_EVENT_FIELD_READ_MAX_PAGE_BYTES - 1) // JOB_EVENT_FIELD_READ_MAX_PAGE_BYTES

    @unittest.skipUnless(SUBSTR_BRANCH_REACHABLE,
                         "stdlib provides blobopen, so the substr fallback is unreachable")
    def test_shipped_substr_window_cuts_sql_round_trips_per_page(self):
        raw = _text(262144 + 11).encode("utf-8")
        job_id = self._job()
        event_id = self._event(job_id, raw.decode("utf-8"))
        shipped_sha, shipped_reads, last = self._sweep(job_id, event_id, raw,
                                                       count_substr=True)
        self.assertEqual(last["byte_length"], len(raw))
        self.assertEqual(shipped_sha, hashlib.sha256(raw).hexdigest())
        # Exactly one substr call per fixed batch, with no extra probe reads.
        window = _operation_store._JOB_EVENT_FIELD_SUBSTR_WINDOW_BYTES
        expected_reads = self._page_count(len(raw)) * ((len(raw) + window - 1) // window)
        self.assertEqual(shipped_reads, expected_reads)
        # The historical page-sized batch, measured in this same process.
        _operation_store._JOB_EVENT_FIELD_SUBSTR_WINDOW_BYTES = JOB_EVENT_FIELD_READ_MAX_PAGE_BYTES
        old_sha, old_reads, _ = self._sweep(job_id, event_id, raw, count_substr=True)
        _operation_store._JOB_EVENT_FIELD_SUBSTR_WINDOW_BYTES = 4096
        small_sha, small_reads, _ = self._sweep(job_id, event_id, raw, count_substr=True)
        _operation_store._JOB_EVENT_FIELD_SUBSTR_WINDOW_BYTES = self.substr_window
        self.assertEqual(shipped_sha, old_sha)
        self.assertEqual(shipped_sha, small_sha)
        self.assertLess(shipped_reads, old_reads)
        self.assertLessEqual(shipped_reads * 4, old_reads)
        self.assertLessEqual(old_reads, small_reads)

    @unittest.skipUnless(SUBSTR_BRANCH_REACHABLE,
                         "stdlib provides blobopen, so the substr fallback is unreachable")
    def test_substr_window_leaves_pages_and_eof_codes_identical(self):
        # Kept below JOB_EVENT_MAX_ROW_BYTES: the production bound trigger
        # rejects a larger event row at INSERT time.
        raw = _text(3 * 1024 * 1024 + 777).encode("utf-8")
        job_id = self._job()
        event_id = self._event(job_id, raw.decode("utf-8"))
        sha_a, reads_a, last_a = self._sweep(job_id, event_id, raw, count_substr=True)
        _operation_store._JOB_EVENT_FIELD_SUBSTR_WINDOW_BYTES = 4096
        sha_b, reads_b, last_b = self._sweep(job_id, event_id, raw, count_substr=True)
        _operation_store._JOB_EVENT_FIELD_SUBSTR_WINDOW_BYTES = self.substr_window
        self.assertEqual(sha_a, sha_b)
        self.assertEqual(last_a["sha256"], last_b["sha256"])
        self.assertEqual(last_a["byte_length"], last_b["byte_length"])
        self.assertLess(reads_a, reads_b)
        tail = self._page(job_id, event_id, len(raw) - 4096, 4096, sha_a)
        self.assertEqual(tail["chunk"], raw[-4096:])
        self.assertTrue(tail["complete"])
        with self.assertRaises(JobEventFieldReadError) as caught:
            self._page(job_id, event_id, len(raw) + 1, 64, sha_a)
        self.assertEqual(caught.exception.code, "EVENT_OFFSET_OUT_OF_RANGE")

    def test_incremental_blob_branch_keeps_page_sized_reads(self):
        raw = _text(200000).encode("utf-8")
        job_id = self._job()
        event_id = self._event(job_id, raw.decode("utf-8"))
        row = self.store.db.execute(
            "SELECT rowid FROM job_events WHERE job_id=? AND id=?",
            (job_id, event_id)).fetchone()
        rowid = int(row[0])
        read_sizes = []
        self.store.db = _BlobopenProxy(self.store.db, read_sizes)
        try:
            sha, requests, last = self._sweep(job_id, event_id, raw)
        finally:
            self.store.db = self.store.db._connection
        self.assertEqual(sha, hashlib.sha256(raw).hexdigest())
        self.assertEqual(last["byte_length"], len(raw))
        self.assertGreater(requests, 1)
        # The blob branch still asks for at most one capped page per read, so
        # the substr batch change must not leak into it.
        self.assertGreater(len(read_sizes), 1)
        for length in read_sizes:
            self.assertLessEqual(length, JOB_EVENT_FIELD_READ_MAX_PAGE_BYTES)


if __name__ == "__main__":
    unittest.main()
