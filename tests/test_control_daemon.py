from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._execution_contract import SessionLedger
from comsol_mcp._execution_service import ExecutionService


class Adapter:
    def model_snapshot(self, tag): return {"model_tag": tag, "server_instance_id": "server", "fingerprint": "fp", "external_event_counter": 0}


def _reconcile_project(daemon):
    created = daemon.dispatch({
        "operation": "project.create",
        "arguments": {"label": "reconcile", "workspace": "reconcile",
                      "policy": {"permissions": ["inspect", "project_write"]}},
        "execution": {"request_id": "create-reconcile", "idempotency_key": "create-reconcile"},
    })
    assert created["success"] is True, created
    return created["data"]["project"]["project_id"]


def test_health_without_worker_and_unknown_operation(tmp_path, request):
    daemon = ControlDaemon(tmp_path)
    request.addfinalizer(daemon.close)
    assert daemon.dispatch({"operation": "session_health", "arguments": {}, "execution": {}})["success"]
    assert daemon.dispatch({"operation": "nope", "arguments": {}, "execution": {}})["error"]["code"] == "UNSUPPORTED_OPERATION"


def test_daemon_routes_callback_through_service_and_idempotency(tmp_path, request):
    service = ExecutionService(SessionLedger("s", "server"), Adapter(), project_root=tmp_path)
    ref = service.bind_model("m")["execution"]["model_ref"]
    daemon = ControlDaemon(tmp_path, service=service, registry={"set_parameters": lambda args: {"success": True, "data": args}})
    request.addfinalizer(daemon.close)
    request = {"operation": "set_parameters", "arguments": {"x": 1}, "execution": {"model_ref": ref, "expected_revision": 0, "idempotency_key": "key", "request_id": "r"}}
    one = daemon.dispatch(request)
    two = daemon.dispatch(request)
    assert one["success"] and two == one


def test_lazy_bootstrap_requires_explicit_runtime_environment(tmp_path, monkeypatch, request):
    monkeypatch.delenv("COMSOL_ROOT", raising=False)
    monkeypatch.delenv("COMSOL_JAVA_HOME", raising=False)
    monkeypatch.delenv("JAVA_HOME", raising=False)
    daemon = ControlDaemon(tmp_path)
    request.addfinalizer(daemon.close)
    result = daemon.dispatch({"operation": "server_connect", "arguments": {"host": "127.0.0.1", "port": 5678}, "execution": {}})
    assert result["success"] is False
    assert result["error"]["code"] == "RUNTIME_CONFIGURATION_REQUIRED"


def test_timeout_fields_reject_bool_and_nonfinite_without_callback(tmp_path, request):
    daemon = ControlDaemon(tmp_path)
    request.addfinalizer(daemon.close)
    for value in (True, float("inf"), -1):
        result = daemon.dispatch({"operation": "session_health", "arguments": {}, "execution": {"queue_timeout_s": value}})
        assert result["error"]["code"] == "INVALID_REQUEST"


def test_reconcile_uses_durable_completion_after_worker_replacement(tmp_path):
    class Replacement:
        def status(self, identifier):
            pytest.fail("completed old request must not be resubmitted or queried in replacement")
    import pytest
    root = tmp_path / "projects"
    root.mkdir()
    daemon = ControlDaemon(tmp_path / "control", project_root=root, worker=Replacement())
    try:
        project_id = _reconcile_project(daemon)
        record, _ = daemon.store.begin(request_id="r", idempotency_key="k", request_hash="h", operation="model_load",
                                       metadata={"execution": {"project_id": project_id}})
        job_id = record["job_id"]
        # A completed durable request is proven only by the matching
        # submitted/observed pair carrying its request kind and terminal reply.
        daemon.store.add_event(job_id, "worker_request", {
            "request_id": "old-worker-load", "phase": "submitted", "kind": "model"})
        daemon.store.add_event(job_id, "worker_request", {
            "request_id": "old-worker-load", "phase": "observed", "kind": "model",
            "status": "SUCCEEDED",
            "reply": {"ok": True, "request_id": "old-worker-load", "type": "model",
                      "status": "SUCCEEDED", "result": None}})
        daemon.store.update_job(job_id, "UNKNOWN")
        result = daemon.dispatch({"operation": "job_reconcile", "arguments": {"job_id": job_id},
                                  "execution": {"project_id": project_id}})
        assert result["data"]["status"] == "UNKNOWN"
        assert result["data"]["metadata"]["reconciled_quiescent"] is True
        assert result["data"]["metadata"]["replay_performed"] is False
    finally:
        daemon.close()


