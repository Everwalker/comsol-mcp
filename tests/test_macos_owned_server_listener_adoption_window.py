"""Adoption-window regressions for the owned-Server startup listener proof.

These cases exercise the short interval between the pre-retry checks and the moment
a retried listener inventory returns.  All stand-ins stay in process; the fake
Server factory only writes a port file, and every port, pid, birth time and session
label is a synthetic constant unrelated to any real machine or trial.  Nothing here
starts a listener, a COMSOL binary or an engine.
"""
from __future__ import annotations

import time

import pytest

from comsol_mcp._session_server import (
    OwnedServerError, listener_rows,
)

from comsol_mcp._session_context import CanonicalSocket

from test_macos_owned_server_listener_inventory_retry import (
    OTHER_PORT, PID, PORT, BIRTH_MS, InventoryStandIn, StandInChild, StandInServerFactory,
    build_launcher, events_of, new_session, owned_row, run_start, timeout_expired,
    trusted_reader,
)


def _rewrite_port_file(factory, port):
    StandInServerFactory.port_file_of(factory.commands[0]).write_text(
        str(port), encoding="ascii")


def test_port_rewritten_during_the_retried_inventory_is_not_adopted(tmp_path):
    """The published port is read again after the inventory, before adoption.

    The port file is still correct when the pre-retry checks run, the retried
    inventory then succeeds for that older port, and only while that inventory is
    in flight is the port file rewritten.  Adopting the older socket would bind the
    session to a listener the Server no longer publishes, so the start stays UNKNOWN.
    """
    factory = StandInServerFactory()

    def during_second_call(index):
        if index == 2:
            _rewrite_port_file(factory, OTHER_PORT)

    reader, inventory = trusted_reader([timeout_expired(), owned_row()],
                                       on_call=during_second_call)
    payloads = []
    with pytest.raises(OwnedServerError, match="published Server port changed") as raised:
        run_start(build_launcher(factory, reader), tmp_path, new_session("port-late"),
                  sink=payloads)
    assert len(inventory.calls) == 2
    # The refusal is recorded as an uncertain startup, never as a READY adoption.
    assert [event for event, _c, _e in events_of(payloads)] == [
        "PROCESS_CREATED", "BIRTH_OBSERVED", "STARTUP_UNKNOWN"]
    assert events_of(payloads)[-1][1] == "LISTENER_PROOF_FAILED"
    assert raised.value.uncertain is True and raised.value.handle is not None
    assert raised.value.handle.endpoint is None
    assert len(factory.commands) == 1


def test_port_file_removed_during_the_retried_inventory_is_not_adopted(tmp_path):
    factory = StandInServerFactory()

    def during_second_call(index):
        if index == 2:
            StandInServerFactory.port_file_of(factory.commands[0]).unlink()

    reader, inventory = trusted_reader([timeout_expired(), owned_row()],
                                       on_call=during_second_call)
    with pytest.raises(OwnedServerError, match="published Server port changed") as raised:
        run_start(build_launcher(factory, reader), tmp_path, new_session("port-gone-late"))
    assert len(inventory.calls) == 2
    assert raised.value.uncertain is True and raised.value.handle is not None
    assert len(factory.commands) == 1


def test_inventory_success_arriving_after_the_deadline_is_not_adopted(tmp_path):
    """A late proof is refused instead of stretching the reserved ready window.

    The stand-in inventory sleeps past the budget it was handed, which is exactly why
    the launcher confirms the deadline after the call instead of trusting the budget.
    """
    factory = StandInServerFactory()

    def late_inventory(index):
        if index == 2:
            time.sleep(1.4)      # returns after the reserved window has closed

    reader, inventory = trusted_reader([timeout_expired(), owned_row()],
                                       on_call=late_inventory)
    with pytest.raises(OwnedServerError, match="ready deadline expired") as raised:
        run_start(build_launcher(factory, reader, ready_timeout_s=1.5), tmp_path,
                  new_session("late-proof"))
    assert len(inventory.calls) == 2
    assert raised.value.uncertain is True and raised.value.handle is not None
    assert len(factory.commands) == 1


def test_no_inventory_call_is_made_once_the_deadline_has_passed(tmp_path):
    """With no time left the read-only inventory is not started at all."""
    port_file = tmp_path / "server.port"
    port_file.write_text(str(PORT), encoding="ascii")
    reader, inventory = trusted_reader([owned_row()])
    launcher = build_launcher(StandInServerFactory(), reader)
    with pytest.raises(OwnedServerError, match="ready deadline expired") as raised:
        launcher._startup_listener_proof(
            PORT, deadline=time.monotonic() - 1.0, process=StandInChild(),
            process_pid=PID, birth="start_epoch_ms:" + str(BIRTH_MS),
            start_epoch_ms=BIRTH_MS, port_file=port_file)
    assert inventory.calls == []
    assert raised.value.handle is None


