"""W15e Desktop authorization security regression matrix — software fixtures only.

Scope: the T45 audit in
/Volumes/SSD/Comsol-MCP/.v54-audit-20261205/dev_v56/w15c_dist_and_t45/report.md
(lines 66-92) plus the concurrent W15e daemon-fix review notes.  These tests
pin the observable authorization contract for the Desktop catalog: session
resolution must be exact and project-bound (missing, wrong-project, retired,
revoked, and ambiguous sessions all refuse with no engine or adapter effect);
the startup host-permission ceiling is frozen at daemon start and live
ceilings are enforced even when project policy is fully permissive; current
project authorization (a real, unpatched ProjectAuthority over a persisted
project record) and the selected session's current ledger grant must both
hold, independent of the default service ledger; refusal is fail-closed
before any durable claim; and every grant is rechecked before each
individual adapter or Worker effect, including SERVER-binding
desktop.select_node, desktop.capture, desktop.shell_execute, and migration
save-copy/load.  A post-claim (queue-delay) revocation must stop the
disallowed effect and terminate FAILED when no effect started, or UNKNOWN
when an earlier effect already ran.

All adapters and Workers here are injected software fakes.  A green result
proves only this checkout's software routing/authorization behavior; it is
not a live window binding, a native Desktop/COMSOL effect, or native
acceptance.  Test names containing 'contract_fix' assert the recommended
post-fix contract rather than a historically passing one.  Four of them
(claim-time grant revocation, mid-effect project_write revocation, missing
project record on the legacy lane, and permissive-policy versus host-ceiling
independence) were red on the earlier W15e daemon snapshot, where a request
that already owned its durable claim was admitted unconditionally and every
effect-time recheck was bypassed.  They now pass against the current
uncommitted daemon, which pins one session capture per request, rechecks that
pinned identity before each effect, and intersects the selected session ledger
with both the current and the frozen start-time host ceilings.  Every result
here is therefore bound to the daemon snapshot it ran against and must be
re-run at the W15 freeze.
"""
from __future__ import annotations

import json
import hashlib
from pathlib import Path

import pytest

from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._desktop_service import DesktopModelObservation, TrustedSourceArtifact
from comsol_mcp._execution_contract import ExecutionContractError, SessionLedger
from comsol_mcp._execution_service import ExecutionService
from comsol_mcp._managed_backend import ManagedBackend
from comsol_mcp._session_context import (
    CanonicalSocket,
    SessionEndpointIdentity,
    SessionRuntimeConfig,
    SessionRuntimeContext,
)
from comsol_mcp._session_lifecycle import new_lifecycle_record
from test_desktop_service import FixtureDesktopAdapter

ALL_GRANTS = frozenset({"inspect", "project_write", "compute", "trusted_code", "host_control"})
MANAGED_ENDPOINT = "127.0.0.1:2040"
DEFAULT_ENDPOINT = "127.0.0.1:2036"


class SoftwareWorker:
    """Injected RPC seam. No process, Java, socket, or platform call exists here."""

    def __init__(self, *, server_instance_id: str, fingerprint: str):
        self.server_instance_id = server_instance_id
        self.fingerprint = fingerprint
        self.trace: list[dict] = []
        self.tagset: list[str] = []
        self.loaded_tag: str | None = None
        self.serial = 0
        self.java = self
        self.on_snapshot = None
        self.scope = None

    def operation_context(self, operation_id, on_request_event):
        import contextlib

        @contextlib.contextmanager
        def lane():
            self.scope = operation_id
            try:
                yield
            finally:
                self.scope = None

        return lane()

    def health(self):
        return {"connected": True, "instance_id": "worker-b", "generation": 1,
                "server": MANAGED_ENDPOINT}

    def _record(self, method, **details):
        self.trace.append({"method": method, "scope": self.scope, **details})

    def tags(self):
        self._record("tags")
        return list(self.tagset)

    def uniquetag(self, prefix):
        self._record("uniquetag")
        self.serial += 1
        return prefix + str(self.serial)

    def load(self, path, *, tag):
        self._record("load", path=str(path), tag=tag)
        self.tagset.append(tag)
        self.loaded_tag = tag
        return self

    def tag(self):
        return self.loaded_tag

    def model_snapshot(self, tag):
        self._record("model_snapshot", tag=tag)
        hook, self.on_snapshot = self.on_snapshot, None
        if hook is not None:
            hook()
        return {"model_tag": tag, "server_instance_id": self.server_instance_id,
                "fingerprint": self.fingerprint, "external_event_counter": 0}

    def start(self, *a, **kw):
        raise AssertionError("no real start exists in this fixture")

    connect = remove = start


class TrackedAdapter(FixtureDesktopAdapter):
    """FixtureDesktopAdapter plus an explicit effect-call ledger."""

    def __init__(self):
        super().__init__()
        self.effect_calls: list[str] = []
        self.verify_hook = None
        self.revalidate_hook = None

    def revalidate_window(self, identity):
        """One-shot seam right after the durable claim and before any effect."""
        hook, self.revalidate_hook = self.revalidate_hook, None
        if hook is not None:
            hook()
        return super().revalidate_window(identity)

    def select_node(self, identity, path):
        self.effect_calls.append("select_node")
        return super().select_node(identity, path)

    def capture(self, identity, region):
        self.effect_calls.append("capture")
        return super().capture(identity, region)

    def shell_execute(self, identity, artifact):
        self.effect_calls.append("shell_execute")
        return super().shell_execute(identity, artifact)

    def perform_action(self, identity, plan):
        self.effect_calls.append("perform_action")
        return super().perform_action(identity, plan)

    def show_model(self, identity, snapshot):
        self.effect_calls.append("show_model")
        return super().show_model(identity, snapshot)

    def save_copy(self, identity, destination, source=None):
        self.effect_calls.append("save_copy")
        return super().save_copy(identity, destination, source)

    def verify_source_preserved(self, identity, source):
        self.effect_calls.append("verify_source_preserved")
        hook, self.verify_hook = self.verify_hook, None
        if hook is not None:
            hook()
        return super().verify_source_preserved(identity, source)


