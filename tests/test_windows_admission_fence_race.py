"""Software-only regression for the child-admission close/drain race."""

import threading
import re

from comsol_mcp import _windows_t037_privileged_broker as broker
from comsol_mcp import _windows_bootstrap_service_quiescence as quiescence
from comsol_mcp import _windows_host_bootstrap as bootstrap


def test_admission_source_path_matches_the_bootstrap_inventory_format():
    path = "python312/tools/Lib/site-packages/comsol_mcp/_windows_service_admission.py"
    assert bootstrap._relative(path) == path
    assert re.fullmatch(quiescence.BARRIER_SOURCE_PATTERN, path)
    assert quiescence.valid_barrier_source(path)
    assert not re.fullmatch(quiescence.BARRIER_SOURCE_PATTERN, path.replace("/", "\\"))
    assert not quiescence.valid_barrier_source("../foreign.py")
    assert not quiescence.valid_barrier_source("folder/../foreign.py")


def test_gate_acl_uses_documented_event_rights():
    synchronize = 0x00100000
    modify_state = 0x00000002
    assert quiescence.GATE_SERVICE_MASKS == {
        "admit": synchronize, "report": modify_state,
        "close": synchronize, "drained": modify_state,
    }
    assert quiescence.GATE_HOST_MASKS == {
        "admit": modify_state, "report": synchronize,
        "close": modify_state, "drained": synchronize,
    }


def test_drain_acknowledgement_prevents_a_late_birth_ticket():
    """A birth paused after reading CLOSE must not run after DRAINED."""
    observed_open = threading.Event()
    release_observation = threading.Event()
    child_thread_id = []

    class GateApi:
        def wait(self, handle, _timeout):
            if handle == "admit":
                return 0
            if handle == "close" and threading.get_ident() == child_thread_id[0]:
                observed_open.set()
                assert release_observation.wait(5)
                return 258  # that thread's earlier observation was not signaled
            assert handle == "close"
            return 0  # the owner has since signaled CLOSE

        def set_event(self, handle):
            assert handle == "drained"
            return True

    gate = object.__new__(broker.BrokerBirthAdmissionBarrier)
    gate.api = GateApi()
    gate.handles = {"admit": "admit", "close": "close", "drained": "drained"}
    gate.pinned = True
    gate.frozen = False
    gate.drained_acknowledged = False
    gate.protocol = "test"
    gate._fence = None
    gate._tickets = set()
    gate._next_ticket = 0
    gate._lock = threading.RLock()
    gate._drain_ack_state = None
    gate._drain_ack_cause = None
    gate._drain_ack_condition = threading.Condition(gate._lock)
    result = {}

    def start_birth():
        child_thread_id.append(threading.get_ident())
        try:
            result["ticket"] = gate.begin_birth()
        except Exception as error:
            result["error"] = error

    thread = threading.Thread(target=start_birth)
    thread.start()
    try:
        assert observed_open.wait(5)
        assert gate.freeze_and_drain(limit_s=1)["drained"] is True
    finally:
        release_observation.set()
        thread.join(5)
    assert not thread.is_alive()
    assert "ticket" not in result
    assert isinstance(result.get("error"), broker.WindowsBrokerRefusedError)
    assert gate.inflight() == 0
