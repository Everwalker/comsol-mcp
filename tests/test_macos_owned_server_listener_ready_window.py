"""READY-window regressions for the owned-Server adoption gate.

The superseded revision confirmed the retained child, its birth and the published port
right after a retried listener inventory returned, then let start() keep working: the
launch argv digest and the executable digest (a full file read plus hash) are computed
afterwards, and READY is the first outward delivery.  A port file rewrite, a child exit
or a closed ready window inside that interval was never read again.  These cases drive
exactly that interval.

Everything stays in process.  The fake Server factory only writes one port file, the
fake inventory never opens a socket, and the digest stand-in only sleeps or rewrites
that same port file.  No COMSOL binary, child process, socket, listen or native action
takes part.  Every port, process id, birth time, installation path and session label is
a synthetic constant with no relationship to any real machine or trial.
"""
from __future__ import annotations

from pathlib import Path
import time

import pytest

import comsol_mcp._session_server as session_server

from comsol_mcp._session_context import CanonicalSocket
from comsol_mcp._session_server import OwnedServerError

from test_macos_owned_server_listener_inventory_retry import (
    OTHER_PORT, PORT, BIRTH_MS, InventoryStandIn, StandInServerFactory,
    build_launcher, events_of, new_session, owned_row, run_start, timeout_expired,
    trusted_reader,
)
from test_macos_owned_server_listener_inventory_retry import runtime_for

DIGEST_READY_SLEEP_S = 2.0        # synthetic: how long the digest stand-in blocks
SHORT_READY_TIMEOUT_S = 1.6       # synthetic ready window that the digest overruns


def _slow_executable_digest(monkeypatch, factory, *, sleep_s=0.0, on_digest=None):
    """Make only the launchable-executable digest slow or side-effecting.

    The stand-in wraps the module's real hashing helper, so every other digest in the
    startup path keeps its real value.  Only the file whose path is exactly the command
    token the stand-in factory was handed is touched, and only once.
    """
    real = session_server._sha256
    state = {"slow_calls": 0, "total_calls": 0}

    def digest(path):
        state["total_calls"] += 1
        target = Path(factory.commands[0][0]).resolve() if factory.commands else None
        if target is not None and Path(path) == target and state["slow_calls"] == 0:
            state["slow_calls"] += 1
            if on_digest is not None:
                on_digest()
            if sleep_s:
                time.sleep(sleep_s)
        return real(path)

    monkeypatch.setattr(session_server, "_sha256", digest)
    return state


def _assert_no_outward_delivery(payloads, factory, raised, *, last_event, last_category):
    """No READY was handed to the owner and the run stayed one UNKNOWN child."""
    assert [event for event, _c, _e in events_of(payloads)] == [
        "PROCESS_CREATED", "BIRTH_OBSERVED", last_event]
    assert events_of(payloads)[-1][0] == last_event
    assert events_of(payloads)[-1][1] == last_category
    assert raised.value.uncertain is True and raised.value.handle is not None
    assert raised.value.handle.endpoint is None
    assert raised.value.handle.process_identity is None
    assert len(factory.commands) == 1


def test_digest_crossing_the_deadline_is_never_adopted(tmp_path, monkeypatch):
    """A proof that returns in time is still refused once the window closes.

    The retried inventory succeeds well inside the reserved ready window; only the
    digest that follows it overruns the deadline, which is the interval the superseded
    revision left unchecked.
    """
    factory = StandInServerFactory()
    reader, inventory = trusted_reader([timeout_expired(), owned_row()])
    state = _slow_executable_digest(monkeypatch, factory, sleep_s=DIGEST_READY_SLEEP_S)
    payloads = []
    with pytest.raises(OwnedServerError, match="ready deadline expired") as raised:
        run_start(build_launcher(factory, reader, ready_timeout_s=SHORT_READY_TIMEOUT_S),
                  tmp_path, new_session("digest-deadline"), sink=payloads)
    assert state["slow_calls"] == 1          # the blocking preparation really ran
    assert len(inventory.calls) == 2         # the proof itself returned in time
    _assert_no_outward_delivery(payloads, factory, raised, last_event="STARTUP_UNKNOWN",
                                last_category="LISTENER_PROOF_FAILED")


