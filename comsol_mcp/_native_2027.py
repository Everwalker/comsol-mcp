"""Windows owner of a private 2027 Desktop, mphserver and official MCP stdio.

Only the holder of the original process handles may retire the Desktop and
server. A lost frontend never stops them. Every frontend names one generation.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid

from ._code_identity import LOADED_CODE_IDENTITY
from ._platform_process import process_identity_matches, process_identity

ACTORS = ("mac", "codex", "hermes")
ACTIONS = ("start", "status", "stop", "stdio")


def _uuid(value):
    return isinstance(value, str) and bool(re.fullmatch("[a-f0-9]{32}", value))


def _save(home, state):
    path = home / ("state-" + uuid.uuid4().hex)
    with path.open("x", encoding="utf8") as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    path.replace(home / "state.json")


def _state(home):
    try:
        data = json.loads((home / "state.json").read_text(encoding="utf8"))
    except FileNotFoundError:
        return {"status": "STOPPED"}
    if not _uuid(data["instance_id"]) or data["code"] != LOADED_CODE_IDENTITY:
        raise ValueError("native identity mismatch")
    return data


@contextmanager
def _exclusive(path, timeout=0):
    import msvcrt
    end = time.monotonic() + timeout
    with path.open("a+b") as f:
        while True:
            try:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= end:
                    raise RuntimeError("native session busy") from None
                time.sleep(.2)
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def _binary(name):
    binary = Path(os.environ["COMSOL_ROOT"]) / "bin" / "win64" / (name + ".exe")
    if not binary.is_file():
        raise ValueError("missing official launcher")
    return str(binary)


@contextmanager
def _desktop(prefs, temp, port):
    """Keep only our private Desktop's descendants in our own Job Object."""
    import win32api
    import win32event
    import win32job
    import win32process
    args = [_binary("comsolmphclient"), "-prefsdir", str(prefs), "-tmpdir", str(temp),
            "-server", "127.0.0.1", "-port", str(port)]
    job = win32job.CreateJobObject(None, "")
    info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
    proc, thread, pid, _ = win32process.CreateProcess(
        args[0], subprocess.list2cmdline(args), None, None, False,
        4, None, str(temp), win32process.STARTUPINFO())  # CREATE_SUSPENDED
    try:
        try:
            win32job.AssignProcessToJobObject(job, proc)
        except BaseException:
            win32api.TerminateProcess(proc, 1)
            raise
        win32process.ResumeThread(thread)
        yield pid
    finally:
        job.Close()
        try:
            if win32event.WaitForSingleObject(proc, 10000) != 0:
                raise RuntimeError("Desktop exit unconfirmed")
        finally:
            thread.Close()
            proc.Close()


def _owner(home, instance):
    from ._session_server import OwnedServerLauncher
    from ._platform_win_fs import private_mkdir
    state = _state(home)
    if state != {"instance_id": instance, "status": "STARTING", "code": LOADED_CODE_IDENTITY}:
        raise ValueError("unexpected owner generation")
    run = home / instance[:10]
    private_mkdir(run)
    config = SimpleNamespace(runtime_id=instance, session_state_root=run,
                             installation_root=Path(os.environ["COMSOL_ROOT"]))
    launcher = OwnedServerLauncher(ready_timeout_s=120)
    handle = None

    def retain(event, **fields):
        nonlocal handle
        if event == "CHILD_HANDLE":
            handle = fields["handle"]

    try:
        _binary("comsolmcpserver")
        handle = launcher.start(config, "native", instance[:10], owner_handoff=retain)
        identity = launcher.verify(handle)
        port = handle.endpoint.port
        prefs = handle.directories.preferences.resolve(strict=True)
        with _desktop(prefs, run, port) as client:
            state.update(status="READY", server_pid=identity.pid, server_birth=identity.start_epoch_ms,
                         port=port, prefs=str(prefs), desktop_pid=client,
                         desktop_birth=process_identity(client)["start_epoch_ms"],
                         owner_pid=os.getpid(), owner_birth=process_identity(os.getpid())["start_epoch_ms"])
            _save(home, state)
            while not (run / "discard").exists():
                time.sleep(.4)
            launcher.verify(handle)
        receipt = launcher.stop(handle, timeout_s=15)
        if not all(receipt.get(k) for k in ("exit_confirmed", "child_reaped", "listener_absent")):
            raise RuntimeError("server exit unconfirmed")
        _save(home, dict(state, status="STOPPED"))
    except BaseException:
        # Startup failures can leave a child before its birth/listener receipt.
        if handle is not None and state["status"] == "STARTING" and handle.process.poll() is None:
            handle.process.terminate()
            handle.process.wait(timeout=15)
        _save(home, dict(state, status="ERROR"))
        raise


