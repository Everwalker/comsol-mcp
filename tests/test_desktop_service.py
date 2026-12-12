"""W25 Desktop coordinator software tests; fixtures are never native evidence."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import threading
import time

import pytest

from comsol_mcp._desktop_service import (
    AVAILABLE,
    BLOCKED_PERMISSION,
    MODEL_BINDING_UNKNOWN,
    UNSUPPORTED_CONTROL,
    DesktopActionPlan,
    DesktopCoordinator,
    DesktopDispatchContext,
    DesktopModelObservation,
    DesktopOperationError,
    ManagedModelSnapshot,
    MetadataOnlyDesktopAdapter,
    SavedCopy,
    SourcePreservation,
    TrustedSourceArtifact,
    WindowIdentity,
    WindowObservation,
)
from comsol_mcp._desktop_platforms import create_native_metadata_adapter
from comsol_mcp._execution_contract import ModelRef
from comsol_mcp._operation_store import OperationStore


ENDPOINT = "127.0.0.1:2036"
MODEL = ManagedModelSnapshot(ModelRef("session-a", "server-a", "model-a", 1), ENDPOINT, "model-a", "a" * 64)
MODEL_B = ManagedModelSnapshot(ModelRef("session-b", "server-b", "model-b", 1), "127.0.0.1:2037", "model-b", "b" * 64)
NODE_PATH_A = {"segments": [
    {"collection": "components", "tag": "comp1"},
    {"collection": "geometry", "tag": "geom1"},
    {"collection": "features", "tag": "blk1"},
]}


def _window(index: int = 1, *, session: str = "desktop-1", version: str = "6.4.0.293") -> WindowObservation:
    return WindowObservation(
        WindowIdentity(
            platform="fixture",
            native_window_id=f"WINDOW:{index}",
            process_id=1000 + index,
            process_birth=f"birth-{index}",
            login_id="sid:test-user",
            desktop_session_id=session,
            comsol_version=version,
        ),
        title="COMSOL Model A",
        control_status=AVAILABLE,
    )


class FixtureDesktopAdapter:
    """Injected software fixture. It does not talk to native GUI APIs."""

    def __init__(self, windows: list[WindowObservation] | None = None):
        self.windows = {row.identity.native_window_id: row for row in (windows or [_window()])}
        self.models = {
            key: DesktopModelObservation("SERVER", row.server_endpoint, row.model_tag, fingerprint=row.fingerprint)
            for key, row in (("WINDOW:1", MODEL), ("WINDOW:2", MODEL))
        }
        self.store: OperationStore | None = None
        self.callback_counts: dict[str, int] = {}
        self.callback_entered: threading.Event | None = None
        self.callback_release: threading.Event | None = None
        self.active_callbacks = 0
        self.max_active_callbacks = 0
        self.preserve_source = True
        self.source_window_open = True
        self.engine = None
        self.show_model_error: Exception | None = None
        self.show_model_calls: list[str] = []
        self.action_error: Exception | None = None
        self.save_copy_delay_seconds: float | None = None
        self.save_copy_never_completes = False
        self._save_copy_state = "idle"
        self._save_copy_completion_sequence: list[str] = []
        self._save_copy_writer: threading.Thread | None = None
        self.save_copy_hardlink_path: Path | None = None

    def status(self, runtime_id: str | None = None):
        return {"platform": "fixture", "permission_status": "AVAILABLE", "control_status": AVAILABLE,
                "metadata_status": "AVAILABLE", "runtime_id": runtime_id}

    def enumerate_windows(self, runtime_id: str | None = None):
        return list(self.windows.values())

    def revalidate_window(self, identity: WindowIdentity):
        return self.windows.get(identity.native_window_id)

    def observe_model(self, identity: WindowIdentity):
        return self.models[identity.native_window_id]

    def show_model(self, identity: WindowIdentity, snapshot: ManagedModelSnapshot):
        self.show_model_calls.append(identity.native_window_id)
        if self.show_model_error:
            error, self.show_model_error = self.show_model_error, None
            raise error
        self.models[identity.native_window_id] = DesktopModelObservation(
            "SERVER", snapshot.server_endpoint, snapshot.model_tag, fingerprint=snapshot.fingerprint,
        )
        return {"verified": True}

    def select_node(self, identity: WindowIdentity, path):
        self._claim_observed("desktop.select_node")
        self.callback_counts["desktop.select_node"] = self.callback_counts.get("desktop.select_node", 0) + 1
        return {"verified": True, "selected_path": path}

    def capture(self, identity: WindowIdentity, region: str):
        self._claim_observed("desktop.capture")
        return {"verified": True, "region": region, "scope": "target_window", "artifact_id": "capture-1", "sha256": "c" * 64}

    def shell_execute(self, identity: WindowIdentity, artifact: TrustedSourceArtifact):
        self._claim_observed("desktop.shell_execute")
        if self.engine is not None and self.engine.mutate_on_shell_execute:
            current = self.engine.models[MODEL.model_ref]
            self.engine.models[MODEL.model_ref] = ManagedModelSnapshot(
                current.model_ref, current.server_endpoint, current.model_tag, "9" * 64,
                current.revision,
            )
        output = "software fixture output"
        return {"executed": True, "source_sha256": artifact.sha256,
                "output_sha256": sha256(output.encode("utf-8")).hexdigest(),
                "window_identity_fingerprint": identity.fingerprint(),
                "gateway": "SOFTWARE_FIXTURE_ONLY"}

    def perform_action(self, identity: WindowIdentity, plan: DesktopActionPlan):
        self._claim_observed("desktop.action")
        self.callback_counts["desktop.action"] = self.callback_counts.get("desktop.action", 0) + 1
        if self.action_error:
            error, self.action_error = self.action_error, None
            raise error
        if self.callback_entered:
            self.active_callbacks += 1
            self.max_active_callbacks = max(self.max_active_callbacks, self.active_callbacks)
            self.callback_entered.set()
            if self.callback_release:
                assert self.callback_release.wait(3)
            self.active_callbacks -= 1
        return {"verified": True, "action_id": plan.action_id}

    def save_copy(self, identity: WindowIdentity, destination: Path, source=None):
        self._claim_observed("desktop.migrate_standalone")
        payload = b"fixture save-copy bytes"
        if self.save_copy_delay_seconds is not None:
            prefix = payload[:8]
            destination.write_bytes(prefix)
            self._save_copy_state = "busy"

            def finish_delayed_copy():
                time.sleep(self.save_copy_delay_seconds)
                if self.save_copy_never_completes:
                    return
                with destination.open("ab") as stream:
                    stream.write(payload[len(prefix):])
                    stream.flush()
                    os.fsync(stream.fileno())
                self._save_copy_state = "complete"

            self._save_copy_writer = threading.Thread(target=finish_delayed_copy, daemon=True)
            self._save_copy_writer.start()
        else:
            destination.write_bytes(payload)
            self._save_copy_state = "idle"
            self._save_copy_completion_sequence = ["busy", "complete"]
        if self.save_copy_hardlink_path is not None:
            os.link(destination, self.save_copy_hardlink_path)
        return SavedCopy(str(destination), None, True, True, "source-fingerprint", None)

    def save_copy_completion_state(self, identity: WindowIdentity, *, side_effect_started: bool = False):
        self._claim_observed("desktop.migrate_standalone")
        if self._save_copy_completion_sequence:
            return self._save_copy_completion_sequence.pop(0)
        return self._save_copy_state

    def verify_source_preserved(self, identity: WindowIdentity, source: DesktopModelObservation):
        return SourcePreservation(
            self.source_window_open and self.preserve_source,
            source.standalone_model_id or "",
            source.fingerprint or "",
            bool(source.dirty),
        )

    def _claim_observed(self, operation: str):
        if self.store is None:
            return
        row = self.store.db.execute(
            "SELECT operation_id FROM operations WHERE operation=? AND status='RUNNING' ORDER BY rowid DESC LIMIT 1", (operation,),
        ).fetchone()
        assert row is not None, f"{operation} callback preceded durable RUNNING claim"
        job = self.store.operation_job(row[0])
        assert job is not None and job["status"] == "RUNNING"
        assert self.store.events(job["job_id"])[-1]["event"] == "DesktopOperationClaimed"


class FixtureEngineQueue:
    def __init__(self):
        self.models = {MODEL.model_ref: MODEL, MODEL_B.model_ref: MODEL_B}
        self.model_ids = {"model-a-id": MODEL, "model-b-id": MODEL_B}
        self.calls: list[tuple[str, dict, ModelRef | None]] = []
        self.store: OperationStore | None = None
        self.mutate_on_shell_execute = False

    def __call__(self, operation: str, arguments, model_ref: ModelRef | None, context: DesktopDispatchContext):
        args = dict(arguments)
        self.calls.append((operation, args, model_ref, context))
        if self.store is not None:
            claimed = self.store.get_operation(context.operation_id)
            assert claimed is not None and claimed["status"] == "RUNNING"
            assert claimed["idempotency_key"] == context.idempotency_key
            assert claimed["request_hash"] == context.request_hash
        if operation == "desktop.binding.resolve":
            return self._response(self.model_ids[args["model_ref_id"]])
        if operation == "desktop.binding.inspect":
            return self._response(self.models[model_ref])
        if operation == "desktop.shell_execute":
            if self.mutate_on_shell_execute:
                current = self.models[model_ref]
                self.models[model_ref] = ManagedModelSnapshot(
                    current.model_ref, current.server_endpoint, current.model_tag, "9" * 64,
                )
            return {"success": True, "data": {"source_sha256": args["source_sha256"], "model_ref": model_ref.as_dict(), "executed": True}}
        if operation == "model.load":
            target = args["target_session_id"]
            snapshot = ManagedModelSnapshot(ModelRef(target, "server-" + target, "migrated-model", 1), "127.0.0.1:2040", "migrated-model", "d" * 64)
            self.models[snapshot.model_ref] = snapshot
            return self._response(snapshot)
        raise AssertionError(f"unexpected engine queue operation {operation}")

    @staticmethod
    def _response(snapshot: ManagedModelSnapshot):
        return {"success": True, "data": {
            "model_ref": snapshot.model_ref.as_dict(),
            "server_endpoint": snapshot.server_endpoint,
            "model_tag": snapshot.model_tag,
            "fingerprint": snapshot.fingerprint,
        }}


class Harness:
    def __init__(self, tmp_path: Path, *, windows: list[WindowObservation] | None = None, permissions=None, clock=None):
        self.store = OperationStore(tmp_path / "operations.sqlite3")
        self.adapter = FixtureDesktopAdapter(windows)
        self.adapter.store = self.store
        self.engine = FixtureEngineQueue()
        self.engine.store = self.store
        self.adapter.engine = self.engine
        self.permissions = permissions if permissions is not None else {"READ", "HOST_CONTROL", "TRUSTED_CODE", "PROJECT_WRITE"}
        self.clock_value = [0.0]
        self.save_root = tmp_path.resolve()
        self.save_copy_publish_calls = 0

        def resolve_action(project_id, action):
            if action.get("action_id") != "safe.command" or action.get("target") != "window":
                raise DesktopOperationError("ACTION_NOT_AUTHORIZED", "action is not in the trusted catalog", category=BLOCKED_PERMISSION, safe_retry=True)
            return DesktopActionPlan("safe.command", bool(action.get("mutates_model", False)), {"target": "window"})

        def resolve_artifact(project_id, artifact_id):
            payload = b"public Java source"
            return TrustedSourceArtifact(artifact_id, sha256(payload).hexdigest(), len(payload),
                                         "project-artifact-store", payload)

        def authorize_save_copy(project_id, destination):
            return destination.is_relative_to(self.save_root)

        def publish_save_copy(project_id, context, stage_root, stage_path, destination, receipt):
            self.save_copy_publish_calls += 1
            operation = self.store.get_operation(context.operation_id)
            job = self.store.operation_job(context.operation_id)
            assert operation["operation"] == "desktop.migrate_standalone" and operation["status"] == "RUNNING"
            assert job["job_id"] == context.job_id and job["status"] == "RUNNING"
            assert project_id == context.project_id == "proj-1"
            if destination.exists():
                raise DesktopOperationError("DESTINATION_EXISTS", "foreign file appeared before fixture publisher")
            payload = stage_path.read_bytes()
            assert sha256(payload).hexdigest() == receipt["sha256"]
            assert len(payload) == receipt["size_bytes"]
            with destination.open("xb") as output:
                output.write(payload)
            return {"path": str(destination), "sha256": receipt["sha256"],
                    "size_bytes": receipt["size_bytes"], "operation_id": context.operation_id,
                    "publication": "ARTIFACTSTORE_NO_CLOBBER", "file_identity": None}

        def resolve_permission(project_id, permission):
            return permission in self.permissions

        self.coordinator = DesktopCoordinator(
            store=self.store,
            adapter=self.adapter,
            authorize=resolve_permission,
            engine_queue=self.engine,
            resolve_action=resolve_action,
            resolve_artifact=resolve_artifact,
            authorize_save_copy=authorize_save_copy,
            publish_save_copy=publish_save_copy,
            handle_ttl_s=10,
            clock=clock or (lambda: self.clock_value[0]),
        )

    def close(self):
        if self.adapter._save_copy_writer is not None:
            self.adapter._save_copy_writer.join(timeout=5)
        self.store.close()

    def windows(self):
        result = self.coordinator.dispatch("desktop.status", {"project_id": "proj-1"})
        assert result["data"]["status"] == AVAILABLE
        return [item["window_ref"] for item in result["data"]["windows"]]

    def bind(self, window_ref: str, model_ref: str = "model-a-id", key: str = "bind-1"):
        return self.coordinator.dispatch("desktop.bind", {
            "project_id": "proj-1", "idempotency_key": key, "window_ref": window_ref, "model_ref": model_ref,
        })


def _action_args(window_ref: str, key: str, *, action=None):
    return {"project_id": "proj-1", "idempotency_key": key, "window_ref": window_ref,
            "action": action or {"action_id": "safe.command", "target": "window"}}


def _ops(harness: Harness, key: str):
    return harness.store.db.execute("SELECT operation_id, status, result FROM operations WHERE idempotency_key=?", (key,)).fetchone()


def test_coordinator_requires_real_store_and_all_trusted_production_dependencies(tmp_path):
    with pytest.raises(TypeError, match="real OperationStore"):
        DesktopCoordinator(store=object(), adapter=object(), authorize=lambda *_: True,
                          engine_queue=lambda *_: {},
                          resolve_action=lambda *_: None, resolve_artifact=lambda *_: None,
                          authorize_save_copy=lambda *_: True)

    store = OperationStore(tmp_path / "empty.sqlite")
    try:
        with pytest.raises(TypeError, match="trusted dependencies"):
            DesktopCoordinator(store=store, adapter=None, authorize=lambda *_: True,
                              engine_queue=lambda *_: {},
                              resolve_action=lambda *_: None, resolve_artifact=lambda *_: None,
                              authorize_save_copy=lambda *_: True)
    finally:
        store.close()


def test_status_mints_short_lived_ref_only_from_live_complete_observation(tmp_path):
    harness = Harness(tmp_path)
    try:
        result = harness.coordinator.dispatch("desktop.status", {"project_id": "proj-1", "runtime_id": "runtime-a"})
        row = result["data"]["windows"][0]
        assert result["data"]["status"] == AVAILABLE
        assert row["window_ref"].startswith("dw_")
        assert row["model_binding"] == "UNKNOWN"
        assert row["title"] == "COMSOL Model A"  # display hint only; not identity proof
        assert not harness.store.db.execute("SELECT count(*) FROM operations").fetchone()[0]

        blocked = Harness(tmp_path / "blocked", permissions={"HOST_CONTROL"})
        try:
            denied = blocked.coordinator.dispatch("desktop.status", {"project_id": "proj-1"})
            assert denied["success"] is False
            assert denied["error"]["code"] == "PERMISSION_REQUIRED"
            assert denied["data"]["status"] == BLOCKED_PERMISSION
        finally:
            blocked.close()

        incomplete_identity = WindowObservation(
            WindowIdentity("fixture", "WINDOW:9", 1009, "birth-9", "sid:test-user", "desktop-1", "UNVERIFIED"),
            title="COMSOL Model A", control_status=AVAILABLE,
        )
        incomplete = Harness(tmp_path / "incomplete", windows=[incomplete_identity])
        try:
            result = incomplete.coordinator.dispatch("desktop.status", {"project_id": "proj-1"})
            assert result["data"]["status"] == MODEL_BINDING_UNKNOWN
            assert result["data"]["windows"][0]["window_ref"] is None
        finally:
            incomplete.close()
    finally:
        harness.close()


def test_optional_catalog_string_fields_reject_explicit_null_or_wrong_types(tmp_path):
    harness = Harness(tmp_path)
    try:
        for field, value in (("runtime_id", None), ("runtime_id", 17), ("request_id", None), ("request_id", [])):
            result = harness.coordinator.dispatch("desktop.status", {"project_id": "proj-1", field: value})
            assert result["success"] is False
            assert result["error"]["code"] == "INVALID_REQUEST"
        rejected_write = harness.coordinator.dispatch("desktop.bind", {
            "project_id": "proj-1", "idempotency_key": "null-request-id", "request_id": None,
            "window_ref": "dw_unavailable", "model_ref": "model-a-id",
        })
        assert rejected_write["success"] is False
        assert rejected_write["error"]["code"] == "INVALID_REQUEST"
        assert _ops(harness, "null-request-id") is None
    finally:
        harness.close()


def test_bind_requires_live_endpoint_and_model_tag_crosscheck_not_title(tmp_path):
    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        harness.adapter.models["WINDOW:1"] = DesktopModelObservation("SERVER", "127.0.0.1:9999", "model-a", fingerprint="a" * 64)
        failed = harness.bind(token)
        assert failed["success"] is False
        assert failed["data"]["status"] == MODEL_BINDING_UNKNOWN
        assert _ops(harness, "bind-1")[1] == "FAILED"

        harness.adapter.models["WINDOW:1"] = DesktopModelObservation("SERVER", ENDPOINT, "model-a", fingerprint="a" * 64)
        verified = harness.bind(token, key="bind-2")
        assert verified["success"] is True
        assert verified["data"]["desktop_binding_verified"] is True
        assert verified["data"]["binding_evidence"]["model_ref"] == MODEL.model_ref.as_dict()
    finally:
        harness.close()


@pytest.mark.parametrize("platform", ["windows", "macos"])
@pytest.mark.parametrize(
    ("observed_endpoint", "accepted"),
    [(ENDPOINT, True), ("127.0.0.1:9999", False), (None, False)],
    ids=["exact-endpoint", "mismatched-endpoint", "missing-endpoint"],
)
def test_label_challenge_binding_requires_exact_server_endpoint_before_worker_mutation(
    tmp_path, monkeypatch, platform, observed_endpoint, accepted,
):
    identity = WindowIdentity(
        platform, f"WINDOW:{platform}", 1700, f"birth:{platform}", "uid:test-user",
        f"session:{platform}", "6.4.0.293",
    )
    harness = Harness(tmp_path, windows=[WindowObservation(identity, "COMSOL fixture", AVAILABLE)])
    harness.adapter.models[identity.native_window_id] = DesktopModelObservation(
        "UNVERIFIED", server_endpoint=observed_endpoint, active_model_label="owned-copy",
    )
    challenge_calls = []

    def challenge(project_id, token, observed_identity, snapshot, context, *, expected_ui_label=None, mark_effect=None):
        challenge_calls.append((observed_identity.platform, snapshot.server_endpoint, expected_ui_label))
        return snapshot, expected_ui_label

    monkeypatch.setattr(harness.coordinator, "_challenge_active_model", challenge)
    try:
        token = harness.windows()[0]
        result = harness.bind(token, key=f"endpoint-challenge-{platform}-{accepted}-{observed_endpoint}")
        if accepted:
            assert result["success"] is True
            assert challenge_calls == [(platform, ENDPOINT, "owned-copy")]
            assert result["data"]["binding_evidence"]["server_endpoint"] == ENDPOINT
        else:
            assert result["success"] is False
            assert result["error"]["code"] == "MODEL_BINDING_UNKNOWN"
            assert challenge_calls == []
            assert [operation for operation, *_ in harness.engine.calls] == [
                "desktop.binding.resolve", "desktop.binding.inspect",
            ]
    finally:
        harness.close()


def test_existing_label_challenge_binding_rechecks_endpoint_before_any_action_mutation(tmp_path, monkeypatch):
    identity = WindowIdentity(
        "macos", "WINDOW:macos-endpoint-recheck", 1710, "birth:endpoint-recheck",
        "uid:test-user", "session:endpoint-recheck", "6.4.0.293",
    )
    harness = Harness(tmp_path, windows=[WindowObservation(identity, "COMSOL fixture", AVAILABLE)])
    harness.adapter.models[identity.native_window_id] = DesktopModelObservation(
        "UNVERIFIED", server_endpoint=ENDPOINT, active_model_label="owned-copy",
    )
    challenge_calls = []

    def challenge(project_id, token, observed_identity, snapshot, context, *, expected_ui_label=None, mark_effect=None):
        challenge_calls.append((observed_identity.process_id, snapshot.server_endpoint, expected_ui_label))
        return snapshot, expected_ui_label

    monkeypatch.setattr(harness.coordinator, "_challenge_active_model", challenge)
    try:
        token = harness.windows()[0]
        assert harness.bind(token, key="initial-endpoint-binding")["success"] is True
        assert len(challenge_calls) == 1

        # If the endpoint selector later becomes unavailable, an existing
        # label-based binding must not perform another Worker label challenge.
        harness.adapter.models[identity.native_window_id] = DesktopModelObservation(
            "UNVERIFIED", active_model_label="owned-copy",
        )
        result = harness.coordinator.dispatch("desktop.action", _action_args(token, "endpoint-disappeared"))
        assert result["success"] is False
        assert result["error"]["code"] == "MODEL_BINDING_UNKNOWN"
        assert result["execution"]["status"] == "FAILED"
        assert _ops(harness, "endpoint-disappeared")[1] == "FAILED"
        assert len(challenge_calls) == 1
        assert not harness.adapter.callback_counts.get("desktop.action")
        assert not any(operation.startswith("desktop.binding.label_") for operation, *_ in harness.engine.calls)
    finally:
        harness.close()


@pytest.mark.parametrize("platform", ["windows", "macos"])
@pytest.mark.parametrize("observed_endpoint", ["127.0.0.1:9999", None], ids=["mismatch", "missing"])
def test_post_show_label_challenge_endpoint_failure_keeps_started_effect_unknown(
    tmp_path, monkeypatch, platform, observed_endpoint,
):
    identity = WindowIdentity(
        platform, f"WINDOW:show-{platform}", 1800, f"birth:show-{platform}", "uid:test-user",
        f"session:show-{platform}", "6.4.0.293",
    )
    harness = Harness(tmp_path, windows=[WindowObservation(identity, "COMSOL fixture", AVAILABLE)])
    harness.adapter.models[identity.native_window_id] = DesktopModelObservation(
        "UNVERIFIED", server_endpoint=observed_endpoint, active_model_label="owned-copy",
    )
    shown = []
    challenge_calls = []
    guard_classification = []

    def show_model(observed_identity, snapshot):
        shown.append((observed_identity.platform, snapshot.server_endpoint))
        harness.adapter.models[observed_identity.native_window_id] = DesktopModelObservation(
            "UNVERIFIED", server_endpoint=observed_endpoint, active_model_label="owned-copy",
        )
        return {"verified": True}

    def challenge(project_id, token, observed_identity, snapshot, context, *, expected_ui_label=None, mark_effect=None):
        challenge_calls.append((observed_identity.platform, expected_ui_label))
        return snapshot, expected_ui_label

    original_guard = harness.coordinator._assert_challenge_server_endpoint_match

    def capture_guard(desktop, managed, *, side_effect_started=False):
        try:
            return original_guard(desktop, managed, side_effect_started=side_effect_started)
        except DesktopOperationError as error:
            guard_classification.append((error.side_effect_started, error.safe_retry))
            raise

    monkeypatch.setattr(harness.adapter, "show_model", show_model)
    monkeypatch.setattr(harness.coordinator, "_challenge_active_model", challenge)
    monkeypatch.setattr(harness.coordinator, "_assert_challenge_server_endpoint_match", capture_guard)
    try:
        token = harness.windows()[0]
        result = harness.coordinator.dispatch("desktop.show_model", {
            "project_id": "proj-1", "idempotency_key": f"post-show-endpoint-{platform}-{observed_endpoint}",
            "window_ref": token, "model_ref": "model-a-id",
        })
        assert result["success"] is False
        assert result["execution"]["status"] == "UNKNOWN"
        assert result["error"]["safe_retry"] is False
        assert shown == [(platform, ENDPOINT)]
        assert challenge_calls == []
        assert guard_classification == [(True, False)]
        assert not any(operation.startswith("desktop.binding.label_") for operation, *_ in harness.engine.calls)
    finally:
        harness.close()


def test_show_model_endpoint_preflight_fails_before_effect_marker_or_ui_callback(tmp_path):
    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        calls = []

        def deny_show_preflight(identity, snapshot):
            calls.append((identity.process_id, snapshot.server_endpoint))
            raise DesktopOperationError(
                "MODEL_BINDING_UNKNOWN", "profile lacks the endpoint selector required for post-show binding",
                category=MODEL_BINDING_UNKNOWN, safe_retry=True,
            )

        harness.adapter.preflight_show_model = deny_show_preflight
        result = harness.coordinator.dispatch("desktop.show_model", {
            "project_id": "proj-1", "idempotency_key": "show-model-no-endpoint-profile",
            "window_ref": token, "model_ref": "model-a-id",
        })
        assert result["success"] is False
        assert result["error"]["code"] == "MODEL_BINDING_UNKNOWN"
        assert result["error"]["safe_retry"] is True
        assert result["execution"]["status"] == "FAILED"
        assert _ops(harness, "show-model-no-endpoint-profile")[1] == "FAILED"
        assert calls == [(1001, ENDPOINT)]
        assert harness.adapter.show_model_calls == []
        assert not any(operation.startswith("desktop.binding.label_") for operation, *_ in harness.engine.calls)
    finally:
        harness.close()


def test_model_fingerprint_is_rechecked_before_ui_side_effect_and_after_shell_execute(tmp_path):
    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        assert harness.bind(token)["success"]
        current = harness.engine.models[MODEL.model_ref]
        harness.engine.models[MODEL.model_ref] = ManagedModelSnapshot(
            current.model_ref, current.server_endpoint, current.model_tag, "f" * 64,
        )
        denied = harness.coordinator.dispatch("desktop.select_node", {
            "project_id": "proj-1", "idempotency_key": "stale-fingerprint", "window_ref": token,
            "path": NODE_PATH_A,
        })
        assert denied["success"] is False
        assert denied["error"]["code"] == "MODEL_IDENTITY_MISMATCH"
        assert not harness.adapter.callback_counts.get("desktop.select_node")

        # A newly bound model may execute trusted code, but an unanticipated
        # post-execution fingerprint change makes the outcome unknown.
        token = harness.windows()[0]
        assert harness.bind(token, key="rebind-new-fingerprint")["success"]
        harness.engine.mutate_on_shell_execute = True
        result = harness.coordinator.dispatch("desktop.shell_execute", {
            "project_id": "proj-1", "idempotency_key": "shell-fingerprint-change", "window_ref": token,
            "source_artifact": "artifact-1", "expected_model_ref": "model-a-id",
        })
        assert result["success"] is False
        assert result["error"]["code"] == "MODEL_IDENTITY_MISMATCH"
        assert result["execution"]["status"] == "UNKNOWN"
        assert _ops(harness, "shell-fingerprint-change")[1] == "UNKNOWN"
    finally:
        harness.close()


def test_all_catalog_handlers_are_durable_and_success_requires_verified_adapter_evidence(tmp_path):
    harness = Harness(tmp_path, windows=[_window(1), _window(2)])
    try:
        token = harness.windows()[0]
        assert harness.bind(token)["success"] is True

        shown = harness.coordinator.dispatch("desktop.show_model", {
            "project_id": "proj-1", "idempotency_key": "show-1", "window_ref": token, "model_ref": "model-a-id",
        })
        assert shown["success"] is True

        selected = harness.coordinator.dispatch("desktop.select_node", {
            "project_id": "proj-1", "idempotency_key": "select-1", "window_ref": token, "path": NODE_PATH_A,
        })
        assert selected["success"] is True
        assert selected["data"]["selected_path"] == NODE_PATH_A

        captured = harness.coordinator.dispatch("desktop.capture", {
            "project_id": "proj-1", "idempotency_key": "capture-1", "window_ref": token, "region": "graphics",
        })
        assert captured["success"] is True
        assert captured["data"]["scope"] == "target_window"

        acted = harness.coordinator.dispatch("desktop.action", _action_args(token, "action-1", action={
            "action_id": "safe.command", "target": "window", "mutates_model": True,
        }))
        assert acted["success"] is True
        assert any(call[0] == "desktop.binding.inspect" for call in harness.engine.calls)

        shell = harness.coordinator.dispatch("desktop.shell_execute", {
            "project_id": "proj-1", "idempotency_key": "shell-1", "window_ref": token,
            "source_artifact": "artifact-1", "expected_model_ref": "model-a-id",
        })
        assert shell["success"] is True
        assert shell["data"]["source_sha256"] == sha256(b"public Java source").hexdigest()
        shell_calls = [call for call in harness.engine.calls if call[0] == "desktop.shell_execute"]
        assert len(shell_calls) == 0  # the native Desktop shell is never substituted with an engine command
        assert harness.engine.calls[-1][0] == "desktop.binding.inspect"  # post-execution identity/fingerprint recheck

        standalone_token = harness.windows()[1]
        harness.adapter.models["WINDOW:2"] = DesktopModelObservation(
            "STANDALONE", standalone_model_id="standalone-source-1", fingerprint="source-fingerprint", dirty=True,
        )
        destination = tmp_path / "authorized save copy.mph"
        migrated = harness.coordinator.dispatch("desktop.migrate_standalone", {
            "project_id": "proj-1", "idempotency_key": "migrate-1", "window_ref": standalone_token,
            "target_session_id": "session-target", "save_policy": {
                "mode": "save_copy", "destination_path": str(destination), "overwrite": False,
            },
        })
        assert migrated["success"] is True
        assert migrated["data"]["migration_mode"] == "explicit_save_copy"
        assert migrated["data"]["source_dirty_preserved"] is True
        assert migrated["data"]["target_model_ref"]["session_id"] == "session-target"
        assert migrated["data"]["managed_model_loaded"] is True
        assert migrated["data"]["desktop_binding_verified"] is False
        assert migrated["data"]["source_window_identity"] == _window(2).identity.fingerprint()
        assert "WINDOW:2" not in harness.adapter.show_model_calls
        assert destination.is_file()
        load_calls = [call for call in harness.engine.calls if call[0] == "model.load"]
        assert len(load_calls) == 1
        assert load_calls[0][1]["source_sha256"] == migrated["data"]["saved_copy"]["sha256"]
    finally:
        harness.close()


def test_operation_store_replays_same_key_and_rejects_body_conflict(tmp_path):
    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        assert harness.bind(token)["success"] is True
        args = {"project_id": "proj-1", "idempotency_key": "once", "window_ref": token, "path": NODE_PATH_A}
        first = harness.coordinator.dispatch("desktop.select_node", args)
        count_after_first = len([call for call in harness.engine.calls if call[0] == "desktop.binding.inspect"])
        replay = harness.coordinator.dispatch("desktop.select_node", {**args, "request_id": "new-trace-only"})
        assert replay == first
        assert len([call for call in harness.engine.calls if call[0] == "desktop.binding.inspect"]) == count_after_first
        conflict = harness.coordinator.dispatch("desktop.select_node", {**args, "path": {"segments": [
            {"collection": "components", "tag": "comp1"},
            {"collection": "geometry", "tag": "geom1"},
            {"collection": "features", "tag": "different"},
        ]}})
        assert conflict["success"] is False
        assert conflict["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    finally:
        harness.close()


def test_select_node_accepts_only_the_catalog_typed_nodepath_before_claim(tmp_path):
    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        assert harness.bind(token)["success"]
        invalid_paths = [
            "component/geom1/blk1",
            ["components", "comp1"],
            {"path": "component/geom1/blk1"},
            {"segments": [{"collection": "components", "tag": "comp1", "accessor": "bad"}]},
            {"segments": [{"collection": "components", "tag": "comp1", "extra": True}]},
        ]
        for index, path in enumerate(invalid_paths):
            key = f"invalid-nodepath-{index}"
            result = harness.coordinator.dispatch("desktop.select_node", {
                "project_id": "proj-1", "idempotency_key": key, "window_ref": token, "path": path,
            })
            assert result["success"] is False
            assert result["error"]["code"] == "INVALID_REQUEST"
            assert _ops(harness, key) is None

        accessor = {"segments": [{"accessor": "study"}]}
        accepted = harness.coordinator.dispatch("desktop.select_node", {
            "project_id": "proj-1", "idempotency_key": "accessor-nodepath", "window_ref": token, "path": accessor,
        })
        assert accepted["success"] is True
        assert accepted["data"]["selected_path"] == accessor
    finally:
        harness.close()


def test_idempotency_duplicate_while_running_never_replays_callback(tmp_path):
    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        assert harness.bind(token)["success"]
        entered, release = threading.Event(), threading.Event()
        harness.adapter.callback_entered, harness.adapter.callback_release = entered, release
        args = _action_args(token, "running-1")
        result_box = []
        thread = threading.Thread(target=lambda: result_box.append(harness.coordinator.dispatch("desktop.action", args)))
        thread.start()
        assert entered.wait(2)
        duplicate = harness.coordinator.dispatch("desktop.action", args)
        assert duplicate["success"] is False
        assert duplicate["error"]["code"] == "DESKTOP_OPERATION_IN_PROGRESS"
        assert harness.adapter.callback_counts["desktop.action"] == 1
        release.set()
        thread.join(3)
        assert not thread.is_alive()
        assert result_box[0]["success"] is True
    finally:
        if 'release' in locals():
            release.set()
        harness.close()


def test_same_window_and_server_session_callbacks_are_serialized(tmp_path):
    windows = [_window(1, session="shared-session"), _window(2, session="shared-session")]
    harness = Harness(tmp_path, windows=windows)
    try:
        refs = harness.windows()
        assert harness.bind(refs[0], key="bind-a")["success"]
        assert harness.bind(refs[1], key="bind-b")["success"]
        entered, release = threading.Event(), threading.Event()
        harness.adapter.callback_entered, harness.adapter.callback_release = entered, release
        results = []
        first = threading.Thread(target=lambda: results.append(harness.coordinator.dispatch("desktop.action", _action_args(refs[0], "serial-a"))))
        second = threading.Thread(target=lambda: results.append(harness.coordinator.dispatch("desktop.action", _action_args(refs[1], "serial-b"))))
        first.start()
        assert entered.wait(2)
        second.start()
        time.sleep(0.05)
        assert harness.adapter.max_active_callbacks == 1
        release.set()
        first.join(3)
        second.join(3)
        assert not first.is_alive() and not second.is_alive()
        assert all(row["success"] for row in results)
        assert harness.adapter.max_active_callbacks == 1
    finally:
        if 'release' in locals():
            release.set()
        harness.close()


def test_unknown_callback_result_is_durable_and_never_reexecuted(tmp_path):
    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        assert harness.bind(token)["success"]
        harness.adapter.action_error = RuntimeError("platform response lost after dispatch")
        args = _action_args(token, "unknown-1")
        first = harness.coordinator.dispatch("desktop.action", args)
        row = _ops(harness, "unknown-1")
        assert first["success"] is False
        assert first["execution"]["status"] == "UNKNOWN"
        assert row[1] == "UNKNOWN"
        callback_count = harness.adapter.callback_counts["desktop.action"]
        replay = harness.coordinator.dispatch("desktop.action", args)
        assert replay == first
        assert harness.adapter.callback_counts["desktop.action"] == callback_count == 1
    finally:
        harness.close()


def test_window_process_birth_and_lease_expiry_fail_closed(tmp_path):
    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        old = harness.adapter.windows["WINDOW:1"]
        new_identity = WindowIdentity("fixture", "WINDOW:1", 1001, "different-birth", "sid:test-user", "desktop-1", "6.4.0.293")
        harness.adapter.windows["WINDOW:1"] = WindowObservation(new_identity, title=old.title, control_status=AVAILABLE)
        changed = harness.coordinator.dispatch("desktop.bind", {
            "project_id": "proj-1", "idempotency_key": "stale-window", "window_ref": token, "model_ref": "model-a-id",
        })
        assert changed["success"] is False
        assert changed["error"]["code"] == "WINDOW_IDENTITY_CHANGED"
        assert not [call for call in harness.engine.calls if call[0] == "desktop.binding.resolve"]

        expiring = Harness(tmp_path / "expiring")
        try:
            ref = expiring.windows()[0]
            expiring.clock_value[0] = 11.0
            expired = expiring.bind(ref)
            assert expired["success"] is False
            assert expired["error"]["code"] == "WINDOW_HANDLE_EXPIRED"
        finally:
            expiring.close()
    finally:
        harness.close()


def test_shell_execute_requires_both_host_control_and_trusted_code(tmp_path):
    harness = Harness(tmp_path, permissions={"READ", "HOST_CONTROL"})
    try:
        token = harness.windows()[0]
        assert harness.bind(token)["success"]
        result = harness.coordinator.dispatch("desktop.shell_execute", {
            "project_id": "proj-1", "idempotency_key": "shell-denied", "window_ref": token,
            "source_artifact": "artifact-1", "expected_model_ref": "model-a-id",
        })
        assert result["success"] is False
        assert result["data"]["status"] == BLOCKED_PERMISSION
        assert result["error"]["code"] == "PERMISSION_REQUIRED"
        assert not [call for call in harness.engine.calls if call[0] == "desktop.shell_execute"]
    finally:
        harness.close()


def test_capture_never_expands_to_full_desktop_and_adapter_cannot_fake_success(tmp_path):
    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        assert harness.bind(token)["success"]
        rejected = harness.coordinator.dispatch("desktop.capture", {
            "project_id": "proj-1", "idempotency_key": "capture-desktop", "window_ref": token, "region": "entire_desktop",
        })
        assert rejected["success"] is False
        assert rejected["error"]["code"] == "CAPTURE_SCOPE_REJECTED"
        assert not _ops(harness, "capture-desktop")

        class BadCapture(FixtureDesktopAdapter):
            def capture(self, identity, region):
                return {"verified": True, "region": region, "scope": "entire_desktop", "artifact_id": "fake", "sha256": "f" * 64}

        bad = Harness(tmp_path / "bad")
        try:
            bad.adapter = BadCapture()
            bad.adapter.store = bad.store
            bad.coordinator.adapter = bad.adapter
            ref = bad.windows()[0]
            assert bad.bind(ref)["success"]
            result = bad.coordinator.dispatch("desktop.capture", {
                "project_id": "proj-1", "idempotency_key": "capture-bad", "window_ref": ref, "region": "window",
            })
            assert result["success"] is False
            assert result["error"]["code"] == "CAPTURE_SCOPE_REJECTED"
            assert _ops(bad, "capture-bad")[1] == "UNKNOWN"
        finally:
            bad.close()
    finally:
        harness.close()


def test_capture_permission_preflight_precedes_model_binding_challenge_and_effect_marker(tmp_path):
    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        calls = []

        def deny_capture_permission(identity, region):
            calls.append((identity.process_id, region))
            raise DesktopOperationError(
                "PERMISSION_REQUIRED", "Screen Recording permission is unavailable",
                category=BLOCKED_PERMISSION, safe_retry=True,
            )

        harness.adapter.preflight_capture = deny_capture_permission
        result = harness.coordinator.dispatch("desktop.capture", {
            "project_id": "proj-1", "idempotency_key": "capture-preflight-denied",
            "window_ref": token, "region": "window",
        })
        assert result["success"] is False
        assert result["error"]["code"] == "PERMISSION_REQUIRED"
        assert result["error"]["safe_retry"] is True
        assert result["execution"]["status"] == "FAILED"
        assert _ops(harness, "capture-preflight-denied")[1] == "FAILED"
        assert calls == [(1001, "window")]
        assert harness.engine.calls == []
        assert harness.adapter.callback_counts.get("desktop.capture", 0) == 0
    finally:
        harness.close()


def test_standalone_migration_requires_save_copy_and_keeps_source_on_failure(tmp_path):
    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        harness.adapter.models["WINDOW:1"] = DesktopModelObservation(
            "STANDALONE", standalone_model_id="standalone-source-1", fingerprint="source-fingerprint", dirty=True,
        )
        no_copy = harness.coordinator.dispatch("desktop.migrate_standalone", {
            "project_id": "proj-1", "idempotency_key": "bad-save", "window_ref": token,
            "target_session_id": "session-target", "save_policy": {"mode": "save", "destination_path": str(tmp_path / "x.mph"), "overwrite": False},
        })
        assert no_copy["success"] is False
        assert no_copy["error"]["code"] == "SAVE_COPY_REQUIRED"

        harness.adapter.preserve_source = False
        destination = tmp_path / "partial-copy.mph"
        failed = harness.coordinator.dispatch("desktop.migrate_standalone", {
            "project_id": "proj-1", "idempotency_key": "migration-source-lost", "window_ref": token,
            "target_session_id": "session-target", "save_policy": {
                "mode": "save_copy", "destination_path": str(destination), "overwrite": False,
            },
        })
        assert failed["success"] is False
        assert failed["error"]["code"] == "SOURCE_MODEL_NOT_PRESERVED"
        assert failed["execution"]["status"] == "UNKNOWN"
        assert not destination.exists()
        assert not [call for call in harness.engine.calls if call[0] == "model.load"]
        assert harness.adapter.source_window_open is True
        calls = len([call for call in harness.engine.calls if call[0] == "model.load"])
        replay = harness.coordinator.dispatch("desktop.migrate_standalone", {
            "project_id": "proj-1", "idempotency_key": "migration-source-lost", "window_ref": token,
            "target_session_id": "session-target", "save_policy": {
                "mode": "save_copy", "destination_path": str(destination), "overwrite": False,
            },
        })
        assert replay == failed
        assert len([call for call in harness.engine.calls if call[0] == "model.load"]) == calls
    finally:
        harness.close()


def test_migration_returns_loaded_managed_model_without_switching_source_window(tmp_path):
    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        source = DesktopModelObservation(
            "STANDALONE", standalone_model_id="standalone-source-1", fingerprint="source-fingerprint", dirty=True,
        )
        harness.adapter.models["WINDOW:1"] = source
        harness.adapter.show_model_error = RuntimeError("migration must not ask the source window to show a server model")
        destination = tmp_path / "saved but not migrated.mph"
        migrated = harness.coordinator.dispatch("desktop.migrate_standalone", {
            "project_id": "proj-1", "idempotency_key": "migration-no-ui-switch", "window_ref": token,
            "target_session_id": "session-target", "save_policy": {
                "mode": "save_copy", "destination_path": str(destination), "overwrite": False,
            },
        })
        assert migrated["success"] is True
        assert migrated["data"]["managed_model_loaded"] is True
        assert migrated["data"]["desktop_binding_verified"] is False
        assert migrated["data"]["target_model_ref"]["session_id"] == "session-target"
        assert harness.adapter.show_model_calls == []
        assert destination.is_file()
        assert harness.adapter.models["WINDOW:1"] == source
        assert harness.adapter.source_window_open is True
    finally:
        harness.close()


def test_migration_waits_for_profiled_completion_before_hash_publish_or_load(tmp_path):
    """A writer paused beyond the old quiet window is not hashed or published early."""
    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        harness.adapter.models["WINDOW:1"] = DesktopModelObservation(
            "STANDALONE", standalone_model_id="standalone-source-1",
            fingerprint="source-fingerprint", dirty=True,
        )
        harness.adapter.save_copy_delay_seconds = 2.25
        destination = tmp_path / "delayed-completion.mph"
        result = harness.coordinator.dispatch("desktop.migrate_standalone", {
            "project_id": "proj-1", "idempotency_key": "migration-delayed-completion",
            "window_ref": token, "target_session_id": "session-target",
            "save_policy": {"mode": "save_copy", "destination_path": str(destination), "overwrite": False},
        })
        assert result["success"] is True
        assert destination.read_bytes() == b"fixture save-copy bytes"
        assert result["data"]["saved_copy"]["sha256"] == sha256(b"fixture save-copy bytes").hexdigest()
        assert len([call for call in harness.engine.calls if call[0] == "model.load"]) == 1
        assert harness.adapter._save_copy_state == "complete"
    finally:
        harness.close()


def test_migration_with_unconfirmed_native_completion_is_unknown_and_never_publishes(tmp_path, monkeypatch):
    from comsol_mcp._desktop_service import DesktopCoordinator as CoordinatorType

    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        harness.adapter.models["WINDOW:1"] = DesktopModelObservation(
            "STANDALONE", standalone_model_id="standalone-source-1",
            fingerprint="source-fingerprint", dirty=True,
        )
        harness.adapter.save_copy_delay_seconds = 0.05
        harness.adapter.save_copy_never_completes = True
        original_wait = CoordinatorType.__dict__["_wait_for_save_copy_completion"]

        def short_wait(self, lease_token, identity, *, timeout_s=120.0):
            return original_wait(self, lease_token, identity, timeout_s=0.45)

        monkeypatch.setattr(
            CoordinatorType, "_wait_for_save_copy_completion", short_wait,
        )
        destination = tmp_path / "unconfirmed.mph"
        result = harness.coordinator.dispatch("desktop.migrate_standalone", {
            "project_id": "proj-1", "idempotency_key": "migration-no-completion",
            "window_ref": token, "target_session_id": "session-target",
            "save_policy": {"mode": "save_copy", "destination_path": str(destination), "overwrite": False},
        })
        assert result["success"] is False
        assert result["error"]["code"] == "SAVE_COPY_COMPLETION_UNKNOWN"
        assert result["error"]["safe_retry"] is False
        assert result["execution"]["status"] == "UNKNOWN"
        assert not destination.exists()
        assert not [call for call in harness.engine.calls if call[0] == "model.load"]
    finally:
        harness.close()


def test_migration_rejects_staged_hardlink_before_fchmod_publish_or_load(tmp_path, monkeypatch):
    import tempfile
    import comsol_mcp._desktop_service as desktop_service

    tmp_path.chmod(0o700)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        harness.adapter.models["WINDOW:1"] = DesktopModelObservation(
            "STANDALONE", standalone_model_id="standalone-source-1",
            fingerprint="source-fingerprint", dirty=True,
        )
        hardlink = tmp_path / "unowned-hardlink.mph"
        destination = tmp_path / "must-not-publish.mph"
        harness.adapter.save_copy_hardlink_path = hardlink
        fchmod_calls = []
        monkeypatch.setattr(desktop_service.os, "fchmod", lambda *_args: fchmod_calls.append(True))
        result = harness.coordinator.dispatch("desktop.migrate_standalone", {
            "project_id": "proj-1", "idempotency_key": "migration-hardlink-stage",
            "window_ref": token, "target_session_id": "session-target",
            "save_policy": {"mode": "save_copy", "destination_path": str(destination), "overwrite": False},
        })
        assert result["success"] is False
        assert result["error"]["code"] == "SAVE_COPY_UNVERIFIED"
        assert result["execution"]["status"] == "UNKNOWN"
        assert fchmod_calls == []
        assert hardlink.read_bytes() == b"fixture save-copy bytes"
        assert not destination.exists()
        assert harness.save_copy_publish_calls == 0
        assert not [call for call in harness.engine.calls if call[0] == "model.load"]
    finally:
        harness.close()


def test_migration_source_id_change_after_load_is_unknown_and_never_replays(tmp_path):
    from dataclasses import replace

    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        source = DesktopModelObservation("STANDALONE", standalone_model_id="standalone-source-1",
                                         fingerprint="source-fingerprint", dirty=True)
        harness.adapter.models["WINDOW:1"] = source
        original_engine = harness.engine

        def load_then_change_id(operation, arguments, model_ref, context):
            result = original_engine(operation, arguments, model_ref, context)
            if operation == "model.load":
                harness.adapter.models["WINDOW:1"] = replace(source, standalone_model_id="standalone-source-2")
            return result

        harness.coordinator.engine_queue = load_then_change_id
        destination = tmp_path / "source-id-drift.mph"
        arguments = {
            "project_id": "proj-1", "idempotency_key": "migration-source-id-drift", "window_ref": token,
            "target_session_id": "session-target", "save_policy": {
                "mode": "save_copy", "destination_path": str(destination), "overwrite": False,
            },
        }
        failed = harness.coordinator.dispatch("desktop.migrate_standalone", arguments)
        assert failed["success"] is False
        assert failed["error"]["code"] == "SOURCE_MODEL_NOT_PRESERVED"
        assert failed["execution"]["status"] == "UNKNOWN"
        assert destination.is_file()
        count = len([call for call in original_engine.calls if call[0] == "model.load"])
        replay = harness.coordinator.dispatch("desktop.migrate_standalone", arguments)
        assert replay == failed
        assert len([call for call in original_engine.calls if call[0] == "model.load"]) == count == 1
    finally:
        harness.close()


def test_private_save_copy_waits_for_delayed_writer_to_finish(tmp_path, monkeypatch):
    """A transient partial UI Save Copy is not published as a complete file."""
    import hashlib
    import os
    import tempfile
    from comsol_mcp._desktop_service import (
        DesktopDispatchContext,
        _create_private_save_copy_stage,
        _verified_private_save_copy_file,
    )

    tmp_path.chmod(0o700)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    context = DesktopDispatchContext(
        "desktop.migrate_standalone", "request-delayed", "op-delayed", "job-delayed",
        "idempotency-delayed", "a" * 64, "proj-1",
    )
    stage_root, stage_identity = _create_private_save_copy_stage(context)
    staged = stage_root / "model.mph"
    full_bytes = b"partial MPH prefix" + b"completed writer tail" * 8192
    staged.write_bytes(full_bytes[:len(b"partial MPH prefix")])
    staged.chmod(0o600)
    errors = []

    def finish_later():
        try:
            time.sleep(0.28)
            with staged.open("ab") as stream:
                stream.write(full_bytes[len(b"partial MPH prefix"):])
                stream.flush()
                os.fsync(stream.fileno())
        except Exception as exc:  # surfaced below as a test failure
            errors.append(exc)

    writer = threading.Thread(target=finish_later)
    writer.start()
    try:
        receipt = _verified_private_save_copy_file(stage_root, staged, stage_identity,
                                                   completion_verified=True, timeout_s=4)
        writer.join(timeout=3)
        assert not writer.is_alive() and not errors
        assert receipt["size_bytes"] == len(full_bytes)
        assert receipt["sha256"] == hashlib.sha256(full_bytes).hexdigest()
    finally:
        writer.join(timeout=3)


def test_private_save_copy_rejects_named_file_replacement_during_pinned_hash(tmp_path, monkeypatch):
    """Pinned bytes plus a substituted pathname remains UNKNOWN, never publishable."""
    import hashlib
    import os
    import tempfile
    import comsol_mcp._desktop_service as desktop_service

    tmp_path.chmod(0o700)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    context = desktop_service.DesktopDispatchContext(
        "desktop.migrate_standalone", "request-race", "op-race", "job-race",
        "idempotency-race", "b" * 64, "proj-1",
    )
    stage_root, stage_identity = desktop_service._create_private_save_copy_stage(context)
    staged = stage_root / "model.mph"
    original_bytes = b"owned model bytes" * 131072
    staged.write_bytes(original_bytes)
    staged.chmod(0o600)
    before = staged.lstat()
    original_read = os.read
    replaced = False

    def replace_name_after_hash_starts(fd, size):
        nonlocal replaced
        current = os.fstat(fd)
        if not replaced and (current.st_dev, current.st_ino) == (before.st_dev, before.st_ino):
            replaced = True
            staged.rename(stage_root / "model.original")
            staged.write_bytes(b"foreign replacement")
            staged.chmod(0o600)
        return original_read(fd, size)

    monkeypatch.setattr(os, "read", replace_name_after_hash_starts)
    with pytest.raises(desktop_service.DesktopOperationError) as caught:
        desktop_service._verified_private_save_copy_file(stage_root, staged, stage_identity,
                                                          completion_verified=True, timeout_s=4)
    assert replaced
    assert caught.value.code == "SAVE_COPY_CHANGED"
    assert caught.value.safe_retry is False
    assert (stage_root / "model.original").read_bytes() == original_bytes
    assert staged.read_bytes() == b"foreign replacement"


def test_second_live_coordinator_does_not_reconcile_another_owners_running_claim(tmp_path):
    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        assert harness.bind(token)["success"]
        entered, release = threading.Event(), threading.Event()
        harness.adapter.callback_entered, harness.adapter.callback_release = entered, release
        args = _action_args(token, "shared-running-operation")
        owner_result = []
        owner_thread = threading.Thread(target=lambda: owner_result.append(harness.coordinator.dispatch("desktop.action", args)))
        owner_thread.start()
        assert entered.wait(2)

        other = DesktopCoordinator(
            store=harness.store,
            adapter=harness.adapter,
            authorize=harness.coordinator.authorize,
            engine_queue=harness.engine,
            resolve_action=harness.coordinator.resolve_action,
            resolve_artifact=harness.coordinator.resolve_artifact,
            authorize_save_copy=harness.coordinator.authorize_save_copy,
            handle_ttl_s=10,
            clock=lambda: harness.clock_value[0],
        )
        waiting = other.dispatch("desktop.action", args)
        assert waiting["success"] is False
        assert waiting["error"]["code"] == "DESKTOP_OPERATION_OWNER_UNVERIFIED"
        operation = harness.store.get_operation(_ops(harness, "shared-running-operation")[0])
        job = harness.store.operation_job(operation["operation_id"])
        assert operation["status"] == job["status"] == "RUNNING"
        assert operation["result"] is None and job["result"] is None
        assert harness.adapter.callback_counts["desktop.action"] == 1

        release.set()
        owner_thread.join(3)
        assert not owner_thread.is_alive()
        assert owner_result[0]["success"] is True
        operation = harness.store.get_operation(operation["operation_id"])
        job = harness.store.operation_job(operation["operation_id"])
        assert operation["status"] == job["status"] == "SUCCEEDED"
        assert operation["result"] == owner_result[0]
    finally:
        if "release" in locals():
            release.set()
        harness.close()


def test_native_factory_is_not_a_fixture_and_keeps_control_capability_unsupported(monkeypatch):
    # Software fixture only: do not query actual observer Accessibility trust.
    import sys
    from types import SimpleNamespace
    monkeypatch.setitem(sys.modules, "ApplicationServices", SimpleNamespace(AXIsProcessTrusted=lambda: False))
    adapter = create_native_metadata_adapter()
    if sys.platform == "darwin":
        # The capture preflight has a separate Screen Recording permission.
        # Never probe the caller's real grant or pass a fixture window to it.
        monkeypatch.setattr(adapter.gateway, "permissions", lambda: {
            "accessibility_trusted": False, "screen_capture_allowed": False,
        })
    assert not isinstance(adapter, FixtureDesktopAdapter)
    assert isinstance(adapter, MetadataOnlyDesktopAdapter)
    status = adapter.status()
    assert status.get("control_status") == UNSUPPORTED_CONTROL
    assert status.get("native_evidence") == "NOT_RUN"
    assert status.get("source_capabilities", {}).get("desktop.status") == "PROCESS_WINDOW_IDENTITY_SOURCE_IMPLEMENTED"
    assert status.get("operation_gaps", {}).get("desktop.capture", "").startswith("UNSUPPORTED_CONTROL")
    with pytest.raises(DesktopOperationError, match="selector profile"):
        adapter.show_model(_window().identity, MODEL)
    with pytest.raises(DesktopOperationError):
        adapter.capture(_window().identity, "window")


def _label_challenge_engine(harness: Harness, label_get):
    """Route desktop.bind through the native label challenge with an exact revision."""
    original = harness.engine

    def engine(operation, arguments, model_ref, context):
        if operation == "desktop.binding.label_get":
            original.calls.append((operation, dict(arguments), model_ref, context))
            return label_get(dict(arguments))
        result = original(operation, arguments, model_ref, context)
        if operation in {"desktop.binding.resolve", "desktop.binding.inspect"}:
            return {**result, "data": {**result["data"], "revision": 7}}
        return result

    harness.coordinator.engine_queue = engine
    harness.adapter.models["WINDOW:1"] = DesktopModelObservation(
        "UNVERIFIED", server_endpoint=ENDPOINT, active_model_label="owned-copy",
    )
    return engine


def test_unresolved_raised_label_read_keeps_unknown_and_fences_the_parent_job(tmp_path):
    from comsol_mcp._execution_contract import ExecutionContractError

    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]
        label_reads = []

        def label_get(arguments):
            label_reads.append(arguments)
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN", "legacy callback raised after read dispatch",
                stage="post_dispatch", details={"cause_type": "JavaWorkerError"},
            )

        _label_challenge_engine(harness, label_get)
        result = harness.coordinator.dispatch("desktop.bind", {
            "project_id": "proj-1", "idempotency_key": "raised-unknown-label-read",
            "window_ref": token, "model_ref": "model-a-id",
        })
        assert label_reads == [{"project_id": "proj-1", "expected_revision": 7}]
        assert result["success"] is False
        assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        assert result["error"]["safe_retry"] is False
        assert result["execution"]["status"] == "UNKNOWN"
        operation_id = result["execution"]["operation_id"]
        assert harness.store.get_operation(operation_id)["status"] == "UNKNOWN"
        job = harness.store.operation_job(operation_id)
        assert job["status"] == "UNKNOWN"
        assert job["job_id"] in {row["job_id"] for row in harness.store.unresolved_jobs()}
        assert harness.adapter.callback_counts == {}
    finally:
        harness.close()


def test_unresolved_returned_label_read_keeps_unknown_and_fences_the_parent_job(tmp_path):
    harness = Harness(tmp_path)
    try:
        token = harness.windows()[0]

        def label_get(arguments):
            return {"success": False, "data": {"execution_state_unknown": True}, "error": {
                "code": "EXECUTION_STATE_UNKNOWN", "message": "worker reported an unresolved read",
                "safe_retry": False,
            }, "execution": {"status": "UNKNOWN"}}

        _label_challenge_engine(harness, label_get)
        result = harness.coordinator.dispatch("desktop.bind", {
            "project_id": "proj-1", "idempotency_key": "returned-unknown-label-read",
            "window_ref": token, "model_ref": "model-a-id",
        })
        assert result["success"] is False
        assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        assert result["error"]["safe_retry"] is False
        assert result["execution"]["status"] == "UNKNOWN"
        operation_id = result["execution"]["operation_id"]
        assert harness.store.get_operation(operation_id)["status"] == "UNKNOWN"
        job = harness.store.operation_job(operation_id)
        assert job["status"] == "UNKNOWN"
        assert job["job_id"] in {row["job_id"] for row in harness.store.unresolved_jobs()}
        assert harness.adapter.callback_counts == {}
    finally:
        harness.close()


def test_engine_call_preserves_unresolved_state_and_never_advertises_a_retry(tmp_path):
    from comsol_mcp._execution_contract import ExecutionContractError, pre_dispatch_failure

    harness = Harness(tmp_path)
    try:
        context = DesktopDispatchContext(
            "desktop.bind", "request-1", "operation-1", "job-1", "key-1", "b" * 64, "proj-1",
        )
        worker_unknown = ExecutionContractError("EXECUTION_STATE_UNKNOWN", "worker state unknown",
                                                stage="post_dispatch")
        harness.coordinator.engine_queue = lambda *_args: (_ for _ in ()).throw(worker_unknown)
        with pytest.raises(DesktopOperationError) as raised:
            harness.coordinator._engine_call("desktop.binding.label_get", {}, MODEL.model_ref, context, mutating=False)
        assert raised.value.code == "EXECUTION_STATE_UNKNOWN"
        assert raised.value.safe_retry is False
        assert raised.value.unknown_state is True

        harness.coordinator.engine_queue = lambda *_args: (_ for _ in ()).throw(RuntimeError("queue died"))
        with pytest.raises(DesktopOperationError) as generic:
            harness.coordinator._engine_call("desktop.binding.label_get", {}, MODEL.model_ref, context, mutating=False)
        assert generic.value.code == "ENGINE_QUEUE_STATE_UNKNOWN"
        assert generic.value.safe_retry is False
        assert generic.value.unknown_state is True

        proven = pre_dispatch_failure("ENGINE_UNRESPONSIVE", "never dispatched", RuntimeError("x"), safe_retry=True)
        harness.coordinator.engine_queue = lambda *_args: (_ for _ in ()).throw(proven)
        with pytest.raises(DesktopOperationError) as refusal:
            harness.coordinator._engine_call("desktop.binding.label_get", {}, MODEL.model_ref, context, mutating=False)
        assert refusal.value.safe_retry is True
        assert refusal.value.unknown_state is False

        harness.coordinator.engine_queue = lambda *_args: {"success": False, "data": {"engine_dispatched": False}, "error": {
            "code": "UNSUPPORTED_CONTROL", "message": "route unavailable", "stage": "validation", "safe_retry": True,
        }}
        with pytest.raises(DesktopOperationError) as rejected:
            harness.coordinator._engine_call("desktop.binding.inspect", {}, MODEL.model_ref, context, mutating=True)
        assert rejected.value.code == "UNSUPPORTED_CONTROL"
        assert rejected.value.safe_retry is True
        assert rejected.value.unknown_state is False
    finally:
        harness.close()
