"""Fixed node commands and the macOS 6.4 LAN entry point."""
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import sys

from . import lan

_ACTIONS = ("stdio", "status", "start", "stop", "transfer")
_FORCED = {f"comsol-node-v040 mac64 {action}": action for action in _ACTIONS}
_WINDOWS = {"win64": "64", "win2027": "2027"}


def command(target: str, action: str, host: str, win_root: str,
            platform: str = sys.platform) -> list[str]:
    if platform not in ("darwin", "win32") or action not in _ACTIONS:
        raise ValueError("Unsupported platform or action")
    if target == "mac64":
        if platform == "darwin":
            return [sys.executable, "-I", "-B", "-m", "comsol_mcp._unified_nodes", action]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", host):
            raise ValueError("Expected a Mac SSH alias")
        return ["C:/Windows/System32/OpenSSH/ssh.exe", "-T", "-oBatchMode=yes",
                "-oStrictHostKeyChecking=yes", "-oUpdateHostKeys=no", "-oForwardAgent=no",
                "-oClearAllForwardings=yes", "-oControlMaster=no", "-oControlPath=none",
                "-oConnectTimeout=10", "-oServerAliveInterval=20", "-oServerAliveCountMax=3",
                "--", host, f"comsol-node-v040 mac64 {action}"]
    if target not in _WINDOWS:
        raise ValueError("Unsupported target")
    version = _WINDOWS[target]
    if platform == "darwin":
        return lan.ssh_command(host, win_root, version, action)
    if not re.fullmatch(r"[A-Za-z]:[\\/][A-Za-z0-9_-]+(?:[\\/][A-Za-z0-9_-]+)*", win_root):
        raise ValueError("Expected an absolute Windows deployment directory")
    exe = PureWindowsPath(win_root) / "venv/Scripts/python.exe"
    return [str(exe), "-I", "-B", "-X", "utf8", "-m", "comsol_mcp._lan_host", version, action]


def _configure() -> Path:
    from ._runtime_installation import _readme_release

    settings = {}
    for key in ("COMSOL_ROOT", "COMSOL_JAVA_HOME", "COMSOL_PROJECT_ROOT", "COMSOL_SERVER_MCP_HOME"):
        path = Path(os.environ.get(key, ""))
        if not path.is_absolute() or not path.is_dir():
            raise ValueError(f"Expected an absolute directory for {key}")
        settings[key] = str(path.resolve(strict=True))
    projects = Path(settings["COMSOL_PROJECT_ROOT"])
    runtime = Path(settings["COMSOL_SERVER_MCP_HOME"])
    if runtime.is_relative_to(projects) or projects.is_relative_to(runtime):
        raise ValueError("Project and private runtime directories must be separate")
    release = _readme_release(Path(settings["COMSOL_ROOT"]))
    if not release["build"] or release["version"].split(".")[:2] != ["6", "4"]:
        raise ValueError("Expected COMSOL 6.4 build in readme.txt")
    for name in ("java", "javac"):
        binary = Path(settings["COMSOL_JAVA_HOME"]) / "bin" / name
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError(f"Missing JDK executable: {name}")
    for key in list(os.environ):
        if key.startswith(("COMSOL_MCP_", "COMSOL_SERVER_", "COMSOL_LAN_")):
            del os.environ[key]
    profile = json.dumps(["mac64", settings, release["full_release"]], sort_keys=True)
    os.environ.update(settings, COMSOL_MCP_HOST_CONTROL="1", COMSOL_LAN_TARGET="mac64",
                      COMSOL_SERVER_MCP_CONTROL_MODE="attach-only",
                      COMSOL_LAN_PROFILE=hashlib.sha256(profile.encode()).hexdigest())
    return projects


def main() -> int:
    if sys.platform != "darwin" or len(sys.argv) != 2:
        raise SystemExit("Invalid Mac LAN invocation")
    action = sys.argv[1]
    if action == "forced":
        action = _FORCED.get(os.environ.pop("SSH_ORIGINAL_COMMAND", ""))
    if action not in _ACTIONS:
        raise SystemExit("Invalid Mac LAN action")
    try:
        projects = _configure()
        if action == "transfer":
            from ._lan_transfer import transfer_server
            return transfer_server(projects)
        from ._lan_host import control
        result = control(action)
        if action == "stdio":
            if not result["success"]:
                return 1
            from .mcp_server import main as run
            run()
            return 0
        print(json.dumps({**result, "version": "64"}))
        return 0 if result["success"] else 1
    except Exception as exc:
        print(f"LAN {action}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
