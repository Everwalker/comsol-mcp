"""T37 write-fault negative controls on the public managed save entry (software only).

Entry: ManagedBackend.invoke("save_model"), the same dispatch the control daemon uses, through
the reviewed lane fixture of test_t37_managed_save_closed_loop_20261213.py.  Only the Worker is a
synthetic double, so no COMSOL engine, Java, Worker, session.start, launcher or network is
reachable: the autouse guard below replaces subprocess.Popen, os.fork/exec/spawn, socket.socket
and the product's detached-daemon spawn with fail-closed stubs, and each control asserts the
guard was never tripped.  Space pressure is a restricted errno injected at the double, never a
real filesystem exhaustion; payloads stay under 4 KiB and every path lives under tmp_path.
"""
from __future__ import annotations

import errno
import hashlib
import os
import socket
import subprocess

import pytest

from comsol_mcp import _control_client
from test_t37_managed_save_closed_loop_20261213 import (
    _artifact_rows, _revision, _saved_baseline, _save, _set_main_identity, _text,
    lane as _reviewed_lane,
)

lane = _reviewed_lane
PARTIAL = b"partial-model-head" * 128  # 2304 B, deliberately short of a real save
TRIPPED: list[str] = []


@pytest.fixture(autouse=True)
def spawn_and_network_guard(monkeypatch):
    def blocked(name):
        def _stub(*args, **kwargs):
            TRIPPED.append(name)
            raise AssertionError("offline guard refused: " + name)
        return _stub

    for holder, attribute in ((subprocess, "Popen"), (os, "fork"), (os, "forkpty"), (os, "execv"),
                              (os, "execve"), (os, "execvp"), (os, "spawnv"), (os, "spawnve"),
                              (os, "posix_spawn"), (socket, "socket"), (socket, "create_connection"),
                              (_control_client, "_spawn_detached"),
                              (_control_client, "_spawn_control_daemon")):
        monkeypatch.setattr(holder, attribute, blocked(attribute), raising=False)
    TRIPPED.clear()
    yield
    assert TRIPPED == [], "offline guard was tripped: " + _text(TRIPPED)


def _inject_partial(lane, monkeypatch, *, error: OSError | None):
    """Make the Worker double leave partial bytes at the staging name, then fail or lie."""
    model = lane["model"]
    original = model._call
    seen: dict[str, object] = {}

    def call(method, *args):
        if method == "saveModelPackage":
            with open(args[0], "wb") as handle:
                handle.write(PARTIAL)
            seen["staging"] = str(args[0])
            model.calls.append((method, args))
            if error is not None:
                raise error
            return {"saved": True, "live_filepath_preserved": True}
        return original(method, *args)

    monkeypatch.setattr(model, "_call", call)
    return seen


def _attempt(lane, path: str, request: str) -> dict:
    try:
        return {"result": _save(lane, path=path, request=request)}
    except Exception as exc:  # ExecutionContractError and OSError both surface here
        return {"error": {"type": type(exc).__name__,
                          "code": getattr(exc, "code", None),
                          "stage": getattr(exc, "stage", None),
                          "errno": getattr(exc, "errno", None)}}


def _explicit_failure(outcome: dict, text: str) -> None:
    if "error" in outcome:
        assert outcome["error"]["code"] or outcome["error"]["type"], text
    else:
        assert outcome["result"]["success"] is False, text


def test_partial_then_enospc_on_a_new_destination_publishes_nothing(lane, monkeypatch):
    (lane["root"] / "out").mkdir()
    artifacts_before = len(_artifact_rows(lane["store"]))
    targets_before = len(list(lane["store"].list_metadata("save_targets")))
    baseline_before = _saved_baseline(lane)
    revision_before = _revision(lane)
    seen = _inject_partial(lane, monkeypatch,
                           error=OSError(errno.ENOSPC, "No space left on device"))
    outcome = _attempt(lane, "out/enospc.mph", "t37-wf-enospc-new")
    text = _text(outcome) + "|staging=" + str(seen.get("staging"))
    assert seen.get("staging"), text
    assert os.path.getsize(str(seen["staging"])) == len(PARTIAL), text
    assert not (lane["root"] / "out" / "enospc.mph").exists(), text
    assert lane["model"].counts("saveModelPackage") == 1, text
    assert lane["model"].counts("raw_save") == 0, text
    assert "saved_path" not in text, "a failed save may not project a published destination"
    assert len(_artifact_rows(lane["store"])) == artifacts_before, text
    assert len(list(lane["store"].list_metadata("save_targets"))) == targets_before, text
    assert _saved_baseline(lane) == baseline_before, text
    assert _revision(lane) == revision_before + 1, (
        "a save that failed after write dispatch must invalidate the managed revision: " + text)
    _explicit_failure(outcome, text)
    # The revision bump is only safe while that stale-or-dirty revision cannot be reused
    # blind: the next attempt has to be refused before it reaches the Worker again.
    retry = _attempt(lane, "out/enospc.mph", "t37-wf-enospc-retry")
    rtext = _text(retry)
    assert "REVISION_CONFLICT" in rtext, (
        "an invalidated revision must not be reusable without reconciliation: " + rtext)
    assert lane["model"].counts("saveModelPackage") == 1, (
        "a refused retry must not reach the Worker again: " + rtext)
    assert not (lane["root"] / "out" / "enospc.mph").exists(), rtext
    assert len(_artifact_rows(lane["store"])) == artifacts_before, rtext
    assert len(list(lane["store"].list_metadata("save_targets"))) == targets_before, rtext
    assert _saved_baseline(lane) == baseline_before, rtext


