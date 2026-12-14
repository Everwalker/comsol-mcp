"""T37 write-fault negative controls on the public managed save entry (software only).

Entry: ManagedBackend.invoke("save_model"), the same dispatch the control daemon uses, through the
reviewed lane fixture of test_t37_managed_save_closed_loop_20261213.py.  Only the Worker is a
synthetic double, so no COMSOL engine, Java, Worker process, session.start, launcher or network is
reachable.  Offline protection here is scoped to one test and never to the interpreter: the autouse
fixture below monkeypatches process spawning and socket creation for that test only, and
monkeypatch puts the original objects back, so importing this module changes no global name.  Every
case asserts the scoped guard was never tripped.  Space pressure is a restricted errno injected at
the double, never a real filesystem exhaustion; payloads stay under 4 KiB and every path lives under
tmp_path.  Whatever has to stand in before this module is imported belongs to the offline batch
runner that collected this evidence, not to this file.

The doubles write archive bytes rather than arbitrary bytes.  The space-pressure cases write a well
formed MPH archive so the step that fails stays the injected errno, and the lying cases write a well
formed archive cut mid-file, which is what a truncated saveCopy leaves behind.  An archive that is
structurally readable while its members are short is outside any container check, so it is not
claimed as a detectable case here.
"""
from __future__ import annotations

import errno
import hashlib
import os
import socket
import subprocess

TRIPPED: list[str] = []


import pytest

from comsol_mcp import _control_client
from comsol_mcp import _g3_managed_models as models
from test_t37_managed_save_closed_loop_20261213 import (
    _artifact_rows, _revision, _save, _saved_baseline, _set_main_identity, _text,
    lane as _reviewed_lane, mph_bytes)

