"""Synthetic log pages with mixed wire sizes."""
from comsol_mcp._operation_store import OperationStore


def test_large_middle_event_gets_its_own_page():
    store = OperationStore(":memory:")
    try:
        job, _ = store.begin(request_id="r", idempotency_key="k", request_hash="h",
                             operation="synthetic", metadata={"project_id": "p"})
        key = job["job_id"]
        for message in ("a", "x" * 1500000, "界" * 100000, "界" * 100000, "z"):
            store.add_event(key, "event", {"message": message})
        with store.job_log_read_snapshot(key, "p", max_binding_bytes=4096) as bound:
            assert bound
            def read(offset, **kwargs):
                return store.job_log_page_bounded(
                    key, offset, 10, max_response_bytes=4 * 1024**2, **kwargs)

            expected = read(0)
            assert len(expected) == 5
            rows = []
            for count in (1, 1, 1, 2, 0):
                page = read(len(rows), soft_response_bytes=1024**2)
                assert len(page) == count
                rows.extend(page)
            assert rows == expected
            assert rows[1]["metadata"]["message"] == "x" * 1500000
    finally:
        store.db.close()
