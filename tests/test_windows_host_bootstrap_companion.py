"""Companion (broker) SCM service lifecycle in the software bootstrap model.

The companion service is created, pinned and removed by CompanionServiceInstaller
only; the primary service stays pinned RESTRICTED (sid_type 3) and is read, never
mutated. SOFTWARE_ONLY fixtures: no host SDK call, no plan of this host and no
native acceptance.
"""
from __future__ import annotations

import hashlib
import ntpath

import pytest

from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp._windows_t037_native import canonical_security_descriptor_sha256
from tests.test_windows_host_bootstrap import (
    FakeWindows, PREFIX, SERVICE_SID, SOURCE, intent_doc, policy_sd, raw_sd)

COMPANION = "ComsolMCP_broker"
COMPANION_SID = "S-1-5-80-9-8-7-6-5"
BINARY_RELATIVE = "python312/tools/python.exe"
CONFIG_RELATIVE = "profiles/broker-config.json"
CONFIG_BYTES = b'{"schema":"comsol-mcp.windows-host-broker-config/1"}'
BROKER_MODULE = "comsol_mcp._windows_t037_privileged_broker"


class DualFake(FakeWindows):
    """Software SCM holding both the primary and the companion service object."""

    create_companion_service = b._Windows.create_companion_service
    check_companion_initial = b._Windows.check_companion_initial
    read_service_image = b._Windows.read_service_image

    def __init__(self, source, sids):
        super().__init__(source)
        self.services, self.sids = {}, sids
        self.handle_name, self.pending_delete, self.service_delete_stall = {}, set(), 0

    def _open_service(self, manager, name, access):
        self.calls.append(("OpenServiceW", name, access))
        if name not in self.services:
            self.error = 1060
            return 0
        slot = self.handle("service", self.services[name])
        self.handle_name[slot] = name
        return slot

    def _create_service(self, manager, name, display, access, kind, start, error, binary,
                        group, tag, deps, account, password):
        self.calls.append(("CreateServiceW", name, access, kind, start, error, binary, account))
        assert name not in self.services and group is tag is deps is password is None
        self.services[name] = service_row(binary, display, 0, start, kind, account)
        slot = self.handle("service", self.services[name])
        self.handle_name[slot] = name
        return self.fault("CreateServiceW", slot)

    def _delete_service(self, arg):
        self.calls.append(("DeleteService",))
        self.pending_delete.add(self.handle_name[arg.value])
        return self.fault("DeleteService", 1)

    def _close(self, arg):
        self.calls.append(("close", arg.value))
        kind, value, closed, *tail = self.handles[arg.value]
        assert not closed
        self.handles[arg.value][2] = True
        self.file_opens.pop(arg.value, None)
        if kind == "file" and tail:
            del self.tree[value]
        name = self.handle_name.get(arg.value)
        if kind == "service" and name in self.pending_delete:
            if self.service_delete_stall > 0:
                self.service_delete_stall -= 1
            elif not any(k == "service" and not c and self.handle_name.get(slot) == name
                         for slot, (k, _, c, *_ ) in self.handles.items()):
                self.pending_delete.discard(name)
                del self.services[name]
        return self.fault("close", self.close_values.get(arg.value, 1))

    def lookup_service_sid(self, name):
        return self.sids[name]


def service_row(binary, display, sid_type, start_type=3, service_type=16, account="LocalSystem",
                state=1, pid=0, sd=None):
    return dict(service_type=service_type, start_type=start_type, error_control=1, binary=binary,
                group="", tag=0, dependencies=(), account=account, display=display, state=state,
                pid=pid, status=(service_type, state, 0, 0, 0, 0, 0, pid, 0),
                raw_sd=raw_sd(service=True) if sd is None else sd, sid_type=sid_type,
                privileges=(), failure_actions=(0, "", "", ()), failure_flag=False, dependents=())


def add_node(backend, path, directory, data=b""):
    parent = ntpath.dirname(path)
    if parent != path and parent not in backend.tree:
        add_node(backend, parent, True)
    backend.add(path, directory, data, raw_sd(True, service_sid=SERVICE_SID) if directory
                else raw_sd(False, service_sid=SERVICE_SID))


