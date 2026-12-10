"""Dual-service Bootstrap lifecycle: primary RESTRICTED + companion UNRESTRICTED.

The companion (broker) service is installed by the same original Bootstrap owner
only after every original writer has closed (static runtime read pins) and while
both services stay start-blocked.  Restore strictly re-proves and removes the
companion through the same owner before any primary SCM or install-tree
deletion.  SOFTWARE_ONLY fixtures: no host SDK call and no native acceptance.
"""
from __future__ import annotations

import pytest

from comsol_mcp import _windows_host_bootstrap as b
from tests.test_windows_host_bootstrap import PREFIX, SERVICE_SID, intent_doc, raw_sd
from tests.test_windows_host_bootstrap_companion import (
    COMPANION, COMPANION_SID, CONFIG_BYTES, CONFIG_RELATIVE, DualFake, companion_doc,
)


class DualServiceFake(DualFake):
    """Same dual-service SCM model, naming each destructive DeleteService."""

    def _delete_service(self, arg):
        self.calls.append(("DeleteService", self.handle_name[arg.value]))
        self.pending_delete.add(self.handle_name[arg.value])
        return self.fault("DeleteService", 1)


@pytest.fixture(autouse=True)
def software_retention(monkeypatch):
    monkeypatch.setattr(b, "_retained", [])
    monkeypatch.setattr(b, "_retained_companions", [])


def dual_environment():
    doc, source = intent_doc()
    source[CONFIG_RELATIVE] = CONFIG_BYTES
    doc["files"] = list(doc["files"]) + [
        {"path": CONFIG_RELATIVE, "size": len(CONFIG_BYTES),
         "sha256": b.digest(CONFIG_BYTES), "role": "runtime"}]
    plan = b.parse_plan(b.canonical(doc))
    backend = DualServiceFake(source, {plan.service_name: SERVICE_SID, COMPANION: COMPANION_SID})
    return plan, backend


def installed_dual(*, through_handoff=True):
    plan, backend = dual_environment()
    original = b.Bootstrap(plan, backend, seal=b._TEST_SEAL)
    original.prepare()
    original.apply(approved_plan_sha256=plan.sha256)
    if through_handoff:
        original.handoff_runtime()
    return original, plan, backend


def install_companion(original, plan, **doc_changes):
    doc = companion_doc(plan, **doc_changes)
    raw = b.canonical(doc)
    return original.install_companion(raw, approved_companion_sha256=b.digest(raw)), doc


def test_companion_config_is_a_pinned_owned_plan_file():
    plan, _ = dual_environment()
    row = next(f for f in plan.files if f.path == CONFIG_RELATIVE)
    assert (row.size, row.sha256) == (len(CONFIG_BYTES), b.digest(CONFIG_BYTES))
    assert plan.destination(CONFIG_RELATIVE) == PREFIX + "\\profiles\\broker-config.json"


def test_dual_lifecycle_installs_after_writer_close_and_restores_both_first():
    original, plan, backend = installed_dual()
    assert original.state == "RUNTIME_READ_PINNED_START_BLOCKED"
    report, doc = install_companion(original, plan)
    assert original.state == "COMPANION_INSTALLED_START_BLOCKED"
    assert report["service_sid"] == COMPANION_SID and report["sid_type"] == 1
    assert report["primary_sid_type"] == 3
    companion = backend.services[COMPANION]
    assert (companion["sid_type"], companion["account"]) == (1, "LocalSystem")
    assert companion["binary"] == doc["quoted_command_line"]
    assert companion["display"] == doc["display_name"]
    assert companion["raw_sd"] == raw_sd(False, service=True, service_sid=SERVICE_SID)
    primary = backend.services[plan.service_name]
    assert primary["sid_type"] == 3
    assert [c for c in backend.calls if c[0] == "CreateServiceW" and c[1] == COMPANION] == [
        ("CreateServiceW", COMPANION, 0xF000F, 16, 3, 1, doc["quoted_command_line"], "LocalSystem")]
    assert not any("StartService" in str(c[0]) or "ControlService" in str(c[0]) for c in backend.calls)

    result = original.restore()
    assert result["state"] == "RESTORED"
    assert backend.services == {} and backend.absent(PREFIX)
    deletes = [c for c in backend.calls if c[0] in {"DeleteService", "SetFileInformationByHandle"}]
    assert deletes[0] == ("DeleteService", COMPANION)
    assert deletes[1] == ("DeleteService", plan.service_name)
    first_tree_delete = next(i for i, c in enumerate(deletes) if c[0] == "SetFileInformationByHandle")
    assert first_tree_delete > 1
    assert b.retained_bootstrap_owners() == () and b.retained_companion_owners() == ()