class Harness:
    """Real ControlDaemon + real ProjectAuthority over a persisted project.

    project_authority.authorize_operation is deliberately never patched: every
    Desktop grant decision must pass the genuine store-backed project record,
    the frozen start-time grant ceiling, and the live permission provider,
    exactly as in production software routing.  The project is created first
    while the default ledger is still permissive (project.create consumes live
    grants), and only then are the requested default/managed ledger
    permissions applied, so each test starts from its scenario's grants with
    the project record already persisted.
    """

    def __init__(self, root: Path, monkeypatch, *, default_permissions=ALL_GRANTS,
                 managed_permissions=ALL_GRANTS, host_control_ceiling=True,
                 trusted_code_ceiling=True, policy_permissions=ALL_GRANTS,
                 alt_session=False, standalone_window=False, create_project=True):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("COMSOL_MCP_TRUSTED_CODE", "1" if trusted_code_ceiling else "0")
        if host_control_ceiling:
            monkeypatch.setenv("COMSOL_MCP_HOST_CONTROL", "1")
        else:
            monkeypatch.delenv("COMSOL_MCP_HOST_CONTROL", raising=False)
        self.adapter = TrackedAdapter()
        if standalone_window:
            self.adapter.models["WINDOW:1"] = DesktopModelObservation(
                "STANDALONE", standalone_model_id="standalone-1",
                fingerprint="source-fingerprint", dirty=True)
        else:
            self.adapter.models["WINDOW:1"] = DesktopModelObservation(
                "SERVER", MANAGED_ENDPOINT, "m-target", fingerprint="f" * 64)
        default_worker = SoftwareWorker(server_instance_id="server-default", fingerprint="e" * 64)
        default_ledger = SessionLedger("default", "server-default", permissions=set(ALL_GRANTS))
        default_service = ExecutionService(default_ledger, default_worker, project_root=self.root)
        self.daemon = ControlDaemon(self.root / "daemon", service=default_service,
                                    desktop_adapter=self.adapter, project_root=self.root)
        self.adapter.store = self.daemon.store
        self.daemon.backend.endpoint_key = DEFAULT_ENDPOINT
        self.default_service = default_service
        self.default_worker = default_worker

        self.project_id = None
        self.workspace = None
        if create_project:
            created = self.daemon.dispatch({
                "operation": "project.create",
                "arguments": {"label": "W15e authorization matrix", "workspace": "ws",
                              "policy": {"permissions": sorted(policy_permissions),
                                         "timeouts": {}}},
                "execution": {"idempotency_key": "w15e-project-create",
                              "request_id": "w15e-project-create"},
            })
            assert created["success"] is True, created
            self.project_id = created["data"]["project"]["project_id"]
            self.workspace = self.root / "ws"

        self.alt_worker = None
        self.alt_service = None
        self.alt_backend = None
        self.target_ref = None
        self.primary_ref = None
        self.target_service = None
        self.target_backend = None
        self.target_worker = None
        self.session_backends: list[ManagedBackend] = []
        if create_project:
            self._register_session("target", 2040, "server-b", "f" * 64, bind_tag="m-target")
            self.target_ref = self.primary_ref
            if alt_session:
                self._register_session("alt", 2042, "server-c", "a" * 64, bind_tag="m-target")

        # Scenario grants take effect only after the durable project record
        # and session bindings exist, so denial tests never confuse a
        # creation-time PERMISSION_DENIED with the Desktop decision.
        _replace_permissions(default_service.ledger, default_permissions)
        if self.target_service is not None:
            _replace_permissions(self.target_service.ledger, managed_permissions)

        status = self.daemon.dispatch({"operation": "desktop.status",
                                       "arguments": {"project_id": self.project_id or "p"}})
        assert status["success"] is True, status
        self.window = status["data"]["windows"][0]["window_ref"]
        self.adapter.effect_calls.clear()
        if self.target_worker is not None:
            self.target_worker.trace.clear()

    @staticmethod
    def _noop():
        pass

    def _register_session(self, session_id: str, port: int, server_instance_id: str,
                          fingerprint: str, *, bind_tag: str | None = None,
                          worker_instance_id: str = "worker-b", epoch: int = 1,
                          save_lifecycle: bool = True):
        project_id = self.project_id
        worker = SoftwareWorker(server_instance_id=server_instance_id, fingerprint=fingerprint)
        ledger = SessionLedger(session_id, server_instance_id, permissions=set(ALL_GRANTS))
        service = ExecutionService(ledger, worker, project_root=self.root)
        backend = ManagedBackend(self.root / session_id, self.daemon.store, service=service,
                                 worker=worker, project_root=self.root)
        backend.worker_identity = {"runtime_id": "fixture", "worker_instance_id": worker_instance_id,
                                   "connection_epoch": epoch, "server_instance_id": server_instance_id,
                                   "server_ownership": "shared",
                                   "observed_peer": {"address": "127.0.0.1", "port": port}}
        backend.endpoint_key = f"127.0.0.1:{port}"
        runtime = SessionRuntimeConfig("fixture", "6.4.0.293", self.root,
                                       self.root / "NOT_EXECUTED-java",
                                       (self.root / "NOT_LOADED.jar",), self.root, self.root)
        context = SessionRuntimeContext(
            project_id, session_id, self.root, runtime,
            SessionEndpointIdentity("127.0.0.1", port, 1,
                                    observed_peer=CanonicalSocket("127.0.0.1", port)),
            backend=backend, worker_instance_id=worker_instance_id, worker=worker, service=service,
            client=worker, client_connected=True, current_model=object(),
            current_model_origin="foreign", current_model_path="foreign.mph")
        self.daemon.session_registry.register(context)
        self.daemon._session_backends[(project_id, session_id)] = backend
        self.daemon._session_worker_handles[(project_id, session_id)] = worker
        self.session_backends.append(backend)
        if save_lifecycle:
            self.daemon.session_lifecycle.save(new_lifecycle_record(
                project_id=project_id, session_id=session_id, state="CONNECTED", runtime_id="fixture",
                endpoint={"host": "127.0.0.1", "port": port}, client_state="CONNECTED",
                server_state="SHARED", server_ownership="shared",
                worker_instance_id=worker_instance_id,
                worker_epoch=epoch, server_instance_id=server_instance_id))
        if session_id == "target":
            self.target_service, self.target_backend, self.target_worker = service, backend, worker
        else:
            self.alt_service, self.alt_backend, self.alt_worker = service, backend, worker
        if bind_tag is not None:
            bound = service.bind_model(bind_tag, ownership="mcp_owned")
            ref = bound["execution"]["model_ref"]
            backend._bind_model_project(ref, project_id)
            self.daemon.store.put_metadata("revisions", backend._model_project_key(ref),
                                           {"model_ref": ref, "project_id": project_id,
                                            "revision": 0})
            if session_id == "target":
                self.primary_ref = ref
            worker.trace.clear()
        return service, backend, worker

    def add_live_session(self, session_id: str, port: int, *, server_instance_id: str = "server-b",
                         fingerprint: str = "f" * 64, bind_tag: str | None = "m-target"):
        """Register one more live, project-bound session for this project."""
        return self._register_session(session_id, port, server_instance_id, fingerprint,
                                      bind_tag=bind_tag)

    def replace_session_worker(self, session_id: str = "target", *, port: int = 2040,
                               server_instance_id: str = "server-b", fingerprint: str = "f" * 64,
                               worker_instance_id: str = "worker-replacement", epoch: int = 2):
        """Swap the Worker handle behind an unchanged session/server identity.

        The durable ref was issued by the previous Worker. A replacement must
        invalidate that ref for both handles, exactly as the managed contract
        states for a Worker replacement that leaves the COMSOL Server alive.
        Returns (previous_worker, replacement_worker).
        """
        key = (self.project_id, session_id)
        old_context = self.daemon.session_registry.get(*key)
        old_worker = self.daemon._session_worker_handles[key]
        self.daemon.session_registry.remove(*key, expected=old_context)
        _service, _backend, replacement = self._register_session(
            session_id, port, server_instance_id, fingerprint, bind_tag="m-target",
            worker_instance_id=worker_instance_id, epoch=epoch, save_lifecycle=False)
        record = self.daemon.session_lifecycle.get(*key)
        self.daemon.session_lifecycle.save(
            {**record, "state": "CONNECTED", "client_state": "CONNECTED",
             "worker_instance_id": worker_instance_id, "worker_epoch": epoch},
            expected_revision=record["revision"])
        return old_worker, replacement

    # -- seams used by tests ------------------------------------------------

    def dispatch(self, operation: str, arguments: dict, *, project: str | None = None):
        merged = {"project_id": project or self.project_id, **arguments}
        return self.daemon.dispatch({"operation": operation, "arguments": merged, "execution": {}})

    def bind(self, key: str = "bind", ref=None) -> dict:
        return self.dispatch("desktop.bind", {"idempotency_key": key, "window_ref": self.window,
                                              "model_ref": json.dumps(ref or self.target_ref)})

    def migrate(self, key: str, *, target_session: str = "target") -> dict:
        destination = self.workspace / f"copy-{key}.mph"
        return self.dispatch("desktop.migrate_standalone", {
            "idempotency_key": key, "window_ref": self.window,
            "target_session_id": target_session,
            "save_policy": {"mode": "save_copy", "destination_path": str(destination),
                            "overwrite": False}})

    def select_node(self, key: str) -> dict:
        return self.dispatch("desktop.select_node", {
            "idempotency_key": key, "window_ref": self.window,
            "path": {"segments": [{"accessor": "geometry"}]}})

    def capture(self, key: str) -> dict:
        return self.dispatch("desktop.capture", {"idempotency_key": key,
                                                 "window_ref": self.window, "region": "window"})

    def install_fixture_shell_artifact(self, *, artifact_id: str = "trusted-fixture-source") -> str:
        """Supply an already-attested source artifact so shell reaches its gate.

        Production provenance binds a registered ArtifactStore object to host,
        engine and server identities; that machinery is out of scope here.  The
        seam is installed deliberately so the only variable left in the shell
        path is the trusted_code authority, and a positive control proves the
        adapter effect is reachable before any denial is asserted.
        """
        content = b"public Java source for the software fixture"
        artifact = TrustedSourceArtifact(artifact_id=artifact_id, sha256=hashlib.sha256(content).hexdigest(),
                                         size=len(content), provenance="fixture-provenance", content=content)
        self.daemon.desktop.resolve_artifact = (
            lambda project_id, requested: artifact if requested == artifact_id else None)
        return artifact_id

    def shell(self, key: str, *, ref=None, artifact_id: str = "unregistered-fixture-artifact") -> dict:
        return self.dispatch("desktop.shell_execute", {
            "idempotency_key": key, "window_ref": self.window,
            "source_artifact": artifact_id,
            "expected_model_ref": json.dumps(ref or self.target_ref)})

    def bind_legacy_model(self, key: str, *, tag: str = "m-legacy") -> dict:
        """Register a default-service model and mirror the fixture window onto it."""
        bound = self.default_service.bind_model(tag)
        ref = bound["execution"]["model_ref"]
        self.daemon.backend._bind_model_project(ref, self.project_id)
        self.daemon.store.put_metadata("revisions", self.daemon.backend._model_project_key(ref),
                                       {"model_ref": ref, "project_id": self.project_id,
                                        "revision": 0})
        self.adapter.models["WINDOW:1"] = DesktopModelObservation(
            "SERVER", DEFAULT_ENDPOINT, tag, fingerprint="e" * 64)
        self.default_worker.trace.clear()
        return ref

    def revoke_host_grants_everywhere(self) -> None:
        for ledger in (self.default_service.ledger, self.target_service.ledger):
            ledger.permissions.discard("host_control")
        self.daemon.backend.host_permission_ceiling.discard("host_control")
        self.target_backend.host_permission_ceiling.discard("host_control")

    def revoke_project_write_everywhere(self) -> None:
        for ledger in (self.default_service.ledger, self.target_service.ledger):
            ledger.permissions.discard("project_write")
        self.daemon.backend.host_permission_ceiling.discard("project_write")
        self.target_backend.host_permission_ceiling.discard("project_write")

    def set_project_policy(self, permissions, *, key: str) -> dict:
        """Narrow or widen the persisted project policy on the real catalog route.

        This goes through project.policy_set (durable, host_control-gated,
        authorization-ref-carrying), never by editing the stored record, so a
        later Desktop decision sees exactly what production would see.
        """
        return self.daemon.dispatch({
            "operation": "project.policy_set",
            "arguments": {"project_id": self.project_id,
                          "policy": {"permissions": sorted(permissions), "timeouts": {}}},
            "execution": {"idempotency_key": key, "request_id": key,
                          "authorization_ref": "w15e-operator-authorization-reference"},
        })

    def ops_count(self) -> int:
        return self.daemon.store.db.execute("SELECT count(*) FROM operations").fetchone()[0]

    def op_status_by_key(self, key: str):
        row = self.daemon.store.db.execute(
            "SELECT status FROM operations WHERE idempotency_key=?", (key,)).fetchone()
        return None if row is None else row[0]

    def retire_session(self, session_id: str) -> None:
        record = self.daemon.session_lifecycle.get(self.project_id, session_id)
        assert isinstance(record, dict)
        self.daemon.session_lifecycle.save(
            {**record, "state": "STOPPED", "client_state": "RETIRED"},
            expected_revision=record["revision"])

    def close(self) -> None:
        try:
            self.daemon.close()
        finally:
            # Each session backend was created by the harness. ControlDaemon.close()
            # only closes the daemon's own backend, so close every harness-created
            # session backend's private docs_index connection here.
            for backend in self.session_backends:
                backend.close()


