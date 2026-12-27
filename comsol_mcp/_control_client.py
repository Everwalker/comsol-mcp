"""Authenticated local transport to the persistent control service.

The MCP stdio process can disappear without owning the lifetime of a solve.
No transport error triggers a second submission or terminates an engine.
"""
from __future__ import annotations

from ._code_identity import LOADED_CODE_IDENTITY

import json
import os
import re
import stat
from pathlib import Path
import subprocess
import sys
import time
from contextlib import closing, suppress
from urllib.error import HTTPError
from urllib.request import Request, ProxyHandler, HTTPRedirectHandler, build_opener
from uuid import uuid4

from ._platform_process import process_identity
from ._platform_win_fs import private_mkdir
from ._control_privacy import ControlPrivacyError


class ControlStartupError(RuntimeError):
    """The private control daemon could not be started safely."""

    def __init__(self, message: str, *, action: str | None = None) -> None:
        super().__init__(message)
        self.action = action


class ControlCodeIdentityError(ControlStartupError):
    """An authenticated daemon cannot be proved to use this client's code."""

    attach_only = False


def _valid_owner(pid, start_epoch_ms) -> bool:
    # Match the SCM endpoint contract, including its JSON-safe epoch bound.
    return (
        isinstance(pid, int) and not isinstance(pid, bool) and 0 < pid <= 0xFFFFFFFF
        and isinstance(start_epoch_ms, int) and not isinstance(start_epoch_ms, bool)
        and 0 < start_epoch_ms <= 0x1FFFFFFFFFFFFF
    )


def _require_matching_code(result: dict, endpoint: dict) -> None:
    data = result.get("data")
    data = data if isinstance(data, dict) else {}
    observed = data.get("code_identity")
    reported_pid = data.get("control_pid")
    reported_birth = data.get("control_start_epoch_ms")
    endpoint_pid = endpoint.get("pid")
    endpoint_birth = endpoint.get("process_start_epoch_ms")
    owner_matches = (
        _valid_owner(endpoint_pid, endpoint_birth)
        and _valid_owner(reported_pid, reported_birth)
        and reported_pid == endpoint_pid and reported_birth == endpoint_birth
    )
    valid_identity = isinstance(observed, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", observed) is not None
    if valid_identity and observed == LOADED_CODE_IDENTITY and owner_matches:
        return
    observed = observed if valid_identity else "missing-or-invalid"
    pid = endpoint.get("pid") if type(endpoint.get("pid")) is int else "unknown"
    birth = endpoint.get("process_start_epoch_ms") if type(endpoint.get("process_start_epoch_ms")) is int else "unknown"
    jobs = data.get("active_jobs")
    activity = "reported-active" if isinstance(jobs, list) and jobs else "not-proven-idle"
    raise ControlCodeIdentityError(
        f"Control code or owner identity mismatch (client={LOADED_CODE_IDENTITY}, daemon={observed}, "
        f"owner_pid={pid}, owner_start_epoch_ms={birth}, jobs={activity}); "
        "no further replacement or automatic shutdown attempted. Reconcile the existing owner."
    )


class ScmAttachError(ControlStartupError):
    """Explicit existing-service preflight failed; startup was never attempted."""

    def __init__(self):
        super().__init__("Explicit SCM attach-only preflight failed; requested operation was not submitted.")


class LocalAttachOnlyError(ControlStartupError):
    """Local attach-only selection failed before operation submission."""

    def __init__(self, message: str | None = None, *, action: str | None = None) -> None:
        super().__init__(
            message or "Local attach-only control preflight failed; requested operation was not submitted.",
            action=action,
        )


class ControlModeSelectionError(LocalAttachOnlyError):
    """COMSOL_SERVER_MCP_CONTROL_MODE held a value outside the accepted set.

    The rejected value is never echoed: it can be a mistyped path or a secret.
    Only the variable name and the accepted values are reported.
    """

    def __init__(self) -> None:
        super().__init__(
            "COMSOL_SERVER_MCP_CONTROL_MODE is set to a value outside the accepted set; the requested "
            "operation was not submitted. Accepted values are exactly auto and attach-only "
            "(case-sensitive); any other value, including an empty string, is refused before dispatch, "
            "and an unset variable keeps the default auto behaviour. The rejected value is not "
            "reported here.",
            action=(
                "Unset COMSOL_SERVER_MCP_CONTROL_MODE, or set it to auto or attach-only exactly, in the "
                "environment of the MCP transport process. No control directory was created and no "
                "control process was started by this request."
            ),
        )


# Windows MCP stdio hosts are placed in an SDK-created Job Object whose close
# policy terminates descendants.  A control daemon started from that host must
# request all three creation flags together or it is still owned by the Job.
# Keep the numeric fallbacks importable on non-Windows hosts so the policy is
# unit-testable without pretending that this process is Windows.
_WINDOWS_CREATE_BREAKAWAY_FROM_JOB = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
_WINDOWS_DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
_WINDOWS_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)