def test_reconcile_never_ignores_pending_request_beyond_first_log_page(tmp_path):
    class Replacement:
        def status(self, identifier):
            # The replacement Worker answers with a protocol-complete status
            # reply whose type matches the request kind recorded durably.
            return {"ok": True, "request_id": identifier, "type": "run_study",
                    "status": "RUNNING"}
    from types import SimpleNamespace
    root = tmp_path / "projects"
    root.mkdir()
    daemon = ControlDaemon(tmp_path / "control", project_root=root, worker=Replacement())
    try:
        project_id = _reconcile_project(daemon)
        daemon.backend.service = SimpleNamespace(ledger=SimpleNamespace(
            session_id="legacy-session", permissions={"inspect", "project_write"},
        ))
        daemon.backend.worker_identity = {"connection_epoch": 4, "worker_instance_id": "legacy-worker"}
        record, _ = daemon.store.begin(
            request_id="r", idempotency_key="k", request_hash="h", operation="run_study",
            metadata={"operation": "run_study", "arguments": {},
                      "execution": {"project_id": project_id, "session_id": "legacy-session"},
                      "runtime_binding": {"kind": "default_backend", "project_id": project_id,
                                          "session_id": "legacy-session", "worker_epoch": 4,
                                          "worker_instance_id": "legacy-worker"}},
        )
        job_id = record["job_id"]
        for index in range(501):
            request_id = str(index)
            daemon.store.add_event(job_id, "worker_request", {
                "request_id": request_id, "phase": "submitted", "kind": "run_study"})
            if index < 500:
                daemon.store.add_event(job_id, "worker_request", {
                    "request_id": request_id, "phase": "observed", "kind": "run_study",
                    "status": "SUCCEEDED",
                    "reply": {"ok": True, "request_id": request_id, "type": "run_study",
                              "status": "SUCCEEDED", "result": None}})
        daemon.store.update_job(job_id, "UNKNOWN")
        result = daemon.dispatch({"operation": "job_reconcile", "arguments": {"job_id": job_id},
                                  "execution": {"project_id": project_id}})
        assert result["success"] is True, result
        assert result["data"]["status"] == "RECONCILING"
        assert result["data"]["metadata"]["reconciled_quiescent"] is False
    finally:
        daemon.close()


def test_callback_exception_persists_unknown_and_restart_reconciles_without_replay(tmp_path, monkeypatch):
    calls = []
    root = tmp_path / "projects"
    root.mkdir()
    home = tmp_path / "control"
    registry = {"set_parameters": lambda _args: None}
    daemon = ControlDaemon(home, project_root=root, registry=registry)

    def lost_worker_callback(*_args):
        calls.append("called")
        raise RuntimeError("worker transport disappeared after dispatch")

    monkeypatch.setattr(daemon.backend, "invoke", lost_worker_callback)
    try:
        created = daemon.dispatch({
            "operation": "project.create",
            "arguments": {"label": "recovery", "workspace": "recovery",
                          "policy": {"permissions": ["inspect", "project_write"]}},
            "execution": {"request_id": "create", "idempotency_key": "create"},
        })
        assert created["success"] is True, created
        project_id = created["data"]["project"]["project_id"]
        request = {
            "operation": "set_parameters",
            "arguments": {"x": 1},
            "execution": {"project_id": project_id, "idempotency_key": "lost", "request_id": "lost"},
        }
        result = daemon.dispatch(request)
        assert "execution" in result, result
        job_id = result["execution"]["job_id"]
        assert calls == ["called"]
        assert result["success"] is False
        assert result["error"]["code"] == "EXECUTION_STATE_UNKNOWN"
        assert result["error"]["safe_retry"] is False
        observed = daemon.dispatch({"operation": "job_status", "arguments": {"job_id": job_id},
                                    "execution": {"project_id": project_id}})
        assert observed["data"]["status"] == "UNKNOWN"
        assert observed["data"]["finished_at"] is None
    finally:
        daemon.close()

    restarted = ControlDaemon(home, project_root=root, registry=registry)
    monkeypatch.setattr(restarted.backend, "invoke", lost_worker_callback)
    try:
        after_restart = restarted.dispatch({"operation": "job_status", "arguments": {"job_id": job_id},
                                            "execution": {"project_id": project_id}})
        assert after_restart["data"]["status"] == "UNKNOWN"
        replay = restarted.dispatch(request)
        assert replay == result
        reconciled = restarted.dispatch({"operation": "job_reconcile", "arguments": {"job_id": job_id},
                                         "execution": {"project_id": project_id}})
        assert reconciled["success"] is False
        assert reconciled["error"]["safe_retry"] is False
        assert calls == ["called"]
    finally:
        restarted.close()


SCM_STARTUP_IDENTITY_KEYS = {
    "schema", "event", "observed_at_utc", "pid", "birth", "exit_code",
    "exception_type", "errno", "winerror", "error_category",
    "error_code", "frames",
}


def _scm_startup_identity_row():
    return {
        "schema": "COMSOL_CONTROL_DAEMON_IDENTITY_V1",
        "event": "DAEMON_SCM_STARTUP_FAILED",
        "observed_at_utc": "2026-12-09T03:30:00.000Z",
        "pid": 41001,
        "birth": None,
        "exit_code": None,
        "exception_type": "OSError",
        "errno": 2,
        "winerror": 5,
        "error_category": "DAEMON_SCM_STARTUP_FAILED",
        "error_code": "SCM_FIXTURE_FAILURE",
        "frames": [
            ["_control_daemon.py", "_serve_daemon_body", 16301],
            ["_windows_scm_publisher.py", "prepare_home", 324],
        ],
    }


def _clear_scm_environment(monkeypatch):
    for name in ("COMSOL_MCP_HOST_PROVIDER_CONFIG", "COMSOL_MCP_DISK_RESOURCE_CONFIG",
                 "COMSOL_MCP_MEMORY_RESOURCE_CONFIG", "COMSOL_MCP_WINDOWS_T037_PROFILE",
                 "COMSOL_PROJECT_ROOT"):
        monkeypatch.delenv(name, raising=False)


def _scm_chain_import_allowed():
    """Locally suppress the pre-existing Python 3.14.9 ctypes _pack_
    DeprecationWarning raised while importing the Windows SCM module chain.
    """
    import contextlib
    import warnings

    @contextlib.contextmanager
    def manager():
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=".*_pack_.*", category=DeprecationWarning)
            yield

    return manager()