def environment(primary_sid_type=3, companion_exists=False, config_bytes=CONFIG_BYTES):
    doc, source = intent_doc()
    plan = b.parse_plan(b.canonical(doc))
    backend = DualFake(source, {plan.service_name: SERVICE_SID, COMPANION: COMPANION_SID})
    for row in plan.files:
        add_node(backend, plan.destination(row.path), False, source[row.path])
    add_node(backend, plan.destination("profiles"), True)
    add_node(backend, plan.destination(CONFIG_RELATIVE), False, config_bytes)
    backend.services[plan.service_name] = service_row(plan.command_line, plan.service_name,
                                                      primary_sid_type)
    if companion_exists:
        backend.services[COMPANION] = service_row("C:\\evil\\broker.exe", COMPANION, 0)
    return plan, backend


def file_sd_sha256():
    return canonical_security_descriptor_sha256(raw_sd(False, service_sid=SERVICE_SID))


def companion_doc(plan, **changes):
    binary, config = plan.destination(BINARY_RELATIVE), plan.destination(CONFIG_RELATIVE)
    argv = [binary, "-B", "-I", "-m", BROKER_MODULE, config]
    row = next(f for f in plan.files if f.path == BINARY_RELATIVE)
    doc = {"schema": b.COMPANION_INTENT_SCHEMA, "service_name": COMPANION,
           "display_name": "Comsol MCP broker", "primary_service_name": plan.service_name,
           "primary_service_sid": SERVICE_SID, "service_sid": COMPANION_SID,
           "binary_relative": BINARY_RELATIVE, "config_relative": CONFIG_RELATIVE,
           "argv": argv, "quoted_command_line": b.subprocess.list2cmdline(argv), "start_type": 3,
           "service_sid_type": b.COMPANION_SID_TYPE, "binary_sha256": row.sha256,
           "binary_size": row.size, "binary_security_sha256": file_sd_sha256(),
           "config_sha256": hashlib.sha256(CONFIG_BYTES).hexdigest(), "config_size": len(CONFIG_BYTES),
           "config_security_sha256": file_sd_sha256(),
           "service_security_sha256": canonical_security_descriptor_sha256(
               raw_sd(False, service=True, service_sid=SERVICE_SID))}
    doc.update(changes)
    return doc


def owner_of(plan, backend, doc=None):
    intent = b.parse_companion_plan(b.canonical(doc or companion_doc(plan)), plan)
    return b.CompanionServiceInstaller(intent, plan, backend, seal=b._TEST_SEAL), intent


def test_companion_service_acl_permits_only_primary_query_rights():
    def descriptor(extra_rights):
        return policy_sd(b.SY, b.BA, [(0, 0, 0xF01FF, b.SY),
                                      (0, 0, 0xF01FF, b.BA),
                                      (0, 0, 0x20005 | extra_rights, SERVICE_SID)])

    b.check_security(descriptor(0), service=True, service_sid=SERVICE_SID)
    for forbidden in (0x2, 0x10, 0x20):  # CHANGE_CONFIG, START, STOP
        with pytest.raises(b.BootstrapError):
            b.check_security(descriptor(forbidden), service=True, service_sid=SERVICE_SID)


@pytest.mark.parametrize("kind", ["alternate_module", "python_code", "extra_argument", "boolean_sid", "no_isolation"])
def test_companion_plan_requires_the_exact_broker_entrypoint_and_integer_sid_type(kind):
    plan, _backend = environment()
    doc = companion_doc(plan)
    if kind == "alternate_module":
        doc["argv"][4] = "some.other.module"
    elif kind == "python_code":
        doc["argv"][3:5] = ["-c", "pass"]
    elif kind == "extra_argument":
        doc["argv"].append("extra")
    elif kind == "no_isolation":
        doc["argv"].remove("-I")
    else:
        doc["service_sid_type"] = True
    doc["quoted_command_line"] = b.subprocess.list2cmdline(doc["argv"])
    with pytest.raises(b.BootstrapError):
        b.parse_companion_plan(b.canonical(doc), plan)