def test_port_rewritten_during_the_digest_is_never_adopted(tmp_path, monkeypatch):
    """The published port is read again after the digest, right before READY."""
    factory = StandInServerFactory()
    reader, inventory = trusted_reader([timeout_expired(), owned_row()])

    def during_digest():
        StandInServerFactory.port_file_of(factory.commands[0]).write_text(
            str(OTHER_PORT), encoding="ascii")

    state = _slow_executable_digest(monkeypatch, factory, on_digest=during_digest)
    payloads = []
    with pytest.raises(OwnedServerError, match="published Server port changed") as raised:
        run_start(build_launcher(factory, reader), tmp_path, new_session("digest-port"),
                  sink=payloads)
    assert state["slow_calls"] == 1
    assert len(inventory.calls) == 2
    # The proof still reported the older socket; only the port file moved.
    assert inventory.calls[-1]["port"] == PORT
    assert StandInServerFactory.port_file_of(factory.commands[0]).read_text(
        encoding="ascii") == str(OTHER_PORT)
    _assert_no_outward_delivery(payloads, factory, raised, last_event="STARTUP_UNKNOWN",
                                last_category="LISTENER_PROOF_FAILED")


def test_port_file_removed_during_the_digest_is_never_adopted(tmp_path, monkeypatch):
    factory = StandInServerFactory()
    reader, inventory = trusted_reader([timeout_expired(), owned_row()])

    def during_digest():
        StandInServerFactory.port_file_of(factory.commands[0]).unlink()

    state = _slow_executable_digest(monkeypatch, factory, on_digest=during_digest)
    payloads = []
    with pytest.raises(OwnedServerError, match="published Server port changed") as raised:
        run_start(build_launcher(factory, reader), tmp_path, new_session("digest-gone"),
                  sink=payloads)
    assert state["slow_calls"] == 1
    assert len(inventory.calls) == 2
    _assert_no_outward_delivery(payloads, factory, raised, last_event="STARTUP_UNKNOWN",
                                last_category="LISTENER_PROOF_FAILED")


def test_child_exit_during_the_digest_is_never_adopted(tmp_path, monkeypatch):
    """The retained handle must still be alive when READY would be published."""
    factory = StandInServerFactory()
    reader, inventory = trusted_reader([timeout_expired(), owned_row()])

    def during_digest():
        factory.children[0].exit_code = 0

    state = _slow_executable_digest(monkeypatch, factory, on_digest=during_digest)
    payloads = []
    with pytest.raises(OwnedServerError, match="exited during its retried") as raised:
        run_start(build_launcher(factory, reader), tmp_path, new_session("digest-exit"),
                  sink=payloads)
    assert state["slow_calls"] == 1
    assert len(inventory.calls) == 2
    _assert_no_outward_delivery(payloads, factory, raised, last_event="EXIT_OBSERVED",
                                last_category="PROCESS_EXITED_BEFORE_READY")


def test_birth_recycled_during_the_digest_is_never_adopted(tmp_path, monkeypatch):
    """A pid recycled after the earlier identity check is caught at the last gate."""
    factory = StandInServerFactory()
    reader, inventory = trusted_reader([timeout_expired(), owned_row()])
    state = _slow_executable_digest(monkeypatch, factory)

    def identity(_pid):
        if state["slow_calls"]:              # the digest preparation has started
            return {"alive": True, "start_epoch_ms": BIRTH_MS + 400}
        return {"alive": True, "start_epoch_ms": BIRTH_MS}

    payloads = []
    with pytest.raises(OwnedServerError, match="birth identity changed") as raised:
        run_start(build_launcher(factory, reader, identity=identity), tmp_path,
                  new_session("digest-birth"), sink=payloads)
    assert state["slow_calls"] == 1
    assert len(inventory.calls) == 2
    _assert_no_outward_delivery(payloads, factory, raised, last_event="STARTUP_UNKNOWN",
                                last_category="LISTENER_PROOF_FAILED")