def test_scm_startup_identity_accepts_extended_schema_and_persists_exact_fields(tmp_path):
    import json
    from comsol_mcp._control_daemon import _write_control_daemon_identity

    row = _scm_startup_identity_row()
    assert _write_control_daemon_identity(tmp_path, row) == row
    persisted = json.loads((tmp_path / "control_daemon_identity.json").read_text(encoding="utf-8"))
    assert persisted == row
    assert set(persisted) == SCM_STARTUP_IDENTITY_KEYS
    # The startup record must land in the literal underscore filename and
    # must never touch the dashed legacy destination.
    assert not (tmp_path / "control-daemon-identity.json").exists()


def test_scm_startup_record_coexists_with_later_ready_on_their_own_files(tmp_path):
    # Routing is per event: the literal underscore file holds only the
    # startup record, and a later READY still writes the dashed legacy file,
    # so the separate startup snapshot may remain after READY.
    import json
    from comsol_mcp._control_daemon import _write_control_daemon_identity

    startup_row = _scm_startup_identity_row()
    assert _write_control_daemon_identity(tmp_path, startup_row) == startup_row
    ready_row = {
        "schema": "COMSOL_CONTROL_DAEMON_IDENTITY_V1",
        "event": "DAEMON_READY",
        "observed_at_utc": "2026-12-09T03:31:00.000Z",
        "pid": 41003,
        "birth": "start_epoch_ms:1790641470229",
        "exit_code": None,
        "exception_type": None,
        "errno": None,
        "winerror": None,
        "error_category": None,
    }
    assert _write_control_daemon_identity(tmp_path, ready_row) == ready_row
    assert json.loads((tmp_path / "control_daemon_identity.json").read_text(
        encoding="utf-8")) == startup_row
    assert json.loads((tmp_path / "control-daemon-identity.json").read_text(
        encoding="utf-8")) == ready_row


def test_scm_startup_identity_rejects_unsafe_or_oversized_payloads(tmp_path):
    import pytest
    from comsol_mcp._control_daemon import _write_control_daemon_identity

    base = _scm_startup_identity_row()
    oversized_frames = [["_control_daemon.py", "serve", 1] for _ in range(13)]
    invalid = (
        # the new event may not use the base ten-key schema
        {key: value for key, value in base.items() if key not in ("error_code", "frames")},
        {**base, "message": "private exception detail"},
        {**base, "traceback": "private frame text"},
        {**base, "error_code": "lower_case_code"},
        {**base, "error_code": "SCM_PATH/private"},
        {**base, "error_code": "SCM " + "S" * 61},
        {**base, "error_code": 7},
        {**base, "error_code": True},
        {**base, "error_category": "DAEMON_SERVE_LOOP_RAISED"},
        {**base, "exit_code": 1},
        {**base, "exception_type": "module.PrivateName"},
        {**base, "frames": tuple(base["frames"])},
        {**base, "frames": oversized_frames},
        {**base, "frames": [["/absolute/path/_control_daemon.py", "serve", 1]]},
        {**base, "frames": [["..\\evil\\x.py", "serve", 1]]},
        {**base, "frames": [["licenseinfo", "serve", 1]]},
        {**base, "frames": [["mod.py", "<module>", 1]]},
        {**base, "frames": [["mod.py", "fn", "12"]]},
        {**base, "frames": [["mod.py", "fn", 0]]},
        {**base, "frames": [["mod.py", "fn", -3]]},
        {**base, "frames": [["mod.py", "fn", True]]},
        {**base, "frames": [["mod.py", "fn"]]},
        {**base, "frames": [["mod.py", "fn", 1, "extra"]]},
    )
    for payload in invalid:
        with pytest.raises(ValueError):
            _write_control_daemon_identity(tmp_path, payload)


def test_legacy_identity_events_keep_the_original_fixed_field_set(tmp_path):
    import pytest
    import json
    from comsol_mcp._control_daemon import _write_control_daemon_identity

    base = {
        "schema": "COMSOL_CONTROL_DAEMON_IDENTITY_V1",
        "observed_at_utc": "2026-12-09T03:30:00.000Z",
        "pid": 41002,
        "birth": "start_epoch_ms:1790641470227",
        "exit_code": None,
        "exception_type": None,
        "errno": None,
        "winerror": None,
        "error_category": None,
    }
    assert _write_control_daemon_identity(tmp_path, {**base, "event": "DAEMON_READY"})
    returned = {**base, "event": "DAEMON_SERVE_RETURNED",
                "error_category": "DAEMON_SERVE_LOOP_RETURNED"}
    assert _write_control_daemon_identity(tmp_path, returned)
    failed = {**base, "event": "DAEMON_SERVE_FAILED", "exception_type": "RuntimeError",
              "error_category": "DAEMON_SERVE_LOOP_RAISED"}
    assert _write_control_daemon_identity(tmp_path, failed)

    for invalid in (
        {**failed, "error_code": None, "frames": []},
        {**base, "event": "DAEMON_SCM_STARTUP_FAILD"},
        {**returned, "exit_code": 0},
        {**base, "event": "DAEMON_SCM_STARTUP_FAILED"},
    ):
        with pytest.raises(ValueError):
            _write_control_daemon_identity(tmp_path, invalid)

    # Legacy events stay pinned to the dashed file; the startup-only
    # underscore file is never created by them.
    assert json.loads((tmp_path / "control-daemon-identity.json").read_text(
        encoding="utf-8"))["event"] == "DAEMON_SERVE_FAILED"
    assert not (tmp_path / "control_daemon_identity.json").exists()


def _scm_raise_after_depth(depth):
    if depth <= 0:
        raise RuntimeError("deep fixture message with /absolute/path and Bearer s3cr3t")
    return _scm_raise_after_depth(depth - 1)