def _replace_permissions(ledger, permissions) -> None:
    ledger.permissions.clear()
    ledger.permissions.update(permissions)


@pytest.fixture
def w15e(tmp_path, monkeypatch):
    built: list[Harness] = []

    def factory(**kwargs) -> Harness:
        instance = Harness(tmp_path, monkeypatch, **kwargs)
        built.append(instance)
        return instance

    yield factory
    for instance in reversed(built):
        instance.close()


def _status_of(response: dict) -> str:
    execution = response.get("execution")
    return execution.get("status", "UNKNOWN") if isinstance(execution, dict) else "UNKNOWN"


# --- positive baselines: fully granted paths must keep working -------------

def test_fully_granted_managed_bind_is_admitted_with_effects(w15e):
    harness = w15e()
    before_ops = harness.ops_count()
    result = harness.bind()
    assert result["success"] is True, result
    assert result["data"]["binding_evidence"]["model_ref"] == harness.target_ref
    assert harness.ops_count() == before_ops + 1
    assert {"model_snapshot"} <= {row["method"] for row in harness.target_worker.trace}
    assert harness.daemon.store.get_operation(
        result["execution"]["operation_id"])["status"] == "SUCCEEDED"


def test_legacy_default_service_bind_and_select_node_stay_available(w15e):
    """Explicitly attached default service keeps a defined Desktop lane."""
    harness = w15e()
    ref = harness.bind_legacy_model("legacy-model")
    bound_result = harness.bind("legacy-bind", ref=ref)
    assert bound_result["success"] is True, bound_result
    selected = harness.select_node("legacy-select")
    assert selected["success"] is True, selected
    assert harness.adapter.effect_calls.count("select_node") == 1


# --- the five session-resolution cases -------------------------------------

def test_missing_session_refuses_with_no_engine_or_adapter_effect(w15e):
    harness = w15e()
    ghost = {**harness.target_ref, "session_id": "ghost"}
    result = harness.bind("ghost-session", ref=ghost)
    assert result["success"] is False
    assert harness.target_worker.trace == []
    assert harness.adapter.effect_calls == []
    assert _status_of(result) in {"FAILED", "UNKNOWN"}