def test_companion_install_gate_and_exact_approval():
    original, plan, backend = installed_dual(through_handoff=False)
    with pytest.raises(b.BootstrapError) as caught:
        install_companion(original, plan)
    assert caught.value.code == "ORIGINAL_OWNER"
    original.handoff_runtime()
    doc = companion_doc(plan)
    raw = b.canonical(doc)
    with pytest.raises(b.BootstrapError) as refused:
        original.install_companion(raw, approved_companion_sha256="0" * 64)
    assert refused.value.code == "LOCAL_APPROVAL_REQUIRED"
    assert COMPANION not in backend.services
    install_companion(original, plan)
    with pytest.raises(b.BootstrapError) as again:
        original.install_companion(raw, approved_companion_sha256=b.digest(raw))
    assert again.value.code == "COMPANION_NO_REPEAT"
    assert original.restore()["state"] == "RESTORED"


def test_refused_companion_prepare_leaves_the_full_original_restore():
    original, plan, backend = installed_dual()
    with pytest.raises(b.BootstrapError) as caught:
        install_companion(original, plan, config_sha256="2" * 64)
    assert caught.value.code == "COMPANION_FILE_PIN"
    assert COMPANION not in backend.services
    assert original.state == "RUNTIME_READ_PINNED_START_BLOCKED"
    assert original.restore()["state"] == "RESTORED"
    assert backend.services == {} and backend.absent(PREFIX)


@pytest.mark.parametrize("mutation", ["companion_sd", "companion_binary", "companion_sid_type",
                                       "companion_running", "primary_sid_type", "primary_binary"])
def test_dual_restore_refuses_identity_drift_and_preserves_everything(mutation):
    original, plan, backend = installed_dual()
    install_companion(original, plan)
    companion, primary = backend.services[COMPANION], backend.services[plan.service_name]
    if mutation == "companion_sd":
        companion["raw_sd"] = raw_sd(False, service=True, broad=True)
    elif mutation == "companion_binary":
        companion["binary"] = companion["binary"] + " extra"
    elif mutation == "companion_sid_type":
        companion["sid_type"] = 0
    elif mutation == "companion_running":
        companion["state"], companion["pid"] = 4, 4242
        companion["status"] = (companion["status"][0], 4, 0, 0, 0, 0, 0, 4242, 0)
    elif mutation == "primary_sid_type":
        primary["sid_type"] = 0
    else:
        primary["binary"] = "cmd /c notepad"
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code in {"SERVICE_DRIFT", "COMPANION_SERVICE_DRIFT", "COMPANION_SERVICE_SID",
                                 "PRIMARY_NOT_RESTRICTED", "PRIMARY_SERVICE_DRIFT"}
    assert COMPANION in backend.services and plan.service_name in backend.services
    assert not [c for c in backend.calls if c[0] in {"DeleteService", "SetFileInformationByHandle"}]
    assert not backend.pending_delete


def test_dual_restore_tolerates_runtime_status_counters_on_both_services():
    original, plan, backend = installed_dual()
    install_companion(original, plan)
    for row in (backend.services[COMPANION], backend.services[plan.service_name]):
        row["status"] = (row["status"][0], 1, 0, 5, 7, 1, 2500, 0, 0)
    assert original.restore()["state"] == "RESTORED"
    assert backend.services == {} and backend.absent(PREFIX)
