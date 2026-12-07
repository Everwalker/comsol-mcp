"""W15 review fix: one retained live-C loopback reader under a bounded read budget.

The durable plan/admission/journal/receipt chain is the real software host
sequence from tests/test_windows_w15_loopback.py; only the machine-wide
exemption list is emulated, exactly as that suite and the exemption owner's
offline cases emulate it. The reader-holder reuse, per-attempt budget charging
(including failures), cap refusal before any Firewallapi access, the concurrent
cap boundary and the non-Windows no-call boundary are pinned here. Nothing here
is native Windows acceptance: the returned native arrays are never
CoTaskMemFree'd in production, so the budget bounds this live C's retained
reader growth over one qualification, not native memory machine-wide.
"""
from __future__ import annotations

import os
import threading
from types import SimpleNamespace as NS

import pytest

from comsol_mcp import _windows_loopback_exemption as loopback
from comsol_mcp import _windows_t037_qualification_run as qualification
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._windows_loopback_exemption import LoopbackApiError

from tests.test_windows_service_sid_controller import dispatch
from tests.test_windows_w15_loopback import environment


@pytest.fixture(autouse=True)
def _host_can_hold_an_exemption(monkeypatch):
    """Every case here models a Windows host unless it restores the real predicate."""
    monkeypatch.setattr(qualification, "loopback_state_is_observable", lambda: True)


def _live_c_bound_to(daemon, profile):
    """A live C whose only loopback input is the real durable journal."""
    live = qualification.OriginalLiveC.__new__(qualification.OriginalLiveC)
    live.profile = profile
    live.loopback_observation = None
    live.operation = NS(enrollment=NS(daemon=daemon))
    return live


class _CountingApi:
    """Emulated Firewallapi reader counting construction and native read attempts."""

    def __init__(self, host, instances, rendezvous=None):
        self.host = host
        self.rendezvous = rendezvous
        self.native_reads = 0
        self.fail_reads = False
        instances.append(self)

    def read(self):
        self.native_reads += 1
        if self.rendezvous is not None:
            self.rendezvous.wait(timeout=30.0)
        if self.fail_reads:
            raise LoopbackApiError("HOST_CHANGE_LOOPBACK_NATIVE_SHAPE",
                                   "the emulated native read failed")
        return [dict(item) for item in self.host.state]

    def write(self, entries):
        raise AssertionError("the live re-observation must never write the exemption list")


def _patch_native_api(monkeypatch, host, instances, rendezvous=None):
    monkeypatch.setattr(loopback, "FirewallapiLoopbackApi",
                        lambda: _CountingApi(host, instances, rendezvous=rendezvous))


def _applied_environment(tmp_path, monkeypatch, request):
    """The real software apply sequence, so the durable leaf exists exactly once."""
    env = environment(tmp_path, monkeypatch)
    request.addfinalizer(env[5].close)  # the -W error run must not GC an open store
    applied = dispatch(env)
    assert "error" not in applied, repr(applied.get("error"))
    return env


def test_the_live_c_reuses_one_retained_reader_and_native_api(tmp_path, monkeypatch, request):
    """One reader and one Firewallapi binding per live C, reused across re-reads."""
    _, _, _, _, host, _, _, _, _, daemon, wrapper = _applied_environment(tmp_path, monkeypatch, request)
    instances = []
    _patch_native_api(monkeypatch, host, instances)
    live = _live_c_bound_to(daemon, wrapper)
    live._check_owned_loopback()
    reader = live.loopback_reader
    api = reader._loopback_native_api
    assert live.loopback_observation["state"] == "MATCHED"
    live._check_owned_loopback()
    live._check_owned_loopback()
    assert live.loopback_reader is reader
    assert live.loopback_reader._loopback_native_api is api
    assert len(instances) == 1 and api.native_reads == 3
    assert live.live_loopback_reads == 3
    # A second live C keeps its own reader; nothing is shared or silently replaced.
    second = _live_c_bound_to(daemon, wrapper)
    second._check_owned_loopback()
    assert second.loopback_reader is not reader
    assert second.loopback_reader._loopback_native_api is instances[1]
    assert instances[1].native_reads == 1


