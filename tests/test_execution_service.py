import hashlib

import pytest

from comsol_mcp._execution_contract import ExecutionContractError, SessionLedger
from comsol_mcp._execution_service import ExecutionService


class Adapter:
    def __init__(self):
        self.counter = 0
        self.fingerprint = "one"
        self.fingerprint_components = None

    def model_snapshot(self, _tag):
        result = {"model_tag": _tag, "server_instance_id": "srv", "external_event_counter": self.counter, "fingerprint": self.fingerprint}
        if self.fingerprint_components is not None:
            result["fingerprint_components"] = self.fingerprint_components
        return result


def service(tmp_path, adapter=None):
    adapter = adapter or Adapter()
    value = ExecutionService(SessionLedger("session", "srv"), adapter, project_root=tmp_path)
    ref = value.bind_model("model")
    return value, adapter, ref["execution"]["model_ref"]


def _ref(mapping):
    from comsol_mcp._execution_contract import model_ref_from_mapping
    return model_ref_from_mapping(mapping)


def _valid_v1_components():
    components = {
        "schema_version": 1,
        "tag": "model",
        "label": "Fixture model",
        "file_path": "/tmp/fixture.mph",
        "time_modified_epoch_ms": 123,
        "parameters": [{"name": "alpha", "expression": "1"}],
    }
    source = "model\x00Fixture model\x00/tmp/fixture.mph\x00123\x00alpha=1\x00"
    return components, hashlib.sha256(source.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("operation", ["inspect_evidence", "reconcile"])
@pytest.mark.parametrize("with_v1_components", [False, True])
def test_snapshot_coverage_reflects_validated_fingerprint_components(
        tmp_path, operation, with_v1_components):
    adapter = Adapter()
    if with_v1_components:
        adapter.fingerprint_components, adapter.fingerprint = _valid_v1_components()
    value, _adapter, mapping = service(tmp_path, adapter)
    result = getattr(value, operation)(_ref(mapping))
    snapshot = result["model_snapshot"]

    assert snapshot["coverage"] == (
        "tag+label+file_path+time_modified+parameters" if with_v1_components else "UNKNOWN"
    )
    assert snapshot["cas_guarantee"] == "NONE"
    assert snapshot["fingerprint_components_status"] == (
        "AVAILABLE_V1" if with_v1_components else "UNAVAILABLE_LEGACY"
    )
    assert ("fingerprint_components" in snapshot) is with_v1_components
    assert result["execution"]["revision"] == 0
    assert result["execution"]["dirty"] is False


def test_service_conflict_prevents_callback_before_write(tmp_path):
    value, adapter, mapping = service(tmp_path)
    called = []
    adapter.counter = 1
    adapter.fingerprint = "desktop-change"
    with pytest.raises(ExecutionContractError, match="external"):
        value.execute_legacy("set_parameters", lambda args: called.append(args), {}, model_ref=_ref(mapping), expected_revision=0)
    assert called == []


def test_service_reconcile_invalidates_old_revision_then_executes(tmp_path):
    value, adapter, mapping = service(tmp_path)
    ref = _ref(mapping)
    adapter.counter, adapter.fingerprint = 1, "desktop-change"
    reconciled = value.reconcile(ref)
    assert reconciled["execution"]["revision"] == 1
    with pytest.raises(ExecutionContractError, match="expected_revision"):
        value.execute_legacy("set_parameters", lambda args: args, {}, model_ref=ref, expected_revision=0)
    result = value.execute_legacy("set_parameters", lambda args: {"success": True, "data": {"ok": args == {"x": 1}}}, {"x": 1}, model_ref=ref, expected_revision=1)
    assert result["data"] == {"ok": True}
    assert result["execution"]["revision"] == 2


def test_service_paths_are_canonicalized_before_callback(tmp_path):
    value, _adapter, mapping = service(tmp_path)
    seen = {}
    value.execute_legacy("save_model", lambda args: (seen.update(args) or {"success": True}), {"path": "output/a.mph"}, model_ref=_ref(mapping), expected_revision=0, path_parameters=("path",))
    assert seen["path"].startswith(str(tmp_path))


def test_service_unbound_create_is_permitted_but_unbound_write_is_not(tmp_path):
    value, _adapter, _mapping = service(tmp_path)
    assert value.execute_legacy("model_create", lambda args: {"success": True, "data": "created"})["data"] == "created"
    with pytest.raises(ExecutionContractError, match="selected model_ref"):
        value.execute_legacy("set_parameters", lambda args: args)


def test_service_rejects_adapter_snapshot_for_a_different_selected_model(tmp_path):
    value, adapter, mapping = service(tmp_path)
    original = adapter.model_snapshot
    adapter.model_snapshot = lambda tag: {**original(tag), "model_tag": "another-model"}
    with pytest.raises(ExecutionContractError, match="different model tag"):
        value.execute_legacy("get_parameters", lambda args: args, model_ref=_ref(mapping))


def test_false_legacy_envelope_is_not_promoted_to_success(tmp_path):
    value, _adapter, mapping = service(tmp_path)
    result = value.execute_legacy("set_parameters", lambda args: '{"success": false, "status": "partial", "error": "cleanup failed"}', {}, model_ref=_ref(mapping), expected_revision=0)
    assert result["success"] is False
    assert result["data"]["partial_change"] is True


def test_post_snapshot_failure_releases_ticket_and_marks_unknown(tmp_path):
    value, adapter, mapping = service(tmp_path)
    calls = 0
    original = adapter.model_snapshot
    def unstable(tag):
        nonlocal calls
        calls += 1
        if calls > 1: raise RuntimeError("worker lost")
        return original(tag)
    adapter.model_snapshot = unstable
    with pytest.raises(ExecutionContractError, match="post-execution"):
        value.execute_legacy("set_parameters", lambda args: {"success": True, "data": args}, {}, model_ref=_ref(mapping), expected_revision=0)
    # The ticket was released; the dirty state blocks a fresh write rather than
    # reporting ENGINE_BUSY forever.
    with pytest.raises(ExecutionContractError, match="external|fingerprint"):
        value.ledger.begin_write("set_parameters", {}, _ref(mapping), 1, fingerprint="one")


def test_callback_exception_persists_bound_unknown_state_and_evidence(tmp_path):
    from comsol_mcp._execution_service import exception_execution_evidence

    value, _adapter, mapping = service(tmp_path)
    events = []
    value.on_state_change = events.append
    def callback(_args):
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "worker reply ambiguous")
    with pytest.raises(ExecutionContractError) as raised:
        value.execute_legacy("set_parameters", callback, {}, model_ref=_ref(mapping), expected_revision=0)
    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    evidence = exception_execution_evidence(raised.value, value, mapping)
    assert (evidence["model_ref"], evidence["revision"], evidence["dirty"]) == (mapping, 1, True)
    assert events[-1]["state"] == "unknown"
    assert events[-1]["revision"] == 1 and events[-1]["dirty"] is True
    state = value.ledger._state_for(_ref(mapping))
    assert state.active_operation_id is None and state.fingerprint is None
    assert exception_execution_evidence(raised.value, value, {**mapping, "model_tag": "other"}) is None


