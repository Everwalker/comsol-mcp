"""Synthetic T35: a legacy oversized event preserves paging continuity.

The 4 MiB daemon cap is a proposed engineering limit, not a published MCP
contract. This tests only synthetic records; no real authority, transport,
concurrency, filesystem durability, SQLite C allocation or RSS is exercised.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest  # pyright: ignore[reportMissingImports]

from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._operation_store import OperationStore


PROJECT = 't35-prefix-before-oversize'


class _Receiver:
    def __init__(self, store: OperationStore) -> None:
        self.store = store

    @staticmethod
    def _error(code: str, message: str, **details: object) -> dict:
        return ControlDaemon._error(code, message, **details)


_LEGACY_JOB_ID = 't35-legacy-fixture-job'


def _legacy_event_store(path: Path, events: list[tuple[str, str]]) -> tuple[OperationStore, list[int]]:
    """Insert historical rows before the current store migration installs its trigger."""
    connection = sqlite3.connect(path)
    try:
        connection.execute('CREATE TABLE schema_meta(version INTEGER NOT NULL)')
        connection.execute('INSERT INTO schema_meta VALUES(1)')
        connection.execute(
            'CREATE TABLE job_events(id INTEGER PRIMARY KEY AUTOINCREMENT, '
            'job_id TEXT, event TEXT, metadata TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP)'
        )
        assert connection.execute("SELECT COUNT(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == 0
        ids = [connection.execute(
            'INSERT INTO job_events(job_id,event,metadata) VALUES(?,?,?)',
            (_LEGACY_JOB_ID, event, metadata),
        ).lastrowid for event, metadata in events]
        connection.commit()
    finally:
        connection.close()
    store = OperationStore(path)
    assert store.db.execute(
        "SELECT COUNT(*) FROM sqlite_schema WHERE type='trigger' AND name='job_events_job_log_bound_v1'"
    ).fetchone()[0] == 1
    return store, ids


def _bind_legacy_events(store: OperationStore, job_id: str, count: int) -> None:
    # Only the short synthetic owner is rebound; historical payloads predate migration.
    assert store.db.execute(
        'UPDATE job_events SET job_id=? WHERE job_id=?', (job_id, _LEGACY_JOB_ID),
    ).rowcount == count


def _begin_job(store: OperationStore) -> str:
    record, reused = store.begin(
        request_id='t35-prefix-request', idempotency_key='t35-prefix-key',
        request_hash='t35-prefix-hash', operation='job.synthetic-producer',
        metadata={'execution': {'project_id': PROJECT}},
    )
    assert not reused
    return record['job_id']


def _seed(store: OperationStore, *, big_size: int) -> tuple[str, int]:
    job_id = _begin_job(store)
    store.add_event(job_id, 'small-first', {'marker': 'first'})
    legacy_event = 'synthetic-oversize-' + 'x' * big_size
    store.add_event(job_id, legacy_event, {'marker': 'large'})
    legacy_id = store.db.execute('SELECT max(id) FROM job_events WHERE job_id=?', (job_id,)).fetchone()[0]
    store.add_event(job_id, 'small-last', {'marker': 'last'})
    return job_id, legacy_id


def _wire_bytes(job_id: str, events: list[dict], offset: int) -> int:
    return len(json.dumps({'success': True, 'data': {'job_id': job_id, 'events': events,
                          'next_offset': offset, 'next_cursor': str(offset)}}, allow_nan=False).encode('ascii'))


def test_t35_store_short_prefix_then_gap_and_suffix() -> None:
    store = OperationStore(':memory:')
    try:
        job_id, legacy_id = _seed(store, big_size=5000)
        raw_bytes = store.db.execute(
            'SELECT length(CAST(job_id AS BLOB))+length(CAST(event AS BLOB))+'
            'length(CAST(metadata AS BLOB))+length(CAST(created_at AS BLOB)) '
            'FROM job_events WHERE id=?', (legacy_id,),
        ).fetchone()[0]
        prefix = store.events(job_id, 0, 1)[0]
        suffix = store.events(job_id, 2, 1)[0]
        gap = {'record_type': 'event_gap', 'id': legacy_id, 'job_id': job_id,
               'complete': False, 'reason': 'row_exceeds_response_budget', 'stored_row_bytes': raw_bytes}
        budget = max(_wire_bytes(job_id, [prefix], 1), _wire_bytes(job_id, [gap], 2),
                     _wire_bytes(job_id, [suffix], 3))
        assert _wire_bytes(job_id, [prefix, gap], 2) > budget
        with store.job_log_read_snapshot(job_id, PROJECT, max_binding_bytes=4096) as bound:
            assert bound
            page = store.job_log_page_bounded(job_id, 0, 100, max_response_bytes=budget)
            assert page == [prefix]
            assert store.job_log_page_bounded(job_id, 1, 1, max_response_bytes=budget) == [gap]
            assert store.job_log_page_bounded(job_id, 2, 1, max_response_bytes=budget) == [suffix]
        assert not store.db.in_transaction
        assert store.db.execute('SELECT COUNT(*) FROM job_events WHERE job_id=?', (job_id,)).fetchone()[0] == 3
    finally:
        store.close()


def test_t35_scoped_daemon_returns_legacy_gap_and_suffix_without_echo(tmp_path: Path) -> None:
    legacy_event = 'synthetic-oversize-' + 'x' * (4 * 1024 * 1024)
    store, (_, legacy_id, _) = _legacy_event_store(tmp_path / 'legacy.sqlite3', [
        ('small-first', json.dumps({'marker': 'first'})),
        (legacy_event, json.dumps({'marker': 'large'})),
        ('small-last', json.dumps({'marker': 'last'})),
    ])
    try:
        job_id = _begin_job(store)
        _bind_legacy_events(store, job_id, 3)
        with pytest.raises(sqlite3.IntegrityError, match='bounded raw byte limit'):
            store.add_event(job_id, legacy_event, {'marker': 'large'})
        with pytest.raises(sqlite3.IntegrityError, match='bounded raw byte limit'):
            store.db.execute('INSERT INTO job_events(job_id,event,metadata) VALUES(?,?,?)',
                             (job_id, legacy_event, json.dumps({'marker': 'large'})))
        receiver = _Receiver(store)
        statements: list[str] = []
        store.db.set_trace_callback(statements.append)
        try:
            first = ControlDaemon._control_read(
                receiver, 'job_log', {'job_id': job_id, 'offset': 0, 'limit': 100},  # type: ignore[arg-type]
                scoped_project_id=PROJECT,
            )
            assert first['success'] is True
            assert first['data']['next_offset'] == 3
            first_row, gap, last_row = first['data']['events']
            assert first_row['event'] == 'small-first' and last_row['event'] == 'small-last'
            assert gap['record_type'] == 'event_gap' and gap['id'] == legacy_id
            assert gap['complete'] is False and gap['reason'] == 'legacy_row_exceeds_raw_row_bound'
            fetches = [s for s in statements if s.lstrip().upper().startswith('SELECT ID,JOB_ID,EVENT,METADATA,CREATED_AT FROM JOB_EVENTS')]
            assert len(fetches) == 2 and all(f'AND ID={legacy_id}' not in s.upper() for s in fetches)
            statements.clear()
            resumed = ControlDaemon._control_read(
                receiver, 'job_log', {'job_id': job_id, 'offset': 1, 'limit': 100},  # type: ignore[arg-type]
                scoped_project_id=PROJECT,
            )
            assert resumed['success'] is True and resumed['data']['next_offset'] == 3
            assert resumed['data']['events'] == [gap, last_row]
            assert 'synthetic-oversize-' not in str(resumed)
            fetches = [s for s in statements if s.lstrip().upper().startswith('SELECT ID,JOB_ID,EVENT,METADATA,CREATED_AT FROM JOB_EVENTS')]
            assert len(fetches) == 1 and f'AND ID={legacy_id}' not in fetches[0].upper()
        finally:
            store.db.set_trace_callback(None)
        assert store.db.execute('SELECT COUNT(*) FROM job_events WHERE job_id=?', (job_id,)).fetchone()[0] == 3
        assert not store.db.in_transaction
    finally:
        store.close()
