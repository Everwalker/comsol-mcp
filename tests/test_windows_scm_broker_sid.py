"""Broker companion SID leaf contracts against the actual synthetic SDK stack.

Pure contract tests (desired schema, subject pins, journal validators, message
binding) plus the actual private SCM reader/mutator against a public synthetic
dual-service SDK, and the file/backup pinned-read chain against the preflight
owner fakes. The full apply/restore cycle runs against the wired plan-desired
delegation in _w26_os_resources, sequence schemas /9 and /10 in
_operation_store, and the executor dispatch in _windows_host_change.
"""
import ctypes as C
import hashlib
import json
import os
import struct
from dataclasses import replace
from types import SimpleNamespace

import pytest

from comsol_mcp import _w26_os_resources as resources
from comsol_mcp import _windows_host_change as changes
from comsol_mcp import _windows_parameter_publish as paths
from comsol_mcp import _windows_scm_broker_sid as leaf
from comsol_mcp import _windows_service_sid as primary_leaf
from comsol_mcp import _windows_service_sid_native as scm
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._operation_store import OperationStore
from comsol_mcp._project_authority import ProjectAuthority
from comsol_mcp._windows_t037 import PROFILE_SCHEMA_V2
from comsol_mcp._windows_t037_native import canonical_security_descriptor_sha256
from comsol_mcp._windows_t037_privileged_broker import (
    CONFIG_SCHEMA, config_core_sha256, load_broker_config)
from tests.test_windows_host_change import _profile, _write_provider, _grant, SERVICE_SID, SERVICE_LOGON_SID, ROOT
from tests.test_windows_service_sid_backup import BackupSDK
from tests.test_windows_service_sid_native import SDK, actual
from tests.test_windows_t037_native import _security_descriptor
from tests.test_windows_host_preflight_owner import Function, install

BROKER_NAME = "ComsolBroker"
BROKER_BINARY = r"C:\COMSOL\broker_launcher.exe"
BROKER_CONFIG = r"C:\COMSOL\broker_config.json"
BROKER_PIPE = "\\\\.\\pipe\\comsol-broker-test"
BROKER_PROFILE = r"C:\COMSOL\profiles\t037.json"
BROKER_STORE = r"C:\COMSOL\store\operations.sqlite"
BROKER_STATE = r"C:\COMSOL\broker_state"


def _derived_broker_sid(name):
    service_digest = hashlib.sha1(name.upper().encode("utf-16le"), usedforsecurity=False).digest()
    parts = [int.from_bytes(service_digest[i:i + 4], "little") for i in range(0, 20, 4)]
    return "S-1-5-80-" + "-".join(str(part) for part in parts), parts