def test_unknown_state_persistence_failure_does_not_fabricate_evidence(tmp_path):
    from comsol_mcp._execution_service import exception_execution_evidence

    value, _adapter, mapping = service(tmp_path)
    def persist(event):
        if event["state"] == "unknown":
            raise OSError("synthetic persistence failure")
    value.on_state_change = persist
    def callback(_args):
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "ambiguous reply")
    with pytest.raises(ExecutionContractError) as raised:
        value.execute_legacy("set_parameters", callback, {}, model_ref=_ref(mapping), expected_revision=0)
    assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
    assert raised.value.details["persistence_error_type"] == "OSError"
    assert exception_execution_evidence(raised.value, value, mapping) is None
    assert value.ledger._state_for(_ref(mapping)).dirty is True


class SnapshotRecordingAdapter(Adapter):
    def __init__(self):
        super().__init__()
        self.snapshot_calls = []

    def model_snapshot(self, tag):
        self.snapshot_calls.append(tag)
        return super().model_snapshot(tag)


@pytest.mark.parametrize(
    "witness",
    [
        pytest.param(
            {
                "mutation_issued": False,
                "engine_calls": 0,
                "mutation_method": None,
                "methods": [],
                "dispatches": [],
                "unknown_worker_replies": 1,
                "active_worker_requests": [],
            },
            id="unknown-worker-reply",
        ),
        pytest.param(
            {
                "mutation_issued": False,
                "engine_calls": 0,
                "mutation_method": None,
                "methods": [],
                "dispatches": [],
                "unknown_worker_replies": 0,
                "active_worker_requests": ["synthetic-request"],
            },
            id="active-worker-request",
        ),
        pytest.param(
            {
                "mutation_issued": False,
                "engine_calls": 1,
                "mutation_method": None,
                "methods": ["set"],
                "dispatches": [
                    {
                        "command": "call",
                        "method": "set",
                        "args_count": 2,
                        "is_mutation": False,
                    }
                ],
            },
            id="contradictory-read-only-dispatch",
        ),
        pytest.param(
            {
                "mutation_issued": False,
                "engine_calls": 1,
                "mutation_method": None,
                "methods": [],
                "dispatches": [{"is_mutation": False}],
            },
            id="incomplete-read-only-dispatch",
        ),
    ],
)
def test_execute_legacy_raw_unresolved_witness_is_unknown_without_post_callback_snapshot(
        tmp_path, witness):
    value, adapter, mapping = service(tmp_path, SnapshotRecordingAdapter())
    adapter.snapshot_calls.clear()
    snapshots_seen_by_callback = []
    raw_envelope = {
        "operation": "set_parameters",
        "success": False,
        "status": "FAILED",
        "data": {},
        "witness": witness,
    }

    def callback(_args):
        snapshots_seen_by_callback.append(len(adapter.snapshot_calls))
        return raw_envelope

    result = value.execute_legacy(
        "set_parameters", callback, {}, model_ref=_ref(mapping), expected_revision=0,
    )

    # One pre-dispatch snapshot is expected; no new engine snapshot may follow
    # the callback's unresolved raw Worker witness.
    assert snapshots_seen_by_callback == [1]
    assert adapter.snapshot_calls == ["model"]
    assert result["success"] is False
    assert result["data"]["execution_state_unknown"] is True
    assert result["data"]["verified_outcome"] == "unknown"
    assert result["execution"]["dirty"] is True
    assert result["execution"]["revision"] == 1
    assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["error"]["safe_retry"] is False
    state = value.ledger._state_for(_ref(mapping))
    assert state.dirty is True and state.revision == 1 and state.fingerprint is None