def test_exhausted_retries_keep_unknown_outcome_and_preserved_handle(tmp_path):
    factory = StandInServerFactory()
    reader, inventory = trusted_reader([timeout_expired()] * 3)
    payloads = []
    with pytest.raises(OwnedServerError) as raised:
        run_start(build_launcher(factory, reader), tmp_path, new_session("exhausted"),
                  sink=payloads)
    assert len(inventory.calls) == 3
    assert raised.value.uncertain is True
    assert raised.value.handle is not None and raised.value.handle.process is not None
    assert events_of(payloads)[-1] == ("STARTUP_UNKNOWN", "LISTENER_PROOF_FAILED",
                                       "TimeoutExpired")
    assert len(factory.commands) == 1


def test_self_declared_budget_capability_is_never_retried(tmp_path):
    """Eligibility is issued by the module, not claimed by the callable itself."""
    plain = InventoryStandIn([timeout_expired()] * 3)
    plain.accepts_timeout_budget = True          # a claim, not a capability
    assert build_launcher(StandInServerFactory(), plain)._listener_inventory_attempts() == 1
    factory = StandInServerFactory()
    with pytest.raises(OwnedServerError) as raised:
        run_start(build_launcher(factory, plain), tmp_path, new_session("self-declared"))
    assert len(plain.calls) == 1
    assert raised.value.uncertain is True


@pytest.mark.parametrize("outcome,label", [
    (OwnedServerError("lsof listener inventory failed"), "inventory-error"),
    ([], "empty-inventory"),
    ([(PID + 1, CanonicalSocket("127.0.0.1", PORT))], "foreign-listener"),
])
def test_other_inventory_outcomes_stay_single_call(tmp_path, outcome, label):
    factory = StandInServerFactory()
    reader, inventory = trusted_reader([outcome, owned_row()])
    with pytest.raises(OwnedServerError) as raised:
        run_start(build_launcher(factory, reader), tmp_path, new_session(label))
    assert len(inventory.calls) == 1
    assert raised.value.uncertain is True


def test_retry_gate_is_limited_to_the_verified_macos_reader():
    reader, _ = trusted_reader([owned_row()])
    assert build_launcher(StandInServerFactory(), reader,
                          platform_name="win32")._listener_inventory_attempts() == 1
    plain = InventoryStandIn([owned_row()])
    assert build_launcher(StandInServerFactory(), plain)._listener_inventory_attempts() == 1


def test_other_platform_inventory_refuses_a_time_budget():
    with pytest.raises(OwnedServerError, match="only accepted for the verified macOS"):
        listener_rows(PORT, platform_name="win32", timeout_s=1.0)


@pytest.mark.parametrize("budget", [0, -1.0, 6.0, "5", True])
def test_macos_inventory_budget_cannot_be_enlarged_or_forged(monkeypatch, budget):
    import comsol_mcp._session_server as session_server

    def forbidden(*_args, **_kwargs):
        raise AssertionError("lsof must not run for an invalid budget")

    monkeypatch.setattr(session_server.subprocess, "run", forbidden)
    with pytest.raises(OwnedServerError, match="timeout budget is invalid"):
        listener_rows(PORT, platform_name="darwin", timeout_s=budget)


def test_default_inventory_call_keeps_the_existing_bound(monkeypatch):
    """The un-budgeted product call keeps the five second bound it already had."""
    import comsol_mcp._session_server as session_server

    seen = {}

    def fake_run(argv, **kwargs):
        seen["timeout"] = kwargs.get("timeout")

        class Done:
            returncode = 1
            stdout = ""
            stderr = ""

        return Done()

    monkeypatch.setattr(session_server.subprocess, "run", fake_run)
    assert listener_rows(PORT, platform_name="darwin") == []
    assert seen["timeout"] == 5.0


def test_child_exit_during_the_retried_inventory_is_not_adopted(tmp_path):
    factory = StandInServerFactory()

    def during_second_call(index):
        if index == 2:
            factory.children[0].exit_code = 0

    reader, inventory = trusted_reader([timeout_expired(), owned_row()],
                                       on_call=during_second_call)
    with pytest.raises(OwnedServerError, match="exited during its retried") as raised:
        run_start(build_launcher(factory, reader), tmp_path, new_session("exit-late"))
    assert len(inventory.calls) == 2
    assert raised.value.uncertain is True and raised.value.handle is not None
    assert len(factory.commands) == 1


def test_birth_change_during_the_retried_inventory_is_not_adopted(tmp_path):
    """The same pid can be recycled; the birth identity has to be read again."""
    factory = StandInServerFactory()
    reader, inventory = trusted_reader([timeout_expired(), owned_row()])
    launcher = build_launcher(factory, reader, identity=lambda _pid: {
        "alive": True, "start_epoch_ms": BIRTH_MS} if len(inventory.calls) < 2 else {
        "alive": True, "start_epoch_ms": BIRTH_MS + 250})
    # The revised candidate reads the birth identity as late as the last gate before
    # READY instead of right after the inventory returned, so a change made during the
    # retried inventory is now caught by start()'s own unconditional identity re-check.
    # Either refusal is a refusal; what must not change is that no READY is delivered.
    payloads = []
    with pytest.raises(OwnedServerError, match="identity changed") as raised:
        run_start(launcher, tmp_path, new_session("birth-late"), sink=payloads)
    assert len(inventory.calls) == 2
    assert raised.value.uncertain is True and raised.value.handle is not None
    assert raised.value.handle.endpoint is None
    assert "READY" not in [event for event, _c, _e in events_of(payloads)]