class BrokerFileSDK(BackupSDK):
    """Preflight-owner file fake routing broker binary/config/profile/backup by name."""

    def __init__(self):
        super().__init__()
        self.files = {"launcher.exe": b"public-launcher",
                      "broker_launcher.exe": b"public-broker-image",
                      "broker_config.json": b'{"public":"broker-config"}',
                      "t037.json": b'{"public":"t037-profile"}'}
        self.security_bytes = {}
        self.kinds = {}
        self.offsets = {}
        self.a.GetKernelObjectSecurity = Function(self.kernel_security)

    def kernel_security(self, h, flags, buffer, size, needed):
        # Mirrors the leaf's single-object file pin query on the retained
        # handle: GetKernelObjectSecurity(handle, OWNER|GROUP|DACL).
        assert flags == 7
        kind = self.kinds.get(self.address(h))
        raw = self.security_bytes.get(kind, b"")
        if not raw or len(raw) > size:
            self.calls.append(("kernel_sd", self.address(h), 0))
            return 0
        C.memmove(buffer, raw, len(raw))
        C.cast(needed, C.POINTER(C.c_uint32))[0] = len(raw)
        self.calls.append(("kernel_sd", self.address(h), len(raw)))
        return 1

    def relative(self, out, access, attributes, io_status, *args):
        result = super().relative(out, access, attributes, io_status, *args)
        h = C.cast(out, C.POINTER(C.c_void_p))[0]
        attr = C.cast(attributes, C.POINTER(paths._ObjectAttributes)).contents
        text = C.wstring_at(attr.ObjectName.contents.Buffer, attr.ObjectName.contents.Length // 2)
        self.kinds[h] = text if text in self.files else "backup"
        self.offsets[h] = 0
        return result

    def info(self, h, out):
        result = super().info(h, out)
        row = C.cast(out, C.POINTER(paths._FileInfo)).contents
        if not row.attributes & 16:
            kind = self.kinds.get(self.address(h))
            row.size_low = len(self.files[kind]) if kind in self.files else len(self.raw)
        return result

    def read(self, h, buffer, size, count, overlapped):
        h = self.address(h)
        kind = self.kinds.get(h)
        raw = self.files[kind] if kind in self.files else self.raw
        start = self.offsets[h]
        block = raw[start:start + size]
        self.offsets[h] += len(block)
        self.calls.append(("read", h, size))
        C.memmove(buffer, block, len(block))
        C.cast(count, C.POINTER(C.c_uint32))[0] = len(block)
        return -1


class DualSDK(SDK):
    """One synthetic SCM serving both the pinned primary and the broker service."""

    def __init__(self, broker_sid_parts, broker_baseline=0):
        super().__init__(baseline=3)
        launcher_image = self.image_path
        self.names = {}
        self.cfg = {
            "ComsolHost": {"sid_type": 3, "account": "McpService", "service_type": 16, "start_type": 3,
                           "image_path": launcher_image, "argv": list(self.argv), "binary": self.binary,
                           "security": self.security, "state": 4, "pid": os.getpid()},
            BROKER_NAME: {"sid_type": broker_baseline, "account": "LocalSystem", "service_type": 16, "start_type": 3,
                          "image_path": BROKER_BINARY,
                          "argv": [BROKER_BINARY, "--config", BROKER_CONFIG],
                          "binary": '"' + BROKER_BINARY + '" --config "' + BROKER_CONFIG + '"',
                          "security": _security_descriptor(ace=b"\x00\x00\x08\x00\x00\x00\x00\x00"),
                          "state": 1, "pid": 0},
        }
        self.broker_sid_parts = broker_sid_parts

    def address(self, p):
        return getattr(p, "value", p)

    def cfg_for(self, h):
        return self.cfg[self.names[self.address(h)]]

    def service(self, m, name, rights):
        self.seq += 1
        self.names[self.seq] = name
        self.calls.append(("service", name, rights))
        return self.seq

    def config(self, h, b, size, out):
        c = self.cfg_for(h)
        raw = bytes(1024)

        def writer(buf):
            row = scm.Config.from_buffer(buf)
            row.service_type = c["service_type"]; row.start_type = c["start_type"]
            row.error_control = 1; row.tag = 0
            offset = C.sizeof(scm.Config)
            for field, value in [("binary", c["binary"]), ("account", c["account"]),
                                 ("load_group", ""), ("display", "Comsol broker"), ("dependencies", "\0")]:
                encoded = (value + "\0").encode("utf-16-le")
                C.memmove(C.addressof(buf) + offset, encoded, len(encoded))
                setattr(row, field, C.addressof(buf) + offset)
                offset += len(encoded)
        return self.reply(b, size, out, raw, writer)

    def sid(self, h, level, b, size, out):
        assert level == 5
        return self.reply(b, size, out, self.cfg_for(h)["sid_type"].to_bytes(4, "little"))

    def status(self, h, kind, out, size, returned):
        assert kind == 0
        c = self.cfg_for(h)
        row = C.cast(out, C.POINTER(scm.Status)).contents
        row.service_type = c["service_type"]; row.state = c["state"]; row.process_id = c["pid"]
        row.controls = c.get("controls", 0); row.win32_exit = c.get("win32_exit", 0)
        row.service_exit = c.get("service_exit", 0); row.checkpoint = c.get("checkpoint", 0)
        row.wait_hint = c.get("wait_hint", 0)
        C.cast(returned, C.POINTER(C.c_uint32))[0] = C.sizeof(scm.Status)
        return -1

    def sd(self, h, flags, b, size, out):
        assert flags == 7
        return self.reply(b, size, out, self.cfg_for(h)["security"])

    def commandline(self, binary, out):
        name = next(n for n, c in self.cfg.items() if binary.startswith('"' + c["image_path"] + '"'))
        argv = self.cfg[name]["argv"]
        encoded = [(s + "\0").encode("utf-16-le") for s in argv]
        storage = C.create_string_buffer(len(encoded) * C.sizeof(C.c_void_p) + sum(map(len, encoded)))
        array = (C.c_void_p * len(encoded)).from_buffer(storage)
        offset = len(encoded) * C.sizeof(C.c_void_p)
        for i, raw in enumerate(encoded):
            array[i] = C.addressof(storage) + offset
            C.memmove(C.addressof(storage) + offset, raw, len(raw))
            offset += len(raw)
        self.keep.append(storage)
        self.allocation_sizes[C.addressof(storage)] = len(storage)
        C.cast(out, C.POINTER(C.c_int32))[0] = len(encoded)
        self.calls.append("argv")
        return C.cast(storage, C.POINTER(C.c_void_p))

    def change(self, h, level, info):
        assert level == 5
        value = C.cast(info, C.POINTER(scm.SidInfo)).contents.sid_type
        c = self.cfg_for(h)
        self.calls.append(("change", self.names[self.address(h)], value))
        c["sid_type"] = value
        if self.fault == "change_io":
            raise self.primary
        return False if self.fault == "change_bool" else 0 if self.fault == "change_false" else -1

    def lookup(self, system, account, sid, n, domain, dn, use):
        if account in ("LocalSystem", "NT AUTHORITY\\SYSTEM") or account == r"NT AUTHORITY\SYSTEM":
            raw = bytes((1, 1, 0, 0, 0, 0, 0, 5)) + (18).to_bytes(4, "little")
        elif account == "NT SERVICE\\" + "ComsolHost":
            raw = bytes((1, 2, 0, 0, 0, 0, 0, 5)) + (21).to_bytes(4, "little") + (1001).to_bytes(4, "little")
        elif account == "NT SERVICE\\" + BROKER_NAME:
            # A real derived service SID is NT AUTHORITY (identifier 5) with 80 as
            # the first sub-authority followed by the five derived SHA-1 words.
            raw = bytes((1, 6, 0, 0, 0, 0, 0, 5)) + (80).to_bytes(4, "little")
            raw += b"".join(part.to_bytes(4, "little") for part in self.broker_sid_parts)
        elif account == r"NT AUTHORITY\NETWORK SERVICE":
            raw = bytes((1, 2, 0, 0, 0, 0, 0, 5)) + (80).to_bytes(4, "little") + bytes(4)
        elif account == "McpService":
            raw = bytes((1, 2, 0, 0, 0, 0, 0, 5)) + (21).to_bytes(4, "little") + (1000).to_bytes(4, "little")
        else:
            return 0
        C.cast(n, C.POINTER(C.c_uint32))[0] = len(raw)
        C.cast(dn, C.POINTER(C.c_uint32))[0] = 1
        C.cast(use, C.POINTER(C.c_uint32))[0] = 1
        if sid is None:
            return 0
        C.memmove(sid, raw, len(raw))
        domain.value = ""
        return -1


def stack(tmp_path, monkeypatch, broker_baseline=0):
    """Fake SCM + file owners + trusted profile with the closed broker binding.

    The broker config file is a real closed broker config document: the
    profile pins config_core_sha256 over its core fields, and the config
    pins the digest of the actual fixture T037 v2 profile bytes, which are
    served through the same pinned file chain as the config and binary.
    Each pinned file's ACL pin is the single-object canonical descriptor
    digest of the SD bytes the fake returns for the leaf's mask-7 query.
    """
    from comsol_mcp import _windows_t037_native as native
    broker_sid, parts = _derived_broker_sid(BROKER_NAME)
    sdk = DualSDK(parts, broker_baseline)
    files = BrokerFileSDK()
    adapter = actual(monkeypatch, sdk)
    install(monkeypatch, files)
    monkeypatch.setattr(C, "WinDLL", lambda name, **kw: {
        "kernel32": files.k, "ntdll": files.nt, "advapi32": files.a, "shell32": sdk.shell}[name], raising=False)
    monkeypatch.setattr(C, "get_last_error", lambda: 122, raising=False)
    launcher_sha = hashlib.sha256(files.files["launcher.exe"]).hexdigest()
    broker_sha = hashlib.sha256(files.files["broker_launcher.exe"]).hexdigest()
    broker_argv = sdk.cfg[BROKER_NAME]["argv"]
    broker_service_sd = native.canonical_security_descriptor_sha256(sdk.cfg[BROKER_NAME]["security"])
    binary_sd = _security_descriptor(ace=b"\x00\x00\x08\x00\x00\x00\x00\x00")
    config_sd = _security_descriptor(ace=b"\x00\x00\x08\x00\x10\x00\x00\x00")
    profile_sd = _security_descriptor(ace=b"\x00\x00\x08\x00\x20\x00\x00\x00")
    files.security_bytes = {"broker_launcher.exe": binary_sd,
                            "broker_config.json": config_sd,
                            "t037.json": profile_sd}
    p = _profile()
    p = replace(p, launch_images=tuple(
        replace(i, image_sha256=launcher_sha, argv_sha256=primary_leaf.digest(sdk.cfg["ComsolHost"]["argv"]))
        if i.role == "launcher" else i for i in p.launch_images))
    broker = resources.WindowsHostBrokerIdentity(
        service_name=BROKER_NAME, service_start_name="LocalSystem", service_sid=broker_sid,
        service_sid_type="UNRESTRICTED", binary_path=BROKER_BINARY, binary_sha256=broker_sha,
        binary_security_descriptor_sha256=canonical_security_descriptor_sha256(binary_sd),
        command_line_sha256=primary_leaf.digest(broker_argv), config_path=BROKER_CONFIG,
        config_sha256="0" * 64,
        config_security_descriptor_sha256=canonical_security_descriptor_sha256(config_sd),
        service_security_descriptor_sha256=broker_service_sd,
        pipe_name=BROKER_PIPE, pipe_security_descriptor_sha256="e" * 64)
    core = {"schema": CONFIG_SCHEMA, "profile_path": BROKER_PROFILE, "store_path": BROKER_STORE,
            "store_security_descriptor_sha256": "7" * 64, "state_directory": BROKER_STATE,
            "state_directory_security_descriptor_sha256": "8" * 64}
    core_sha = config_core_sha256({**core, "profile_document_sha256": "0" * 64})
    p = replace(p, windows_isolation=replace(
        p.windows_isolation, broker=replace(broker, config_sha256=core_sha)))
    resources.validate_profile(p)
    profile_bytes = primary_leaf.canonical(
        {"schema": PROFILE_SCHEMA_V2, "host_resource_profile": p.as_dict()})
    files.files["t037.json"] = profile_bytes
    files.files["broker_config.json"] = primary_leaf.canonical(
        {**core, "profile_document_sha256": hashlib.sha256(profile_bytes).hexdigest()})
    return p, sdk, files, adapter


def broker_desired(p):
    broker = p.windows_isolation.broker
    return {"schema": leaf.DESIRED_SCHEMA, "service_name": broker.service_name,
            "service_start_name": broker.service_start_name, "service_logon_sid": "S-1-5-18",
            "service_sid": broker.service_sid, "service_sid_type": "UNRESTRICTED"}


def broker_action(p, manifest_desired):
    return {"action_id": "broker-sid-config", "resource_kind": "windows_service",
            "resource_name": BROKER_NAME, "operation": "UPDATE", "desired": manifest_desired,
            "desired_identity_sha256": resources._sha256(manifest_desired),
            "ownership_guid": "{44444444-4444-4444-8444-444444444444}",
            "proposed_baseline": None, "proposed_baseline_sha256": None,
            "proposed_backup_path": None, "proposed_backup_sha256": None,
            "observed_baseline_identity": None, "observed_baseline_sha256": None,
            "observed_backup_identity": None, "observed_backup_sha256": None,
            "baseline_evidence_state": "NOT_CAPTURED", "backup_evidence_state": "NOT_CAPTURED"}


def test_validate_desired_matches_closed_binding(tmp_path, monkeypatch):
    p, *_ = stack(tmp_path, monkeypatch)
    leaf.validate_desired(broker_desired(p), p)
    good = broker_desired(p)
    for field, bad in (("service_sid_type", "RESTRICTED"), ("service_logon_sid", SERVICE_LOGON_SID),
                       ("service_sid", SERVICE_SID), ("service_start_name", "McpService")):
        forged = {**good, field: bad}
        with pytest.raises(ExecutionContractError) as caught:
            leaf.validate_desired(forged, p)
        assert caught.value.code == "HOST_CHANGE_SCM_BROKER_PROFILE_MISMATCH"
    with pytest.raises(ExecutionContractError) as caught:
        leaf.validate_desired({**good, "extra": "x"}, p)
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_DESIRED_INVALID"
    no_schema = {k: v for k, v in good.items() if k != "schema"}
    with pytest.raises(ExecutionContractError) as caught:
        leaf.validate_desired(no_schema, p)
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_DESIRED_INVALID"


def test_desired_rejected_without_broker_binding(tmp_path, monkeypatch):
    p, *_ = stack(tmp_path, monkeypatch)
    unbound = replace(p, windows_isolation=replace(p.windows_isolation, broker=None))
    with pytest.raises(ExecutionContractError) as caught:
        leaf.validate_desired(broker_desired(p), unbound)
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_DESIRED_INVALID"


def test_normalize_refuses_mixed_and_multiple(tmp_path, monkeypatch):
    p, *_ = stack(tmp_path, monkeypatch)
    good = broker_desired(p)
    primary_wanted = {k: getattr(p.windows_isolation, k) for k in
                      ("service_name", "service_start_name", "service_logon_sid", "service_sid", "service_sid_type")}
    primary_wanted["schema"] = primary_leaf.DESIRED_SCHEMA
    mixed = [broker_action(p, good), broker_action(p, primary_wanted)]
    with pytest.raises(ExecutionContractError) as caught:
        leaf.normalize({"change_manifest": mixed}, p)
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_MIXED_PLAN"
    doubled = [broker_action(p, good), broker_action(p, good)]
    with pytest.raises(ExecutionContractError) as caught:
        leaf.normalize({"change_manifest": doubled}, p)
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_MIXED_PLAN"
    with pytest.raises(ExecutionContractError) as caught:
        leaf.normalize({"change_manifest": [broker_action(p, good)]}, replace(
            p, windows_isolation=replace(p.windows_isolation, broker=None)))
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_DESIRED_INVALID"
    assert leaf.is_leaf([broker_action(p, good)]) and not leaf.is_leaf([broker_action(p, primary_wanted)])


@pytest.mark.parametrize("drift", ["name", "sid", "start_sid", "binary", "argv", "service_sd", "image",
                                   "account", "state_transient", "running_no_pid", "stopped_with_pid",
                                   "shared_process", "secret_arg", "start_type_disabled"])
def test_broker_subject_matrix(tmp_path, monkeypatch, drift):
    p, sdk, files, adapter = stack(tmp_path, monkeypatch)
    subject = adapter._service_sid_observe(BROKER_NAME)
    if drift == "name":
        subject = {**subject, "service_name": "EvilBroker"}
    elif drift == "sid":
        subject = {**subject, "service_sid": SERVICE_SID}
    elif drift == "start_sid":
        subject = {**subject, "service_start_sid": SERVICE_LOGON_SID}
    elif drift == "binary":
        subject = {**subject, "service_binary_image_path": r"C:\COMSOL\evil.exe"}
    elif drift == "argv":
        subject = {**subject, "service_binary_argv_sha256": "0" * 64}
    elif drift == "service_sd":
        subject = {**subject, "service_security_sha256": "0" * 64}
    elif drift == "image":
        subject = {**subject, "image_sha256": "0" * 64}
    elif drift == "account":
        subject = {**subject, "service_start_name": "OtherService"}
    elif drift == "state_transient":
        subject["status"]["state"] = 2
    elif drift == "running_no_pid":
        subject["status"].update(state=4, process_id=0)
    elif drift == "stopped_with_pid":
        subject["status"].update(state=1, process_id=77)
    elif drift == "shared_process":
        subject["service_type"] = 0x20
    elif drift == "secret_arg":
        subject = {**subject, "argv": [BROKER_BINARY, "--password=hunter2"],
                   "service_binary_argv_sha256": primary_leaf.digest([BROKER_BINARY, "--password=hunter2"])}
    elif drift == "start_type_disabled":
        subject = {**subject, "start_type": 4}
    with pytest.raises(ExecutionContractError):
        leaf.check_broker_subject(subject, p, allowed_sid_types=(0, 1))
    leaf.check_broker_subject(adapter._service_sid_observe(BROKER_NAME), p, allowed_sid_types=(0, 1))


def test_primary_must_stay_restricted(tmp_path, monkeypatch):
    p, sdk, files, adapter = stack(tmp_path, monkeypatch)
    primary = adapter._service_sid_observe("ComsolHost")
    leaf.check_primary_subject(primary, p, os.getpid())
    sdk.cfg["ComsolHost"]["sid_type"] = 0
    with pytest.raises(ExecutionContractError) as caught:
        leaf.check_primary_subject(adapter._service_sid_observe("ComsolHost"), p, os.getpid())
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_PRIMARY_UNCONFIGURED"


def _journal_baseline(leaf_module, *, restore=False):
    primary = {"service_name": "ComsolHost", "sid_type": 3}
    subject = {"service_name": BROKER_NAME, "sid_type": 0}
    backup = {"raw_sha256": "1" * 64, "document_sha256": "2" * 64}
    dep = primary_leaf.digest({"primary": primary, "subject": subject, "backup": backup})
    steps = [{"step_index": 0, "action_id": "broker-sid-config", "resource_kind": "windows_service",
              "resource_key": "{GUID}", "identity_sha256": "3" * 64, "dependency_sha256": dep,
              "expected_resource_sha256": "4" * 64 if restore else None}]
    schema = leaf_module.SEQUENCE_SCHEMA_RESTORE if restore else leaf_module.SEQUENCE_SCHEMA_APPLY
    return {"broker_service_sid_leaf_schema": leaf_module.DESIRED_SCHEMA, "primary_subject": primary,
            "broker_subject": subject, "original_backup": backup, "dependency_sha256": dep,
            "mutation_sequence": {"schema": schema, "phase": "RESTORE" if restore else "APPLY",
                                  "plan_sha256": "5" * 64, "steps": steps}}


def test_journal_validators_exact_binding():
    leaf.validate_journal_leaf(_journal_baseline(leaf), {"phase": "APPLY"})
    leaf.validate_restore_journal_leaf(_journal_baseline(leaf, restore=True), {"phase": "RESTORE"})
    for tamper in ("digest", "missing_backup", "wrong_schema", "wrong_leaf"):
        for restore in (False, True):
            baseline = _journal_baseline(leaf, restore=restore)
            if tamper == "digest":
                baseline["dependency_sha256"] = "9" * 64
            elif tamper == "missing_backup":
                baseline["original_backup"] = None
            elif tamper == "wrong_schema":
                baseline["mutation_sequence"]["schema"] = "comsol-mcp.host-control-mutation-sequence/4"
            elif tamper == "wrong_leaf":
                baseline["broker_service_sid_leaf_schema"] = primary_leaf.DESIRED_SCHEMA
            with pytest.raises(ExecutionContractError):
                leaf.validate_journal_leaf(baseline, {}) if not restore else leaf.validate_restore_journal_leaf(baseline, {})
    missing_expected = _journal_baseline(leaf, restore=True)
    missing_expected["mutation_sequence"]["steps"][0]["expected_resource_sha256"] = None
    with pytest.raises(ExecutionContractError):
        leaf.validate_restore_journal_leaf(missing_expected, {})


def test_message_binding_sealed_session():
    binding = {"schema": leaf.MESSAGE_BINDING_SCHEMA, "admission_id": "adm-1", "apply_receipt_sha256": "a" * 64,
               "plan_sha256": "b" * 64, "profile_sha256": "c" * 64, "phase": "APPLY",
               "operation": "broker.handoff", "request_sha256": "d" * 64, "nonce": leaf.new_message_nonce()}
    leaf.validate_message_binding(dict(binding), apply_receipt_sha256="a" * 64, plan_sha256="b" * 64,
                                   profile_sha256="c" * 64, phase="APPLY")
    for field, bad in (("apply_receipt_sha256", "f" * 64), ("plan_sha256", "e" * 64), ("phase", "RESTORE"),
                       ("nonce", "short"), ("request_sha256", "d" * 63 + "g")):
        with pytest.raises(ExecutionContractError):
            leaf.validate_message_binding({**binding, field: bad}, apply_receipt_sha256="a" * 64,
                                          plan_sha256="b" * 64, profile_sha256="c" * 64, phase="APPLY")
    assert len({leaf.new_message_nonce() for _ in range(16)}) == 16


@pytest.mark.parametrize("drift", ["counters", "restart", "identity"])
def test_configure_broker_pre_effect_readback_tolerates_only_counters(monkeypatch, drift):
    parts = _derived_broker_sid(BROKER_NAME)[1]
    sdk = DualSDK(parts)
    api = actual(monkeypatch, sdk)
    before = scm.observe(api, BROKER_NAME)
    if drift == "counters":
        sdk.cfg[BROKER_NAME].update(controls=1, win32_exit=109, service_exit=2,
                                    checkpoint=17, wait_hint=3000)
        after = scm.configure_broker(api, BROKER_NAME, before, 1)
        assert after["sid_type"] == 1
        assert [c for c in sdk.calls if isinstance(c, tuple) and c[0] == "change"] == [
            ("change", BROKER_NAME, 1)]
    else:
        if drift == "restart":
            sdk.cfg[BROKER_NAME].update(state=4, pid=4242)
        else:
            sdk.cfg[BROKER_NAME]["account"] = r"NT AUTHORITY\NETWORK SERVICE"
        with pytest.raises(ExecutionContractError) as refused:
            scm.configure_broker(api, BROKER_NAME, before, 1)
        assert refused.value.code == "HOST_CHANGE_SCM_BROKER_SUBJECT_CHANGED"
        assert not [c for c in sdk.calls if isinstance(c, tuple) and c[0] == "change"]


def test_configure_broker_exact_identity_and_counter_tolerance(monkeypatch):
    """Only the stable harmless status counters may drift inside one effect
    window.  state and process_id are never folded: every broker SID
    configuration must start and end stopped with no process, because SCM
    applies the SID type only at the next service start, and a restart
    across the window is a different-token risk that stays UNKNOWN.
    """
    parts = _derived_broker_sid(BROKER_NAME)[1]
    sdk = DualSDK(parts)
    api = actual(monkeypatch, sdk)
    before = scm.observe(api, BROKER_NAME)
    assert before["sid_type"] == 0 and before["service_start_sid"] == "S-1-5-18"
    original_change = sdk.change

    def change_then_counter_drift(h, level, info):
        result = original_change(h, level, info)
        cfg = sdk.cfg_for(h)
        cfg.update(controls=0x1, win32_exit=109, service_exit=2, checkpoint=17, wait_hint=3000)
        return result
    sdk.a.ChangeServiceConfig2W.callback = change_then_counter_drift
    after = scm.configure_broker(api, BROKER_NAME, before, 1)
    assert after["sid_type"] == 1 and after["status"]["state"] == 1 and after["status"]["process_id"] == 0
    folded = lambda row: {k: (0 if k in leaf.MUTABLE_STATUS_KEYS else v) for k, v in row["status"].items()}
    assert folded(after) == folded(before)
    stable = ("status", "sid_type")
    assert {k: v for k, v in after.items() if k not in stable} == {
        k: v for k, v in before.items() if k not in stable}
    assert [c for c in sdk.calls if isinstance(c, tuple) and c[0] == "change"] == [("change", BROKER_NAME, 1)]

    # A restart inside the effect window is never a harmless counter drift:
    # both readbacks must refuse and the applied effect is never rolled back.
    def change_then_restart(h, level, info):
        result = original_change(h, level, info)
        cfg = sdk.cfg_for(h)
        cfg["state"], cfg["pid"] = 4, 4242
        return result
    sdk.a.ChangeServiceConfig2W.callback = change_then_restart
    with pytest.raises(ExecutionContractError) as caught:
        scm.configure_broker(api, BROKER_NAME, scm.observe(api, BROKER_NAME), 0)
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_READBACK_UNKNOWN"
    assert sdk.cfg[BROKER_NAME]["sid_type"] == 0  # effect stands; drift stays visible
    assert [c for c in sdk.calls if isinstance(c, tuple) and c[0] == "change"] == [
        ("change", BROKER_NAME, 1), ("change", BROKER_NAME, 0)]

    # A running broker is refused before any SCM write at all.
    sdk.a.ChangeServiceConfig2W.callback = original_change
    sdk.cfg[BROKER_NAME].update(state=4, pid=4321)
    with pytest.raises(ExecutionContractError) as caught:
        scm.configure_broker(api, BROKER_NAME, scm.observe(api, BROKER_NAME), 1)
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_STATE_INVALID"
    assert sdk.cfg[BROKER_NAME]["sid_type"] == 0
    assert [c for c in sdk.calls if isinstance(c, tuple) and c[0] == "change"] == [
        ("change", BROKER_NAME, 1), ("change", BROKER_NAME, 0)]
    sdk.cfg[BROKER_NAME].update(state=1, pid=0)
    with pytest.raises(ExecutionContractError) as caught:
        scm.configure_broker(api, BROKER_NAME, scm.observe(api, BROKER_NAME), 3)
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_TARGET_INVALID"
    with pytest.raises(ExecutionContractError) as caught:
        scm.configure_broker(api, "ComsolHost", scm.observe(api, "ComsolHost"), 1)
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_SID_TYPE_INVALID"


def test_configure_broker_identity_drift_after_effect_never_rollback(monkeypatch):
    parts = _derived_broker_sid(BROKER_NAME)[1]
    sdk = DualSDK(parts)
    api = actual(monkeypatch, sdk)
    before = scm.observe(api, BROKER_NAME)
    original_change = sdk.change

    def change_then_rename(h, level, info):
        result = original_change(h, level, info)
        sdk.cfg_for(h)["account"] = "NT AUTHORITY\\NETWORK SERVICE"
        return result
    sdk.a.ChangeServiceConfig2W.callback = change_then_rename
    with pytest.raises(ExecutionContractError) as caught:
        scm.configure_broker(api, BROKER_NAME, before, 1)
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_READBACK_UNKNOWN"
    assert sdk.cfg[BROKER_NAME]["sid_type"] == 1  # never rolled back
    assert [c for c in sdk.calls if isinstance(c, tuple) and c[0] == "change"] == [("change", BROKER_NAME, 1)]


def test_file_pins_and_backup_roundtrip(tmp_path, monkeypatch):
    p, sdk, files, adapter = stack(tmp_path, monkeypatch)
    executor = SimpleNamespace(profile=p, api=adapter, software_only=True)
    leaf.verify_broker_files(executor)
    files.files["broker_launcher.exe"] = b"tampered-broker-image"
    with pytest.raises(ExecutionContractError) as caught:
        leaf.verify_broker_files(executor)
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_FILE_INVALID"
    files.files["broker_launcher.exe"] = b"public-broker-image"
    original_config_sd = files.security_bytes["broker_config.json"]
    files.security_bytes["broker_config.json"] = _security_descriptor(ace=b"\x00\x00\x08\x00\x40\x00\x00\x00")
    with pytest.raises(ExecutionContractError) as caught:
        leaf.verify_broker_files(executor)
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_FILE_SECURITY_CHANGED"
    files.security_bytes["broker_config.json"] = original_config_sd
    original_binary_sd = files.security_bytes["broker_launcher.exe"]
    files.security_bytes["broker_launcher.exe"] = _security_descriptor(ace=b"\x00\x00\x08\x00\x30\x00\x00\x00")
    with pytest.raises(ExecutionContractError) as caught:
        leaf.verify_broker_files(executor)
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_FILE_SECURITY_CHANGED"
    files.security_bytes["broker_launcher.exe"] = original_binary_sd
    leaf.verify_broker_files(executor)
    document = leaf.broker_backup_document(adapter, p)
    files.raw = document
    backup = primary_leaf.read_backup(ROOT + "\\backup", hashlib.sha256(document).hexdigest())
    subject = json.loads(document)["subject"]
    action = {**broker_action(p, broker_desired(p)), "proposed_baseline": subject,
              "proposed_baseline_sha256": primary_leaf.digest(subject),
              "proposed_backup_path": ROOT + "\\backup", "proposed_backup_sha256": hashlib.sha256(document).hexdigest()}
    leaf.check_backup(backup, p, action, subject)
    forged = json.loads(document)
    forged["subject"]["service_sid"] = SERVICE_SID
    tampered = primary_leaf.canonical(forged)
    files.raw = tampered
    with pytest.raises(ExecutionContractError) as caught:
        primary_leaf.read_backup(ROOT + "\\backup", hashlib.sha256(document).hexdigest())
    assert caught.value.code == "HOST_CHANGE_BACKUP_MISMATCH"


@pytest.mark.parametrize("drift", ["invalid_json", "duplicate_key", "invalid_profile_path", "schema", "store_path", "store_sd",
                                   "state_directory", "state_sd", "profile_digest",
                                   "profile_bytes", "profile_host"])
def test_broker_config_core_and_profile_digest_matrix(tmp_path, monkeypatch, drift):
    """Every closed config field is bound: core fields by the pinned core digest,
    profile_document_sha256 (the one core-excluded field) by the real profile
    document bytes read through the same pinned handle/ACL chain."""
    p, sdk, files, adapter = stack(tmp_path, monkeypatch)
    executor = SimpleNamespace(profile=p, api=adapter, software_only=True)
    original_config = files.files["broker_config.json"]
    original_profile = files.files["t037.json"]
    document = json.loads(original_config)
    profile_document = json.loads(original_profile)
    if drift == "invalid_json":
        files.files["broker_config.json"] = b'{"public":"tampered"}'
    elif drift == "duplicate_key":
        # json.loads would keep the later correct schema and accept this as the
        # pinned config; the broker's closed loader must reject duplicates.
        files.files["broker_config.json"] = b'{"schema":"attacker",' + original_config[1:]
    elif drift == "invalid_profile_path":
        document["profile_path"] = r"C:\COMSOL\profiles\..\profile.json"
        files.files["broker_config.json"] = primary_leaf.canonical(document)
    elif drift == "schema":
        document["schema"] = "comsol-mcp.windows-host-broker-config/0"
        files.files["broker_config.json"] = primary_leaf.canonical(document)
    elif drift == "store_path":
        document["store_path"] = r"C:\EVIL\operations.sqlite"
        files.files["broker_config.json"] = primary_leaf.canonical(document)
    elif drift == "store_sd":
        document["store_security_descriptor_sha256"] = "f" * 64
        files.files["broker_config.json"] = primary_leaf.canonical(document)
    elif drift == "state_directory":
        document["state_directory"] = r"C:\EVIL\state"
        files.files["broker_config.json"] = primary_leaf.canonical(document)
    elif drift == "state_sd":
        document["state_directory_security_descriptor_sha256"] = "f" * 64
        files.files["broker_config.json"] = primary_leaf.canonical(document)
    elif drift == "profile_digest":
        document["profile_document_sha256"] = "f" * 64
        files.files["broker_config.json"] = primary_leaf.canonical(document)
    elif drift == "profile_bytes":
        profile_document["host_resource_profile"]["profile_id"] = "profile-drift"
        files.files["t037.json"] = primary_leaf.canonical(profile_document)
    elif drift == "profile_host":
        profile_document["host_resource_profile"]["profile_id"] = "profile-drift"
        profile_bytes = primary_leaf.canonical(profile_document)
        document["profile_document_sha256"] = hashlib.sha256(profile_bytes).hexdigest()
        files.files["t037.json"] = profile_bytes
        files.files["broker_config.json"] = primary_leaf.canonical(document)
    expected = {"invalid_json": "HOST_CHANGE_SCM_BROKER_CONFIG_INVALID",
                "duplicate_key": "HOST_CHANGE_SCM_BROKER_CONFIG_INVALID",
                "invalid_profile_path": "HOST_CHANGE_SCM_BROKER_CONFIG_INVALID",
                "schema": "HOST_CHANGE_SCM_BROKER_CONFIG_INVALID",
                "store_path": "HOST_CHANGE_SCM_BROKER_FILE_INVALID",
                "store_sd": "HOST_CHANGE_SCM_BROKER_FILE_INVALID",
                "state_directory": "HOST_CHANGE_SCM_BROKER_FILE_INVALID",
                "state_sd": "HOST_CHANGE_SCM_BROKER_FILE_INVALID",
                "profile_digest": "HOST_CHANGE_SCM_BROKER_PROFILE_DIGEST_CHANGED",
                "profile_bytes": "HOST_CHANGE_SCM_BROKER_PROFILE_DIGEST_CHANGED",
                "profile_host": "HOST_CHANGE_SCM_BROKER_PROFILE_HOST_MISMATCH"}[drift]
    with pytest.raises(ExecutionContractError) as caught:
        leaf.verify_broker_files(executor)
    assert caught.value.code == expected
    files.files["broker_config.json"] = original_config
    files.files["t037.json"] = original_profile
    leaf.verify_broker_files(executor)


def test_broker_config_same_bytes_satisfy_leaf_and_broker_contracts(tmp_path, monkeypatch):
    """One identical config byte sequence passes both contracts unchanged: the
    leaf pinned-handle verification and the broker module's own closed-schema
    loader with config_core_sha256 against the profile pin."""
    p, sdk, files, adapter = stack(tmp_path, monkeypatch)
    executor = SimpleNamespace(profile=p, api=adapter, software_only=True)
    leaf.verify_broker_files(executor)
    assert files.a.GetKernelObjectSecurity.argtypes == [
        C.c_void_p, C.c_uint32, C.c_void_p, C.c_uint32, C.POINTER(C.c_uint32)]
    assert files.a.GetKernelObjectSecurity.restype is C.c_int32
    config_bytes = files.files["broker_config.json"]
    portable = tmp_path / "broker_config.json"
    portable.write_bytes(config_bytes)
    document, raw_sha256 = load_broker_config(str(portable))
    assert raw_sha256 == hashlib.sha256(config_bytes).hexdigest()
    assert config_core_sha256(document) == p.windows_isolation.broker.config_sha256
    assert document["profile_document_sha256"] == hashlib.sha256(files.files["t037.json"]).hexdigest()


def test_native_broker_config_requires_original_profile_path_and_wrapper(tmp_path, monkeypatch):
    from comsol_mcp._windows_t037 import WindowsT037ProfileV2

    p, sdk, files, adapter = stack(tmp_path, monkeypatch)
    source_sha256 = hashlib.sha256(files.files["t037.json"]).hexdigest()
    wrapper = WindowsT037ProfileV2(p, source_sha256, {"device": 1, "inode": 2}, "fixture")
    origin = changes._TrustedProfileLoadOrigin(
        wrapper=wrapper, profile_path=BROKER_PROFILE, seal=changes._NATIVE_PROFILE_LOADER_TOKEN)
    executor = SimpleNamespace(profile=p, api=adapter, software_only=False,
                               _trusted_profile_load_origin=origin)
    leaf.verify_broker_files(executor)
    other_origin = changes._TrustedProfileLoadOrigin(
        wrapper=wrapper, profile_path=r"C:\COMSOL\other\same-bytes.json",
        seal=changes._NATIVE_PROFILE_LOADER_TOKEN)
    executor._trusted_profile_load_origin = other_origin
    with pytest.raises(ExecutionContractError) as caught:
        leaf.verify_broker_files(executor)
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_PROFILE_DIGEST_CHANGED"


def _input_action(profile, desired, before, document_sha):
    return {"action_id": "broker-sid-config", "resource_kind": "windows_service",
            "resource_name": BROKER_NAME, "operation": "UPDATE", "desired": desired,
            "baseline_identity": before, "baseline_sha256": primary_leaf.digest(before),
            "backup_path": ROOT + "\\\\backup", "backup_sha256": document_sha}


def _full_environment(tmp_path, monkeypatch, broker_baseline=0):
    p, sdk, files, adapter = stack(tmp_path, monkeypatch, broker_baseline)
    before = adapter._service_sid_observe(BROKER_NAME)
    document = leaf.broker_backup_document(adapter, p)
    files.raw = document
    plan = resources.build_host_change_plan(
        p, change_manifest=[_input_action(p, broker_desired(p), before, hashlib.sha256(document).hexdigest())],
        operator_inputs={})
    store = OperationStore(tmp_path / "operations.sqlite")
    provider = _write_provider(tmp_path / "provider", p,
                               [_grant(p, "host.change.apply", "apply-once", plan.sha256, phase="APPLY")])
    authority = ProjectAuthority(store, workspace_root=tmp_path, permission_provider=lambda: {"host_control", "inspect"},
                                 grant_ceiling={"host_control", "inspect"}, authorization_verifier=provider)
    monkeypatch.setattr(authority, "authorize_operation",
                        lambda project_id, permission: {"project_id": project_id, "workspace": p.root.path,
                                                        "policy": {"permissions": [permission]}})
    executor = changes.WindowsHostChangeExecutor._for_software_test(
        store=store, authority=authority, profile=p, api=adapter, token=changes._SOFTWARE_TEST_TOKEN)
    return p, plan, sdk, files, adapter, store, provider, authority, executor


@pytest.mark.parametrize("restart_before_restore", [False, True])
def test_full_apply_restore_cycle(tmp_path, monkeypatch, restart_before_restore):
    p, plan, sdk, files, adapter, store, provider, authority, executor = _full_environment(tmp_path, monkeypatch)
    try:
        receipt = leaf.apply(executor, plan, resources.HostChangeApproval(plan.sha256, "apply-once"))
        assert sdk.cfg[BROKER_NAME]["sid_type"] == 1
        assert sdk.cfg["ComsolHost"]["sid_type"] == 3
        assert [c for c in sdk.calls if isinstance(c, tuple) and c[0] == "change"] == [("change", BROKER_NAME, 1)]
        if restart_before_restore:
            sdk.cfg[BROKER_NAME]["state"], sdk.cfg[BROKER_NAME]["pid"] = 4, 4242
        backup = primary_leaf.read_backup(ROOT + "\\\\backup", hashlib.sha256(files.raw).hexdigest())
        original = backup["document"]["subject"]
        subject = adapter._service_sid_observe(BROKER_NAME)
        def _restore_grant(observe_row, directory):
            restore_sha = primary_leaf.digest({
                "schema": leaf.RESTORE_SCHEMA, "source_plan_sha256": plan.sha256,
                "source_receipt_sha256": receipt.receipt_sha256, "profile_sha256": p.sha256,
                "subject_sha256": primary_leaf.digest(observe_row), "backup_sha256": backup["raw_sha256"],
                "original_subject_sha256": primary_leaf.digest(original),
                "resource_key": receipt.actions[0]["resource_key"]})
            grant_provider = _write_provider(
                tmp_path / directory, p,
                [_grant(p, "host.change.restore", "restore-once", restore_sha, phase="RESTORE",
                        source_plan=plan.sha256, source_receipt=receipt.receipt_sha256)])
            authority.authorization_verifier = grant_provider
            executor.provider = grant_provider
            return grant_provider
        restore_provider = _restore_grant(subject, "restore-provider")
        if restart_before_restore:
            # A live broker never carries the applied SID settings in its
            # running token: the restore lane must refuse while the service
            # runs (no admission, no effect) and proceed only once the
            # service is verifiably stopped with no process.
            with pytest.raises(ExecutionContractError) as caught:
                leaf.restore(executor, plan, receipt, authorization_ref="restore-once")
            assert caught.value.code == "HOST_CHANGE_SCM_BROKER_STATE_INVALID"
            assert [c for c in sdk.calls if isinstance(c, tuple) and c[0] == "change"] == [
                ("change", BROKER_NAME, 1)]
            assert store.db.execute(
                "SELECT count(*) FROM host_control_admissions WHERE phase='RESTORE'").fetchone()[0] == 0
            sdk.cfg[BROKER_NAME]["state"], sdk.cfg[BROKER_NAME]["pid"] = 1, 0
            restore_provider.close()
            restore_provider = _restore_grant(adapter._service_sid_observe(BROKER_NAME), "stopped-restore-provider")
        result = leaf.restore(executor, plan, receipt, authorization_ref="restore-once")
        assert sdk.cfg[BROKER_NAME]["sid_type"] == 0 and sdk.cfg["ComsolHost"]["sid_type"] == 3
        assert [c for c in sdk.calls if isinstance(c, tuple) and c[0] == "change"] == [
            ("change", BROKER_NAME, 1), ("change", BROKER_NAME, 0)]
        assert result["host_change_state"] == "BROKER_RESTORED_UNVERIFIED"
        assert result["primary_sid_type"] == 3 and result["broker_sid_type"] == 0
        assert store.db.execute("SELECT count(*) FROM jobs WHERE status='SUCCEEDED'").fetchone()[0] == 2
        events = [json.loads(row["metadata"])["event"] for row in store.db.execute(
            "SELECT metadata FROM job_events WHERE event='HostControlMutationJournalV2' ORDER BY id")]
        assert events.count("APPLY_STEP_INTENT") == 1 and events.count("APPLY_STEP_READBACK_VERIFIED") == 1
        assert events.count("RESTORE_STEP_INTENT") == 1 and events.count("RESTORE_STEP_READBACK_VERIFIED") == 1
        restore_provider.close()
    finally:
        provider.close()
        store.close()


def test_executor_entry_points_dispatch_the_broker_leaf(tmp_path, monkeypatch):
    # The public executor.apply/executor.restore entries must route a broker plan
    # through the same leaf: profile/plan binding, one-use provider authorization,
    # durable /9 APPLY and /10 RESTORE admissions, and dual journal receipts.
    p, plan, sdk, files, adapter, store, provider, authority, executor = _full_environment(tmp_path, monkeypatch)
    try:
        receipt = executor.apply(plan, approval=resources.HostChangeApproval(plan.sha256, "apply-once"))
        assert sdk.cfg[BROKER_NAME]["sid_type"] == 1 and sdk.cfg["ComsolHost"]["sid_type"] == 3
        backup = primary_leaf.read_backup(ROOT + "\\\\backup", hashlib.sha256(files.raw).hexdigest())
        original = backup["document"]["subject"]
        subject = adapter._service_sid_observe(BROKER_NAME)
        restore_sha = primary_leaf.digest({
            "schema": leaf.RESTORE_SCHEMA, "source_plan_sha256": plan.sha256,
            "source_receipt_sha256": receipt.receipt_sha256, "profile_sha256": p.sha256,
            "subject_sha256": primary_leaf.digest(subject), "backup_sha256": backup["raw_sha256"],
            "original_subject_sha256": primary_leaf.digest(original),
            "resource_key": receipt.actions[0]["resource_key"]})
        restore_provider = _write_provider(
            tmp_path / "restore-provider", p,
            [_grant(p, "host.change.restore", "restore-once", restore_sha, phase="RESTORE",
                    source_plan=plan.sha256, source_receipt=receipt.receipt_sha256)])
        authority.authorization_verifier = restore_provider
        executor.provider = restore_provider
        result = executor.restore(plan, receipt, authorization_ref="restore-once")
        assert result["host_change_state"] == "BROKER_RESTORED_UNVERIFIED"
        assert sdk.cfg[BROKER_NAME]["sid_type"] == 0 and sdk.cfg["ComsolHost"]["sid_type"] == 3
        with store.lock:
            sequences = [json.loads(row["baseline_json"])["mutation_sequence"]["schema"]
                         for row in store.db.execute(
                             "SELECT baseline_json FROM host_control_admissions ORDER BY rowid")]
        assert sequences == [leaf.SEQUENCE_SCHEMA_APPLY, leaf.SEQUENCE_SCHEMA_RESTORE]
        assert sequences[0].endswith("/9") and sequences[1].endswith("/10")
        restore_provider.close()
    finally:
        provider.close()
        store.close()


def test_full_apply_refusals_leave_no_effect(tmp_path, monkeypatch):
    p, plan, sdk, files, adapter, store, provider, authority, executor = _full_environment(tmp_path, monkeypatch)
    try:
        sdk.cfg["ComsolHost"]["sid_type"] = 0
        with pytest.raises(ExecutionContractError) as caught:
            leaf.apply(executor, plan, resources.HostChangeApproval(plan.sha256, "apply-once"))
        assert caught.value.code == "HOST_CHANGE_SCM_BROKER_PRIMARY_UNCONFIGURED"
        assert not [c for c in sdk.calls if isinstance(c, tuple) and c[0] == "change"]
        sdk.cfg["ComsolHost"]["sid_type"] = 3
        with pytest.raises(ExecutionContractError):
            leaf.restore(executor, plan, resources.AppliedHostChangeReceipt(
                plan.sha256, p.host_id, "windows",
                ({"action_id": "broker-sid-config", "resource_kind": "windows_service",
                  "resource_key": "x", "created_resource_sha256": "0" * 64,
                  "prior_resource_sha256": "0" * 64, "prior_backup_path": ROOT + "\\\\backup"},), "f" * 64))
        assert not [c for c in sdk.calls if isinstance(c, tuple) and c[0] == "change"]
    finally:
        provider.close()
        store.close()


@pytest.mark.parametrize("drift", ["counters", "restart", "account", "security"])
def test_apply_readback_binds_identity_but_tolerates_status_counters(tmp_path, monkeypatch, drift):
    """APPLY readback tolerates only the stable harmless status counters.

    Stable exit/checkpoint/wait-hint/controls counters may differ between
    two observations of the same stopped service without shifting the
    canonical created identity that the RESTORE lane re-derives from the
    backup.  A service restart (state/process id) inside the effect window
    is refused: the pre-effect token never acquires the new SID settings,
    so a restarted or different process must never be folded into the
    durable identity.  A logon-account or service-descriptor drift is also
    refused fail closed with no durable successful APPLY, and in every
    refused post-effect case the effect stands unwound with the drift
    visible.
    """
    p, plan, sdk, files, adapter, store, provider, authority, executor = _full_environment(tmp_path, monkeypatch)
    before = adapter._service_sid_observe(BROKER_NAME)
    original_change = sdk.change

    def change_then_drift(h, level, info):
        result = original_change(h, level, info)
        cfg = sdk.cfg_for(h)
        if drift == "counters":
            cfg.update(controls=0x1, win32_exit=109, service_exit=2, checkpoint=17, wait_hint=3000)
        elif drift == "restart":
            cfg["state"], cfg["pid"] = 4, 4242  # a restarted broker inside the effect window
        elif drift == "account":
            cfg["account"] = r"NT AUTHORITY\NETWORK SERVICE"
        else:
            cfg["security"] = _security_descriptor(ace=b"\x00\x00\x08\x00\x40\x00\x00\x00")
        return result
    sdk.a.ChangeServiceConfig2W.callback = change_then_drift
    try:
        if drift == "counters":
            receipt = leaf.apply(executor, plan, resources.HostChangeApproval(plan.sha256, "apply-once"))
            assert sdk.cfg[BROKER_NAME]["sid_type"] == 1 and sdk.cfg["ComsolHost"]["sid_type"] == 3
            observed = adapter._service_sid_observe(BROKER_NAME)
            assert observed["status"]["state"] == 1 and observed["status"]["process_id"] == 0
            backup = primary_leaf.read_backup(ROOT + "\\\\backup", hashlib.sha256(files.raw).hexdigest())
            original = backup["document"]["subject"]
            created = primary_leaf.digest({**original, "sid_type": 1})
            assert dict(receipt.actions[0])["created_resource_sha256"] == created
            assert primary_leaf.digest({**before, "sid_type": 1}) == created
        else:
            with pytest.raises(ExecutionContractError) as caught:
                leaf.apply(executor, plan, resources.HostChangeApproval(plan.sha256, "apply-once"))
            assert caught.value.code == "HOST_CHANGE_SCM_BROKER_READBACK_UNKNOWN"
            assert sdk.cfg[BROKER_NAME]["sid_type"] == 1  # effect never rolled back
            if drift == "restart":
                assert sdk.cfg[BROKER_NAME]["state"] == 4 and sdk.cfg[BROKER_NAME]["pid"] == 4242
            assert [c for c in sdk.calls if isinstance(c, tuple) and c[0] == "change"] == [
                ("change", BROKER_NAME, 1)]
            assert store.db.execute("SELECT count(*) FROM jobs WHERE status='SUCCEEDED'").fetchone()[0] == 0
    finally:
        provider.close()
        store.close()


# ---------------------------------------------------------------------------
# SCM Bootstrap RESTORE contracts for the companion broker SID leaf receipt.
# The dedicated broker receipt keeps a non-null prior_resource_sha256 (digest
# of the captured original broker subject) plus the exact plan backup path, so
# the sequence CREATE receipt path (null prior hash) can never accept it. The
# Bootstrap parse must bind the closed row to this plan/host/profile digest,
# while the actual restore lane re-verifies the pinned backup, live primary
# and broker subjects, and the durable successful APPLY job before any effect.
# ---------------------------------------------------------------------------
import threading
from concurrent.futures import ThreadPoolExecutor

from comsol_mcp import _control_daemon as daemon_module
from comsol_mcp import _windows_t037_bootstrap as bootstrap
from comsol_mcp._windows_t037 import WindowsT037ProfileV2
from comsol_mcp._windows_t037_broker import (
    SERVICE_CONTROL_STOP,
    _SCM_TEST_API_TOKEN,
    WindowsScmError,
    WindowsScmServiceBroker,
)
from tests.test_windows_t037_broker import _ScmApi


def _braw(document):
    return json.dumps(document, separators=(',', ':')).encode()


def _bwrapper(p):
    return WindowsT037ProfileV2(p, 'a' * 64, {'device': 1, 'inode': 2}, 'SOFTWARE_FIXTURE_ONLY')


def _broker_restore_document(wrapper, p, plan, receipt, *, rows=None, receipt_sha=None):
    rows = [dict(item) for item in receipt['actions']] if rows is None else rows
    return {
        'schema': bootstrap.SCHEMA, 'service_name': wrapper.service_name,
        'profile_source_sha256': wrapper.source_sha256, 'host_profile_sha256': wrapper.sha256,
        'project_id': p.project_id, 'phase': 'RESTORE', 'authorization_ref': 'restore-once',
        'plan': {'payload_json': plan.payload_json, 'sha256': plan.sha256},
        'receipt': {'plan_sha256': plan.sha256, 'host_id': p.host_id, 'platform': 'windows',
                    'actions': rows, 'receipt_sha256': receipt_sha or receipt['receipt_sha256']},
    }


def _broker_plan_and_row(tmp_path, monkeypatch):
    p, sdk, files, adapter = stack(tmp_path, monkeypatch)
    before = adapter._service_sid_observe(BROKER_NAME)
    document = leaf.broker_backup_document(adapter, p)
    plan = resources.build_host_change_plan(
        p, change_manifest=[_input_action(p, broker_desired(p), before, hashlib.sha256(document).hexdigest())],
        operator_inputs={})
    action = changes._normalize_supported_actions(plan, p)[1][0]
    row = {"action_id": action["action_id"], "resource_kind": "windows_service",
           "resource_key": action["resource_key"], "created_resource_sha256": "a" * 64,
           "prior_resource_sha256": "b" * 64, "prior_backup_path": action["proposed_backup_path"]}
    receipt_sha = primary_leaf.digest(leaf.receipt_body(plan, p, (row,)))
    return p, plan, action, {"actions": [row], "receipt_sha256": receipt_sha}


def test_bootstrap_parses_exact_dedicated_broker_receipt_without_null_prior_hash(tmp_path, monkeypatch):
    p, plan, action, crafted = _broker_plan_and_row(tmp_path, monkeypatch)
    wrapper = _bwrapper(p)
    parsed = bootstrap.parse_bootstrap(_braw(_broker_restore_document(wrapper, p, plan, crafted)), wrapper)
    assert parsed.phase == 'RESTORE' and parsed.plan.sha256 == plan.sha256
    assert parsed.receipt.receipt_sha256 == crafted['receipt_sha256']
    assert dict(parsed.receipt.actions[0]) == crafted['actions'][0]
    assert parsed.receipt.actions[0]['prior_resource_sha256'] == 'b' * 64
    assert parsed.receipt.actions[0]['prior_backup_path'] == action['proposed_backup_path']


@pytest.mark.parametrize('drift', ['digest', 'envelope_host', 'envelope_plan', 'envelope_platform',
                                   'two_rows', 'prior_null', 'prior_upper', 'backup_path_null',
                                   'backup_path_foreign', 'row_extra', 'action_id', 'resource_key'])
def test_bootstrap_refuses_broker_receipt_drift(tmp_path, monkeypatch, drift):
    p, plan, action, crafted = _broker_plan_and_row(tmp_path, monkeypatch)
    wrapper = _bwrapper(p)
    row = dict(crafted['actions'][0])
    row_changes = {
        'prior_null': {'prior_resource_sha256': None},
        'prior_upper': {'prior_resource_sha256': 'B' * 64},
        'backup_path_null': {'prior_backup_path': None},
        'backup_path_foreign': {'prior_backup_path': ROOT + '\\evil'},
        'row_extra': {'invented': True},
        'action_id': {'action_id': 'other-action'},
        'resource_key': {'resource_key': '{88888888-8888-4888-8888-888888888888}'},
    }
    doc = _broker_restore_document(wrapper, p, plan, crafted)
    if drift == 'digest':
        doc['receipt']['receipt_sha256'] = 'f' * 64
    elif drift == 'envelope_host':
        doc['receipt']['host_id'] = 'other-host'
    elif drift == 'envelope_plan':
        doc['receipt']['plan_sha256'] = '0' * 64
    elif drift == 'envelope_platform':
        doc['receipt']['platform'] = 'darwin'
    elif drift == 'two_rows':
        doc['receipt']['actions'] = [row, dict(row)]
    else:
        row.update(row_changes[drift])
        doc = _broker_restore_document(wrapper, p, plan, crafted, rows=[row],
                                       receipt_sha=primary_leaf.digest(leaf.receipt_body(plan, p, (row,))))
    with pytest.raises(ExecutionContractError) as caught:
        bootstrap.parse_bootstrap(_braw(doc), wrapper)
    assert caught.value.code == 'HOST_CHANGE_SCM_BROKER_RECEIPT_MISMATCH'


def test_bootstrap_refuses_broker_receipt_against_foreign_wrapper(tmp_path, monkeypatch):
    p, plan, action, crafted = _broker_plan_and_row(tmp_path, monkeypatch)
    wrapper = _bwrapper(p)
    doc = _broker_restore_document(wrapper, p, plan, crafted)
    from dataclasses import replace as _replace
    foreign = _bwrapper(_replace(p, profile_id='other-profile'))
    with pytest.raises(WindowsScmError) as caught:
        bootstrap.parse_bootstrap(_braw(doc), foreign)
    assert caught.value.code == 'SCM_BOOTSTRAP_PROFILE_MISMATCH'


def test_bootstrap_sequence_accepts_broker_restore_step(tmp_path, monkeypatch):
    p, plan, action, crafted = _broker_plan_and_row(tmp_path, monkeypatch)
    wrapper = _bwrapper(p)
    step = {'step_index': 0, 'phase': 'RESTORE', 'authorization_ref': 'restore-once',
            'plan': {'payload_json': plan.payload_json, 'sha256': plan.sha256},
            'receipt': {'plan_sha256': plan.sha256, 'host_id': p.host_id, 'platform': 'windows',
                        'actions': [crafted['actions'][0]], 'receipt_sha256': crafted['receipt_sha256']}}
    document = {'schema': bootstrap.SEQUENCE_SCHEMA, 'service_name': wrapper.service_name,
                'profile_source_sha256': wrapper.source_sha256, 'host_profile_sha256': wrapper.sha256,
                'project_id': p.project_id, 'phase': 'RESTORE', 'apply_plan_order': [plan.sha256],
                'steps': [step]}
    parsed = bootstrap.parse_sequence(_braw(document), wrapper)
    assert parsed.phase == 'RESTORE' and len(parsed.steps) == 1
    assert parsed.steps[0].receipt.receipt_sha256 == crafted['receipt_sha256']


def _full_bootstrap_env(tmp_path, monkeypatch, broker_baseline=0):
    p, plan, sdk, files, adapter, store, provider, authority, executor = _full_environment(
        tmp_path, monkeypatch, broker_baseline)
    daemon = daemon_module.ControlDaemon.__new__(daemon_module.ControlDaemon)
    daemon.store = store
    daemon.project_authority = authority
    wrapper = _bwrapper(p)
    daemon._windows_t037_profile = wrapper
    daemon._windows_t037_profile_path = 'public-profile'
    daemon._retained_host_control_executors = {}
    daemon._scoped_host_provider = provider
    monkeypatch.setattr('comsol_mcp._windows_t037.load_trusted_profile', lambda path: wrapper)
    monkeypatch.setattr(changes.WindowsHostChangeExecutor, 'from_trusted_profile_path',
                        classmethod(lambda cls, **kw: executor))
    return p, plan, sdk, files, adapter, store, provider, authority, executor, daemon, wrapper


def _broker_restore_sha(p, plan, receipt, adapter):
    action = changes._normalize_supported_actions(plan, p)[1][0]
    backup = primary_leaf.read_backup(action['proposed_backup_path'], action['proposed_backup_sha256'])
    original = backup['document']['subject']
    subject = adapter._service_sid_observe(BROKER_NAME)
    return primary_leaf.digest({
        'schema': leaf.RESTORE_SCHEMA, 'source_plan_sha256': plan.sha256,
        'source_receipt_sha256': receipt.receipt_sha256, 'profile_sha256': p.sha256,
        'subject_sha256': primary_leaf.digest(subject), 'backup_sha256': backup['raw_sha256'],
        'original_subject_sha256': primary_leaf.digest(original), 'resource_key': action['resource_key']})


def _bootstrap_submit(daemon, service_name, doc, monkeypatch):
    monkeypatch.setattr(bootstrap, 'read_private_bootstrap', lambda _path: _braw(doc))
    daemon.queue = ThreadPoolExecutor(max_workers=1)
    daemon._dispatch_condition = threading.Condition()
    daemon._closing = False
    daemon._control_dispatch_inflight = 0
    holder = {}
    scm_api = _ScmApi()

    def main(runtime):
        runtime.mark_running()
        try:
            holder['result'] = bootstrap.submit_bootstrap(daemon, runtime, 'private-request').result(timeout=10)
        except BaseException as error:
            holder['error'] = error
        scm_api.handler(SERVICE_CONTROL_STOP, 0, None, None)

    try:
        WindowsScmServiceBroker._for_software_test(service_name, main, api=scm_api,
                                                   token=_SCM_TEST_API_TOKEN).run()
    finally:
        daemon.queue.shutdown(wait=True)
    return holder


def test_actual_broker_apply_then_bootstrap_restore_parse_and_simulated_execution(tmp_path, monkeypatch):
    p, plan, sdk, files, adapter, store, provider, authority, executor, daemon, wrapper = _full_bootstrap_env(
        tmp_path, monkeypatch)
    try:
        receipt = leaf.apply(executor, plan, resources.HostChangeApproval(plan.sha256, "apply-once"))
        assert sdk.cfg[BROKER_NAME]["sid_type"] == 1 and sdk.cfg["ComsolHost"]["sid_type"] == 3
        doc = _broker_restore_document(wrapper, p, plan,
                                       {'actions': [dict(a) for a in receipt.actions],
                                        'receipt_sha256': receipt.receipt_sha256})
        parsed = bootstrap.parse_bootstrap(_braw(doc), wrapper)
        assert dict(parsed.receipt.actions[0]) == dict(receipt.actions[0])
        assert parsed.receipt.actions[0]['prior_resource_sha256'] is not None
        restore_provider = _write_provider(
            tmp_path / 'bootstrap-restore-provider', p,
            [_grant(p, "host.change.restore", "restore-once", _broker_restore_sha(p, plan, receipt, adapter),
                    phase="RESTORE", source_plan=plan.sha256, source_receipt=receipt.receipt_sha256)])
        authority.authorization_verifier = restore_provider
        executor.provider = restore_provider
        daemon._scoped_host_provider = restore_provider
        result = _bootstrap_submit(daemon, p.windows_isolation.service_name, doc, monkeypatch)
        assert 'error' not in result, repr(result.get('error'))
        assert result['result']['host_change_state'] == 'BROKER_RESTORED_UNVERIFIED'
        assert sdk.cfg[BROKER_NAME]['sid_type'] == 0 and sdk.cfg['ComsolHost']['sid_type'] == 3
        assert [c for c in sdk.calls if isinstance(c, tuple) and c[0] == 'change'] == [
            ('change', BROKER_NAME, 1), ('change', BROKER_NAME, 0)]
        assert store.db.execute("SELECT count(*) FROM jobs WHERE status='SUCCEEDED'").fetchone()[0] == 2
        restore_provider.close()
    finally:
        provider.close()
        store.close()


def test_broker_forged_prior_hash_parses_but_restore_refuses_without_effect(tmp_path, monkeypatch):
    p, plan, sdk, files, adapter, store, provider, authority, executor, daemon, wrapper = _full_bootstrap_env(
        tmp_path, monkeypatch)
    try:
        receipt = leaf.apply(executor, plan, resources.HostChangeApproval(plan.sha256, "apply-once"))
        forged_row = {**dict(receipt.actions[0]), 'prior_resource_sha256': 'e' * 64}
        forged_sha = primary_leaf.digest(leaf.receipt_body(plan, p, (forged_row,)))
        doc = _broker_restore_document(wrapper, p, plan,
                                       {'actions': [forged_row], 'receipt_sha256': forged_sha})
        parsed = bootstrap.parse_bootstrap(_braw(doc), wrapper)  # shape-only parse must accept
        assert parsed.receipt.actions[0]['prior_resource_sha256'] == 'e' * 64
        restore_provider = _write_provider(
            tmp_path / 'bootstrap-restore-provider', p,
            [_grant(p, "host.change.restore", "restore-once", _broker_restore_sha(p, plan, receipt, adapter),
                    phase="RESTORE", source_plan=plan.sha256, source_receipt=receipt.receipt_sha256)])
        authority.authorization_verifier = restore_provider
        executor.provider = restore_provider
        daemon._scoped_host_provider = restore_provider
        result = _bootstrap_submit(daemon, p.windows_isolation.service_name, doc, monkeypatch)
        assert 'error' in result and result['error'].code == 'HOST_CHANGE_SCM_BROKER_RECEIPT_MISMATCH'
        assert sdk.cfg[BROKER_NAME]['sid_type'] == 1  # forged prior hash never reached the broker
        assert [c for c in sdk.calls if isinstance(c, tuple) and c[0] == 'change'] == [('change', BROKER_NAME, 1)]
        assert store.db.execute(
            "SELECT count(*) FROM host_control_admissions WHERE phase='RESTORE'").fetchone()[0] == 0
        restore_provider.close()
    finally:
        provider.close()
        store.close()


def test_broker_tampered_backup_refuses_bootstrap_restore_before_admission(tmp_path, monkeypatch):
    p, plan, sdk, files, adapter, store, provider, authority, executor, daemon, wrapper = _full_bootstrap_env(
        tmp_path, monkeypatch)
    try:
        receipt = leaf.apply(executor, plan, resources.HostChangeApproval(plan.sha256, "apply-once"))
        doc = _broker_restore_document(wrapper, p, plan,
                                       {'actions': [dict(a) for a in receipt.actions],
                                        'receipt_sha256': receipt.receipt_sha256})
        assert bootstrap.parse_bootstrap(_braw(doc), wrapper).receipt.receipt_sha256 == receipt.receipt_sha256
        tampered = json.loads(files.raw)
        tampered['profile_sha256'] = 'f' * 64
        files.raw = primary_leaf.canonical(tampered)  # pinned backup bytes drift from the approved hash
        result = _bootstrap_submit(daemon, p.windows_isolation.service_name, doc, monkeypatch)
        assert 'error' in result and result['error'].code == 'HOST_CHANGE_BACKUP_MISMATCH'
        assert sdk.cfg[BROKER_NAME]['sid_type'] == 1
        assert [c for c in sdk.calls if isinstance(c, tuple) and c[0] == 'change'] == [('change', BROKER_NAME, 1)]
        assert store.db.execute(
            "SELECT count(*) FROM host_control_admissions WHERE phase='RESTORE'").fetchone()[0] == 0
    finally:
        provider.close()
        store.close()


def test_broker_missing_durable_apply_record_refuses_bootstrap_restore(tmp_path, monkeypatch):
    p, plan, sdk, files, adapter, store, provider, authority, executor, daemon, wrapper = _full_bootstrap_env(
        tmp_path, monkeypatch)
    try:
        receipt = leaf.apply(executor, plan, resources.HostChangeApproval(plan.sha256, "apply-once"))
        restore_sha = _broker_restore_sha(p, plan, receipt, adapter)
        with store.lock:
            store.db.execute("DELETE FROM operations")
            store.db.commit()
        doc = _broker_restore_document(wrapper, p, plan,
                                       {'actions': [dict(a) for a in receipt.actions],
                                        'receipt_sha256': receipt.receipt_sha256})
        assert bootstrap.parse_bootstrap(_braw(doc), wrapper).receipt.receipt_sha256 == receipt.receipt_sha256
        restore_provider = _write_provider(
            tmp_path / 'bootstrap-restore-provider', p,
            [_grant(p, "host.change.restore", "restore-once", restore_sha,
                    phase="RESTORE", source_plan=plan.sha256, source_receipt=receipt.receipt_sha256)])
        authority.authorization_verifier = restore_provider
        executor.provider = restore_provider
        daemon._scoped_host_provider = restore_provider
        result = _bootstrap_submit(daemon, p.windows_isolation.service_name, doc, monkeypatch)
        assert 'error' in result and result['error'].code == 'HOST_CHANGE_SCM_BROKER_RECEIPT_MISMATCH'
        assert sdk.cfg[BROKER_NAME]['sid_type'] == 1
        assert store.db.execute(
            "SELECT count(*) FROM host_control_admissions WHERE phase='RESTORE'").fetchone()[0] == 0
        restore_provider.close()
    finally:
        provider.close()
        store.close()


# ---------------------------------------------------------------------------
# Production dual-service lifecycle reachability.  The original elevated
# Bootstrap owner creates the companion already UNRESTRICTED (install APPLY)
# and pins the companion service DACL so the primary service SID holds only
# READ_CONTROL|SERVICE_QUERY_CONFIG|SERVICE_QUERY_STATUS (0x20005).  Under
# that frozen identity/plan/ACL the daemon-side lane has no reachable real
# effect: it must refuse the owner-installed state instead of recording an
# observation as an APPLY, and it must never run a SID mutation while the
# broker runs, because the running token never acquires the new SID
# settings.  Stop/start (SERVICE_STOP/SERVICE_START 0x30) is likewise absent
# from the grant: clean restore of a running companion must be stopped by
# an actor actually holding that right before either deletion lane compares.
# ---------------------------------------------------------------------------


def test_apply_refuses_live_broker_before_any_admission_or_effect(tmp_path, monkeypatch):
    p, plan, sdk, files, adapter, store, provider, authority, executor = _full_environment(tmp_path, monkeypatch)
    try:
        sdk.cfg[BROKER_NAME].update(state=4, pid=4242)
        with pytest.raises(ExecutionContractError) as caught:
            leaf.apply(executor, plan, resources.HostChangeApproval(plan.sha256, "apply-once"))
        assert caught.value.code == "HOST_CHANGE_SCM_BROKER_STATE_INVALID"
        assert not [c for c in sdk.calls if isinstance(c, tuple) and c[0] == "change"]
        assert store.db.execute("SELECT count(*) FROM host_control_admissions").fetchone()[0] == 0
        assert store.db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    finally:
        provider.close()
        store.close()


def test_apply_refuses_bootstrap_installed_companion_without_effect_or_admission(tmp_path, monkeypatch):
    """Bootstrap installs the companion UNRESTRICTED under the original owner.

    The daemon lane keeps no real effect in that lifecycle and must refuse
    fail closed before backup reading, admission or any SCM write; the two
    true APPLY/RESTORE receipts belong to the Bootstrap owner that performed
    and read back the service-configuration acts.
    """
    p, plan, sdk, files, adapter, store, provider, authority, executor = _full_environment(
        tmp_path, monkeypatch, broker_baseline=1)
    try:
        with pytest.raises(ExecutionContractError) as caught:
            leaf.apply(executor, plan, resources.HostChangeApproval(plan.sha256, "apply-once"))
        assert caught.value.code == "HOST_CHANGE_SCM_BROKER_ALREADY_CONFIGURED"
        assert not [c for c in sdk.calls if isinstance(c, tuple) and c[0] == "change"]
        assert store.db.execute("SELECT count(*) FROM host_control_admissions").fetchone()[0] == 0
        assert store.db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
        assert sdk.cfg[BROKER_NAME]["sid_type"] == 1 and sdk.cfg["ComsolHost"]["sid_type"] == 3
    finally:
        provider.close()
        store.close()


def test_backup_capture_requires_stopped_original(tmp_path, monkeypatch):
    p, sdk, files, adapter = stack(tmp_path, monkeypatch)
    sdk.cfg[BROKER_NAME].update(state=4, pid=4242)
    with pytest.raises(ExecutionContractError) as caught:
        leaf.broker_backup_document(adapter, p)
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_STATE_INVALID"


def test_broker_change_lane_open_exceeds_the_pinned_query_only_grant(monkeypatch):
    """Observe opens with 0x20005 (the pinned companion grant for the primary
    service SID); the SCM mutation lane additionally requires
    SERVICE_CHANGE_CONFIG and opens with 0x20007, which the pinned
    companion DACL never grants.  On a real host SCM therefore refuses the
    daemon-side configuration write with ERROR_ACCESS_DENIED before it
    happens; the software SDK here cannot hide that asymmetry, so the exact
    requested masks are pinned by this test."""
    parts = _derived_broker_sid(BROKER_NAME)[1]
    sdk = DualSDK(parts)
    api = actual(monkeypatch, sdk)
    before = scm.observe(api, BROKER_NAME)
    opens = [c[2] for c in sdk.calls if isinstance(c, tuple) and c[0] == "service" and c[1] == BROKER_NAME]
    assert opens == [0x20005]
    scm.configure_broker(api, BROKER_NAME, before, 1)
    opens = [c[2] for c in sdk.calls if isinstance(c, tuple) and c[0] == "service" and c[1] == BROKER_NAME]
    assert opens == [0x20005, 0x20007, 0x20005]


def _companion_service_sd(service_sid, primary_mask):
    from comsol_mcp import _windows_host_bootstrap as b
    owner, group, target = (b._sid_bytes("S-1-5-18"), b._sid_bytes("S-1-5-32-544"),
                            b._sid_bytes(service_sid))

    def ace(mask, sid):
        return struct.pack("<BBHI", 0, 0, 8 + len(sid), mask) + sid

    aces = ace(0xF01FF, owner) + ace(0xF01FF, group) + ace(primary_mask, target)
    sids = owner + group
    header = struct.pack("<BBHIIII", 1, 0, 0x8004, 20, 20 + len(owner), 0, 20 + len(sids))
    acl = struct.pack("<BBHHH", 2, 0, 8 + len(aces), 3, 0) + aces
    return header + sids + acl


def test_pinned_companion_service_dacl_grants_query_only_rights():
    """The Bootstrap-pinned companion DACL is exactly SY/BA full plus the
    primary service SID at 0x20005 (READ_CONTROL|QUERY_CONFIG|QUERY_STATUS).
    Bootstrap's own security check accepts that shape and rejects the
    widened 0x20007 grant, so no configuration write or start/stop right is
    ever granted to the restricted daemon; widening the grant would be a
    plan/profile identity change, never a runtime relaxation."""
    from comsol_mcp import _windows_host_bootstrap as b
    service_sid = "S-1-5-80-1-2-3-4-5"
    raw = _companion_service_sd(service_sid, 0x20005)
    decoded = b.decode_sd(raw)
    assert decoded["owner"] == "S-1-5-18" and decoded["group"] == "S-1-5-32-544"
    assert (0, 0, 0x20005, service_sid) in decoded["aces"]
    assert not any(mask & (0x2 | 0x10 | 0x20) for kind, flags, mask, sid in decoded["aces"]
                   if sid == service_sid)
    b.check_security(raw, service=True, service_sid=service_sid)
    with pytest.raises(b.BootstrapError) as caught:
        b.check_security(_companion_service_sd(service_sid, 0x20007), service=True, service_sid=service_sid)
    assert caught.value.code == "SD_POLICY"
    with pytest.raises(b.BootstrapError) as caught:
        b.check_security(_companion_service_sd(service_sid, 0x20035), service=True, service_sid=service_sid)
    assert caught.value.code == "SD_POLICY"


def test_bootstrap_companion_receipt_linkage_blocked_and_gate_refuses_genuine_receipt(tmp_path, monkeypatch):
    """W30: genuine companion APPLY/RESTORE receipts belong to the Bootstrap owner.

    The real CompanionServiceInstaller software fixture mints its original-owner
    receipt in-process; this daemon still refuses it and reports the linkage as
    BLOCKED for effects: the signed-transfer and durable-ledger mechanism does
    not itself authorize this host.change effect lane. A bare document keeps
    refusing. The leaf never adopts daemon-readable bookkeeping or its
    query-only readback as a substitute APPLY, and its own one-row receipt
    verifier keeps rejecting the Bootstrap document. Durable-acceptance
    verification is the separate ledger-bound lane tested in
    tests/test_windows_scm_broker_receipt_bridge.py.
    """
    from comsol_mcp import _windows_bootstrap_companion_receipts as companion_receipts
    from comsol_mcp import _windows_host_bootstrap as bootstrap
    from tests.test_windows_host_bootstrap_companion import environment, owner_of

    status = leaf.bootstrap_receipt_linkage_status()
    assert status["schema"] == leaf.BOOTSTRAP_RECEIPT_LINKAGE_SCHEMA
    assert status["host_change_receipt_linkage"] == "BLOCKED_RECEIPT_OWNER_UNPROVEN_ACROSS_PROCESSES"
    assert status["bootstrap_companion_receipts"] == "ORIGINAL_IN_PROCESS_OWNER_ONLY"
    assert status["daemon_side_evidence"] == "QUERY_ONLY_READBACK_NOT_EFFECT"
    assert status["minting_an_apply_receipt_from_readback"] == "FORBIDDEN"
    assert len(status["required_proofs"]) == 3

    monkeypatch.setattr(bootstrap, "_retained_companions", [])
    plan, backend = environment()
    installer, intent = owner_of(plan, backend)
    installer.prepare()
    installer.apply()
    assert isinstance(installer._apply_receipt, companion_receipts.CompanionReceipt)
    assert installer._apply_receipt.schema == companion_receipts.APPLY_SCHEMA
    document = installer._apply_receipt.document()
    assert document["intent_sha256"] == intent.sha256 and document["created_sid_type"] == 1
    with pytest.raises(ExecutionContractError) as caught:
        leaf.verify_bootstrap_companion_receipt(document)
    assert caught.value.code == "HOST_CHANGE_SCM_BROKER_RECEIPT_OWNER_UNPROVEN"

    p, env_plan, sdk, files, adapter, store, provider, authority, executor = _full_environment(
        tmp_path, monkeypatch, broker_baseline=1)
    try:
        with pytest.raises(ExecutionContractError) as caught:
            leaf.verify_receipt(env_plan, p, document)
        assert caught.value.code == "HOST_CHANGE_SCM_BROKER_RECEIPT_MISMATCH"
        assert not [c for c in sdk.calls if isinstance(c, tuple) and c[0] == "change"]
    finally:
        provider.close()
        store.close()

