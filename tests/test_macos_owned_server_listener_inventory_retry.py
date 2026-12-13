"""Point regressions for the owned-Server startup listener inventory on macOS.

Stand-ins are in process. The fake Server factory only writes a port file, a fake
process identity reader supplies a synthetic birth, and a fake inventory reader
records the per-call timeout budget it is handed. No COMSOL binary, real child
process, socket, listen or native action takes part. Every port, process id, birth
time, installation path and session label below is a synthetic constant with no
relationship to any real machine or trial.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import time

import pytest

from comsol_mcp._session_context import (
    CanonicalSocket, SessionRuntimeConfig, session_state_directory,
)
from comsol_mcp._session_server import (
    OwnedServerError, OwnedServerLauncher, listener_rows,
)

try:
    from comsol_mcp._session_server import budgeted_listener_reader as trusted_factory
except ImportError:  # the revision under review issued no trusted reader
    def trusted_factory(platform_name, *, inventory=None):
        """Reproduce the older self-declared convention for one red/green run.

        The superseded revision decided retry eligibility from an attribute the
        callable set on itself, so the same payloads can be replayed against it.
        """
        def read(port, timeout_s=None):
            if timeout_s is None:
                return inventory(port)
            return inventory(port, timeout_s=timeout_s)

        read.accepts_timeout_budget = True
        return read

PORT = 41501                      # synthetic
OTHER_PORT = 41777                # synthetic
PID = 424242                      # synthetic
BIRTH_MS = 1700000000000          # synthetic
_SESSION = [0]


class StandInChild:
    """Stand-in for the retained Popen handle of the task-owned Server."""

    def __init__(self, pid: int = PID):
        self.pid = pid
        self.exit_code = None

    def poll(self):
        return self.exit_code

    def wait(self, timeout=None):
        return self.exit_code

    def terminate(self):
        pass

    def kill(self):
        pass


class StandInServerFactory:
    """Creates exactly one stand-in child per call and publishes its port file."""

    def __init__(self):
        self.commands = []
        self.children = []

    def __call__(self, command, **_options):
        self.commands.append(list(command))
        child = StandInChild()
        self.children.append(child)
        self.port_file_of(command).write_text(str(PORT), encoding="ascii")
        return child

    @staticmethod
    def port_file_of(command) -> Path:
        return Path(command[command.index("-portfile") + 1])


class InventoryStandIn:
    """Fake listener inventory; records the budget of every call it receives."""

    accepts_timeout_budget = False

    def __init__(self, outcomes, sleep_s=0.0, on_call=None):
        self.outcomes = list(outcomes)
        self.sleep_s = sleep_s
        self.on_call = on_call
        self.calls = []

    def __call__(self, port, timeout_s=None):
        self.calls.append({"port": port, "timeout_s": timeout_s, "monotonic": time.monotonic()})
        if self.on_call is not None:
            self.on_call(len(self.calls))
        if self.sleep_s:
            time.sleep(self.sleep_s)
        if not self.outcomes:
            raise AssertionError("inventory called past the retry ceiling")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def trusted_reader(outcomes, sleep_s=0.0, on_call=None):
    """Wrap a stand-in inventory in the trusted reader the module issues."""
    inventory = InventoryStandIn(outcomes, sleep_s=sleep_s, on_call=on_call)
    return trusted_factory("darwin", inventory=inventory), inventory


def timeout_expired():
    return subprocess.TimeoutExpired(["/usr/sbin/lsof", "-nP", "-iTCP:" + str(PORT),
                                      "-sTCP:LISTEN", "-Fpn"], 5)


def owned_row(port=PORT):
    return [(PID, CanonicalSocket("127.0.0.1", port))]


def installation(tmp_path):
    root = tmp_path / "synthetic-installation"
    (root / "bin/servers/webbridge/conf").mkdir(parents=True, exist_ok=True)
    (root / "bin/servers/webbridge/conf/server.xml").write_text(
        '<Server><Service><Connector port="2036" address="0.0.0.0" /></Service></Server>',
        encoding="utf-8")
    launcher = root / "bin/comsol"
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher.chmod(0o755)
    return root


def runtime_for(tmp_path, session_id):
    install = installation(tmp_path)
    session_root = session_state_directory(tmp_path / "state", "project-a", session_id)
    return SessionRuntimeConfig(
        runtime_id="fixture-runtime", comsol_version="6.4.0.293",
        installation_root=install, java_executable=tmp_path / "jdk/bin/java",
        classpath=(install / "client.jar",), preferences_dir=session_root / "preferences",
        session_state_root=tmp_path / "state")


def new_session(prefix="session"):
    _SESSION[0] += 1
    return prefix + "-" + str(_SESSION[0])


def identity_reader(change_birth_after=None):
    reads = [0]

    def read(_pid):
        reads[0] += 1
        birth = BIRTH_MS
        if change_birth_after is not None and reads[0] > change_birth_after:
            birth = BIRTH_MS + 1000
        return {"alive": True, "start_epoch_ms": birth}

    return read


def build_launcher(factory, reader, identity=None, platform_name="darwin",
                   ready_timeout_s=45.0):
    return OwnedServerLauncher(
        process_factory=factory,
        process_identity_reader=identity if identity is not None else identity_reader(),
        listener_reader=reader, platform_name=platform_name,
        ready_timeout_s=ready_timeout_s, poll_interval_s=0.02)


def events_of(payloads):
    return [(p["event"], p.get("error_category"), p.get("exception_type")) for p in payloads]


def run_start(launcher, tmp_path, session_id, sink=None):
    return launcher.start(runtime_for(tmp_path, session_id), "project-a", session_id,
                          observation_sink=(sink.append if sink is not None else None))

def test_transient_inventory_timeout_recovers_without_a_second_server(tmp_path):
    factory = StandInServerFactory()
    reader, inventory = trusted_reader([timeout_expired(), owned_row()])
    payloads = []
    handle = run_start(build_launcher(factory, reader), tmp_path, new_session("recover"),
                       sink=payloads)
    assert handle.endpoint == CanonicalSocket("127.0.0.1", PORT)
    assert len(factory.commands) == 1
    assert len(inventory.calls) == 2
    assert all(call["timeout_s"] is not None for call in inventory.calls)
    assert events_of(payloads) == [("PROCESS_CREATED", None, None),
                                   ("BIRTH_OBSERVED", None, None),
                                   ("READY", None, None)]


def test_two_transient_timeouts_recover_within_the_retry_ceiling(tmp_path):
    factory = StandInServerFactory()
    reader, inventory = trusted_reader([timeout_expired()] * 2 + [owned_row()])
    handle = run_start(build_launcher(factory, reader), tmp_path, new_session("recover2"))
    assert handle.endpoint == CanonicalSocket("127.0.0.1", PORT)
    assert len(inventory.calls) == 3
    assert len(factory.commands) == 1


def test_first_inventory_call_is_also_cut_to_the_reserved_window(tmp_path):
    """The inventory may not outlast the ready deadline that start() reserved.

    The baseline hands this call a fixed five second bound, so a port published near
    the end of the ready window can still be probed past the deadline.
    """
    factory = StandInServerFactory()
    reader, inventory = trusted_reader([timeout_expired()] * 3)
    started = time.monotonic()
    with pytest.raises(OwnedServerError) as raised:
        run_start(build_launcher(factory, reader, ready_timeout_s=2.0), tmp_path,
                  new_session("firstbudget"))
    first = inventory.calls[0]
    assert first["timeout_s"] is not None
    window_at_call = 2.0 - (first["monotonic"] - started)
    assert 0.0 < first["timeout_s"] <= window_at_call + 0.05
    assert raised.value.uncertain is True and raised.value.handle is not None


def test_every_retry_budget_stays_inside_the_reserved_ready_deadline(tmp_path):
    factory = StandInServerFactory()
    reader, inventory = trusted_reader([timeout_expired()] * 3, sleep_s=0.4)
    started = time.monotonic()
    with pytest.raises(OwnedServerError) as raised:
        run_start(build_launcher(factory, reader, ready_timeout_s=3.0), tmp_path,
                  new_session("budget"))
    assert len(inventory.calls) == 3
    for call in inventory.calls:
        remaining_at_call = 3.0 - (call["monotonic"] - started)
        assert 0.0 < call["timeout_s"] <= 5.0
        assert call["timeout_s"] <= remaining_at_call + 0.05
        assert call["monotonic"] + call["timeout_s"] < started + 3.0 + 0.05
    assert raised.value.uncertain is True and raised.value.handle is not None
    assert len(factory.commands) == 1


def test_retry_is_refused_once_the_remaining_time_is_too_small(tmp_path):
    factory = StandInServerFactory()
    reader, inventory = trusted_reader([timeout_expired()] * 3, sleep_s=1.1)
    with pytest.raises(OwnedServerError) as raised:
        run_start(build_launcher(factory, reader, ready_timeout_s=1.6), tmp_path,
                  new_session("notime"))
    assert len(inventory.calls) == 1
    assert raised.value.uncertain is True and raised.value.handle is not None
    assert len(factory.commands) == 1


def test_child_that_exits_after_the_timeout_is_not_retried(tmp_path):
    factory = StandInServerFactory()

    def after_first_call(index):
        if index == 1:
            factory.children[0].exit_code = 0

    reader, inventory = trusted_reader([timeout_expired()] * 3, on_call=after_first_call)
    payloads = []
    with pytest.raises(OwnedServerError) as raised:
        run_start(build_launcher(factory, reader), tmp_path, new_session("exiting"),
                  sink=payloads)
    assert len(inventory.calls) == 1
    assert raised.value.uncertain is True
    assert events_of(payloads)[-1][0] == "EXIT_OBSERVED"