@pytest.fixture(autouse=True)
def software_retention(monkeypatch):
    monkeypatch.setattr(b, "_retained_companions", [])


def test_installed_companion_is_created_pinned_and_removed():
    plan, backend = environment()
    installer, intent = owner_of(plan, backend)
    prepared = installer.prepare()
    assert prepared["primary_sid_type"] == 3 and installer.state == "PREPARED"
    applied = installer.apply()
    row = backend.services[COMPANION]
    assert applied["sid_type"] == 1 and applied["primary_sid_type"] == 3
    assert row["sid_type"] == 1 and row["account"] == "LocalSystem"
    assert row["binary"] == intent.command_line and row["display"] == "Comsol MCP broker"
    assert row["start_type"] == 3 and row["service_type"] == 16 and row["error_control"] == 1
    assert row["raw_sd"] == raw_sd(False, service=True, service_sid=SERVICE_SID)
    assert installer.service_sid == COMPANION_SID
    assert backend.services[plan.service_name]["sid_type"] == 3
    assert [c for c in backend.calls if c[0] == "CreateServiceW"] == [
        ("CreateServiceW", COMPANION, 0xF000F, 16, 3, 1, intent.command_line, "LocalSystem")]
    assert not any("StartService" in str(c[0]) or "ControlService" in str(c[0]) for c in backend.calls)
    restored = installer.restore()
    assert restored["state"] == "RESTORED" and restored["primary_sid_type"] == 3
    assert COMPANION not in backend.services and plan.service_name in backend.services
    assert backend.services[plan.service_name]["sid_type"] == 3
    assert [c for c in backend.calls if c[0] == "DeleteService"] == [("DeleteService",)]
    assert b.retained_companion_owners() == ()


def test_runtime_status_counters_only_are_tolerated_on_redress():
    plan, backend = environment()
    installer, _ = owner_of(plan, backend)
    installer.prepare()
    installer.apply()
    row = backend.services[COMPANION]
    row["status"] = (row["status"][0], 1, 0, 5, 0, 1, 2500, 0, 0)
    assert installer.restore()["state"] == "RESTORED"


@pytest.mark.parametrize("mutation", ["controls", "state_running", "pid", "dependents", "raw_sd",
                                       "binary", "sid_type_lost"])
def test_companion_identity_or_live_state_drift_fails_closed(mutation):
    plan, backend = environment()
    installer, _ = owner_of(plan, backend)
    installer.prepare()
    installer.apply()
    row = backend.services[COMPANION]
    if mutation == "controls":
        row["status"] = (row["status"][0], 1, 1, 0, 0, 0, 0, 0, 0)
    elif mutation == "state_running":
        row["state"], row["pid"] = 4, 4242
        row["status"] = (row["status"][0], 4, 0, 0, 0, 0, 0, 4242, 0)
    elif mutation == "pid":
        row["status"] = (row["status"][0], 1, 0, 0, 0, 0, 0, 4242, 0)
    elif mutation == "dependents":
        row["dependents"] = (("child", "child display", (16, 1, 0, 0, 0, 0, 0, 0, 0)),)
    elif mutation == "raw_sd":
        row["raw_sd"] = raw_sd(False, service=True, broad=True)
    elif mutation == "binary":
        row["binary"] = row["binary"] + " extra"
    else:
        row["sid_type"] = 0
    with pytest.raises(b.BootstrapError) as caught:
        installer.restore()
    assert caught.value.code in {"COMPANION_SERVICE_DRIFT", "COMPANION_RESTORE_COMPARE_UNKNOWN"}
    assert COMPANION in backend.services and installer.state in {"UNKNOWN", "INSTALLED_STOPPED"}


