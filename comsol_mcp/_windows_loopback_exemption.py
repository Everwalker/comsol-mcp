"""Reversible AppContainer loopback exemption leaf for the host.change lifecycle.

One plan-bound CREATE action adds exactly the trusted profile's AppContainer SID
to the machine-wide loopback exemption list. The complete original list (every
SID and every SID_AND_ATTRIBUTES.Attributes value, in order) is captured live,
persisted in the durable OperationStore admission baseline before any effect,
and restored exactly on rollback. External changes are never overwritten: any
drift is refused fail-closed. The returned native array is treated as opaque
and is intentionally never CoTaskMemFree'd.

The OS surface is not atomic. NetworkIsolationGetAppContainerConfig and
NetworkIsolationSetAppContainerConfig have no compare-and-swap, so a third
party can change the list in any interval, including between the captured
baseline and the Set. The leaf narrows that window by re-reading the live list
immediately before each Set and aborting without an effect when it differs from
the journaled expectation, but it cannot close it: a change landing between the
pre-effect read and the Set is still an unavoidable race, which is why every
effect is followed by a full-list readback and any mismatch keeps the durable
state RECOVERY_REQUIRED instead of claiming success.

A CREATE whose target SID is already in the live list performs no Set. It is
admitted as an explicit plan-bound NO-OP instead of a refusal. The union with
the captured baseline is the identical ordered
list, so the effect is journaled as the explicit mode NO_OP_TARGET_PREEXISTING:
its verification is a full-list readback at the effect boundary, the journal
and receipt bind prior and created to that one exact digest, and every
pre-existing SID keeps its original attributes and position. The matching
restore revalidates the live list against that same exact baseline and then
marks success with no Set, because the pre-existing entry belongs to another
principal and neither phase may remove or rewrite it. Drift before either
verified effect is refused fail-closed. When the target is absent the original
ADD_TARGET apply/restore semantics are unchanged, and an apply journal written
before this mode exists validates as ADD_TARGET.

ABI: Microsoft netfw.h
  DWORD NetworkIsolationGetAppContainerConfig(DWORD* sidCount,
                                              SID_AND_ATTRIBUTES** sids);
  DWORD NetworkIsolationSetAppContainerConfig(DWORD sidCount,
                                              SID_AND_ATTRIBUTES* sids);
Win64 natural alignment; PSID is a raw pointer and Attributes is a DWORD.
"""
from __future__ import annotations

import ctypes as C
import hashlib
import json
import os
import re
from typing import Any, Mapping

from ._execution_contract import ExecutionContractError
from . import _w26_os_resources as resources

DESIRED_SCHEMA = "comsol-mcp.windows-loopback-exemption-config/1"
CONFIG_SCHEMA = "comsol-mcp.windows-loopback-config/1"
BASELINE_SCHEMA = "comsol-mcp.windows-loopback-baseline/1"
RESTORE_BINDING_SCHEMA = "comsol-mcp.windows-loopback-restore-binding/1"
RESTORE_BODY_SCHEMA = "comsol-mcp.windows-loopback-restore/1"
APPLY_SEQUENCE_SCHEMA = "comsol-mcp.host-control-mutation-sequence/7"
RESTORE_SEQUENCE_SCHEMA = "comsol-mcp.host-control-mutation-sequence/8"
RECEIPT_SCHEMA = "comsol-mcp.applied-host-change-receipt/5"

# Journaled effect classes. A missing loopback_apply_mode on an older durable
# journal means ADD_TARGET, which is exactly what that journal recorded.
MODE_ADD_TARGET = "ADD_TARGET"
MODE_NO_OP_PREEXISTING = "NO_OP_TARGET_PREEXISTING"
APPLY_NO_OP_STATE = "APPLIED_NO_OP_TARGET_PREEXISTING_READBACK_VERIFIED"
RESTORE_NO_OP_STATE = "RESTORED_NO_OP_TARGET_PREEXISTING_UNCHANGED"

MAX_LIST_ENTRIES = 2048
MAX_SID_BYTES = 8 + 4 * 64
MAX_BASELINE_BYTES = 768 * 1024

_SHA = re.compile(r"\A[0-9a-f]{64}\Z")
_SID_TEXT = re.compile(r"\AS-1-(\d{1,16})(?:-(\d{1,10})){0,64}\Z")


def fail(code: str, message: str) -> None:
    raise ExecutionContractError(code, message, safe_retry=False, stage="pre_dispatch")


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def _is_sha(value: Any) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def sid_bytes_from_text(text: str) -> bytes:
    """Encode a canonical decimal SID string into its exact memory layout."""
    if _SID_TEXT.fullmatch(text) is None:
        fail("HOST_CHANGE_LOOPBACK_SID_INVALID",
             "only canonical decimal SID strings with at most 64 sub-authorities are supported")
    parts = text.split("-")
    identifier = int(parts[2])
    sub_authorities = [int(item) for item in parts[3:]]
    if identifier > 0xFFFFFFFFFFFF or any(item > 0xFFFFFFFF for item in sub_authorities):
        fail("HOST_CHANGE_LOOPBACK_SID_INVALID", "SID authority value exceeds the MS-DTYP range")
    return (bytes((1, len(sub_authorities)))
            + identifier.to_bytes(6, "big")
            + b"".join(item.to_bytes(4, "little") for item in sub_authorities))


def sid_text_from_bytes(raw: bytes) -> str:
    """Derive the canonical decimal SID string from exact memory-layout bytes."""
    if (not isinstance(raw, bytes) or len(raw) < 8 or len(raw) > MAX_SID_BYTES
            or raw[0] != 1 or len(raw) != 8 + 4 * raw[1]):
        fail("HOST_CHANGE_LOOPBACK_SID_INVALID", "SID bytes are not a supported revision-1 layout")
    identifier = int.from_bytes(raw[2:8], "big")
    sub_authorities = [int.from_bytes(raw[8 + 4 * index:12 + 4 * index], "little")
                       for index in range(raw[1])]
    return "S-1-" + str(identifier) + "".join("-" + str(item) for item in sub_authorities)


def validate_entry(entry: Any) -> dict[str, Any]:
    """Return the validated copy of one {sid_string, sid_hex, attributes} entry."""
    if not isinstance(entry, Mapping) or set(entry) != {"sid_string", "sid_hex", "attributes"}:
        fail("HOST_CHANGE_LOOPBACK_ENTRY_INVALID", "loopback entry fields are not exactly closed")
    sid_hex, sid_string, attributes = entry["sid_hex"], entry["sid_string"], entry["attributes"]
    if (not isinstance(sid_hex, str) or not sid_hex or len(sid_hex) % 2
            or re.fullmatch(r"[0-9a-f]+", sid_hex) is None
            or not isinstance(sid_string, str) or type(attributes) is not int
            or not 0 <= attributes <= 0xFFFFFFFF):
        fail("HOST_CHANGE_LOOPBACK_ENTRY_INVALID", "loopback entry field values are malformed")
    raw = bytes.fromhex(sid_hex)
    if sid_text_from_bytes(raw) != sid_string:
        fail("HOST_CHANGE_LOOPBACK_ENTRY_INVALID",
             "loopback entry SID text does not match its exact SID bytes")
    return {"sid_string": sid_string, "sid_hex": sid_hex, "attributes": attributes}