def test_scm_frame_sanitizer_bounds_depth_and_strips_paths():
    from comsol_mcp import _control_daemon as control

    try:
        _scm_raise_after_depth(30)
    except RuntimeError as raised:
        frames = control._sanitized_scm_startup_frames(raised)
    assert 0 < len(frames) <= control._CONTROL_DAEMON_MAX_STARTUP_FRAMES
    for filename, function, lineno in frames:
        assert "/" not in filename and "\\" not in filename
        assert control._CONTROL_DAEMON_SAFE_FRAME_FILE_RE.fullmatch(filename)
        assert type(lineno) is int and lineno >= 1
    assert frames[-1][1] == "_scm_raise_after_depth"
    assert all(filename == "test_control_daemon.py" for filename, _, _ in frames)


def test_scm_frame_sanitizer_drops_non_file_frames_and_missing_traceback():
    from comsol_mcp import _control_daemon as control

    assert control._sanitized_scm_startup_frames(RuntimeError("never raised")) == []
    try:
        exec("raise RuntimeError('via exec')")
    except RuntimeError as raised:
        frames = control._sanitized_scm_startup_frames(raised)
    assert frames == [["test_control_daemon.py", frames[0][1], frames[0][2]]]
    assert frames[0][0] != "<string>"


def test_scm_startup_recorder_bounds_error_code_and_native_fields(tmp_path):
    import json
    from comsol_mcp._control_daemon import _record_control_daemon_scm_startup_failure

    class Crafted(RuntimeError):
        pass

    error = Crafted("Bearer s3cr3t-daemon-token and C:\\Windows\\private detail")
    error.code = "lower_case_rejected"
    error.errno = "not-an-int"
    error.winerror = True
    try:
        raise error
    except Crafted as raised:
        _record_control_daemon_scm_startup_failure(tmp_path, raised)

    raw = (tmp_path / "control_daemon_identity.json").read_text(encoding="utf-8")
    row = json.loads(raw)
    assert row["exception_type"] == "Crafted"
    assert row["error_code"] is None
    assert row["errno"] is None and row["winerror"] is None
    assert row["exit_code"] is None and row["birth"] is None
    assert "s3cr3t" not in raw and "Windows" not in raw and "Bearer" not in raw
    assert str(tmp_path) not in raw and "/" not in raw.split('"frames"')[1]
    assert not (tmp_path / "control-daemon-identity.json").exists()


def test_serve_scm_failure_after_verified_home_records_sanitized_identity(tmp_path, monkeypatch):
    import json
    import pytest
    from comsol_mcp import _control_daemon as control
    with _scm_chain_import_allowed():
        # Pre-existing interpreter-level deprecation in the SCM import chain.
        from comsol_mcp import _windows_scm_publisher as publisher

    _clear_scm_environment(monkeypatch)
    secret = "task-owned-token-S3CR3T"

    class Crafted(RuntimeError):
        pass

    home = tmp_path / "scm-home"
    home.mkdir(mode=0o700)
    state = {"publisher": None}

    class FakePublisher:
        def __init__(self):
            self.aborted = False
            self._pyhome = home
            self._lock = self._Lock()

        class _Lock:
            def close(self):
                pass

        def check(self):
            pass

        def transport_secret(self):
            error = Crafted(f"secret refusal Bearer {secret} under {self._pyhome}")
            error.code = "SCM_FIXTURE_REFUSAL"
            error.errno = -12
            error.winerror = 5
            raise error

        def bind_original(self, daemon, profile_source_sha256):
            pass

        def abort_before_publication(self):
            self.aborted = True

        def finish_after_daemon(self):
            pass

    def fake_prepare_home(home_path, runtime):
        state["publisher"] = FakePublisher()
        return state["publisher"]

    monkeypatch.setattr(publisher, "prepare_home", fake_prepare_home)
    with pytest.raises(Crafted, match="secret refusal"):
        control.serve(home, _scm_runtime=object())
    # The existing abort-then-raise cleanup order is preserved.
    assert state["publisher"].aborted is True

    raw = (home / "control_daemon_identity.json").read_text(encoding="utf-8")
    row = json.loads(raw)
    assert row["event"] == "DAEMON_SCM_STARTUP_FAILED"
    assert row["error_category"] == "DAEMON_SCM_STARTUP_FAILED"
    assert row["exception_type"] == "Crafted"
    assert row["error_code"] == "SCM_FIXTURE_REFUSAL"
    assert row["errno"] == -12 and row["winerror"] == 5
    assert row["exit_code"] is None and row["birth"] is None
    assert any(filename == "test_control_daemon.py" and function == "transport_secret"
               for filename, function, _ in row["frames"])
    assert all("/" not in filename and "\\" not in filename
               for filename, _, _ in row["frames"])
    assert secret not in raw and "Bearer" not in raw and str(tmp_path) not in raw
    assert not (home / "control-daemon-identity.json").exists()


def test_serve_scm_early_failure_without_home_creates_nothing(tmp_path, monkeypatch):
    import pytest
    from comsol_mcp import _control_daemon as control
    with _scm_chain_import_allowed():
        # Pre-existing interpreter-level deprecation in the SCM import chain.
        from comsol_mcp import _windows_scm_publisher as publisher

    _clear_scm_environment(monkeypatch)

    class Crafted(RuntimeError):
        pass

    def refusing_prepare_home(home, runtime):
        raise Crafted("refused before home preparation")

    monkeypatch.setattr(publisher, "prepare_home", refusing_prepare_home)
    home = tmp_path / "absent-home"
    with pytest.raises(Crafted, match="refused before home preparation"):
        control.serve(home, _scm_runtime=object())
    assert not home.exists()


