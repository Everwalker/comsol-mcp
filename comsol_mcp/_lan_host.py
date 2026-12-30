"""Windows entry point for an isolated, version-specific LAN deployment."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import time

from ._code_identity import LOADED_CODE_IDENTITY
from ._platform_process import process_identity
from .lan import RELEASES

_PROFILE = "COMSOL_LAN_PROFILE"
_SHUTDOWN = "_lan_stop_idle_daemon"
_BOOT = "COMSOL_LAN_READY_EVENT"


def launch_and_wait(launch):
    """Never pin the old endpoint while Windows publishes its replacement."""
    from uuid import uuid4
    import win32event
    name = "Local\\comsol-lan-" + uuid4().hex
    event = win32event.CreateEvent(None, True, False, name)
    try:
        os.environ[_BOOT] = name
        try:
            process = launch()
        finally:
            os.environ.pop(_BOOT, None)
        deadline = time.monotonic() + 30
        while win32event.WaitForSingleObject(event, 100) == win32event.WAIT_TIMEOUT:
            if process.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("LAN startup was not confirmed. Check status and private log before retry.")
        # This is only a wakeup. The caller still verifies DACL, token, code and birth.
    finally:
        event.Close()


def notify_ready():
    name = os.environ.pop(_BOOT, None)
    if name:
        import win32event
        event = win32event.CreateEvent(None, True, False, name)
        try:
            win32event.SetEvent(event)
        finally:
            event.Close()


def configure(root: Path, version: str) -> tuple[Path, Path]:
    if version not in RELEASES:
        raise ValueError("Unsupported COMSOL version")
    config = json.loads((root / "lan.json").read_text(encoding="utf-8-sig"))
    jdks = config.get("jdks", {})
    if not isinstance(jdks, dict):
        raise ValueError("Expected a jdks mapping")
    java_home = jdks.get(version, config.get("jdk") if version in ("63", "64") else None)
    if not isinstance(java_home, str) or not java_home:
        raise ValueError(f"Missing JDK for COMSOL {version}")
    java = Path(java_home)
    engine = Path(config["installations"][version])
    runtime, projects = root / ("r" + version), root / ("p" + version)
    from ._control_privacy import prepare_home
    for directory in (root, runtime, projects):
        prepare_home(directory, create=False)
    if not java.is_absolute() or not engine.is_absolute():
        raise ValueError("Only absolute installation paths are supported")
    for binary in (java / "bin/java.exe", java / "bin/javac.exe",
                   engine / "bin/win64/comsolmphserver.exe"):
        if not binary.is_file():
            raise ValueError(f"Missing runtime component: {binary.name}")
    from ._runtime_installation import _readme_release
    release = _readme_release(engine)
    if not release["build"] or release["version"].split(".")[:2] != RELEASES[version].split("."):
        raise ValueError(f"Missing or mismatched COMSOL {version} release in readme.txt")
    # Do not inherit an interactive client's service endpoint, root or trust grants.
    for key in list(os.environ):
        if key.startswith(("COMSOL_MCP_", "COMSOL_SERVER_", "COMSOL_LAN_")):
            del os.environ[key]
    settings = dict(COMSOL_LAN_TARGET="win" + version, COMSOL_ROOT=str(engine), COMSOL_JAVA_HOME=str(java),
                    COMSOL_PROJECT_ROOT=str(projects), COMSOL_SERVER_MCP_HOME=str(runtime),
                    COMSOL_MCP_HOST_CONTROL="1")
    if "private_temp" in config:
        import tempfile
        from ._lock_coordination import _legacy_roots
        inventory = config["private_temp"]
        if set(inventory["roots"]) != {str(p) for p in _legacy_roots()}:
            raise RuntimeError("Unexpected original Windows TEMP location")
        local_temp = prepare_home(runtime / "temp", create=True)
        settings.update(TEMP=str(local_temp), TMP=str(local_temp), TMPDIR=str(local_temp),
                        COMSOL_LAN_ORIGINAL_LOCKS=json.dumps(inventory, sort_keys=True))
        tempfile.tempdir = None
    os.environ.update(settings)
    os.environ[_PROFILE] = hashlib.sha256(
        json.dumps([settings, release["full_release"]], sort_keys=True).encode()
    ).hexdigest()
    os.environ["COMSOL_SERVER_MCP_CONTROL_MODE"] = "attach-only"
    from ._session_context import runtime_state_root
    from ._session_server import windows_owned_server_path_budget
    windows_owned_server_path_budget(runtime_state_root(runtime / "control-private"),
                                     "preflight-project", "preflight-session")
    return runtime, projects


def _retains_children(daemon):
    for key in daemon._session_server_handles.keys() | daemon._session_worker_handles.keys():
        retired = daemon._lan_retired_children.get(key)
        if retired is None:
            return True
        handle, worker, child = retired
        if (daemon._session_server_handles.get(key) is not handle
                or daemon._session_worker_handles.get(key) is not worker
                or type(handle.process.poll()) is not int or type(child.poll()) is not int):
            return True
    return False


def shutdown_if_idle(daemon, request: dict) -> dict:
    """Called only on the authenticated private RPC lane, never by the MCP catalog."""
    if (not os.environ.get(_PROFILE) or request.get("profile") != os.environ[_PROFILE]
            or request.get("pid") != os.getpid()
            or request.get("birth") != daemon._control_start_epoch_ms
            or request.get("code") != LOADED_CODE_IDENTITY):
        return {"success": False, "error": "LAN_DAEMON_MISMATCH"}
    with daemon._dispatch_condition:
        if (daemon._closing or daemon._control_dispatch_inflight or daemon._worker_admission_inflight
                or daemon.running or _retains_children(daemon)
                or daemon._default_backend.cached.get("connected")
                or daemon.store.unresolved_jobs()):
            return {"success": False, "error": "LAN_DAEMON_BUSY"}
        daemon._closing = True
        return {"success": True, "status": "CLOSING"}


def _alive(endpoint):
    observed = process_identity(endpoint["pid"])
    return observed["alive"] and observed["start_epoch_ms"] in (None, endpoint["process_start_epoch_ms"])


def shared_binding(host: str, port: int) -> tuple[Path, int, int]:
    """Resolve an operator-pinned local server. Never read its login file."""
    from ._control_privacy import _file_read, _parse, _within_home, prepare_home
    from ._session_server import _birth_identity, _verified_loopback_listener, listener_rows

    runtime = Path(os.environ["COMSOL_SERVER_MCP_HOME"])
    raw, _ = _within_home(runtime, lambda _: _file_read(runtime / "shared.json"))
    pin = _parse(raw)
    if (host != "127.0.0.1" or set(pin) != {"pid", "birth", "port", "preferences"}
            or any(type(pin[k]) is not int or pin[k] <= 0 for k in ("pid", "birth", "port"))
            or port != pin["port"]):
        raise ValueError("Unapproved shared endpoint")
    prefs = Path(pin["preferences"])
    if (not prefs.is_absolute() or not prefs.is_relative_to(runtime)
            or prefs == runtime or prefs.resolve(strict=True) != prefs):
        raise ValueError("Shared preferences must be a private subdirectory of this runtime")
    prepare_home(prefs, create=False)
    _verified_loopback_listener(pin["pid"], port, listener_rows)
    if _birth_identity(pin["pid"], process_identity)[1] != pin["birth"]:
        raise ValueError("Shared process identity changed")
    return prefs, pin["pid"], pin["birth"]


def control(action: str) -> dict:
    from . import _control_client as client
    if action in ("start", "stdio"):
        os.environ["COMSOL_SERVER_MCP_CONTROL_MODE"] = "auto"
        try:
            endpoint = client.ensure_control()
        finally:
            os.environ["COMSOL_SERVER_MCP_CONTROL_MODE"] = "attach-only"
    else:
        home = client.control_home(create=True)
        endpoint = client._read_endpoint(home)
        if not endpoint or not _alive(endpoint):
            return {"success": True, "status": "STOPPED"}
        endpoint = client.ensure_control()
    response = client._request(endpoint, {"operation": "session_health", "arguments": {}, "execution": {}}, 5)
    client._require_matching_code(response, endpoint)
    data = response["data"]
    if data.get("lan_profile") != os.environ[_PROFILE]:
        raise RuntimeError("LAN_DAEMON_MISMATCH")
    status = {"success": True, "status": "READY", "pid": endpoint["pid"],
              "birth": endpoint["process_start_epoch_ms"], "code": LOADED_CODE_IDENTITY,
              "active_jobs": len(data["active_jobs"])}
    if action != "stop":
        return status
    result = client._request(endpoint, {"operation": _SHUTDOWN, "profile": os.environ[_PROFILE],
                                        "pid": status["pid"], "birth": status["birth"],
                                        "code": status["code"]}, 10)
    if result.get("success") is not True:
        return result
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if not _alive(endpoint):
            return {**status, "status": "STOPPED", "exit_confirmed": True}
        time.sleep(.1)
    return {"success": False, "error": "LAN_DAEMON_EXIT_UNKNOWN"}


def main() -> int:
    from .lan import _ACTIONS
    if sys.platform != "win32" or len(sys.argv) != 3 or sys.argv[2] not in _ACTIONS:
        raise SystemExit("Invalid Windows LAN invocation")
    version, action = sys.argv[1:]
    try:
        _, projects = configure(Path(sys.prefix).parent, version)
        if action == "transfer":
            from ._lan_transfer import transfer_server
            return transfer_server(projects)
        result = control(action)
        if action == "stdio":
            from .mcp_server import main as run
            run()
            return 0
        print(json.dumps({**result, "version": version}))
        return 0 if result["success"] else 1
    except Exception as exc:
        print(f"LAN {action}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
