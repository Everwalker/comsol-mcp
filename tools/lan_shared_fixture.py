"""Windows two-host acceptance only. Run in the installed venv with -I -B."""
import json
import os
from pathlib import Path
import queue
import secrets
import sys
import threading
from types import SimpleNamespace

from comsol_mcp import _lan_host as host
from comsol_mcp import _session_server as server
from comsol_mcp._platform_win_fs import private_mkdir


def emit(status, **data):
    print(json.dumps(dict(status=status, **data)), flush=True)


def commands():
    inbox = queue.Queue(maxsize=1)

    def read():
        try:
            while line := sys.stdin.readline(32):
                inbox.put(line.strip())
        finally:
            inbox.put("stop")

    threading.Thread(target=read, daemon=True).start()
    while True:
        yield inbox.get(timeout=1800)


def retire(launcher, handle):
    try:
        return launcher.stop(handle, timeout_s=10)
    except server.OwnedServerError:
        # Startup may fail before birth or listener proof. Only the original
        # Windows Popen HANDLE can be used here. Never reopen a recorded PID.
        child = handle.process
        if child.poll() is None:
            child.terminate()
        child.wait(timeout=10)
        launcher._close_log(handle)
        raise


def run(runtime, launcher, lines):
    target = runtime / "shared.json"
    if os.path.lexists(target):
        raise FileExistsError
    state = runtime / ("f" + secrets.token_hex(5))
    private_mkdir(state)
    config = SimpleNamespace(runtime_id=state.name, session_state_root=state,
                             installation_root=Path(os.environ["COMSOL_ROOT"]))
    handle = published = None

    def retain(event, **fields):
        nonlocal handle
        if event == "CHILD_HANDLE":
            handle = fields["handle"]

    try:
        handle = launcher.start(config, "fixture", state.name, owner_handoff=retain)
        identity = launcher.verify(handle)
        info = dict(pid=identity.pid, birth=identity.start_epoch_ms, port=handle.endpoint.port)
        prefs = handle.directories.preferences.resolve(strict=True)
        temporary = state / "pin.tmp"
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(dict(**info, preferences=str(prefs)), stream)
        original = temporary.stat()
        temporary.rename(target)  # Windows rename refuses an existing destination.
        published = original

        def check():
            launcher.verify(handle)
            if (not os.path.samestat(published, target.lstat())
                    or host.shared_binding("127.0.0.1", info["port"]) != (
                        prefs, info["pid"], info["birth"])):
                raise RuntimeError("Shared binding changed")

        check()
        emit("READY", **info)
        for line in lines:
            if line == "stop":
                break
            if line != "check":
                raise ValueError("Unexpected command")
            check()
            emit("CHECKED", **info)
    finally:
        try:
            if published is not None:
                if not os.path.samestat(published, target.lstat()):
                    raise RuntimeError("Shared pin replaced")
                target.unlink()
        finally:
            try:
                if handle is not None:
                    evidence = retire(launcher, handle)
            finally:
                if handle is None or handle.process.poll() is not None:
                    server._remove_private_tree(state)
                    if os.path.lexists(state):
                        raise RuntimeError("Private cleanup incomplete")
    evidence.update(info)
    emit("STOPPED", **evidence, private_removed=True, pin_removed=True)


def main():
    try:
        if sys.platform != "win32" or len(sys.argv) != 2 or sys.argv[1] not in host.RELEASES:
            raise ValueError("Expected Windows and 63, 64 or 2027")
        runtime, _ = host.configure(Path(sys.prefix).parent, sys.argv[1])
        run(runtime, server.OwnedServerLauncher(ready_timeout_s=120), commands())
    except Exception as exc:
        emit("ERROR", error=type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