def test_wrong_project_session_refuses_with_no_effects(w15e):
    """A session bound to one project must not resolve for another project."""
    harness = w15e()
    second = harness.daemon.dispatch({
        "operation": "project.create",
        "arguments": {"label": "W15e second project", "workspace": "ws-other",
                      "policy": {"permissions": sorted(ALL_GRANTS), "timeouts": {}}},
        "execution": {"idempotency_key": "w15e-project-other", "request_id": "w15e-project-other"},
    })
    assert second["success"] is True, second
    other_project = second["data"]["project"]["project_id"]
    assert other_project != harness.project_id
    before = harness.ops_count()
    result = harness.dispatch("desktop.bind", {
        "idempotency_key": "wrong-project-bind", "window_ref": harness.window,
        "model_ref": json.dumps(harness.target_ref)}, project=other_project)
    assert result["success"] is False
    assert harness.ops_count() == before
    assert harness.target_worker.trace == []
    assert harness.adapter.effect_calls == []
    assert _status_of(result) in {"FAILED", "UNKNOWN"}
    # Positive control: the same window and the same ref are accepted for the
    # project that actually owns the session, so the refusal above is
    # attributable to the project/session pairing only.
    control = harness.bind("wrong-project-control")
    assert control["success"] is True, control
    assert {"model_snapshot"} <= {row["method"] for row in harness.target_worker.trace}


def test_retired_session_refuses_before_any_engine_effect(w15e):
    harness = w15e()
    harness.retire_session("target")
    result = harness.bind("retired-bind")
    assert result["success"] is False
    assert harness.target_worker.trace == []
    assert harness.adapter.effect_calls == []
    assert _status_of(result) in {"FAILED", "UNKNOWN"}


def test_contract_fix_revoked_session_grant_blocks_bind_and_effects(w15e):
    """Session-scoped operations must use the selected session's current grant.

    Contract-fix pin against the pre-fix daemon, which admitted this bind on
    the default ledger and ran the managed inspect effects.
    """
    harness = w15e(managed_permissions={"inspect", "project_write", "compute"})
    before = harness.ops_count()
    result = harness.bind("revoked-bind")
    assert result["success"] is False
    assert harness.ops_count() == before
    assert harness.target_worker.trace == []
    assert harness.adapter.effect_calls == []


def test_same_text_tag_in_two_sessions_binds_only_the_named_session(w15e):
    """Session identity comes from the ref binding, never from a tag lookup."""
    harness = w15e(alt_session=True)
    assert harness.alt_worker.trace == []
    result = harness.bind()
    assert result["success"] is True, result
    assert harness.alt_worker.trace == []
    assert {row["method"] for row in harness.target_worker.trace} >= {"model_snapshot"}
    alt_state = next(iter(harness.alt_service.ledger._models.values()))
    assert alt_state.ref.session_id == "alt" and alt_state.revision == 0


# --- host ceiling: live intersection and frozen startup grant --------------

def test_contract_fix_host_ceiling_removal_refuses_bind_before_any_claim(w15e):
    """Contract-fix pin: with a fully permissive project policy, removing
    host_control from the live ceilings must still refuse bind before any
    claim.  Pre-fix admission ignores the ceilings entirely."""
    harness = w15e()
    harness.daemon.backend.host_permission_ceiling.discard("host_control")
    harness.target_backend.host_permission_ceiling.discard("host_control")
    before = harness.ops_count()
    result = harness.bind("ceiling-removed")
    assert result["success"] is False
    assert harness.ops_count() == before
    assert harness.adapter.effect_calls == []
    assert harness.target_worker.trace == []


def test_startup_grant_ceiling_freeze_blocks_policy_escalation(w15e):
    """A daemon started without host_control can never admit it via policy."""
    harness = w15e(host_control_ceiling=False,
                   policy_permissions={"inspect", "project_write", "compute", "trusted_code"})
    escalated = harness.daemon.dispatch({
        "operation": "project.create",
        "arguments": {"label": "escalating", "workspace": "ws2",
                      "policy": {"permissions": sorted(ALL_GRANTS), "timeouts": {}}},
        "execution": {"idempotency_key": "w15e-escalate", "request_id": "w15e-escalate"},
    })
    assert escalated["success"] is False
    assert escalated["error"]["code"] == "POLICY_ESCALATION_REFUSED"


def test_real_project_authority_keeps_frozen_ceiling_after_widening(w15e):
    harness = w15e(host_control_ceiling=False,
                   policy_permissions={"inspect", "project_write", "compute", "trusted_code"})
    harness.daemon.backend.host_permission_ceiling.add("host_control")
    harness.target_backend.host_permission_ceiling.add("host_control")
    harness.default_service.ledger.permissions.update({"host_control"})
    harness.target_service.ledger.permissions.update({"host_control"})
    with pytest.raises(ExecutionContractError) as caught:
        harness.daemon.project_authority.authorize_operation(harness.project_id, "host_control")
    assert caught.value.code == "PERMISSION_DENIED"


def test_contract_fix_post_start_ceiling_widening_still_denies_desktop_bind(w15e):
    """Widening both live ceilings after start must not enable a Desktop effect.

    Contract-fix pin: the real ProjectAuthority grant_ceiling stayed frozen
    (see the two preceding tests), but pre-fix admission ignores it and binds.
    """
    harness = w15e(host_control_ceiling=False,
                   policy_permissions={"inspect", "project_write", "compute", "trusted_code"})
    harness.daemon.backend.host_permission_ceiling.add("host_control")
    harness.target_backend.host_permission_ceiling.add("host_control")
    before = harness.ops_count()
    result = harness.bind("widened-ceiling")
    assert result["success"] is False
    assert harness.ops_count() == before
    assert harness.adapter.effect_calls == []
    assert harness.target_worker.trace == []


def test_contract_fix_mock_permissive_authorizer_still_requires_current_host_ceiling(w15e):
    """Live host ceilings must bind the Desktop gate even when policy says yes.

    The real ProjectAuthority is replaced by a permissive stand-in that admits
    every permission - what an over-granting or misconfigured policy layer looks
    like from the Desktop gate.  host_control is then removed from both live
    host ceilings while every ledger and the frozen startup ceiling keep it, so
    the current ceiling is the only possible denial source.  Restoring the
    ceilings with the same permissive callback is the control that proves the
    denial came from the ceiling and not from fixture drift.
    """
    harness = w15e()
    admitted: list[str] = []

    def permissive(project_id, permission):
        admitted.append(permission)
        return {"project_id": project_id, "workspace": str(harness.workspace),
                "policy": {"permissions": sorted(ALL_GRANTS)}}

    harness.daemon.project_authority.authorize_operation = permissive
    harness.daemon.backend.host_permission_ceiling.discard("host_control")
    harness.target_backend.host_permission_ceiling.discard("host_control")
    assert "host_control" in harness.target_service.ledger.permissions
    assert "host_control" in harness.default_service.ledger.permissions
    assert "host_control" not in harness.target_backend.host_permission_ceiling
    assert "host_control" not in harness.daemon.backend.host_permission_ceiling
    assert "host_control" in harness.daemon.project_authority.grant_ceiling
    before_ops = harness.ops_count()
    result = harness.bind("mock-authority-ceiling")
    assert harness.adapter.effect_calls == []
    assert harness.target_worker.trace == []
    assert result["success"] is False
    assert harness.ops_count() == before_ops
    harness.daemon.backend.host_permission_ceiling.add("host_control")
    harness.target_backend.host_permission_ceiling.add("host_control")
    control = harness.bind("mock-authority-ceiling-control")
    assert control["success"] is True, control
    assert {"model_snapshot"} <= {row["method"] for row in harness.target_worker.trace}
    assert admitted, "the permissive policy callback must actually be consulted"