def test_execute_legacy_raw_unknown_witness_precedes_surface_success(tmp_path):
    value, adapter, mapping = service(tmp_path, SnapshotRecordingAdapter())
    adapter.snapshot_calls.clear()
    snapshots_seen_by_callback = []
    raw_envelope = {
        "operation": "set_parameters",
        "success": True,
        "data": {"accepted": True},
        "witness": {
            "mutation_issued": False,
            "engine_calls": 0,
            "mutation_method": None,
            "methods": [],
            "dispatches": [],
            "unknown_worker_replies": 1,
            "active_worker_requests": [],
        },
    }

    def callback(_args):
        snapshots_seen_by_callback.append(len(adapter.snapshot_calls))
        return raw_envelope

    result = value.execute_legacy(
        "set_parameters", callback, {}, model_ref=_ref(mapping), expected_revision=0,
    )

    assert snapshots_seen_by_callback == [1]
    assert adapter.snapshot_calls == ["model"]
    assert result["success"] is False
    assert result["data"]["execution_state_unknown"] is True
    assert result["execution"]["dirty"] is True
    assert result["execution"]["revision"] == 1
    assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["error"]["safe_retry"] is False


def test_execute_legacy_read_only_failure_remains_clean(tmp_path):
    value, adapter, mapping = service(tmp_path, SnapshotRecordingAdapter())
    adapter.snapshot_calls.clear()
    snapshots_seen_by_callback = []
    raw_envelope = {
        "operation": "get_parameters",
        "success": False,
        "status": "FAILED",
        "data": {},
        "error": {
            "code": "READ_FAILED",
            "message": "the read failed cleanly",
            "safe_retry": False,
        },
    }

    def callback(_args):
        snapshots_seen_by_callback.append(len(adapter.snapshot_calls))
        return raw_envelope

    result = value.execute_legacy(
        "get_parameters", callback, {}, model_ref=_ref(mapping),
    )

    assert snapshots_seen_by_callback == [1]
    assert adapter.snapshot_calls == ["model"]
    assert result["success"] is False
    assert result["error"]["code"] == "READ_FAILED"
    assert result["data"].get("execution_state_unknown", False) is False
    assert result["execution"]["dirty"] is False
    assert result["execution"]["revision"] == 0
    state = value.ledger._state_for(_ref(mapping))
    assert state.dirty is False and state.revision == 0 and state.fingerprint == "one"


