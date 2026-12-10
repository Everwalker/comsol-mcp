"""Software-only checks for the original C binding on brokered session starts."""
from types import SimpleNamespace

import pytest

from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._windows_t037 import PROFILE_SCHEMA_V4, WindowsT037ProfileV2
from comsol_mcp import _windows_t037_qualification as qualification
from comsol_mcp import _windows_t037_qualification_run as qualification_run


def _fixture(tmp_path, monkeypatch, *, reused=False, changed_owner=False):
    daemon = object.__new__(ControlDaemon)
    host = SimpleNamespace(windows_isolation=SimpleNamespace(broker=object()))
    profile = WindowsT037ProfileV2(host, "1" * 64, {}, "fixture", wrapper_schema=PROFILE_SCHEMA_V4)
    daemon._windows_t037_profile = profile
    daemon._authorize_server_control = lambda _project: None
    daemon._require_t037_policy = lambda *_a, **_kw: None
    daemon._discard_empty_t037_session_factory = lambda _key: None
    daemon._timeouts = lambda _execution: {}
    daemon._start_session_mutation_record = lambda *_a, **_kw: None
    daemon._session_runtime_configs = {}
    daemon.project_authority = SimpleNamespace(get_project=lambda _id: {"workspace": str(tmp_path)})
    daemon._resolve_session_runtime = lambda runtime, *_a: SimpleNamespace(runtime_id=runtime)
    daemon._exception = lambda error: {"code": error.code}
    daemon._finish_session_start = lambda _record, result, state: (result, state)
    plan = SimpleNamespace(sha256="2" * 64)
    admission = SimpleNamespace(admission_id="admission-original")
    operation = SimpleNamespace(plan=plan, admission=admission,
                                enrollment=SimpleNamespace(daemon=daemon))
    live_c = SimpleNamespace(profile=profile, operation=operation, plan=plan)
    calls = []
    monkeypatch.setattr(qualification_run, "require_live_c", lambda owner, **kw:
                        calls.append((owner, kw)) or live_c)

    class Factory:
        def preflight(self):
            calls.append("preflight")
            raise ExecutionContractError("TEST_STOP", "stop before native launch")

    daemon._new_t037_session_factory = lambda *_a: Factory()
    owner = SimpleNamespace(live_c=object() if changed_owner else live_c, operation=operation)
    monkeypatch.setattr(qualification, "bind_project_factory", lambda *_a: owner)

    class Store:
        def begin(self, **kwargs):
            self.arguments = kwargs
            record = {"metadata": dict(kwargs["metadata"]), "operation_id": "operation-test",
                      "job_id": "job-test", "request_hash": kwargs["request_hash"]}
            if reused:
                record["result"] = {"cached": True}
            return record, reused

    daemon.store = Store()
    request = {"project_id": "project-test", "runtime_id": "runtime-test",
               "idempotency_key": "once", "request_id": "request-test"}
    return daemon, profile, live_c, calls, request


def test_brokered_session_records_original_qualification_before_factory_preflight(tmp_path, monkeypatch):
    daemon, profile, live_c, calls, request = _fixture(tmp_path, monkeypatch)
    result, state = daemon._dispatch_session_start(request, {})
    assert (result, state) == ({"code": "TEST_STOP"}, "FAILED")
    assert daemon.store.arguments["metadata"]["qualification_admission_id"] == "admission-original"
    assert calls == [(daemon, {"runtime_id": "runtime-test", "live": False}), "preflight"]
    assert live_c.profile is profile


def test_brokered_session_refuses_changed_live_owner_before_factory_preflight(tmp_path, monkeypatch):
    daemon, _profile, _live_c, calls, request = _fixture(tmp_path, monkeypatch, changed_owner=True)
    result, state = daemon._dispatch_session_start(request, {})
    assert (result, state) == ({"code": "T037_POLICY_UNVERIFIED"}, "FAILED")
    assert "preflight" not in calls


@pytest.mark.parametrize("field", ["profile", "plan", "plan_digest", "daemon", "admission"])
def test_capture_refuses_changed_original_qualification(tmp_path, monkeypatch, field):
    daemon, profile, live_c, _calls, _request = _fixture(tmp_path, monkeypatch)
    if field == "profile":
        live_c.profile = object()
    elif field == "plan":
        live_c.plan = object()
    elif field == "plan_digest":
        live_c.plan.sha256 = "forged"
    elif field == "daemon":
        live_c.operation.enrollment.daemon = object()
    else:
        live_c.operation.admission.admission_id = ""
    with pytest.raises(ExecutionContractError) as caught:
        daemon._capture_broker_qualification("runtime-test", profile)
    assert caught.value.code == "T037_POLICY_UNVERIFIED"
    assert caught.value.safe_retry is False


def test_brokered_reused_session_keeps_cached_result(tmp_path, monkeypatch):
    daemon, _profile, _live_c, calls, request = _fixture(tmp_path, monkeypatch, reused=True)
    assert daemon._dispatch_session_start(request, {}) == {"cached": True}
    assert "preflight" not in calls
