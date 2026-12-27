import pytest

from comsol_mcp._java_worker import RemoteJava
from tests.test_g3_w16 import STUDY_PATH, build_model, call, expect_error


@pytest.mark.parametrize("unknown", [False, True])
def test_stationary_create_only_reads_supported_step_signature(monkeypatch, unknown):
    model = build_model()
    steps = model.collections["study"].items["std1"].collections["feature"]
    calls = []

    class Worker:
        def _raise_if_operation_unknown(self): pass
        def _latch_operation_unknown(self, error): self.error = error

        generation = 19

        def submit(self, command, payload, **kwargs):
            calls.append((command, payload["method"], list(payload.get("args", []))))
            if unknown:
                return {"ok": False, "status": "FAILED", "execution_state_unknown": True, "generation": self.generation,
                        "failure": {"code": "EXECUTION_STATE_UNKNOWN", "message": "lost reply",
                                    "execution_state_unknown": True}}
            return {"ok": True, "status": "SUCCEEDED", "generation": self.generation, "result": "Stationary"}

    step = RemoteJava(Worker(), "step-handle", 19, "StudyFeature")
    original_get = steps.get
    monkeypatch.setattr(steps, "get", lambda tag: step if tag == "stat2" else original_get(tag))
    args = {"study": STUDY_PATH, "tag": "stat2", "type_id": "Stationary", "properties": {}}
    if unknown:
        expect_error("EXECUTION_STATE_UNKNOWN", call, "study.step_create", model, args)
    else:
        result = call("study.step_create", model, args)
        assert result["status"] == "APPLIED"
        assert result["type_readback"] == "Stationary"
    assert "stat2" in steps.items
    assert calls == [("call", "getType", [])]


@pytest.mark.parametrize("version,expected", [("6.3.0", False), ("6.4.0", True)])
def test_mesh_time_probe_respects_bound_runtime(monkeypatch, version, expected):
    from types import SimpleNamespace
    from comsol_mcp import _session_context, _g3_w16
    runtime = SimpleNamespace(comsol_version=version)
    monkeypatch.setattr(_session_context, "active_session_context", lambda: SimpleNamespace(runtime=runtime))
    seen = []
    def read(node, method):
        seen.append(method)
        return {"ok": True, "value": 37}
    monkeypatch.setattr(_g3_w16, "_common_call_probe", read)
    result = _g3_w16._probe_snapshot(object(), ("getNumElem", "buildTime"))
    assert ("buildTime" in seen) is expected
    assert result["values"]["getNumElem"] == 37
