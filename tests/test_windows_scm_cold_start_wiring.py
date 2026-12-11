"""Software coverage for the explicitly configured Windows SCM cold start."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from comsol_mcp import _control_daemon as control
from comsol_mcp import _managed_backend as backend
from comsol_mcp import _windows_scm_publisher as publisher
from comsol_mcp import _windows_t037 as t037
from comsol_mcp import _windows_t037_bootstrap as bootstrap
from comsol_mcp import _windows_t037_broker as broker
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._operation_store import OperationStore
from tests.test_windows_host_change import _write_provider
from tests.test_windows_t037_targets import case as v4_case
from tests.test_windows_w15_bootstrap_sequence import sequence_document, step_envelope, v1_document
from tests.test_windows_w15_loopback import loopback_plan


@pytest.fixture(autouse=True)
def _close_operation_stores_created_by_the_test(monkeypatch):
    """Close every OperationStore created during a test, including stores left
    behind by an early test failure or by the ControlDaemon constructor that
    raises RUNTIME_CONFIGURATION_REQUIRED after opening its store.  An
    unclosed sqlite connection otherwise surfaces as an unraisable
    ResourceWarning blamed on whichever unrelated test runs when GC collects
    it, corrupting the whole suite under -W error.  Closing an
    already-closed store is a no-op."""
    created = []
    real_init = OperationStore.__init__

    def tracking_init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(OperationStore, "__init__", tracking_init)
    try:
        yield
    finally:
        while created:
            created.pop().close()


@pytest.fixture
def scm(tmp_path, monkeypatch):
    for name in (
        "COMSOL_PROJECT_ROOT", "COMSOL_MCP_HOST_CONTROL", "COMSOL_MCP_TRUSTED_CODE",
        "COMSOL_MCP_HOST_PROVIDER_CONFIG", "COMSOL_MCP_WINDOWS_T037_PROFILE",
        "COMSOL_MCP_DISK_RESOURCE_CONFIG", "COMSOL_MCP_MEMORY_RESOURCE_CONFIG",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(backend, "collect_legacy_registry", lambda: {})
    state = SimpleNamespace(home=tmp_path / "service-state", profile_path=tmp_path / "profile.json",
                            runtime=object(), bound=False, finished=False, observations=[])
    state.home.mkdir(mode=0o700)

    class Publisher:
        _lock = object()

        def transport_secret(self):
            return None  # The listener is replaced; no IPC credential is involved.

        def bind_original(self, daemon, profile_source_sha256):
            assert daemon._windows_t037_profile.source_sha256 == profile_source_sha256
            state.bound = True

        def finish_after_daemon(self):
            state.finished = True

        def abort_before_publication(self):
            state.finished = True

    monkeypatch.setattr(publisher, "prepare_home", lambda home, runtime: Publisher())

    def listener(_home, daemon, _credential, runtime, *_args,
                 _scm_bootstrap_source_sha256=None):
        assert runtime is state.runtime and state.bound
        request_path = _args[0]
        expected_digest = (hashlib.sha256(Path(request_path).read_bytes()).hexdigest()
                           if request_path is not None else None)
        assert _scm_bootstrap_source_sha256 == expected_digest
        profile = daemon._windows_t037_profile.host_resource_profile
        record = daemon.project_authority.get_project(profile.project_id)
        state.observations.append({
            "root": daemon.project_authority.workspace_root,
            "ceiling": set(daemon.backend.host_permission_ceiling),
            "host_control_config": daemon.backend.host_control_config,
            "record": record,
            "host_control": _authorized(daemon, profile.project_id, "host_control"),
            "trusted_code": _authorized(daemon, profile.project_id, "trusted_code"),
        })

    monkeypatch.setattr(control, "_serve_control_listener", listener)

    def configure(workspace, *, prepared=True, schema=t037.PROFILE_SCHEMA_V4):
        assert schema == t037.PROFILE_SCHEMA_V4
        # Keep the complete, valid Windows profile for real plan/bootstrap
        # parsing; map its workspace to the local fixture only in the daemon.
        _, original, *_ = v4_case()
        state.profile = replace(original,
                                prepared_launch_reference={"schema": "fixture", "path": "fixture"}
                                if prepared else None)
        windows_root = state.profile.host_resource_profile.root.path
        monkeypatch.setattr(control, "Path", lambda path: workspace if path == windows_root else Path(path))
        monkeypatch.setattr(t037, "load_trusted_profile", lambda _path: state.profile)
        return state.profile

    bootstrap_path = tmp_path / "bootstrap-request.json"

    def read_fixture_bootstrap(path):
        # Windows handle/ACL checks are covered separately; this software
        # fixture reads only its own document and refuses symlinks.
        path = Path(path)
        assert path == bootstrap_path
        if path.is_symlink():
            raise broker.WindowsScmError("SCM_BOOTSTRAP_PATH_INVALID", "fixture symlink refused")
        return path.read_bytes()

    monkeypatch.setattr(bootstrap, "read_private_bootstrap", read_fixture_bootstrap)

    def write_bootstrap(*, sequence=False):
        profile = state.profile.host_resource_profile
        plan = loopback_plan(profile)
        if sequence:
            raw = sequence_document(state.profile, profile, "APPLY",
                                    [step_envelope(0, "APPLY", plan, "fixture-approval")])
        else:
            raw = v1_document(state.profile, profile, plan, "APPLY", "fixture-approval")
        document = json.loads(raw)
        # The V4 wrapper digest also binds limits, targets and launch intent;
        # unlike V2, it differs from the underlying host-profile digest.
        document["host_profile_sha256"] = state.profile.sha256
        bootstrap_path.write_text(json.dumps(document), encoding="utf-8")
        return bootstrap_path

    def provider():
        instance = _write_provider(tmp_path / "provider", state.profile.host_resource_profile, [])
        path = instance._path
        instance.close()
        return path

    def run(*, provider_path=None, project_root=None, bootstrap_request=None):
        return control.serve(state.home, host_provider_config=provider_path,
                             windows_t037_profile=state.profile_path, project_root=project_root,
                             _scm_runtime=state.runtime,
                             _scm_bootstrap_request=bootstrap_request,
                             _scm_profile_source_sha256=state.profile.source_sha256)

    state.configure, state.provider, state.run = configure, provider, run
    state.bootstrap_path, state.write_bootstrap = bootstrap_path, write_bootstrap
    return state


def _authorized(daemon, project_id, permission):
    try:
        daemon.project_authority.authorize_operation(project_id, permission)
        return True
    except ExecutionContractError as error:
        if error.code != "PERMISSION_DENIED":
            raise
        return False


def test_scm_entrypoint_cold_start_from_installed_package(scm, tmp_path, monkeypatch):
    workspace = tmp_path / "projects" / "workspace"
    workspace.mkdir(parents=True)
    profile = scm.configure(workspace)
    provider_path = scm.provider()
    monkeypatch.setattr(backend, "__file__", str(tmp_path / "site-packages" / "comsol_mcp" / "_managed_backend.py"))

    with pytest.raises(ExecutionContractError) as error:
        control.ControlDaemon(tmp_path / "plain-installed", registry={})
    assert error.value.code == "RUNTIME_CONFIGURATION_REQUIRED"

    class Broker:
        def __init__(self, service_name, main):
            assert service_name == profile.service_name
            self.main = main

        def run(self):
            return self.main(scm.runtime)

    monkeypatch.setattr(broker, "WindowsScmServiceBroker", Broker)
    control.serve_windows_scm_service(scm.home, service_name=profile.service_name,
                                      windows_t037_profile=scm.profile_path,
                                      host_provider_config=provider_path,
                                      bootstrap_request=str(scm.write_bootstrap()))
    result = scm.observations[0]
    assert scm.finished and result["root"] == workspace.parent
    # The sealed --host-provider-config + --windows-scm-bootstrap-request pair
    # opts this cold start into host control; trusted Java stays ungated without
    # COMSOL_MCP_TRUSTED_CODE.
    assert result["ceiling"] == {"inspect", "project_write", "compute", "host_control"}
    assert result["host_control_config"] == "--host-provider-config + --windows-scm-bootstrap-request"
    assert result["host_control"] and not result["trusted_code"]
    record = result["record"]
    assert record["project_id"] == profile.host_resource_profile.project_id
    assert record["workspace"] == str(workspace)
    assert record["schema_version"] == 1 and record["revision"] == 1
    assert record["contract"] == {} and record["policy_change_log"] == []
    assert record["policy"] == {"permissions": sorted(result["ceiling"]), "timeouts": {}}


@pytest.mark.parametrize(("with_provider", "with_bootstrap", "env_host_control", "env_trusted_code",
                          "host_control", "trusted_code"), [
    # A prepared V4 launch profile and a lone --host-provider-config are not
    # deployment opt-ins: neither host control nor trusted Java is granted.
    (True, False, False, False, False, False),
    (False, True, False, False, False, False),
    (False, False, False, False, False, False),
    # host_control needs both configured launch inputs authored together.
    (True, True, False, False, True, False),
    # trusted_code is governed only by its explicit environment opt-in.
    (True, True, False, True, True, True),
    (False, False, True, False, True, False),
    (False, False, False, True, False, True),
])
def test_scm_ceiling_requires_the_corresponding_trusted_configuration(
        scm, tmp_path, monkeypatch, with_provider, with_bootstrap, env_host_control, env_trusted_code,
        host_control, trusted_code):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    scm.configure(workspace, schema=t037.PROFILE_SCHEMA_V4, prepared=True)
    if env_host_control:
        monkeypatch.setenv("COMSOL_MCP_HOST_CONTROL", "1")
    if env_trusted_code:
        monkeypatch.setenv("COMSOL_MCP_TRUSTED_CODE", "1")
    scm.run(provider_path=scm.provider() if with_provider else None,
            bootstrap_request=str(scm.write_bootstrap()) if with_bootstrap else None)
    result = scm.observations[0]
    assert result["host_control"] is host_control
    assert result["trusted_code"] is trusted_code
    assert ("host_control" in result["ceiling"]) is host_control
    assert ("trusted_code" in result["ceiling"]) is trusted_code


@pytest.mark.parametrize("sequence", [False, True], ids=["v1", "sequence"])
def test_scm_sealed_launch_pair_authorizes_host_control_and_omits_trusted_code(scm, tmp_path, sequence):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    profile = scm.configure(workspace)
    path = scm.write_bootstrap(sequence=sequence)
    parsed = bootstrap.validate_bootstrap_document(path, profile)
    assert isinstance(parsed, bootstrap.BootstrapSequenceRequest if sequence else bootstrap.BootstrapRequest)
    scm.run(provider_path=scm.provider(), bootstrap_request=str(path))
    result = scm.observations[0]
    assert result["ceiling"] == {"inspect", "project_write", "compute", "host_control"}
    assert result["host_control"] is True and result["trusted_code"] is False
    assert result["host_control_config"] == "--host-provider-config + --windows-scm-bootstrap-request"
    record = result["record"]
    assert record["policy"] == {"permissions": ["compute", "host_control", "inspect", "project_write"],
                                "timeouts": {}}
    assert "trusted_code" not in record["policy"]["permissions"]
    assert record["project_id"] == profile.host_resource_profile.project_id


def test_scm_environment_provider_source_is_reported(scm, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    scm.configure(workspace)
    monkeypatch.setenv("COMSOL_MCP_HOST_PROVIDER_CONFIG", str(scm.provider()))
    scm.run(bootstrap_request=str(scm.write_bootstrap()))
    result = scm.observations[0]
    assert result["host_control"] is True
    assert result["host_control_config"] == (
        "COMSOL_MCP_HOST_PROVIDER_CONFIG + --windows-scm-bootstrap-request")


def test_scm_environment_host_optin_takes_label_precedence(scm, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    scm.configure(workspace)
    monkeypatch.setenv("COMSOL_MCP_HOST_CONTROL", "yes")
    scm.run(provider_path=scm.provider(), bootstrap_request=str(scm.write_bootstrap()))
    assert scm.observations[0]["host_control_config"] == "COMSOL_MCP_HOST_CONTROL"


@pytest.mark.parametrize("fault", ["missing", "unreadable", "symlink", "malformed", "schema", "mismatch"])
@pytest.mark.parametrize("env_host_control", [False, True])
@pytest.mark.parametrize("with_provider", [False, True])
def test_scm_invalid_bootstrap_fails_before_daemon_and_project(
        scm, tmp_path, monkeypatch, fault, env_host_control, with_provider):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    scm.configure(workspace)
    provider_path = scm.provider() if with_provider else None
    if env_host_control:
        monkeypatch.setenv("COMSOL_MCP_HOST_CONTROL", "1")
    path = scm.bootstrap_path
    if fault == "unreadable":
        def unreadable(_path):
            raise PermissionError("fixture bootstrap unreadable")
        monkeypatch.setattr(bootstrap, "read_private_bootstrap", unreadable)
    elif fault == "symlink":
        target = tmp_path / "fixture-target.json"
        target.write_bytes(b"{}")
        path.symlink_to(target)
    elif fault == "malformed":
        path.write_bytes(b"{invalid json")
    elif fault == "schema":
        path.write_bytes(b"{}")
    elif fault == "mismatch":
        scm.write_bootstrap()
        document = json.loads(path.read_bytes())
        document["project_id"] = "another-project"
        path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises((broker.WindowsScmError, OSError)):
        scm.run(provider_path=provider_path, bootstrap_request=str(path))
    assert scm.finished and not scm.bound and not scm.observations
    database = scm.home / "operations.sqlite3"
    if database.exists():
        # 'with sqlite3.connect(...)' commits but does not close; an unclosed
        # connection later raises ResourceWarning in an unrelated test under -W error.
        with closing(sqlite3.connect(database)) as db:
            assert db.execute("SELECT count(*) FROM projects").fetchone()[0] == 0


def test_programmatic_host_ceiling_has_accurate_config(scm, tmp_path):
    store = OperationStore(tmp_path / "operations.sqlite3")
    instance = None
    try:
        instance = backend.ManagedBackend(
            tmp_path / "backend", store, registry={}, project_root=tmp_path,
            host_permission_ceiling={"inspect", "project_write", "compute", "host_control"})
        assert instance.host_control_config == "explicit deployment ceiling"
    finally:
        if instance is not None:
            instance.close()
        store.close()


def test_daemon_forwards_explicit_host_control_config(scm, tmp_path):
    label = "COMSOL_MCP_HOST_PROVIDER_CONFIG + --windows-scm-bootstrap-request"
    daemon = control.ControlDaemon(
        scm.home, registry={}, project_root=tmp_path, host_control_config=label,
        host_permission_ceiling={"inspect", "project_write", "compute", "host_control"})
    try:
        assert daemon.backend.host_control_config == label
    finally:
        daemon.close()


def test_session_backend_preserves_host_control_source(tmp_path, monkeypatch):
    from tests.test_control_daemon_sessions import _connect_daemon, _connect_request, _InjectedConnectWorker

    monkeypatch.delenv("COMSOL_MCP_HOST_CONTROL", raising=False)
    daemon, project_id = _connect_daemon(tmp_path, _InjectedConnectWorker())
    label = "COMSOL_MCP_HOST_PROVIDER_CONFIG + --windows-scm-bootstrap-request"
    daemon._default_backend.host_permission_ceiling.add("host_control")
    daemon._default_backend.host_control_config = label
    try:
        result = daemon.dispatch(_connect_request(project_id, "source-label"))
        assert result["success"] is True, result
        session_id = result["data"]["session_id"]
        assert daemon._session_backends[(project_id, session_id)].host_control_config == label
        assert daemon._session_backends[(project_id, session_id)].service._windows_t037_profile is None
    finally:
        daemon.close()
        # ControlDaemon.close() closes the default backend but not the session
        # backends created by session.connect, whose docs-index sqlite
        # connection would otherwise leak into an unrelated test as an
        # unraisable ResourceWarning.  Test-side compensation until the
        # daemon-close gap gets a root fix in _control_daemon.py.
        for session_backend in daemon._session_backends.values():
            session_backend.close()


@pytest.mark.parametrize("invalid", ["", "other setting", 1, []])
def test_host_control_config_rejects_invalid_values(scm, tmp_path, invalid):
    with pytest.raises(ValueError, match="host_control_config"):
        backend.ManagedBackend(tmp_path / "backend", None, host_control_config=invalid)


def test_scm_environment_trusted_code_optin_authorizes_cleanly(scm, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    scm.configure(workspace)
    monkeypatch.setenv("COMSOL_MCP_TRUSTED_CODE", "1")
    scm.run()
    result = scm.observations[0]
    assert result["ceiling"] == {"inspect", "project_write", "compute", "trusted_code"}
    assert result["trusted_code"] is True and result["host_control"] is False
    assert result["record"]["policy"] == {"permissions": ["compute", "inspect", "project_write", "trusted_code"],
                                          "timeouts": {}}


def test_non_scm_daemon_keeps_original_default_grants(scm, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    scm.configure(workspace)
    daemon = control.ControlDaemon(scm.home, project_root=tmp_path, registry={},
                                   windows_t037_profile=scm.profile_path)
    try:
        assert daemon.backend.host_permission_ceiling == {"inspect", "project_write", "compute"}
        assert daemon.store.db.execute("SELECT count(*) FROM projects").fetchone()[0] == 0
    finally:
        daemon.close()


def test_scm_refuses_a_profile_change_before_binding(scm, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    profile = scm.configure(workspace)
    versions = iter((profile, replace(profile, prepared_launch_reference=None)))
    monkeypatch.setattr(t037, "load_trusted_profile", lambda _path: next(versions))
    with pytest.raises(broker.WindowsScmError) as error:
        scm.run()
    assert error.value.code == "SCM_PROFILE_CHANGED"
    assert scm.finished and not scm.bound and not scm.observations


def test_scm_respects_explicit_environment_root_and_permissions(scm, tmp_path, monkeypatch):
    workspace = tmp_path / "allowed" / "nested" / "workspace"
    workspace.mkdir(parents=True)
    scm.configure(workspace, prepared=False)
    monkeypatch.setenv("COMSOL_PROJECT_ROOT", str(tmp_path / "allowed"))
    monkeypatch.setenv("COMSOL_MCP_HOST_CONTROL", "yes")
    monkeypatch.setenv("COMSOL_MCP_TRUSTED_CODE", "true")
    scm.run()
    result = scm.observations[0]
    assert result["root"] == tmp_path / "allowed"
    assert result["host_control"] and result["trusted_code"]


@pytest.mark.parametrize("location", ["equal", "outside", "symlink"])
def test_scm_rejects_untrusted_workspace_without_seeding(scm, tmp_path, location):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    if location == "equal":
        workspace = allowed
    elif location == "outside":
        workspace = outside
    else:
        workspace = allowed / "alias"
        workspace.symlink_to(outside, target_is_directory=True)
    scm.configure(workspace)
    with pytest.raises(ExecutionContractError) as error:
        scm.run(project_root=allowed)
    assert error.value.code == "PROJECT_WORKSPACE_IDENTITY_MISMATCH"
    assert scm.bound and scm.finished and not scm.observations
    import sqlite3
    with closing(sqlite3.connect(scm.home / "operations.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM projects").fetchone()[0] == 0


def test_scm_does_not_replace_or_elevate_an_existing_project(scm, tmp_path):
    workspace = tmp_path / "workspace"
    profile = scm.configure(workspace)
    daemon = control.ControlDaemon(scm.home, project_root=tmp_path, registry={})
    try:
        created = daemon.project_authority._create({
            "label": "existing", "workspace": workspace.name,
            "policy": {"permissions": ["inspect"], "timeouts": {}},
        })["data"]["project"]
        # Rebind the software fixture to the existing project identity.
        scm.profile = replace(profile, host_resource_profile=replace(
            profile.host_resource_profile, project_id=created["project_id"]))
    finally:
        daemon.close()
    scm.run(provider_path=scm.provider())
    result = scm.observations[0]
    assert result["record"] == created
    assert not result["host_control"] and not result["trusted_code"]


def test_scm_rejects_workspace_already_registered_to_another_project(scm, tmp_path):
    workspace = tmp_path / "workspace"
    scm.configure(workspace)
    daemon = control.ControlDaemon(scm.home, project_root=tmp_path, registry={})
    try:
        created = daemon.project_authority._create({
            "label": "existing", "workspace": workspace.name,
            "policy": {"permissions": ["inspect"], "timeouts": {}},
        })["data"]["project"]
    finally:
        daemon.close()
    with pytest.raises(ExecutionContractError) as error:
        scm.run()
    assert error.value.code == "PROJECT_WORKSPACE_REGISTERED"
    import sqlite3
    with closing(sqlite3.connect(scm.home / "operations.sqlite3")) as db:
        rows = db.execute("SELECT project_id FROM projects").fetchall()
    assert rows == [(created["project_id"],)]