def test_serve_scm_prepare_home_failure_writes_no_identity_even_with_existing_home(
        tmp_path, monkeypatch):
    # A pre-existing directory is not proof of SCM ownership/ACL/namespace.
    # When prepare_home fails, the home was never verified, so the startup
    # record must stay unwritten even though the directory is writable.
    import pytest
    from comsol_mcp import _control_daemon as control
    with _scm_chain_import_allowed():
        # Pre-existing interpreter-level deprecation in the SCM import chain.
        from comsol_mcp import _windows_scm_publisher as publisher

    _clear_scm_environment(monkeypatch)

    class Crafted(RuntimeError):
        pass

    def refusing_prepare_home(home, runtime):
        raise Crafted("refused during home preparation")

    monkeypatch.setattr(publisher, "prepare_home", refusing_prepare_home)
    home = tmp_path / "writable-unverified-home"
    home.mkdir(mode=0o700)
    with pytest.raises(Crafted, match="refused during home preparation"):
        control.serve(home, _scm_runtime=object())
    assert not (home / "control-daemon-identity.json").exists()
    assert not (home / "control_daemon_identity.json").exists()
    assert list(home.iterdir()) == []


def test_serve_scm_startup_record_requires_verified_publisher(tmp_path, monkeypatch):
    # If the publisher can no longer re-verify its owned home and secure
    # handle at record time, the record fails closed even though a startup
    # failure was observed.
    import pytest
    from comsol_mcp import _control_daemon as control
    with _scm_chain_import_allowed():
        # Pre-existing interpreter-level deprecation in the SCM import chain.
        from comsol_mcp import _windows_scm_publisher as publisher

    _clear_scm_environment(monkeypatch)

    class FakePublisher:
        def __init__(self):
            self.finished = False
            self._pyhome = home
            self._lock = self._Lock()

        class _Lock:
            def close(self):
                pass

        def check(self):
            raise RuntimeError("publisher verification refused")

        def transport_secret(self):
            return "task-owned-transport-secret-S3CR3T"

        def bind_original(self, daemon, profile_source_sha256):
            pass

        def abort_before_publication(self):
            pass

        def finish_after_daemon(self):
            self.finished = True

    state = {"publisher": None}

    def fake_prepare_home(home_path, runtime):
        state["publisher"] = FakePublisher()
        return state["publisher"]

    monkeypatch.setattr(publisher, "prepare_home", fake_prepare_home)
    home = tmp_path / "unverified-publisher-home"
    home.mkdir(mode=0o700)
    with _scm_chain_import_allowed():
        # Pre-existing interpreter-level deprecation in the SCM import chain.
        from comsol_mcp._windows_t037_broker import WindowsScmError

    with pytest.raises(WindowsScmError) as raised:
        control.serve(home, _scm_runtime=object(), _scm_profile_source_sha256="a" * 64)
    assert raised.value.code == "SCM_ORIGINAL_PUBLISHER_REQUIRED"
    assert state["publisher"].finished is True
    assert not (home / "control-daemon-identity.json").exists()
    assert not (home / "control_daemon_identity.json").exists()


def test_serve_without_scm_runtime_records_no_startup_identity(tmp_path, monkeypatch):
    import pytest
    from comsol_mcp import _control_daemon as control

    _clear_scm_environment(monkeypatch)

    class FakeLock:
        def __init__(self, _path):
            pass

        def close(self):
            pass

    class RefusingDaemon:
        def __init__(self, _home, **_kwargs):
            raise RuntimeError("constructor refused with Bearer s3cr3t-daemon-token")

    monkeypatch.setattr(control, "ProcessLock", FakeLock)
    monkeypatch.setattr(control, "ControlDaemon", RefusingDaemon)
    home = tmp_path / "plain-home"
    with pytest.raises(RuntimeError, match="constructor refused"):
        control.serve(home)
    assert not (home / "control-daemon-identity.json").exists()
    assert not (home / "control_daemon_identity.json").exists()


def test_serve_scm_listener_identity_never_records_transport_token(tmp_path, monkeypatch):
    import json
    import os
    import pytest
    from comsol_mcp import _control_daemon as control
    with _scm_chain_import_allowed():
        # Pre-existing interpreter-level deprecation in the SCM import chain.
        from comsol_mcp import _windows_scm_publisher as publisher

    _clear_scm_environment(monkeypatch)
    secret = "task-owned-transport-secret-"

    class FakePublisher:
        def __init__(self):
            self.finished = False
            self._pyhome = home
            self._lock = self._Lock()

        class _Lock:
            def close(self):
                pass

        def check(self):
            pass

        def transport_secret(self):
            return secret

        def bind_original(self, daemon, profile_source_sha256):
            pass

        def finish_after_daemon(self):
            self.finished = True

    state = {"publisher": None}

    def fake_prepare_home(home, runtime):
        state["publisher"] = FakePublisher()
        return state["publisher"]

    monkeypatch.setattr(publisher, "prepare_home", fake_prepare_home)
    home = tmp_path / "scm-listener-home"
    home.mkdir(mode=0o700)
    with _scm_chain_import_allowed():
        # Pre-existing interpreter-level deprecation in the SCM import chain.
        from comsol_mcp._windows_t037_broker import WindowsScmError

    with pytest.raises(WindowsScmError) as raised:
        control.serve(home, _scm_runtime=object(), _scm_profile_source_sha256="a" * 64)
    assert raised.value.code == "SCM_ORIGINAL_PUBLISHER_REQUIRED"
    assert state["publisher"].finished is True

    raw = (home / "control_daemon_identity.json").read_text(encoding="utf-8")
    row = json.loads(raw)
    assert row["event"] == "DAEMON_SCM_STARTUP_FAILED"
    assert row["exception_type"] == "WindowsScmError"
    assert row["error_code"] == "SCM_ORIGINAL_PUBLISHER_REQUIRED"
    assert secret not in raw and "token" not in row
    assert row["pid"] == os.getpid()
    assert not (home / "control-daemon-identity.json").exists()