def validate_entries(entries: Any) -> list[dict[str, Any]]:
    if (not isinstance(entries, (list, tuple)) or len(entries) > MAX_LIST_ENTRIES
            or any(not isinstance(item, Mapping) for item in entries)):
        fail("HOST_CHANGE_LOOPBACK_LIST_INVALID", "loopback configuration list is malformed or unbounded")
    validated = [validate_entry(item) for item in entries]
    if len({item["sid_hex"] for item in validated}) != len(validated):
        fail("HOST_CHANGE_LOOPBACK_LIST_INVALID", "loopback configuration contains duplicate SIDs")
    if len(canonical(validated).encode("utf-8")) > MAX_BASELINE_BYTES:
        fail("HOST_CHANGE_LOOPBACK_LIST_INVALID", "loopback configuration exceeds its durable bound")
    return validated


def config_sha(entries: list[dict[str, Any]]) -> str:
    return digest({"schema": CONFIG_SCHEMA, "entries": entries})


def target_entry(policy: Any) -> dict[str, Any]:
    raw = sid_bytes_from_text(policy.appcontainer_sid)
    entry = validate_entry({"sid_string": policy.appcontainer_sid,
                            "sid_hex": raw.hex(), "attributes": 0})
    if entry["sid_hex"] == "010100000000000100000000":
        fail("HOST_CHANGE_LOOPBACK_SID_INVALID", "the world SID cannot receive a loopback exemption")
    return entry


class LoopbackApiError(RuntimeError):
    """Typed native failure; the caller decides the durable unknown state."""

    def __init__(self, code: str, message: str, *, hresult: int | None = None):
        super().__init__(message)
        self.code, self.hresult = code, hresult


class _SidAttributes(C.Structure):
    _fields_ = [("Sid", C.c_void_p), ("Attributes", C.c_uint32)]


DWORD = C.c_uint32


class FirewallapiLoopbackApi:
    """Actual Firewallapi.dll binding with the exact netfw.h argument order.

    Every array returned by NetworkIsolationGetAppContainerConfig is opaque:
    its pointer is retained for the process lifetime and never CoTaskMemFree'd.
    """

    def __init__(self) -> None:
        if os.name != "nt":
            raise LoopbackApiError("HOST_CHANGE_LOOPBACK_WINDOWS_REQUIRED",
                                   "native loopback mutation is available only on Windows")
        self._bind()

    def _bind(self) -> None:
        """Bind the netfw.h surface; separated so offline ABI tests can bind it."""
        try:
            self.firewall = C.WinDLL("Firewallapi.dll", use_last_error=True, winmode=0x800)
            self.advapi = C.WinDLL("advapi32.dll", use_last_error=True, winmode=0x800)
        except OSError as exc:
            raise LoopbackApiError("HOST_CHANGE_LOOPBACK_LIBRARY_UNAVAILABLE",
                                   "Firewallapi.dll or advapi32.dll could not be loaded") from exc
        self.get_config = self.firewall.NetworkIsolationGetAppContainerConfig
        self.set_config = self.firewall.NetworkIsolationSetAppContainerConfig
        self.get_config.argtypes = (C.POINTER(DWORD), C.POINTER(C.POINTER(_SidAttributes)))
        self.get_config.restype = DWORD
        self.set_config.argtypes = (DWORD, C.POINTER(_SidAttributes))
        self.set_config.restype = DWORD
        self.is_valid_sid = self.advapi.IsValidSid
        self.is_valid_sid.argtypes = (C.c_void_p,)
        self.is_valid_sid.restype = C.c_int
        self.length_sid = self.advapi.GetLengthSid
        self.length_sid.argtypes = (C.c_void_p,)
        self.length_sid.restype = DWORD
        self.keepalive: list[Any] = []

    def _hresult(self, raw: Any, function: str) -> int:
        value = getattr(raw, "value", raw)
        if type(value) is not int or not 0 <= value <= 0xFFFFFFFF:
            raise LoopbackApiError("HOST_CHANGE_LOOPBACK_NATIVE_RETURN",
                                   f"{function} did not return a strict DWORD status")
        if value != 0:
            raise LoopbackApiError("HOST_CHANGE_LOOPBACK_NATIVE_FAILURE",
                                   f"{function} failed with DWORD status 0x{value:08X}",
                                   hresult=value & 0xFFFFFFFF)
        return 0

    def read(self) -> list[dict[str, Any]]:
        count = DWORD(0)
        array = C.POINTER(_SidAttributes)()
        self._hresult(self.get_config(count, C.byref(array)),
                      "NetworkIsolationGetAppContainerConfig")
        number = count.value
        if type(number) is not int or not 0 <= number <= MAX_LIST_ENTRIES:
            raise LoopbackApiError("HOST_CHANGE_LOOPBACK_NATIVE_SHAPE",
                                   "returned loopback entry count is malformed or unbounded")
        if array:
            # Opaque retention: the original pointer is never CoTaskMemFree'd.
            self.keepalive.append(array)
        if number == 0:
            if array:
                raise LoopbackApiError("HOST_CHANGE_LOOPBACK_NATIVE_SHAPE",
                                       "a null-count read returned a non-null array")
            return []
        if not array:
            raise LoopbackApiError("HOST_CHANGE_LOOPBACK_NATIVE_SHAPE",
                                   "a positive-count read returned a null array")
        entries: list[dict[str, Any]] = []
        for index in range(number):
            sid = array[index].Sid
            attributes = array[index].Attributes
            if not sid or not self.is_valid_sid(sid):
                raise LoopbackApiError("HOST_CHANGE_LOOPBACK_NATIVE_SHAPE",
                                       "a returned loopback SID is null or invalid")
            length = self.length_sid(sid)
            if type(length) is not int or not 8 <= length <= MAX_SID_BYTES:
                raise LoopbackApiError("HOST_CHANGE_LOOPBACK_NATIVE_SHAPE",
                                       "GetLengthSid returned an unsupported SID length")
            raw = C.string_at(sid, length)
            entries.append(validate_entry({"sid_string": sid_text_from_bytes(raw),
                                           "sid_hex": raw.hex(), "attributes": int(attributes)}))
        if len({item["sid_hex"] for item in entries}) != len(entries):
            raise LoopbackApiError("HOST_CHANGE_LOOPBACK_NATIVE_SHAPE",
                                   "the returned loopback list contains duplicate SIDs")
        return entries

    def write(self, entries: list[dict[str, Any]]) -> None:
        buffers: list[Any] = []
        rows: list[_SidAttributes] = []
        for entry in entries:
            raw = bytes.fromhex(entry["sid_hex"])
            if not 8 <= len(raw) <= MAX_SID_BYTES or raw[0] != 1:
                raise LoopbackApiError("HOST_CHANGE_LOOPBACK_ENTRY_INVALID",
                                       "a reconstructed SID is outside the supported layout")
            buffer = C.create_string_buffer(raw, len(raw))
            buffers.append(buffer)
            rows.append(_SidAttributes(C.addressof(buffer), entry["attributes"]))
        array = (_SidAttributes * len(rows))(*rows) if rows else None
        # Retain every SID buffer and array for the process lifetime; nothing
        # here is ever freed, matching the opaque-array contract.
        self.keepalive.append((buffers, array))
        self._hresult(self.set_config(len(rows), array),
                      "NetworkIsolationSetAppContainerConfig")