def _is_windows() -> bool:
    return os.name == "nt"


def control_home(*, create: bool = True) -> Path:
    from comsol_mcp._server import COMSOL_SERVER_MCP_HOME
    if _is_windows():
        from ._control_privacy import prepare_home
        return prepare_home(COMSOL_SERVER_MCP_HOME / "control-private", create=create)
    if not create:
        # Inspect the configured lexical root before resolving it. Never create,
        # chmod, or repair an existing directory in attach-only mode.
        if COMSOL_SERVER_MCP_HOME.is_symlink():
            raise RuntimeError("Configured control root must not be a symlink")
        home = COMSOL_SERVER_MCP_HOME.resolve() / "control-private"
        observed = home.lstat()
        if not stat.S_ISDIR(observed.st_mode) or stat.S_ISLNK(observed.st_mode):
            raise RuntimeError("Control directory must be a real directory")
        if hasattr(os, "getuid") and observed.st_uid != os.getuid():
            raise RuntimeError("Control directory is owned by another user")
        if stat.S_IMODE(observed.st_mode) & 0o077:
            raise RuntimeError("Control directory is not private")
        return home
    home = COMSOL_SERVER_MCP_HOME.resolve() / "control-private"
    private_mkdir(home, parents=True, exist_ok=True)
    if home.is_symlink():
        raise RuntimeError("Control directory must not be a symlink")
    if hasattr(os, "getuid") and home.stat().st_uid != os.getuid():
        raise RuntimeError("Control directory is owned by another user")
    os.chmod(home, 0o700)
    return home


def _request(endpoint: dict, payload: dict, timeout: float) -> dict:
    from ._control_privacy import request_if_current
    return request_if_current(endpoint, lambda current: _submit_request(current, payload, timeout))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urlopen(request, timeout):
    # Discovery is strictly loopback: neither environment proxies nor a
    # redirect may carry the bearer token or request body to another host.
    return build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=timeout)


def _submit_request(endpoint: dict, payload: dict, timeout: float) -> dict:
    port = endpoint.get("port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise RuntimeError("Invalid control endpoint")
    # Never accept a hostname supplied by a writable discovery file.
    request = Request(
        f"http://127.0.0.1:{port}/rpc",
        data=json.dumps(payload, allow_nan=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + endpoint["token"]},
        method="POST",
    )
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)


def _read_endpoint(home: Path) -> dict | None:
    if _is_windows():
        from ._control_privacy import read_endpoint
        return read_endpoint(home)
    path = home / "control.json"
    if not path.exists():
        return None
    if path.is_symlink():
        raise RuntimeError("Control endpoint must not be a symlink")
    data = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(data, dict)
            or set(data) != {"port", "token", "pid", "process_start_epoch_ms"}
            or not isinstance(data["port"], int) or isinstance(data["port"], bool)
            or not 1 <= data["port"] <= 65535
            or not isinstance(data["token"], str) or not data["token"]
            or not _valid_owner(data["pid"], data["process_start_epoch_ms"])):
        raise RuntimeError("Invalid control endpoint")
    return data