lane = _reviewed_lane
TRUNCATED = b"partial-model-head" * 128  # 2304 B, deliberately short of a real save
ARCHIVE = mph_bytes(TRUNCATED)  # a readable MPH archive holding the short payload
CUT_ARCHIVE = ARCHIVE[: len(ARCHIVE) // 3]  # a well formed archive truncated mid-file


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


def _inject_partial(lane, monkeypatch, *, payload: bytes, error: OSError | None):
    """Make the Worker double leave these bytes at the staging name, then fail or lie."""
    model = lane["model"]
    original = model._call
    seen: dict[str, object] = {}

    def call(method, *args):
        if method == "saveModelPackage":
            with open(args[0], "wb") as handle:
                handle.write(payload)
                handle.flush()
            seen["staging"] = str(args[0])
            seen["staged_size"] = os.path.getsize(args[0])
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
        details = getattr(exc, "details", None)
        details = details if isinstance(details, dict) else {}
        return {"error": {"type": type(exc).__name__,
                          "code": getattr(exc, "code", None),
                          "stage": getattr(exc, "stage", None),
                          "errno": getattr(exc, "errno", None),
                          "cause_code": details.get("cause_code"),
                          "cause_type": details.get("cause_type"),
                          "save_stage": details.get("save_stage"),
                          "container_gate_code": details.get("container_gate_code")}}


def _explicit_failure(outcome: dict, text: str) -> None:
    if "error" in outcome:
        assert outcome["error"]["code"] or outcome["error"]["type"], text
    else:
        assert outcome["result"]["success"] is False, text


def _code(outcome: dict) -> str:
    if "error" in outcome:
        return str(outcome["error"]["code"])
    return str((outcome["result"].get("error") or {}).get("code"))


def test_partial_then_enospc_on_a_new_destination_publishes_nothing(lane, monkeypatch):
    (lane["root"] / "out").mkdir()
    artifacts_before = len(_artifact_rows(lane["store"]))
    targets_before = len(list(lane["store"].list_metadata("save_targets")))
    baseline_before = _saved_baseline(lane)
    revision_before = _revision(lane)
    seen = _inject_partial(lane, monkeypatch, payload=ARCHIVE,
                           error=OSError(errno.ENOSPC, "No space left on device"))
    outcome = _attempt(lane, "out/enospc.mph", "t37-wf-enospc-new")
    text = _text(outcome) + "|staging=" + str(seen.get("staging"))
    assert seen.get("staging"), text
    assert os.path.getsize(str(seen["staging"])) == len(ARCHIVE), text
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
    seen = _inject_partial(lane, monkeypatch, payload=ARCHIVE,
                           error=OSError(errno.ENOSPC, "No space left on device"))
    outcome = _attempt(lane, "out/keep.mph", "t37-wf-enospc-over")
    text = _text(outcome) + "|staging=" + str(seen.get("staging"))
    assert lane["model"].counts("saveModelPackage") == 2, text
    assert target.read_bytes() == before, "an ENOSPC save may not damage the formal bytes"
    assert lane["store"].get_metadata("artifacts", sha) == row_before, text
    assert _saved_baseline(lane) == baseline_before, text
    _explicit_failure(outcome, text)


def test_a_truncated_archive_reported_as_success_leaves_a_registered_target_untouched(lane, monkeypatch):
    """A saveCopy that reports success while leaving a cut archive authorizes no publication."""
    (lane["root"] / "out").mkdir()
    target = lane["root"] / "out" / "lie.mph"
    first = _save(lane, path="out/lie.mph", request="t37-wf-lie-base")
    assert first["success"] is True, _text(first)
    _set_main_identity(lane, target)
    before = target.read_bytes()
    good_sha = hashlib.sha256(before).hexdigest()
    rows_before = len(_artifact_rows(lane["store"]))
    baseline_before = _saved_baseline(lane)
    revision_before = _revision(lane)
    seen = _inject_partial(lane, monkeypatch, payload=CUT_ARCHIVE, error=None)
    outcome = _attempt(lane, "out/lie.mph", "t37-wf-lie")
    text = _text(outcome) + "|staging=" + str(seen.get("staging"))
    assert seen.get("staging"), text
    assert seen.get("staged_size") == len(CUT_ARCHIVE), text
    assert lane["model"].counts("saveModelPackage") == 2, text
    _explicit_failure(outcome, text)
    assert _code(outcome) == "EXECUTION_STATE_UNKNOWN", text
    assert target.read_bytes() == before, (
        "a save refused after dispatch may not replace the destination: " + text)
    assert lane["store"].get_metadata("artifacts", good_sha) is not None, text
    assert len(_artifact_rows(lane["store"])) == rows_before, text
    assert _saved_baseline(lane) == baseline_before, text
    assert _revision(lane) == revision_before + 1, text
    retry = _attempt(lane, "out/lie.mph", "t37-wf-lie-retry")
    rtext = _text(retry)
    assert "REVISION_CONFLICT" in rtext, "an invalidated revision must not be reusable blind: " + rtext
    assert lane["model"].counts("saveModelPackage") == 2, (
        "a refused retry must not reach the Worker again: " + rtext)
    assert target.read_bytes() == before, rtext


def test_a_truncated_archive_reported_as_success_publishes_no_new_destination(lane, monkeypatch):
    """The same lie on a fresh name: no destination object, no row, no baseline change."""
    (lane["root"] / "out").mkdir()
    rows_before = len(_artifact_rows(lane["store"]))
    targets_before = len(list(lane["store"].list_metadata("save_targets")))
    baseline_before = _saved_baseline(lane)
    revision_before = _revision(lane)
    seen = _inject_partial(lane, monkeypatch, payload=CUT_ARCHIVE, error=None)
    outcome = _attempt(lane, "out/lie-new.mph", "t37-wf-lie-new")
    text = _text(outcome) + "|staging=" + str(seen.get("staging"))
    assert seen.get("staging"), text
    assert seen.get("staged_size") == len(CUT_ARCHIVE), text
    assert lane["model"].counts("saveModelPackage") == 1, text
    _explicit_failure(outcome, text)
    assert _code(outcome) == "EXECUTION_STATE_UNKNOWN", text
    assert not (lane["root"] / "out" / "lie-new.mph").exists(), (
        "a refused save may not create the destination: " + text)
    assert "saved_path" not in text, "a failed save may not project a published destination"
    assert len(_artifact_rows(lane["store"])) == rows_before, text
    assert len(list(lane["store"].list_metadata("save_targets"))) == targets_before, text
    assert _saved_baseline(lane) == baseline_before, text
    assert _revision(lane) == revision_before + 1, text


def test_fsync_enospc_at_the_durable_step_keeps_the_formal_bytes(lane, monkeypatch):
    """A readable archive reaches the durable step, where the injected space error answers."""
    (lane["root"] / "out").mkdir()
    target = lane["root"] / "out" / "flush.mph"
    first = _save(lane, path="out/flush.mph", request="t37-wf-flush-base")
    assert first["success"] is True, _text(first)
    _set_main_identity(lane, target)
    before = target.read_bytes()
    baseline_before = _saved_baseline(lane)
    revision_before = _revision(lane)
    seen = _inject_partial(lane, monkeypatch, payload=ARCHIVE, error=None)
    events: list[str] = []
    real_exchange = models._atomic_exchange_publish
    real_register = models._register_saved_model
    real_finalize = models._finalize_overwrite

    def spy_exchange(*args, **kwargs):
        events.append("publish")
        return real_exchange(*args, **kwargs)

    def spy_register(*args, **kwargs):
        events.append("register")
        return real_register(*args, **kwargs)

    def spy_finalize(*args, **kwargs):
        events.append("finalize")
        return real_finalize(*args, **kwargs)

    def refusing_fsync(fd):
        events.append("fsync")
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(models, "_atomic_exchange_publish", spy_exchange)
    monkeypatch.setattr(models, "_register_saved_model", spy_register)
    monkeypatch.setattr(models, "_finalize_overwrite", spy_finalize)
    monkeypatch.setattr(os, "fsync", refusing_fsync)
    outcome = _attempt(lane, "out/flush.mph", "t37-wf-flush")
    text = _text(outcome) + "|staging=" + str(seen.get("staging"))
    assert seen.get("staging"), text
    assert lane["model"].counts("saveModelPackage") == 2, text
    # Reaching this step is the point: the exchange runs, and the first injected flush answers
    # inside it.  ("register" precedes the exchange because the pre-dispatch owned-target check
    # re-registers the current destination bytes; the content-addressed row is not a publication.)
    assert "publish" in events, "the durable publication step must still be reached: " + text
    assert "fsync" in events, "the fsync injection must still be reached: " + text
    assert events.index("publish") < events.index("fsync"), (
        "the space error has to answer inside publication: " + text)
    assert "finalize" not in events, (
        "a flush-time space error may not retire the retained backup: " + text)
    assert not list((lane["root"] / "out").glob(".model-save-*.partial")), text
    assert target.read_bytes() == before, "a flush-time space error may not damage saved bytes"
    assert _saved_baseline(lane) == baseline_before, text
    assert _revision(lane) == revision_before + 1, text
    _explicit_failure(outcome, text)
    assert _code(outcome) == "EXECUTION_STATE_UNKNOWN", text
    assert "OSError" in text, text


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