class _SoftwareBridge:
    """Synthetic list state supplied by the software-test API object."""

    def __init__(self, api: Any) -> None:
        if (not callable(getattr(api, "_loopback_get", None))
                or not callable(getattr(api, "_loopback_set", None))):
            fail("HOST_CHANGE_LOOPBACK_API_REQUIRED",
                 "the software-test API must provide _loopback_get and _loopback_set")
        self.api = api

    def read(self) -> list[dict[str, Any]]:
        return validate_entries(self.api._loopback_get())

    def write(self, entries: list[dict[str, Any]]) -> None:
        self.api._loopback_set([dict(item) for item in entries])


class _NativeBridge:
    def __init__(self, api: Any) -> None:
        self.api = api

    def read(self) -> list[dict[str, Any]]:
        return validate_entries(self.api.read())

    def write(self, entries: list[dict[str, Any]]) -> None:
        self.api.write(entries)


def config_bridge(executor: Any) -> Any:
    """Bind one configuration reader/writer to the exact executor lifecycle."""
    if executor.software_only:
        return _SoftwareBridge(executor.api)
    native = getattr(executor, "_loopback_native_api", None)
    if native is None:
        try:
            native = FirewallapiLoopbackApi()
        except LoopbackApiError as exc:
            raise ExecutionContractError(exc.code, str(exc), safe_retry=False,
                                         stage="pre_dispatch") from exc
        executor._loopback_native_api = native
    return _NativeBridge(native)


def is_leaf(actions: Any) -> bool:
    return any(isinstance(action, dict) and isinstance(action.get("desired"), dict)
               and action["desired"].get("schema") == DESIRED_SCHEMA for action in actions)


def validate_desired(desired: Any, profile: Any) -> None:
    policy = profile.windows_isolation
    fields = {"schema", "service_name", "appcontainer_sid", "profile_id", "policy_sha256"}
    if (set(desired) != fields or desired.get("schema") != DESIRED_SCHEMA
            or profile.platform != "windows" or policy is None):
        fail("HOST_CHANGE_LOOPBACK_DESIRED_INVALID", "closed loopback exemption desired fields required")
    if (desired["service_name"] != policy.service_name
            or desired["appcontainer_sid"] != policy.appcontainer_sid
            or desired["profile_id"] != profile.applied_policy_id
            or desired["policy_sha256"] != resources._sha256(policy.as_dict())):
        fail("HOST_CHANGE_LOOPBACK_PROFILE_MISMATCH",
             "the loopback exemption target differs from the exact trusted profile AppContainer identity")
    target_entry(policy)


def normalize(payload: Mapping[str, Any], profile: Any) -> dict[str, Any]:
    actions = payload["change_manifest"]
    if len(actions) != 1 or actions[0]["resource_kind"] != "windows_loopback_exemption":
        fail("HOST_CHANGE_LOOPBACK_MIXED_PLAN",
             "the loopback exemption requires one exclusive plan-bound action; it is never an implicit side effect")
    source = actions[0]
    if source["operation"] != "CREATE":
        fail("HOST_CHANGE_LOOPBACK_OPERATION_UNSUPPORTED",
             "only an explicit CREATE exemption is supported; the baseline is always re-observed live")
    validate_desired(source["desired"], profile)
    return {**source, "resource_key": source["ownership_guid"],
            "plan_sha256": resources._sha256(payload)}


def _check_leaf_document(baseline: Any, *, phase: str) -> dict[str, Any]:
    if (not isinstance(baseline, dict)
            or baseline.get("loopback_leaf_schema") != DESIRED_SCHEMA
            or not isinstance(baseline.get("loopback_baseline"), dict)
            or not isinstance(baseline.get("loopback_target"), dict)):
        fail("HOST_CONTROL_JOURNAL_CORRUPT", "loopback journal leaf binding is absent")
    document = baseline["loopback_baseline"]
    if (set(document) != {"schema", "entries", "baseline_sha256"}
            or document.get("schema") != BASELINE_SCHEMA or not _is_sha(document.get("baseline_sha256"))):
        fail("HOST_CONTROL_JOURNAL_CORRUPT", "loopback baseline record is malformed")
    entries = validate_entries(document.get("entries"))
    if config_sha(entries) != document["baseline_sha256"]:
        fail("HOST_CONTROL_JOURNAL_CORRUPT", "loopback baseline digest differs from its exact entries")
    target = validate_entry(baseline["loopback_target"])
    mode = baseline.get("loopback_apply_mode", MODE_ADD_TARGET)
    if mode not in (MODE_ADD_TARGET, MODE_NO_OP_PREEXISTING):
        fail("HOST_CONTROL_JOURNAL_CORRUPT", "loopback journal effect mode is outside the closed set")
    if (any(item["sid_hex"] == target["sid_hex"] for item in entries)
            != (mode == MODE_NO_OP_PREEXISTING)):
        fail("HOST_CONTROL_JOURNAL_CORRUPT",
             "the loopback target's presence in the captured baseline differs from the journaled effect mode")
    expected_dependency = digest({"target": target, "baseline": document})
    if baseline.get("dependency_sha256") != expected_dependency:
        fail("HOST_CONTROL_JOURNAL_CORRUPT", "loopback dependency digest differs from target plus baseline")
    sequence = baseline.get("mutation_sequence")
    expected_schema = APPLY_SEQUENCE_SCHEMA if phase == "APPLY" else RESTORE_SEQUENCE_SCHEMA
    if (not isinstance(sequence, dict) or set(sequence) != {"schema", "phase", "plan_sha256", "steps"}
            or sequence.get("schema") != expected_schema or sequence.get("phase") != phase
            or not _is_sha(sequence.get("plan_sha256"))
            or not isinstance(sequence.get("steps"), list) or len(sequence["steps"]) != 1):
        fail("HOST_CONTROL_JOURNAL_CORRUPT", "loopback admitted mutation sequence is malformed")
    return {"entries": entries, "target": target, "baseline_document": document,
            "sequence": sequence, "mode": mode}