def _alive(pid: int, expected_start_epoch_ms: int | None = None) -> bool:
    """Conservatively test a private daemon without signalling Windows PIDs."""
    identity = process_identity(pid)
    observed_start = identity["start_epoch_ms"]
    if isinstance(expected_start_epoch_ms, int) and isinstance(observed_start, int) and observed_start != expected_start_epoch_ms:
        return False
    return identity["alive"]


class _DaemonLogPipe:
    """Start the reader only when Popen takes ownership of the output stream."""

    def __init__(self, home, log):
        self.home = home
        self.log = log
        self.reader = None

    def fileno(self):
        if self.reader is None:
            # Only the reader inherits the verified log descriptor. The daemon
            # holds a pipe which remains usable after the MCP client exits.
            self.reader = _spawn_detached(
                self.home, [sys.executable, "-B", "-m", "comsol_mcp._control_privacy", str(self.home)],
                stdin=subprocess.PIPE, stdout=self.log, stderr=subprocess.DEVNULL)
        return self.reader.stdin.fileno()

    def close(self):
        if self.reader is not None:
            # Drop the client's copy even on a failed daemon constructor.
            self.reader.stdin.close()


def _spawn_control_daemon(home: Path, stream):
    """Start exactly one detached control daemon with platform-safe ownership.

    On Windows this call is deliberately fail-closed.  Retrying without
    ``CREATE_BREAKAWAY_FROM_JOB`` would recreate the SDK Job Object failure
    that kills the daemon when the MCP stdio transport closes.
    """
    command = [sys.executable, "-m", "comsol_mcp._control_daemon", "--home", os.fspath(home)]
    with closing(_DaemonLogPipe(home, stream)) as pipe:
        return _spawn_detached(home, command, stdin=subprocess.DEVNULL,
                               stdout=pipe, stderr=subprocess.STDOUT)


def _spawn_detached(home, command, **kwargs):
    """The log reader must also outlive the originating MCP transport."""
    kwargs["cwd"] = str(Path(__file__).resolve().parents[1])
    if _is_windows():
        flags = (
            _WINDOWS_CREATE_BREAKAWAY_FROM_JOB
            | _WINDOWS_DETACHED_PROCESS
            | _WINDOWS_CREATE_NEW_PROCESS_GROUP
        )
        try:
            return subprocess.Popen(command, creationflags=flags, **kwargs)
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            detail = f"{type(exc).__name__}: {exc}"
            if winerror is not None:
                detail += f" (WinError {winerror})"
            command_line = subprocess.list2cmdline(
                [sys.executable, "-m", "comsol_mcp._control_daemon", "--home", str(home)])
            action = (
                "Start the existing control daemon from a user-controlled process outside the MCP SDK Job, "
                f"using: {command_line}"
            )
            raise ControlStartupError(
                "Windows could not safely start the control daemon with the required "
                "CREATE_BREAKAWAY_FROM_JOB, DETACHED_PROCESS, and CREATE_NEW_PROCESS_GROUP flags "
                f"({detail}); automatic control-daemon startup is disabled inside this MCP transport. "
                "The OS may have denied breakaway from the current Job. " + action,
                action=action,
            ) from exc
    kwargs["start_new_session"] = True
    return subprocess.Popen(command, **kwargs)


def ensure_control() -> dict:
    try:
        return _ensure_control()
    except ControlPrivacyError:
        raise ControlStartupError("Private control preflight failed; requested operation was not submitted.") from None