def test_serve_listener_takeover_prevents_startup_record_overwrite(tmp_path, monkeypatch):
    # Once the serve-loop observation owns failure reporting, a later raise
    # must not add or replace a startup record.
    import pytest
    from comsol_mcp import _control_daemon as control
    with _scm_chain_import_allowed():
        # Pre-existing interpreter-level deprecation in the SCM import chain.
        from comsol_mcp import _windows_scm_publisher as publisher

    _clear_scm_environment(monkeypatch)
    home = tmp_path / "loop-takeover-home"
    home.mkdir(mode=0o700)

    class FakePublisher:
        def __init__(self):
            self.finished = False
            self._pyhome = home
            self._lock = self._Lock()

        class _Lock:
            def close(self):
                pass

        def check(self):
            pass

        def transport_secret(self):
            return "task-owned-transport-secret-S3CR3T"

        def bind_original(self, daemon, profile_source_sha256):
            pass

        def abort_before_publication(self):
            pass

        def finish_after_daemon(self):
            self.finished = True

    state = {"publisher": None}

    def fake_prepare_home(home_path, runtime):
        state["publisher"] = FakePublisher()
        return state["publisher"]

    def fake_listener(_home, daemon, token, runtime, bootstrap_path, profile_sha,
                      publisher_arg, *, _scm_bootstrap_source_sha256=None):
        # Stand in for the real listener after it enters its serve loop.
        assert _scm_bootstrap_source_sha256 is None
        daemon._control_serve_loop_reporting_owned = True
        raise RuntimeError("loop-owned refusal s3cr3t-loop")

    monkeypatch.setattr(publisher, "prepare_home", fake_prepare_home)
    monkeypatch.setattr(control, "_serve_control_listener", fake_listener)
    with pytest.raises(RuntimeError, match="loop-owned refusal"):
        control.serve(home, _scm_runtime=object(), _scm_profile_source_sha256="a" * 64)
    assert state["publisher"].finished is True
    assert not (home / "control-daemon-identity.json").exists()
    assert not (home / "control_daemon_identity.json").exists()


def test_serve_listener_loop_ownership_boundary_keeps_serve_failed_record(tmp_path, monkeypatch):
    import json
    import pytest
    from comsol_mcp import _control_daemon as control

    _clear_scm_environment(monkeypatch)

    class FailingServer:
        server_port = 24891
        daemon_threads = False

        def serve_forever(self):
            raise RuntimeError("loop failure fixture s3cr3t-loop")

    monkeypatch.setattr(control, "ThreadingHTTPServer", lambda *_args: FailingServer())
    monkeypatch.setattr(control, "process_identity",
                        lambda _pid: {"alive": True, "start_epoch_ms": 1790641470227})
    daemon = control.ControlDaemon(tmp_path / "loop-daemon")
    try:
        with pytest.raises(RuntimeError, match="loop failure fixture"):
            control._serve_control_listener(tmp_path, daemon, "synthetic-token",
                                            None, None, None, None)
        assert daemon._control_serve_loop_reporting_owned is True
        row = json.loads((tmp_path / "control-daemon-identity.json").read_text(encoding="utf-8"))
        assert row["event"] == "DAEMON_SERVE_FAILED"
        assert row["error_category"] == "DAEMON_SERVE_LOOP_RAISED"
        assert row["exception_type"] == "RuntimeError"
        assert "s3cr3t-loop" not in json.dumps(row)
    finally:
        daemon.close()


def test_serve_windows_scm_service_profile_failure_writes_no_identity(tmp_path, monkeypatch):
    # Entrypoint profile pinning runs before the publisher prepares the home,
    # so this failure is surfaced only through the SCM error and must never
    # touch any home directory.
    import pytest
    from comsol_mcp import _control_daemon as control
    with _scm_chain_import_allowed():
        # Pre-existing interpreter-level deprecation in the SCM import chain.
        from comsol_mcp._windows_t037_broker import WindowsScmError

    _clear_scm_environment(monkeypatch)
    home = tmp_path / "scm-entrypoint-home"
    home.mkdir(mode=0o700)
    with pytest.raises(WindowsScmError) as raised:
        control.serve_windows_scm_service(home, service_name="comsol-mcp-fixture",
                                          windows_t037_profile=None)
    assert raised.value.code == "SCM_PROFILE_REQUIRED"
    assert list(home.iterdir()) == []