def validate_journal_leaf(baseline: Any, row: Mapping[str, Any]) -> None:
    if row.get("phase") != "APPLY":
        fail("HOST_CONTROL_JOURNAL_CORRUPT", "loopback apply leaf validation requires the APPLY phase")
    checked = _check_leaf_document(baseline, phase="APPLY")
    step = checked["sequence"]["steps"][0]
    if (not isinstance(step, dict)
            or step.get("step_index") != 0 or type(step.get("step_index")) is not int
            or step.get("resource_kind") != "windows_loopback_exemption"
            or not isinstance(step.get("action_id"), str) or not step["action_id"]
            or not _is_sha(step.get("identity_sha256"))
            or step.get("dependency_sha256") != baseline.get("dependency_sha256")
            or step.get("expected_resource_sha256") is not None
            or checked["sequence"].get("plan_sha256") != row.get("plan_sha256")):
        fail("HOST_CONTROL_JOURNAL_CORRUPT", "loopback apply journal step differs from its leaf binding")


def validate_restore_journal_leaf(baseline: Any, row: Mapping[str, Any]) -> None:
    if row.get("phase") != "RESTORE":
        fail("HOST_CONTROL_JOURNAL_CORRUPT", "loopback restore leaf validation requires the RESTORE phase")
    checked = _check_leaf_document(baseline, phase="RESTORE")
    entries, target, document = checked["entries"], checked["target"], checked["baseline_document"]
    restore = baseline.get("loopback_restore")
    binding_fields = {"schema", "source_operation_id", "source_job_id", "source_admission_id",
                      "source_result_sha256", "restore_body"}
    if (not isinstance(restore, dict) or set(restore) != binding_fields
            or restore.get("schema") != RESTORE_BINDING_SCHEMA
            or not all(isinstance(restore.get(key), str) and restore[key]
                       for key in ("source_operation_id", "source_job_id", "source_admission_id"))
            or not _is_sha(restore.get("source_result_sha256"))
            or restore.get("source_operation_id") == row.get("operation_id")
            or restore.get("source_job_id") == row.get("job_id")
            or restore.get("source_admission_id") == row.get("admission_id")):
        fail("HOST_CONTROL_JOURNAL_CORRUPT", "loopback restore source binding is absent or self-referential")
    body = restore.get("restore_body")
    body_fields = {"schema", "source_plan_sha256", "source_receipt_sha256", "profile_sha256",
                   "resource_key", "operation", "baseline_sha256", "expected_current_config_sha256",
                   "acceptance_target"}
    if (not isinstance(body, dict) or set(body) != body_fields
            or body.get("schema") != RESTORE_BODY_SCHEMA
            or body.get("source_plan_sha256") != row.get("source_plan_sha256")
            or body.get("source_receipt_sha256") != row.get("source_receipt_sha256")
            or body.get("profile_sha256") != row.get("profile_sha256")
            or body.get("operation") != "RESTORE_BASELINE"
            or body.get("acceptance_target") != "FULL_LIST_READBACK_EXACT"
            or not all(_is_sha(body.get(key)) for key in
                       ("source_plan_sha256", "source_receipt_sha256", "profile_sha256",
                        "baseline_sha256", "expected_current_config_sha256"))
            or body.get("baseline_sha256") != document["baseline_sha256"]
            or digest(body) != row.get("plan_sha256")):
        fail("HOST_CONTROL_JOURNAL_CORRUPT", "loopback deterministic restore digest differs from its admission")
    expected_post = config_sha(entries if checked["mode"] == MODE_NO_OP_PREEXISTING
                               else entries + [target])
    if body.get("expected_current_config_sha256") != expected_post:
        fail("HOST_CONTROL_JOURNAL_CORRUPT",
             "loopback restore expectation differs from the effect bound to its journal mode")
    step = checked["sequence"]["steps"][0]
    if (not isinstance(step, dict) or step.get("step_index") != 0
            or type(step.get("step_index")) is not int
            or step.get("resource_kind") != "windows_loopback_exemption"
            or not isinstance(step.get("action_id"), str) or not step["action_id"]
            or not _is_sha(step.get("identity_sha256"))
            or step.get("dependency_sha256") != baseline.get("dependency_sha256")
            or step.get("expected_resource_sha256") != expected_post):
        fail("HOST_CONTROL_JOURNAL_CORRUPT", "loopback restore journal step differs from its leaf binding")


def _current_binding(executor: Any) -> dict[str, Any]:
    if executor.software_only:
        policy = executor.profile.windows_isolation
        return {"host_id": executor.profile.host_id,
                "host_fingerprint_sha256": policy.host_fingerprint_sha256,
                "root_identity": {"device": executor.profile.root.volume_id,
                                  "inode": executor.profile.root.file_id},
                "root_security_sha256": None,
                "service_token_sid": policy.service_logon_sid,
                "evidence_classification": "SOFTWARE_ONLY"}
    from ._windows_host_change import _current_windows_binding
    return _current_windows_binding(executor.profile)


def _leaf_admission_baseline(executor: Any, action: Mapping[str, Any], entries: list[dict[str, Any]],
                             *, phase: str, plan_sha: str, expected: str | None,
                             restore_binding: Mapping[str, Any] | None = None,
                             mode: str = MODE_ADD_TARGET) -> dict[str, Any]:
    policy = executor.profile.windows_isolation
    target = target_entry(policy)
    baseline_document = {"schema": BASELINE_SCHEMA, "entries": entries,
                         "baseline_sha256": config_sha(entries)}
    dependency = digest({"target": target, "baseline": baseline_document})
    document = {"loopback_leaf_schema": DESIRED_SCHEMA, "loopback_target": target,
                "loopback_baseline": baseline_document, "loopback_apply_mode": mode,
                "current_binding": _current_binding(executor),
                "dependency_sha256": dependency,
                "mutation_sequence": {
                    "schema": APPLY_SEQUENCE_SCHEMA if phase == "APPLY" else RESTORE_SEQUENCE_SCHEMA,
                    "phase": phase, "plan_sha256": plan_sha,
                    "steps": [{"step_index": 0, "action_id": action["action_id"],
                               "resource_kind": "windows_loopback_exemption",
                               "resource_key": action["resource_key"],
                               "identity_sha256": action["desired_identity_sha256"],
                               "dependency_sha256": dependency,
                               "expected_resource_sha256": expected}]}}
    if restore_binding is not None:
        document["loopback_restore"] = dict(restore_binding)
    return document