@pytest.mark.parametrize("mutation", ["primary_sid_type", "primary_raw_sd", "primary_binary"])
def test_primary_service_must_stay_the_exact_pinned_restricted_service(mutation):
    plan, backend = environment()
    installer, _ = owner_of(plan, backend)
    installer.prepare()
    installer.apply()
    row = backend.services[plan.service_name]
    if mutation == "primary_sid_type":
        row["sid_type"] = 0
    elif mutation == "primary_raw_sd":
        row["raw_sd"] = raw_sd(False, service=True, broad=True)
    else:
        row["binary"] = "cmd /c notepad"
    with pytest.raises(b.BootstrapError) as caught:
        installer.restore()
    assert caught.value.code in {"PRIMARY_NOT_RESTRICTED", "PRIMARY_SERVICE_DRIFT",
                                 "COMPANION_RESTORE_COMPARE_UNKNOWN"}
    assert COMPANION in backend.services  # never auto-rolled back


def test_prepare_refuses_existing_companion_and_unpinned_primary():
    plan, backend = environment(companion_exists=True)
    installer, _ = owner_of(plan, backend)
    with pytest.raises(b.BootstrapError) as caught:
        installer.prepare()
    assert caught.value.code == "COMPANION_EXISTS"
    assert not any(c[0] == "CreateServiceW" for c in backend.calls)
    plan, backend = environment(primary_sid_type=0)
    installer, _ = owner_of(plan, backend)
    with pytest.raises(b.BootstrapError) as caught:
        installer.prepare()
    assert caught.value.code == "PRIMARY_NOT_RESTRICTED"
    assert backend.services[plan.service_name]["sid_type"] == 0


def test_prepare_and_apply_repinned_the_companion_files():
    plan, backend = environment()
    installer, _ = owner_of(plan, backend)
    installer.prepare()
    backend.tree[plan.destination(CONFIG_RELATIVE)]["data"] = b'{"schema":"tampered"}'
    with pytest.raises(b.BootstrapError) as caught:
        installer.apply()
    assert caught.value.code == "COMPANION_FILE_PIN"
    assert not any(c[0] == "CreateServiceW" for c in backend.calls)
    assert COMPANION not in backend.services
    plan, backend = environment()
    installer, _ = owner_of(plan, backend)
    installer.prepare()
    backend.tree[plan.destination(BINARY_RELATIVE)]["sd"] = raw_sd(False, service_sid=SERVICE_SID,
                                                                   broad=True)
    with pytest.raises(b.BootstrapError) as caught:
        installer.apply()
    assert caught.value.code in {"COMPANION_FILE_PIN", "SD_POLICY"}
    assert COMPANION not in backend.services


@pytest.mark.parametrize("forged", ["service_sid", "binary_sha", "binary_size", "binary_relative",
                                    "config_relative"])
def test_forged_companion_pins_are_refused(forged):
    plan, backend = environment()
    doc = companion_doc(plan)
    if forged == "service_sid":
        doc["service_sid"] = SERVICE_SID
    elif forged == "binary_sha":
        doc["binary_sha256"] = "1" * 64
    elif forged == "binary_size":
        doc["binary_size"] = doc["binary_size"] + 1
    elif forged == "binary_relative":
        doc["binary_relative"] = "python312/tools/python312.dll"
    else:
        doc["config_relative"] = "materials/offline.zip"
    with pytest.raises(b.BootstrapError):
        b.parse_companion_plan(b.canonical(doc), plan)


@pytest.mark.parametrize("forged", ["argv_binary", "argv_config", "argv_secret", "argv_raw",
                                    "quoted", "name_collision", "same_sid", "start_type",
                                    "sid_type", "schema", "extra_field", "missing_field",
                                    "primary_name"])
