"""Exercise the real owned-server lifecycle with a fake child and no engine."""
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from tools import lan_shared_fixture as fixture

server = fixture.server


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("COMSOL_ROOT", str(tmp_path))
    pin = tmp_path / "shared.json"
    child = Mock(pid=123)
    child.poll.return_value = None
    child.wait.return_value = 1
    child.terminate.side_effect = lambda: setattr(child.poll, "return_value", 1)

    def install(source, root, **kwargs):
        binary = root / "bin/win64/comsolmphserver.exe"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"fake")

    def spawn(args, **kwargs):
        assert args[args.index("-login") + 1] == "auto"
        assert args[args.index("-multi") + 1] == "on"
        child.prefs = Path(args[args.index("-prefsdir") + 1])
        Path(args[args.index("-portfile") + 1]).write_text("4567")
        return child

    def binding(address, port):
        assert (address, port) == ("127.0.0.1", 4567)
        assert json.loads(pin.read_text()) == dict(pid=123, birth=456, port=4567,
                                                   preferences=str(child.prefs))
        return child.prefs, 123, 456

    monkeypatch.setattr(fixture.host, "shared_binding", binding)
    monkeypatch.setattr(server, "prepare_private_loopback_installation", install)
    monkeypatch.setattr(server, "windows_owned_server_path_budget", Mock())
    launcher = server.OwnedServerLauncher(
        platform_name="win32", process_factory=spawn,
        process_identity_reader=lambda pid: dict(alive=True, start_epoch_ms=456),
        listener_reader=lambda port: [] if child.poll() is not None else [
            (123, server.CanonicalSocket("127.0.0.1", port))])
    return launcher, child, pin


@pytest.mark.parametrize("lines", [["check", "stop"], []])
def test_stop_and_eof(setup, lines, capsys):
    launcher, child, pin = setup
    fixture.run(pin.parent, launcher, lines)
    rows = list(map(json.loads, capsys.readouterr().out.splitlines()))
    expected = ["READY", "CHECKED", "STOPPED"] if lines else ["READY", "STOPPED"]
    assert [r["status"] for r in rows] == expected
    assert all(r["birth"] == 456 for r in rows)
    assert rows[-1]["listener_absent"] and rows[-1]["child_reaped"]
    child.terminate.assert_called_once()
    assert not list(pin.parent.iterdir())


def test_foreign_listener_during_start(setup):
    launcher, child, pin = setup
    launcher.listener_reader = lambda port: [(999, server.CanonicalSocket("127.0.0.1", port))]
    with pytest.raises(server.OwnedServerError):
        fixture.run(pin.parent, launcher, [])
    child.terminate.assert_called_once()
    assert not list(pin.parent.iterdir())


def test_existing_pin(setup):
    launcher, child, pin = setup
    pin.write_text("existing")
    with pytest.raises(FileExistsError):
        fixture.run(pin.parent, launcher, [])
    child.terminate.assert_not_called()
    assert pin.read_text() == "existing"


def test_replaced_pin_is_preserved(setup, capsys):
    launcher, child, pin = setup

    def commands():
        replacement = pin.with_suffix(".new")
        replacement.write_text("foreign")
        replacement.replace(pin)
        yield "check"

    with pytest.raises(RuntimeError, match="replaced"):
        fixture.run(pin.parent, launcher, commands())
    assert json.loads(capsys.readouterr().out)["status"] == "READY"
    child.terminate.assert_called_once()
    assert list(pin.parent.iterdir()) == [pin]
    assert pin.read_text() == "foreign"


def test_2027_fixture_dispatch(monkeypatch, tmp_path):
    from types import SimpleNamespace
    monkeypatch.setattr(fixture, "sys", SimpleNamespace(platform="win32", argv=["fixture", "2027"],
                                                       prefix=str(tmp_path / "venv")))
    configure = Mock(return_value=(tmp_path / "r2027", tmp_path / "p2027"))
    monkeypatch.setattr(fixture.host, "configure", configure)
    run = Mock()
    monkeypatch.setattr(fixture, "run", run)
    assert fixture.main() == 0
    configure.assert_called_once_with(tmp_path, "2027")
    assert run.call_args.args[0] == tmp_path / "r2027"