def test_contract_fix_mock_permissive_authorizer_still_requires_frozen_startup_ceiling(w15e):
    """A startup grant ceiling without host_control can never be reopened.

    Same permissive stand-in, but here the daemon started without host_control
    in the frozen grant ceiling and both live ceilings are widened afterwards.
    Ledger grants, widened live ceilings and a permissive policy callback must
    still produce no claim and no effect, because the start-time ceiling is not
    a runtime-mutable input.
    """
    harness = w15e(host_control_ceiling=False,
                   policy_permissions={"inspect", "project_write", "compute", "trusted_code"})
    def permissive(project_id, permission):
        return {"project_id": project_id, "workspace": str(harness.workspace),
                "policy": {"permissions": sorted(ALL_GRANTS)}}

    harness.daemon.project_authority.authorize_operation = permissive
    harness.daemon.backend.host_permission_ceiling.add("host_control")
    harness.target_backend.host_permission_ceiling.add("host_control")
    assert "host_control" not in harness.daemon.project_authority.grant_ceiling
    assert "host_control" in harness.daemon.backend.host_permission_ceiling
    assert "host_control" in harness.target_backend.host_permission_ceiling
    assert "host_control" in harness.target_service.ledger.permissions
    assert "host_control" in harness.default_service.ledger.permissions
    before_ops = harness.ops_count()
    result = harness.bind("mock-authority-frozen")
    assert harness.adapter.effect_calls == []
    assert harness.target_worker.trace == []
    assert result["success"] is False
    assert harness.ops_count() == before_ops


# --- independent default/managed grants through the real ProjectAuthority ---

def test_contract_fix_managed_session_grant_admits_bind_without_default_host_grant(w15e):
    """The selected managed session's grant, not the default ledger, must admit.

    Contract-fix pin against the pre-fix daemon, which required the capability
    in the default ledger and refused this bind before any claim.
    """
    harness = w15e(default_permissions={"inspect", "project_write", "compute"})
    result = harness.bind("managed-only")
    assert result["success"] is True, result
    assert harness.ops_count() >= 2
    assert {row["method"] for row in harness.target_worker.trace} >= {"model_snapshot"}


def test_contract_fix_default_grant_alone_cannot_admit_managed_session_bind(w15e):
    """Reverse of the managed-grant case: default-only host_control must not admit.

    Contract-fix pin against the pre-fix daemon, which admitted on the
    granting default ledger while the selected session lacked the capability.
    """
    harness = w15e(managed_permissions={"inspect", "project_write", "compute"})
    before = harness.ops_count()
    result = harness.bind("default-only")
    assert result["success"] is False
    assert harness.ops_count() == before
    assert harness.adapter.effect_calls == []
    assert harness.target_worker.trace == []


def test_managed_grants_do_not_leak_into_default_service_bind(w15e):
    """host_control only on managed sessions must not authorize the default lane."""
    harness = w15e(default_permissions={"inspect", "project_write", "compute"})
    ref = harness.bind_legacy_model("legacy-leak-model")
    before = harness.ops_count()
    result = harness.bind("default-ungranted", ref=ref)
    assert result["success"] is False
    assert harness.ops_count() == before
    assert harness.adapter.effect_calls == []


def test_contract_fix_missing_project_record_refuses_legacy_bind(w15e):
    """A legacy default-service request with no project record must be refused.

    Contract-fix pin for the reviewed daemon: current project authorization
    cannot be established without a persisted project record, so no claim or
    effect may be admitted on a session-ledger grant alone.
    """
    harness = w15e(create_project=False)
    harness.project_id = "no-such-project-record"
    ref = harness.bind_legacy_model("legacy-no-project-model")
    before = harness.ops_count()
    result = harness.bind("legacy-no-project", ref=ref)
    assert result["success"] is False
    assert harness.ops_count() == before
    assert harness.adapter.effect_calls == []


# --- project-policy denial through the real ProjectAuthority ---------------

def test_project_policy_without_host_control_refuses_bind_before_claim(w15e):
    harness = w15e(policy_permissions={"inspect", "project_write", "compute", "trusted_code"})
    before = harness.ops_count()
    result = harness.bind("policy-no-host")
    assert result["success"] is False
    assert harness.ops_count() == before
    assert harness.adapter.effect_calls == []
    assert harness.target_worker.trace == []


def test_contract_fix_project_policy_without_project_write_refuses_migration_before_claim(w15e):
    """project_write denial must prevent migration's durable claim and save-copy.

    Contract-fix pin against the pre-fix daemon, which claimed first and only
    failed later at the save-copy authorizer.
    """
    harness = w15e(standalone_window=True,
                   policy_permissions={"inspect", "compute", "trusted_code", "host_control"})
    before = harness.ops_count()
    result = harness.migrate("policy-no-write")
    assert result["success"] is False
    assert harness.ops_count() == before
    assert "save_copy" not in harness.adapter.effect_calls
    assert not (harness.workspace / "copy-policy-no-write.mph").exists()
    assert harness.target_worker.trace == []


# --- SERVER binding select_node and per-effect rechecks --------------------

def test_select_node_denied_after_host_grant_revocation_before_admission(w15e):
    """Bind under full grants, then revoke host_control everywhere: the next
    SERVER-binding select_node must refuse before any claim or adapter effect."""
    harness = w15e()
    bound = harness.bind()
    assert bound["success"] is True, bound
    harness.revoke_host_grants_everywhere()
    before_ops = harness.ops_count()
    before_effects = len(harness.adapter.effect_calls)
    selected = harness.select_node("select-after-revoke")
    assert selected["success"] is False
    assert harness.ops_count() == before_ops
    assert harness.adapter.effect_calls[before_effects:] == []


def test_select_node_refused_when_only_project_policy_revokes_host_control(w15e):
    """Exact W15c SERVER select-node policy-only case.

    Bind under a real persisted project policy that grants host_control, then
    change only the project policy to deny host_control.  The bound session
    ledger and both live host ceilings still grant it, so this isolates
    current project policy as the denying authority: select_node must refuse
    before any durable claim and before adapter.select_node.
    """
    harness = w15e()
    bound = harness.bind()
    assert bound["success"] is True, bound
    narrowed = harness.set_project_policy(
        {"inspect", "project_write", "compute", "trusted_code"},
        key="w15e-policy-drop-host")
    assert narrowed["success"] is True, narrowed
    assert "host_control" in harness.target_service.ledger.permissions
    assert "host_control" in harness.target_backend.host_permission_ceiling
    assert "host_control" in harness.daemon.backend.host_permission_ceiling
    assert "host_control" not in harness.daemon.project_authority.get_project(
        harness.project_id)["policy"]["permissions"]
    before_ops = harness.ops_count()
    before_effects = len(harness.adapter.effect_calls)
    selected = harness.select_node("select-policy-drop-host")
    assert selected["success"] is False
    assert harness.ops_count() == before_ops
    assert harness.adapter.effect_calls[before_effects:] == []
    assert _status_of(selected) in {"FAILED", "UNKNOWN"}
    # Control: restoring only the project policy restores the effect, which
    # keeps the denial pinned to policy state rather than fixture drift.
    restored = harness.set_project_policy(ALL_GRANTS, key="w15e-policy-restore-host")
    assert restored["success"] is True, restored
    replay = harness.select_node("select-policy-restored")
    assert replay["success"] is True, replay
    assert harness.adapter.effect_calls[before_effects:] == ["select_node"]


