import hashlib
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from comsol_mcp import _control_client as client, _control_privacy, _lan_host as host
from comsol_mcp import _session_context as context, lan
from comsol_mcp._control_daemon import ControlDaemon


@pytest.mark.parametrize("override", [
    {"host": "-oProxyCommand=x"}, {"host": "bob@host;id"},
    {"root": "C:/app/../other"}, {"root": "C:/app&whoami"},
    {"root": "C:/app$(id)"}, {"root": "relative"},
    {"version": "65"}, {"action": "start;id"},
])
def test_reject_shell_input(override):
    args = dict(host="lab", root="C:/app", version="63", action="start")
    with pytest.raises(ValueError):
        lan.ssh_command(**(args | override))


def test_ssh_bash_command():
    cmd = lan.ssh_command("user@lab", r"C:\Apps\cm21", "64", "stdio")
    assert cmd[:2] == ["ssh", "-T"]
    assert {"-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oUpdateHostKeys=no",
            "-oForwardAgent=no", "-oClearAllForwardings=yes", "-oControlMaster=no",
            "-oControlPath=none"} <= set(cmd[2:-3])
    assert cmd[-3:] == ["--", "user@lab",
        "C:/Apps/cm21/venv/Scripts/python.exe -I -B -X utf8 -m comsol_mcp._lan_host 64 stdio"]


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    monkeypatch.setenv(host._PROFILE, "profile63")
    instance = ControlDaemon(tmp_path / "control", project_root=tmp_path, registry={})
    instance._control_start_epoch_ms = 202
    try:
        yield instance
    finally:
        instance.close()


@pytest.mark.parametrize("guard", ["pid", "birth", "profile", "code", "busy", "idle"])
def test_stop_guard(daemon, guard):
    request = dict(pid=os.getpid(), birth=daemon._control_start_epoch_ms,
                   profile="profile63", code=host.LOADED_CODE_IDENTITY)
    if guard == "busy":
        daemon._control_dispatch_inflight = 1
    elif guard != "idle":
        request[guard] = "other"
    try:
        result = host.shutdown_if_idle(daemon, request)
        assert daemon._closing is (guard == "idle")
        if guard == "idle":
            assert result == {"success": True, "status": "CLOSING"}
        else:
            expected = "LAN_DAEMON_BUSY" if guard == "busy" else "LAN_DAEMON_MISMATCH"
            assert result == {"success": False, "error": expected}
    finally:
        daemon._control_dispatch_inflight = 0
        daemon._closing = False


@pytest.mark.parametrize("profile", ["profile63", "profile64", None])
def test_stop_checks_health_before_shutdown(monkeypatch, daemon, profile):
    if profile is None:
        monkeypatch.delenv(host._PROFILE)
    else:
        monkeypatch.setenv(host._PROFILE, profile)
    health = daemon.dispatch({"operation": "session_health", "arguments": {}, "execution": {}})
    assert ("lan_profile" in health["data"]) == (profile is not None)
    monkeypatch.setenv(host._PROFILE, "profile63")
    monkeypatch.setenv("COMSOL_SERVER_MCP_CONTROL_MODE", "attach-only")
    monkeypatch.delenv("COMSOL_SERVER_MCP_SCM_ENDPOINT_CONFIG", raising=False)
    endpoint = dict(pid=os.getpid(), process_start_epoch_ms=daemon._control_start_epoch_ms)
    monkeypatch.setattr(client, "control_home", lambda **kw: None)
    monkeypatch.setattr(client, "_read_endpoint", lambda home: endpoint)
    monkeypatch.setattr(host, "_alive", Mock(side_effect=[True, False]))
    rpc = Mock(side_effect=[health, health, {"success": True}])
    monkeypatch.setattr(client, "_request", rpc)
    if profile == "profile63":
        assert host.control("stop")["exit_confirmed"] is True
        assert rpc.call_args.args[1]["operation"] == "_lan_stop_idle_daemon"
    else:
        with pytest.raises(RuntimeError, match="LAN_DAEMON_MISMATCH"):
            host.control("stop")
        assert [c.args[1]["operation"] for c in rpc.call_args_list] == ["session_health"] * 2


@pytest.mark.parametrize("windows,ready", [(True, True), (True, False), (False, True)])
def test_start_event_and_attach_only(monkeypatch, tmp_path, windows, ready):
    mode = "COMSOL_SERVER_MCP_CONTROL_MODE"
    monkeypatch.setenv(mode, "attach-only")
    monkeypatch.setenv(host._PROFILE, "profile64")
    monkeypatch.delenv(host._BOOT, raising=False)
    monkeypatch.delenv("COMSOL_SERVER_MCP_SCM_ENDPOINT_CONFIG", raising=False)
    events = Mock(WAIT_TIMEOUT=258)
    events.WaitForSingleObject.return_value = 0 if ready else 258
    monkeypatch.setitem(sys.modules, "win32event", events)
    monkeypatch.setattr(client, "_is_windows", lambda: windows)
    monkeypatch.setattr(client, "control_home", lambda **kw: tmp_path)
    monkeypatch.setattr(_control_privacy, "with_log", lambda home, launch: launch(None))
    endpoint = {"pid": 1234, "process_start_epoch_ms": 202}
    monkeypatch.setattr(client, "_read_endpoint", Mock(side_effect=[None, endpoint]))
    health = dict(code_identity=client.LOADED_CODE_IDENTITY, control_pid=1234,
                  control_start_epoch_ms=202, lan_profile="profile64", active_jobs=[])
    monkeypatch.setattr(client, "_request", Mock(return_value={"success": True, "data": health}))

    def spawn(home, stream):
        assert os.environ[mode] == "auto"
        assert (host._BOOT in os.environ) == windows
        if windows and ready:
            host.notify_ready()
        return SimpleNamespace(poll=lambda: 1)

    monkeypatch.setattr(client, "_spawn_control_daemon", Mock(side_effect=spawn))
    if ready:
        assert host.control("start")["status"] == "READY"
    else:
        with pytest.raises(RuntimeError, match="startup was not confirmed"):
            host.control("start")
        client._request.assert_not_called()
    client._spawn_control_daemon.assert_called_once()
    assert os.environ[mode] == "attach-only" and host._BOOT not in os.environ
    assert events.SetEvent.call_count == int(windows and ready)
    assert events.CreateEvent.return_value.Close.call_count == (1 + int(ready) if windows else 0)