def test_execute_legacy_complete_read_only_witness_remains_failed(tmp_path):
    value, adapter, mapping = service(tmp_path, SnapshotRecordingAdapter())
    adapter.snapshot_calls.clear()
    raw_envelope = {
        "operation": "set_parameters",
        "success": False,
        "status": "FAILED",
        "data": {},
        "witness": {
            "mutation_issued": False,
            "engine_calls": 1,
            "mutation_method": None,
            "methods": ["tags"],
            "dispatches": [{
                "command": "call", "method": "tags", "args_count": 0,
                "receiver": "synthetic", "is_mutation": False,
            }],
            "unknown_worker_replies": 0,
            "active_worker_requests": [],
        },
    }

    result = value.execute_legacy(
        "set_parameters", lambda _args: raw_envelope, {},
        model_ref=_ref(mapping), expected_revision=0,
    )

    assert adapter.snapshot_calls == ["model", "model"]
    assert result["success"] is False
    assert result["data"]["verified_outcome"] == "failed"
    assert result["data"]["execution_state_unknown"] is False
    assert result["execution"]["dirty"] is False
    assert result["execution"]["revision"] == 0
    state = value.ledger._state_for(_ref(mapping))
    assert state.dirty is False and state.revision == 0 and state.fingerprint == "one"


@pytest.mark.parametrize(
    "witness_case",
    ["unresolved_reply", "active_request", "mutation_failed_callback"],
)
def test_r39_5_get_parameters_live_witness_freezes_inspect_state(tmp_path, witness_case):
    from comsol_mcp._domain_outcome import current_witness, record_engine_method

    value, _adapter, mapping = service(tmp_path)
    ref = _ref(mapping)
    callback_witnesses = []
    callback_envelopes = []

    def callback(_args):
        witness = current_witness()
        assert witness is not None
        callback_witnesses.append(witness)
        if witness_case == "unresolved_reply":
            witness.unknown_worker_replies = 1
            envelope = {
                "success": True,
                "data": {"message": "synthetic callback omitted live witness"},
            }
        elif witness_case == "active_request":
            witness.active_worker_requests.add("synthetic-pending-request")
            envelope = {
                "success": True,
                "data": {"message": "synthetic callback omitted live witness"},
            }
        else:
            record_engine_method("set", "x", 1, command="call", receiver="synthetic")
            envelope = {
                "success": False,
                "data": {"message": "synthetic mutation callback failure"},
            }
        assert "witness" not in envelope
        callback_envelopes.append(envelope)
        return envelope

    result = value.execute_legacy("get_parameters", callback, {}, model_ref=ref)

    assert len(callback_witnesses) == 1
    assert len(callback_envelopes) == 1
    assert "witness" not in callback_envelopes[0]
    live_witness = callback_witnesses[0]
    if witness_case == "unresolved_reply":
        assert live_witness.unknown_worker_replies == 1
    elif witness_case == "active_request":
        assert live_witness.active_worker_requests == {"synthetic-pending-request"}
    else:
        assert live_witness.mutation_issued is True
        assert live_witness.first_mutation == "set"

    assert result["success"] is False
    assert result.get("error") is not None
    assert result["execution"]["dirty"] is True
    assert result["execution"]["revision"] == 0
    state = value.ledger._state_for(ref)
    assert state.dirty is True
    assert state.revision == 0
    assert state.fingerprint is None

    write_callbacks = []
    with pytest.raises(ExecutionContractError, match="external|reconciliation"):
        value.execute_legacy(
            "set_parameters",
            lambda args: write_callbacks.append(args) or {"success": True, "data": {}},
            {"x": "2"},
            model_ref=ref,
            expected_revision=0,
        )
    assert write_callbacks == []


def test_r39_5_successful_get_parameters_read_remains_clean(tmp_path):
    value, _adapter, mapping = service(tmp_path)

    result = value.execute_legacy(
        "get_parameters",
        lambda _args: {"success": True, "data": {"parameters": []}},
        {},
        model_ref=_ref(mapping),
    )

    assert result["success"] is True
    assert result["error"] is None
    assert result["execution"]["dirty"] is False
    assert result["execution"]["revision"] == 0
    state = value.ledger._state_for(_ref(mapping))
    assert state.dirty is False
    assert state.revision == 0
    assert state.fingerprint == "one"


# --- Fix 14.10B (R42-2/R42-3): returned inspect UNKNOWN is explicit,
# supersedes stale callback error claims, and persists the frozen state.