def _validate(state, *, desktop=True):
    from ._session_server import _verified_loopback_listener, listener_rows
    for what in (("owner", "server", "desktop") if desktop else ("owner", "server")):
        if not process_identity_matches(state[what + "_pid"], state[what + "_birth"]):
            raise ValueError("native process changed")
    _verified_loopback_listener(state["server_pid"], state["port"], listener_rows)


def _response(state):
    status = state["status"]
    return {"success": status in ("READY", "STOPPED"), "status": status,
            "instance_id": state.get("instance_id"), "code_identity": LOADED_CODE_IDENTITY,
            **{k: state[k] for k in ("port", "server_pid", "desktop_pid") if k in state}}


def _stop_allowed(state, request):
    return (state["status"] == "READY" and _uuid(request.get("instance_id"))
            and request["instance_id"] == state.get("instance_id") and request.get("discard") is True)


def _manage(home, actor, action, request, original_env):
    from ._control_client import _spawn_detached
    with _exclusive(home / "lifecycle.lock"):
        state = _state(home)
        if action == "stop":
            if not _stop_allowed(state, request):
                raise ValueError("explicit discard with exact generation required")
            with _exclusive(home / "stdio.lock", 10):
                _validate(state, desktop=False)
                (home / state["instance_id"][:10] / "discard").touch(exist_ok=False)
                end = time.monotonic() + 45
                while state["status"] == "READY" and time.monotonic() < end:
                    time.sleep(.35)
                    state = _state(home)
                if state["status"] != "STOPPED":
                    raise RuntimeError("shutdown unconfirmed")
        elif action == "start" and state["status"] == "STOPPED":
            instance = uuid.uuid4().hex
            state = dict(status="STARTING", instance_id=instance, code=LOADED_CODE_IDENTITY)
            _save(home, state)
            try:
                child = _spawn_detached(home, [sys.executable, "-IB", "-X", "utf8", "-m",
                    "comsol_mcp._native_2027", actor, "owner", instance],
                    env=original_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                _save(home, dict(state, status="STOPPED"))
                raise
            end = time.monotonic() + 155
            while state["status"] == "STARTING" and time.monotonic() < end:
                time.sleep(.4)
                state = _state(home)
                if child.poll() is not None:
                    state = _state(home)
                    break
        if state["status"] == "READY":
            _validate(state)
        return _response(state)


def _stdio(home, instance):
    with _exclusive(home / "stdio.lock", 5):
        state = _state(home)
        if state["status"] != "READY" or state["instance_id"] != instance:
            raise ValueError("wrong instance")
        _validate(state)
        run = home / instance[:10]
        prefs = Path(state["prefs"]).resolve(strict=True)
        if not prefs.is_relative_to(run.resolve(strict=True)):
            raise ValueError("untrusted preferences")
        args = [_binary("comsolmcpserver"), "-prefsdir", str(prefs), "-tmpdir", str(run),
                "-host", "127.0.0.1", "-port", str(state["port"])]
        with subprocess.Popen(args, cwd=run, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                for line in sys.stdin.buffer:
                    proc.stdin.write(line)
                    proc.stdin.flush()
            finally:
                proc.stdin.close()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.terminate()


def main():
    from ._lan_host import configure
    from ._control_privacy import prepare_home
    actor, action, *extra = sys.argv[1:]
    if sys.platform != "win32" or actor not in ACTORS or action not in (*ACTIONS, "owner"):
        raise ValueError("invalid native command")
    base = Path(sys.prefix).parent
    original_env = dict(os.environ)  # Child must inspect the original TEMP before selecting its private one.
    configure(base, "2027")
    home = prepare_home(base / ("n" + actor[0]), create=True)
    if action in ("stdio", "owner"):
        if len(extra) != 1 or not _uuid(extra[0]):
            raise ValueError("invalid generation")
        return (_owner if action == "owner" else _stdio)(home, extra[0])
    try:
        request = json.loads(sys.stdin.buffer.readline(2048))
        value = _manage(home, actor, action, request, original_env)
    except Exception as exc:
        value = {"success": False, "status": "ERROR", "error": type(exc).__name__}
    print(json.dumps(value), flush=True)


if __name__ == "__main__":
    main()