def test_closed_companion_plan_refuses_forged_or_ambiguous_identity(forged):
    doc, _ = intent_doc()
    plan = b.parse_plan(b.canonical(doc))
    doc = companion_doc(plan)
    if forged == "argv_binary":
        doc["argv"] = ["C:\\Windows\\python.exe"] + doc["argv"][1:]
    elif forged == "argv_config":
        doc["argv"] = doc["argv"][:-1]
    elif forged == "argv_secret":
        doc["argv"] = doc["argv"] + ["--licensing-token=secret"]
    elif forged == "argv_raw":
        doc["argv"] = doc["argv"] + ["cmd /c whoami"]
    elif forged == "quoted":
        doc["quoted_command_line"] = doc["quoted_command_line"] + " extra"
    elif forged == "name_collision":
        doc["service_name"] = plan.service_name
    elif forged == "same_sid":
        doc["service_sid"] = SERVICE_SID
    elif forged == "start_type":
        doc["start_type"] = 4
    elif forged == "sid_type":
        doc["service_sid_type"] = 3
    elif forged == "schema":
        doc["schema"] = "comsol-mcp.windows-companion-service-intent/2"
    elif forged == "extra_field":
        doc["shell"] = "cmd"
    elif forged == "missing_field":
        del doc["service_sid"]
    else:
        doc["primary_service_name"] = "ComsolMCP_other"
    with pytest.raises(b.BootstrapError):
        b.parse_companion_plan(b.canonical(doc), plan)
    with pytest.raises(b.BootstrapError):
        b.parse_companion_plan(b.canonical(companion_doc(plan)), None)


def test_forged_file_and_service_acl_hashes_are_refused_on_the_actual_objects():
    # A well-shaped hash is only ever refuted by the readback it claims, so these
    # two refusals must happen against the real objects, not in the parser.
    plan, backend = environment()
    refused_before_write, _ = owner_of(plan, backend, companion_doc(plan, config_sha256="2" * 64))
    with pytest.raises(b.BootstrapError) as caught:
        refused_before_write.prepare()
    assert caught.value.code == "COMPANION_FILE_PIN"
    assert not any(c[0] in {"CreateServiceW", "DeleteService"} for c in backend.calls)
    plan, backend = environment()
    installer, _ = owner_of(plan, backend,
                            companion_doc(plan, service_security_sha256="0" * 64))
    installer.prepare()
    with pytest.raises(b.BootstrapError) as caught:
        installer.apply()
    assert caught.value.code == "COMPANION_SECURITY_PIN"
    # The created companion is retained for the original owner: no automatic
    # rollback and no second attempt from a drifted postimage.
    assert COMPANION in backend.services and installer.state == "UNKNOWN"
    with pytest.raises(b.BootstrapError) as later:
        installer.restore()
    assert later.value.code == "ORIGINAL_OWNER"
    assert b.retained_companion_owners() == (refused_before_write, installer)


def test_no_second_install_no_second_restore_and_no_private_construction():
    plan, backend = environment()
    installer, _ = owner_of(plan, backend)
    installer.prepare()
    installer.apply()
    with pytest.raises(b.BootstrapError):
        installer.apply()
    assert [c for c in backend.calls if c[0] == "CreateServiceW"] == [
        [c for c in backend.calls if c[0] == "CreateServiceW"][0]]
    installer.restore()
    with pytest.raises(b.BootstrapError):
        installer.restore()
    with pytest.raises(b.BootstrapError) as caught:
        b.CompanionServiceInstaller(installer.intent, plan, backend, seal=object())
    assert caught.value.code == "ORIGINAL_OWNER"
    with pytest.raises(b.BootstrapError):
        b.CompanionServiceInstaller(installer.intent.__dict__, plan, backend, seal=b._TEST_SEAL)


def test_unresolved_scm_removal_retains_the_companion_fail_closed(monkeypatch):
    plan, backend = environment()
    installer, _ = owner_of(plan, backend)
    installer.prepare()
    installer.apply()
    backend.service_delete_stall = 10 ** 6
    ticks = iter([0, 0, 10 ** 6])
    monkeypatch.setattr(b, "_service_delete_clock", lambda: next(ticks))
    monkeypatch.setattr(b, "_service_delete_wait", lambda seconds: None)
    with pytest.raises(b.BootstrapError) as caught:
        installer.restore()
    assert caught.value.code == "SERVICE_DELETE_PENDING"
    assert COMPANION in backend.services and installer.state == "UNKNOWN"
    assert b.retained_companion_owners() == (installer,)