@pytest.mark.parametrize("platform,profile", [("nt", "63"), ("nt", ""), ("posix", "64")])
def test_session_directory(tmp_path, monkeypatch, platform, profile):
    monkeypatch.setattr(context, "os", SimpleNamespace(name=platform, environ={host._PROFILE: profile}))
    name = context.session_state_directory(tmp_path, "p", "s").name
    digest = hashlib.sha256(b"p\0s")
    if platform == "nt" and profile:
        from base64 import b32decode
        assert len(name) == 52 and b32decode(name + "====") == digest.digest()
    else:
        assert name == digest.hexdigest()


def test_version_profiles(tmp_path, monkeypatch):
    from comsol_mcp import _session_server

    env = {"COMSOL_SERVER_MCP_SCM_ENDPOINT_CONFIG": "inherited"}
    monkeypatch.setattr(host, "os", SimpleNamespace(environ=env))
    monkeypatch.setattr(_control_privacy, "prepare_home", lambda path, create: None)
    monkeypatch.setattr(_session_server, "windows_owned_server_path_budget", Mock())
    releases = {"63": "6.3.0.290", "64": "6.4.0.293", "2027": "2027.0.0.305"}
    engines = {v: str(tmp_path / v) for v in releases}
    config = {"jdk": str(tmp_path), "installations": engines}
    manifest = tmp_path / "lan.json"
    manifest.write_text(json.dumps(config))
    for binary in ("bin/java.exe", "bin/javac.exe", "63/bin/win64/comsolmphserver.exe",
                   "64/bin/win64/comsolmphserver.exe", "2027/bin/win64/comsolmphserver.exe",
                   "jdk21/bin/java.exe", "jdk21/bin/javac.exe"):
        path = tmp_path / binary
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    profiles = set()
    for version in engines:
        (tmp_path / version / "readme.txt").write_text(f"COMSOL {releases[version]} README")
        if version == "2027":
            with pytest.raises(ValueError, match="JDK"):
                host.configure(tmp_path, version)
            config["jdks"] = {version: str(tmp_path / "jdk21")}
            manifest.write_text(json.dumps(config))
        assert host.configure(tmp_path, version) == (tmp_path / ("r" + version), tmp_path / ("p" + version))
        assert env["COMSOL_JAVA_HOME"] == str(tmp_path / "jdk21" if version == "2027" else tmp_path)
        assert env["COMSOL_ROOT"] == engines[version]
        assert env["COMSOL_SERVER_MCP_CONTROL_MODE"] == "attach-only"
        assert "COMSOL_SERVER_MCP_SCM_ENDPOINT_CONFIG" not in env
        profiles.add(env[host._PROFILE])
    assert len(profiles) == 3
    assert "r2027" in _session_server.windows_owned_server_path_budget.call_args.args[0].parts
    assert lan.ssh_command("lab", "C:/app", "2027", "stdio")[-1].endswith(" 2027 stdio")
    readme = tmp_path / "2027/readme.txt"
    readme.write_text("COMSOL 2027.0.0.310 README")
    host.configure(tmp_path, "2027")
    assert env[host._PROFILE] not in profiles
    for wrong in ("6.4.0.293", "20270.0.0.305", "2027.0", "unknown"):
        readme.write_text(f"COMSOL {wrong} README")
        with pytest.raises(ValueError, match="readme"):
            host.configure(tmp_path, "2027")
    readme.unlink()
    with pytest.raises(ValueError, match="readme"):
        host.configure(tmp_path, "2027")
    config["jdks"]["64"] = "relative"
    manifest.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="absolute"):
        host.configure(tmp_path, "64")
    with pytest.raises(ValueError, match="Unsupported"):
        host.configure(tmp_path, "65")


@pytest.mark.parametrize("action", ["status", "stop"])
def test_missing_endpoint_never_starts(monkeypatch, action):
    monkeypatch.setattr(client, "control_home", lambda **kw: None)
    monkeypatch.setattr(client, "_read_endpoint", lambda home: None)
    monkeypatch.setattr(client, "ensure_control", Mock(side_effect=AssertionError))
    assert host.control(action) == {"success": True, "status": "STOPPED"}


def test_retained_children_require_matching_reap_receipt(daemon):
    key = ("p", "s")
    worker = object()
    server = SimpleNamespace(process=SimpleNamespace(poll=lambda: 1))
    child = SimpleNamespace(poll=lambda: None)
    daemon._session_worker_handles[key] = worker
    daemon._session_server_handles[key] = server
    try:
        assert host._retains_children(daemon)
        daemon._lan_retired_children[key] = (server, worker, child)
        assert host._retains_children(daemon)
        child.poll = lambda: 1
        assert not host._retains_children(daemon)
        daemon._session_worker_handles[key] = object()
        assert host._retains_children(daemon)
    finally:
        daemon._session_worker_handles.clear()
        daemon._session_server_handles.clear()