def test_partial_then_enospc_keeps_a_registered_overwrite_target_byte_identical(lane, monkeypatch):
    (lane["root"] / "out").mkdir()
    target = lane["root"] / "out" / "keep.mph"
    first = _save(lane, path="out/keep.mph", request="t37-wf-base")
    assert first["success"] is True, _text(first)
    _set_main_identity(lane, target)
    before = target.read_bytes()
    sha = hashlib.sha256(before).hexdigest()
    row_before = lane["store"].get_metadata("artifacts", sha)
    baseline_before = _saved_baseline(lane)
    seen = _inject_partial(lane, monkeypatch,
                           error=OSError(errno.ENOSPC, "No space left on device"))
    outcome = _attempt(lane, "out/keep.mph", "t37-wf-enospc-over")
    text = _text(outcome) + "|staging=" + str(seen.get("staging"))
    assert lane["model"].counts("saveModelPackage") == 2, text
    assert target.read_bytes() == before, "an ENOSPC save may not damage the formal bytes"
    assert lane["store"].get_metadata("artifacts", sha) == row_before, text
    assert _saved_baseline(lane) == baseline_before, text
    _explicit_failure(outcome, text)


def test_partial_staging_returned_as_success_stays_digest_consistent(lane, monkeypatch):
    """partial-then-raise probe: whatever the route decides, it may not mis-attribute bytes."""
    (lane["root"] / "out").mkdir()
    target = lane["root"] / "out" / "lie.mph"
    first = _save(lane, path="out/lie.mph", request="t37-wf-lie-base")
    assert first["success"] is True, _text(first)
    _set_main_identity(lane, target)
    before = target.read_bytes()
    good_sha = hashlib.sha256(before).hexdigest()
    seen = _inject_partial(lane, monkeypatch, error=None)
    outcome = _attempt(lane, "out/lie.mph", "t37-wf-lie")
    text = _text(outcome) + "|staging=" + str(seen.get("staging"))
    after = target.read_bytes()
    if after == before:
        _explicit_failure(outcome, "a rejected partial save must be an explicit failure")
        assert lane["store"].get_metadata("artifacts", good_sha) is not None, text
    else:
        assert outcome.get("result", {}).get("success") is True, text
        data = outcome["result"]["data"]
        actual = hashlib.sha256(after).hexdigest()
        assert data["sha256"] == actual == data["artifact_id"], text
        row = lane["store"].get_metadata("artifacts", data["artifact_id"])
        assert row is not None and row["sha256"] == actual, text
        assert _saved_baseline(lane)["artifact_id"] == data["artifact_id"], text


def test_fsync_enospc_at_the_durable_step_keeps_the_formal_bytes(lane, monkeypatch):
    (lane["root"] / "out").mkdir()
    target = lane["root"] / "out" / "flush.mph"
    first = _save(lane, path="out/flush.mph", request="t37-wf-flush-base")
    assert first["success"] is True, _text(first)
    _set_main_identity(lane, target)
    before = target.read_bytes()
    baseline_before = _saved_baseline(lane)
    _inject_partial(lane, monkeypatch, error=None)
    monkeypatch.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(
        OSError(errno.ENOSPC, "No space left on device")))
    outcome = _attempt(lane, "out/flush.mph", "t37-wf-flush")
    text = _text(outcome)
    assert target.read_bytes() == before, "a flush-time space error may not damage saved bytes"
    assert _saved_baseline(lane) == baseline_before, text
    _explicit_failure(outcome, text)


def test_the_offline_guard_itself_is_armed():
    with pytest.raises(AssertionError):
        subprocess.Popen(["/usr/bin/true"])
    with pytest.raises(AssertionError):
        socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    with pytest.raises(AssertionError):
        _control_client._spawn_detached("/nonexistent-home", ["-c"])
    # The three trips above are the point of this control; the autouse teardown must
    # still observe zero unintended trips for everything else.
    TRIPPED.clear()