def _unknown_result(executor: Any, phase: str, *, cause: BaseException,
                    compensation: str | None,
                    write_attempted: bool = True) -> dict[str, Any]:
    result = {"success": False, "operation": f"host.change.{phase.lower()}",
              "execution_state": "UNKNOWN", "host_change_state": "RECOVERY_REQUIRED",
              "effective_policy_state": "UNVERIFIED", "safe_retry": False,
              "cause_code": getattr(cause, "code", type(cause).__name__),
              "loopback_postimage_state": "UNVERIFIED",
              "loopback_write_attempted": bool(write_attempted),
              "evidence_classification": ("SOFTWARE_ONLY" if executor.software_only
                                          else "WINDOWS_NATIVE_READBACK_ONLY")}
    if compensation is not None:
        result["loopback_compensation_state"] = compensation
    if isinstance(cause, LoopbackApiError) and cause.hresult is not None:
        # Canonical bounded diagnostic: the native 32-bit return code, kept in
        # the existing hresult field, as a fixed 8-digit uppercase hex literal.
        # Firewallapi returns DWORD Windows error values. Signed int32 and
        # unsigned uint32 representations of the same value canonicalize
        # identically; non-int or out-of-int32/uint32-range values are
        # malformed and omitted. Only the masked integer is emitted, never the
        # exception message or any other cause text, so no credential-bearing
        # string can enter the durable result.
        raw = cause.hresult
        if type(raw) is int and -2**31 <= raw < 2**32:
            result["hresult"] = f"0x{raw & 0xFFFFFFFF:08X}"
    return result


def _compensate(bridge: Any, baseline_entries: list[dict[str, Any]],
                desired_entries: list[dict[str, Any]]) -> str:
    """Observe a failed readback without issuing another privileged write."""
    try:
        observed = bridge.read()
    except BaseException:
        return "READ_FAILED"
    if observed == baseline_entries:
        return "NO_EFFECT_CONFIRMED"
    if observed != desired_entries:
        return "INTERFERENCE_PRESERVED"
    return "EFFECT_PRESENT_RECOVERY_REQUIRED"


def _restore_recovery(bridge: Any, baseline_entries: list[dict[str, Any]],
                      expected_post_entries: list[dict[str, Any]]) -> str:
    """Observe a failed restore readback without replaying the Set."""
    try:
        observed = bridge.read()
    except BaseException:
        return "READ_FAILED"
    if observed == baseline_entries:
        return "BASELINE_RESTORED_VERIFIED"
    if observed != expected_post_entries:
        return "INTERFERENCE_PRESERVED"
    return "APPLIED_STATE_RECOVERY_REQUIRED"


def receipt_body(plan: Any, profile: Any, actions: Any) -> dict[str, Any]:
    return {"schema": RECEIPT_SCHEMA, "plan_sha256": plan.sha256, "host_id": profile.host_id,
            "platform": "windows", "actions": [dict(item) for item in actions]}


def _apply_intent(action: Mapping[str, Any], dependency: str) -> dict[str, Any]:
    return {"step_index": 0, "action_id": action["action_id"],
            "resource_kind": "windows_loopback_exemption", "resource_key": action["resource_key"],
            "desired_identity_sha256": action["desired_identity_sha256"],
            "dependency_sha256": dependency}