def test_a_failed_live_read_is_still_charged_on_the_retained_reader(tmp_path, monkeypatch, request):
    """Failures consume budget on the same reader: no free retries, no new API."""
    _, _, _, _, host, _, _, _, _, daemon, wrapper = _applied_environment(tmp_path, monkeypatch, request)
    instances = []
    _patch_native_api(monkeypatch, host, instances)
    live = _live_c_bound_to(daemon, wrapper)
    live._check_owned_loopback()  # the one charged successful read
    assert live.live_loopback_reads == 1
    instances[0].fail_reads = True
    for attempts in range(2, 5):
        with pytest.raises(ExecutionContractError) as refused:
            live._check_owned_loopback()
        assert "cannot be re-read" in str(refused.value)
        assert refused.value.code == "T037_QUALIFICATION_UNVERIFIED"
        assert live.live_loopback_reads == attempts
    assert len(instances) == 1 and instances[0].native_reads == 4


def test_a_failed_native_binding_is_a_charged_failed_attempt(tmp_path, monkeypatch, request):
    """The bind failure charges the budget and refuses; it is never retried free."""
    _, _, _, _, host, _, _, _, _, daemon, wrapper = _applied_environment(tmp_path, monkeypatch, request)

    def unloadable():
        raise LoopbackApiError("HOST_CHANGE_LOOPBACK_LIBRARY_UNAVAILABLE",
                               "the emulated Firewallapi.dll load failed")

    monkeypatch.setattr(loopback, "FirewallapiLoopbackApi", unloadable)
    live = _live_c_bound_to(daemon, wrapper)
    with pytest.raises(ExecutionContractError) as refused:
        live._check_owned_loopback()
    assert "cannot be re-read" in str(refused.value)
    assert live.live_loopback_reads == 1
    assert live.loopback_reader._loopback_native_api is None


def test_the_exhausted_cap_refuses_before_any_api_access(tmp_path, monkeypatch, request):
    """At the cap, no Firewallapi construction and no read happen at all."""
    _, _, _, _, host, _, _, _, _, daemon, wrapper = _applied_environment(tmp_path, monkeypatch, request)
    instances = []
    _patch_native_api(monkeypatch, host, instances)
    live = _live_c_bound_to(daemon, wrapper)
    live.live_loopback_reads = qualification._LOOPBACK_READ_BUDGET
    with pytest.raises(ExecutionContractError) as refused:
        live._check_owned_loopback()
    assert "budget exhausted" in str(refused.value)
    assert refused.value.code == "T037_QUALIFICATION_UNVERIFIED"
    assert instances == []
    assert live.loopback_reader._loopback_native_api is None
    assert live.live_loopback_reads == qualification._LOOPBACK_READ_BUDGET


def test_the_cap_holds_across_concurrent_live_checks(tmp_path, monkeypatch, request):
    """Concurrent re-reads of one live C share one atomic gate on the retained reader."""
    _, _, _, _, host, _, _, _, _, daemon, wrapper = _applied_environment(tmp_path, monkeypatch, request)
    admitted, concurrent = 3, 8
    instances = []
    rendezvous = threading.Barrier(admitted, timeout=30.0)
    _patch_native_api(monkeypatch, host, instances, rendezvous=rendezvous)
    live = _live_c_bound_to(daemon, wrapper)
    live.live_loopback_reads = qualification._LOOPBACK_READ_BUDGET - admitted
    results = []
    results_lock = threading.Lock()

    def observe():
        try:
            live._check_owned_loopback()
            outcome = "MATCHED"
        except ExecutionContractError as error:
            outcome = f"{error.code}:{error}"
        with results_lock:
            results.append(outcome)

    threads = [threading.Thread(target=observe) for _ in range(concurrent)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30.0)
    assert not any(thread.is_alive() for thread in threads)
    matched = [outcome for outcome in results if outcome == "MATCHED"]
    exhausted = [outcome for outcome in results if "budget exhausted" in outcome]
    assert len(results) == concurrent
    assert len(matched) == admitted
    assert len(exhausted) == concurrent - admitted
    assert all(outcome.startswith("T037_QUALIFICATION_UNVERIFIED:") for outcome in exhausted)
    assert live.live_loopback_reads == qualification._LOOPBACK_READ_BUDGET
    # Exactly one binding served the admitted attempts; each admitted thread read once.
    assert len(instances) == 1 and instances[0].native_reads == admitted