def test_contract_fix_select_node_uses_bound_session_grant_not_default_ledger(w15e):
    """The bound session's grant authorizes select_node independently of the
    default ledger; revoking the bound session's grant then refuses it.

    Contract-fix pin against the pre-fix daemon, which consulted only the
    default ledger: the first select_node below was refused and the second was
    admitted.
    """
    harness = w15e()
    bound = harness.bind()
    assert bound["success"] is True, bound
    harness.default_service.ledger.permissions.discard("host_control")
    first = harness.select_node("select-default-ungranted")
    assert first["success"] is True, first
    assert harness.adapter.effect_calls.count("select_node") == 1
    harness.target_service.ledger.permissions.discard("host_control")
    before_ops = harness.ops_count()
    second = harness.select_node("select-session-ungranted")
    assert second["success"] is False
    assert harness.ops_count() == before_ops
    assert harness.adapter.effect_calls.count("select_node") == 1


def test_contract_fix_grant_revoked_during_first_effect_blocks_select_node(w15e):
    """Post-claim queue-delay revocation: between admission and adapter effect.

    Contract-fix pin for the reviewed bypass: a Desktop request that already
    owns its durable claim is currently admitted unconditionally, so the
    effect-time recheck never runs and adapter.select_node still fires after
    every host_control grant is revoked inside the preceding managed inspect.
    """
    harness = w15e()
    bound = harness.bind()
    assert bound["success"] is True, bound

    def revoke_host_grants():
        harness.revoke_host_grants_everywhere()

    harness.target_worker.on_snapshot = revoke_host_grants
    before_effects = len(harness.adapter.effect_calls)
    selected = harness.select_node("select-revoked-midway")
    assert harness.adapter.effect_calls[before_effects:] == []
    assert selected["success"] is False
    assert _status_of(selected) in {"FAILED", "UNKNOWN"}


def test_contract_fix_grant_revoked_after_claim_before_worker_effect_blocks_select_node(w15e):
    """Queue-delay revocation with no effect started yet: nothing may run.

    host_control is withdrawn while the already-claimed request revalidates the
    leased window, i.e. after durable admission but before any managed inspect
    or adapter effect.  The contract is that the effect-time recheck refuses,
    no disallowed Worker or adapter call happens at all, and because nothing
    started the request ends determinately FAILED with the claim closed.
    """
    harness = w15e()
    bound = harness.bind()
    assert bound["success"] is True, bound

    def revoke_host_grants():
        harness.revoke_host_grants_everywhere()

    harness.adapter.revalidate_hook = revoke_host_grants
    before_ops = harness.ops_count()
    before_trace = len(harness.target_worker.trace)
    before_effects = len(harness.adapter.effect_calls)
    selected = harness.select_node("select-revoked-before-worker")
    assert harness.target_worker.trace[before_trace:] == []
    assert harness.adapter.effect_calls[before_effects:] == []
    assert selected["success"] is False
    assert harness.ops_count() == before_ops + 1
    assert harness.op_status_by_key("select-revoked-before-worker") == "FAILED"


def test_retired_session_after_claim_still_blocks_effects_before_they_start(w15e):
    """Retirement during queue delay must stop Worker and adapter work.

    The session is retired after the request owns its durable claim, while the
    leased window is being revalidated and before any managed inspect.
    """
    harness = w15e()
    bound = harness.bind()
    assert bound["success"] is True, bound
    harness.adapter.revalidate_hook = lambda: harness.retire_session("target")
    before_effects = len(harness.adapter.effect_calls)
    before_trace = len(harness.target_worker.trace)
    selected = harness.select_node("select-retired-midway")
    assert harness.adapter.effect_calls[before_effects:] == []
    assert harness.target_worker.trace[before_trace:] == []
    assert selected["success"] is False
    assert _status_of(selected) in {"FAILED", "UNKNOWN"}


def test_contract_fix_replaced_worker_after_claim_invalidates_the_durable_ref(w15e):
    """Worker replacement during queue delay must invalidate the issued ref.

    The session key and COMSOL Server identity stay identical; only the Worker
    handle changes.  Neither the previous nor the replacement Worker may run an
    effect for a ref the previous Worker issued.
    """
    harness = w15e()
    bound = harness.bind()
    assert bound["success"] is True, bound
    previous = harness.target_worker
    before_effects = len(harness.adapter.effect_calls)
    before_trace = len(previous.trace)
    harness.adapter.revalidate_hook = lambda: harness.replace_session_worker("target")
    selected = harness.select_node("select-worker-replaced")
    replacement = harness.target_worker
    assert replacement is not previous
    assert previous.trace[before_trace:] == []
    assert replacement.trace == []
    assert harness.adapter.effect_calls[before_effects:] == []
    assert selected["success"] is False
    assert _status_of(selected) in {"FAILED", "UNKNOWN"}


def test_ambiguous_window_target_after_claim_blocks_effects(w15e):
    """One window that two live sessions can serve must not be acted on.

    After the claim, the leased window starts reporting the same model tag on a
    different live session endpoint, so the stored binding and the current
    observation disagree about which session holds the model.  The effect must
    refuse instead of choosing a candidate, and never touch the other session.
    """
    harness = w15e()
    bound = harness.bind()
    assert bound["success"] is True, bound
    _alt_service, alt_backend, alt_worker = harness.add_live_session("alt2", 2044)

    def switch_window_to_other_session():
        harness.adapter.models["WINDOW:1"] = DesktopModelObservation(
            "SERVER", alt_backend.endpoint_key, "m-target", fingerprint="a" * 64)

    harness.adapter.revalidate_hook = switch_window_to_other_session
    before_effects = len(harness.adapter.effect_calls)
    selected = harness.select_node("select-window-ambiguous")
    assert harness.adapter.effect_calls[before_effects:] == []
    assert alt_worker.trace == []
    assert selected["success"] is False
    assert _status_of(selected) in {"FAILED", "UNKNOWN"}


# --- capture project_write gating ------------------------------------------

def test_contract_fix_capture_uses_bound_session_project_write_not_default_ledger(w15e):
    """The bound session's project_write authorizes capture independently of the
    default ledger; revoking it (live ceilings included) then refuses capture.

    Contract-fix pin against the pre-fix daemon, which consulted only the
    default ledger: the first capture below was refused and the second fired
    the adapter effect.
    """
    harness = w15e()
    bound = harness.bind()
    assert bound["success"] is True, bound
    harness.default_service.ledger.permissions.discard("project_write")
    first = harness.capture("capture-default-ungranted")
    assert first["success"] is True, first
    assert harness.adapter.effect_calls.count("capture") == 1
    harness.revoke_project_write_everywhere()
    before_ops = harness.ops_count()
    second = harness.capture("capture-session-ungranted")
    assert second["success"] is False
    assert harness.ops_count() == before_ops
    assert harness.adapter.effect_calls.count("capture") == 1


def test_contract_fix_project_write_revoked_during_first_effect_blocks_capture(w15e):
    """Contract-fix pin: no effect-time project_write recheck before
    adapter.capture once the request owns its claim."""
    harness = w15e()
    bound = harness.bind()
    assert bound["success"] is True, bound

    def revoke_write_grants():
        harness.revoke_project_write_everywhere()

    harness.target_worker.on_snapshot = revoke_write_grants
    before_effects = len(harness.adapter.effect_calls)
    captured = harness.capture("capture-revoked-midway")
    assert harness.adapter.effect_calls[before_effects:] == []
    assert captured["success"] is False
    assert _status_of(captured) in {"FAILED", "UNKNOWN"}


# --- shell_execute trusted_code gating -------------------------------------

