import os
import sys
from types import SimpleNamespace

import pytest

from comsol_mcp import _lan_host, _lan_transfer, _unified_nodes as nodes, lan


@pytest.mark.parametrize("action", ["stdio", "status", "start", "stop", "transfer"])
def test_commands(action):
    assert nodes.command("mac64", action, "", "", "darwin") == [
        sys.executable, "-I", "-B", "-m", "comsol_mcp._unified_nodes", action]
    for version in ("64", "2027"):
        target = "win" + version
        assert nodes.command(target, action, "win", "D:/lan", "darwin") == lan.ssh_command(
            "win", "D:/lan", version, action)
        assert nodes.command(target, action, "", "D:/lan", "win32") == [
            r"D:\lan\venv\Scripts\python.exe", "-I", "-B", "-X", "utf8", "-m",
            "comsol_mcp._lan_host", version, action]


@pytest.mark.parametrize("args", [
    ("win63", "start", "win", "D:/lan", "darwin"),
    ("mac64", "start\n", "", "", "darwin"),
    ("win64", "forced", "", "D:/lan", "win32"),
    ("win64", "status", "", "D:/../lan", "win32"),
    ("win64", "status", "-option", "D:/lan", "darwin"),
    ("mac64", "stop", "", "", "linux"),
])
def test_rejected(args):
    with pytest.raises(ValueError):
        nodes.command(*args)


@pytest.fixture
def mac(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "environ", dict(os.environ))
    for key, name in zip(("COMSOL_ROOT", "COMSOL_JAVA_HOME", "COMSOL_PROJECT_ROOT",
                          "COMSOL_SERVER_MCP_HOME"), ("engine", "jdk", "projects", "runtime")):
        (tmp_path / name).mkdir()
        os.environ[key] = str(tmp_path / name)
    (tmp_path / "engine/readme.txt").write_text("COMSOL 6.4.0.293 README")
    (tmp_path / "jdk/bin").mkdir()
    for name in ("java", "javac"):
        binary = tmp_path / "jdk/bin" / name
        binary.touch()
        binary.chmod(0o700)
    return tmp_path


@pytest.mark.parametrize("action", ["start", "status", "stop", "stdio", "transfer"])
def test_local(mac, action, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["node", action])
    os.environ.update(COMSOL_SERVER_MCP_CONTROL_MODE="auto", COMSOL_MCP_HOST_CONTROL="0",
                      COMSOL_LAN_PROFILE="old", COMSOL_LAN_READY_EVENT="stale")
    calls = []

    def control(verb):
        calls.append(verb)
        return {"success": True}

    monkeypatch.setattr(_lan_host, "control", control)
    monkeypatch.setattr(_lan_transfer, "transfer_server", lambda root: calls.append(root) or 0)
    monkeypatch.setitem(sys.modules, "comsol_mcp.mcp_server", SimpleNamespace(main=lambda: calls.append("run")))
    assert nodes.main() == 0
    expected = [action]
    if action == "stdio":
        expected.append("run")
    elif action == "transfer":
        expected = [(mac / "projects").resolve()]
    assert calls == expected
    if action in ("stdio", "transfer"):
        assert capsys.readouterr().out == ""
    assert os.environ["COMSOL_SERVER_MCP_CONTROL_MODE"] == "attach-only"
    assert os.environ["COMSOL_MCP_HOST_CONTROL"] == "1"
    assert "COMSOL_LAN_READY_EVENT" not in os.environ
    profile = os.environ["COMSOL_LAN_PROFILE"]
    assert len(profile) == 64
    nodes._configure()
    assert os.environ["COMSOL_LAN_PROFILE"] == profile


@pytest.mark.parametrize("bad", ["version", "jdk", "relative", "overlap"])
def test_invalid_installation(mac, bad):
    if bad == "version":
        (mac / "engine/readme.txt").write_text("COMSOL 6.3.0.290 README")
    elif bad == "jdk":
        (mac / "jdk/bin/javac").chmod(0o600)
    elif bad == "relative":
        os.environ["COMSOL_ROOT"] = "."
    else:
        os.environ["COMSOL_PROJECT_ROOT"] = str(mac)
    with pytest.raises(ValueError):
        nodes._configure()


@pytest.mark.parametrize("suffix", ["\n", " ", "; id", " extra"])
def test_reject_extra_input(mac, monkeypatch, suffix):
    monkeypatch.setattr(sys, "argv", ["node", "forced"])
    os.environ["SSH_ORIGINAL_COMMAND"] = "comsol-node-v040 mac64 status" + suffix
    with pytest.raises(SystemExit):
        nodes.main()
