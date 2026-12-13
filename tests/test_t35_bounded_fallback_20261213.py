"""T35 fallback-path result projection contracts (2026-12-13 bounded fallback round).

These tests pin the error projection of the Python 3.10 (no Connection.blobopen)
bounded result reader and its 3.12 forced-fallback simulation:

- stored TEXT results with invalid UTF-8 must project RESULT_INVALID_UTF8,
  never leak a raw sqlite3.OperationalError from SQLite/Python TEXT conversion;
- raw-NUL TEXT results keep RESULT_INVALID_JSON;
- valid multi-byte TEXT and BLOB results still reassemble byte-exactly across
  reader blocks with stable page digests and offsets.

All rows are synthetic and fresh.  RSS/bounded-memory assertions intentionally
do not live here: the 3.10 SQL fallback remains unbounded on large values (an
open T35 defect recorded in the private 2026-12-13 reports), and repo tests must
not fake green or keep a permanent red.  Run on real 3.10 with:
    python -B -m unittest tests.test_t35_bounded_fallback_20261213 -v
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import unittest

from comsol_mcp._operation_store import (
    JobResultReadError,
    OperationStore,
    _JOB_RESULT_READ_BLOCK_BYTES,
)


class _WithoutBlobopen:
    """Hide Connection.blobopen so 3.12 exercises the 3.10 fallback branch."""

    def __init__(self, connection):
        self._connection = connection

    def __getattr__(self, name):
        if name == "blobopen":
            raise AttributeError(name)
        return getattr(self._connection, name)


class FallbackResultProjectionTests(unittest.TestCase):
    def _store(self, *, fallback: bool):
        if fallback and not hasattr(sqlite3.Connection, "blobopen"):
            self.skipTest("native path already lacks blobopen; duplicate case")
        store = OperationStore(":memory:")
        self.addCleanup(store.close)
        job, reused = store.begin(
            request_id=f"t35-bf-{id(self)}", idempotency_key=f"t35-bf-k-{id(self)}",
            request_hash="h", operation="synthetic",
            metadata={"project_id": "t35-bf", "execution": {"project_id": "t35-bf"}},
        )
        self.assertFalse(reused)
        store.finish(job["operation_id"], status="SUCCEEDED", result={"ok": True})
        if fallback:
            store.db = _WithoutBlobopen(store.db)
        return store, job

    def _set_result_sql(self, store, job, sql_value, params=()):
        cursor = store.db.execute(
            "UPDATE operations SET result=" + sql_value + " WHERE operation_id=?",
            (*params, job["operation_id"]),
        )
        self.assertEqual(cursor.rowcount, 1)

    def _read_pages(self, store, job, *, limit=1024):
        """Read every page inside one explicit snapshot; return joined bytes+sha."""
        store.db.execute("BEGIN")
        try:
            first = store.job_result_page_bounded(job["job_id"], offset=0, limit=limit)
            self.assertIsNotNone(first)
            chunks = [first["chunk"]]
            digest = first["result_sha256"]
            offset = first["next_offset"]
            while offset < first["total_bytes"]:
                page = store.job_result_page_bounded(
                    job["job_id"], offset=offset, limit=limit, expected_sha256=digest,
                )
                chunks.append(page["chunk"])
                offset = page["next_offset"]
            self.assertTrue(first["complete"] if len(chunks) == 1 else page["complete"])
            return b"".join(chunks), digest, first["total_bytes"]
        finally:
            store.db.execute("ROLLBACK")

    def _expect_code(self, store, job, code):
        store.db.execute("BEGIN")
        try:
            with self.assertRaises(JobResultReadError) as refused:
                store.job_result_page_bounded(job["job_id"], offset=0, limit=1024)
            self.assertEqual(refused.exception.code, code)
        finally:
            store.db.execute("ROLLBACK")

    # --- error projection ----------------------------------------------------

    def test_invalid_utf8_small_projects_result_invalid_utf8(self):
        for fallback in (True, False):
            with self.subTest(fallback=fallback):
                store, job = self._store(fallback=fallback)
                self._set_result_sql(store, job, "CAST(x'41ff4280434480' AS TEXT)")
                self.assertEqual(
                    store.db.execute("SELECT typeof(result) FROM operations").fetchone()[0],
                    "text",
                )
                self._expect_code(store, job, "RESULT_INVALID_UTF8")

    def test_invalid_utf8_beyond_first_block_projects_result_invalid_utf8(self):
        filler = "a" * (2 * _JOB_RESULT_READ_BLOCK_BYTES)
        for fallback in (True, False):
            with self.subTest(fallback=fallback):
                store, job = self._store(fallback=fallback)
                # TEXT || BLOB yields BLOB bytes; the outer CAST tags the exact
                # concatenated bytes as TEXT, including a trailing invalid byte.
                self._set_result_sql(store, job, "CAST(? || x'41ff42' AS TEXT)", (filler,))
                self.assertEqual(
                    store.db.execute("SELECT typeof(result) FROM operations").fetchone()[0],
                    "text",
                )
                self._expect_code(store, job, "RESULT_INVALID_UTF8")

    def test_raw_nul_text_variants_keep_result_invalid_json(self):
        for raw_sql in ("CAST(x'00' AS TEXT)", "CAST(x'007b7d' AS TEXT)",
                        "CAST(x'7b7d00' AS TEXT)", "CAST(x'610062' AS TEXT)"):
            for fallback in (True, False):
                with self.subTest(raw_sql=raw_sql, fallback=fallback):
                    store, job = self._store(fallback=fallback)
                    self._set_result_sql(store, job, raw_sql)
                    self._expect_code(store, job, "RESULT_INVALID_JSON")

    # --- byte-exact reassembly (no regression from the projection fix) -------

    def test_multibyte_text_reassembles_byte_exact_across_blocks(self):
        text = ("日🙂x" * 30000)  # 3-byte and 4-byte code units crossing blocks
        expected = text.encode("utf-8")
        for fallback in (True, False):
            with self.subTest(fallback=fallback):
                store, job = self._store(fallback=fallback)
                self._set_result_sql(store, job, "?", (text,))
                joined, digest, total = self._read_pages(store, job)
                self.assertEqual(total, len(expected))
                self.assertEqual(joined, expected)
                self.assertEqual(digest, hashlib.sha256(expected).hexdigest())

    def test_blob_result_reassembles_byte_exact_across_blocks(self):
        payload = bytes(33 + b % 90 for b in range(1024)) * 100  # 102400 valid-UTF-8 bytes;
        # the published reader requires UTF-8 JSON evidence bytes even for BLOB storage
        for fallback in (True, False):
            with self.subTest(fallback=fallback):
                store, job = self._store(fallback=fallback)
                self._set_result_sql(store, job, "?", (payload,))
                self.assertEqual(
                    store.db.execute("SELECT typeof(result) FROM operations").fetchone()[0],
                    "blob",
                )
                joined, digest, total = self._read_pages(store, job)
                self.assertEqual(total, len(payload))
                self.assertEqual(joined, payload)
                self.assertEqual(digest, hashlib.sha256(payload).hexdigest())

    def test_terminal_projection_still_json_decodes_after_multibyte_pages(self):
        text = json.dumps({"ok": True, "note": "×日🙂" * 40000})
        for fallback in (True, False):
            with self.subTest(fallback=fallback):
                store, job = self._store(fallback=fallback)
                self._set_result_sql(store, job, "?", (text,))
                joined, _, _ = self._read_pages(store, job, limit=49152)
                self.assertEqual(json.loads(joined.decode("utf-8")), json.loads(text))


if __name__ == "__main__":
    unittest.main()