@pytest.mark.parametrize("witness_case", ["active_request", "unresolved_reply"])
def test_r42_2_live_unknown_supersedes_contradictory_engine_busy_read(tmp_path, witness_case):
    """A completed inspect callback cannot out-classify the live witness.

    Both the active and unresolved live-witness variants previously returned
    the callback's superficially pre-dispatch ENGINE_BUSY error with
    safe_retry=true while the ledger was already dirty, letting the control
    daemon persist a definite FAILED retryable job.
    """
    from comsol_mcp._domain_outcome import current_witness

    value, _adapter, mapping = service(tmp_path)
    ref = _ref(mapping)
    events = []
    value.on_state_change = events.append
    published = []

    def callback(_args):
        witness = current_witness()
        assert witness is not None
        if witness_case == "active_request":
            witness.active_worker_requests.add("synthetic-pending-request")
        else:
            witness.unknown_worker_replies += 1
        envelope = {
            "success": False,
            "data": {"message": "synthetic refusal"},
            "error": {"code": "ENGINE_BUSY", "message": "synthetic pre-dispatch refusal",
                      "safe_retry": True},
        }
        published.append(envelope)
        return envelope

    result = value.execute_legacy("get_parameters", callback, {}, model_ref=ref)

    assert result["success"] is False
    assert result["status"] == "UNKNOWN"
    assert result["execution_state_unknown"] is True
    assert result["safe_retry"] is False
    assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["error"]["execution_state_unknown"] is True
    assert result["error"]["safe_retry"] is False
    # The stale claim is preserved as cause evidence, not published as the
    # envelope's decision.
    assert result["error"]["details"]["cause"] == {
        "code": "ENGINE_BUSY", "message": "synthetic pre-dispatch refusal", "safe_retry": True}
    assert result["data"]["status"] == "UNKNOWN"
    assert result["data"]["execution_state_unknown"] is True
    assert result["data"]["safe_retry"] is False
    assert result["data"]["error_code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["data"]["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["data"]["error"]["execution_state_unknown"] is True
    assert result["data"]["error"]["safe_retry"] is False
    assert result["data"]["verified_outcome"] == "unknown"
    assert result["execution"]["dirty"] is True
    assert result["execution"]["revision"] == 0
    assert published[0]["error"]["safe_retry"] is True  # callback-owned mapping unmoved
    state = value.ledger._state_for(ref)
    assert state.dirty is True and state.fingerprint is None
    assert events and events[-1]["state"] == "unknown" and events[-1]["dirty"] is True
    with pytest.raises(ExecutionContractError, match="reconciliation"):
        value.execute_legacy(
            "set_parameters", lambda args: {"success": True, "data": {}}, {"x": "2"},
            model_ref=ref, expected_revision=0,
        )


def test_r42_2_read_unknown_replaces_data_error_with_structured_record(tmp_path):
    from comsol_mcp._domain_outcome import current_witness

    value, _adapter, mapping = service(tmp_path)
    stale_error = {"code": "ENGINE_BUSY", "message": "synthetic refusal", "safe_retry": True}

    def callback(_args):
        current_witness().unknown_worker_replies += 1
        return {"success": False, "data": {"error": stale_error}}

    result = value.execute_legacy("get_parameters", callback, {}, model_ref=_ref(mapping))

    assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["error"]["safe_retry"] is False
    assert result["data"]["error"] == {
        "code": "EXECUTION_STATE_UNKNOWN",
        "message": "the operation left an unresolved engine state",
        "safe_retry": False,
        "execution_state_unknown": True,
        "details": {"cause": {"code": "ENGINE_BUSY", "message": "synthetic refusal",
                              "safe_retry": True}},
    }
    assert result["data"]["execution_state_unknown"] is True
    assert stale_error["safe_retry"] is True  # the projection is a copy


@pytest.mark.parametrize(
    "diagnostic",
    ["non-mapping diagnostic", ["non-mapping", "diagnostic"]],
    ids=["string", "list"],
)
def test_r42_2_read_unknown_keeps_non_mapping_data_details_with_outer_error(
        tmp_path, diagnostic):
    """Non-mapping carried details must not crash the UNKNOWN escalation.

    Main's reproduced candidate regression: with the live inspect witness at
    unknown_worker_replies=1, a callback returning an outer string error plus
    a data-level EXECUTION_STATE_UNKNOWN error whose details value is not a
    mapping made execute_legacy raise TypeError while unpacking details.
    The escalation must still publish the structured UNKNOWN (safe_retry
    false everywhere) and keep both the carried diagnostic and the outer
    claim as diagnostic evidence without mutating the callback envelope.
    """
    from comsol_mcp._domain_outcome import current_witness

    value, _adapter, mapping = service(tmp_path)
    ref = _ref(mapping)
    events = []
    value.on_state_change = events.append
    published = []

    def callback(_args):
        current_witness().unknown_worker_replies += 1
        envelope = {
            "success": False,
            "error": "outer error",
            "data": {"error": {"code": "EXECUTION_STATE_UNKNOWN",
                               "details": diagnostic}},
        }
        published.append(envelope)
        return envelope

    result = value.execute_legacy("get_parameters", callback, {}, model_ref=ref)

    assert result["success"] is False
    assert result["status"] == "UNKNOWN"
    assert result["execution_state_unknown"] is True
    assert result["safe_retry"] is False
    assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["error"]["execution_state_unknown"] is True
    assert result["error"]["safe_retry"] is False
    # Both diagnostics survive the merge as evidence on a fresh mapping.
    assert result["error"]["details"]["classifier_details"] == diagnostic
    assert result["error"]["details"]["cause_message"] == "outer error"
    assert result["data"]["status"] == "UNKNOWN"
    assert result["data"]["error_code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["data"]["safe_retry"] is False
    assert result["data"]["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["data"]["error"]["safe_retry"] is False
    assert result["data"]["error"]["details"]["classifier_details"] == diagnostic
    assert result["data"]["error"]["details"]["cause_message"] == "outer error"
    # The published result never reuses or mutates callback-owned values.
    assert isinstance(result["error"]["details"], dict)
    assert result["error"]["details"] is not published[0]["data"]["error"].get("details")
    assert published[0]["error"] == "outer error"
    assert published[0]["data"]["error"]["details"] == diagnostic
    assert result["execution"]["dirty"] is True
    state = value.ledger._state_for(ref)
    assert state.dirty is True and state.fingerprint is None
    assert events and events[-1]["state"] == "unknown" and events[-1]["dirty"] is True


def test_r42_2_read_unknown_overrides_callback_top_level_error_code(tmp_path):
    """A callback error_code claim cannot survive onto an UNKNOWN projection."""
    from comsol_mcp._domain_outcome import current_witness

    value, _adapter, mapping = service(tmp_path)
    published = []

    def callback(_args):
        current_witness().active_worker_requests.add("synthetic-pending-request")
        envelope = {
            "success": False,
            "error_code": "ENGINE_BUSY",
            "safe_retry": True,
            "error": {"code": "ENGINE_BUSY", "message": "synthetic refusal",
                      "safe_retry": True},
        }
        published.append(envelope)
        return envelope

    result = value.execute_legacy("get_parameters", callback, {}, model_ref=_ref(mapping))

    assert result["status"] == "UNKNOWN"
    assert result["execution_state_unknown"] is True
    assert result["safe_retry"] is False
    assert result["data"]["error_code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["data"]["status"] == "UNKNOWN"
    assert result["data"]["safe_retry"] is False
    assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["error"]["execution_state_unknown"] is True
    assert published[0]["error_code"] == "ENGINE_BUSY"  # callback-owned mapping unmoved


def test_r42_2_real_get_parameters_string_error_gets_structured_unknown(tmp_path, monkeypatch):
    """The actual get_parameters legacy tool with a latched Worker failure.

    The service used to return the tool's raw string error as the envelope
    error while its own classification said UNKNOWN.
    """
    from comsol_mcp import _tools_params
    from comsol_mcp._java_worker import JavaWorkerError, PersistentJavaWorker
    from comsol_mcp import _server as _server_module
    from comsol_mcp import _state as _state_module

    class FakeWorker:
        _latch_operation_unknown = PersistentJavaWorker._latch_operation_unknown

    worker = FakeWorker()

    def fail_parameter_read(_model):
        error = JavaWorkerError("synthetic unresolved worker reply", reply={
            "status": "UNKNOWN", "execution_state_unknown": True, "safe_retry": False})
        worker._latch_operation_unknown(error)
        raise error

    # The legacy tool's status/operations/log side-files resolve relative to
    # the package root (WORKSPACE_ROOT), not cwd, so redirect every derived
    # constant into tmp_path in both modules instead of chdir'ing.
    legacy_home = tmp_path / "legacy-server-home"
    for module in (_state_module, _server_module):
        monkeypatch.setattr(module, "COMSOL_SERVER_MCP_HOME", legacy_home)
        monkeypatch.setattr(module, "LOGS_DIR", legacy_home / "logs")
        monkeypatch.setattr(module, "OUTPUTS_DIR", legacy_home / "outputs")
        monkeypatch.setattr(module, "STATUS_FILE", legacy_home / "status.json")
        monkeypatch.setattr(module, "WORKFLOW_FILE", legacy_home / "workflow_state.json")
        monkeypatch.setattr(module, "OPERATIONS_FILE", legacy_home / "logs" / "operations.jsonl")
        monkeypatch.setattr(module, "SERVER_LOG", legacy_home / "logs" / "server.log")
    monkeypatch.setattr(_tools_params, "_require_visible_main", lambda *_args: object())
    monkeypatch.setattr(_tools_params, "_parameter_rows", fail_parameter_read)

    value, _adapter, mapping = service(tmp_path)
    events = []
    value.on_state_change = events.append
    result = value.execute_legacy(
        "get_parameters", lambda _args: _tools_params.get_parameters(), {},
        model_ref=_ref(mapping),
    )

    assert result["success"] is False
    assert result["status"] == "UNKNOWN"
    assert result["execution_state_unknown"] is True
    assert result["safe_retry"] is False
    assert not isinstance(result["error"], str)
    assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["error"]["execution_state_unknown"] is True
    assert result["error"]["safe_retry"] is False
    assert result["error"]["details"]["cause_message"] == "synthetic unresolved worker reply"
    assert result["data"]["execution_state_unknown"] is True
    assert result["data"]["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
    assert result["data"]["error"]["details"]["cause_message"] == "synthetic unresolved worker reply"
    assert result["execution"]["dirty"] is True
    assert events[-1]["state"] == "unknown"
    assert value.ledger._state_for(_ref(mapping)).dirty is True


def test_r42_2_control_daemon_persists_returned_live_unknown_read_as_unresolved(tmp_path, monkeypatch):
    """The reviewer's daemon-level shape: the job must land UNKNOWN/unresolved."""
    from comsol_mcp._domain_outcome import current_witness
    from comsol_mcp._g2_registry import LEGACY_TOOL_EFFECTS
    from tests.test_control_daemon_sessions import (
        _engine_daemon, _InvocationBackend, _request, _runtime_context,
    )

    value, _adapter, mapping = service(tmp_path)
    daemon, project_id = _engine_daemon(tmp_path)
    try:
        backend = _InvocationBackend("fix1410b-inspect", worker=object(), service=value)
        context = _runtime_context(
            project_id, "fix1410b-session", pid=9880001, port=31731,
            worker=backend.worker, backend=backend,
        )
        daemon.session_registry.register(context)
        monkeypatch.setitem(LEGACY_TOOL_EFFECTS, "test_session_engine_action", "inspect")

        def inspect_callback(_args):
            current_witness().active_worker_requests.add("synthetic-active-request")
            return {"success": False, "data": {}, "error": {
                "code": "ENGINE_BUSY", "message": "synthetic pre-dispatch refusal",
                "safe_retry": True}}

        backend.invoke_hook = lambda *_args: value.execute_legacy(
            "get_parameters", inspect_callback, {}, model_ref=_ref(mapping))
        result = daemon.dispatch(_request(project_id, context.session_id, "fix1410b-repro"))
        job_id = result["execution"]["job_id"]
        job = daemon.store.job(job_id)
        unresolved = {item["job_id"] for item in daemon.store.unresolved_jobs()}

        assert result["success"] is False
        assert result["status"] == "UNKNOWN"
        assert result["execution_state_unknown"] is True
        assert result["safe_retry"] is False
        assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        assert result["error"]["safe_retry"] is False
        assert result["data"]["execution_state_unknown"] is True
        assert result["execution"]["dirty"] is True
        assert job["status"] == "UNKNOWN"
        assert job_id in unresolved
    finally:
        daemon.close()


@pytest.mark.parametrize("frozen_state", ["unknown", "partial"])
def test_r42_3_sqlite_store_freezes_returned_state_across_reopen(tmp_path, frozen_state):
    """Actual SQLite OperationStore, closed and reopened before restore.

    Uses the real G2 dispatch witness wrapper plus same-Worker runtime
    restoration; the restored ledger must refuse the next dependent write.
    """
    from comsol_mcp._managed_backend import ManagedBackend
    from comsol_mcp._operation_store import OperationStore
    from comsol_mcp._runtime_state import restore_runtime_state, save_runtime_state

    value, _adapter, mapping = service(tmp_path)
    ref = _ref(mapping)
    ledger = value.ledger
    store_path = tmp_path / "durability" / "operations.db"
    store = OperationStore(store_path)
    identity = {"runtime_id": "fix1410b-runtime", "worker_instance_id": "fix1410b-worker",
                "connection_epoch": 1, "server_instance_id": "srv"}
    events = []

    def persist(event):
        events.append(event["state"])
        save_runtime_state(store, ledger, identity)

    value.on_state_change = persist

    def unknown_inner():
        return {"status": "UNKNOWN", "execution_state_unknown": True}

    def partial_inner():
        return {"success": True, "applied": 1, "failed": 1}

    inner = unknown_inner if frozen_state == "unknown" else partial_inner
    callback = lambda _args: ManagedBackend._dispatch_with_witness(
        "node.inspect", inner, effect="inspect")
    result = value.execute_legacy("node_inspect", callback, {}, model_ref=ref, effect="inspect")

    assert result["success"] is False
    assert result["execution"]["dirty"] is True
    assert events[-1] == frozen_state
    persisted = store.get_metadata("sessions", "session")
    assert persisted["models"]["model"]["dirty"] is True

    store.close()
    reopened = OperationStore(store_path)
    try:
        restored, unknown_tickets = restore_runtime_state(reopened, "session", identity)
        assert restored._state_for(ref).dirty is True
        assert unknown_tickets == []
        with pytest.raises(ExecutionContractError, match="reconciliation"):
            restored.begin_write("set_parameters", {"x": "2"}, ref, 0, fingerprint="one")
    finally:
        reopened.close()


def test_r42_3_clean_failed_read_persists_no_freeze_and_allows_restored_write(tmp_path):
    """The failure callback keeps its non-UNKNOWN semantics end to end."""
    from comsol_mcp._managed_backend import ManagedBackend
    from comsol_mcp._operation_store import OperationStore
    from comsol_mcp._runtime_state import restore_runtime_state, save_runtime_state

    value, _adapter, mapping = service(tmp_path)
    ref = _ref(mapping)
    ledger = value.ledger
    store_path = tmp_path / "durability" / "operations.db"
    store = OperationStore(store_path)
    identity = {"runtime_id": "fix1410b-runtime", "worker_instance_id": "fix1410b-worker",
                "connection_epoch": 1, "server_instance_id": "srv"}
    events = []

    def persist(event):
        events.append(event["state"])
        save_runtime_state(store, ledger, identity)

    value.on_state_change = persist
    assert value.reconcile(ref)["execution"]["dirty"] is False

    def callback(_args):
        return ManagedBackend._dispatch_with_witness(
            "node.inspect",
            lambda: {"status": "FAILED", "success": False,
                     "execution_state_unknown": False, "partial_change": False,
                     "error": {"code": "READ_FAILED", "message": "clean read failure",
                               "safe_retry": True}},
            effect="inspect")

    result = value.execute_legacy("node_inspect", callback, {}, model_ref=ref, effect="inspect")

    assert result["success"] is False
    assert result["error"]["code"] == "READ_FAILED"
    assert result["data"].get("execution_state_unknown", False) is False
    assert result["execution"]["dirty"] is False
    assert events[-1] == "reconciled"  # no freeze event was emitted for a clean failure
    assert store.get_metadata("sessions", "session")["models"]["model"]["dirty"] is False

    store.close()
    reopened = OperationStore(store_path)
    try:
        restored, unknown_tickets = restore_runtime_state(reopened, "session", identity)
        assert restored._state_for(ref).dirty is False
        assert unknown_tickets == []
        ticket = restored.begin_write("set_parameters", {"x": "2"}, ref, 0, fingerprint="one")
        assert ticket.operation_id
    finally:
        reopened.close()


@pytest.mark.parametrize("frozen_state", ["unknown", "partial"])
def test_r42_3_freeze_persistence_failure_reports_unknown(tmp_path, frozen_state):
    from comsol_mcp._domain_outcome import current_witness
    from comsol_mcp._execution_service import exception_execution_evidence

    value, _adapter, mapping = service(tmp_path)
    ref = _ref(mapping)

    def persist(event):
        if event["state"] in {"unknown", "partial"}:
            raise OSError("synthetic persistence failure")

    value.on_state_change = persist

    def callback(_args):
        if frozen_state == "unknown":
            current_witness().unknown_worker_replies += 1
            return {"success": True, "data": {"message": "surface success"}}
        return {"success": True, "applied": 1, "failed": 1}

    with pytest.raises(ExecutionContractError) as raised:
        value.execute_legacy("get_parameters", callback, {}, model_ref=ref)
    exc = raised.value
    assert exc.code == "EXECUTION_STATE_UNKNOWN"
    assert exc.safe_retry is False
    assert exc.stage == "post_dispatch"
    assert exc.details["persistence_error_type"] == "OSError"
    assert exc.details["classifier_state"] == frozen_state
    # Durability is unconfirmed, so no bound execution evidence may be
    # fabricated — matching the raised-exception read path.
    assert exception_execution_evidence(exc, value, mapping) is None
    state = value.ledger._state_for(ref)
    assert state.dirty is True and state.fingerprint is None
