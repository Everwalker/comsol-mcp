"""Mac-side SSH transport. The client has no COMSOL or Java dependency."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path, PureWindowsPath

RELEASES = {"63": "6.3", "64": "6.4", "2027": "2027.0"}
_ACTIONS = ("stdio", "start", "status", "stop", "transfer")


def ssh_command(host: str, root: str, version: str, action: str) -> list[str]:
    """Only fixed verbs and simple Windows paths cross the remote command shell."""
    if not re.fullmatch(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9_.-]*", host):
        raise ValueError("Use an SSH alias or user@hostname")
    if not re.fullmatch(r"[A-Za-z]:[\\/][A-Za-z0-9_-]+(?:[\\/][A-Za-z0-9_-]+)*", root):
        raise ValueError("Use an absolute deployment directory with simple path components")
    if version not in RELEASES or action not in _ACTIONS:
        raise ValueError("Unexpected target or action")
    exe = PureWindowsPath(root) / "venv" / "Scripts" / "python.exe"
    return ["ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
            "-oUpdateHostKeys=no", "-oForwardAgent=no", "-oClearAllForwardings=yes",
            "-oControlMaster=no", "-oControlPath=none", "-oConnectTimeout=10",
            "-oServerAliveInterval=20", "-oServerAliveCountMax=3", "--", host,
            f"{exe.as_posix()} -I -B -X utf8 -m comsol_mcp._lan_host {version} {action}"]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--root", required=True, help=r"Windows installation, e.g. C:\Apps\cm21")
    parser.add_argument("--version", choices=RELEASES, required=True)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("stdio", "start", "status", "stop"):
        sub.add_parser(name, help="Open MCP stdio" if name == "stdio" else f"Control daemon: {name}")
    for name in ("put", "get"):
        transfer = sub.add_parser(name)
        transfer.add_argument("local", type=Path)
        transfer.add_argument("remote", help="Relative path including project workspace")
    args = parser.parse_args(argv)
    try:
        if args.action in ("put", "get"):
            from ._lan_transfer import transfer_client
            cmd = ssh_command(args.host, args.root, args.version, "transfer")
            print(json.dumps(transfer_client(cmd, args.action, args.local, args.remote)))
            return 0
        cmd = ssh_command(args.host, args.root, args.version, args.action)
        if args.action == "stdio" and sys.platform != "win32":
            # No local wrapper process or intermediate stdin buffer survives disconnect.
            import os
            os.execvp(cmd[0], cmd)
        return subprocess.run(cmd, check=False).returncode
    except (EOFError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"LAN {args.action} failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