def _run_module_identity_probe(tmp_path, script_body):
    """Run a probe script with the current interpreter from the repository root.

    The probe must print exactly one JSON report object as its final stdout
    line so an argparse usage block or interpreter warning cannot be parsed.
    """
    import json, os, subprocess, sys
    from pathlib import Path
    probe = tmp_path / "module_identity_probe.py"
    probe.write_text(script_body, encoding="utf-8")
    repository_root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        path for path in (str(repository_root), env.get("PYTHONPATH", "")) if path
    )
    completed = subprocess.run(
        [sys.executable, "-B", str(probe)],
        cwd=repository_root, env=env, capture_output=True, text=True, timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    return completed, json.loads(completed.stdout.strip().splitlines()[-1])


def test_main_entrypoint_aliases_canonical_module_before_later_imports(tmp_path):
    # runpy._run_module_as_main is the exact startup path of python -m, and
    # --help exits inside main() after the top-level alias gate has run.
    probe = r'''
import json, runpy, sys
sys.argv = ["comsol_mcp._control_daemon", "--help"]
exit_code = None
try:
    runpy._run_module_as_main("comsol_mcp._control_daemon")
except SystemExit as requested:
    exit_code = requested.code
main_module = sys.modules["__main__"]
canonical = sys.modules.get("comsol_mcp._control_daemon")
from comsol_mcp._control_daemon import ControlDaemon as canonical_class
report = {
    "exit_code": exit_code,
    "aliased": canonical is main_module,
    "main_name": getattr(canonical, "__name__", None),
    "class_identity": canonical_class is getattr(main_module, "ControlDaemon", None),
    "parent_attribute": getattr(sys.modules.get("comsol_mcp"), "_control_daemon", None) is main_module,
}
print(json.dumps(report))
'''
    completed, report = _run_module_identity_probe(tmp_path, probe)
    assert completed.returncode == 0, completed.stderr
    assert report == {
        "exit_code": 0,
        "aliased": True,
        "main_name": "__main__",
        "class_identity": True,
        "parent_attribute": True,
    }


def test_real_dash_m_entrypoint_starts_with_canonical_alias_installed():
    # The service command line form: the real interpreter -m startup must
    # neither crash on the alias gate nor lose the argparse entrypoint.
    import subprocess, sys
    from pathlib import Path
    repository_root = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, "-B", "-m", "comsol_mcp._control_daemon", "--help"],
        cwd=repository_root, capture_output=True, text=True, timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    assert "usage:" in completed.stdout
    assert "main identity refused" not in completed.stderr


def test_conflicting_canonical_import_blocks_main_module_alias(tmp_path):
    # A process that imported the canonical module first must refuse the
    # -m alias instead of producing two ControlDaemon classes.
    probe = r'''
import json, runpy, sys
import comsol_mcp._control_daemon as canonical_before
canonical_class_before = canonical_before.ControlDaemon
sys.argv = ["comsol_mcp._control_daemon", "--help"]
outcome = "NO_REFUSAL"
message = ""
try:
    runpy._run_module_as_main("comsol_mcp._control_daemon")
except SystemExit:
    outcome = "MAIN_RAN"
except BaseException as refusal:
    outcome = type(refusal).__name__
    message = str(refusal)
report = {
    "outcome": outcome,
    "canonical_still_first": sys.modules.get("comsol_mcp._control_daemon") is canonical_before,
    "class_unmoved": canonical_before.ControlDaemon is canonical_class_before,
    "message_markers": "already imported" in message and "refused" in message,
}
print(json.dumps(report))
'''
    completed, report = _run_module_identity_probe(tmp_path, probe)
    assert completed.returncode == 0, completed.stderr
    assert report == {
        "outcome": "RuntimeError",
        "canonical_still_first": True,
        "class_unmoved": True,
        "message_markers": True,
    }
    assert "usage:" not in completed.stdout  # main() never reached


def test_embedded_run_module_namespace_cannot_alias_main_module(tmp_path):
    # runpy.run_module runs the source in a fresh namespace whose globals
    # are not sys.modules["__main__"].__dict__; the gate must refuse there
    # even though the injected __spec__ names the canonical module.
    probe = r'''
import json, runpy, sys
sys.argv = ["probe"]
outcome = "NO_REFUSAL"
message = ""
try:
    runpy.run_module("comsol_mcp._control_daemon", run_name="__main__")
except SystemExit:
    outcome = "RAN"
except BaseException as refusal:
    outcome = type(refusal).__name__
    message = str(refusal)
report = {
    "outcome": outcome,
    "canonical_in_sys_modules": "comsol_mcp._control_daemon" in sys.modules,
    "dict_identity_refusal": "__main__ module namespace" in message,
}
print(json.dumps(report))
'''
    completed, report = _run_module_identity_probe(tmp_path, probe)
    assert completed.returncode == 0, completed.stderr
    assert report == {
        "outcome": "RuntimeError",
        "canonical_in_sys_modules": False,
        "dict_identity_refusal": True,
    }


def test_direct_file_execution_refuses_before_relative_imports():
    import subprocess, sys
    from pathlib import Path
    repository_root = Path(__file__).resolve().parents[1]
    daemon_file = repository_root / "comsol_mcp" / "_control_daemon.py"
    completed = subprocess.run(
        [sys.executable, "-B", str(daemon_file)],
        cwd=repository_root, capture_output=True, text=True, timeout=180,
    )
    assert completed.returncode != 0
    assert "control daemon main identity refused" in completed.stderr
    assert "attempted relative import" not in completed.stderr


def test_canonical_import_keeps_single_module_identity():
    # Normal in-process import (the stdio/pytest path) must be untouched:
    # one canonical module, real package identity, parent attribute bound.
    import subprocess, sys
    from pathlib import Path
    repository_root = Path(__file__).resolve().parents[1]
    code = ("import sys\n"
            "import comsol_mcp._control_daemon as control\n"
            "ok = (control.__name__ == \"comsol_mcp._control_daemon\"\n"
            "      and control.__spec__.name == \"comsol_mcp._control_daemon\"\n"
            "      and sys.modules[\"comsol_mcp\"]._control_daemon is control\n"
            "      and vars(control) is not sys.modules[\"__main__\"].__dict__)\n"
            "print(\"ok\" if ok else \"FAIL\")\n")
    completed = subprocess.run([sys.executable, "-B", "-c", code], cwd=repository_root,
                               capture_output=True, text=True, timeout=180)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "ok"