def test_a_non_windows_host_makes_no_exemption_call_and_charges_nothing(tmp_path, monkeypatch, request):
    """Off Windows the real predicate short-circuits before the reader or budget."""
    if os.name == "nt":
        pytest.skip("this host can hold exemptions, so the no-call boundary is not testable here")
    monkeypatch.setattr(qualification, "loopback_state_is_observable", lambda: os.name == "nt")
    _, _, _, _, host, _, _, _, _, daemon, wrapper = _applied_environment(tmp_path, monkeypatch, request)
    instances = []
    _patch_native_api(monkeypatch, host, instances)
    live = _live_c_bound_to(daemon, wrapper)
    live._check_owned_loopback()
    assert live.loopback_observation == {"state": "NOT_APPLICABLE_NON_WINDOWS_HOST",
                                        "host_os": os.name}
    assert instances == []
    assert getattr(live, "loopback_reader", None) is None
    assert getattr(live, "live_loopback_reads", 0) == 0


def test_a_replaced_rebound_or_software_reader_refuses_before_any_api_access(tmp_path, monkeypatch, request):
    """The retained reader is identity-bound: swap, rebind or software mode all refuse."""
    _, _, _, _, host, _, _, _, _, daemon, wrapper = _applied_environment(tmp_path, monkeypatch, request)
    instances = []
    _patch_native_api(monkeypatch, host, instances)

    replaced = _live_c_bound_to(daemon, wrapper)
    replaced._check_owned_loopback()
    replaced.loopback_reader = NS(software_only=False, _loopback_native_api=None)
    with pytest.raises(ExecutionContractError) as swapped:
        replaced._check_owned_loopback()
    assert "was replaced" in str(swapped.value)

    removed = _live_c_bound_to(daemon, wrapper)
    removed._check_owned_loopback()
    removed.loopback_reader = None
    with pytest.raises(ExecutionContractError) as missing:
        removed._check_owned_loopback()
    assert "was replaced" in str(missing.value)

    rebound = _live_c_bound_to(daemon, wrapper)
    rebound._check_owned_loopback()
    # The same daemon and journal, but a different operation object: the reader
    # was created for one original operation and may not ride a rebind.
    rebound.operation = NS(enrollment=NS(daemon=daemon))
    with pytest.raises(ExecutionContractError) as rebounded:
        rebound._check_owned_loopback()
    assert "no longer bound" in str(rebounded.value)

    superseded = _live_c_bound_to(daemon, wrapper)
    superseded._check_owned_loopback()
    superseded.operation.live_c = object()  # no longer the original live C of its operation
    with pytest.raises(ExecutionContractError) as outlived:
        superseded._check_owned_loopback()
    assert "no longer bound" in str(outlived.value)

    software = _live_c_bound_to(daemon, wrapper)
    software._check_owned_loopback()
    software.loopback_reader.software_only = True  # no software bypass on an actual Windows host
    with pytest.raises(ExecutionContractError) as bypassed:
        software._check_owned_loopback()
    assert "no longer bound" in str(bypassed.value)

    # Every refusal above happened before any Firewallapi construction or read.
    assert len(instances) == 5 and all(api.native_reads == 1 for api in instances)