def _ensure_control() -> dict:
    # Select before control_home: even a blank/malformed locator is attach-only.
    locator = os.environ.get("COMSOL_SERVER_MCP_SCM_ENDPOINT_CONFIG")
    if locator is not None:
        try:
            from ._windows_scm_endpoint import verify_endpoint
            endpoint = verify_endpoint(locator)
            result = _request(endpoint, {"operation": "session_health", "arguments": {}, "execution": {}}, 1.0)
            if not isinstance(result, dict) or result.get("success") is not True:
                raise ScmAttachError()
            _require_matching_code(result, endpoint)
            return endpoint
        except ControlCodeIdentityError as exc:
            exc.attach_only = True
            raise
        except Exception:
            # Native/private causes stay with their original reader. Neither
            # endpoint bytes nor transport exception text enter public errors.
            raise ScmAttachError() from None
    mode = os.environ.get("COMSOL_SERVER_MCP_CONTROL_MODE")
    if mode not in (None, "auto", "attach-only"):
        raise ControlModeSelectionError()
    if mode == "attach-only":
        try:
            home = control_home(create=False)
            endpoint = _read_endpoint(home)
            if not isinstance(endpoint, dict):
                raise LocalAttachOnlyError()
            result = _request(endpoint, {"operation": "session_health", "arguments": {}, "execution": {}}, 1.0)
            if not isinstance(result, dict) or result.get("success") is not True:
                raise LocalAttachOnlyError()
            _require_matching_code(result, endpoint)
            return endpoint
        except ControlCodeIdentityError as exc:
            exc.attach_only = True
            raise
        except Exception:
            # Never expose endpoint/token/path or the transport exception.
            raise LocalAttachOnlyError() from None
    home = control_home()
    endpoint = _read_endpoint(home)
    if endpoint:
        try:
            result = _request(endpoint, {"operation": "session_health", "arguments": {}, "execution": {}}, 1.0)
            if isinstance(result, dict) and result.get("success") is True:
                _require_matching_code(result, endpoint)
                return endpoint
        except ControlPrivacyError:
            raise
        except ControlCodeIdentityError:
            raise
        except Exception:
            pass
        # A deterministic success:false answer and a transport exception share
        # one liveness gate.  While the published pid/birth still name a live
        # process, no replacement may start.  Process liveness is not proof of
        # which code that process loaded; this gate only prevents racing the
        # existing holder of the singleton lock.
        if _alive(endpoint.get("pid"), endpoint.get("process_start_epoch_ms")):
            raise RuntimeError("Existing control process is unresponsive; no replacement started")
    # The daemon acquires the singleton lock before publishing its endpoint.
    # Concurrent transport processes may launch contenders; only one may run.
    from ._control_privacy import with_log
    def launch():
        return with_log(home, lambda stream: _spawn_control_daemon(home, stream))
    if _is_windows() and os.environ.get("COMSOL_LAN_PROFILE"):
        from ._lan_host import launch_and_wait
        launch_and_wait(launch)
    else:
        launch()
    deadline = time.monotonic() + 15.0  # Control startup only, never an engine deadline.
    while time.monotonic() < deadline:
        endpoint = _read_endpoint(home)
        if endpoint:
            try:
                result = _request(endpoint, {"operation": "session_health", "arguments": {}, "execution": {}}, 0.5)
                if isinstance(result, dict) and result.get("success") is True:
                    _require_matching_code(result, endpoint)
                    return endpoint
            except ControlPrivacyError:
                raise
            except ControlCodeIdentityError:
                raise
            except Exception:
                pass
        time.sleep(0.05)
    if _is_windows():
        command = [sys.executable, "-m", "comsol_mcp._control_daemon", "--home", str(home)]
        action = (
            "Start the existing control daemon from a user-controlled process outside the MCP SDK Job, "
            f"using: {subprocess.list2cmdline(command)}"
        )
        raise ControlStartupError(
            "Control daemon did not become ready after a required Windows detached startup; "
            "inspect the private control log before retrying. " + action,
            action=action,
        )
    raise ControlStartupError(
        "Control daemon did not become ready; inspect the private control log before retrying. "
        "On Windows, start it from a user-controlled process outside the MCP SDK Job."
    )