def test_scm_recorder_prefers_retained_cause_from_the_same_publisher(tmp_path):
    # The live DAEMON_BINDING failure surfaces as the uniform
    # ORIGINAL_PUBLISHER_REFUSED wrapper; the verified publisher retains the
    # real refusal, and only that retained exception may be recorded.
    import json
    from comsol_mcp import _control_daemon as control
    with _scm_chain_import_allowed():
        # Pre-existing interpreter-level deprecation in the SCM import chain.
        from comsol_mcp._windows_scm_publisher_native import PublisherError

    home = tmp_path / "retained-cause-home"
    home.mkdir(mode=0o700)

    class VerifiedPublisher:
        def __init__(self):
            self._pyhome = home
            self._cause = None

        def check(self):
            pass

    publisher = VerifiedPublisher()
    try:
        try:
            raise PublisherError("DAEMON_BINDING")
        except PublisherError as internal:
            publisher._cause = internal
            raise PublisherError("ORIGINAL_PUBLISHER_REFUSED", owner=publisher) from None
    except PublisherError as raised:
        control._record_scm_startup_failure_if_safe(publisher, home, raised)

    raw = (home / "control_daemon_identity.json").read_text(encoding="utf-8")
    row = json.loads(raw)
    assert row["event"] == "DAEMON_SCM_STARTUP_FAILED"
    assert row["exception_type"] == "PublisherError"
    assert row["error_code"] == "DAEMON_BINDING"
    assert any(function == "test_scm_recorder_prefers_retained_cause_from_the_same_publisher"
               for _, function, _ in row["frames"])
    # Wrapper text stays out; the record carries only the retained cause.
    assert "ORIGINAL_PUBLISHER_REFUSED" not in raw
    assert "Original SCM endpoint publisher refused" not in raw
    assert not (home / "control-daemon-identity.json").exists()


def test_scm_recorder_keeps_wrapper_for_unbound_or_invalid_cause(tmp_path):
    import json
    from comsol_mcp import _control_daemon as control
    with _scm_chain_import_allowed():
        # Pre-existing interpreter-level deprecation in the SCM import chain.
        from comsol_mcp._windows_scm_publisher_native import PublisherError

    home = tmp_path / "wrapper-home"
    home.mkdir(mode=0o700)
    identity_file = home / "control_daemon_identity.json"

    class VerifiedPublisher:
        def __init__(self):
            self._pyhome = home
            self._cause = None

        def check(self):
            pass

    def recorded():
        return json.loads(identity_file.read_text(encoding="utf-8"))

    verified = VerifiedPublisher()
    foreign = VerifiedPublisher()
    try:
        try:
            raise PublisherError("DAEMON_BINDING")
        except PublisherError as internal:
            foreign._cause = internal
            raise PublisherError("ORIGINAL_PUBLISHER_REFUSED", owner=foreign) from None
    except PublisherError as captured:
        wrapper_from_foreign = captured

    recorded_rows = []
    # Wrapper bound to a different publisher object: record the wrapper.
    control._record_scm_startup_failure_if_safe(verified, home, wrapper_from_foreign)
    recorded_rows.append(recorded())
    identity_file.unlink()

    # Verified publisher, no retained cause: record the wrapper.
    try:
        raise PublisherError("ORIGINAL_PUBLISHER_REFUSED", owner=verified)
    except PublisherError as wrapper:
        control._record_scm_startup_failure_if_safe(verified, home, wrapper)
    recorded_rows.append(recorded())
    identity_file.unlink()

    # Retained cause is not an exception: record the wrapper.
    verified._cause = "not-an-exception"
    try:
        raise PublisherError("ORIGINAL_PUBLISHER_REFUSED", owner=verified)
    except PublisherError as wrapper:
        control._record_scm_startup_failure_if_safe(verified, home, wrapper)
    recorded_rows.append(recorded())
    identity_file.unlink()

    # Non-PublisherError exception with a valid retained cause: keep the
    # original record target untouched.
    verified._cause = PublisherError("DAEMON_BINDING")
    try:
        raise RuntimeError("plain refusal")
    except RuntimeError as plain:
        control._record_scm_startup_failure_if_safe(verified, home, plain)
    row = recorded()
    recorded_rows.append(row)
    assert row["exception_type"] == "RuntimeError"
    identity_file.unlink()

    # Verification failure suppresses the record entirely, even with a
    # bound wrapper and a valid retained cause.
    class UnverifiedPublisher(VerifiedPublisher):
        def check(self):
            raise RuntimeError("publisher verification refused")

    unverified = UnverifiedPublisher()
    try:
        try:
            raise PublisherError("DAEMON_BINDING")
        except PublisherError as internal:
            unverified._cause = internal
            raise PublisherError("ORIGINAL_PUBLISHER_REFUSED", owner=unverified) from None
    except PublisherError as wrapper:
        control._record_scm_startup_failure_if_safe(unverified, home, wrapper)
    assert not identity_file.exists()
    # Ownership proof failure leaves neither destination present.
    assert not (home / "control-daemon-identity.json").exists()

    assert [row["error_code"] for row in recorded_rows] == [
        "ORIGINAL_PUBLISHER_REFUSED", "ORIGINAL_PUBLISHER_REFUSED",
        "ORIGINAL_PUBLISHER_REFUSED", None]