def apply(executor: Any, plan: Any, approval: Any) -> Any:
    from ._windows_host_change import _normalize_supported_actions
    payload, actions = _normalize_supported_actions(plan, executor.profile)
    if len(actions) != 1 or not is_leaf(payload["change_manifest"]):
        fail("HOST_CHANGE_LOOPBACK_MIXED_PLAN", "one exclusive loopback exemption leaf is required")
    action = actions[0]
    profile = executor.profile
    policy = profile.windows_isolation
    bridge = config_bridge(executor)
    baseline_entries = bridge.read()
    target = target_entry(policy)
    # A live list that already contains the exact target SID needs no Set: its
    # union with the captured baseline is the identical ordered list, so the
    # admitted effect is the readback-only NO-OP below and the pre-existing
    # entry keeps its original attributes and position.
    no_op = any(item["sid_hex"] == target["sid_hex"] for item in baseline_entries)
    mode = MODE_NO_OP_PREEXISTING if no_op else MODE_ADD_TARGET
    desired_entries = baseline_entries if no_op else baseline_entries + [target]
    baseline = _leaf_admission_baseline(executor, action, baseline_entries, phase="APPLY",
                                        plan_sha=plan.sha256, expected=None, mode=mode)
    validate_journal_leaf(baseline, {"phase": "APPLY", "plan_sha256": plan.sha256,
                                     "operation_id": "apply-candidate", "job_id": "apply-candidate-job",
                                     "admission_id": "apply-candidate-admission"})
    admission = executor._admit(phase="APPLY", plan_sha256=plan.sha256, approval=approval, baseline=baseline,
                                plan=plan)
    write_attempted = False
    compensated = False
    try:
        executor._start(admission)
        intent = _apply_intent(action, baseline["dependency_sha256"])
        executor.store.append_host_control_mutation_step_event(
            admission_id=admission.admission_id, event="APPLY_STEP_INTENT", payload=intent)
        # Re-observe immediately before the effect boundary. The captured
        # baseline is not atomic with Set, so a foreign change in this window
        # aborts the write instead of overwriting it.
        pre_effect = bridge.read()
        if pre_effect != baseline_entries:
            cause = ExecutionContractError(
                "HOST_CHANGE_LOOPBACK_PRE_EFFECT_DRIFT",
                "the live loopback configuration changed after the journaled baseline was captured; "
                "no Set was attempted and the foreign entries are preserved",
                safe_retry=False, stage="execution")
            executor._finish_unknown_sequence(
                admission, phase="APPLY", action=action, step_index=0, cause=cause,
                result=_unknown_result(executor, "APPLY", cause=cause,
                                       compensation="INTERFERENCE_PRESERVED", write_attempted=False))
            raise ExecutionContractError(
                "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED",
                "loopback exemption apply stopped before the effect boundary because the live list "
                "drifted from the journaled baseline; automatic replay is forbidden",
                safe_retry=False, stage="execution",
                details={"admission_id": admission.admission_id, "job_id": admission.job_id,
                         "cause_code": cause.code, "write_attempted": False,
                         "compensation_state": "INTERFERENCE_PRESERVED",
                         "baseline_config_sha256": config_sha(baseline_entries),
                         "pre_effect_config_sha256": config_sha(pre_effect)})
        if no_op:
            # NO-OP effect: the verified pre-effect re-read is the effect. No
            # Set is attempted, so no entry can be added, removed, reordered
            # or re-attributed by this leaf.
            observed = pre_effect
        else:
            write_attempted = True
            bridge.write(desired_entries)
            observed = bridge.read()
        if observed != desired_entries:
            cause = ExecutionContractError(
                "HOST_CHANGE_LOOPBACK_READBACK_MISMATCH",
                "the loopback configuration read back differently from the exact baseline plus target",
                safe_retry=False, stage="execution")
            compensation = _compensate(bridge, baseline_entries, desired_entries)
            compensated = True
            executor._finish_unknown_sequence(
                admission, phase="APPLY", action=action, step_index=0, cause=cause,
                result=_unknown_result(executor, "APPLY", cause=cause, compensation=compensation))
            raise ExecutionContractError(
                "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED",
                "loopback exemption apply failed verification; no automatic compensation was attempted; "
                f"observation state is {compensation} and automatic replay is forbidden",
                safe_retry=False, stage="execution",
                details={"admission_id": admission.admission_id, "job_id": admission.job_id,
                         "cause_code": cause.code, "compensation_state": compensation})
        created_sha = config_sha(desired_entries)
        executor.store.append_host_control_mutation_step_event(
            admission_id=admission.admission_id, event="APPLY_STEP_READBACK_VERIFIED",
            payload={**intent, "created_resource_sha256": created_sha})
        rows = ({"action_id": action["action_id"], "resource_kind": "windows_loopback_exemption",
                 "resource_key": action["resource_key"], "created_resource_sha256": created_sha,
                 "prior_resource_sha256": config_sha(baseline_entries), "prior_backup_path": None},)
        body = receipt_body(plan, profile, rows)
        receipt_sha = digest(body)
        receipt = resources.AppliedHostChangeReceipt(plan.sha256, profile.host_id, "windows", rows, receipt_sha)
        result = {"success": True, "operation": "host.change.apply", "execution_state": "SUCCEEDED",
                  "host_change_state": (APPLY_NO_OP_STATE if no_op
                                        else "APPLIED_EXACT_LIST_READBACK_VERIFIED"),
                  "plan_sha256": plan.sha256, "profile_sha256": profile.sha256,
                  "applied_receipt": {**body, "receipt_sha256": receipt_sha},
                  "receipt_sha256": receipt_sha,
                  "loopback_baseline_sha256": baseline["loopback_baseline"]["baseline_sha256"],
                  "loopback_postimage_state": "EXACT_LIST_VERIFIED",
                  "effective_policy_state": "UNVERIFIED", "t037_state": "NOT_VERIFIED", "safe_retry": False,
                  "evidence_classification": ("SOFTWARE_ONLY" if executor.software_only
                                              else "WINDOWS_NATIVE_READBACK_ONLY")}
        if no_op:
            result["loopback_set_performed"] = False
        accepted, state = executor._finish_apply(admission, result)
        if not accepted or state != "SUCCEEDED":
            raise ExecutionContractError(
                "HOST_CHANGE_RESULT_PERSISTENCE_UNKNOWN",
                "the verified loopback exemption readback terminal receipt is not durable",
                safe_retry=False, stage="execution")
        return receipt
    except BaseException as error:
        if getattr(error, "code", None) == "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED":
            raise
        # An exception at or after Set can mean that a native or IPC effect
        # completed without a trustworthy acknowledgement. Do not contact the
        # uncertain bridge again or issue a compensating write.
        compensation = "NOT_ATTEMPTED" if write_attempted and not compensated else None
        executor._finish_unknown_sequence(
            admission, phase="APPLY", action=action, step_index=0, cause=error,
            result=_unknown_result(executor, "APPLY", cause=error, compensation=compensation,
                                   write_attempted=write_attempted))
        if not isinstance(error, Exception):
            raise
        raise ExecutionContractError(
            "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED",
            "loopback apply has an uncertain result; automatic replay is forbidden",
            safe_retry=False, stage="execution",
            details={"admission_id": admission.admission_id, "job_id": admission.job_id,
                     "cause_code": getattr(error, "code", type(error).__name__),
                     "write_attempted": write_attempted}) from error


def _durable_apply(store: Any, receipt: Any, profile: Any) -> dict[str, Any]:
    with store.lock:
        rows = store.db.execute(
            "SELECT o.operation_id,o.result,o.metadata,a.admission_id,a.job_id,a.plan_sha256,"
            "a.source_plan_sha256,a.source_receipt_sha256,a.profile_sha256,a.phase,a.state,"
            "a.baseline_json,a.baseline_sha256 "
            "FROM host_control_admissions a JOIN operations o ON o.operation_id=a.operation_id "
            "WHERE o.operation='host.change.apply' AND o.status='SUCCEEDED' "
            "AND json_extract(o.result,'$.receipt_sha256')=? LIMIT 2",
            (receipt.receipt_sha256,)).fetchall()
    if len(rows) != 1:
        fail("HOST_CHANGE_LOOPBACK_RECEIPT_MISMATCH",
             "exactly one durable successful loopback apply receipt must exist for restore")
    row = dict(rows[0])
    try:
        result = json.loads(row["result"])
        metadata = json.loads(row["metadata"])
        baseline = json.loads(row["baseline_json"])
    except (TypeError, ValueError, json.JSONDecodeError):
        fail("HOST_CHANGE_LOOPBACK_RECEIPT_MISMATCH", "the durable loopback apply record is malformed")
    if (row["phase"] != "APPLY" or row["state"] != "APPLIED"
            or row["profile_sha256"] != profile.sha256
            or hashlib.sha256(canonical(baseline).encode("utf-8")).hexdigest() != row["baseline_sha256"]
            or result.get("applied_receipt") is None
            or result.get("receipt_sha256") != receipt.receipt_sha256
            or result.get("plan_sha256") != row["plan_sha256"]
            or result.get("profile_sha256") != profile.sha256
            or result.get("host_change_state")
            not in {"APPLIED_EXACT_LIST_READBACK_VERIFIED", APPLY_NO_OP_STATE}):
        fail("HOST_CHANGE_LOOPBACK_RECEIPT_MISMATCH",
             "the durable loopback apply record no longer binds the exact profile, baseline and receipt")
    binding = metadata.get("host_control", {})
    if (binding.get("plan_sha256") != row["plan_sha256"]
            or binding.get("profile_sha256") != profile.sha256
            or binding.get("root_identity") != profile.root.as_dict()
            or binding.get("phase") != "APPLY"):
        fail("HOST_CHANGE_LOOPBACK_RECEIPT_MISMATCH",
             "the durable loopback apply job/root/profile scope differs from the startup profile")
    validate_journal_leaf(baseline, {"phase": "APPLY", "plan_sha256": row["plan_sha256"],
                                     "operation_id": row["operation_id"], "job_id": row["job_id"],
                                     "admission_id": row["admission_id"]})
    if ((baseline.get("loopback_apply_mode", MODE_ADD_TARGET) == MODE_NO_OP_PREEXISTING)
            != (result.get("host_change_state") == APPLY_NO_OP_STATE)):
        fail("HOST_CHANGE_LOOPBACK_RECEIPT_MISMATCH",
             "the durable loopback effect mode differs from its terminal apply state")
    row["result"] = result
    row["baseline"] = baseline
    return row


