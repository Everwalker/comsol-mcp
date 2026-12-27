import pytest

from comsol_mcp import _lan_legacy as legacy
from comsol_mcp._execution_contract import ExecutionContractError


def test_private_temp_records_untouched_idle_locks_and_rechecks(monkeypatch, tmp_path):
    root = tmp_path / "comsol-mcp-user"
    workers = root / "worker-endpoints"
    workers.mkdir(parents=True)
    lock = workers / ("endpoint-" + "a"*64 + ".lock")
    lock.write_bytes(b"X")
    opened = []
    monkeypatch.setattr(legacy, "_exclusive_read", opened.append)
    config = {"roots": [str(root)], "identity": legacy.inventory([root])}
    legacy.verify(config)
    assert opened == [lock, lock] and lock.read_bytes() == b"X"
    monkeypatch.setattr(legacy, "_exclusive_read", lambda path: (_ for _ in ()).throw(PermissionError()))
    with pytest.raises(ExecutionContractError) as failed:
        legacy.verify(config)
    assert failed.value.code == "ENGINE_BUSY"
    monkeypatch.setattr(legacy, "_exclusive_read", opened.append)
    lock.unlink()
    with pytest.raises(ExecutionContractError):
        legacy.verify(config)
    (workers / "unknown.lock").touch()
    with pytest.raises(ValueError):
        legacy.inventory([root])


def test_inventory_rejects_link(tmp_path):
    root = tmp_path / "comsol-mcp-user"
    root.mkdir()
    (root / ("server-" + "a"*64 + ".lock")).symlink_to(tmp_path / "missing")
    with pytest.raises(ValueError):
        legacy.inventory([root])