def test_shell_execute_refused_when_default_lane_lacks_trusted_code(w15e):
    """host_control plus reads on the default lane must not imply trusted_code."""
    harness = w15e(default_permissions={"inspect", "project_write", "compute", "host_control"})
    ref = harness.bind_legacy_model("legacy-shell-model")
    before = harness.ops_count()
    result = harness.shell("shell-legacy-no-trusted-code", ref=ref)
    assert result["success"] is False
    assert harness.ops_count() == before
    assert "shell_execute" not in harness.adapter.effect_calls


def test_contract_fix_shell_execute_refused_when_project_policy_lacks_trusted_code(w15e):
    """Contract-fix pin against the pre-fix daemon, which claimed and ran the
    shell path while the project policy denied trusted_code."""
    harness = w15e(policy_permissions={"inspect", "project_write", "compute", "host_control"})
    before = harness.ops_count()
    result = harness.shell("shell-policy-denied")
    assert result["success"] is False
    assert harness.ops_count() == before
    assert "shell_execute" not in harness.adapter.effect_calls


def test_contract_fix_shell_execute_refused_when_managed_session_lacks_trusted_code(w15e):
    """Contract-fix pin: the resolved session's trusted_code grant is required;
    the pre-fix daemon admitted the managed shell path on the default ledger."""
    harness = w15e(managed_permissions={"inspect", "project_write", "compute", "host_control"})
    before = harness.ops_count()
    result = harness.shell("shell-session-denied")
    assert result["success"] is False
    assert harness.ops_count() == before
    assert "shell_execute" not in harness.adapter.effect_calls


def test_contract_fix_shell_execute_post_claim_revocation_blocks_the_shell_effect(w15e):
    """trusted_code withdrawn after the claim must stop adapter.shell_execute.

    The positive control first proves the fixture shell effect is reachable with
    a fully granted session plus an attested artifact, so the denial below
    cannot be an artifact of an unreachable path.  The revocation lands during
    window revalidation, before any managed inspect for that request.
    """
    harness = w15e()
    artifact_id = harness.install_fixture_shell_artifact()
    bound = harness.bind()
    assert bound["success"] is True, bound
    control = harness.shell("shell-post-claim-control", artifact_id=artifact_id)
    assert control["success"] is True, control
    assert harness.adapter.effect_calls.count("shell_execute") == 1

    def revoke_trusted_code():
        harness.target_service.ledger.permissions.discard("trusted_code")
        harness.target_backend.host_permission_ceiling.discard("trusted_code")

    harness.adapter.revalidate_hook = revoke_trusted_code
    before_effects = len(harness.adapter.effect_calls)
    before_trace = len(harness.target_worker.trace)
    result = harness.shell("shell-post-claim-revoked", artifact_id=artifact_id)
    assert harness.adapter.effect_calls[before_effects:] == []
    assert harness.target_worker.trace[before_trace:] == []
    assert result["success"] is False
    assert _status_of(result) in {"FAILED", "UNKNOWN"}


# --- migration: session resolution and queue-delay revocation --------------

def test_contract_fix_migration_ghost_target_refuses_before_save_copy_effect(w15e):
    """The target session must be resolved before any adapter or file effect.

    Contract-fix pin against the pre-fix daemon, which completed save-copy and
    publish before discovering the ghost target at load time.
    """
    harness = w15e(standalone_window=True)
    result = harness.migrate("ghost-target", target_session="ghost")
    assert result["success"] is False
    assert "save_copy" not in harness.adapter.effect_calls
    assert not (harness.workspace / "copy-ghost-target.mph").exists()
    assert harness.target_worker.trace == []


def test_contract_fix_migration_retired_target_refuses_before_save_copy_effect(w15e):
    """Contract-fix pin: pre-fix daemon discovered the retired target only
    after the save-copy adapter effect had already run."""
    harness = w15e(standalone_window=True)
    harness.retire_session("target")
    result = harness.migrate("retired-target", target_session="target")
    assert result["success"] is False
    assert "save_copy" not in harness.adapter.effect_calls
    assert not (harness.workspace / "copy-retired-target.mph").exists()
    assert harness.target_worker.trace == []


def test_migration_project_write_revoked_after_earlier_effect_is_unknown_without_load(w15e):
    """Queue-delay with an earlier effect: no disallowed Worker load; UNKNOWN.

    project_write is revoked on both the default and the selected session
    (ledgers and live ceilings) after the save-copy adapter effect, so the
    refusal holds under either the old default-ledger or the fixed
    selected-session provider semantics, and the destination file is never
    published.
    """
    harness = w15e(standalone_window=True)

    def revoke_write_after_save_copy_effect():
        harness.revoke_project_write_everywhere()

    harness.adapter.verify_hook = revoke_write_after_save_copy_effect
    result = harness.migrate("revoked-before-publish")
    assert result["success"] is False
    assert _status_of(result) == "UNKNOWN"
    assert "save_copy" in harness.adapter.effect_calls
    assert not any(row["method"] in {"load", "uniquetag", "tags"}
                   for row in harness.target_worker.trace)
    assert not (harness.workspace / "copy-revoked-before-publish.mph").exists()


def test_migration_publishes_and_loads_when_grants_stay_granted(w15e):
    """Control: the publication seam is reachable and does publish when granted.

    Without this, every no-publication assertion below could be vacuous.
    """
    harness = w15e(standalone_window=True)
    result = harness.migrate("publish-control")
    assert result["success"] is True, result
    assert "save_copy" in harness.adapter.effect_calls
    published = harness.workspace / "copy-publish-control.mph"
    assert published.is_file()
    methods = [row["method"] for row in harness.target_worker.trace]
    assert "load" in methods and "uniquetag" in methods


def test_migration_host_control_revoked_after_save_copy_blocks_publication_and_load(w15e):
    """host_control withdrawn after Save Copy started must stop the publication.

    project_write stays granted everywhere, so only the host authority changed.
    Revocation lands after the adapter Save Copy effect and before staged bytes
    are published, so the already-started effect must be fenced UNKNOWN, the
    destination must never appear, and the target session must never load it.
    """
    harness = w15e(standalone_window=True)
    harness.adapter.verify_hook = harness.revoke_host_grants_everywhere
    result = harness.migrate("host-revoked-before-publish")
    assert "save_copy" in harness.adapter.effect_calls
    assert not (harness.workspace / "copy-host-revoked-before-publish.mph").exists()
    assert not any(row["method"] in {"load", "uniquetag", "tags"}
                   for row in harness.target_worker.trace)
    assert result["success"] is False
    assert _status_of(result) == "UNKNOWN"
    # The stop must be attributable to the publication authority recheck.
    assert result["error"]["code"] == "PERMISSION_REQUIRED"


def test_migration_target_retired_after_save_copy_blocks_publication_and_load(w15e):
    """A target session retired mid-migration must not receive the publication."""
    harness = w15e(standalone_window=True)
    harness.adapter.verify_hook = lambda: harness.retire_session("target")
    result = harness.migrate("retired-before-publish")
    assert "save_copy" in harness.adapter.effect_calls
    assert not (harness.workspace / "copy-retired-before-publish.mph").exists()
    assert not any(row["method"] in {"load", "uniquetag", "tags"}
                   for row in harness.target_worker.trace)
    assert result["success"] is False
    assert _status_of(result) == "UNKNOWN"
    assert result["error"]["code"] == "PERMISSION_REQUIRED"