def _not_submitted(exc, execution):
    error = {
        "code": "CONTROL_REQUEST_NOT_SUBMITTED",
        "type": type(exc).__name__,
        "message": (
            str(exc)
            if isinstance(exc, ControlStartupError)
            else "Control preflight failed; the requested operation was not submitted."
        ),
        "safe_retry": False,
    }
    if isinstance(exc, ControlStartupError) and exc.action:
        error["action"] = exc.action
    return {
        "success": False,
        "error": error,
        "execution": {"request_id": execution["request_id"], "idempotency_key": execution["idempotency_key"]},
        "data": {
            "status": "NOT_SUBMITTED",
            "operation_dispatched": False,
            "execution_state_unknown": False,
            "dispatch_stage": "pre_dispatch",
            # ensure_control may have started a daemon before discovering
            # that it is not ready. This describes the requested operation
            # only and makes no claim about control-daemon startup effects.
            "control_startup_outcome": "NOT_ATTEMPTED" if (
                isinstance(exc, (ScmAttachError, LocalAttachOnlyError))
                or isinstance(exc, ControlCodeIdentityError) and exc.attach_only
            ) else "UNRESOLVED",
        },
    }


def dispatch(operation: str, arguments: dict, execution: dict) -> dict:
    execution = dict(execution)
    nested = operation in ("registry_call", "operation_call") and isinstance(arguments, dict)
    name = arguments.get("operation_id") if nested else operation
    body = arguments.get("arguments") if nested else arguments
    if isinstance(name, str) and isinstance(body, dict):
        fields = ()
        if name.startswith("desktop."):
            fields = ("request_id", "idempotency_key")
        elif name in {"project.create", "project.contract_set", "project.policy_set"}:
            fields = ("idempotency_key",)
        for field in fields:
            value = body.get(field)
            if isinstance(value, str) and value:
                execution.setdefault(field, value)
    execution.setdefault("request_id", str(uuid4()))
    execution.setdefault("idempotency_key", str(uuid4()))
    rpc_timeout = execution.get("rpc_timeout_s", 30.0)
    if isinstance(rpc_timeout, bool) or not isinstance(rpc_timeout, (int, float)) or not 0 <= rpc_timeout <= 300:
        return {"success": False, "error": {"code": "INVALID_REQUEST", "message": "rpc_timeout_s must be between 0 and 300"}, "data": {}}

    # Bound the read on the daemon, leaving the transport grace period intact.
    # A caller can continue waiting on the same job after wait_expired.
    if name in ("job.wait", "job_wait") and isinstance(body, dict):
        wait = body.get("timeout_s", 30.0)
        finite_wait = type(wait) in (int, float) and 0 <= wait < float("inf")
        if finite_wait and "rpc_timeout_s" not in execution:
            rpc_timeout = max(rpc_timeout, min(300.0, wait))
        if (finite_wait and wait > rpc_timeout) or (wait is None and not nested and name == "job_wait"):
            adjusted = {**body, "timeout_s": rpc_timeout}
            arguments = {**arguments, "arguments": adjusted} if nested else adjusted

    try:
        endpoint = ensure_control()
    except Exception as exc:
        return _not_submitted(exc, execution)

    try:
        return _request(endpoint, {"operation": operation, "arguments": arguments, "execution": execution}, rpc_timeout + 5.0)
    except ControlPrivacyError as exc:
        # This verifier failed before constructing/submitting the HTTP request.
        return _not_submitted(exc, execution)
    except Exception as exc:
        if isinstance(exc, HTTPError):
            # No consumer reads an unsuccessful response. Release its stream
            # without allowing a close failure to obscure the unknown outcome.
            with suppress(OSError):
                exc.close()
        return {
            "success": False,
            "error": {"code": "EXECUTION_STATE_UNKNOWN", "type": type(exc).__name__,
                      "message": "Control response unavailable; query or resubmit with the same idempotency key to reconcile.",
                      "safe_retry": False},
            "execution": {"request_id": execution["request_id"], "idempotency_key": execution["idempotency_key"]},
            "data": {"status": "UNKNOWN"},
        }