def test_expensive_digest_inside_the_window_still_delivers_ready(tmp_path, monkeypatch):
    """Normal control: blocking preparation that stays inside the window is adopted."""
    factory = StandInServerFactory()
    reader, inventory = trusted_reader([timeout_expired(), owned_row()])
    state = _slow_executable_digest(monkeypatch, factory, sleep_s=0.05)
    payloads = []
    handle = run_start(build_launcher(factory, reader, ready_timeout_s=10.0), tmp_path,
                       new_session("digest-ok"), sink=payloads)
    assert state["slow_calls"] == 1
    assert len(inventory.calls) == 2
    assert handle.endpoint == CanonicalSocket("127.0.0.1", PORT)
    assert handle.process_identity is not None
    assert len(handle.process_identity.executable_sha256) == 64
    assert len(handle.process_identity.launch_argv_sha256) == 64
    assert events_of(payloads) == [("PROCESS_CREATED", None, None),
                                   ("BIRTH_OBSERVED", None, None), ("READY", None, None)]
    assert len(factory.commands) == 1


def test_single_call_reader_paths_keep_their_previous_behaviour(tmp_path, monkeypatch):
    """No new gate is added to the paths that never got the retry convention.

    An injected reader of any kind and every non-macOS platform keep the baseline
    single un-budgeted inventory call, so the READY-window gate deliberately does not
    run there.  The blocking digest that is refused on the verified macOS path keeps
    its earlier outcome here, which is what keeps the fix from widening into unrelated
    paths.
    """
    plain_reader = InventoryStandIn([owned_row()])
    plain_reader.accepts_timeout_budget = True          # a claim, not a capability
    factory = StandInServerFactory()
    state = _slow_executable_digest(monkeypatch, factory)
    payloads = []
    handle = run_start(build_launcher(factory, plain_reader, ready_timeout_s=10.0),
                       tmp_path, new_session("injected-reader"), sink=payloads)
    assert len(plain_reader.calls) == 1
    assert handle.endpoint == CanonicalSocket("127.0.0.1", PORT)
    assert events_of(payloads)[-1][0] == "READY"
    assert len(factory.commands) == 1

    plain_timeout = InventoryStandIn([timeout_expired()])
    factory = StandInServerFactory()
    state = _slow_executable_digest(monkeypatch, factory, sleep_s=SHORT_READY_TIMEOUT_S)
    payloads = []
    with pytest.raises(OwnedServerError) as raised:
        run_start(build_launcher(factory, plain_timeout, ready_timeout_s=20.0), tmp_path,
                  new_session("injected-timeout"), sink=payloads)
    assert len(plain_timeout.calls) == 1
    assert state["slow_calls"] == 0          # no digest ran after a failed proof
    assert raised.value.uncertain is True
    assert len(factory.commands) == 1


def test_owner_handoff_never_receives_ready_after_a_stale_proof(tmp_path, monkeypatch):
    """The owner is the outward consumer of READY, so it must see nothing after the
    proof went stale.  PRE_CREATE and CHILD_HANDLE are the only handoffs a refused
    startup may produce; READY is the first handoff that would expose an endpoint.
    """
    factory = StandInServerFactory()
    reader, inventory = trusted_reader([timeout_expired(), owned_row()])

    def during_digest():
        StandInServerFactory.port_file_of(factory.commands[0]).write_text(
            str(OTHER_PORT), encoding="ascii")

    state = _slow_executable_digest(monkeypatch, factory, on_digest=during_digest)
    phases = []
    session_id = new_session("handoff-stale")
    launcher = build_launcher(factory, reader)
    with pytest.raises(OwnedServerError, match="published Server port changed") as raised:
        launcher.start(runtime_for(tmp_path, session_id), "project-a", session_id,
                       owner_handoff=lambda phase, **_kw: phases.append(phase))
    assert state["slow_calls"] == 1
    assert len(inventory.calls) == 2
    assert phases == ["PRE_CREATE", "CHILD_HANDLE"]
    assert raised.value.uncertain is True and raised.value.handle is not None
    assert raised.value.handle.endpoint is None
    assert len(factory.commands) == 1