def test_migration_target_replaced_after_save_copy_blocks_publication_and_load(w15e):
    """A replacement runtime under the same session id must not inherit the migration.

    The Worker handle is swapped after the staged Save Copy and before
    publication.  Neither the pinned previous Worker nor the replacement may
    load the copy, and the staged bytes must not be published.
    """
    harness = w15e(standalone_window=True)
    swapped: list[tuple] = []
    harness.adapter.verify_hook = lambda: swapped.append(harness.replace_session_worker("target"))
    result = harness.migrate("replaced-before-publish")
    assert swapped, "the replacement seam must have run"
    previous, replacement = swapped[0]
    assert previous is not replacement
    assert "save_copy" in harness.adapter.effect_calls
    assert not (harness.workspace / "copy-replaced-before-publish.mph").exists()
    assert not any(row["method"] in {"load", "uniquetag", "tags"} for row in previous.trace)
    assert replacement.trace == []
    assert result["success"] is False
    assert _status_of(result) == "UNKNOWN"
    assert result["error"]["code"] == "PERMISSION_REQUIRED"


def test_contract_fix_replayed_bind_after_host_grant_revocation_is_not_admitted(w15e):
    """A replayed Desktop request must be re-authorized, not waved through.

    The same key and body are re-issued after every host_control grant and both
    live host ceilings are withdrawn.  The original effect already completed, so
    today the coordinator skips admission authorization for a key that already
    owns a claim and replays the stored success.  The required contract is that
    the current ledger/ceiling/policy intersection still binds: a session
    authority operation whose authority has been withdrawn is refused, not
    reported as admitted.
    """
    harness = w15e()
    first = harness.bind("replay-host-revoked")
    assert first["success"] is True, first
    before_effects = len(harness.adapter.effect_calls)
    before_trace = len(harness.target_worker.trace)
    before_ops = harness.ops_count()

    harness.revoke_host_grants_everywhere()
    replay = harness.bind("replay-host-revoked")
    assert harness.target_worker.trace[before_trace:] == []
    assert harness.adapter.effect_calls[before_effects:] == []
    assert replay["success"] is False
    assert _status_of(replay) in {"FAILED", "UNKNOWN"}
    assert harness.ops_count() == before_ops


def test_contract_fix_replayed_capture_after_project_policy_revocation_is_not_admitted(w15e):
    """Project-policy revocation must bind a replayed project_write effect too.

    Only the persisted project policy changes: every ledger and live ceiling
    keeps project_write.  The replayed capture therefore has to be refused on
    current policy rather than replaying its stored success.
    """
    harness = w15e()
    bound = harness.bind()
    assert bound["success"] is True, bound
    first = harness.capture("replay-policy-revoked")
    assert first["success"] is True, first
    assert harness.adapter.effect_calls.count("capture") == 1

    narrowed = harness.set_project_policy(
        {"inspect", "compute", "trusted_code", "host_control"}, key="w15e-policy-drop-write")
    assert narrowed["success"] is True, narrowed
    assert "project_write" in harness.target_service.ledger.permissions
    assert "project_write" in harness.target_backend.host_permission_ceiling

    replay = harness.capture("replay-policy-revoked")
    assert harness.adapter.effect_calls.count("capture") == 1
    assert replay["success"] is False
    assert _status_of(replay) in {"FAILED", "UNKNOWN"}


def test_contract_fix_replayed_bind_after_session_retirement_is_not_admitted(w15e):
    """A retired session must not keep answering replays of its own claims."""
    harness = w15e()
    first = harness.bind("replay-retired")
    assert first["success"] is True, first
    before_effects = len(harness.adapter.effect_calls)
    before_trace = len(harness.target_worker.trace)

    harness.retire_session("target")
    replay = harness.bind("replay-retired")
    assert harness.target_worker.trace[before_trace:] == []
    assert harness.adapter.effect_calls[before_effects:] == []
    assert replay["success"] is False
    assert _status_of(replay) in {"FAILED", "UNKNOWN"}


def test_reused_claim_key_with_different_body_never_admits_an_effect(w15e):
    """The claim-existence lookup must not become an effect path.

    An idempotency key that already owns a claim suppresses admission
    authorization for whatever request carries it.  A different body on that key
    must still be refused with no new claim and no engine or adapter effect.
    """
    harness = w15e()
    original = harness.bind("shared-claim-key")
    assert original["success"] is True, original
    before_effects = len(harness.adapter.effect_calls)
    before_trace = len(harness.target_worker.trace)
    before_ops = harness.ops_count()

    harness.revoke_host_grants_everywhere()
    ghost = {**harness.target_ref, "session_id": "ghost"}
    collision = harness.dispatch("desktop.bind", {
        "idempotency_key": "shared-claim-key", "window_ref": harness.window,
        "model_ref": json.dumps(ghost)})
    assert collision["success"] is False
    assert harness.target_worker.trace[before_trace:] == []
    assert harness.adapter.effect_calls[before_effects:] == []
    assert harness.ops_count() == before_ops


def test_contract_fix_replayed_request_still_consults_every_effect_authority(w15e):
    """Every routed Desktop request, replay included, must reach the authority seam.

    An observer is attached to the coordinator's own authorization callback.  The
    identical re-issue after a full host_control revocation must be consulted and
    denied there.  A pre-admission shortcut of the form 'this idempotency key
    already owns a claim' would consult nothing at all for the replay, and would
    additionally race with the later durable claim, so this test pins the seam
    itself and not only the outcome.
    """
    harness = w15e()
    consulted: list[tuple[str, str]] = []
    real_authorize = harness.daemon.desktop.authorize

    def observe(project_id, permission):
        consulted.append((project_id, permission))
        return real_authorize(project_id, permission)

    harness.daemon.desktop.authorize = observe
    first = harness.bind("replay-observed")
    assert first["success"] is True, first
    assert ("HOST_CONTROL" in [permission for _pid, permission in consulted]), consulted
    consulted.clear()
    effects_after_bind = len(harness.adapter.effect_calls)

    harness.revoke_host_grants_everywhere()
    replay = harness.bind("replay-observed")
    assert ("HOST_CONTROL" in [permission for _pid, permission in consulted]), consulted
    assert replay["success"] is False
    assert replay["error"]["code"] == "PERMISSION_REQUIRED"
    assert harness.adapter.effect_calls[effects_after_bind:] == []


def test_reissue_of_a_live_claim_after_revocation_stays_single_effect(w15e):
    """Re-issuing the in-flight request during its own effect must not re-authorize.

    The nested request is issued while the original migration still owns the
    claim and has already started its Save Copy effect, immediately after every
    host_control grant is withdrawn.  It may neither start a second effect nor
    be admitted on the stored claim, and the outer request must still fence the
    started effect as UNKNOWN.
    """
    harness = w15e(standalone_window=True)
    nested: list[dict] = []

    def revoke_then_reissue():
        harness.revoke_host_grants_everywhere()
        nested.append(harness.migrate("reissue-while-live"))

    harness.adapter.verify_hook = revoke_then_reissue
    outer = harness.migrate("reissue-while-live")
    assert nested, "the nested re-issue must have run inside the live claim"
    assert harness.adapter.effect_calls.count("save_copy") == 1
    assert not (harness.workspace / "copy-reissue-while-live.mph").exists()
    assert nested[0]["success"] is False
    assert outer["success"] is False
    assert _status_of(outer) == "UNKNOWN"


# --- read-only baseline stays available without host grants ----------------

def test_read_only_status_still_available_without_host_grants(w15e):
    harness = w15e(default_permissions={"inspect"})
    before = harness.ops_count()
    result = harness.daemon.dispatch({"operation": "desktop.status",
                                      "arguments": {"project_id": harness.project_id}})
    assert result["success"] is True, result
    assert harness.ops_count() == before