def verify_receipt(plan: Any, profile: Any, receipt: Any,
                   action: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Verify the typed loopback receipt against its exact source plan and host.

    Both the executor restore and the SCM Bootstrap RESTORE parser call this, so
    a bootstrap request must present the same single-row receipt the apply
    journal committed. Unlike an AppContainer/WFP CREATE row, this row keeps a
    non-null prior_resource_sha256: it is the digest of the captured baseline
    that the restore is bound to, and it must match the durable admission record
    again inside restore().
    """
    from ._windows_host_change import _normalize_supported_actions
    if action is None:
        payload, actions = _normalize_supported_actions(plan, profile)
        if len(actions) != 1 or not is_leaf(payload["change_manifest"]):
            fail("HOST_CHANGE_LOOPBACK_MIXED_PLAN", "one exclusive loopback exemption leaf is required")
        action = actions[0]
    if (type(receipt) is not resources.AppliedHostChangeReceipt or receipt.plan_sha256 != plan.sha256
            or receipt.host_id != profile.host_id or receipt.platform != "windows"
            or len(receipt.actions) != 1):
        fail("HOST_CHANGE_LOOPBACK_RECEIPT_MISMATCH", "the exact original loopback exemption receipt is required")
    item = receipt.actions[0]
    row_fields = {"action_id", "resource_kind", "resource_key", "created_resource_sha256",
                  "prior_resource_sha256", "prior_backup_path"}
    if (not isinstance(item, Mapping) or set(item) != row_fields
            or item.get("action_id") != action["action_id"]
            or item.get("resource_kind") != "windows_loopback_exemption"
            or item.get("resource_key") != action["resource_key"]
            or not all(_is_sha(item.get(key)) for key in ("created_resource_sha256", "prior_resource_sha256"))
            or item.get("prior_backup_path") is not None
            or digest(receipt_body(plan, profile, receipt.actions)) != receipt.receipt_sha256):
        fail("HOST_CHANGE_LOOPBACK_RECEIPT_MISMATCH",
             "the loopback receipt body or schema differs from its exact source plan")
    return dict(action)


def restore(executor: Any, plan: Any, receipt: Any, *, approval: Any = None,
            authorization_ref: str | None = None) -> dict[str, Any]:
    from ._windows_host_change import _normalize_supported_actions
    payload, actions = _normalize_supported_actions(plan, executor.profile)
    if len(actions) != 1 or not is_leaf(payload["change_manifest"]):
        fail("HOST_CHANGE_LOOPBACK_MIXED_PLAN", "one exclusive loopback exemption leaf is required")
    action = actions[0]
    profile = executor.profile
    policy = profile.windows_isolation
    verify_receipt(plan, profile, receipt, action=action)
    item = receipt.actions[0]
    durable = _durable_apply(executor.store, receipt, profile)
    baseline_document = durable["baseline"]["loopback_baseline"]
    baseline_entries = validate_entries(baseline_document["entries"])
    target = validate_entry(durable["baseline"]["loopback_target"])
    mode = durable["baseline"].get("loopback_apply_mode", MODE_ADD_TARGET)
    no_op = mode == MODE_NO_OP_PREEXISTING
    if baseline_document["baseline_sha256"] != item["prior_resource_sha256"]:
        fail("HOST_CHANGE_LOOPBACK_RECEIPT_MISMATCH",
             "the durable loopback baseline differs from the receipt prior state")
    expected_post_entries = baseline_entries if no_op else baseline_entries + [target]
    expected_post_sha = config_sha(expected_post_entries)
    if expected_post_sha != item["created_resource_sha256"]:
        fail("HOST_CHANGE_LOOPBACK_RECEIPT_MISMATCH",
             "the durable loopback effect state differs from the receipt created state")
    expected_result_rows = {"schema": RECEIPT_SCHEMA, "plan_sha256": plan.sha256,
                            "host_id": profile.host_id, "platform": "windows",
                            "actions": [dict(entry) for entry in receipt.actions],
                            "receipt_sha256": receipt.receipt_sha256}
    if durable["result"].get("applied_receipt") != expected_result_rows:
        fail("HOST_CHANGE_LOOPBACK_RECEIPT_MISMATCH",
             "the durable applied receipt differs from this exact restore request")
    bridge = config_bridge(executor)
    current_entries = bridge.read()
    if current_entries == baseline_entries:
        if not no_op:
            fail("HOST_CHANGE_LOOPBACK_ALREADY_RESTORED",
                 "the live loopback configuration already equals the journaled baseline; no new effect is started")
    elif current_entries != expected_post_entries:
        fail("HOST_CHANGE_LOOPBACK_RESTORE_DRIFT",
             "the live loopback configuration drifted from the receipt-bound applied state; "
             "foreign entries are preserved and no restore effect was started")
    restore_body = {"schema": RESTORE_BODY_SCHEMA, "source_plan_sha256": plan.sha256,
                    "source_receipt_sha256": receipt.receipt_sha256, "profile_sha256": profile.sha256,
                    "resource_key": action["resource_key"], "operation": "RESTORE_BASELINE",
                    "baseline_sha256": baseline_document["baseline_sha256"],
                    "expected_current_config_sha256": expected_post_sha,
                    "acceptance_target": "FULL_LIST_READBACK_EXACT"}
    restore_sha = digest(restore_body)
    if approval is not None and authorization_ref is not None:
        fail("HOST_CHANGE_LOOPBACK_APPROVAL_MISMATCH", "restore accepts approval or reference, not both")
    if approval is not None:
        if (not isinstance(approval, resources.HostChangeApproval)
                or approval.plan_sha256 != restore_sha):
            fail("HOST_CHANGE_LOOPBACK_APPROVAL_MISMATCH",
                 "the restore approval must bind the deterministic loopback restore digest")
    elif authorization_ref is not None:
        approval = resources.HostChangeApproval(restore_sha, authorization_ref)
    else:
        fail("HOST_CHANGE_LOOPBACK_AUTHORIZATION_REQUIRED",
             "loopback restore requires its exact authorization reference or approval")
    source_binding = {"schema": RESTORE_BINDING_SCHEMA,
                      "source_operation_id": durable["operation_id"], "source_job_id": durable["job_id"],
                      "source_admission_id": durable["admission_id"],
                      "source_result_sha256": digest(durable["result"]), "restore_body": restore_body}
    baseline = _leaf_admission_baseline(executor, action, baseline_entries, phase="RESTORE",
                                        plan_sha=restore_sha, expected=expected_post_sha,
                                        restore_binding=source_binding, mode=mode)
    validate_restore_journal_leaf(baseline, {
        "phase": "RESTORE", "plan_sha256": restore_sha,
        "source_plan_sha256": plan.sha256, "source_receipt_sha256": receipt.receipt_sha256,
        "profile_sha256": profile.sha256, "operation_id": "restore-candidate",
        "job_id": "restore-candidate-job", "admission_id": "restore-candidate-admission"})
    admission = executor._admit(phase="RESTORE", plan_sha256=restore_sha, approval=approval,
                                baseline=baseline, source_plan_sha256=plan.sha256,
                                source_receipt_sha256=receipt.receipt_sha256, plan=plan)
    intent = {"step_index": 0, "action_id": action["action_id"],
              "resource_kind": "windows_loopback_exemption", "resource_key": action["resource_key"],
              "expected_resource_sha256": expected_post_sha,
              "dependency_sha256": baseline["dependency_sha256"]}
    write_attempted = False
    try:
        executor._start(admission)
        executor.store.append_host_control_mutation_step_event(
            admission_id=admission.admission_id, event="RESTORE_STEP_INTENT", payload=intent)
        # Same pre-effect re-observation as apply: the restore Set is admitted
        # only while the live list still equals the receipt-bound applied state.
        pre_effect = bridge.read()
        if pre_effect != expected_post_entries:
            cause = ExecutionContractError(
                "HOST_CHANGE_LOOPBACK_PRE_EFFECT_DRIFT",
                "the live loopback configuration changed after the restore preflight read; no Set was "
                "attempted, so neither the baseline nor any foreign entry was rewritten",
                safe_retry=False, stage="execution")
            executor._finish_unknown_sequence(
                admission, phase="RESTORE", action=action, step_index=0, cause=cause,
                result=_unknown_result(executor, "RESTORE", cause=cause,
                                       compensation="INTERFERENCE_PRESERVED", write_attempted=False))
            raise ExecutionContractError(
                "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED",
                "loopback baseline restore stopped before the effect boundary because the live list "
                "drifted from the receipt-bound applied state; automatic replay is forbidden",
                safe_retry=False, stage="execution",
                details={"admission_id": admission.admission_id, "job_id": admission.job_id,
                         "cause_code": cause.code, "write_attempted": False,
                         "compensation_state": "INTERFERENCE_PRESERVED",
                         "expected_config_sha256": expected_post_sha,
                         "pre_effect_config_sha256": config_sha(pre_effect)})
        if no_op:
            # NO-OP restore: the pre-effect re-read already equals the exact
            # journaled baseline, so the verified effect is that nothing was
            # ever added. No Set is attempted and the pre-existing target
            # entry, which belongs to another principal, is never removed or
            # changed.
            observed = pre_effect
        else:
            write_attempted = True
            bridge.write(baseline_entries)
            observed = bridge.read()
        if observed != baseline_entries:
            cause = ExecutionContractError(
                "HOST_CHANGE_LOOPBACK_READBACK_MISMATCH",
                "the restored loopback configuration read back differently from the exact journaled baseline",
                safe_retry=False, stage="execution")
            recovery = _restore_recovery(bridge, baseline_entries, expected_post_entries)
            executor._finish_unknown_sequence(
                admission, phase="RESTORE", action=action, step_index=0, cause=cause,
                result=_unknown_result(executor, "RESTORE", cause=cause,
                                       compensation=recovery))
            raise ExecutionContractError(
                "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED",
                "loopback baseline restore failed readback verification; automatic replay is forbidden",
                safe_retry=False, stage="execution",
                details={"admission_id": admission.admission_id, "job_id": admission.job_id,
                         "cause_code": cause.code, "compensation_state": recovery})
        executor.store.append_host_control_mutation_step_event(
            admission_id=admission.admission_id, event="RESTORE_STEP_READBACK_VERIFIED",
            payload={**intent, "removed_resource_sha256": expected_post_sha})
        result = {"success": True, "operation": "host.change.restore", "execution_state": "SUCCEEDED",
                  "host_change_state": (RESTORE_NO_OP_STATE if no_op
                                        else "RESTORED_EXACT_BASELINE_READBACK_VERIFIED"),
                  "plan_sha256": restore_sha, "source_plan_sha256": plan.sha256,
                  "source_receipt_sha256": receipt.receipt_sha256,
                  "loopback_baseline_sha256": baseline_document["baseline_sha256"],
                  "loopback_postimage_state": "EXACT_BASELINE_VERIFIED",
                  "effective_policy_state": "UNVERIFIED", "t037_state": "NOT_VERIFIED", "safe_retry": False,
                  "evidence_classification": ("SOFTWARE_ONLY" if executor.software_only
                                              else "WINDOWS_NATIVE_READBACK_ONLY")}
        if no_op:
            result["loopback_set_performed"] = False
        accepted, state = executor._finish_apply(admission, result)
        if not accepted or state != "SUCCEEDED":
            raise ExecutionContractError(
                "HOST_CHANGE_RESULT_PERSISTENCE_UNKNOWN",
                "the verified loopback baseline restore terminal receipt is not durable",
                safe_retry=False, stage="execution")
        return result
    except BaseException as error:
        if getattr(error, "code", None) == "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED":
            raise
        executor._finish_unknown_sequence(
            admission, phase="RESTORE", action=action, step_index=0, cause=error,
            result=_unknown_result(executor, "RESTORE", cause=error, compensation=None,
                                   write_attempted=write_attempted))
        if not isinstance(error, Exception):
            raise
        raise ExecutionContractError(
            "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED",
            "loopback restore has an uncertain result; automatic replay is forbidden",
            safe_retry=False, stage="execution",
            details={"admission_id": admission.admission_id, "job_id": admission.job_id,
                     "cause_code": getattr(error, "code", type(error).__name__),
                     "write_attempted": write_attempted}) from error


__all__ = ["DESIRED_SCHEMA", "FirewallapiLoopbackApi", "LoopbackApiError",
           "apply", "config_sha", "digest", "is_leaf", "normalize", "restore",
           "sid_bytes_from_text", "sid_text_from_bytes", "target_entry",
           "validate_desired", "validate_entries", "validate_entry",
           "validate_journal_leaf", "validate_restore_journal_leaf", "verify_receipt"]
