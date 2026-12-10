from __future__ import annotations

import json
import ntpath
import subprocess
from types import SimpleNamespace

from comsol_mcp import _control_daemon, _desktop_uia, _g2_isolation, _platform_process, _security_os, _session_server
from comsol_mcp._windows_system import windows_system_executable, windows_system_root


SID = "S-1-5-21-123456789-123456789-123456789-1001"


def _system_path(root: str, *parts: str) -> str:
    return ntpath.join(root, "System32", *parts)


def test_windows_system_root_uses_systemroot_then_windir_fallback(monkeypatch):
    monkeypatch.setenv("SystemRoot", r"D:\Windows")
    monkeypatch.setenv("WINDIR", r"E:\Windows")
    assert windows_system_root() == r"D:\Windows"

    monkeypatch.setenv("SystemRoot", "")
    assert windows_system_executable("whoami.exe") == r"E:\Windows\System32\whoami.exe"

    monkeypatch.delenv("WINDIR")
    assert windows_system_root() == r"C:\Windows"


def test_taskkill_uses_system32_when_path_is_empty(monkeypatch):
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("SystemRoot", r"D:\Windows")
    calls = []

    def fake_run(command, **kwargs):
        calls.append((list(command), kwargs))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(_platform_process, "_windows_process_identity",
                        lambda _pid: {"alive": False, "start_epoch_ms": None})

    assert _platform_process.terminate_process_tree(1234, platform_name="nt") is True
    assert calls[0][0] == [
        r"D:\Windows\System32\taskkill.exe", "/PID", "1234", "/T", "/F",
    ]


def test_dacl_commands_use_system32_when_path_is_empty(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("SystemRoot", raising=False)
    monkeypatch.setenv("WINDIR", r"R:\Windows")
    monkeypatch.setattr(_security_os.sys, "platform", "win32")
    calls = []
    directory = tmp_path / "private"

    def fake_run(command, **kwargs):
        command = list(command)
        calls.append(command)
        if command[0].endswith("whoami.exe"):
            return SimpleNamespace(returncode=0, stdout=f'"DOMAIN\\alice","{SID}"\n', stderr="")
        if "/grant:r" in command:
            return SimpleNamespace(returncode=0, stdout="processed", stderr="")
        return SimpleNamespace(
            returncode=0,
            stdout=(f"{directory} {SID}:(OI)(CI)(F)\n"
                    "             NT AUTHORITY\\SYSTEM:(I)(OI)(CI)(F)\n"),
            stderr="",
        )

    monkeypatch.setattr(_security_os.subprocess, "run", fake_run)
    _security_os.set_private_directory_permissions(directory)

    assert [command[0] for command in calls] == [
        _system_path(r"R:\Windows", "whoami.exe"),
        _system_path(r"R:\Windows", "icacls.exe"),
        _system_path(r"R:\Windows", "icacls.exe"),
    ]


def test_g2_powershell_and_netstat_use_system32_when_path_is_empty(monkeypatch):
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("SystemRoot", raising=False)
    monkeypatch.setenv("WINDIR", r"R:\Windows")
    monkeypatch.setattr(_g2_isolation, "_require_isolation_adapter", lambda: None)
    monkeypatch.setattr(_platform_process, "process_identity",
                        lambda _pid, **_kwargs: {"alive": True, "start_epoch_ms": 42})
    calls = []

    def fake_run(command, **kwargs):
        command = list(command)
        calls.append(command)
        if command[0].endswith("powershell.exe"):
            return subprocess.CompletedProcess(
                command, 0,
                stdout=json.dumps({"CommandLine": "comsol mphserver", "CreationDate": "birth"}),
                stderr="",
            )
        return subprocess.CompletedProcess(
            command, 0,
            stdout=("Active Connections\nProto Local Address Foreign Address State PID\n"
                    "TCP 127.0.0.1:56389 0.0.0.0:0 LISTENING 12345\n"),
            stderr="",
        )

    monkeypatch.setattr(_g2_isolation.subprocess, "run", fake_run)
    snapshot = _g2_isolation._windows_process_snapshot(12345)
    rows = _g2_isolation._windows_socket_rows(56389)

    assert snapshot is not None and snapshot["command"] == "comsol mphserver"
    assert rows[0]["pid"] == 12345 and rows[0]["state"] == "LISTEN"
    assert calls[0][0] == _system_path(r"R:\Windows", "WindowsPowerShell", "v1.0", "powershell.exe")
    assert calls[1][0] == _system_path(r"R:\Windows", "netstat.exe")


def test_windows_listener_powershell_uses_system32_when_path_is_empty(monkeypatch):
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("SystemRoot", r"D:\Windows")
    calls = []

    def fake_run(command, **kwargs):
        calls.append(list(command))
        return subprocess.CompletedProcess(command, 0, stdout="[]", stderr="")

    monkeypatch.setattr(_session_server, "subprocess", SimpleNamespace(run=fake_run))
    assert _session_server._windows_listener_rows(11961) == []
    assert calls[0][0] == _system_path(r"D:\Windows", "WindowsPowerShell", "v1.0", "powershell.exe")


def test_desktop_uia_powershell_uses_system32_when_path_is_empty(monkeypatch):
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("SystemRoot", r"D:\Windows")
    monkeypatch.setattr(_desktop_uia.sys, "platform", "win32")
    calls = []

    def fake_run(command, **kwargs):
        calls.append(list(command))
        return SimpleNamespace(returncode=0, stdout=b"{}", stderr=b"")

    monkeypatch.setattr(_desktop_uia.subprocess, "run", fake_run)
    assert _desktop_uia._run_powershell({}) == {}
    assert calls[0][0] == _system_path(r"D:\Windows", "WindowsPowerShell", "v1.0", "powershell.exe")


def test_control_daemon_powershell_uses_system32_when_path_is_empty(monkeypatch):
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("SystemRoot", raising=False)
    monkeypatch.setenv("WINDIR", r"R:\Windows")
    monkeypatch.setattr(_control_daemon.sys, "platform", "win32")
    roots = ("C:\\task", "C:\\comsol", "C:\\jdk")
    monkeypatch.setattr(_control_daemon.ControlDaemon, "_session_start_probe_roots",
                        lambda _self, *_args: roots)
    result = {
        "probe_status": "COMPLETE",
        "process_inventory": {
            "status": "COMPLETE", "candidate_count": 0,
            "unresolved_candidate_count": 0, "task_owned_match_count": 0,
            "canonical_engine_match_count": 0,
        },
        "listener_inventory": {
            "status": "COMPLETE", "rows_scanned": 0,
            "owner_query_unresolved_count": 0, "task_owned_match_count": 0,
            "canonical_engine_match_count": 0,
        },
    }
    calls = []

    def fake_run(command, **_kwargs):
        calls.append(list(command))
        return SimpleNamespace(returncode=0, stdout=json.dumps(result))

    monkeypatch.setattr(_control_daemon.subprocess, "run", fake_run)
    daemon = object.__new__(_control_daemon.ControlDaemon)
    observed = daemon._observe_session_start_quiescence("runtime", "project", "session")

    assert observed["process_inventory"]["status"] == "COMPLETE"
    assert calls[0][0] == _system_path(r"R:\Windows", "WindowsPowerShell", "v1.0", "powershell.exe")
