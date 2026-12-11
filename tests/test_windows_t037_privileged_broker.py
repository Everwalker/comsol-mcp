"""Security tests for the Session-0 LocalSystem host-control broker (T037 W30).

Everything here runs offline on macOS.  The peer-identity layer stands in only
for the OS queries (GetNamedPipeServerProcessId/GetPipeClientProcessId, SCM,
token, image); the wire codec, refusal logic, the read-only authority over a
real OperationStore admission, and the broker claim journal are the production
implementations.  No test writes inside the work tree: every durable artifact
is created under the pytest tmp directory.
"""
import ctypes
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import gc
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import struct
import threading
from types import SimpleNamespace
from typing import Any
import weakref

import pytest

from comsol_mcp import _windows_t037_privileged_broker as broker_module
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._host_scoped_provider import scope_sha256
from comsol_mcp._operation_store import OperationStore
from comsol_mcp._project_authority import ProjectAuthority
from comsol_mcp._windows_loopback_exemption import (
    RECEIPT_SCHEMA, RESTORE_BINDING_SCHEMA, RESTORE_BODY_SCHEMA, _leaf_admission_baseline,
    config_sha, digest as loopback_digest, sid_bytes_from_text, target_entry)
from comsol_mcp._windows_t037_privileged_broker import (
    BROKER_MODULE_ARGUMENT, BrokerEffectClaimJournal, BrokerEffectUnknown, CONFIG_SCHEMA,
    FILE_ATTRIBUTE_DIRECTORY, INVALID_FILE_ATTRIBUTES,
    CONFIG_CLOSED_FIELDS, CONFIG_CORE_FIELDS, CONFIG_OPTIONAL_FIELDS, CONFIG_REQUIRED_FIELDS,
    config_field_set_ok,
    CtypesBrokerIdentityApi, FILE_ATTRIBUTE_REPARSE_POINT, FILETIME_EPOCH_100NS,
    FILE_FLAG_BACKUP_SEMANTICS, FILE_SHARE_DELETE, FILE_SHARE_READ, FILE_SHARE_WRITE,
    LAUNCH_REQUIRED_FLAGS, LOCAL_SYSTEM_SID, NATIVE_EXPORTS, NATIVE_SIGNATURE_NAMES,
    NATIVE_SC_MANAGER_RIGHTS,
    BrokerClientUnverified,
    SC_MANAGER_CONNECT, SC_STATUS_PROCESS_INFO, SERVICE_QUERY_CONFIG,
    SERVICE_QUERY_STATUS, SERVICE_STATUS_PROCESS_SIZE,
    METADATA_BRIDGE_ACCESS, PINNED_PIN_ACCESS, SHARE_CHECKED_ACCESS,
    FILE_EXECUTE, FILE_READ_DATA,
    OPEN_EXISTING, OperationStoreAdmissionAuthority, PIPE_ACCESS_FLAGS, PIPE_CLIENT_FLAGS,
    PIPE_PINNED_MODE, PIPE_PIPE_FLAGS, PIPE_REJECT_REMOTE_CLIENTS, PINNED_FILE_SHARE,
    QUERY_SERVICE_CONFIGW, READ_ATTRIBUTES, SERVICE_SID_TYPE_RESTRICTED,
    SERVICE_SID_TYPE_UNRESTRICTED, SoftwareBrokerTransport, WindowsBrokerEffectUnknownError,
    WindowsBrokerError, WindowsBrokerPipeServer, WindowsBrokerRefusedError,
    WindowsHostBrokerClient, WindowsHostBrokerServer, broker_pipe_sddl, canonical_sha,
    config_core_sha256, configure_broker_native_signatures, decode_frames, encode_frame,
    _store_digest,
    host_broker_client_for_profile, load_broker_config, new_nonce, parse_service_binary_path,
    request_token, sqlite_local_uri, strict_json_loads, StrictJSONError,
    validate_launch_token_authority, validate_local_absolute_path,
    launch_birth_admission_sha256, policy_service_sid, service_main_for, split_service_command_line,
    validate_broker_service_command_line, validate_launch_birth_admission,
    validate_launch_flags, verify_broker_self_identity,
    verify_ledger_acl, verify_service_acl, filetime_to_hex, _require_session_zero,
    SESSION_ZERO, _JOURNAL_EVENT_NAME, _SEQUENCE_OP,
    SINGLE_FILTER_SEQUENCE_SCHEMA)
from comsol_mcp._windows_t037_privileged_broker import WIRE_SCHEMA
from comsol_mcp._windows_t037_privileged_broker import (SERVICE_QUERY_ONLY_RIGHTS,
                                                        SERVICE_SID_WRITE_WELL_KNOWN)
from comsol_mcp._windows_host_change import _normalize_supported_actions
from comsol_mcp._windows_t037_native import canonical_security_descriptor_sha256
from comsol_mcp import _w26_os_resources as resources
# The host bootstrap owns the canonical _FileIdInfo layout.  The class-18
# regression tests below bind both the fake kernel bytes and the expected
# decode to that one definition, so broker and bootstrap cannot drift apart.
from comsol_mcp import _windows_host_bootstrap as host_bootstrap
from tests.test_windows_broker_profile import _broker
from tests.test_windows_host_change import (
    APPCONTAINER_SID, FILTER_KEY, PROVIDER_KEY, SUBLAYER_KEY, SERVER_PATH, SERVICE_SID,
    _grant, _profile, _provider_sublayer_plan, _write_provider)

BROKER_SID = "S-1-5-80-3581144472-189456294-431191884-367324597-1426451689"
# LPW as production declares it (LPWSTR == POINTER(c_wchar)); ctypes caches the
# pointer class so this compares identical to the production binding.
LPW = ctypes.POINTER(ctypes.c_wchar)


class _Stub:
    # signature holder filled in by configure_broker_native_signatures

    argtypes = None
    restype = None

SYSTEM_SID_BYTES = bytes([1, 1, 0, 0, 0, 0, 0, 0, 18, 0, 0, 0])


def _self_relative_sd(sid=SYSTEM_SID_BYTES):
    """A revision-1 self-relative SD exactly as Windows lays one out.

    Header is [Revision][Sbz1][Control][Owner][Group][Sacl][Dacl]; a self-
    relative block sets control 0x8000 and the 0x0004 DACL-present bit, and
    every component offset is dword aligned inside the block.  This is what
    GetSecurityDescriptorControl/GetSecurityDescriptorLength must describe,
    and what canonical_security_descriptor_sha256 can normalize.
    """
    ace = bytes([0, 0]) + (8 + len(sid)).to_bytes(2, "little") + bytes([0, 0, 0, 0]) + sid
    # ACL header is [Revision][Sbz1][AceSize][AceCount][Sbz2]: the size is the
    # whole ACL block and the count is the number of ACEs, not their length.
    acl = (bytes([2, 0]) + (8 + len(ace)).to_bytes(2, "little")
           + (1).to_bytes(2, "little") + bytes([0, 0]) + ace)
    header = struct.pack("<BBHIIII", 1, 0, 0x8000 | 0x0004, 20, 20 + len(sid), 0,
                         20 + 2 * len(sid))
    return header + sid + sid + acl


SELF_RELATIVE_SD = _self_relative_sd()
DAEMON_IMAGE = r"C:\COMSOL\launcher.exe"
DAEMON_ARGV = [DAEMON_IMAGE, "-m", "comsol_mcp._control_daemon"]
DAEMON_COMMAND_LINE = " ".join('"' + item + '"' for item in DAEMON_ARGV)
DAEMON_ARGV_SHA = hashlib.sha256(
    json.dumps(DAEMON_ARGV, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
CLIENT_IMAGE_SHA = "c" * 64
BROKER_IMAGE = r"C:\COMSOL\broker\python.exe"
BROKER_NAME = "ComsolMCP_Broker_1"
CLIENT_PID, CLIENT_BIRTH = 4242, 1_600_000_000_000
BROKER_PID, BROKER_BIRTH = 9100, 1_700_000_000_000
# Raw creation FILETIMEs at full 100ns precision, each inside its own epoch
# millisecond.  The millisecond form stays on the wire as auxiliary data; every
# birth equality decision uses these ticks, so a process created in the same
# millisecond as another one is not interchangeable with it.
CLIENT_FILETIME = FILETIME_EPOCH_100NS + CLIENT_BIRTH * 10_000 + 1234
BROKER_FILETIME = FILETIME_EPOCH_100NS + BROKER_BIRTH * 10_000 + 5678
CLIENT_BIRTH_HEX = filetime_to_hex(CLIENT_FILETIME)
BROKER_BIRTH_HEX = filetime_to_hex(BROKER_FILETIME)
# Exactly the SCM argv a broker-enabled host bootstrap companion installs: the
# -B/-I interpreter isolation flags and the admission-barrier switch are all
# part of the pinned command line, and the barrier switch is the last token.
BROKER_COMMAND_LINE = ('"' + BROKER_IMAGE + '" -B -I -m '
                       'comsol_mcp._windows_t037_privileged_broker '
                       '"C:\\COMSOL\\broker\\broker.json" '
                       '--windows-scm-admission-barrier')
BROKER_COMMAND_SHA = hashlib.sha256(BROKER_COMMAND_LINE.encode("utf-8")).hexdigest()
LOOPBACK_GUID = "{44444444-4444-4444-8444-444444444444}"
SOURCE_PLAN, SOURCE_RECEIPT = "a" * 64, "b" * 64
# Writer policy the broker must read back for each durable object: the claim
# ledger is writable only by LocalSystem and the sid_type=1 broker, and the
# sid_type=3 ControlDaemon service SID must hold no write right there.  The
# OperationStore is the mirror image of that policy.
LEDGER_WRITERS = ((LOCAL_SYSTEM_SID, BROKER_SID), (SERVICE_SID,))
STORE_WRITERS = ((LOCAL_SYSTEM_SID, SERVICE_SID), (BROKER_SID,))


def _profile_with_broker(**identity_changes):
    profile = _profile()
    values = {"command_line_sha256": BROKER_COMMAND_SHA}
    values.update(identity_changes)
    images = [item if item.role != "launcher" else resources.LaunchImage(
        "launcher", DAEMON_IMAGE, CLIENT_IMAGE_SHA, DAEMON_ARGV_SHA)
        for item in profile.launch_images]
    return replace(profile, launch_images=tuple(images),
                   windows_isolation=replace(profile.windows_isolation,
                                             broker=_broker(**values)))


class FakeIdentityApi:
    """Per-service OS stand-in; every broker decision stays the production one."""

    def __init__(self, profile, **changes):
        self.profile = profile
        self.identity = profile.windows_isolation.broker
        self.values = {
            "client_birth": CLIENT_BIRTH, "client_filetime": CLIENT_FILETIME,
            "client_session": SESSION_ZERO, "broker_session": SESSION_ZERO,
            "client_image": DAEMON_IMAGE,
            "client_token_user": LOCAL_SYSTEM_SID,
            "client_groups": [SERVICE_SID, "S-1-5-6"],
            "client_restricted": [SERVICE_SID, SERVICE_SID_WRITE_WELL_KNOWN, "S-1-1-0"],
            # TOKEN_GROUPS attributes are a separate measurement axis: production
            # only accepts the pinned SID when the kernel's own row said
            # SE_GROUP_ENABLED and not SE_GROUP_USE_FOR_DENY_ONLY.
            "client_group_attrs": True, "client_groups_disabled": (),
            "client_groups_extra_enabled": (),
            "broker_restricted": [],
            "service_descriptor": None,
            "service_aces": None,
            "main_command_line": DAEMON_COMMAND_LINE,
            "main_running_pid": CLIENT_PID, "main_sid_type": SERVICE_SID_TYPE_RESTRICTED,
            "main_sid": SERVICE_SID,
            "broker_birth": BROKER_BIRTH, "broker_filetime": BROKER_FILETIME,
            "broker_image": BROKER_IMAGE,
            "broker_token_user": LOCAL_SYSTEM_SID, "broker_groups": [BROKER_SID],
            "broker_group_attrs": True, "broker_groups_disabled": (),
            "broker_groups_extra_enabled": (),
            "broker_running_pid": BROKER_PID, "broker_sid_type": SERVICE_SID_TYPE_UNRESTRICTED,
            "broker_lookup_sid": BROKER_SID, "broker_command_line": BROKER_COMMAND_LINE,
            "broker_start_name": "LocalSystem", "image_sha": self.identity.binary_sha256,
            "client_image_sha": CLIENT_IMAGE_SHA, "image_descriptor": None,
        }
        self.values.update(changes)
        self.closed = []

    def current_process_id(self):
        return CLIENT_PID

    def _group_measurement(self, side):
        """Model one GetTokenInformation(TOKEN_GROUPS) read with its attributes."""
        groups = list(self.values[side + "_groups"])
        measured = {"token_group_sids": groups}
        if self.values.get(side + "_group_attrs", True) is not True:
            # The query returned SIDs but never reported their SE_GROUP_*
            # attributes: production must treat every group claim as unproven.
            return measured
        disabled = {str(item).casefold() for item in self.values[side + "_groups_disabled"]}
        measured["token_enabled_group_sids"] = (
            [item for item in groups if str(item).casefold() not in disabled]
            + list(self.values[side + "_groups_extra_enabled"]))
        measured["token_group_attributes_read"] = True
        return measured

    def process_identity(self, pid):
        if pid == CLIENT_PID:
            return {"pid": pid, "creation_epoch_ms": self.values["client_birth"],
                    "creation_filetime_100ns": self.values["client_filetime"],
                    "creation_filetime_hex": format(self.values["client_filetime"], "016x"),
                    "session_id": self.values["client_session"],
                    "image_path": self.values["client_image"],
                    "token_user_sid": self.values["client_token_user"],
                    **self._group_measurement("client"),
                    "token_restricted_sids": list(self.values["client_restricted"])}
        if pid == BROKER_PID:
            return {"pid": pid, "creation_epoch_ms": self.values["broker_birth"],
                    "creation_filetime_100ns": self.values["broker_filetime"],
                    "creation_filetime_hex": format(self.values["broker_filetime"], "016x"),
                    "session_id": self.values["broker_session"],
                    "image_path": self.values["broker_image"],
                    "token_user_sid": self.values["broker_token_user"],
                    **self._group_measurement("broker"),
                    "token_restricted_sids": list(self.values["broker_restricted"])}
        raise LookupError("unknown pid")

    def lookup_service_sid(self, service_name):
        if service_name == BROKER_NAME:
            return self.values["broker_lookup_sid"]
        return self.values["main_sid"]

    def service_sid_type(self, service_name):
        if service_name == BROKER_NAME:
            return self.values["broker_sid_type"]
        return self.values["main_sid_type"]

    def service_config(self, service_name):
        if service_name != BROKER_NAME:
            command_line = self.values["main_command_line"]
            return {"service_command_line": command_line,
                    "image_path": parse_service_binary_path(command_line) or "",
                    "start_name": "LocalSystem"}
        return {"service_command_line": self.values["broker_command_line"],
                "service_command_line_sha256": hashlib.sha256(
                    self.values["broker_command_line"].encode("utf-8")).hexdigest(),
                "image_path": parse_service_binary_path(self.values["broker_command_line"]) or "",
                "start_name": self.values["broker_start_name"]}

    def service_running_pid(self, service_name):
        if service_name == BROKER_NAME:
            return self.values["broker_running_pid"]
        return self.values["main_running_pid"]

    def command_line_sha256(self):
        return hashlib.sha256(self.values["broker_command_line"].encode("utf-8")).hexdigest()

    def file_sha256(self, path):
        if path.lower() == BROKER_IMAGE.lower():
            return self.values["image_sha"]
        return self.values["client_image_sha"]

    def file_security_sha256(self, path):
        digest = self.values["image_descriptor"]
        if digest is None:
            digest = self.profile.windows_isolation.broker.binary_security_descriptor_sha256
        return digest

    def duplicate_handle_to(self, target_pid, handle):
        return 9000 + int(handle)

    # The service object itself is pinned live: the digest the OS reports and
    # the DACL it carries, both read with READ_CONTROL only.
    def service_security_sha256(self, service_name):
        return (self.values["service_descriptor"]
                or self.identity.service_security_descriptor_sha256)

    def service_security_acl(self, service_name):
        aces = self.values["service_aces"]
        if aces is None:
            aces = [(0, SERVICE_ALL_MASK | SYNCHRONIZE_MASK, 0, LOCAL_SYSTEM_SID),
                    (0, SERVICE_ALL_MASK | SYNCHRONIZE_MASK, 0, ADMINISTRATORS_SID),
                    (0, SERVICE_ALL_MASK | SYNCHRONIZE_MASK, 0, BROKER_SID),
                    (0, SERVICE_QUERY_ONLY_RIGHTS, 0, self.values["main_sid"])]
        return {"owner": LOCAL_SYSTEM_SID, "group": LOCAL_SYSTEM_SID,
                "dacl_present": True, "aces": [list(ace) for ace in aces]}


class FakeBackend:
    """Closed effect surface with the production method shapes."""

    def __init__(self, profile, *, ambiguous_write=False, drop_post=False):
        self.profile = profile
        self.entries = []
        self.effects = []
        self.write_fails = False
        self.ambiguous_write = ambiguous_write
        self.drop_post = drop_post
        self.desktops = {}

    def loopback_read(self):
        return [dict(entry) for entry in self.entries]

    def loopback_write(self, entries, expected_post_sha256):
        self.effects.append(("loopback.write", expected_post_sha256))
        if self.write_fails:
            raise ValueError("refused before effect")
        if self.ambiguous_write:
            raise BrokerEffectUnknown("HOST_BROKER_LOOPBACK_EFFECT_UNKNOWN")
        self.entries = [dict(entry) for entry in entries]
        post = config_sha(self.entries)
        return {"post_config_sha256": "0" * 64 if self.drop_post else post}

    def preflight_security_descriptors(self, actions):
        return None

    def observe_snapshot(self, payload):
        return {"state": "COMPLETE_READ_ONLY", "providers": 1}

    def read_provider(self, payload):
        return {"name": "prov", "key": payload["provider_key"]}

    def read_sublayer(self, payload):
        return {"name": "sub", "key": payload["sublayer_key"]}

    def read_filter(self, payload):
        return {"name": "filter", "key": payload["filter_key"]}

    def create_provider(self, payload):
        self.effects.append(("wfp.create_provider", payload["action"]["resource_key"]))
        return {"provider_key": payload["action"]["resource_key"]}

    def create_sublayer(self, payload):
        assert set(payload) == {"action", "expected_provider_sha256"}, sorted(payload)
        self.effects.append(("wfp.create_sublayer", payload["action"]["resource_key"]))
        return {"sublayer_key": payload["action"]["resource_key"]}

    def create_filter(self, profile, *, profile_sha256, action, rest):
        assert set(rest) == {"expected_dependency_sha256"}, sorted(rest)
        self.effects.append(("wfp.create_filter", action["resource_key"]))
        return {"filter_key": action["resource_key"]}

    def delete_provider(self, payload):
        self.effects.append(("wfp.delete_provider", payload["action"]["resource_key"]))
        return None

    def delete_sublayer(self, payload):
        self.effects.append(("wfp.delete_sublayer", payload["action"]["resource_key"]))
        return None

    def delete_filter(self, profile, *, profile_sha256, action, rest):
        assert set(rest) == {"expected_resource_sha256", "expected_dependency_sha256"}
        self.effects.append(("wfp.delete_filter", action["resource_key"]))
        return None

    # The launch birth proof is checked with the same closed shape the production
    # backend requires, and the desktop record stays owned by exactly that proof:
    # a fake that ignored it would hide the drift the production gate exists to
    # refuse.
    @staticmethod
    def _validated_birth_proof(birth_binding_sha256, launch_proof):
        if (not isinstance(launch_proof, dict)
                or launch_proof.get("phase") != "LAUNCH"
                or launch_proof.get("resource_kind") != "session0_desktop"
                or not re.fullmatch(r"[0-9a-f]{64}",
                                    str(launch_proof.get("intent_record_sha256") or ""))
                or type(launch_proof.get("step_index")) is not int
                or launch_proof["step_index"] < 1):
            raise ExecutionContractError(
                "HOST_BROKER_DESKTOP_BIRTH_UNPROVEN",
                "the desktop operation carries no recomputed birth proof from the "
                "launch authority", safe_retry=False, stage="validation")
        if launch_proof["intent_record_sha256"] != birth_binding_sha256:
            raise ExecutionContractError(
                "HOST_BROKER_DESKTOP_BIRTH_MISMATCH",
                "the authority's recomputed birth digest differs from the desktop "
                "birth binding", safe_retry=False, stage="validation")
        return launch_proof

    @staticmethod
    def _bind_birth_record(record, launch_proof):
        if (not isinstance(launch_proof, dict)
                or launch_proof.get("phase") != "LAUNCH"
                or launch_proof.get("resource_kind") != "session0_desktop"
                or launch_proof.get("intent_record_sha256") != record["birth_proof_sha256"]
                or launch_proof.get("step_index") != record["birth_sequence"]):
            raise ExecutionContractError(
                "HOST_BROKER_DESKTOP_BIRTH_MISMATCH",
                "the request's authority-verified birth is not the birth that owns "
                "this desktop record", safe_retry=False, stage="validation")

    def _desktop_record(self, desktop_id, launch_proof):
        record = self.desktops.get(desktop_id)
        if record is None:
            raise ExecutionContractError("HOST_BROKER_DESKTOP_UNKNOWN_ID",
                                         "desktop id is unknown to this fake broker",
                                         safe_retry=False, stage="validation")
        self._bind_birth_record(record, launch_proof)
        return record

    def desktop_create(self, birth_binding_sha256, session, *, launch_proof=None):
        proof = self._validated_birth_proof(birth_binding_sha256, launch_proof)
        desktop_id = "d" * 24 + str(len(self.desktops))
        station = "cmcp0-%012x" % (len(self.desktops) + 1)
        lp = station + chr(92) + "cmcpmain"
        self.desktops[desktop_id] = {
            "lp_desktop": lp, "session": dict(session),
            "birth_binding_sha256": birth_binding_sha256,
            "birth_sequence": int(proof["step_index"]),
            "birth_proof_sha256": str(proof["intent_record_sha256"])}
        return {"desktop_id": desktop_id, "station_name": station, "lp_desktop": lp,
                "lp_desktop_sha256": canonical_sha({"station": station, "desktop": lp})}

    def desktop_launch_create(self, payload, session, *, launch_proof=None):
        self._desktop_record(str(payload["desktop_id"]), launch_proof)
        self.effects.append(("desktop.launch_create", payload["desktop_id"]))
        return {"pid": 4321, "thread_id": 4322, "birth_filetime_100ns": FILETIME_EPOCH_100NS,
                "process_handle": 101, "thread_handle": 102}

    def desktop_settle(self, desktop_id, child_exit_attested, session, *, launch_proof=None):
        self._desktop_record(str(desktop_id), launch_proof)
        self.effects.append(("desktop.settle", desktop_id))
        return {"state": "SETTLED"}


STATE_PIN, STORE_PIN = "7" * 64, "8" * 64
DEP = hashlib.sha256(b"dependency").hexdigest()
PLAN = hashlib.sha256(b"plan").hexdigest()


class FakeAclIdentity(FakeIdentityApi):
    """Adds the descriptor and file-identity readbacks the pins are checked against.

    Handles are stand-ins only for the OS object identity queries; every
    comparison, pin and fence decision is the production one.  Two override
    hooks let a test move the object behind a path or behind a retained handle
    without touching any real file.
    """

    def __init__(self, profile, **changes):
        super().__init__(profile, **changes)
        self.values.setdefault("identity_override", {})
        self.values.setdefault("handle_override", {})
        self.handles = {}
        self.acl_reads = []

    def _override(self, table, path):
        for suffix, value in (self.values.get(table) or {}).items():
            if str(path).endswith(suffix):
                return value
        return None

    def file_security_sha256(self, path):
        text = str(path)
        if text.endswith(BrokerEffectClaimJournal.CLAIM_FILE):
            # The claim ledger object has its own descriptor pin now, so a test
            # can drift it independently of the state directory or the store.
            return self.values.get("claim_descriptor",
                                   self.values.get("image_descriptor")
                                   or self.profile.windows_isolation.broker
                                   .binary_security_descriptor_sha256)
        if text.endswith("operations.sqlite3"):
            return self.values.get("store_descriptor", STORE_PIN)
        if text.endswith("broker-state"):
            return self.values.get("state_descriptor", STATE_PIN)
        if text.endswith("broker.json"):
            return self.values.get(
                "config_descriptor",
                self.profile.windows_isolation.broker.config_security_descriptor_sha256)
        return super().file_security_sha256(path)

    def file_identity(self, path):
        override = self._override("identity_override", path)
        if override is not None:
            return override
        info = os.stat(str(path))
        attributes = 0x10 if os.path.isdir(str(path)) else 0x20
        return (info.st_dev, info.st_ino, attributes, str(path))

    def open_pinned_handle(self, path):
        handle = ("handle", len(self.handles) + 1, str(path))
        identity = self.file_identity(path)
        self.handles[handle] = identity
        return handle, identity

    def identity_from_handle(self, handle):
        if handle not in self.handles:
            raise LookupError("handle is not open")
        override = self._override("handle_override", handle[2])
        return override if override is not None else self.handles[handle]

    def close_pinned_handle(self, handle):
        # A strict stand-in for CloseHandle: when this hook is armed the close
        # fails, which is the ambiguity production must report rather than
        # pretend the object was released.
        if self.values.get("close_pinned_fails"):
            raise OSError("simulated CloseHandle failure")
        self.handles.pop(handle, None)

    def open_delete_retained_handle(self, path):
        handle = ("delete-handle", len(self.handles) + 1, str(path))
        identity = self.file_identity(path)
        self.handles[handle] = identity
        return handle, identity

    def mark_disposition_delete(self, handle, *, delete=True):
        """Offline stand-in for the kernel's last-close disposition request.

        Only the handle-to-object binding is real here; what the test exercises is
        that production marks through the handle whose identity it just proved, and
        never through a pathname.
        """
        if handle not in self.handles:
            raise LookupError("handle is not open")
        marked = self.values.setdefault("disposition_marked", [])
        if delete:
            marked.append(handle)
            path = handle[2]
            if os.path.exists(path):
                os.unlink(path)
            return
        if handle not in marked:
            raise LookupError("no disposition mark to clear")
        marked.remove(handle)

    def security_acl(self, path):
        """Owner plus DACL ACEs; the write grants follow the two object policies.

        Everything except the ledger/store objects gets the ledger policy.  A
        test swaps in a different DACL through values["acl_override"], keyed by
        path suffix, exactly like the identity and handle override hooks.
        """
        # Record which object each DACL gate actually read, in order.
        self.acl_reads.append(str(path))
        override = self._override("acl_override", path)
        if override is not None:
            return override
        text = str(path)
        writer = SERVICE_SID if text.endswith("operations.sqlite3") else BROKER_SID
        return {"owner": LOCAL_SYSTEM_SID, "group": LOCAL_SYSTEM_SID,
                "dacl_present": True,
                "aces": [(0, 0x1F01FF, 0, LOCAL_SYSTEM_SID), (0, 0x1F01FF, 0, writer),
                         # A read/execute-only allow for Principal Self: a real
                         # descriptor carries grants like this, and they must not
                         # trip the write-rights gate.
                         (0, 0x001000A0, 0, "S-1-5-10")]}

    def is_container(self, path):
        """Object-type proof for the offline fixture.

        Production answers this from GetFileAttributesW; here the same question is
        answered from the real filesystem object behind the pinned path, plus a
        per-path override so a test can deny container-ness and show that the
        inheritable ACE shape is then refused.
        """
        override = self._override("container_override", path)
        if override is not None:
            return override
        return os.path.isdir(str(path))


_WFP_PLAN_CACHE: dict[str, Any] = {}


def _wfp_plan(profile):
    """The approved plan a WFP admission binds, built by the host-change owner.

    The broker re-normalizes the payload the baseline persists, so the fixture must
    carry a genuine plan document rather than a stand-in digest the broker could
    never reproduce.
    """
    key = profile.sha256
    if key not in _WFP_PLAN_CACHE:
        _WFP_PLAN_CACHE[key] = _provider_sublayer_plan(profile)
    return _WFP_PLAN_CACHE[key]


def _wfp_actions(profile, plan=None):
    return list(_normalize_supported_actions(plan or _wfp_plan(profile), profile)[1])


def _wfp_dependency(actions):
    """The dependency digest both phases must share, recomputed the store's way."""
    provider = next(a for a in actions if a["resource_kind"] == "wfp_provider")
    sublayer = next(a for a in actions if a["resource_kind"] == "wfp_sublayer")
    return _store_digest({"provider": dict(provider["expected_resource"]),
                          "sublayer": dict(sublayer["expected_resource"])})


def _steps(phase, actions=None, dependency=None, restore_digests=None):
    """Admitted step rows in the phase's real dependency order.

    Mirrors the host owner's sequence builder: one row per plan action, the plan's
    own desired-identity digest as identity_sha256, one shared dependency digest,
    and for a restore the receipt-bound expected-resource digest.  Reversal for a
    restore is the provider/sublayer/filter dependency order read backwards.
    """
    ordered = list(actions if actions is not None else _wfp_actions(_profile_with_broker()))
    dependency = (dependency if dependency is not None
                  else _wfp_dependency(ordered))
    if phase == "RESTORE":
        ordered = list(reversed(ordered))
    return [{"step_index": index, "action_id": action["action_id"],
             "resource_kind": action["resource_kind"],
             "resource_key": action["resource_key"],
             "identity_sha256": action["desired_identity_sha256"],
             "dependency_sha256": dependency,
             "expected_resource_sha256": (
                 None if phase == "APPLY"
                 else (restore_digests or {})[action["action_id"]])}
            for index, action in enumerate(ordered)]


def _loopback_documents(profile, phase, entries, *, source_plan=SOURCE_PLAN,
                        source_receipt=SOURCE_RECEIPT):
    """The persisted loopback leaf baseline plus the plan that admits it.

    Built by the production leaf builder, so the broker reads back exactly the
    document a host-change apply would have committed: captured list, exact
    target entry, journaled effect mode, and the single admitted step.
    """
    policy = profile.windows_isolation
    applied = config_sha(entries + [target_entry(policy)])
    action = {"action_id": "act-loopback", "operation": "CREATE",
              "resource_kind": "windows_loopback_exemption", "resource_key": LOOPBACK_GUID,
              "desired_identity_sha256": applied}
    if phase == "APPLY":
        plan, binding, expected = PLAN, None, None
    else:
        body = {"schema": RESTORE_BODY_SCHEMA, "source_plan_sha256": source_plan,
                "source_receipt_sha256": source_receipt, "profile_sha256": profile.sha256,
                "resource_key": LOOPBACK_GUID, "operation": "RESTORE_BASELINE",
                "baseline_sha256": config_sha(entries),
                "expected_current_config_sha256": applied,
                "acceptance_target": "FULL_LIST_READBACK_EXACT"}
        plan = loopback_digest(body)
        binding = {"schema": RESTORE_BINDING_SCHEMA, "source_operation_id": "src-op",
                   "source_job_id": "src-job", "source_admission_id": "src-adm",
                   "source_result_sha256": "c" * 64, "restore_body": body}
        expected = applied
    baseline = _leaf_admission_baseline(
        SimpleNamespace(software_only=True, profile=profile), action, entries, phase=phase,
        plan_sha=plan, expected=expected, restore_binding=binding)
    return baseline, plan


def _foreign_entry():
    """One captured exemption entry that is not this profile's target."""
    text = "S-1-5-21-7777-8888-9999"
    return {"sid_string": text, "sid_hex": sid_bytes_from_text(text).hex(), "attributes": 0}


def _admitted_store(tmp_path, profile, phase="APPLY", *, intent=True, verified=0,
                    recovery=False, kind="wfp", entries=None, source_apply=True,
                    source_hook=None):
    """A real OperationStore admission committed through the real provider gate.

    A RESTORE fixture is only meaningful when the apply it reverses really exists in the
    same durable store, so for phase RESTORE this helper first commits that apply,
    journals every step with the digest its read-back produced, and finishes the
    operation SUCCEEDED with the receipt the restore later names.  The apply is committed
    first and the restore second, in that order, because source_hook models the daemon's
    own writer re-wording the apply journal and terminal receipt after the fact: the
    restore is then admitted against the rewritten digests, and only the broker's own
    ledger still remembers what it saw.
    """
    captured = [_foreign_entry()] if entries is None else entries
    apply_documents = None
    if kind == "loopback":
        leaf_apply = None
        if phase == "RESTORE" and source_apply:
            leaf_apply, leaf_apply_plan = _loopback_documents(profile, "APPLY", captured)
            leaf_steps = leaf_apply["mutation_sequence"]["steps"]
            created = {str(step["action_id"]): config_sha(
                captured + [target_entry(profile.windows_isolation)])
                for step in leaf_steps}
            prior = {str(step["action_id"]): config_sha(captured) for step in leaf_steps}
            apply_documents = _apply_receipt(profile, leaf_apply_plan, leaf_steps, created,
                                             prior, RECEIPT_SCHEMA, leaf_apply)
        source_plan = apply_documents["plan_sha256"] if apply_documents else SOURCE_PLAN
        apply_info = None
    else:
        # A genuine broker-pinned WFP admission: the plan document, the rows the plan
        # will create, the shared dependency digest and the step rows all come from the
        # host owner's own builders.
        source_plan_document = _wfp_plan(profile)
        actions = _wfp_actions(profile, source_plan_document)
        dependency = _wfp_dependency(actions)
        restore_digests = {action["action_id"]: hashlib.sha256(
            ("fixture-created-row-" + action["action_id"]).encode("utf-8")).hexdigest()
            for action in actions}
        source_plan = source_plan_document.sha256
        if phase == "RESTORE" and source_apply:
            apply_steps = _steps("APPLY", actions, dependency)
            apply_baseline = dict(baseline_for(profile, actions, dependency,
                                               source_plan_document, phase="APPLY",
                                               plan_sha=source_plan_document.sha256,
                                               steps=apply_steps))
            schema = ("comsol-mcp.applied-host-change-receipt/3"
                      if any(str(action.get("desired", {}).get("schema", "")).endswith(
                          "filter-group-member/1") for action in actions)
                      else "comsol-mcp.applied-host-change-receipt/2")
            apply_documents = _apply_receipt(profile, source_plan_document.sha256, apply_steps,
                                             dict(restore_digests),
                                             {key: None for key in restore_digests}, schema,
                                             apply_baseline)
        apply_info = None

    store = OperationStore(tmp_path / "operations.sqlite3")
    if apply_documents is not None:
        apply_provider = _write_provider(tmp_path / "provider-apply", profile, [
            _grant(profile, "host.change.apply", "ref-apply-source",
                   apply_documents["plan_sha256"], phase="APPLY")])
        apply_authority = ProjectAuthority(
            store, workspace_root=tmp_path, permission_provider=lambda: {"host_control"},
            grant_ceiling={"host_control"}, authorization_verifier=apply_provider)
        apply_authority.authorize_operation = lambda project_id, permission: {
            "project_id": project_id, "workspace": profile.root.path,
            "policy": {"permissions": [permission]}}
        _record, apply_admission = store.begin_host_control_operation(
            authority=apply_authority, provider=apply_provider, profile=profile,
            phase="APPLY", plan_sha256=apply_documents["plan_sha256"],
            authorization_ref="ref-apply-source", baseline=apply_documents["baseline"])
        store.update_job(apply_admission["job_id"], "RUNNING")
        for index, step in enumerate(apply_documents["steps"]):
            body = {"step_index": index, "action_id": step["action_id"],
                    "resource_kind": step["resource_kind"],
                    "resource_key": step["resource_key"],
                    "dependency_sha256": step["dependency_sha256"],
                    "desired_identity_sha256": step["identity_sha256"]}
            store.append_host_control_mutation_step_event(
                admission_id=apply_admission["admission_id"], event="APPLY_STEP_INTENT",
                payload=body)
            done = dict(body)
            done["created_resource_sha256"] = apply_documents["created"][step["action_id"]]
            store.append_host_control_mutation_step_event(
                admission_id=apply_admission["admission_id"],
                event="APPLY_STEP_READBACK_VERIFIED", payload=done)
        store.finish(apply_admission["operation_id"], status="SUCCEEDED",
                     result=apply_documents["result"])
        with store.lock:
            rows = store.db.execute(
                "SELECT metadata FROM job_events WHERE job_id=? AND event=? ORDER BY id",
                (apply_admission["job_id"], _JOURNAL_EVENT_NAME)).fetchall()
        # The intent record digests come from the store's own chained records, not from
        # any broker helper, so seeding the broker claim ledger cannot be circular.
        intents = []
        for row in rows:
            document = json.loads(row["metadata"])
            if document["event"] == "APPLY_STEP_INTENT":
                intents.append({"step_index": int(document["payload"]["step_index"]),
                                "op": _SEQUENCE_OP[("APPLY",
                                                     document["payload"]["resource_kind"])],
                                "intent_record_sha256": document["record_sha256"]})
        # "observed" is what this broker's own dispatch saw for each step, kept from the
        # values it digested rather than re-read from the store: rewriting the
        # daemon-writable journal afterwards cannot rewrite that memory.
        apply_info = {"admission_id": apply_admission["admission_id"],
                      "job_id": apply_admission["job_id"],
                      "operation_id": apply_admission["operation_id"],
                      "plan_sha256": apply_documents["plan_sha256"],
                      "receipt_sha256": apply_documents["receipt_sha256"],
                      "intents": intents,
                      "observed": [apply_documents["created"][step["action_id"]]
                                   for step in apply_documents["steps"]],
                      "created": dict(apply_documents["created"]),
                      "result": dict(apply_documents["result"])}
        store.w30_source_apply = apply_info
        if source_hook is not None:
            source_hook(store, apply_info)

    source_receipt = apply_info["receipt_sha256"] if apply_info else SOURCE_RECEIPT
    if kind == "loopback":
        baseline, plan = _loopback_documents(
            profile, phase, captured, source_plan=source_plan,
            source_receipt=source_receipt)
        steps = baseline["mutation_sequence"]["steps"]
    else:
        steps = _steps(phase, actions, dependency, apply_info["created"] if apply_info
                       else restore_digests)
        admitted_plan = (source_plan_document.sha256 if phase == "APPLY"
                         else _store_digest({"schema": "comsol-mcp.host-change-restore/2",
                                             "source_plan_sha256": source_plan,
                                             "dependency_sha256": dependency}))
        baseline = baseline_for(profile, actions, dependency, source_plan_document,
                                phase=phase, plan_sha=admitted_plan, steps=steps)
        plan = admitted_plan
    receipts = ({"source_plan_sha256": source_plan, "source_receipt_sha256": source_receipt}
                if phase == "RESTORE" else {})
    grant_kwargs = ({"source_plan": source_plan, "source_receipt": source_receipt}
                    if phase == "RESTORE" else {})
    provider = _write_provider(tmp_path / "provider", profile, [
        _grant(profile, "host.change." + phase.lower(), "ref-" + phase, plan,
               phase=phase, **grant_kwargs)])
    authority = ProjectAuthority(store, workspace_root=tmp_path,
                                 permission_provider=lambda: {"host_control"},
                                 grant_ceiling={"host_control"},
                                 authorization_verifier=provider)
    authority.authorize_operation = lambda project_id, permission: {
        "project_id": project_id, "workspace": profile.root.path,
        "policy": {"permissions": [permission]}}
    record, admission = store.begin_host_control_operation(
        authority=authority, provider=provider, profile=profile, phase=phase,
        plan_sha256=plan, authorization_ref="ref-" + phase, baseline=baseline, **receipts)
    store.update_job(admission["job_id"], "RUNNING")

    def intent_payload(index):
        step = steps[index]
        body = {"step_index": index, "action_id": step["action_id"],
                "resource_kind": step["resource_kind"], "resource_key": step["resource_key"],
                "dependency_sha256": step["dependency_sha256"]}
        if phase == "APPLY":
            body["desired_identity_sha256"] = step["identity_sha256"]
        else:
            body["expected_resource_sha256"] = step["expected_resource_sha256"]
        return body

    for index in range(verified):
        store.append_host_control_mutation_step_event(
            admission_id=admission["admission_id"], event=phase + "_STEP_INTENT",
            payload=intent_payload(index))
        done = dict(intent_payload(index))
        done["created_resource_sha256" if phase == "APPLY" else "removed_resource_sha256"] = (
            DEP if phase == "APPLY" else steps[index]["expected_resource_sha256"])
        store.append_host_control_mutation_step_event(
            admission_id=admission["admission_id"],
            event=phase + "_STEP_READBACK_VERIFIED", payload=done)
    if intent:
        store.append_host_control_mutation_step_event(
            admission_id=admission["admission_id"], event=phase + "_STEP_INTENT",
            payload=intent_payload(verified))
        if recovery:
            store.append_host_control_mutation_step_event(
                admission_id=admission["admission_id"], event="RECOVERY_REQUIRED",
                payload={"reason_code": "HOST_BROKER_IPC_UNKNOWN",
                         "failed_event": phase + "_STEP_INTENT", "step_index": verified,
                         "action_id": steps[verified]["action_id"],
                         "resource_kind": steps[verified]["resource_kind"],
                         "resource_key": steps[verified]["resource_key"]})
    return store, provider, admission, steps, plan


def baseline_for(profile, actions, dependency, source_plan_document, *, phase, plan_sha,
                 steps):
    """The WFP admission baseline the host owner would persist for these steps."""
    return {"schema": "comsol-mcp.windows-wfp-plan-baseline/2",
            "snapshot_sha256": "9" * 64,
            "dependency_sha256": dependency,
            "provider": dict(actions[0]["expected_resource"]),
            "sublayer": dict(actions[1]["expected_resource"]),
            "target_filter_sha256": None,
            "effective_policy_state": "UNVERIFIED",
            "wfp_snapshot_reasons": [],
            "mutation_sequence": {
                "schema": "comsol-mcp.host-control-mutation-sequence/2",
                "phase": phase, "plan_sha256": plan_sha, "steps": steps},
            # The exact approved plan the broker rebuilds and re-normalizes before it
            # will accept any requested WFP action.
            "broker_authority_plan": {
                "payload_json": source_plan_document.payload_json,
                "sha256": source_plan_document.sha256}}


def _apply_receipt(profile, plan_sha, steps, created, prior, schema, baseline):
    """The durable apply receipt a restore admission is required to name.

    Built with the host owner's closed receipt shape and digested the store's way, so
    the broker can recompute it from the persisted result instead of being handed it.
    """
    actions = [{"action_id": step["action_id"], "resource_kind": step["resource_kind"],
                "resource_key": step["resource_key"],
                "created_resource_sha256": created[step["action_id"]],
                "prior_resource_sha256": prior[step["action_id"]],
                "prior_backup_path": None} for step in steps]
    body = {"schema": schema, "plan_sha256": plan_sha, "host_id": profile.host_id,
            "platform": "windows", "actions": actions}
    receipt_sha = _store_digest(body)
    return {"plan_sha256": plan_sha, "receipt_sha256": receipt_sha, "steps": steps,
            "created": created, "baseline": baseline,
            "receipt_body": body,
            "result": {"success": True, "operation": "host.change.apply",
                       "execution_state": "SUCCEEDED",
                       "host_change_state": "APPLIED_UNVERIFIED",
                       "plan_sha256": plan_sha, "profile_sha256": profile.sha256,
                       "applied_receipt": {**body, "receipt_sha256": receipt_sha},
                       "receipt_sha256": receipt_sha, "safe_retry": False,
                       "effective_policy_state": "UNVERIFIED", "t037_state": "NOT_VERIFIED",
                       "evidence_classification": "SOFTWARE_ONLY"}}


def _pair(*, identity_changes=None, backend=None):
    """Identity-only session: authority and journal unbound, so mutations refuse."""
    profile = _profile_with_broker()
    identity = FakeIdentityApi(profile, **(identity_changes or {}))
    backend = backend if backend is not None else FakeBackend(profile)
    server = WindowsHostBrokerServer(
        profile, backend=backend, identity_api=identity,
        verified_self={"service_name": BROKER_NAME, "service_sid": BROKER_SID,
                       "pid": BROKER_PID, "process_start_epoch_ms": BROKER_BIRTH,
                       "process_start_filetime_hex": BROKER_BIRTH_HEX})
    client = WindowsHostBrokerClient(
        profile, identity_api=identity,
        transport_factory=lambda: SoftwareBrokerTransport(server, BROKER_PID, CLIENT_PID))
    client.open()
    return client, server, backend, identity


def _wired_pair(tmp_path, *, phase="APPLY", identity_changes=None, state_descriptor=STATE_PIN,
                store_descriptor=STORE_PIN, kind="wfp", entries=None, dropping=False,
                backend=None, backend_factory=None, **admission_kwargs):
    """Broker wired to a real committed admission plus a real claim journal."""
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile, **(identity_changes or {}))
    identity.values["state_descriptor"] = state_descriptor
    identity.values["store_descriptor"] = store_descriptor
    store, provider, admission, steps, plan = _admitted_store(
        tmp_path, profile, phase, kind=kind, entries=entries, **admission_kwargs)
    opened = [store, provider]
    try:
        return _wired_pair_build(
            tmp_path, profile, identity, phase, opened, store, provider, admission,
            steps, plan, backend=backend, backend_factory=backend_factory,
            dropping=dropping)
    except BaseException:
        # Anything below can refuse: an ACL gate, a claim collision, a session that
        # never authenticates.  The durable objects already opened belong to this
        # fixture, so this owner closes them on that path as well; leaving them for
        # the collector makes the interpreter under test report an unclosed SQLite
        # connection.  A cleanup error never replaces the construction failure, and
        # nothing here is retried.
        for owned in reversed(opened):
            close = getattr(owned, "close", None)
            if close is not None:
                try:
                    close()
                except BaseException:
                    pass
        raise


def _wired_pair_build(tmp_path, profile, identity, phase, opened, store, provider,
                      admission, steps, plan, *, backend, backend_factory, dropping):
    state_directory = tmp_path / "broker-state"
    state_directory.mkdir(mode=0o700)
    if backend is None:
        backend = (backend_factory(profile) if backend_factory is not None
                   else FakeBackend(profile))
    authority = OperationStoreAdmissionAuthority(
        profile, store_path=str(store.path),
        store_security_descriptor_sha256=STORE_PIN, identity_api=identity,
        allowed_writer_sids=STORE_WRITERS[0], forbidden_writer_sids=STORE_WRITERS[1])
    opened.append(authority)
    journal = BrokerEffectClaimJournal.provision(
        state_directory=str(state_directory),
        state_directory_security_descriptor_sha256=STATE_PIN, identity_api=identity,
        profile_sha256=profile.sha256,
        allowed_writer_sids=LEDGER_WRITERS[0], forbidden_writer_sids=LEDGER_WRITERS[1])
    opened.append(journal)
    source_apply = getattr(store, "w30_source_apply", None)
    if source_apply is not None:
        # The broker's own durable ledger must show that it dispatched and settled each
        # original apply step, with the resource digest its own read-back produced.
        for intent, observed in zip(source_apply["intents"], source_apply["observed"]):
            key = journal.claim_key(source_apply["admission_id"], intent["op"],
                                    intent["step_index"],
                                    intent["intent_record_sha256"])
            assert journal.claim(key, admission_id=source_apply["admission_id"],
                                 op=intent["op"],
                                 step_index=intent["step_index"]) is True
            journal.finish(key, "DONE", observed_resource_sha256=observed)
    server = WindowsHostBrokerServer(
        profile, backend=backend, identity_api=identity,
        authority=authority,
        journal=journal,
        verified_self={"service_name": BROKER_NAME, "service_sid": BROKER_SID,
                       "pid": BROKER_PID, "process_start_epoch_ms": BROKER_BIRTH,
                       "process_start_filetime_hex": BROKER_BIRTH_HEX})
    sessions = []

    def factory():
        transport = (DroppingTransport(server, BROKER_PID, CLIENT_PID)
                     if dropping and not sessions else SoftwareBrokerTransport(server, BROKER_PID, CLIENT_PID))
        sessions.append(transport)
        return transport

    client = WindowsHostBrokerClient(profile, identity_api=identity, transport_factory=factory)
    opened.append(client)
    client.open()
    client.note_admission(phase=phase, plan_sha256=plan,
                          admission_id=admission["admission_id"])
    return {"client": client, "server": server, "backend": backend, "store": store,
            "provider": provider, "admission": admission, "steps": steps, "plan": plan,
            "identity": identity, "state_directory": state_directory, "profile": profile,
            "authority": authority, "journal": journal,
            "source_apply": getattr(store, "w30_source_apply", None)}


def _provider_action(profile=None):
    """The provider action exactly as the admitted plan's normalizer derives it."""
    profile = profile if profile is not None else _profile_with_broker()
    return dict(next(a for a in _wfp_actions(profile)
                     if a["resource_kind"] == "wfp_provider"))


def _sublayer_action(profile=None):
    profile = profile if profile is not None else _profile_with_broker()
    return dict(next(a for a in _wfp_actions(profile)
                     if a["resource_kind"] == "wfp_sublayer"))


def _close(pair):
    """Close every durable object this fixture opened, by its own owner.

    The interpreter the suite runs under treats an unclosed SQLite connection as a
    fatal ResourceWarning, so the store, the read-only authority, the claim journal
    and the host-scoped provider are all closed here rather than left to the
    garbage collector.  No close error is silenced: an ambiguous close is a real
    finding and must surface.
    """
    pair["client"].close()
    pair["provider"].close()
    if pair.get("journal") is not None:
        pair["journal"].close()
    if pair.get("authority") is not None:
        pair["authority"].close()
    pair["store"].close()



class DecoyPeerTransport(SoftwareBrokerTransport):
    """The ACK and SCM both name the real broker, the pipe object does not."""

    def peer_pid(self):
        return self._server_pid + 77


class DroppingTransport(SoftwareBrokerTransport):
    """Delivers one REQ frame to the server, then loses the response."""

    dropped = False

    def request(self, frame):
        kind = json.loads(frame[4:].decode("utf-8")).get("type")
        if kind == "REQ" and not self.dropped:
            self.dropped = True
            super().request(frame)
            raise ConnectionError("pipe disconnected after dispatch")
        return super().request(frame)


def _response_of(raw):
    frames = decode_frames(raw)
    assert len(frames) == 1
    return frames[0]


# ---------------------------------------------------------------------------
# Two-way peer identity
# ---------------------------------------------------------------------------

def test_client_refuses_server_pipe_peer_that_differs_from_live_scm_pid():
    profile = _profile_with_broker()
    identity = FakeIdentityApi(profile)
    server = WindowsHostBrokerServer(
        profile, backend=FakeBackend(profile), identity_api=identity,
        verified_self={"service_name": BROKER_NAME, "service_sid": BROKER_SID,
                       "pid": BROKER_PID, "process_start_epoch_ms": BROKER_BIRTH,
                       "process_start_filetime_hex": BROKER_BIRTH_HEX})
    client = WindowsHostBrokerClient(
        profile, identity_api=identity,
        transport_factory=lambda: DecoyPeerTransport(server, BROKER_PID, CLIENT_PID))
    with pytest.raises(WindowsBrokerError) as caught:
        client.open()
    assert caught.value.code == "HOST_BROKER_SERVER_IDENTITY_MISMATCH"


def test_client_refuses_scm_running_pid_other_than_the_pipe_peer():
    with pytest.raises(WindowsBrokerError) as caught:
        _pair(identity_changes={"broker_running_pid": BROKER_PID + 5})
    assert caught.value.code == "HOST_BROKER_SERVER_IDENTITY_MISMATCH"


def test_client_opens_only_against_the_fully_pinned_broker():
    client, server, backend, identity = _pair()
    assert client._server_pid == BROKER_PID
    client.close()


def test_client_refuses_unpinned_broker_image_content():
    with pytest.raises(WindowsBrokerError) as caught:
        _pair(identity_changes={"image_sha": "f" * 64})
    assert caught.value.code == "HOST_BROKER_SERVER_IDENTITY_MISMATCH"


def test_client_refuses_broker_image_descriptor_drift():
    with pytest.raises(WindowsBrokerError) as caught:
        _pair(identity_changes={"image_descriptor": "9" * 64})
    assert caught.value.code == "HOST_BROKER_SERVER_IDENTITY_MISMATCH"


def test_client_refuses_broker_sid_type_that_is_not_unrestricted():
    with pytest.raises(WindowsBrokerError) as caught:
        _pair(identity_changes={"broker_sid_type": SERVICE_SID_TYPE_RESTRICTED})
    assert caught.value.code == "HOST_BROKER_SERVER_IDENTITY_MISMATCH"


def test_client_refuses_scm_command_line_that_is_not_the_pinned_digest():
    with pytest.raises(WindowsBrokerError) as caught:
        _pair(identity_changes={"broker_command_line": BROKER_IMAGE + " extra"})
    assert caught.value.code == "HOST_BROKER_SERVER_IDENTITY_MISMATCH"


def test_client_refuses_service_sid_reported_as_token_user():
    with pytest.raises(WindowsBrokerError) as caught:
        _pair(identity_changes={"broker_token_user": BROKER_SID})
    assert caught.value.code == "HOST_BROKER_SERVER_IDENTITY_MISMATCH"


def test_client_refuses_broker_birth_drift():
    # Same epoch millisecond, different tick: the full FILETIME is what separates
    # a recycled broker PID from the process this session authenticated.
    with pytest.raises(WindowsBrokerError) as caught:
        _pair(identity_changes={"broker_filetime": BROKER_FILETIME - 1})
    assert caught.value.code == "HOST_BROKER_SERVER_IDENTITY_MISMATCH"


def test_server_refuses_client_without_its_pinned_service_sid_in_token_groups():
    with pytest.raises(WindowsBrokerError) as caught:
        _pair(identity_changes={"client_groups": ["S-1-5-6", "S-1-5-11"]})
    assert caught.value.code == "HOST_BROKER_CLIENT_SID_REJECTED"


def test_server_refuses_another_localsystem_service_with_the_wrong_service_sid():
    with pytest.raises(WindowsBrokerError) as caught:
        _pair(identity_changes={"client_groups": ["S-1-5-80-1-2-3-4-5"]})
    assert caught.value.code == "HOST_BROKER_CLIENT_SID_REJECTED"

def test_server_refuses_client_with_disabled_or_deny_only_pinned_sid_group():
    # The pinned SID sits in TOKEN_GROUPS, but the kernel's own row never said
    # SE_GROUP_ENABLED without SE_GROUP_USE_FOR_DENY_ONLY.  A disabled or
    # deny-only group cannot carry the pipe ACL grant for that service SID, so
    # naming it does not prove the peer is the ControlDaemon service.
    with pytest.raises(WindowsBrokerError) as caught:
        _pair(identity_changes={"client_groups_disabled": [SERVICE_SID]})
    assert caught.value.code == "HOST_BROKER_CLIENT_SID_GROUP_NOT_ENABLED"


def test_server_refuses_client_group_membership_without_attribute_proof():
    # A TOKEN_GROUPS read that returned SIDs but no SE_GROUP attributes leaves
    # every membership claim unproven: production refuses rather than assuming
    # the group was enabled.
    with pytest.raises(WindowsBrokerError) as caught:
        _pair(identity_changes={"client_group_attrs": False})
    assert caught.value.code == "HOST_BROKER_CLIENT_SID_GROUP_ATTRS_UNREADABLE"


def test_server_refuses_client_enabled_group_list_inconsistent_with_groups():
    # An enabled list naming a SID the group array never carried means the two
    # measurements cannot both describe the token, so neither is trusted.
    with pytest.raises(WindowsBrokerError) as caught:
        _pair(identity_changes={"client_groups_extra_enabled": ["S-1-5-11"]})
    assert caught.value.code == "HOST_BROKER_CLIENT_SID_GROUP_ATTRS_UNREADABLE"


def test_server_refuses_client_whose_token_user_is_the_service_sid():
    with pytest.raises(WindowsBrokerError) as caught:
        _pair(identity_changes={"client_token_user": SERVICE_SID})
    assert caught.value.code == "HOST_BROKER_CLIENT_TOKEN_USER_NOT_LOCALSYSTEM"


def test_server_refuses_client_that_is_not_the_live_scm_daemon_pid():
    with pytest.raises(WindowsBrokerError) as caught:
        _pair(identity_changes={"main_running_pid": CLIENT_PID + 9})
    assert caught.value.code == "HOST_BROKER_CLIENT_NOT_SCM_DAEMON"


def test_server_refuses_client_sid_type_that_is_not_restricted():
    with pytest.raises(WindowsBrokerError) as caught:
        _pair(identity_changes={"main_sid_type": SERVICE_SID_TYPE_UNRESTRICTED})
    assert caught.value.code == "HOST_BROKER_CLIENT_SID_REJECTED"


def test_server_refuses_unpinned_client_image_content():
    with pytest.raises(WindowsBrokerError) as caught:
        _pair(identity_changes={"client_image_sha": "0" * 64})
    assert caught.value.code == "HOST_BROKER_CLIENT_IMAGE_HASH_MISMATCH"


# ---------------------------------------------------------------------------
# Read-only preflight: works before any admission, cannot carry or cause effects
# ---------------------------------------------------------------------------

def test_observe_reads_work_before_any_admission_note():
    client, server, backend, _ = _pair()
    assert client.call("loopback.read", {}) == []
    assert client.wfp_mutation_api().observe_snapshot()["state"] == "COMPLETE_READ_ONLY"
    assert client.wfp_mutation_api().read_provider(PROVIDER_KEY)["key"] == PROVIDER_KEY
    client.wfp_mutation_api().preflight_security_descriptors(
        [{"resource_kind": "wfp_provider", "resource_key": PROVIDER_KEY},
         {"resource_kind": "wfp_sublayer", "resource_key": SUBLAYER_KEY}])
    assert backend.effects == []


def test_observe_read_cannot_carry_a_mutation_binding(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].call("loopback.read", {}, phase="APPLY", plan_sha256=PLAN,
                                admission_id=pair["admission"]["admission_id"])
        assert caught.value.code == "HOST_BROKER_BINDING_INVALID"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_observe_read_of_unpinned_resource_is_refused():
    client, server, backend, _ = _pair()
    with pytest.raises(WindowsBrokerError) as caught:
        client.call("wfp.read_filter", {"filter_key": "{33333333-3333-4333-8333-333333333334}"})
    assert caught.value.code == "HOST_BROKER_ACTION_UNBOUND"


def test_mutation_without_any_note_is_refused_on_the_client():
    client, server, backend, _ = _pair()
    with pytest.raises(WindowsBrokerError) as caught:
        client.call("loopback.write", {"entries": [target_entry(client.profile.windows_isolation)],
                                       "expected_post_sha256": "c" * 64})
    assert caught.value.code == "HOST_BROKER_BINDING_REQUIRED"
    assert backend.effects == []


def test_unbound_authority_and_journal_refuse_every_mutation(tmp_path):
    client, server, backend, identity = _pair()
    profile = client.profile
    entries = [target_entry(profile.windows_isolation)]
    client.note_admission(phase="APPLY", plan_sha256=PLAN, admission_id="adm-1")
    with pytest.raises(WindowsBrokerError) as caught:
        client.loopback_api().write(entries)
    assert caught.value.code == "HOST_BROKER_AUTHORITY_UNBOUND"
    assert backend.effects == []


def test_desktop_operations_refuse_without_a_launch_authority():
    client, server, backend, _ = _pair()
    client.note_admission(phase="LAUNCH", plan_sha256=client.profile.sha256,
                          admission_id="birth:" + "8" * 32)
    with pytest.raises(WindowsBrokerError) as caught:
        client.desktop_create(birth_admission_sha256="8" * 64)
    assert caught.value.code == "HOST_BROKER_LAUNCH_AUTHORITY_UNBOUND"
    assert backend.desktops == {}


# ---------------------------------------------------------------------------
# Authority is the committed OperationStore admission, never the wire claim
# ---------------------------------------------------------------------------

def test_wire_claim_alone_executes_nothing(tmp_path):
    pair = _wired_pair(tmp_path, intent=False)
    try:
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_ADMISSION_NO_PENDING_STEP"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_invented_admission_id_executes_nothing(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        pair["client"].note_admission(phase="APPLY", plan_sha256=PLAN, admission_id="adm-fake")
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_ADMISSION_UNRECORDED"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_action_key_outside_the_admitted_step_executes_nothing(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        action = _provider_action()
        action["resource_key"] = SUBLAYER_KEY
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=action)
        assert caught.value.code == "HOST_BROKER_ACTION_UNBOUND"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_admitted_step_dispatches_once_and_a_second_call_is_refused(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        api = pair["client"].wfp_mutation_api()
        assert api.create_provider(action=_provider_action())["provider_key"] == PROVIDER_KEY
        assert len(pair["backend"].effects) == 1
        with pytest.raises(WindowsBrokerError) as caught:
            api.create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED"
        assert len(pair["backend"].effects) == 1
    finally:
        _close(pair)


def test_second_broker_session_over_the_same_store_and_journal_refuses(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        assert pair["client"].wfp_mutation_api().create_provider(
            action=_provider_action())["provider_key"] == PROVIDER_KEY
        pair["client"].close()
        second = WindowsHostBrokerClient(
            pair["profile"], identity_api=pair["identity"],
            transport_factory=lambda: SoftwareBrokerTransport(pair["server"], BROKER_PID, CLIENT_PID))
        second.open()
        second.note_admission(phase="APPLY", plan_sha256=pair["plan"],
                              admission_id=pair["admission"]["admission_id"])
        with pytest.raises(WindowsBrokerError) as caught:
            second.wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED"
        assert len(pair["backend"].effects) == 1
    finally:
        _close(pair)


def test_broker_restart_still_refuses_an_already_claimed_step(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        assert pair["client"].wfp_mutation_api().create_provider(
            action=_provider_action())["provider_key"] == PROVIDER_KEY
        # A brand-new server, journal and authority: the claim file and the
        # durable store survive, so the same admitted step can never dispatch
        # a second time.
        # A restarted broker process re-opens the same durable objects.  Both are
        # closed by whoever opened them: leaving an OperationStore-style or claim-ledger
        # connection to the garbage collector produces a ResourceWarning, which the
        # pinned interpreter turns into an error.
        restarted_authority = OperationStoreAdmissionAuthority(
            pair["profile"], store_path=str(pair["store"].path),
            store_security_descriptor_sha256=STORE_PIN, identity_api=pair["identity"],
            allowed_writer_sids=STORE_WRITERS[0], forbidden_writer_sids=STORE_WRITERS[1])
        restarted_journal = BrokerEffectClaimJournal(
            state_directory=str(pair["state_directory"]),
            state_directory_security_descriptor_sha256=STATE_PIN,
            identity_api=pair["identity"], profile_sha256=pair["profile"].sha256,
            allowed_writer_sids=LEDGER_WRITERS[0],
            forbidden_writer_sids=LEDGER_WRITERS[1])
        restarted = WindowsHostBrokerServer(
            pair["profile"], backend=FakeBackend(pair["profile"]),
            identity_api=pair["identity"],
            authority=restarted_authority, journal=restarted_journal,
            verified_self={"service_name": BROKER_NAME, "service_sid": BROKER_SID,
                           "pid": BROKER_PID, "process_start_epoch_ms": BROKER_BIRTH,
                           "process_start_filetime_hex": BROKER_BIRTH_HEX})
        third = WindowsHostBrokerClient(
            pair["profile"], identity_api=pair["identity"],
            transport_factory=lambda: SoftwareBrokerTransport(restarted, BROKER_PID, CLIENT_PID))
        try:
            third.open()
            third.note_admission(phase="APPLY", plan_sha256=pair["plan"],
                                 admission_id=pair["admission"]["admission_id"])
            with pytest.raises(WindowsBrokerError) as caught:
                third.wfp_mutation_api().create_provider(action=_provider_action())
            assert caught.value.code == "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED"
        finally:
            restarted.stop()
            third.close()
            restarted_journal.close()
            restarted_authority.close()
    finally:
        _close(pair)


def test_recovery_fenced_admission_executes_nothing(tmp_path):
    pair = _wired_pair(tmp_path, recovery=True)
    try:
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_ADMISSION_RECOVERY_REQUIRED"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_restore_must_follow_the_reverse_admitted_order(tmp_path):
    pair = _wired_pair(tmp_path, phase="RESTORE")
    try:
        api = pair["client"].wfp_mutation_api()
        # Every restore step names the plan-derived action; the journaled receipt
        # digest is what decides which object may be removed.
        with pytest.raises(WindowsBrokerError) as caught:
            api.delete_provider(action=_provider_action(pair["profile"]),
                                expected_resource_sha256=
                                    pair["steps"][1]["expected_resource_sha256"])
        assert caught.value.code == "HOST_BROKER_ACTION_UNBOUND"
        assert api.delete_sublayer(
            action=_sublayer_action(pair["profile"]),
            expected_resource_sha256=pair["steps"][0]["expected_resource_sha256"]) is None
        assert [item[0] for item in pair["backend"].effects] == ["wfp.delete_sublayer"]
    finally:
        _close(pair)


def test_restore_binding_without_its_two_receipts_is_refused(tmp_path):
    pair = _wired_pair(tmp_path, phase="RESTORE")
    try:
        pair["store"].db.execute(
            "UPDATE host_control_admissions SET source_plan_sha256=NULL WHERE admission_id=?",
            (pair["admission"]["admission_id"],))
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().delete_sublayer(
                action={"resource_kind": "wfp_sublayer", "resource_key": SUBLAYER_KEY},
                expected_resource_sha256="3" * 64)
        assert caught.value.code == "HOST_BROKER_ADMISSION_BINDING_MISMATCH"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def _canonical_document(value):
    """The store's own canonical JSON form, for controlled store surgery in tests."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _rewrite_apply_history(store, apply_info, substituted):
    """Re-word the daemon-writable apply journal and its terminal receipt.

    Chain and receipt digests are recomputed in the store's own canonical form, so the
    rewritten apply history stays internally valid and a restore can be admitted against
    it.  Only the broker's protected ledger still records what its own native call read
    back, which is exactly what the restore check then compares.
    """
    with store.lock:
        previous, sequence = "0" * 64, 0
        rows = store.db.execute(
            "SELECT id, metadata FROM job_events WHERE job_id=? AND event=? ORDER BY id",
            (apply_info["job_id"], _JOURNAL_EVENT_NAME)).fetchall()
        for row in rows:
            record = json.loads(row["metadata"])
            if record["event"] == "APPLY_STEP_READBACK_VERIFIED":
                record["payload"]["created_resource_sha256"] = substituted[
                    record["payload"]["action_id"]]
            record["previous_sha256"] = previous
            record["sequence"] = sequence
            body = {key: value for key, value in record.items() if key != "record_sha256"}
            record["record_sha256"] = _store_digest(body)
            store.db.execute("UPDATE job_events SET metadata=? WHERE id=?",
                             (_canonical_document(record), row["id"]))
            previous, sequence = record["record_sha256"], sequence + 1
        applied = {key: value for key, value in apply_info["result"]["applied_receipt"].items()
                   if key != "receipt_sha256"}
        applied["actions"] = [dict(item,
                                   created_resource_sha256=substituted[item["action_id"]])
                              for item in applied["actions"]]
        receipt_sha = _store_digest(applied)
        result = dict(apply_info["result"])
        result["applied_receipt"] = {**applied, "receipt_sha256": receipt_sha}
        result["receipt_sha256"] = receipt_sha
        store.db.execute("UPDATE operations SET result=? WHERE operation_id=?",
                         (_canonical_document(result), apply_info["operation_id"]))
    apply_info["receipt_sha256"] = receipt_sha
    apply_info["created"] = dict(substituted)


def _journal_intent_record(store, admission, event, step_index):
    """The store's own chain digest for one admitted step's intent record."""
    with store.lock:
        rows = store.db.execute(
            "SELECT metadata FROM job_events WHERE job_id=? AND event=? ORDER BY id",
            (admission["job_id"], _JOURNAL_EVENT_NAME)).fetchall()
    for row in rows:
        record = json.loads(row["metadata"])
        if record["event"] == event and int(record["payload"]["step_index"]) == step_index:
            return str(record["record_sha256"])
    raise AssertionError("no such journaled intent")


def _drop_apply_receipt(store, apply_info):
    """Leave a successful apply row with no durable receipt behind it."""
    with store.lock:
        result = dict(apply_info["result"])
        result.pop("applied_receipt")
        store.db.execute("UPDATE operations SET result=? WHERE operation_id=?",
                         (_canonical_document(result), apply_info["operation_id"]))


def test_restore_refuses_when_the_apply_result_lost_its_receipt(tmp_path):
    pair = _wired_pair(tmp_path, phase="RESTORE", source_hook=_drop_apply_receipt)
    try:
        assert pair["source_apply"] is not None
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().delete_sublayer(
                action=_sublayer_action(pair["profile"]),
                expected_resource_sha256=pair["steps"][0]["expected_resource_sha256"])
        assert caught.value.code == "HOST_BROKER_RESTORE_RECEIPT_UNBOUND"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_restore_refuses_an_absent_original_apply(tmp_path):
    pair = _wired_pair(tmp_path, phase="RESTORE", source_apply=False)
    try:
        assert pair["source_apply"] is None
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().delete_sublayer(
                action=_sublayer_action(pair["profile"]),
                expected_resource_sha256=pair["steps"][0]["expected_resource_sha256"])
        assert caught.value.code == "HOST_BROKER_RESTORE_SOURCE_UNBOUND"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_restore_refuses_a_rewritten_apply_history_that_names_another_resource(tmp_path):
    """A foreign object under the same key cannot be deleted on a rewritten story.

    The apply journal, its chain and the terminal receipt are all re-worded to the
    replacement's digests, and the restore is admitted against that history, so every
    store-side check agrees.  The broker still refuses because its own ledger records a
    different resource digest for the effect it personally dispatched.
    """
    profile = _profile_with_broker()
    substituted = {action["action_id"]: hashlib.sha256(
        ("fixture-foreign-replacement-" + action["action_id"]).encode("utf-8")).hexdigest()
        for action in _wfp_actions(profile)}

    def hook(store, info):
        _rewrite_apply_history(store, info, substituted)

    pair = _wired_pair(tmp_path, phase="RESTORE", source_hook=hook)
    try:
        # The store now consistently names the replacement, while the broker claim does
        # not; that disagreement is the whole point of the check.
        assert pair["steps"][0]["expected_resource_sha256"] == substituted[
            pair["steps"][0]["action_id"]]
        assert all(item != substituted[step["action_id"]] for item, step
                   in zip(pair["source_apply"]["observed"], _steps("APPLY",
                                                                   _wfp_actions(profile))))
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().delete_sublayer(
                action=_sublayer_action(pair["profile"]),
                expected_resource_sha256=pair["steps"][0]["expected_resource_sha256"])
        assert caught.value.code == "HOST_BROKER_RESTORE_EFFECT_UNATTESTED"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_restore_refuses_a_done_claim_without_an_observed_resource(tmp_path):
    pair = _wired_pair(tmp_path, phase="RESTORE")
    try:
        with pair["journal"]._lock:
            pair["journal"]._db.execute(
                "UPDATE broker_effect_claims SET resource_sha256=NULL WHERE state='DONE'")
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().delete_sublayer(
                action=_sublayer_action(pair["profile"]),
                expected_resource_sha256=pair["steps"][0]["expected_resource_sha256"])
        assert caught.value.code == "HOST_BROKER_RESTORE_EFFECT_UNATTESTED"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_restore_refuses_when_this_broker_never_attested_the_apply(tmp_path):
    pair = _wired_pair(tmp_path, phase="RESTORE")
    try:
        with pair["journal"]._lock:
            pair["journal"]._db.execute("DELETE FROM broker_effect_claims")
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().delete_sublayer(
                action=_sublayer_action(pair["profile"]),
                expected_resource_sha256=pair["steps"][0]["expected_resource_sha256"])
        assert caught.value.code == "HOST_BROKER_RESTORE_EFFECT_UNATTESTED"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_a_terminal_claim_is_never_rewritten(tmp_path):
    pair = _wired_pair(tmp_path, phase="RESTORE")
    try:
        info = pair["source_apply"]
        intent = info["intents"][0]
        key = pair["journal"].claim_key(info["admission_id"], intent["op"],
                                        intent["step_index"],
                                        intent["intent_record_sha256"])
        assert pair["journal"].state_of(key) == "DONE"
        with pytest.raises(WindowsBrokerError) as again:
            pair["journal"].finish(key, "UNKNOWN")
        assert again.value.code == "HOST_BROKER_JOURNAL_STATE_CONFLICT"
        assert pair["journal"].state_of(key) == "DONE"
        with pytest.raises(WindowsBrokerError) as malformed:
            pair["journal"].finish("f" * 64, "DONE", observed_resource_sha256="not-a-sha")
        assert malformed.value.code == "HOST_BROKER_JOURNAL_STATE_INVALID"
    finally:
        _close(pair)


def test_a_create_effect_that_cannot_name_its_readback_is_unknown(tmp_path):
    """An effect whose result this broker cannot digest never becomes a DONE claim.

    Without a broker-observed digest the effect can never be reversed later, so the
    claim is left UNKNOWN and the same admitted step cannot be dispatched again.
    """
    class _BlindBackend(FakeBackend):
        def create_sublayer(self, payload):
            self.effects.append(("wfp.create_sublayer", payload["action"]["resource_key"]))
            return None

    pair = _wired_pair(tmp_path, verified=1, backend_factory=_BlindBackend)
    try:
        with pytest.raises(WindowsBrokerEffectUnknownError) as caught:
            pair["client"].wfp_mutation_api().create_sublayer(
                action=_sublayer_action(pair["profile"]),
                expected_provider_sha256=pair["steps"][1]["dependency_sha256"])
        assert caught.value.code == "HOST_BROKER_EFFECT_READBACK_UNBOUND"
        assert caught.value.safe_retry is False
        assert [item[0] for item in pair["backend"].effects] == ["wfp.create_sublayer"]
        intent_record = _journal_intent_record(pair["store"], pair["admission"],
                                              "APPLY_STEP_INTENT", 1)
        key = pair["journal"].claim_key(pair["admission"]["admission_id"],
                                       "wfp.create_sublayer", 1, intent_record)
        assert pair["journal"].state_of(key) == "UNKNOWN"
        # A fresh session over the same journal still cannot re-dispatch the step whose
        # outcome this broker could not name.
        pair["client"].close()
        second = WindowsHostBrokerClient(
            pair["profile"], identity_api=pair["identity"],
            transport_factory=lambda: SoftwareBrokerTransport(
                pair["server"], BROKER_PID, CLIENT_PID))
        second.open()
        second.note_admission(phase="APPLY", plan_sha256=pair["plan"],
                              admission_id=pair["admission"]["admission_id"])
        with pytest.raises(WindowsBrokerError) as replay:
            second.wfp_mutation_api().create_sublayer(
                action=_sublayer_action(pair["profile"]),
                expected_provider_sha256=pair["steps"][1]["dependency_sha256"])
        assert replay.value.code == "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED"
        assert len(pair["backend"].effects) == 1
        second.close()
    finally:
        _close(pair)


def test_tampered_admission_baseline_is_refused(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        row = pair["store"].db.execute(
            "SELECT baseline_json FROM host_control_admissions").fetchone()
        forged = json.loads(row["baseline_json"])
        forged["mutation_sequence"]["steps"][0]["identity_sha256"] = "9" * 64
        pair["store"].db.execute(
            "UPDATE host_control_admissions SET baseline_json=? WHERE admission_id=?",
            (json.dumps(forged, sort_keys=True, separators=(",", ":")),
             pair["admission"]["admission_id"]))
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_ADMISSION_BASELINE_MISMATCH"
    finally:
        _close(pair)


def test_tampered_admission_scope_digest_is_refused(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        pair["store"].db.execute(
            "UPDATE host_control_admissions SET scope_sha256=? WHERE admission_id=?",
            ("f" * 64, pair["admission"]["admission_id"]))
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_ADMISSION_SCOPE_DIGEST_MISMATCH"
    finally:
        _close(pair)


def test_tampered_durable_journal_record_is_refused(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        rows = pair["store"].db.execute(
            "SELECT id, metadata FROM job_events ORDER BY id").fetchall()
        target = [row for row in rows
                  if json.loads(row["metadata"]).get("schema")
                  == "comsol-mcp.host-control-mutation-journal/2"]
        assert target
        record = json.loads(target[-1]["metadata"])
        record["payload"]["resource_key"] = SUBLAYER_KEY
        pair["store"].db.execute("UPDATE job_events SET metadata=? WHERE id=?",
                                 (json.dumps(record, sort_keys=True, separators=(",", ":")),
                                  target[-1]["id"]))
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_ADMISSION_JOURNAL_MISMATCH"
    finally:
        _close(pair)


def test_plan_claim_outside_the_admission_is_refused(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        pair["client"].note_admission(phase="APPLY", plan_sha256="e" * 64,
                                      admission_id=pair["admission"]["admission_id"])
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_ADMISSION_BINDING_MISMATCH"
    finally:
        _close(pair)


def test_two_threads_one_admitted_step_only_one_effect(tmp_path):
    pair = _wired_pair(tmp_path)
    results, errors = [], []

    def attempt():
        client = WindowsHostBrokerClient(
            pair["profile"], identity_api=pair["identity"],
            transport_factory=lambda: SoftwareBrokerTransport(pair["server"], BROKER_PID, CLIENT_PID))
        try:
            client.open()
            client.note_admission(phase="APPLY", plan_sha256=pair["plan"],
                                  admission_id=pair["admission"]["admission_id"])
            results.append(client.wfp_mutation_api().create_provider(
                action=_provider_action()))
        except BaseException as exc:
            errors.append(exc)
        finally:
            client.close()

    try:
        threads = [threading.Thread(target=attempt) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(results) == 1
        assert len(errors) == 1
        assert isinstance(errors[0], WindowsBrokerRefusedError)
        assert errors[0].code == "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED"
        assert len(pair["backend"].effects) == 1
    finally:
        _close(pair)


# ---------------------------------------------------------------------------
# IPC loss and ambiguity: durable UNKNOWN, no replay, no compensation
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Loopback effects are bound to the persisted leaf, never to a wire-chosen list
# ---------------------------------------------------------------------------

def test_disconnected_write_stays_unknown_and_refuses_replay(tmp_path):
    entries = [_foreign_entry()]
    pair = _wired_pair(tmp_path, kind="loopback", entries=entries, dropping=True)
    applied = entries + [target_entry(pair["profile"].windows_isolation)]
    try:
        with pytest.raises(WindowsBrokerEffectUnknownError) as caught:
            pair["client"].loopback_api().write(applied)
        assert caught.value.code == "HOST_BROKER_IPC_UNKNOWN"
        assert caught.value.safe_retry is False
        assert len(pair["backend"].effects) == 1
        # A new session, the same admission: the journal kept the claim, so the
        # dispatched-and-lost effect is never re-run.
        pair["client"].open()
        pair["client"].note_admission(phase="APPLY", plan_sha256=pair["plan"],
                                      admission_id=pair["admission"]["admission_id"])
        with pytest.raises(WindowsBrokerRefusedError) as refused:
            pair["client"].loopback_api().write(applied)
        assert refused.value.code == "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED"
        assert len(pair["backend"].effects) == 1
    finally:
        _close(pair)


def test_ambiguous_native_write_is_unknown_with_no_compensation(tmp_path):
    entries = [_foreign_entry()]
    pair = _wired_pair(tmp_path, kind="loopback", entries=entries,
                       backend_factory=lambda profile: FakeBackend(
                           profile, ambiguous_write=True))
    applied = entries + [target_entry(pair["profile"].windows_isolation)]
    try:
        with pytest.raises(WindowsBrokerEffectUnknownError) as caught:
            pair["client"].loopback_api().write(applied)
        assert caught.value.code == "HOST_BROKER_LOOPBACK_EFFECT_UNKNOWN"
        assert len(pair["backend"].effects) == 1
        assert pair["backend"].entries == []
        with pytest.raises(WindowsBrokerError) as second:
            pair["client"].loopback_api().write(applied)
        assert second.value.code == "HOST_BROKER_SESSION_REQUIRED"
        assert len(pair["backend"].effects) == 1
    finally:
        _close(pair)


def test_loopback_write_of_a_list_the_admission_never_committed_executes_nothing(tmp_path):
    entries = [_foreign_entry()]
    pair = _wired_pair(tmp_path, kind="loopback", entries=entries)
    try:
        # The captured baseline alone is not the admitted apply effect.
        with pytest.raises(WindowsBrokerRefusedError) as caught:
            pair["client"].loopback_api().write(entries)
        assert caught.value.code == "HOST_BROKER_ACTION_UNBOUND"
        foreign = [entries[0], {"sid_string": "S-1-5-21-1111-2222",
                                "sid_hex": sid_bytes_from_text("S-1-5-21-1111-2222").hex(),
                                "attributes": 0}]
        with pytest.raises(WindowsBrokerRefusedError) as second:
            pair["client"].loopback_api().write(foreign)
        assert second.value.code == "HOST_BROKER_ACTION_UNBOUND"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_loopback_write_with_a_forged_post_digest_executes_nothing(tmp_path):
    entries = [_foreign_entry()]
    pair = _wired_pair(tmp_path, kind="loopback", entries=entries)
    applied = entries + [target_entry(pair["profile"].windows_isolation)]
    try:
        with pytest.raises(WindowsBrokerRefusedError) as caught:
            pair["client"].call("loopback.write",
                                {"entries": applied, "expected_post_sha256": "0" * 64})
        assert caught.value.code == "HOST_BROKER_ACTION_UNBOUND"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_loopback_restore_writes_the_captured_baseline_only(tmp_path):
    entries = [_foreign_entry()]
    pair = _wired_pair(tmp_path, phase="RESTORE", kind="loopback", entries=entries)
    applied = entries + [target_entry(pair["profile"].windows_isolation)]
    try:
        with pytest.raises(WindowsBrokerRefusedError) as caught:
            pair["client"].loopback_api().write(applied)
        assert caught.value.code == "HOST_BROKER_ACTION_UNBOUND"
        assert pair["backend"].effects == []
        assert pair["client"].loopback_api().write(entries) is None
        assert pair["backend"].effects == [("loopback.write", config_sha(entries))]
    finally:
        _close(pair)


def test_internally_consistent_forged_loopback_leaf_is_refused(tmp_path):
    entries = [_foreign_entry()]
    pair = _wired_pair(tmp_path, kind="loopback", entries=entries)
    applied = entries + [target_entry(pair["profile"].windows_isolation)]
    row = pair["store"].db.execute(
        "SELECT admission_id, baseline_json FROM host_control_admissions").fetchone()
    forged = json.loads(row["baseline_json"])
    other_text = "S-1-5-21-1111-2222"
    other = {"sid_string": other_text, "sid_hex": sid_bytes_from_text(other_text).hex(),
             "attributes": 0}
    forged["loopback_baseline"]["entries"] = [other]
    forged["loopback_baseline"]["baseline_sha256"] = config_sha([other])
    forged["dependency_sha256"] = loopback_digest(
        {"target": forged["loopback_target"], "baseline": forged["loopback_baseline"]})
    pair["store"].db.execute(
        "UPDATE host_control_admissions SET baseline_json=?, baseline_sha256=?"
        " WHERE admission_id=?",
        (json.dumps(forged, sort_keys=True, separators=(",", ":")), loopback_digest(forged),
         row["admission_id"]))
    try:
        with pytest.raises(WindowsBrokerRefusedError) as caught:
            pair["client"].loopback_api().write(applied)
        assert caught.value.code == "HOST_BROKER_ADMISSION_BASELINE_MISMATCH"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_loopback_leaf_target_from_another_profile_is_refused(tmp_path):
    entries = [_foreign_entry()]
    pair = _wired_pair(tmp_path, kind="loopback", entries=entries)
    applied = entries + [target_entry(pair["profile"].windows_isolation)]
    row = pair["store"].db.execute(
        "SELECT admission_id, baseline_json FROM host_control_admissions").fetchone()
    forged = json.loads(row["baseline_json"])
    stranger = {"sid_string": "S-1-15-2-999", "sid_hex": sid_bytes_from_text("S-1-15-2-999").hex(),
                "attributes": 0}
    forged["loopback_target"] = stranger
    forged["loopback_baseline"]["entries"] = [_foreign_entry()]
    forged["loopback_baseline"]["baseline_sha256"] = config_sha([_foreign_entry()])
    forged["dependency_sha256"] = loopback_digest(
        {"target": stranger, "baseline": forged["loopback_baseline"]})
    forged["mutation_sequence"]["steps"][0]["dependency_sha256"] = forged["dependency_sha256"]
    forged["mutation_sequence"]["steps"][0]["resource_key"] = LOOPBACK_GUID
    pair["store"].db.execute(
        "UPDATE host_control_admissions SET baseline_json=?, baseline_sha256=?"
        " WHERE admission_id=?",
        (json.dumps(forged, sort_keys=True, separators=(",", ":")), loopback_digest(forged),
         row["admission_id"]))
    try:
        with pytest.raises(WindowsBrokerRefusedError) as caught:
            pair["client"].loopback_api().write(applied)
        assert caught.value.code in ("HOST_BROKER_ADMISSION_SCOPE_MISMATCH",
                                     "HOST_BROKER_ADMISSION_JOURNAL_MISMATCH")
        assert pair["backend"].effects == []
    finally:
        _close(pair)


# ---------------------------------------------------------------------------
# Fixed ABI, closed config pins, pinned pipe instance, durable claims
# ---------------------------------------------------------------------------

def test_query_service_configw_layout_matches_winsvc_h():
    names = [name for name, _ in QUERY_SERVICE_CONFIGW._fields_]
    assert names == ["dwServiceType", "dwStartType", "dwErrorControl", "lpBinaryPathName",
                     "lpLoadOrderGroup", "dwTagId", "lpDependencies", "lpServiceStartName",
                     "lpDisplayName"]
    kinds = [kind for _, kind in QUERY_SERVICE_CONFIGW._fields_]
    assert kinds == [ctypes.c_uint32] * 3 + [ctypes.c_wchar_p] * 2 + [ctypes.c_uint32] \
        + [ctypes.c_void_p] + [ctypes.c_wchar_p] * 2
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        offsets = {name: getattr(QUERY_SERVICE_CONFIGW, name).offset for name in names}
        assert offsets == {"dwServiceType": 0, "dwStartType": 4, "dwErrorControl": 8,
                           "lpBinaryPathName": 16, "lpLoadOrderGroup": 24, "dwTagId": 32,
                           "lpDependencies": 40, "lpServiceStartName": 48,
                           "lpDisplayName": 56}
        assert ctypes.sizeof(QUERY_SERVICE_CONFIGW) == 64


def test_filetime_epoch_constant_is_the_full_seventeen_digit_value():
    assert FILETIME_EPOCH_100NS == 116_444_736_000_000_000
    source = (Path(__file__).resolve().parents[1]
              / "comsol_mcp" / "_windows_t037_privileged_broker.py").read_text(encoding="utf-8")
    flattened = source.replace("_", "")
    truncated = [item for item in re.findall(r"\b116444736\d*\b", flattened)
                 if len(item) != 18]
    assert truncated == []


def test_service_command_line_is_parsed_and_bound_by_digest_not_path_equality():
    assert parse_service_binary_path(BROKER_COMMAND_LINE) == BROKER_IMAGE
    assert parse_service_binary_path(BROKER_IMAGE + " -m comsol_mcp.x") == BROKER_IMAGE
    assert parse_service_binary_path("") is None
    assert parse_service_binary_path(chr(34) + "unterminated") is None
    # The full command line is what the SCM returns; the pinned exe is only the
    # parsed image, so the two are never compared equal.
    assert BROKER_COMMAND_LINE != BROKER_IMAGE


def _config_document(tmp_path):
    return {"schema": CONFIG_SCHEMA, "profile_path": str(tmp_path / "profile.json"),
            "profile_document_sha256": "9" * 64,
            "store_path": str(tmp_path / "operations.sqlite3"),
            "store_security_descriptor_sha256": STORE_PIN,
            "state_directory": str(tmp_path / "broker-state"),
            "state_directory_security_descriptor_sha256": STATE_PIN}


def test_broker_config_core_pin_is_acyclic_and_not_the_raw_file_digest(tmp_path):
    document = _config_document(tmp_path)
    path = tmp_path / "broker.json"
    path.write_text(json.dumps(document, sort_keys=True, separators=(",", ":")),
                    encoding="utf-8")
    loaded, raw_sha = load_broker_config(str(path))
    assert loaded == document
    core = config_core_sha256(document)
    assert core != raw_sha
    # Changing the profile document digest cannot move the config pin, so the
    # profile can pin the config without a fixpoint.
    assert config_core_sha256({**document, "profile_document_sha256": "0" * 64}) == core
    assert config_core_sha256({**document, "state_directory": str(tmp_path / "other")}) != core


def test_broker_config_missing_any_pin_is_refused(tmp_path):
    for missing in ("store_path", "store_security_descriptor_sha256", "state_directory",
                    "state_directory_security_descriptor_sha256", "profile_document_sha256"):
        document = _config_document(tmp_path)
        document.pop(missing)
        path = tmp_path / ("broker-" + missing + ".json")
        path.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(WindowsBrokerError) as caught:
            load_broker_config(str(path))
        assert caught.value.code == "HOST_BROKER_CONFIG_INVALID", missing


def test_broker_config_rejects_an_extra_unpinned_field(tmp_path):
    document = _config_document(tmp_path)
    document["admission_sha256"] = "1" * 64
    path = tmp_path / "broker-extra.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(WindowsBrokerError) as caught:
        load_broker_config(str(path))
    assert caught.value.code == "HOST_BROKER_CONFIG_INVALID"


def test_launch_creation_flags_are_pinned_to_the_suspended_extended_set():
    validate_launch_flags(LAUNCH_REQUIRED_FLAGS)
    validate_launch_flags(LAUNCH_REQUIRED_FLAGS | 0x00000200)
    for flags in (LAUNCH_REQUIRED_FLAGS | 0x00000010, LAUNCH_REQUIRED_FLAGS | 0x08000000,
                  LAUNCH_REQUIRED_FLAGS | 0x00000001, LAUNCH_REQUIRED_FLAGS ^ 0x00000400,
                  "0x400", True):
        with pytest.raises(ExecutionContractError) as caught:
            validate_launch_flags(flags)
        assert caught.value.code == "HOST_BROKER_FLAGS_UNPINNED"


class _FakeNativeApi(CtypesBrokerIdentityApi):
    """Production native wrappers over recorded stand-in DLL calls.

    create_pipe, pipe_accept, pipe_read, pipe_write, open_pinned_handle,
    file_identity and pipe_security_sha256 are the production implementations:
    only the DLL entries are replaced, so the pinned pipe flags, the overlapped
    cancel path, the converted-descriptor release, the eight GetSecurityInfo
    parameters and the BY_HANDLE_FILE_INFORMATION offsets all run offline.
    """

    def __init__(self, *, descriptor_bytes=SELF_RELATIVE_SD, accept_states=("PENDING",),
                 read_chunks=(), file_entries=None, client_pid=CLIENT_PID, acl=None,
                 self_relative=True, tokens=None, service_status=None,
                 service_config_rows=None, process_image=DAEMON_IMAGE,
                 process_birth_filetime=FILETIME_EPOCH_100NS
                                          + CLIENT_BIRTH * 10_000):
        self._kernel = None
        self.descriptor_bytes = descriptor_bytes
        self.self_relative = self_relative
        self.descriptor_buffer = ctypes.create_string_buffer(descriptor_bytes,
                                                             len(descriptor_bytes))
        self.descriptor_address = ctypes.addressof(self.descriptor_buffer)
        # The pins are canonical digests of a self-relative descriptor, so the
        # stand-in advertises the same digest semantics the production read-back
        # path computes instead of a raw SHA over placeholder bytes.
        self.security_descriptor_sha256 = canonical_security_descriptor_sha256(
            descriptor_bytes)
        self.accept_states = list(accept_states)
        self.read_chunks = list(read_chunks)
        self.file_entries = dict(file_entries or {})
        self.entries_by_handle = {}
        self.created = {}
        self.opened = []
        self.sddl = None
        self.written = bytearray()
        self.freed = []
        self.closed = []
        self.disconnected = []
        self.cancelled = []
        self.error = 0
        self.wait_result = 258
        # cancel_completes=False models a cancellation that has not landed inside
        # the confirm window: the kernel may still write into the caller objects.
        self.cancel_completes = True
        self.overlapped_result = 1
        # pending_io makes ReadFile/WriteFile return ERROR_IO_PENDING (997).
        self.pending_io = False
        # fileid_error makes the class-18 (FileIdInfo) read fail with that
        # kernel error; fileid_calls records (handle, class, size) per call so
        # the class-18 / 24-byte pins can be asserted, not assumed.
        self.fileid_error = 0
        self.fileid_calls = []
        # None models an unreadable ancestor; a mapping gives per-prefix
        # attributes, anything else is an ordinary directory.
        self.ancestor_attributes = {}
        self.client_pid = client_pid
        # Not named command_line: that is the production api's own method, and a
        # stand-in attribute must not shadow the call under test.
        self.own_command_line = BROKER_COMMAND_LINE
        self.tokens = dict(tokens or {})
        # TokenElevation is a class the identity read really does query.  A table
        # that does not name it models the LocalSystem service answer (elevated),
        # so each token test keeps testing the class it was written for; a test
        # that wants elevation unreadable names the class with None, and one that
        # wants a hostile answer names a "raw" blob.
        self.tokens.setdefault(20, {"value": 1})
        # Classes queried with a NULL buffer, i.e. a size probe; a fixed-size
        # class must never appear here.
        self.token_probes = []
        self.sid_names = {}
        self._owned = []
        self.acl_store = []
        self.scm_requests = []
        self._service_names = {}
        self._recorded = None
        self.lookup_sid_text = BROKER_SID
        self.service_status = service_status
        self.service_config_rows = dict(service_config_rows or {})
        self.process_image = process_image
        self.process_birth_filetime = process_birth_filetime
        # Set_acl() reseeds this; the descriptor readers must still work for a
        # stand-in that never had an ACL laid out.
        self.descriptor_sources = {self.descriptor_address}
        self._fn = {key: self._make(key) for _, key, _ in NATIVE_EXPORTS}
        configure_broker_native_signatures(self._fn)

    def _make(self, name):
        def stub(*args):
            if self._recorded is not None:
                self._recorded.append((name, args))
            handler = getattr(self, "call_" + name, None)
            return handler(*args) if handler is not None else 1
        return stub

    def last_error(self):
        return self.error

    def pipe_client_pid(self, handle):
        return self.client_pid

    def call_GetCommandLineW(self):
        # GetCommandLineW returns a pointer into the process image; the fake
        # must hand back a live wide buffer because production dereferences the
        # result with ctypes.wstring_at.
        self._command_line_buffer = ctypes.create_unicode_buffer(self.own_command_line)
        return ctypes.addressof(self._command_line_buffer)

    # --- CreateNamedPipeW / descriptor --------------------------------------
    def call_ConvertStringSecurityDescriptorToSecurityDescriptorW(self, sddl, revision,
                                                                  security, length):
        self.sddl = _wide_text(_deref(sddl))
        _deref(security).value = self.descriptor_address
        _deref(length).value = len(self.descriptor_bytes)
        return 1

    def call_CreateNamedPipeW(self, name, access, mode, instances, out_size, in_size, timeout,
                              attributes):
        self.created.update({"name": _wide_text(name),
                             "access": access, "mode": mode, "instances": instances,
                             "timeout": timeout,
                             "sd": _deref(attributes).lpSecurityDescriptor})
        return 1234

    def call_GetSecurityInfo(self, handle, object_type, mask, owner, group, dacl, sacl,
                             descriptor):
        # SE_OBJECT_TYPE (accctrl.h): a named pipe is a FILE object (1) and an
        # OpenServiceW handle is a SERVICE object (2).  The old (5, 6) pair were
        # SE_LMSHARE and SE_KERNEL_OBJECT, i.e. the wrong parsers for both.
        self.security_object_types = getattr(self, "security_object_types", [])
        self.security_object_types.append(int(object_type))
        assert object_type in (CtypesBrokerIdentityApi.SE_FILE_OBJECT,
                               CtypesBrokerIdentityApi.SE_SERVICE), object_type
        expected = CtypesBrokerIdentityApi.OWNER_GROUP_DACL_QUERY
        assert mask == expected, mask
        assert len((handle, object_type, mask, owner, group, dacl, sacl, descriptor)) == 8
        # nine arguments would mean the eight-parameter SDK signature was
        # mis-transcribed into this call site.
        assert owner is group is dacl is sacl is None
        _deref(descriptor).value = self.descriptor_address
        self.descriptor_sources.add(self.descriptor_address)
        return 0

    def call_GetSecurityDescriptorLength(self, descriptor):
        assert _addr(descriptor) == self.descriptor_address, descriptor
        return len(self.descriptor_bytes)

    def call_GetSecurityDescriptorControl(self, descriptor, control, sacl_present):
        # SE_SELF_RELATIVE | SE_DACL_PRESENT, or the same without self-relative
        # for the absolute form that MakeSelfRelativeSD is allowed to convert.
        assert _addr(descriptor) == self.descriptor_address, descriptor
        _deref(control).value = 0x8004 if self.self_relative else 0x0004
        _deref(sacl_present).value = 0
        return 1

    def call_MakeSelfRelativeSD(self, absolute, buffer, needed):
        # MakeSelfRelativeSD only accepts an absolute descriptor: if production
        # ever converts the self-relative block, that is the reported defect.
        assert not self.self_relative, "MakeSelfRelativeSD on a self-relative SD"
        _deref(needed).value = len(self.descriptor_bytes)
        if buffer:
            ctypes.memmove(buffer, self.descriptor_bytes, len(self.descriptor_bytes))
        return 1

    def call_LocalFree(self, pointer):
        value = getattr(pointer, "value", pointer)
        self.freed.append(int(value) if isinstance(value, int) else str(value or ""))
        return None

    # --- accept loop --------------------------------------------------------
    def call_CreateEventW(self, attributes, manual_reset, initial, name):
        return 55555

    def call_ConnectNamedPipe(self, handle, overlapped):
        state = self.accept_states.pop(0) if len(self.accept_states) > 1 else self.accept_states[0]
        if state == "CONNECTED":
            return 1
        if state == "PENDING":
            self.error = 997                      # ERROR_IO_PENDING
            self.wait_result = 258                # WAIT_TIMEOUT: poll window elapsed
            return 0
        self.error = 5
        return 0

    def call_WaitForSingleObject(self, handle, timeout_ms):
        return self.wait_result

    def call_CancelIoEx(self, handle, overlapped):
        self.cancelled.append(handle)
        if self.cancel_completes:
            # CancelIoEx is asynchronous: the completion event is only set once
            # the cancellation lands, and GetOverlappedResult then reports
            # ERROR_OPERATION_ABORTED (995).
            self.wait_result = 0
            self.error = 995
            self.overlapped_result = 0
        return 1

    def call_ReadFile(self, handle, buffer, size, read, overlapped):
        if self.pending_io:
            self.error = 997
            return 0
        if not self.read_chunks:
            self.error = 109                      # ERROR_BROKEN_PIPE: clean end of stream
            return 0
        chunk = self.read_chunks.pop(0)
        # ReadFile never delivers more than the caller asked for, so the rest of
        # a chunk stays in the stream for the next call.
        take = chunk[:size]
        if len(chunk) > size:
            self.read_chunks.insert(0, chunk[size:])
        ctypes.memmove(buffer, take, len(take))
        _deref(read).value = len(take)
        self.error = 0
        return 1

    def call_WriteFile(self, handle, buffer, size, written, overlapped):
        if self.pending_io:
            self.error = 997
            return 0
        self.written += bytes(buffer)[:size]
        _deref(written).value = size
        return 1

    def call_GetFileAttributesW(self, name):
        path = _wide_text(name)
        if self.ancestor_attributes is None:
            self.error = 3                     # ERROR_PATH_NOT_FOUND
            return INVALID_FILE_ATTRIBUTES
        return self.ancestor_attributes.get(path, FILE_ATTRIBUTE_DIRECTORY)

    def call_GetOverlappedResult(self, handle, overlapped, used, wait):
        return self.overlapped_result

    def call_DisconnectNamedPipe(self, handle):
        self.disconnected.append(handle)
        return 1

    def call_CloseHandle(self, handle):
        self.closed.append(handle)
        return 1

    # --- process token reads: TOKEN_USER / TOKEN_GROUPS / TOKEN_RESTRICTED_SIDS
    def _token_blob(self, spec):
        # COUNT_AND_SID_AND_ATTRIBUTES: DWORD count, pointer-aligned array of
        # {PSID Sid; DWORD Attributes}, then the SID bodies inside the same
        # buffer.  Absolute Sid values are patched in once the caller's buffer
        # address is known, exactly as the OS fills one buffer.
        entry_size = ctypes.sizeof(CtypesBrokerIdentityApi._SID_AND_ATTRIBUTES)
        align = ctypes.sizeof(ctypes.c_void_p)
        # TOKEN_USER is a bare SID_AND_ATTRIBUTES; TOKEN_GROUPS and
        # TOKEN_RESTRICTED_SIDS carry a DWORD count before the array.
        array_offset = (0 if spec.get("kind") == "sid_and_attributes"
                        else ((4 + align - 1) // align) * align)
        declared = spec.get("count_override", len(spec["entries"]))
        body_offset = spec.get("body_offset", array_offset + len(spec["entries"]) * entry_size)
        blob = bytearray(body_offset)
        if array_offset:
            blob[0:4] = declared.to_bytes(4, "little")
        pointers, bodies = [], []
        cursor = body_offset
        for index, entry in enumerate(spec["entries"]):
            text, attributes = entry[0], entry[1]
            raw = spec.get("sid_bytes", {}).get(text) or sid_bytes_from_text(text)
            if spec.get("subauth_claim") is not None:
                # Claim more sub-authorities than the body actually carries.
                raw = bytes([raw[0], spec["subauth_claim"]]) + raw[2:]
            field = array_offset + index * entry_size
            pointer = None if spec.get("null_pointer") else cursor
            pointers.append((field, pointer, spec.get("pointer_bias", 0), text))
            blob[field + 8:field + 12] = int(attributes).to_bytes(4, "little")
            blob += b"" * (cursor - len(blob))
            blob += raw
            cursor += len(raw)
        truncate = spec.get("truncate", 0)
        if truncate:
            blob = blob[:-truncate]
        return bytes(blob), pointers, bodies, cursor

    def call_GetTokenInformation(self, token, info_class, buffer, size, needed):
        self.token_requests = getattr(self, "token_requests", [])
        self.token_requests.append(int(info_class))
        self.token_lengths = getattr(self, "token_lengths", [])
        # The length arrives as a plain int or as the caller's own c_uint32,
        # depending on the call site; both describe the same request.
        length = int(getattr(size, "value", size))
        self.token_lengths.append(length)
        if not buffer:
            self.token_probes.append(int(info_class))
        spec = self.tokens.get(int(info_class))
        if spec is None:
            self.error = 87                        # class not readable
            _deref(needed).value = 0
            return 0
        if "raw" in spec or "value" in spec:
            # TOKEN_ELEVATION is one fixed DWORD: no count field, no SID array,
            # no pointer patching.  "raw" lets a test hand back a wrong extent or
            # an out-of-range BOOLEAN.
            raw = spec.get("raw")
            if raw is None:
                raw = (int(spec["value"]) & 0xFFFFFFFF).to_bytes(4, "little")
            blob, pointers = raw, []
        else:
            blob, pointers, _bodies, _cursor = self._token_blob(spec)
        if not buffer:                             # size probe
            self.error = spec.get("probe_error", 122)
            _deref(needed).value = spec.get("probe_size", len(blob))
            return 0
        # A caller may hand the output slot through byref() (the fixed-size
        # TOKEN_ELEVATION read does), which is a pointer argument rather than the
        # object itself; the write still lands in the caller's own storage.
        target = getattr(buffer, "_obj", buffer)
        base = ctypes.addressof(target)
        # A reported extent bigger than the caller's storage is only reported,
        # never written: the fake must not run past the buffer the caller pinned,
        # and production still sees the extent it must refuse.
        ctypes.memmove(base, blob, min(len(blob), length))
        for field, body, bias, text in pointers:
            if body is None:
                continue
            value = base + body + bias
            ctypes.memmove(ctypes.cast(base + field, ctypes.POINTER(ctypes.c_uint64)),
                           ctypes.byref(ctypes.c_uint64(value)), 8)
            self.sid_names[value] = text
        _deref(needed).value = len(blob)
        # "returned_size" models a ReturnLength that disagrees with the bytes
        # actually written.  The fake only ever writes min(len(blob), nSize), so
        # a bigger claim is a replaced answer, not a larger structure.
        _deref(needed).value = int(spec.get("returned_size", len(blob)))
        if spec.get("read_error"):
            self.error = spec["read_error"]
            return 0
        self.error = 0
        return 1

    def call_OpenProcess(self, access, inherit, pid):
        return 7000 + int(pid)

    def call_OpenProcessToken(self, handle, access, token):
        _deref(token).value = 8000
        return 1

    def call_GetProcessTimes(self, handle, creation, exit_time, kernel, user):
        for target in (creation, exit_time, kernel, user):
            block = _deref(target)
            block[0] = self.process_birth_filetime & 0xFFFFFFFF
            block[1] = (self.process_birth_filetime >> 32) & 0xFFFFFFFF
        return 1

    def call_QueryFullProcessImageNameW(self, handle, flags, buffer, length):
        for index, char in enumerate(self.process_image):
            buffer[index] = char
        buffer[len(self.process_image)] = chr(0)
        _deref(length).value = len(self.process_image)
        return 1

    # --- SCM object reads ---------------------------------------------------
    def call_LookupAccountNameW(self, server, account, sid, sid_size, domain,
                                domain_size, use):
        raw = sid_bytes_from_text(self.lookup_sid_text)
        ctypes.memmove(sid, raw, len(raw))
        self.sid_names[ctypes.addressof(sid)] = self.lookup_sid_text
        _deref(sid_size).value = len(raw)
        _deref(use).value = 4
        return 1

    def call_OpenSCManagerW(self, machine, database, access):
        self.scm_requests.append(("manager", int(access)))
        return 4000

    def call_OpenServiceW(self, manager, name, access):
        self.scm_requests.append(("service", _wide_text(name), int(access)))
        self._service_names[4001] = _wide_text(name)
        return 4001

    def call_CloseServiceHandle(self, handle):
        self.scm_requests.append(("close", int(handle or 0)))
        return 1

    def call_QueryServiceStatusEx(self, service, info_level, buffer, size, needed):
        self.scm_requests.append(("status", self._service_names[service],
                                  SERVICE_QUERY_STATUS, int(info_level)))
        data = self.service_status
        if int(size) < len(data):
            _deref(needed).value = len(data)
            self.error = 122
            return 0
        ctypes.memmove(buffer, data, len(data))
        _deref(needed).value = len(data)
        return 1

    def call_QueryServiceConfig2W(self, service, level, buffer, size, needed):
        self.scm_requests.append(("config2", self._service_names[service],
                                  SERVICE_QUERY_CONFIG, int(level)))
        value = self.service_config_rows.get("sid_type", SERVICE_SID_TYPE_UNRESTRICTED)
        raw = int(value).to_bytes(4, "little")
        ctypes.memmove(buffer, raw, len(raw))
        _deref(needed).value = len(raw)
        return 1

    def call_QueryServiceConfigW(self, service, buffer, size, needed):
        # Fill the real QUERY_SERVICE_CONFIGW layout with pointers to wide
        # buffers, so the struct field order and the lpBinaryPathName meaning
        # (full command line, not an image path) are exercised.
        if int(size) > 8192:
            self.error = 1783  # RPC_X_BAD_STUB_DATA
            return 0
        rows = self.service_config_rows
        def wide(text):
            block = ctypes.create_unicode_buffer(str(text))
            self._owned.append(block)
            return ctypes.addressof(block)
        layout = QUERY_SERVICE_CONFIGW()
        layout.dwServiceType = int(rows.get("service_type", 16))
        layout.dwStartType = int(rows.get("start_type", 2))
        layout.dwErrorControl = int(rows.get("error_control", 1))
        layout.lpBinaryPathName = wide(rows.get("command_line", BROKER_COMMAND_LINE))
        layout.lpLoadOrderGroup = wide(rows.get("load_order_group", ""))
        layout.dwTagId = int(rows.get("tag_id", 0))
        dependencies = rows.get("dependencies", "")
        dep_raw = (str(dependencies).rstrip("\0") + "\0\0").encode("utf-16-le")
        layout.lpDependencies = ctypes.addressof(buffer) + ctypes.sizeof(layout) if dependencies else None
        layout.lpServiceStartName = wide(rows.get("start_name", "LocalSystem"))
        layout.lpDisplayName = wide(rows.get("display_name", "ComsolMCP broker"))
        raw = bytes(layout)
        total = len(raw) + (len(dep_raw) if dependencies else 0)
        if int(size) < total:
            _deref(needed).value = total
            self.error = 122
            return 0
        ctypes.memmove(buffer, raw, len(raw))
        if dependencies:
            ctypes.memmove(ctypes.addressof(buffer) + len(raw), dep_raw, len(dep_raw))
        _deref(needed).value = total
        return 1

    # --- pinned durable file objects ---------------------------------------
    def call_CreateFileW(self, name, access, share, security, disposition, flags, template):
        path = _wide_text(_deref(name))
        self.opened.append({"path": path, "access": access, "share": share, "flags": flags,
                            "disposition": disposition})
        entry = self.file_entries.get(path)
        if entry is None:
            return ctypes.c_void_p(-1).value
        self.entries_by_handle[777] = entry
        return 777

    def call_GetFileInformationByHandle(self, handle, info):
        entry = self.entries_by_handle[handle]
        target = _deref(info)
        target.dwFileAttributes = entry["attributes"]
        target.dwVolumeSerialNumber = entry["volume"]
        target.nFileIndexHigh = (entry["file_id"] >> 32) & 0xFFFFFFFF
        target.nFileIndexLow = entry["file_id"] & 0xFFFFFFFF
        return 1

    def call_GetFileInformationByHandleEx(self, handle, info_class, buffer, size):
        """Class-18 (FileIdInfo) stand-in, encoded by the host bootstrap struct.

        The bytes handed back are exactly the 24-byte layout the host
        bootstrap's _FileIdInfo declares: ULONGLONG volume serial at offset 0,
        then the 16-byte little-endian file id at offset 8.  Production only
        reports the full numbers when its own struct and decode agree with
        that canonical encoding, so this stand-in cannot quietly train a
        truncated expectation.
        """
        self.fileid_calls.append((handle, int(info_class),
                                  int(getattr(size, "value", size))))
        if self.fileid_error:
            self.error = int(self.fileid_error)
            return 0
        entry = self.entries_by_handle[handle]
        file_id = int(entry["file_id"])
        if not 0 <= file_id < (1 << 128):
            raise ValueError("fixture file id exceeds the 128-bit FILE_ID_128")
        fid = host_bootstrap._FileIdInfo()
        fid.volume = int(entry["volume"]) & 0xFFFFFFFFFFFFFFFF
        fid.file_id = (ctypes.c_ubyte * 16).from_buffer_copy(file_id.to_bytes(16, "little"))
        ctypes.memmove(buffer, bytes(fid), ctypes.sizeof(fid))
        self.error = 0
        return 1

    def call_GetFinalPathNameByHandleW(self, handle, buffer, size, flags):
        entry = self.entries_by_handle[handle]
        # Windows wchar_t is UTF-16; a non-Windows ctypes build uses 4-byte
        # wchar, so the offline stand-in encodes at the platform width.
        width = ctypes.sizeof(ctypes.c_wchar) * 8
        raw = entry["final"].encode("utf-%d-le" % width) + b"\x00" * width
        ctypes.memmove(buffer, raw, len(raw))
        return len(entry["final"])

    # --- security_acl(): real ACE offsets over a synthetic ACL --------------
    def set_acl(self, owner, aces, *, group=None):
        """Lay out an ACL the way Windows does, then read it back for real.

        Each ACE block is [AceType][AceFlags][AceSize:2][AccessMask:4] followed
        by the in-line SID, so production security_acl() must take the mask at
        offset 4 and the SID at offset 8 to report the right numbers.
        """
        C = ctypes
        self.acl = {"owner": owner, "group": group or owner, "dacl_present": True,
                    "aces": [tuple(ace) for ace in aces]}
        self._owned = []
        self.sid_names = {}
        self.acl_store = []

        def register_sid(text):
            block = C.create_string_buffer(16)
            self.acl_store.append(block)
            address = C.addressof(block)
            self.sid_names[address] = text
            return address

        self.queried_descriptor = None
        self.descriptor_sources = {self.descriptor_address}
        self.owner_sid = register_sid(owner)
        self.group_sid = register_sid(self.acl["group"])
        header = C.create_string_buffer(8)
        self.acl_store.append(header)
        self.acl_address = C.addressof(header)
        self.ace_blocks = []
        for ace_type, mask, flags, trustee in self.acl["aces"]:
            block = C.create_string_buffer(12)
            self.acl_store.append(block)
            address = C.addressof(block)
            layout = (bytes([int(ace_type) & 0xFF, int(flags) & 0xFF, 8, 0])
                      + int(mask).to_bytes(4, "little") + b"\x00" * 4)
            C.memmove(block, layout, len(layout))
            # The SID starts at offset 8 of the ACE, so the trustee name is
            # keyed by that address and only the correct offset resolves it.
            self.sid_names[address + 8] = trustee
            self.ace_blocks.append(address)
        return self

    def call_GetFileSecurityW(self, path, mask, buffer, size, needed):
        assert mask == CtypesBrokerIdentityApi.OWNER_GROUP_DACL_QUERY, mask
        # "file_security_spec" drives the two answers independently: whether the
        # NULL-buffer probe succeeded and which error it reported, the size it
        # named, whether the fill call succeeded, and the length the fill claims.
        # A claimed length larger than the caller's allocation is only reported,
        # never written, so an oversized answer is a replaced reply rather than
        # the fake overrunning the caller's buffer.
        spec = getattr(self, "file_security_spec", None) or {}
        self.file_security_calls = getattr(self, "file_security_calls", [])
        self.file_security_calls.append((bool(buffer), int(getattr(size, "value", size))))
        full = len(self.descriptor_bytes)
        if not buffer:
            _deref(needed).value = int(spec.get("probe_size", full))
            if spec.get("probe_ok", True):
                self.error = 0
                return 1
            self.error = int(spec.get("probe_error", 122))
            return 0
        claimed = int(spec.get("fill_size", full))
        _deref(needed).value = claimed
        ctypes.memmove(buffer, self.descriptor_bytes, min(full, int(getattr(size, "value", size))))
        # Remember the buffer the caller allocated: every later descriptor
        # query must name that same object, not a re-fetched one.
        self.queried_descriptor = ctypes.cast(buffer, ctypes.c_void_p).value
        self.descriptor_sources.add(self.queried_descriptor)
        if spec.get("fill_ok", True):
            self.error = 0
            return 1
        self.error = int(spec.get("fill_error", 5))
        return 0

    def call_GetSecurityDescriptorOwner(self, descriptor, owner, defaulted):
        assert _addr(descriptor) in self.descriptor_sources, descriptor
        _deref(owner).value = self.owner_sid
        _deref(defaulted).value = 0
        return 1

    def call_GetSecurityDescriptorGroup(self, descriptor, group, defaulted):
        assert _addr(descriptor) in self.descriptor_sources, descriptor
        _deref(group).value = self.group_sid
        _deref(defaulted).value = 0
        return 1

    def call_GetSecurityDescriptorDacl(self, descriptor, present, dacl, defaulted):
        assert _addr(descriptor) in self.descriptor_sources, descriptor
        _deref(present).value = 1 if self.acl["dacl_present"] else 0
        _deref(dacl).value = self.acl_address if self.acl["dacl_present"] else None
        _deref(defaulted).value = 0
        return 1

    def call_GetAclInformation(self, dacl, info, size, class_index):
        expected = ctypes.sizeof(CtypesBrokerIdentityApi._ACL_SIZE_INFORMATION)
        assert class_index == 2 and size == expected, (class_index, size)
        assert _addr(dacl) == self.acl_address, dacl
        target = _deref(info)
        target.AceCount = len(self.ace_blocks)
        target.AclBytesInUse = 8 * len(self.ace_blocks)
        target.AclBytesFree = 0
        return 1

    def call_GetAce(self, dacl, index, entry):
        assert _addr(dacl) == self.acl_address, dacl
        _deref(entry).value = self.ace_blocks[int(index)]
        return 1

    def call_ConvertSidToStringSidW(self, sid, text):
        # The SID readers pass the integer pointer they validated; the SCM
        # account lookup passes the caller's own buffer, whose address is the
        # SID location.
        self.sid_conversions = getattr(self, "sid_conversions", [])
        self.sid_conversions.append(sid)
        if isinstance(sid, ctypes.Array):
            value = ctypes.addressof(sid)
        else:
            value = int(getattr(sid, "value", sid) or 0)
        name = self.sid_names.get(value)
        if name is None:
            self.error = 1338           # ERROR_INVALID_SID
            return 0
        _deref(text).value = name
        return 1


# WCHAR buffers hold str elements (c_wchar) or ints (c_uint16); decode both.
def _wide_text(units):
    out = []
    for unit in units:
        if isinstance(unit, str):
            # A c_wchar buffer yields one-character strings, and the NUL
            # terminator is the truthy string chr(0).
            if unit == "" or unit == chr(0):
                break
            out.append(unit)
        else:
            if not unit:
                break
            out.append(chr(unit))
    return "".join(out)


def _addr(item):
    """Integer address for anything the native wrappers pass as a pointer."""
    return int(getattr(item, "value", item) or 0)


def _deref(item):
    """Return the pointed-at ctypes object for a byref() argument."""
    return getattr(item, "_obj", item)


def _server_for(profile, backend, identity):
    return WindowsHostBrokerServer(
        profile, backend=backend, identity_api=identity,
        verified_self={"service_name": BROKER_NAME, "service_sid": BROKER_SID,
                       "pid": BROKER_PID, "process_start_epoch_ms": BROKER_BIRTH,
                       "process_start_filetime_hex": BROKER_BIRTH_HEX})


def _native_api(state_directory=None, store_path=None, **changes):
    entries = {}
    if state_directory is not None:
        entries[str(state_directory)] = {"attributes": 0x10, "volume": 7, "file_id": 71,
                                         "final": "FINAL:state-dir"}
        entries[str(Path(state_directory) / BrokerEffectClaimJournal.CLAIM_FILE)] = {
            "attributes": 0x20, "volume": 7, "file_id": 70, "final": "FINAL:claim"}
    if store_path is not None:
        entries[str(store_path)] = {"attributes": 0x20, "volume": 7, "file_id": 80,
                                    "final": "FINAL:store"}
    return _FakeNativeApi(file_entries=entries, **changes)


def test_pipe_surface_creates_the_first_local_only_overlapped_instance(tmp_path):
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    api = _native_api(accept_states=["PENDING"])
    stops = iter([False, True])
    WindowsBrokerPipeServer(_server_for(profile, FakeBackend(profile), identity), api,
                            profile.windows_isolation.broker.pipe_name,
                            api.security_descriptor_sha256).serve(stop_check=lambda: next(stops))
    assert api.created["name"] == profile.windows_isolation.broker.pipe_name
    assert api.created["access"] == PIPE_ACCESS_FLAGS
    assert api.created["mode"] == PIPE_PIPE_FLAGS
    assert api.created["mode"] & PIPE_REJECT_REMOTE_CLIENTS
    assert api.created["access"] & 0x00080000         # FILE_FLAG_FIRST_PIPE_INSTANCE is dwOpenMode
    assert not api.created["mode"] & 0x00080000       # dwPipeMode carries no open-mode bit
    assert not api.created["mode"] & 0x00000004       # never non-blocking
    assert api.created["access"] & 0x40000000         # FILE_FLAG_OVERLAPPED
    assert api.created["instances"] == 1
    assert api.sddl == broker_pipe_sddl(profile)
    assert api.created["sd"] == api.descriptor_address
    # Both converted descriptors (the creation DACL and the read-back) are
    # released; nothing leaks a locally allocated security descriptor.
    assert api.freed == [api.descriptor_address, api.descriptor_address]
    assert api.disconnected == [1234] and 55555 in api.closed
    assert api.cancelled == [1234]


def test_pipe_surface_refuses_a_descriptor_that_differs_from_the_pin(tmp_path):
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    api = _native_api()
    with pytest.raises(WindowsBrokerError) as caught:
        WindowsBrokerPipeServer(_server_for(profile, FakeBackend(profile), identity), api,
                                profile.windows_isolation.broker.pipe_name,
                                "3" * 64).serve(stop_check=lambda: True)
    assert caught.value.code == "HOST_BROKER_PIPE_DESCRIPTOR_MISMATCH"
    assert 1234 in api.closed


def test_pipe_accept_cancels_within_its_poll_window_so_an_scm_stop_is_honoured():
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    api = _native_api(accept_states=["PENDING"])
    stops = iter([False, False, True])
    WindowsBrokerPipeServer(_server_for(profile, FakeBackend(profile), identity), api,
                            profile.windows_isolation.broker.pipe_name,
                            api.security_descriptor_sha256).serve(stop_check=lambda: next(stops))
    assert api.cancelled == [1234, 1234]
    assert api.written == b""
    assert api.disconnected == [1234]


def _hello_frame(profile, nonce):
    # The wire claim has to be the image the identity API actually observes:
    # the pinned launcher, not the COMSOL server image from the base fixture.
    return encode_frame({"schema": WIRE_SCHEMA, "type": "HELLO", "client_nonce": nonce,
                         "client_pid": CLIENT_PID, "client_image": DAEMON_IMAGE,
                         "client_creation_epoch_ms": CLIENT_BIRTH,
                         "client_creation_filetime_hex": CLIENT_BIRTH_HEX})


def test_pipe_loop_authenticates_the_peer_from_the_pipe_object_before_any_ack():
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    backend = FakeBackend(profile)
    api = _native_api(accept_states=["CONNECTED"], client_pid=BROKER_PID + 77)
    api.read_chunks = []
    stops = iter([False, True])
    WindowsBrokerPipeServer(_server_for(profile, backend, identity), api,
                            profile.windows_isolation.broker.pipe_name,
                            api.security_descriptor_sha256).serve(stop_check=lambda: next(stops))
    # GetNamedPipeClientProcessId says a different process is on the pipe, so
    # no ACK is written even though the HELLO names the real ControlDaemon.
    assert api.written == b""
    assert backend.effects == []


def test_pipe_loop_writes_the_server_ack_for_an_authenticated_client():
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    backend = FakeBackend(profile)
    api = _native_api(accept_states=["CONNECTED"], client_pid=CLIENT_PID)
    hello = _hello_frame(profile, new_nonce())
    api.read_chunks = [hello[:4], hello[4:]]
    stops = iter([False, True])
    WindowsBrokerPipeServer(_server_for(profile, backend, identity), api,
                            profile.windows_isolation.broker.pipe_name,
                            api.security_descriptor_sha256).serve(stop_check=lambda: next(stops))
    responses = decode_frames(bytes(api.written))
    assert len(responses) == 1 and responses[0]["type"] == "ACK"
    assert responses[0]["pid"] == BROKER_PID
    assert responses[0]["service_sid"] == BROKER_SID
    assert len(responses[0]["server_nonce"]) == len(new_nonce())
    assert int(responses[0]["pid"]) == BROKER_PID
    # The connection handler disconnects and the accept loop closes the same
    # pinned instance; no other pipe object is touched.
    assert set(api.disconnected) == {1234} and api.disconnected

# ---------------------------------------------------------------------------
# Durable authority and claim ledger: object identity, never silently recreated
# ---------------------------------------------------------------------------

def test_pinned_file_sharing_excludes_delete_and_owner_group_mask_is_three():
    assert PINNED_FILE_SHARE == FILE_SHARE_READ | FILE_SHARE_WRITE
    assert not PINNED_FILE_SHARE & FILE_SHARE_DELETE
    assert CtypesBrokerIdentityApi.OWNER_GROUP_DACL_QUERY == 0x1 | 0x2 | 0x4
    assert OPEN_EXISTING == 3 and READ_ATTRIBUTES == 0x80


def test_pinned_handle_identity_comes_from_the_retained_handle(tmp_path):
    api = _native_api(store_path=Path("/state/operations.sqlite3"))
    handle, identity = api.open_pinned_handle("/state/operations.sqlite3")
    assert api.opened[-1]["share"] == PINNED_FILE_SHARE
    assert not api.opened[-1]["share"] & FILE_SHARE_DELETE
    assert api.opened[-1]["access"] == PINNED_PIN_ACCESS
    assert identity == (7, 80, 0x20, "FINAL:store")
    assert api.identity_from_handle(handle) == identity
    # A reparse point at the pinned path is refused, never followed.
    api.entries_by_handle[778] = dict(api.file_entries["/state/operations.sqlite3"],
                                      attributes=0x20 | FILE_ATTRIBUTE_REPARSE_POINT)
    with pytest.raises(LookupError):
        api.identity_from_handle(778)
    api.close_pinned_handle(handle)
    assert api.closed[-1] == handle


# ---------------------------------------------------------------------------
# FILE_ID_INFO (class 18) object numbers: full-width identity, never truncated
# ---------------------------------------------------------------------------

# A volume serial wider than the legacy 32-bit serial field and a file id
# wider than the legacy 32+32 index pair.  NTFS assigns 128-bit file ids, so
# the truncated pair can name distinct objects identically (Bug 12); only the
# class-18 read carries either number at full width.
FILEID_VOLUME_64 = 0x48205f48205f3c5e
FILEID_ID_128 = (0xf00dcafebeef1234 << 64) | 0x0badf00d13579bdf


def _fileid_api(volume=FILEID_VOLUME_64, file_id=FILEID_ID_128,
                attributes=0x20, final="FINAL:fileid"):
    api = _native_api()
    api.entries_by_handle[777] = {"attributes": attributes, "volume": volume,
                                  "file_id": file_id, "final": final}
    return api


def test_identity_carries_the_full_64_bit_volume_and_128_bit_file_id():
    api = _fileid_api()
    identity = api.identity_from_handle(777)
    # The legacy stand-in above answers this same handle with the 32-bit-
    # masked serial and the truncated index pair, so seeing the full numbers
    # here proves they came from the FILE_ID_INFO read, not the legacy one.
    assert identity[0] == FILEID_VOLUME_64 and identity[0] > 0xFFFFFFFF
    assert identity[1] == FILEID_ID_128 and (identity[1] >> 64) != 0
    assert identity[1].bit_length() == 128
    assert identity[2:] == (0x20, "FINAL:fileid")
    assert api.fileid_calls == [(777, 18, 24)]


def test_file_id_info_call_pins_class_18_and_the_24_byte_struct():
    assert ctypes.sizeof(broker_module.FILE_ID_INFO) == 24
    assert getattr(broker_module.FILE_ID_INFO, "VolumeSerialNumber").offset == 0
    assert getattr(broker_module.FILE_ID_INFO, "FileId").offset == 8
    assert ctypes.sizeof(host_bootstrap._FileIdInfo) == 24
    assert getattr(host_bootstrap._FileIdInfo, "volume").offset == 0
    assert getattr(host_bootstrap._FileIdInfo, "file_id").offset == 8
    api = _fileid_api()
    fn_ex = api._fn["GetFileInformationByHandleEx"]
    assert fn_ex.argtypes == [ctypes.c_void_p, ctypes.c_int32,
                              ctypes.c_void_p, ctypes.c_uint32]
    assert fn_ex.restype is ctypes.c_int32
    api.identity_from_handle(777)
    handle, info_class, size = api.fileid_calls[-1]
    assert handle == 777
    assert info_class == CtypesBrokerIdentityApi.FILE_INFO_FILE_ID_INFO == 18
    assert size == ctypes.sizeof(host_bootstrap._FileIdInfo) == 24


def test_file_id_numbers_match_the_host_bootstrap_little_endian_encoding():
    # The canonical encoder: whatever the host bootstrap's _FileIdInfo says
    # these bytes mean is exactly what the broker identity must decode to.
    fid = host_bootstrap._FileIdInfo()
    fid.volume = FILEID_VOLUME_64
    fid.file_id = (ctypes.c_ubyte * 16).from_buffer_copy(
        FILEID_ID_128.to_bytes(16, "little"))
    expected = (int(fid.volume), int.from_bytes(bytes(fid.file_id), "little"))
    assert expected == (FILEID_VOLUME_64, FILEID_ID_128)
    api = _fileid_api()
    assert api.identity_from_handle(777) == (expected[0], expected[1], 0x20,
                                             "FINAL:fileid")


def test_failed_file_id_info_read_raises_lookup_error_carrying_last_error():
    # The legacy numbers behind this handle name a different object (7, 80).
    # An identity built from them would be a silent collision risk, so a
    # failed class-18 read must raise with the kernel error instead of
    # returning a truncated fallback.
    api = _fileid_api(volume=7, file_id=80)
    api.fileid_error = 5
    with pytest.raises(LookupError) as caught:
        api.identity_from_handle(777)
    assert api.fileid_calls == [(777, 18, 24)]
    assert str(caught.value) == "GetFileInformationByHandleEx(FileIdInfo) failed: 5"


def test_unsupported_file_id_info_class_refuses_instead_of_truncating():
    # ERROR_NOT_SUPPORTED (50) is exactly the code that tempts a legacy
    # fallback; the host bootstrap's FileIdInfo gate refuses it outright
    # ("no legacy identity fallback"), and the broker must do the same.
    api = _fileid_api(volume=7, file_id=80)
    api.fileid_error = 50
    with pytest.raises(LookupError) as caught:
        api.identity_from_handle(777)
    assert re.search(r"\b50\b", str(caught.value))


def test_reparse_attribute_is_refused_before_any_file_id_is_adopted():
    api = _fileid_api(attributes=0x20 | FILE_ATTRIBUTE_REPARSE_POINT)
    with pytest.raises(LookupError) as caught:
        api.identity_from_handle(777)
    assert "reparse" in str(caught.value)
    # Full-width object numbers do not make a reparse point acceptable: the
    # refusal lands before the class-18 read is even attempted.
    assert api.fileid_calls == []


def test_call_table_without_the_ex_export_uses_the_legacy_identity_numbers():
    # The legacy identity pair survives ONLY for a synthetic offline call
    # table that never carried the export: production _native_table() binds
    # every NATIVE_EXPORTS entry and configure_broker_native_signatures
    # refuses a table that lacks it.  This pins that documented boundary so
    # the offline convenience cannot become a real runtime fallback.
    api = _fileid_api(volume=7, file_id=80)
    del api._fn["GetFileInformationByHandleEx"]
    assert api.identity_from_handle(777) == (7, 80, 0x20, "FINAL:fileid")
    assert api.fileid_calls == []


def _msfsa_share_conflict(new_access, new_share, existing_access, existing_share):
    """[MS-FSA] 2.1.5.1.2.2 as written. Software model only, never OS evidence.

    The whole check is entered only when the NEW open requests a share-checked
    class, and each existing open is considered only when its GRANTED access
    contains one of those same classes.  After that the three class tests run in
    both directions.  A metadata-only open fails the first test, so it neither
    conflicts with anything nor ever blocks anything.
    """
    read_class = FILE_READ_DATA | FILE_EXECUTE
    write_class = 0x00000002 | 0x00000004          # FILE_WRITE_DATA|FILE_APPEND_DATA
    delete_class = 0x00010000                      # DELETE
    checked = read_class | write_class | delete_class
    if not (new_access & checked) or not (existing_access & checked):
        return False
    for requested, shared in ((read_class, FILE_SHARE_READ),
                              (write_class, FILE_SHARE_WRITE),
                              (delete_class, FILE_SHARE_DELETE)):
        if new_access & requested and not existing_share & shared:
            return True
        if existing_access & requested and not new_share & shared:
            return True
    return False


# SYNCHRONIZE | DELETE | READ_ATTRIBUTES | WRITE_ATTRIBUTES | write data: what a
# caller that intends to rename or unlink must ask for.
RENAME_OPEN = 0x00100080 | 0x00010000 | 0x00000002


def test_a_pinned_handle_requests_an_access_the_sharing_rule_considers(tmp_path):
    """The anti-replace pin must be visible to the sharing algorithm."""
    api = _native_api(store_path=Path("/state/operations.sqlite3"))
    handle, _identity = api.open_pinned_handle("/state/operations.sqlite3")
    request = api.opened[-1]
    assert request["access"] == PINNED_PIN_ACCESS, request
    assert request["access"] & SHARE_CHECKED_ACCESS, hex(request["access"])
    assert request["share"] == PINNED_FILE_SHARE
    assert not request["share"] & FILE_SHARE_DELETE
    assert PINNED_PIN_ACCESS == 0x81 and METADATA_BRIDGE_ACCESS == 0x88
    # A rename/unlink open always asks for DELETE, and while this pin is held the
    # rule refuses it: that is the property the pin exists for.
    assert _msfsa_share_conflict(RENAME_OPEN, 0x7, request["access"], request["share"])
    # With the attribute-only access this call used to request, the same later
    # delete/rename open is not refused at all: the old handle looked like a pin
    # and carried no namespace guarantee in either direction.
    assert not _msfsa_share_conflict(RENAME_OPEN, 0x7, READ_ATTRIBUTES, PINNED_FILE_SHARE)
    # Nor could the old form be refused by an earlier DELETE-granted open, so a
    # broker taking it beside a foreign DELETE handle would have noticed nothing.
    assert not _msfsa_share_conflict(READ_ATTRIBUTES, PINNED_FILE_SHARE, RENAME_OPEN, 0x7)
    api.close_pinned_handle(handle)


def test_the_pin_refuses_to_beside_a_live_delete_granted_open():
    """A share-checked pin cannot coexist with a DELETE-granted unshared open.

    This is what the install-time ledger handoff has to sequence around, and it
    is why FILE_SHARE_DELETE must not simply be added to the pin: with the delete
    bit in the pin's share mask, the later rename/unlink open is admitted again
    and the pin stops protecting the name.
    """
    create_access = 0xC00F0000 | FILE_READ_DATA | 0x00000002   # includes DELETE
    assert create_access & 0x00010000
    assert _msfsa_share_conflict(PINNED_PIN_ACCESS, PINNED_FILE_SHARE, create_access, 0x7)
    relaxed = PINNED_FILE_SHARE | FILE_SHARE_DELETE
    assert not _msfsa_share_conflict(PINNED_PIN_ACCESS, relaxed, create_access, 0x7)
    assert not _msfsa_share_conflict(RENAME_OPEN, 0x7, PINNED_PIN_ACCESS, relaxed)
    # The share-exempt bridge is admissible beside that create handle and does not
    # block the later pin, but it blocks nothing itself: the pin is still needed.
    bridge_share = FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
    assert not _msfsa_share_conflict(METADATA_BRIDGE_ACCESS, bridge_share, create_access, 0x7)
    assert not _msfsa_share_conflict(PINNED_PIN_ACCESS, PINNED_FILE_SHARE,
                                     METADATA_BRIDGE_ACCESS, bridge_share)
    assert not _msfsa_share_conflict(RENAME_OPEN, 0x7, METADATA_BRIDGE_ACCESS, bridge_share)
    assert _msfsa_share_conflict(RENAME_OPEN, 0x7, PINNED_PIN_ACCESS, PINNED_FILE_SHARE)
    # SQLite's Windows VFS open (source model: generic read+write at share
    # READ|WRITE) is a data open, so it is refused beside that same retained
    # DELETE-granted handle and admitted beside the broker pin.  The exact VFS of
    # the target Windows wheel is unmeasured: native stays NOT_RUN.
    sqlite_open = 0x80000000 | 0x40000000 | FILE_READ_DATA | 0x00000002
    assert _msfsa_share_conflict(sqlite_open, PINNED_FILE_SHARE, create_access, 0x7)
    assert not _msfsa_share_conflict(sqlite_open, PINNED_FILE_SHARE,
                                     PINNED_PIN_ACCESS, PINNED_FILE_SHARE)


def test_the_bridge_and_the_pin_must_name_the_same_object(tmp_path):
    """A path re-pointed in the handoff gap is a refusal, not an adoption."""
    api = _native_api(store_path=Path("/state/operations.sqlite3"))
    bridge_handle, _bridge = api.open_metadata_bridge_handle("/state/operations.sqlite3")
    assert api.opened[-1]["access"] == METADATA_BRIDGE_ACCESS
    assert api.opened[-1]["share"] == (FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE)
    pin_handle, pin_identity = api.open_pinned_handle("/state/operations.sqlite3")
    assert api.verify_bridge_continuity(bridge_handle, pin_handle) == pin_identity
    # A different object behind the same text: both sides are read from handles,
    # so the difference shows even though the path string never changed.
    moved = dict(api.entries_by_handle[pin_handle])
    moved["file_id"] = int(moved["file_id"]) + 1
    api.entries_by_handle[911] = moved
    with pytest.raises(LookupError):
        api.verify_bridge_continuity(911, pin_handle)
    api.close_pinned_handle(bridge_handle)
    api.close_pinned_handle(pin_handle)




def test_store_authority_refuses_a_path_re_pointed_at_another_file(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        identity = pair["identity"]
        # The swap-then-swap-back race: the path is checked around every use, so
        # an attacker who restores the original name afterwards must still find
        # the authority permanently fenced rather than re-trusting the path.
        identity.values["identity_override"] = {"operations.sqlite3": (9, 999, 0x20, "OTHER")}
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_AUTHORITY_IDENTITY_MISMATCH"
        assert pair["backend"].effects == []
        identity.values["identity_override"] = {}
        with pytest.raises(WindowsBrokerError) as again:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert again.value.code == "HOST_BROKER_AUTHORITY_IDENTITY_MISMATCH"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_store_authority_refuses_when_the_retained_handle_denies_another_object(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        pair["identity"].values["handle_override"] = {
            "operations.sqlite3": (7, 999, 0x20, "FINAL:store")}
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_AUTHORITY_IDENTITY_MISMATCH"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def _journal_for(profile, identity, state, *, writers=None, **changes):
    allowed, forbidden = writers if writers is not None else LEDGER_WRITERS
    return BrokerEffectClaimJournal(state_directory=str(state),
                                    state_directory_security_descriptor_sha256=STATE_PIN,
                                    identity_api=identity, profile_sha256=profile.sha256,
                                    allowed_writer_sids=allowed,
                                    forbidden_writer_sids=forbidden, **changes)


def test_claim_ledger_is_never_created_by_the_broker(tmp_path):
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    state = tmp_path / "broker-state"
    state.mkdir(mode=0o700)
    with pytest.raises(WindowsBrokerError) as caught:
        _journal_for(profile, identity, state)
    assert caught.value.code == "HOST_BROKER_JOURNAL_UNPROVISIONED"
    assert not (state / BrokerEffectClaimJournal.CLAIM_FILE).exists()
    assert not (state / BrokerEffectClaimJournal.PROVISION_FILE).exists()
    # A half-written state (ledger without its binding) is recovery-required.
    (state / BrokerEffectClaimJournal.CLAIM_FILE).write_bytes(b"")
    with pytest.raises(WindowsBrokerError) as caught:
        _journal_for(profile, identity, state)
    assert caught.value.code == "HOST_BROKER_JOURNAL_LEDGER_LOST"


def test_provision_binds_the_ledger_object_and_refuses_a_second_provision(tmp_path):
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    state = tmp_path / "broker-state"
    state.mkdir(mode=0o700)
    journal = _journal_for(profile, identity, state, provision_generation=1)
    marker = json.loads((state / BrokerEffectClaimJournal.PROVISION_FILE).read_text())
    stat = os.stat(state / BrokerEffectClaimJournal.CLAIM_FILE)
    assert marker["volume_serial"] == stat.st_dev and marker["file_id"] == stat.st_ino
    assert marker["profile_sha256"] == profile.sha256 and marker["provision_generation"] == 1
    key = journal.claim_key("adm-1", "wfp.create_filter", 0, "c" * 64)
    assert journal.claim(key, admission_id="adm-1", op="wfp.create_filter", step_index=0)
    journal.close()
    with pytest.raises(WindowsBrokerError) as caught:
        _journal_for(profile, identity, state, provision_generation=2)
    assert caught.value.code == "HOST_BROKER_JOURNAL_ALREADY_PROVISIONED"
    reopened = _journal_for(profile, identity, state)
    assert not reopened.claim(key, admission_id="adm-1", op="wfp.create_filter", step_index=0)
    assert reopened.state_of(key) == "CLAIMED"
    reopened.close()


def test_claim_ledger_bound_to_another_profile_is_refused(tmp_path):
    profile = _profile_with_broker()
    other = _profile_with_broker(command_line_sha256="9" * 64)
    assert other.sha256 != profile.sha256
    identity = FakeAclIdentity(profile)
    state = tmp_path / "broker-state"
    state.mkdir(mode=0o700)
    _journal_for(profile, identity, state, provision_generation=1).close()
    with pytest.raises(WindowsBrokerError) as caught:
        _journal_for(other, FakeAclIdentity(other), state)
    assert caught.value.code == "HOST_BROKER_JOURNAL_LEDGER_LOST"


def test_claim_ledger_that_is_not_the_provisioned_object_is_refused(tmp_path):
    import sqlite3
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    state = tmp_path / "broker-state"
    state.mkdir(mode=0o700)
    _journal_for(profile, identity, state, provision_generation=1).close()
    claim = state / BrokerEffectClaimJournal.CLAIM_FILE
    # A deleted ledger: the binding survives, so this is recovery-required and
    # never a fresh empty claim table.
    claim.unlink()
    with pytest.raises(WindowsBrokerError) as caught:
        _journal_for(profile, identity, state)
    assert caught.value.code == "HOST_BROKER_JOURNAL_LEDGER_LOST"
    sqlite3.connect(str(claim)).close()
    with pytest.raises(WindowsBrokerError) as recreated:
        _journal_for(profile, identity, state)
    assert recreated.value.code == "HOST_BROKER_JOURNAL_LEDGER_LOST"
    claim.unlink()
    (state / BrokerEffectClaimJournal.PROVISION_FILE).unlink()
    with pytest.raises(WindowsBrokerError) as foreign:
        _journal_for(profile, identity, state)
    assert foreign.value.code == "HOST_BROKER_JOURNAL_UNPROVISIONED"


def test_claim_ledger_replaced_mid_session_blocks_the_next_effect(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        pair["identity"].values["identity_override"] = {
            BrokerEffectClaimJournal.CLAIM_FILE: (9, 999, 0x20, "OTHER")}
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_JOURNAL_LEDGER_LOST"
        assert pair["backend"].effects == []
        pair["identity"].values["identity_override"] = {}
        with pytest.raises(WindowsBrokerError) as again:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert again.value.code == "HOST_BROKER_JOURNAL_LEDGER_LOST"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_claim_ledger_binding_deleted_mid_session_fences_the_journal(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        (pair["state_directory"] / BrokerEffectClaimJournal.PROVISION_FILE).unlink()
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_JOURNAL_UNAVAILABLE"
        assert pair["backend"].effects == []
    finally:
        _close(pair)

# ---------------------------------------------------------------------------
# Broker self-identity, pinned SCM argv, native ABI table
# ---------------------------------------------------------------------------

def _self_identity_case(profile, **identity_changes):
    identity = FakeAclIdentity(profile, **identity_changes)
    broker = profile.windows_isolation.broker
    return identity, verify_broker_self_identity(
        api=identity, identity=broker, measured=identity.process_identity(BROKER_PID),
        config_path=broker.config_path, daemon_sid=SERVICE_SID)


def test_self_identity_requires_the_pinned_service_sid_in_token_groups():
    _self_identity_case(_profile_with_broker())


def test_self_identity_refuses_a_token_that_lacks_the_pinned_service_sid():
    # Another LocalSystem service: TokenUser matches, the per-service SID does
    # not appear among TOKEN_GROUPS.
    with pytest.raises(WindowsBrokerError) as caught:
        _self_identity_case(_profile_with_broker(), broker_groups=["S-1-5-6"])
    assert caught.value.code == "HOST_BROKER_SELF_SID_GROUP_MISSING"


def test_self_identity_refuses_another_services_sid_in_the_token_groups():
    # A different LocalSystem service: the token does carry a service SID, just
    # not the pinned broker one.
    with pytest.raises(WindowsBrokerError) as caught:
        _self_identity_case(_profile_with_broker(), broker_groups=[SERVICE_SID])
    assert caught.value.code == "HOST_BROKER_SELF_SID_GROUP_MISSING"

def test_self_identity_refuses_disabled_or_deny_only_pinned_sid_group():
    with pytest.raises(WindowsBrokerError) as caught:
        _self_identity_case(_profile_with_broker(), broker_groups_disabled=[BROKER_SID])
    assert caught.value.code == "HOST_BROKER_SELF_SID_GROUP_NOT_ENABLED"


def test_self_identity_refuses_group_membership_without_attribute_proof():
    with pytest.raises(WindowsBrokerError) as caught:
        _self_identity_case(_profile_with_broker(), broker_group_attrs=False)
    assert caught.value.code == "HOST_BROKER_SELF_SID_GROUP_ATTRS_UNREADABLE"


def test_self_identity_positive_case_carries_the_enabled_group_channel():
    # The pass case must be a real enabled-group measurement, not a fixture that
    # silently lacks the attribute fields the verifier now requires.
    identity, _result = _self_identity_case(_profile_with_broker())
    measured = identity.process_identity(BROKER_PID)
    assert measured["token_group_attributes_read"] is True
    assert BROKER_SID in measured["token_enabled_group_sids"]
    assert set(measured["token_enabled_group_sids"]).issubset(measured["token_group_sids"])


def test_self_identity_never_accepts_the_service_sid_as_token_user():
    with pytest.raises(WindowsBrokerError) as caught:
        _self_identity_case(_profile_with_broker(), broker_token_user=SERVICE_SID)
    assert caught.value.code == "HOST_BROKER_SELF_TOKEN_USER_MISMATCH"


def test_self_identity_refuses_a_pinned_service_sid_that_is_localSystem():
    broker = SimpleNamespace(service_sid=LOCAL_SYSTEM_SID)
    profile = _profile_with_broker()
    with pytest.raises(WindowsBrokerError) as caught:
        verify_broker_self_identity(api=FakeAclIdentity(profile), identity=broker,
                                    measured=FakeAclIdentity(profile).process_identity(BROKER_PID),
                                    config_path=profile.windows_isolation.broker.config_path,
                                    daemon_sid=SERVICE_SID)
    assert caught.value.code == "HOST_BROKER_SELF_SCM_MISMATCH"


def test_self_identity_refuses_a_sid_type_that_is_not_unrestricted():
    with pytest.raises(WindowsBrokerError) as caught:
        _self_identity_case(_profile_with_broker(), broker_sid_type=SERVICE_SID_TYPE_RESTRICTED)
    assert caught.value.code == "HOST_BROKER_SELF_SCM_MISMATCH"


def test_self_identity_refuses_a_foreign_image_or_config_descriptor():
    with pytest.raises(WindowsBrokerError) as other:
        _self_identity_case(_profile_with_broker(), image_sha="e" * 64)
    assert other.value.code == "HOST_BROKER_SELF_BINARY_HASH_MISMATCH"
    with pytest.raises(WindowsBrokerError) as caught:
        _self_identity_case(_profile_with_broker(), config_descriptor="e" * 64)
    assert caught.value.code == "HOST_BROKER_SELF_CONFIG_DESCRIPTOR_MISMATCH"


def test_broker_service_command_line_shape_is_pinned():
    from comsol_mcp import _windows_host_bootstrap as host
    from comsol_mcp import _windows_service_admission as receiver
    broker = _profile_with_broker().windows_isolation.broker
    validate_broker_service_command_line(BROKER_COMMAND_LINE, config_path=broker.config_path,
                                         binary_path=broker.binary_path)
    assert split_service_command_line(BROKER_COMMAND_LINE) == [
        BROKER_IMAGE, "-B", "-I", "-m", BROKER_MODULE_ARGUMENT,
        r"C:\COMSOL\broker\broker.json", receiver.BARRIER_FLAG]
    # One constant names the switch on every side: the bootstrap argv, the
    # pinned binPath digest, this shape check and the in-process receiver.
    # A module drift here would silently fork the barrier protocol.
    assert host.ADMISSION_BARRIER_FLAG == receiver.BARRIER_FLAG
    base = ('"' + BROKER_IMAGE + '" -B -I -m comsol_mcp._windows_t037_privileged_broker '
            '"C:\\COMSOL\\broker\\broker.json"')
    for broken in (base,  # no switch: this start has no admitted birth path
                   base + ' --windows-scm-admission',  # not the pinned switch
                   base + ' --windows-scm-admission-barrier-x',  # suffix drift
                   base + ' --windows-scm-admission-barrier --windows-scm-admission-barrier',
                   base + ' --windows-scm-admission-barrier --extra',  # no arbitrary extra args
                   '"' + BROKER_IMAGE + '" -B -m comsol_mcp._windows_t037_privileged_broker '
                   '"C:\\COMSOL\\broker\\broker.json" --windows-scm-admission-barrier',
                   '"' + BROKER_IMAGE + '" -m comsol_mcp._windows_t037_privileged_broker '
                   '"C:\\COMSOL\\broker\\broker.json" --windows-scm-admission-barrier',
                   '"' + BROKER_IMAGE + '" -B -I -m other_module '
                   '"C:\\COMSOL\\broker\\x.json" --windows-scm-admission-barrier',
                   BROKER_IMAGE + ' -B -I -m comsol_mcp._windows_t037_privileged_broker '
                   '"C:\\COMSOL\\other\\broker.json" --windows-scm-admission-barrier',
                   # the switch is the LAST token of the pinned shape; moving it
                   # puts an unvalidated token where the config path lives
                   '"' + BROKER_IMAGE + '" -B -I -m comsol_mcp._windows_t037_privileged_broker '
                   '--windows-scm-admission-barrier '
                   '"C:\\COMSOL\\broker\\broker.json"'):
        with pytest.raises(WindowsBrokerError) as caught:
            validate_broker_service_command_line(broken, config_path=broker.config_path,
                                                 binary_path=broker.binary_path)
        assert caught.value.code == "HOST_BROKER_SELF_COMMAND_LINE_MISMATCH"



def test_client_refuses_a_broker_peer_whose_token_groups_lack_the_pinned_sid():
    profile = _profile_with_broker()
    identity = FakeIdentityApi(profile, broker_groups=["S-1-5-6"])
    backend = FakeBackend(profile)
    server = _server_for(profile, backend, identity)
    client = WindowsHostBrokerClient(
        profile, identity_api=identity,
        transport_factory=lambda: SoftwareBrokerTransport(server, BROKER_PID, CLIENT_PID))
    with pytest.raises(WindowsBrokerError) as caught:
        client.open()
    assert caught.value.code == "HOST_BROKER_SERVER_SID_GROUP_MISSING"
    assert backend.effects == []

def test_client_refuses_a_broker_peer_with_a_disabled_or_deny_only_sid_group():
    profile = _profile_with_broker()
    identity = FakeIdentityApi(profile, broker_groups_disabled=[BROKER_SID])
    backend = FakeBackend(profile)
    server = _server_for(profile, backend, identity)
    client = WindowsHostBrokerClient(
        profile, identity_api=identity,
        transport_factory=lambda: SoftwareBrokerTransport(server, BROKER_PID, CLIENT_PID))
    with pytest.raises(WindowsBrokerError) as caught:
        client.open()
    assert caught.value.code == "HOST_BROKER_SERVER_SID_GROUP_NOT_ENABLED"
    assert backend.effects == []


def test_client_refuses_a_broker_peer_whose_group_read_lacks_attributes():
    profile = _profile_with_broker()
    identity = FakeIdentityApi(profile, broker_group_attrs=False)
    backend = FakeBackend(profile)
    server = _server_for(profile, backend, identity)
    client = WindowsHostBrokerClient(
        profile, identity_api=identity,
        transport_factory=lambda: SoftwareBrokerTransport(server, BROKER_PID, CLIENT_PID))
    with pytest.raises(WindowsBrokerError) as caught:
        client.open()
    assert caught.value.code == "HOST_BROKER_SERVER_SID_GROUP_ATTRS_UNREADABLE"
    assert backend.effects == []


def test_native_prototypes_are_declared_for_every_bound_export():
    class Stub:
        argtypes = None
        restype = None

    table = {key: Stub() for _, key, _ in NATIVE_EXPORTS}
    configure_broker_native_signatures(table)
    assert sorted(table) == sorted(NATIVE_SIGNATURE_NAMES)
    handle_type = table["ReadFile"].argtypes[0]
    assert handle_type is ctypes.c_void_p
    for name in ("ReadFile", "WriteFile", "ConnectNamedPipe",
                 "GetNamedPipeClientProcessId", "GetNamedPipeServerProcessId", "GetSecurityInfo",
                 "WaitForSingleObject", "GetOverlappedResult", "CancelIoEx",
                 "GetFileInformationByHandle", "GetFinalPathNameByHandleW", "CloseHandle",
                 "DuplicateHandle", "CreateEventW"):
        assert table[name].argtypes is not None and table[name].restype is not None, name
        assert table[name].argtypes[0] is handle_type, name
    assert len(table["GetSecurityInfo"].argtypes) == 8
    assert table["ReadFile"].argtypes[4] is ctypes.c_void_p      # lpOverlapped, not a DWORD
    assert table["GetFileInformationByHandle"].argtypes[0] is ctypes.c_void_p


def test_native_table_refuses_a_missing_export():
    table = {key: object() for _, key, _ in NATIVE_EXPORTS}
    table.pop("GetNamedPipeClientProcessId")
    with pytest.raises(WindowsBrokerError) as caught:
        configure_broker_native_signatures(table)
    assert caught.value.code == "HOST_BROKER_NATIVE_EXPORTS_UNBOUND"


def test_named_pipe_client_pid_export_is_the_real_kernel32_name():
    source = (Path(__file__).resolve().parents[1]
              / "comsol_mcp" / "_windows_t037_privileged_broker.py").read_text(encoding="utf-8")
    exports = {export for _, _, export in NATIVE_EXPORTS}
    assert "GetNamedPipeClientProcessId" in exports
    assert "GetPipeClientProcessId" not in exports
    assert '"Get" + "PipeClientProcessId":' not in source
    assert "GetPipe" + "ClientProcessId" not in source
    assert 'ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle' not in source


def test_claim_journal_restart_keeps_distinct_steps_distinct(tmp_path):
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    state = tmp_path / "broker-state"
    state.mkdir(mode=0o700)
    first = _journal_for(profile, identity, state, provision_generation=1)
    key_zero = first.claim_key("adm-1", "wfp.create_filter", 0, "c" * 64)
    key_one = first.claim_key("adm-1", "wfp.create_filter", 1, "d" * 64)
    assert first.claim(key_zero, admission_id="adm-1", op="wfp.create_filter", step_index=0)
    # Several legitimate filters under one admission stay separately claimable.
    assert first.claim(key_one, admission_id="adm-1", op="wfp.create_filter", step_index=1)
    assert not first.claim(key_zero, admission_id="adm-1", op="wfp.create_filter", step_index=0)
    first.finish(key_zero, "UNKNOWN")
    first.close()
    restarted = _journal_for(profile, identity, state)
    assert not restarted.claim(key_zero, admission_id="adm-1", op="wfp.create_filter",
                               step_index=0)
    assert restarted.state_of(key_zero) == "UNKNOWN"
    assert restarted.state_of(key_one) == "CLAIMED"
    restarted.close()


def test_claim_journal_refuses_an_unpinned_state_directory(tmp_path):
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    with pytest.raises(WindowsBrokerError) as caught:
        _journal_for(profile, identity, tmp_path / "never-created")
    assert caught.value.code == "HOST_BROKER_JOURNAL_UNAVAILABLE"
    assert not (tmp_path / "never-created").exists()
    state = tmp_path / "broker-state"
    state.mkdir(mode=0o700)
    with pytest.raises(WindowsBrokerError) as caught:
        BrokerEffectClaimJournal(state_directory=str(state),
                                 state_directory_security_descriptor_sha256="f" * 64,
                                 identity_api=identity, profile_sha256=profile.sha256,
                                 allowed_writer_sids=LEDGER_WRITERS[0],
                                 forbidden_writer_sids=LEDGER_WRITERS[1],
                                 provision_generation=1)
    assert caught.value.code == "HOST_BROKER_JOURNAL_DESCRIPTOR_MISMATCH"
    assert not (state / BrokerEffectClaimJournal.CLAIM_FILE).exists()
# ---------------------------------------------------------------------------
# Durable-object DACLs: the digest pin is not enough
# ---------------------------------------------------------------------------

def test_security_acl_reads_owner_and_write_masks_at_the_real_ace_offsets():
    aces = [(0, 0x1F01FF, 0, LOCAL_SYSTEM_SID), (0, 0x1F01FF, 0, BROKER_SID),
            (0, 0x001200A0, 0, SERVICE_SID), (1, 0x001201FF, 3, "S-1-5-32-545")]
    api = _FakeNativeApi().set_acl(LOCAL_SYSTEM_SID, aces, group=BROKER_SID)
    read = api.security_acl("C:\\COMSOL\\broker-state")
    # AccessMask sits at ACE offset 4 and the in-line SID at offset 8, so a
    # wrong offset yields different numbers, not merely a different label.
    assert read["owner"] == LOCAL_SYSTEM_SID and read["group"] == BROKER_SID
    assert read["dacl_present"] is True
    assert read["aces"] == aces
    # Each rendered SID string is LocalFree'd, so nothing leaks.
    assert sorted(api.freed) == sorted([ace[3] for ace in aces]
                                       + [LOCAL_SYSTEM_SID, BROKER_SID])


def test_security_acl_refuses_an_acl_it_cannot_render():
    api = _FakeNativeApi().set_acl(LOCAL_SYSTEM_SID, [(0, 0x1F01FF, 0, BROKER_SID)])
    api.sid_names = {}
    with pytest.raises(LookupError):
        api.security_acl("C:\\COMSOL\\broker-state")


def _scripted_file_security_api(**spec):
    api = _FakeNativeApi()
    api.file_security_spec = spec
    return api


def test_file_security_sha256_refuses_a_probe_that_only_reports_an_error():
    # ACCESS_DENIED on the size probe names no size at all.  The reader has to
    # stop at that answer instead of trusting a stale slot, allocating from it
    # and issuing a second call as if the first had never failed.
    api = _scripted_file_security_api(probe_ok=False, probe_error=5, probe_size=0)
    with pytest.raises(LookupError) as caught:
        api.file_security_sha256(r"C:\COMSOL\launcher.exe")
    assert "size probe failed" in str(caught.value)
    # Only the probe ran: no fill against an unproven size.
    assert api.file_security_calls == [(False, 0)], api.file_security_calls


def test_file_security_sha256_bounds_the_allocation_before_allocating():
    # The probe answer is a request for an allocation, not a measurement.  An
    # empty or 4 GiB size is refused before any memory is reserved, which is what
    # previously let one returned integer drive create_string_buffer.
    for spec in ({"probe_size": 0xFFFFFFFF}, {"probe_size": 0}):
        api = _scripted_file_security_api(**spec)
        with pytest.raises(LookupError) as caught:
            api.file_security_sha256(r"C:\COMSOL\launcher.exe")
        assert "size probe is unbounded" in str(caught.value), spec
        assert api.file_security_calls == [(False, 0)], spec


def test_file_security_sha256_refuses_a_fill_length_outside_its_allocation():
    # Hashing buffer[:reported] silently truncated a claim that did not fit the
    # allocation, so an inconsistent native answer still produced a plausible
    # digest.  Both directions are refusals now.
    for claim in (1_000_000, 4):
        api = _scripted_file_security_api(fill_size=claim)
        with pytest.raises(LookupError) as caught:
            api.file_security_sha256(r"C:\COMSOL\launcher.exe")
        assert "outside the buffer" in str(caught.value), claim
        assert api.file_security_calls[0] == (False, 0), claim
        assert api.file_security_calls[1] == (True, len(SELF_RELATIVE_SD)), claim


def test_file_security_sha256_refuses_a_failed_fill_call():
    api = _scripted_file_security_api(fill_ok=False, fill_error=5)
    with pytest.raises(LookupError) as caught:
        api.file_security_sha256(r"C:\COMSOL\launcher.exe")
    assert "GetFileSecurityW failed" in str(caught.value)


def test_file_security_sha256_accepts_the_documented_probe_and_hashes_the_verified_length():
    # The normal Windows answer to a NULL-buffer probe is a FALSE return with
    # ERROR_INSUFFICIENT_BUFFER, so the strict probe check must not reject it.
    api = _scripted_file_security_api(probe_ok=False, probe_error=122)
    assert (api.file_security_sha256(r"C:\COMSOL\launcher.exe")
            == api.security_descriptor_sha256)
    # A probe that asks for more than the descriptor occupies still hashes only
    # the verified length, not the padding around it.
    grown = _scripted_file_security_api(probe_size=len(SELF_RELATIVE_SD) + 16)
    assert (grown.file_security_sha256(r"C:\COMSOL\launcher.exe")
            == grown.security_descriptor_sha256)
    assert grown.file_security_calls[1] == (True, len(SELF_RELATIVE_SD) + 16)


def test_security_acl_uses_the_same_bounded_descriptor_read():
    api = _FakeNativeApi().set_acl(LOCAL_SYSTEM_SID, [(0, 0x1F01FF, 0, LOCAL_SYSTEM_SID)])
    api.file_security_spec = {"fill_size": 4_000_000}
    with pytest.raises(LookupError) as caught:
        api.security_acl("C:\\COMSOL\\broker-state")
    assert "outside the buffer" in str(caught.value)
    api = _FakeNativeApi().set_acl(LOCAL_SYSTEM_SID, [(0, 0x1F01FF, 0, LOCAL_SYSTEM_SID)])
    api.file_security_spec = {"probe_ok": False, "probe_error": 5, "probe_size": 0}
    with pytest.raises(LookupError) as caught:
        api.security_acl("C:\\COMSOL\\broker-state")
    assert "size probe failed" in str(caught.value)


def test_ledger_acl_gate_refuses_every_unrestricted_shape():
    base = [(0, 0x1F01FF, 0, LOCAL_SYSTEM_SID), (0, 0x1F01FF, 0, BROKER_SID)]
    cases = [
        ({"owner": LOCAL_SYSTEM_SID, "dacl_present": True,
          "aces": base + [(0, 0x1F01FF, 0, SERVICE_SID)]},
         "HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED"),
        ({"owner": LOCAL_SYSTEM_SID, "dacl_present": True,
          "aces": base + [(0, 0x00040000, 0, "S-1-1-0")]},
         "HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED"),
        ({"owner": LOCAL_SYSTEM_SID, "dacl_present": True,
          "aces": base + [(0, 0x00000002, 0, "S-1-5-21-1-2-3")]},
         "HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED"),
        ({"owner": SERVICE_SID, "dacl_present": True, "aces": base},
         "HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED"),
        ({"owner": LOCAL_SYSTEM_SID, "dacl_present": True,
          "aces": [(1, 0x1F01FF, 0, BROKER_SID)]},
         "HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED"),
        ({"owner": LOCAL_SYSTEM_SID, "dacl_present": False, "aces": []},
         "HOST_BROKER_JOURNAL_ACL_UNVERIFIED"),
        ({"owner": LOCAL_SYSTEM_SID, "dacl_present": True, "aces": [[0, 1, 2]]},
         "HOST_BROKER_JOURNAL_ACL_UNVERIFIED"),
    ]
    for document, code in cases:
        with pytest.raises(WindowsBrokerError) as caught:
            verify_ledger_acl(document, allowed_writers=LEDGER_WRITERS[0],
                              forbidden_writers=LEDGER_WRITERS[1])
        assert caught.value.code == code, (document, caught.value.code)
        assert caught.value.safe_retry is False
    # A read-only grant for a broad group is not a write right and must pass.
    verify_ledger_acl({"owner": LOCAL_SYSTEM_SID, "dacl_present": True,
                       "aces": base + [(0, 0x001200A0, 0, "S-1-1-0")]},
                      allowed_writers=LEDGER_WRITERS[0], forbidden_writers=LEDGER_WRITERS[1])


# The approved install publishes the broker state directory DACL as
#   O:SY D:(A;OICI;0x1f01ff;;;SY)(A;OICI;0x1f01ff;;;<broker SID>)
# because provision() creates the claim ledger and its binding inside that
# directory with no DACL of their own, and PRAGMA journal_mode=DELETE writes a
# transient rollback journal there too.  That inheritable ACE is the
# security-relevant shape, so the gate must be able to read it - as exactly what
# it is, a container grant.
STATE_CONTAINER_ACL = {"owner": LOCAL_SYSTEM_SID, "group": LOCAL_SYSTEM_SID,
                       "dacl_present": True,
                       "aces": [(0, 0x1F01FF, 3, LOCAL_SYSTEM_SID),
                                (0, 0x1F01FF, 3, BROKER_SID),
                                (0, 0x001200A0, 3, "S-1-5-10")]}


def test_the_ledger_gate_reads_container_inheritance_without_relaxing_writers():
    verify_ledger_acl(STATE_CONTAINER_ACL, allowed_writers=LEDGER_WRITERS[0],
                      forbidden_writers=LEDGER_WRITERS[1], container=True)
    cases = (
        ("same bytes on a plain file", STATE_CONTAINER_ACL, False,
         "HOST_BROKER_ACE_FLAGS_UNVERIFIED"),
        ("inherit-only bit", {**STATE_CONTAINER_ACL,
                              "aces": [(0, 0x1F01FF, 0x0C, LOCAL_SYSTEM_SID)]}, True,
         "HOST_BROKER_ACE_FLAGS_UNVERIFIED"),
        ("no-propagate bit", {**STATE_CONTAINER_ACL,
                              "aces": [(0, 0x1F01FF, 0x04, LOCAL_SYSTEM_SID)]}, True,
         "HOST_BROKER_ACE_FLAGS_UNVERIFIED"),
        ("broad trustee inherits", {**STATE_CONTAINER_ACL,
                                    "aces": [(0, 0x1F01FF, 3, "S-1-5-32-545")]}, True,
         "HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED"),
        ("ControlDaemon sid inherits", {**STATE_CONTAINER_ACL,
                                        "aces": [(0, 0x1F01FF, 3, LOCAL_SYSTEM_SID),
                                                 (0, 0x1F01FF, 3, SERVICE_SID)]}, True,
         "HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED"),
        ("owner is the ControlDaemon", {**STATE_CONTAINER_ACL, "owner": SERVICE_SID},
         True, "HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED"),
        ("owner is an unknown principal",
         {**STATE_CONTAINER_ACL, "owner": "S-1-5-21-1-2-3"}, True,
         "HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED"),
        ("non-boolean container proof", STATE_CONTAINER_ACL, "yes",
         "HOST_BROKER_ACE_FLAGS_UNVERIFIED"))
    for label, acl, container, code in cases:
        with pytest.raises(WindowsBrokerError) as caught:
            verify_ledger_acl(acl, allowed_writers=LEDGER_WRITERS[0],
                              forbidden_writers=LEDGER_WRITERS[1], container=container)
        assert caught.value.code == code, (label, caught.value.code)
        assert caught.value.safe_retry is False
    # The refusal on a non-container still names the object kind, so the
    # bootstrap chain keeps getting a readable reason.
    with pytest.raises(WindowsBrokerError) as on_file:
        verify_ledger_acl(STATE_CONTAINER_ACL, allowed_writers=LEDGER_WRITERS[0],
                          forbidden_writers=LEDGER_WRITERS[1])
    assert "non-container object" in str(on_file.value)


def test_the_journal_verifies_the_claim_ledger_object_dacl_too(tmp_path):
    """A closed directory is not a closed ledger: the claim file is gated itself.

    provision() creates the claim file with no DACL of its own, so whatever
    protection it has arrives by inheritance from the directory or from the
    creating token's default.  The anti-replay record is the only thing standing
    between an admitted step and a second dispatch, so the ledger object's own
    DACL and security descriptor are verified at open and re-read before every
    durable write, with the non-container rules.
    """
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    state = tmp_path / "broker-state"
    state.mkdir(mode=0o700)
    opened = _journal_for(profile, identity, state, provision_generation=1)
    opened.close()
    claim_path = str(state / BrokerEffectClaimJournal.CLAIM_FILE)
    identity.values["acl_override"] = {
        BrokerEffectClaimJournal.CLAIM_FILE:
            {"owner": LOCAL_SYSTEM_SID, "group": LOCAL_SYSTEM_SID, "dacl_present": True,
             "aces": [(0, 0x1F01FF, 0, LOCAL_SYSTEM_SID), (0, 0x1F01FF, 0, BROKER_SID),
                      (0, 0x1F01FF, 0, SERVICE_SID)]}}
    with pytest.raises(WindowsBrokerError) as caught:
        _journal_for(profile, identity, state)
    assert caught.value.code == "HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED", caught.value.code
    assert caught.value.safe_retry is False
    # The refusal is about the ledger object: the directory behind it is still the
    # pinned closed shape, and the widened bytes were read for the claim file.
    assert identity.acl_reads[-1] == claim_path
    assert str(state) in identity.acl_reads


def test_the_claim_ledger_acl_is_read_for_the_pinned_object_not_the_directory(tmp_path):
    """Every ledger DACL read names the claim file, at open and at each re-check."""
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    state = tmp_path / "broker-state"
    state.mkdir(mode=0o700)
    journal = _journal_for(profile, identity, state, provision_generation=1)
    try:
        claim_path = str(state / BrokerEffectClaimJournal.CLAIM_FILE)
        directory = str(state)
        assert identity.acl_reads.count(directory) == 1
        assert identity.acl_reads.count(claim_path) == 1
        key = journal.claim_key("adm-1", "wfp.create_filter", 0, "c" * 64)
        assert journal.claim(key, admission_id="adm-1", op="wfp.create_filter",
                             step_index=0)
        journal.finish(key, "DONE", observed_resource_sha256="d" * 64)
        # Two durable writes, two fresh reads of the ledger's own DACL.
        assert identity.acl_reads.count(claim_path) == 3
        assert identity.acl_reads.count(directory) == 3
        assert journal.state_of(key) == "DONE"
    finally:
        journal.close()


def test_the_claim_dacl_gate_is_bound_to_the_pinned_ledger_object(tmp_path):
    """The DACL is read for the pinned object, never for whatever the path gives."""
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    state = tmp_path / "broker-state"
    state.mkdir(mode=0o700)
    opened = _journal_for(profile, identity, state, provision_generation=1)
    opened.close()
    identity.values["handle_override"] = {
        BrokerEffectClaimJournal.CLAIM_FILE: (7, 777, 0x20, "OTHER-LEDGER")}
    with pytest.raises(WindowsBrokerError) as caught:
        _journal_for(profile, identity, state)
    assert caught.value.code == "HOST_BROKER_JOURNAL_LEDGER_LOST", caught.value.code
    assert "own DACL is read" in str(caught.value)


def test_a_widened_or_rewritten_claim_ledger_fences_the_journal_mid_session(tmp_path):
    """A permissive DACL or a new descriptor on the ledger is a permanent fence.

    Both changes are undone afterwards, exactly like a principal that widens the
    DACL, watches the refusal, then restores it: the journal must not resume as if
    the interval never happened, because an admitted effect may already have been
    dispatched against the record that was writable in between.
    """
    for label, change, restore in (
            ("dacl", {"acl_override": {BrokerEffectClaimJournal.CLAIM_FILE: {
                "owner": LOCAL_SYSTEM_SID, "group": LOCAL_SYSTEM_SID, "dacl_present": True,
                "aces": [(0, 0x1F01FF, 0, LOCAL_SYSTEM_SID),
                         (0, 0x1F01FF, 0, "S-1-5-32-545")]}}}, "acl_override"),
            ("descriptor", {"claim_descriptor": "9" * 64}, "claim_descriptor")):
        profile = _profile_with_broker()
        identity = FakeAclIdentity(profile)
        state = tmp_path / label / "broker-state"
        state.mkdir(parents=True, mode=0o700)
        journal = _journal_for(profile, identity, state, provision_generation=1)
        try:
            key = journal.claim_key("adm-1", "wfp.create_filter", 0, "c" * 64)
            assert journal.claim(key, admission_id="adm-1", op="wfp.create_filter",
                                 step_index=0)
            journal.finish(key, "DONE", observed_resource_sha256="d" * 64)
            identity.values.update(change)
            with pytest.raises(WindowsBrokerError) as drift:
                journal.claim(journal.claim_key("adm-2", "wfp.delete_filter", 1, "e" * 64),
                              admission_id="adm-2", op="wfp.delete_filter", step_index=1)
            expected = ("HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED" if label == "dacl"
                        else "HOST_BROKER_JOURNAL_DESCRIPTOR_MISMATCH")
            assert drift.value.code == expected, (label, drift.value.code)
            assert drift.value.safe_retry is False
            assert journal._fenced is True
            identity.values[restore] = ({} if restore == "acl_override" else None)
            with pytest.raises(WindowsBrokerError) as still:
                journal._recheck()
            assert still.value.code == "HOST_BROKER_JOURNAL_LEDGER_LOST", (
                label, still.value.code)
        finally:
            journal.close()



def test_the_journal_opens_the_installed_inheritable_state_directory(tmp_path):
    """Real journal lifecycle against the DACL shape the installer publishes."""
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    state = tmp_path / "broker-state"
    state.mkdir(mode=0o700)
    identity.values["acl_override"] = {"broker-state": STATE_CONTAINER_ACL}
    journal = _journal_for(profile, identity, state, provision_generation=1)
    key = journal.claim_key("adm-1", "wfp.create_filter", 0, "c" * 64)
    assert journal.claim(key, admission_id="adm-1", op="wfp.create_filter", step_index=0)
    journal.finish(key, "DONE", observed_resource_sha256="d" * 64)
    journal.close()
    reopened = _journal_for(profile, identity, state)
    assert reopened.state_of(key) == "DONE"
    assert not reopened.claim(key, admission_id="adm-1", op="wfp.create_filter",
                              step_index=0)
    reopened.close()
    # The container rules stop at the directory boundary: the identical shape on
    # the ledger binding is a non-container object and stays refused.
    identity.values["acl_override"] = {
        "broker-state": STATE_CONTAINER_ACL,
        BrokerEffectClaimJournal.PROVISION_FILE: STATE_CONTAINER_ACL}
    with pytest.raises(WindowsBrokerError) as on_file:
        _journal_for(profile, identity, state)
    assert on_file.value.code == "HOST_BROKER_ACE_FLAGS_UNVERIFIED"
    assert "non-container object" in str(on_file.value)
    # The shape is only admissible on a proven container: deny the object-type
    # proof and the same directory DACL is refused instead of accepted.
    identity.values["acl_override"] = {"broker-state": STATE_CONTAINER_ACL}
    identity.values["container_override"] = {"broker-state": False}
    with pytest.raises(WindowsBrokerError) as unproven:
        _journal_for(profile, identity, state)
    assert unproven.value.code == "HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED"
    assert "not proven to be a container" in str(unproven.value)
    # An unreadable object type is an unproven ledger, never a silent downgrade
    # to the file rules.
    def blow_up(_path):
        raise OSError("simulated attribute read failure")
    identity.is_container = blow_up
    with pytest.raises(WindowsBrokerError) as unreadable:
        _journal_for(profile, identity, state)
    assert unreadable.value.code == "HOST_BROKER_JOURNAL_ACL_UNVERIFIED"
    assert unreadable.value.safe_retry is False


def test_is_container_proves_the_object_type_from_native_attributes():
    api = _FakeNativeApi()
    api.ancestor_attributes = {"C:\\COMSOL\\broker-state": FILE_ATTRIBUTE_DIRECTORY,
                               "C:\\COMSOL\\host-broker-effect-claims.sqlite3": 0x80}
    assert api.is_container("C:\\COMSOL\\broker-state") is True
    assert api.is_container(
        "C:\\COMSOL\\host-broker-effect-claims.sqlite3") is False
    api.ancestor_attributes = None
    with pytest.raises(LookupError):
        api.is_container("C:\\COMSOL\\broker-state")


# --- pinned service-object DACL gate -------------------------------------------
# Bootstrap installs the companion service object as
#   O:SY G:BA D:P(A;;0xf01ff;;;SY)(A;;0xf01ff;;;BA)(A;;0x20005;;;<primary SID>)
# so the live readback has to be judged against that exact shape: BUILTIN
# Administrators full control is the SCM default and part of the pin, while the
# main ControlDaemon SID must stay inside
# READ_CONTROL|SERVICE_QUERY_CONFIG|SERVICE_QUERY_STATUS and nobody else may
# appear at all.  Masks are written out here instead of imported, so a change to
# the production constants has to be argued against winsvc.h.
ADMINISTRATORS_SID = "S-1-5-32-544"
OTHER_SERVICE_SID = "S-1-5-80-7-7-7-7-7"
SERVICE_QUERY_CONFIG_MASK = 0x00000001
SERVICE_CHANGE_CONFIG_MASK = 0x00000002
SERVICE_QUERY_STATUS_MASK = 0x00000004
SERVICE_ENUMERATE_MASK = 0x00000008
SERVICE_START_MASK = 0x00000010
SERVICE_STOP_MASK = 0x00000020
SERVICE_INTERROGATE_MASK = 0x00000080
SERVICE_ALL_MASK = 0x000F01FF
DELETE_MASK = 0x00010000
READ_CONTROL_MASK = 0x00020000
WRITE_DAC_MASK = 0x00040000
WRITE_OWNER_MASK = 0x00080000
SYNCHRONIZE_MASK = 0x00100000
ACCESS_SYSTEM_SECURITY_MASK = 0x01000000
MAXIMUM_ALLOWED_MASK = 0x02000000
GENERIC_READ_MASK = 0x80000000
GENERIC_WRITE_MASK = 0x40000000
GENERIC_EXECUTE_MASK = 0x20000000
GENERIC_ALL_MASK = 0x10000000
FOREIGN_SID = "S-1-5-21-111-222-333-4000"
# Bootstrap requires this service object to name the primary ControlDaemon
# account SID in the service-account namespace that LookupAccountNameW
# returns (S-1-5-80-...), so the byte-level test below uses that namespace
# rather than the short host-change fixture SID.
PRIMARY_SERVICE_SID = "S-1-5-80-11-22-33-44-55"
# Principals that must never appear on this object, whatever right they name.
UNPINNED_SID_TEXTS = (
    FOREIGN_SID, OTHER_SERVICE_SID, "S-1-1-0", "S-1-5-11", "S-1-5-32-545", "S-1-5-2",
    "S-1-5-4", "S-1-5-1", "S-1-5-7", "S-1-5-19", "S-1-5-20", "S-1-5-6", "S-1-5-33",
    "S-1-5-32-547")


def _service_acl(aces, *, owner=LOCAL_SYSTEM_SID, dacl_present=True):
    return {"owner": owner, "group": ADMINISTRATORS_SID, "dacl_present": dacl_present,
            "aces": list(aces)}


def _installed_service_acl():
    """The companion service object exactly as Bootstrap installs it."""
    return _service_acl([(0, SERVICE_ALL_MASK, 0, LOCAL_SYSTEM_SID),
                         (0, SERVICE_ALL_MASK, 0, ADMINISTRATORS_SID),
                         (0, SERVICE_QUERY_ONLY_RIGHTS, 0, SERVICE_SID)])


def _check_service_acl(acl, **kwargs):
    options = {"service_sid": BROKER_SID, "peer_sid": SERVICE_SID,
               "code_prefix": "HOST_BROKER_SERVICE"}
    options.update(kwargs)
    verify_service_acl(acl, **options)


def _refuse_service_acl(acl, code, **kwargs):
    with pytest.raises(WindowsBrokerError) as caught:
        _check_service_acl(acl, **kwargs)
    assert caught.value.code == code, (acl, caught.value.code)
    assert caught.value.safe_retry is False


def test_service_acl_gate_accepts_the_installed_bootstrap_shape():
    _check_service_acl(_installed_service_acl())
    # SYNCHRONIZE on the owner-side trustees grants no mutation, and the sibling
    # components carry it, so the pinned maximum includes it.
    _check_service_acl(_service_acl([(0, SERVICE_ALL_MASK | SYNCHRONIZE_MASK, 0, LOCAL_SYSTEM_SID),
                                     (0, SERVICE_ALL_MASK | SYNCHRONIZE_MASK, 0,
                                      ADMINISTRATORS_SID),
                                     (0, SERVICE_QUERY_ONLY_RIGHTS, 0, SERVICE_SID)]))
    # The service's own SID may hold the full service set; the pinned install
    # does not need it, and its presence is not an escalation.
    _check_service_acl(_service_acl([(0, SERVICE_ALL_MASK, 0, LOCAL_SYSTEM_SID),
                                     (0, SERVICE_ALL_MASK, 0, ADMINISTRATORS_SID),
                                     (0, SERVICE_ALL_MASK, 0, BROKER_SID),
                                     (0, SERVICE_QUERY_ONLY_RIGHTS, 0, SERVICE_SID)]))
    # SID text case is not a security boundary.
    lowered = _service_acl([(0, SERVICE_ALL_MASK, 0, LOCAL_SYSTEM_SID.casefold()),
                            (0, SERVICE_ALL_MASK, 0, ADMINISTRATORS_SID.casefold()),
                            (0, SERVICE_QUERY_ONLY_RIGHTS, 0, SERVICE_SID.casefold())])
    _check_service_acl(lowered, peer_sid=SERVICE_SID.upper())
    # The service SID itself may also own nothing and be owned by SYSTEM, as the
    # SDDL above says.
    assert _installed_service_acl()["owner"] == LOCAL_SYSTEM_SID


def test_service_acl_gate_refuses_a_peer_outside_the_query_only_pin():
    pinned = SERVICE_QUERY_ONLY_RIGHTS
    for mask in (pinned | SERVICE_CHANGE_CONFIG_MASK, pinned | SERVICE_START_MASK,
                 pinned | SERVICE_STOP_MASK, pinned | SERVICE_ENUMERATE_MASK,
                 pinned | SERVICE_INTERROGATE_MASK, pinned | DELETE_MASK,
                 pinned | WRITE_DAC_MASK, pinned | WRITE_OWNER_MASK,
                 pinned | SYNCHRONIZE_MASK, SERVICE_ALL_MASK, SERVICE_ALL_MASK | SYNCHRONIZE_MASK,
                 SERVICE_CHANGE_CONFIG_MASK, SERVICE_START_MASK, WRITE_DAC_MASK,
                 GENERIC_ALL_MASK, GENERIC_WRITE_MASK, GENERIC_EXECUTE_MASK,
                 GENERIC_READ_MASK, MAXIMUM_ALLOWED_MASK):
        acl = _service_acl([(0, SERVICE_ALL_MASK, 0, LOCAL_SYSTEM_SID),
                            (0, SERVICE_ALL_MASK, 0, ADMINISTRATORS_SID), (0, mask, 0, SERVICE_SID)])
        _refuse_service_acl(acl, "HOST_BROKER_SERVICE_ACL_NOT_RESTRICTED")


def test_service_acl_gate_refuses_every_principal_outside_the_pinned_shape():
    for trustee in UNPINNED_SID_TEXTS:
        for mask in (0, SERVICE_QUERY_STATUS_MASK, SERVICE_QUERY_ONLY_RIGHTS,
                     SERVICE_CHANGE_CONFIG_MASK, SERVICE_START_MASK, SERVICE_ALL_MASK,
                     GENERIC_READ_MASK, GENERIC_WRITE_MASK, GENERIC_ALL_MASK):
            acl = _service_acl([(0, SERVICE_ALL_MASK, 0, LOCAL_SYSTEM_SID),
                                (0, SERVICE_ALL_MASK, 0, ADMINISTRATORS_SID),
                                (0, mask, 0, trustee),
                                (0, SERVICE_QUERY_ONLY_RIGHTS, 0, SERVICE_SID)])
            _refuse_service_acl(acl, "HOST_BROKER_SERVICE_ACL_NOT_RESTRICTED")
        # A DENY ACE is not a grant, but the pinned object carries allow ACEs
        # only, so an extra principal is still a DACL the pin never described.
        acl = _service_acl([(0, SERVICE_ALL_MASK, 0, LOCAL_SYSTEM_SID),
                            (0, SERVICE_ALL_MASK, 0, ADMINISTRATORS_SID),
                            (1, SERVICE_ALL_MASK, 0, trustee),
                            (0, SERVICE_QUERY_ONLY_RIGHTS, 0, SERVICE_SID)])
        _refuse_service_acl(acl, "HOST_BROKER_SERVICE_ACL_NOT_RESTRICTED")


def test_service_acl_gate_refuses_generic_and_unpinned_rights_for_owner_side_trustees():
    # A bare GENERIC_ALL/GENERIC_WRITE/GENERIC_EXECUTE ACE sits above the pinned
    # service mask, so it is refused outright instead of being mapped by guess.
    for trustee in (LOCAL_SYSTEM_SID, ADMINISTRATORS_SID, BROKER_SID):
        for mask in (GENERIC_ALL_MASK, GENERIC_WRITE_MASK, GENERIC_EXECUTE_MASK,
                     GENERIC_ALL_MASK | SERVICE_ALL_MASK, ACCESS_SYSTEM_SECURITY_MASK,
                     MAXIMUM_ALLOWED_MASK, 0xFFFF_FFFF):
            acl = _service_acl([(0, SERVICE_ALL_MASK, 0, LOCAL_SYSTEM_SID),
                                (0, SERVICE_ALL_MASK, 0, ADMINISTRATORS_SID),
                                (0, mask, 0, trustee),
                                (0, SERVICE_QUERY_ONLY_RIGHTS, 0, SERVICE_SID)])
            _refuse_service_acl(acl, "HOST_BROKER_SERVICE_ACL_NOT_RESTRICTED")


def test_service_acl_gate_refuses_aces_and_owners_it_cannot_interpret():
    base = [(0, SERVICE_ALL_MASK, 0, LOCAL_SYSTEM_SID),
            (0, SERVICE_ALL_MASK, 0, ADMINISTRATORS_SID),
            (0, SERVICE_QUERY_ONLY_RIGHTS, 0, SERVICE_SID)]
    for ace_type in (5, 6, 7, 8, 9, 10, 11, 12, 13, 254):
        acl = _service_acl(base + [(ace_type, SERVICE_ALL_MASK, 0, BROKER_SID)])
        _refuse_service_acl(acl, "HOST_BROKER_ACE_TYPE_UNVERIFIED")
    for flags in (0x01, 0x02, 0x04, 0x08, 0x10, 0x1F):
        acl = _service_acl(base + [(0, SERVICE_QUERY_ONLY_RIGHTS, flags, SERVICE_SID)])
        _refuse_service_acl(acl, "HOST_BROKER_ACE_FLAGS_UNVERIFIED")
    for mask in (0x1_0000_0000, -1, 0x1_0000_00FF):
        acl = _service_acl(base + [(0, mask, 0, BROKER_SID)])
        _refuse_service_acl(acl, "HOST_BROKER_ACE_MASK_UNVERIFIED")
    for ace in ([0, SERVICE_QUERY_ONLY_RIGHTS, 0], [0, SERVICE_ALL_MASK, 0, BROKER_SID, 0],
                (), None, 7, "x"):
        acl = _service_acl(base + [ace])
        _refuse_service_acl(acl, "HOST_BROKER_SERVICE_ACL_UNVERIFIED")
    for ace in ([["0"], SERVICE_QUERY_ONLY_RIGHTS, 0, BROKER_SID],
                [0, "1", 0, BROKER_SID], [0, SERVICE_QUERY_ONLY_RIGHTS, None, BROKER_SID]):
        acl = _service_acl(base + [ace])
        _refuse_service_acl(acl, "HOST_BROKER_ACE_SHAPE_UNVERIFIED")
    _refuse_service_acl(_service_acl(base, dacl_present=False),
                        "HOST_BROKER_SERVICE_ACL_UNVERIFIED")
    for missing in (None, "S-1-1-0", {}, 7):
        document = _service_acl(base)
        document["aces"] = missing
        _refuse_service_acl(document, "HOST_BROKER_SERVICE_ACL_UNVERIFIED")
    # Bootstrap pins O:SY; a BA- or service-owned object is not the installed one.
    for owner in (ADMINISTRATORS_SID, BROKER_SID, FOREIGN_SID, ""):
        _refuse_service_acl(_service_acl(base, owner=owner),
                            "HOST_BROKER_SERVICE_ACL_NOT_RESTRICTED")


def test_service_acl_gate_requires_the_pinned_peer_grant_and_a_distinct_peer():
    base = [(0, SERVICE_ALL_MASK, 0, LOCAL_SYSTEM_SID),
            (0, SERVICE_ALL_MASK, 0, ADMINISTRATORS_SID)]
    _refuse_service_acl(_service_acl(base), "HOST_BROKER_SERVICE_ACL_NOT_PINNED")
    for peer in (BROKER_SID, LOCAL_SYSTEM_SID, ADMINISTRATORS_SID):
        _refuse_service_acl(_installed_service_acl(), "HOST_BROKER_SERVICE_ACL_UNVERIFIED",
                            peer_sid=peer)
    _refuse_service_acl(_service_acl(base), "HOST_BROKER_SELF_SERVICE_ACL_NOT_PINNED",
                        code_prefix="HOST_BROKER_SELF_SERVICE")


def _companion_service_sd(peer_sid=PRIMARY_SERVICE_SID,
                          *, peer_mask=SERVICE_QUERY_ONLY_RIGHTS,
                          extra=()):
    """Raw self-relative SD bytes for the companion service object.

    Built with the Bootstrap module's own SID encoder so that the bytes are the
    ones the installer writes, and then decoded by Bootstrap's parser before it
    reaches this gate.
    """
    from comsol_mcp._windows_host_bootstrap import _sid_bytes, check_security, decode_sd
    owner, group = _sid_bytes(LOCAL_SYSTEM_SID), _sid_bytes(ADMINISTRATORS_SID)
    aces = [(0, 0, SERVICE_ALL_MASK, owner), (0, 0, SERVICE_ALL_MASK, group)]
    aces.append((0, 0, peer_mask, _sid_bytes(peer_sid)))
    aces += [(kind, flags, mask, _sid_bytes(sid)) for kind, flags, mask, sid in extra]
    body = b"".join(struct.pack("<BBHI", kind, flags, 8 + len(sid), mask) + sid
                    for kind, flags, mask, sid in aces)
    dacl_off = 20 + len(owner) + len(group)
    header = struct.pack("<BBHIIII", 1, 0, 0x9004, 20, 20 + len(owner), 0, dacl_off)
    raw = header + owner + group + struct.pack("<BBHHH", 2, 0, 8 + len(body), len(aces), 0) + body
    # The installer checks its own bytes before handing them to SCM, so this test
    # proves the two verifiers read the same object the same way.
    decoded = decode_sd(raw)
    acl = {"owner": decoded["owner"], "group": decoded["group"], "dacl_present": True,
           "aces": [[kind, mask, flags, sid] for kind, flags, mask, sid in decoded["aces"]]}
    return raw, acl


def test_installed_companion_service_sd_passes_both_policy_layers():
    from comsol_mcp._windows_host_bootstrap import BootstrapError, check_security
    raw, acl = _companion_service_sd()
    check_security(raw, service=True, service_sid=PRIMARY_SERVICE_SID)
    _check_service_acl(acl, peer_sid=PRIMARY_SERVICE_SID)
    digest = canonical_security_descriptor_sha256(raw)
    assert len(digest) == 64 and int(digest, 16) >= 0
    _, shifted = _companion_service_sd(extra=[(0, 0, SERVICE_QUERY_STATUS_MASK, "S-1-1-0")])
    _refuse_service_acl(shifted, "HOST_BROKER_SERVICE_ACL_NOT_RESTRICTED",
                           peer_sid=PRIMARY_SERVICE_SID)
    with pytest.raises(BootstrapError) as other:
        check_security(_companion_service_sd(
            extra=[(0, 0, SERVICE_QUERY_STATUS_MASK, "S-1-1-0")])[0],
            service=True, service_sid=PRIMARY_SERVICE_SID)
    assert other.value.code == "SD_POLICY", other.value.code
    assert canonical_security_descriptor_sha256(_companion_service_sd(
        extra=[(0, 0, SERVICE_QUERY_STATUS_MASK, "S-1-1-0")])[0]) != digest


def test_service_descriptor_drift_is_refused_by_both_verifiers():
    from comsol_mcp._windows_host_bootstrap import BootstrapError, check_security
    for peer_mask, reason in ((SERVICE_QUERY_ONLY_RIGHTS | SERVICE_CHANGE_CONFIG_MASK, "SD_POLICY"),
                              (SERVICE_ALL_MASK, "SD_POLICY")):
        raw, acl = _companion_service_sd(peer_mask=peer_mask)
        _refuse_service_acl(acl, "HOST_BROKER_SERVICE_ACL_NOT_RESTRICTED",
                           peer_sid=PRIMARY_SERVICE_SID)
        with pytest.raises(BootstrapError) as other:
            check_security(raw, service=True, service_sid=PRIMARY_SERVICE_SID)
        assert other.value.code == reason, other.value.code
def test_ledger_acl_gate_maps_generic_grants_to_write_rights():
    base = [(0, 0x1F01FF, 0, LOCAL_SYSTEM_SID), (0, 0x1F01FF, 0, BROKER_SID)]
    for mask in (GENERIC_ALL_MASK, GENERIC_WRITE_MASK, GENERIC_ALL_MASK | GENERIC_READ_MASK):
        for trustee in (SERVICE_SID, FOREIGN_SID, "S-1-1-0"):
            with pytest.raises(WindowsBrokerError) as caught:
                verify_ledger_acl({"owner": LOCAL_SYSTEM_SID, "dacl_present": True,
                                   "aces": base + [(0, mask, 0, trustee)]},
                                  allowed_writers=LEDGER_WRITERS[0],
                                  forbidden_writers=LEDGER_WRITERS[1])
            assert caught.value.code == "HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED", mask
    for ace in (None, 7, [0, 0x1F01FF, 0], [5, 0x1F01FF, 0, FOREIGN_SID]):
        expected = ("HOST_BROKER_JOURNAL_ACL_UNVERIFIED" if not isinstance(ace, list)
                    or len(ace) != 4 else "HOST_BROKER_ACE_TYPE_UNVERIFIED")
        with pytest.raises(WindowsBrokerError) as caught:
            verify_ledger_acl({"owner": LOCAL_SYSTEM_SID, "dacl_present": True,
                               "aces": base + [ace]}, allowed_writers=LEDGER_WRITERS[0],
                              forbidden_writers=LEDGER_WRITERS[1])
        assert caught.value.code == expected, ace


def test_client_gate_refuses_a_broker_service_object_someone_else_can_write():
    # The gate is not only unit-tested: the client reaches it through the live
    # readback during open(), so a DACL that drifted after install stops the
    # session before any request is sent.  The default fake identity carries the
    # installed shape (SY + Administrators + query-only peer) and opens.
    _pair()[0].close()
    pinned = [(0, SERVICE_ALL_MASK, 0, LOCAL_SYSTEM_SID),
              (0, SERVICE_ALL_MASK, 0, ADMINISTRATORS_SID),
              (0, SERVICE_QUERY_ONLY_RIGHTS, 0, SERVICE_SID)]
    for aces, code in (
            (pinned + [(0, SERVICE_QUERY_ONLY_RIGHTS | SERVICE_START_MASK, 0, SERVICE_SID)],
             "HOST_BROKER_SERVER_SERVICE_ACL_NOT_RESTRICTED"),
            (pinned + [(0, GENERIC_WRITE_MASK, 0, FOREIGN_SID)],
             "HOST_BROKER_SERVER_SERVICE_ACL_NOT_RESTRICTED"),
            (pinned + [(0, SERVICE_QUERY_STATUS_MASK, 0, "S-1-5-32-545")],
             "HOST_BROKER_SERVER_SERVICE_ACL_NOT_RESTRICTED"),
            ([(0, SERVICE_ALL_MASK, 0, LOCAL_SYSTEM_SID),
              (0, SERVICE_ALL_MASK, 0, ADMINISTRATORS_SID),
              (0, SERVICE_QUERY_ONLY_RIGHTS, 0x01, SERVICE_SID)],
             "HOST_BROKER_ACE_FLAGS_UNVERIFIED"),
            ([(0, SERVICE_ALL_MASK, 0, LOCAL_SYSTEM_SID),
              (9, SERVICE_ALL_MASK, 0, ADMINISTRATORS_SID),
              (0, SERVICE_QUERY_ONLY_RIGHTS, 0, SERVICE_SID)],
             "HOST_BROKER_ACE_TYPE_UNVERIFIED")):            # An owner that is not LocalSystem is refused by the unit test
            # above; the fake reader always reports the installed owner.
        with pytest.raises(WindowsBrokerError) as caught:
            _pair(identity_changes={"service_aces": aces})
        assert caught.value.code == code, (aces, caught.value.code)
    with pytest.raises(WindowsBrokerError) as caught:
        _pair(identity_changes={"service_descriptor": "0" * 64})
    assert caught.value.code == "HOST_BROKER_SERVER_SERVICE_DESCRIPTOR_MISMATCH"
    profile = _profile_with_broker()
    for missing in ("service_security_sha256", "service_security_acl"):
        blind = type("Blind", (FakeIdentityApi,), {missing: None})(profile)
        server = WindowsHostBrokerServer(
            profile, backend=FakeBackend(profile), identity_api=blind,
            verified_self={"service_name": BROKER_NAME, "service_sid": BROKER_SID,
                           "pid": BROKER_PID, "process_start_epoch_ms": BROKER_BIRTH,
                           "process_start_filetime_hex": BROKER_BIRTH_HEX})
        client = WindowsHostBrokerClient(
            profile, identity_api=blind,
            transport_factory=lambda: SoftwareBrokerTransport(server, BROKER_PID, CLIENT_PID))
        with pytest.raises(WindowsBrokerError) as caught:
            client.open()
        assert caught.value.code == "HOST_BROKER_SERVER_SERVICE_DESCRIPTOR_UNVERIFIED"


def test_self_gate_refuses_a_service_object_the_daemon_or_a_stranger_can_write():
    # The broker applies the same gate to itself before serving, with its own
    # code prefix, so a re-pointed companion binary fences both ends.
    pinned = [(0, SERVICE_ALL_MASK, 0, LOCAL_SYSTEM_SID),
              (0, SERVICE_ALL_MASK, 0, ADMINISTRATORS_SID),
              (0, SERVICE_QUERY_ONLY_RIGHTS, 0, SERVICE_SID)]
    _self_identity_case(_profile_with_broker())
    for aces in (pinned + [(0, SERVICE_QUERY_ONLY_RIGHTS | SERVICE_STOP_MASK, 0, SERVICE_SID)],
                 pinned + [(0, GENERIC_ALL_MASK, 0, FOREIGN_SID)],
                 pinned + [(0, SERVICE_QUERY_CONFIG_MASK, 0, "S-1-1-0")],
                 [(0, GENERIC_WRITE_MASK, 0, ADMINISTRATORS_SID),
                  (0, SERVICE_QUERY_ONLY_RIGHTS, 0, SERVICE_SID)]):
        with pytest.raises(WindowsBrokerError) as caught:
            _self_identity_case(_profile_with_broker(), service_aces=aces)
        assert caught.value.code == "HOST_BROKER_SELF_SERVICE_ACL_NOT_RESTRICTED", aces
    for aces in ([], [(0, SERVICE_ALL_MASK, 0, LOCAL_SYSTEM_SID),
                      (0, SERVICE_ALL_MASK, 0, ADMINISTRATORS_SID)]):
        with pytest.raises(WindowsBrokerError) as caught:
            _self_identity_case(_profile_with_broker(), service_aces=aces)
        assert caught.value.code == "HOST_BROKER_SELF_SERVICE_ACL_NOT_PINNED", aces
    with pytest.raises(WindowsBrokerError) as caught:
        _self_identity_case(_profile_with_broker(), service_descriptor="0" * 64)
    assert caught.value.code == "HOST_BROKER_SELF_SERVICE_DESCRIPTOR_MISMATCH"
    profile = _profile_with_broker()
    for missing in ("service_security_sha256", "service_security_acl"):
        blind = type("Blind", (FakeAclIdentity,), {missing: None})(profile)
        with pytest.raises(WindowsBrokerError) as caught:
            verify_broker_self_identity(
                api=blind, identity=profile.windows_isolation.broker,
                measured=blind.process_identity(BROKER_PID),
                config_path=profile.windows_isolation.broker.config_path,
                daemon_sid=SERVICE_SID)
        assert caught.value.code == "HOST_BROKER_SELF_SERVICE_DESCRIPTOR_UNVERIFIED"




def test_journal_refuses_a_state_directory_the_daemon_sid_can_write(tmp_path):
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    identity.values["acl_override"] = {
        "broker-state": {"owner": LOCAL_SYSTEM_SID, "group": LOCAL_SYSTEM_SID,
                         "dacl_present": True,
                         "aces": [(0, 0x1F01FF, 0, LOCAL_SYSTEM_SID),
                                  (0, 0x1F01FF, 0, BROKER_SID),
                                  (0, 0x1F01FF, 0, SERVICE_SID)]}}
    state = tmp_path / "broker-state"
    state.mkdir(mode=0o700)
    with pytest.raises(WindowsBrokerError) as caught:
        _journal_for(profile, identity, state, provision_generation=1)
    assert caught.value.code == "HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED"
    assert not (state / BrokerEffectClaimJournal.CLAIM_FILE).exists()
    assert not (state / BrokerEffectClaimJournal.PROVISION_FILE).exists()


def test_journal_refuses_a_world_writable_ledger_location(tmp_path):
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    identity.values["acl_override"] = {
        "broker-state": {"owner": "S-1-5-32-545", "group": LOCAL_SYSTEM_SID,
                         "dacl_present": True, "aces": [(0, 0x1F01FF, 0, "S-1-1-0")]}}
    state = tmp_path / "broker-state"
    state.mkdir(mode=0o700)
    with pytest.raises(WindowsBrokerError) as caught:
        _journal_for(profile, identity, state, provision_generation=1)
    assert caught.value.code == "HOST_BROKER_JOURNAL_ACL_NOT_RESTRICTED"


class _CapturedJournal(BrokerEffectClaimJournal):
    """Keeps the half-built journal object so a failed provisioning is inspectable.

    provision() raises out of the constructor, so without this hook a test cannot
    show that the created pair was retained and fenced instead of removed.
    """

    instance: BrokerEffectClaimJournal | None = None

    def __init__(self, *args, **kwargs):
        type(self).instance = self
        super().__init__(*args, **kwargs)


class _NoAclReaderIdentity(FakeAclIdentity):
    """An identity API that cannot read DACLs at all."""

    security_acl = None


def test_journal_refuses_a_binding_the_daemon_sid_can_replace(tmp_path):
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    identity.values["acl_override"] = {
        BrokerEffectClaimJournal.PROVISION_FILE: {
            "owner": LOCAL_SYSTEM_SID, "group": LOCAL_SYSTEM_SID, "dacl_present": True,
            "aces": [(0, 0x1F01FF, 0, LOCAL_SYSTEM_SID), (0, 0x1F01FF, 0, SERVICE_SID)]}}
    state = tmp_path / "broker-state"
    state.mkdir(mode=0o700)
    with pytest.raises(WindowsBrokerError) as caught:
        _CapturedJournal.provision(
            state_directory=str(state),
            state_directory_security_descriptor_sha256=STATE_PIN, identity_api=identity,
            profile_sha256=profile.sha256, provision_generation=1,
            allowed_writer_sids=LEDGER_WRITERS[0], forbidden_writer_sids=LEDGER_WRITERS[1])
    # The permissive binding DACL is caught after this call already created both
    # objects, so the outcome is an incomplete provisioning: the pair is retained
    # and this journal object is fenced.  Removing the two names could destroy
    # objects another creator placed there in the meantime.
    assert caught.value.code == "HOST_BROKER_JOURNAL_PROVISION_INCOMPLETE"
    journal = _CapturedJournal.instance
    assert journal._fenced is True and journal._provision_incomplete
    assert (state / BrokerEffectClaimJournal.CLAIM_FILE).exists()
    assert (state / BrokerEffectClaimJournal.PROVISION_FILE).exists()
    # A second provisioning never adopts the retained pair.
    with pytest.raises(WindowsBrokerError) as again:
        _journal_for(profile, FakeAclIdentity(profile), state, provision_generation=1)
    assert again.value.code == "HOST_BROKER_JOURNAL_ALREADY_PROVISIONED"
    # Nothing here is removable: this provisioning never pinned the binding, so it
    # cannot name the object that path denotes now.  Repairing the DACL changes a
    # property of whatever object is there, not this proof.
    with pytest.raises(WindowsBrokerError) as unconfirmed:
        journal.abandon_provisioning(confirm="yes")
    assert unconfirmed.value.code == "HOST_BROKER_JOURNAL_ABORT_UNCONFIRMED"
    assert (state / BrokerEffectClaimJournal.CLAIM_FILE).exists()
    journal._identity_api = FakeAclIdentity(profile)
    with pytest.raises(WindowsBrokerError) as unproven:
        journal.abandon_provisioning(confirm="ABANDON_INCOMPLETE_BROKER_PROVISIONING")
    assert unproven.value.code == "HOST_BROKER_JOURNAL_ABORT_UNPROVEN"
    assert journal._provision_incomplete["marker_identity"] == []
    assert (state / BrokerEffectClaimJournal.CLAIM_FILE).exists()
    assert (state / BrokerEffectClaimJournal.PROVISION_FILE).exists()
    # The retained pair is not silently cleaned up behind the operator either:
    # the same state directory still refuses a new provisioning.
    with pytest.raises(WindowsBrokerError) as still:
        _journal_for(profile, FakeAclIdentity(profile), state, provision_generation=1)
    assert still.value.code == "HOST_BROKER_JOURNAL_ALREADY_PROVISIONED"
    with pytest.raises(WindowsBrokerError) as reused:
        _journal_for(profile, FakeAclIdentity(profile), state, provision_generation=2)
    assert reused.value.code == "HOST_BROKER_JOURNAL_ALREADY_PROVISIONED"


def test_journal_abandons_only_a_pair_it_can_name_by_handle(tmp_path):
    """Teardown works exactly when this provisioning pinned both objects.

    Here the failure lands after the ledger and its binding are pinned, so the
    journal holds handle-proven identity for both, and removal runs through
    delete-retained handles rather than any pathname.
    """
    profile = _profile_with_broker()
    state = tmp_path / "broker-state"
    state.mkdir(mode=0o700)
    identity = FakeAclIdentity(profile)

    class _FailingDigest(_CapturedJournal):
        triggered = False

        def _marker_digest(self):
            if not _FailingDigest.triggered:
                _FailingDigest.triggered = True
                raise OSError("simulated binding read-back failure")
            return super()._marker_digest()

    with pytest.raises(WindowsBrokerError) as caught:
        _FailingDigest.provision(
            state_directory=str(state),
            state_directory_security_descriptor_sha256=STATE_PIN, identity_api=identity,
            profile_sha256=profile.sha256, provision_generation=1,
            allowed_writer_sids=LEDGER_WRITERS[0], forbidden_writer_sids=LEDGER_WRITERS[1])
    assert caught.value.code == "HOST_BROKER_JOURNAL_PROVISION_INCOMPLETE"
    journal = _FailingDigest.instance
    assert journal._fenced is True
    record = journal._provision_incomplete
    assert record["claim_identity"] and record["marker_identity"]
    assert isinstance(record["marker_document"], dict)
    assert (state / BrokerEffectClaimJournal.CLAIM_FILE).exists()
    assert (state / BrokerEffectClaimJournal.PROVISION_FILE).exists()
    journal.abandon_provisioning(confirm="ABANDON_INCOMPLETE_BROKER_PROVISIONING")
    # Both objects were removed through the handles whose identity was proven,
    # never by unlinking a path.
    marked = identity.values["disposition_marked"]
    assert len(marked) == 2
    assert {item[2] for item in marked} == {str(state / BrokerEffectClaimJournal.CLAIM_FILE),
                                            str(state / BrokerEffectClaimJournal.PROVISION_FILE)}
    assert not (state / BrokerEffectClaimJournal.CLAIM_FILE).exists()
    assert not (state / BrokerEffectClaimJournal.PROVISION_FILE).exists()
    assert journal._provisioning_abandoned is True
    repaired = _journal_for(profile, FakeAclIdentity(profile), state,
                            provision_generation=2)
    key = repaired.claim_key("adm-1", "wfp.create_filter", 0, "c" * 64)
    assert repaired.claim(key, admission_id="adm-1", op="wfp.create_filter",
                          step_index=0) is True
    assert repaired.state_of(key) == "CLAIMED"
    repaired.close()


def test_journal_refuses_when_the_dacl_cannot_be_read(tmp_path):
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    identity.security_acl = None
    state = tmp_path / "broker-state"
    state.mkdir(mode=0o700)
    with pytest.raises(WindowsBrokerError) as caught:
        _journal_for(profile, identity, state, provision_generation=1)
    assert caught.value.code == "HOST_BROKER_JOURNAL_ACL_UNVERIFIED"
    assert not (state / BrokerEffectClaimJournal.CLAIM_FILE).exists()


def test_journal_requires_the_pinned_writer_policy(tmp_path):
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    state = tmp_path / "broker-state"
    state.mkdir(mode=0o700)
    with pytest.raises(WindowsBrokerError) as caught:
        _journal_for(profile, identity, state, writers=((), ()))
    assert caught.value.code == "HOST_BROKER_JOURNAL_ACL_UNVERIFIED"
    with pytest.raises(WindowsBrokerError) as unbound:
        BrokerEffectClaimJournal(state_directory=str(state),
                                 state_directory_security_descriptor_sha256=STATE_PIN,
                                 identity_api=identity, profile_sha256=profile.sha256)
    assert unbound.value.code == "HOST_BROKER_JOURNAL_ACL_UNBOUND"


def test_store_authority_refuses_a_store_the_broker_can_write(tmp_path):
    profile = _profile_with_broker()
    forged = {"operations.sqlite3": {"owner": LOCAL_SYSTEM_SID, "group": LOCAL_SYSTEM_SID,
                                     "dacl_present": True,
                                     "aces": [(0, 0x1F01FF, 0, LOCAL_SYSTEM_SID),
                                              (0, 0x1F01FF, 0, SERVICE_SID),
                                              (0, 0x1F01FF, 0, BROKER_SID)]}}
    with pytest.raises(WindowsBrokerError) as caught:
        _wired_pair(tmp_path, identity_changes={"acl_override": forged})
    assert caught.value.code == "HOST_BROKER_AUTHORITY_ACL_NOT_RESTRICTED"


def test_store_dacl_widened_mid_session_fences_the_authority(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        assert pair["client"].wfp_mutation_api().create_provider(
            action=_provider_action())["provider_key"] == PROVIDER_KEY
        pair["client"].close()
        pair["identity"].values["acl_override"] = {
            "operations.sqlite3": {"owner": LOCAL_SYSTEM_SID, "group": LOCAL_SYSTEM_SID,
                                   "dacl_present": True,
                                   "aces": [(0, 0x1F01FF, 0, "S-1-1-0")]}}
        third = WindowsHostBrokerClient(
            pair["profile"], identity_api=pair["identity"],
            transport_factory=lambda: SoftwareBrokerTransport(pair["server"], BROKER_PID,
                                                              CLIENT_PID))
        third.open()
        third.note_admission(phase="APPLY", plan_sha256=pair["plan"],
                             admission_id=pair["admission"]["admission_id"])
        with pytest.raises(WindowsBrokerError) as caught:
            third.wfp_mutation_api().create_sublayer(
                action=_sublayer_action(), expected_provider_sha256=DEP)
        assert caught.value.code == "HOST_BROKER_AUTHORITY_ACL_NOT_RESTRICTED"
        assert len(pair["backend"].effects) == 1
    finally:
        _close(pair)


def test_claim_ledger_binding_object_swapped_mid_session_is_recovery(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        pair["identity"].values["identity_override"] = {
            BrokerEffectClaimJournal.PROVISION_FILE: (9, 991, 0x20, "OTHER")}
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_JOURNAL_LEDGER_LOST"
        assert caught.value.safe_retry is False
        assert pair["backend"].effects == []
    finally:
        _close(pair)
# ---------------------------------------------------------------------------
# SCM service runtime shape: the stop flag is a property, not a callable
# ---------------------------------------------------------------------------

def test_scm_runtime_stop_requested_is_a_property_the_pipe_loop_awaits():
    from comsol_mcp._windows_t037_broker import _SCM_RUNTIME_SEAL, ScmServiceRuntime

    class _BrokerStub:
        service_name = BROKER_NAME

    runtime = ScmServiceRuntime(_BrokerStub(), _SCM_RUNTIME_SEAL)
    assert isinstance(type(runtime).stop_requested, property)
    assert runtime.stop_requested is False

    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    backend = FakeBackend(profile)
    api = _native_api(accept_states=["PENDING"])
    surface = WindowsBrokerPipeServer(_server_for(profile, backend, identity), api,
                                      profile.windows_isolation.broker.pipe_name,
                                      api.security_descriptor_sha256)
    # The SCM control handler sets this same event, so the loop must observe the
    # property through a callable, exactly as service_main_for wires it.
    timer = threading.Timer(0.05, runtime._stop_event.set)
    timer.start()
    try:
        surface.serve(stop_check=lambda: bool(runtime.stop_requested))
    finally:
        timer.cancel()
    assert runtime.stop_requested is True
    # Every pending ConnectNamedPipe was cancelled and nothing was written.
    assert api.cancelled and api.written == b"" and backend.effects == []
    assert api.disconnected == [1234]


def test_serve_refuses_a_stop_flag_value_instead_of_a_callable():
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    api = _native_api(accept_states=["PENDING"])
    surface = WindowsBrokerPipeServer(_server_for(profile, FakeBackend(profile), identity), api,
                                      profile.windows_isolation.broker.pipe_name,
                                      api.security_descriptor_sha256)
    with pytest.raises(WindowsBrokerError) as caught:
        surface.serve(stop_check=False)
    assert caught.value.code == "HOST_BROKER_STOP_CHECK_INVALID"
    assert caught.value.safe_retry is False
    with pytest.raises(WindowsBrokerError) as prop:
        surface.serve(stop_check=True)
    assert prop.value.code == "HOST_BROKER_STOP_CHECK_INVALID"
    # The refusal happens before any pipe object is touched.
    assert api.cancelled == [] and api.written == b""


def test_service_main_wires_the_stop_property_as_a_callable():
    source = inspect.getsource(service_main_for)
    assert "stop_check=lambda: bool(runtime.stop_requested)" in source
    assert "stop_check=runtime.stop_requested" not in source
    # The launch authority is no longer a placeholder: the service route builds
    # exactly one store-backed birth authority and hands that same object to
    # both the wire server and the native backend, then closes it on shutdown.
    assert "launch_authority=None" not in source
    assert source.count("OperationStoreLaunchAdmissionAuthority(") == 1
    assert source.count("launch_authority=launch_authority") == 2
    assert "launch_authority.close()" in source



def test_broker_config_core_pin_covers_every_field_except_the_profile_document(tmp_path):
    document = _config_document(tmp_path)
    core = config_core_sha256(document)
    # The pinned core is the closed field set minus exactly the one looping field.
    assert set(CONFIG_CORE_FIELDS) | {"profile_document_sha256"} == set(CONFIG_CLOSED_FIELDS)
    assert "store_security_descriptor_sha256" in CONFIG_CORE_FIELDS
    assert "state_directory_security_descriptor_sha256" in CONFIG_CORE_FIELDS
    assert "receipt_channel" in CONFIG_CORE_FIELDS
    for field in CONFIG_CORE_FIELDS:
        if field not in document:
            continue  # the optional nested channel gets its own tests
        mutated = dict(document)
        if field.endswith("sha256"):
            mutated[field] = "3" * 64
        else:
            mutated[field] = str(mutated[field]) + "-moved"
        assert config_core_sha256(mutated) != core, field
    # Only the profile-document digest may move without changing the pin: that is
    # what keeps config and profile independently pinned instead of circular.
    assert config_core_sha256({**document, "profile_document_sha256": "0" * 64}) == core
    raw = json.dumps(document, sort_keys=True).encode("utf-8")
    assert hashlib.sha256(raw).hexdigest() != core
    # An added or dropped field is refused, not hashed around.
    with pytest.raises(WindowsBrokerError) as extra:
        config_core_sha256({**document, "extra": "1" * 64})
    assert extra.value.code == "HOST_BROKER_CONFIG_INVALID"
    with pytest.raises(WindowsBrokerError) as missing:
        dropped = {k: v for k, v in document.items()
                   if k != "state_directory_security_descriptor_sha256"}
        config_core_sha256(dropped)
    assert missing.value.code == "HOST_BROKER_CONFIG_INVALID"


PIPE_PREFIX = chr(92) * 2 + "." + chr(92) + "pipe" + chr(92)


def _channel_publication():
    """A closed receipt-channel publication fixture (shape-complete, not trusted).

    Values are fixture material: the loader only closed-validates this nested
    document, and the trust decision stays with the profile-pinned CORE digest.
    """
    from comsol_mcp import _windows_bootstrap_receipt_authority as ra
    return {"schema": ra.PUBLICATION_SCHEMA,
            "pipe_name": PIPE_PREFIX + "comsol-mcp-receipts-fixture",
            "verification_key_hex": "e" * 64,
            "expected_plan_sha256": "a" * 64,
            "installer_pid": 4242,
            "installer_birth_filetime_hex": format(FILETIME_EPOCH_100NS + 7_000_000_000_000, "016x"),
            "installer_image_path": BROKER_IMAGE,
            "installer_image_sha256": "c" * 64,
            "installer_image_security_sha256": "d" * 64,
            "store_path": "C:/COMSOL/receipts/ledger.jsonl",
            "parent_path": "C:/COMSOL/receipts",
            "file_name": "ledger.jsonl",
            "expected_file_id": 300, "expected_parent_file_id": 200, "volume_serial": 7722,
            "expected_owner_sid": "S-1-5-21-3-3",
            "file_sddl": "D:P(A;;GA;;;SY)(A;;GRGW;;;S-1-5-80-1-2-3-4-5)",
            "parent_sddl": "D:P(A;;GA;;;SY)(A;;GRGWGX;;;S-1-5-80-1-2-3-4-5)",
            "expected_file_sd_sha256": "1" * 64, "expected_parent_sd_sha256": "2" * 64,
            "witness_parent_path": "C:/COMSOL/witness",
            "witness_file_name": "witness.json", "witness_path": "C:/COMSOL/witness/witness.json",
            "witness_volume_serial": 7722,
            "expected_witness_parent_file_id": 201, "expected_witness_file_id": 301,
            "witness_parent_sddl": "D:P(A;;GA;;;SY)",
            "witness_file_sddl": "D:P(A;;GA;;;SY)(A;;GR;;;S-1-5-21-3-3)",
            "expected_witness_parent_sd_sha256": "3" * 64, "expected_witness_sd_sha256": "4" * 64,
            "witness_owner_sid": LOCAL_SYSTEM_SID,
            "primary_service_sid": SERVICE_SID, "actor_user_sid": "S-1-5-21-3-3"}


def test_broker_config_schema_has_exactly_one_optional_nested_field():
    assert CONFIG_OPTIONAL_FIELDS == ("receipt_channel",)
    assert set(CONFIG_REQUIRED_FIELDS) == set(CONFIG_CLOSED_FIELDS) - {"receipt_channel"}
    # The nested field is inside the pinned core exactly like the other pins.
    assert "receipt_channel" in CONFIG_CORE_FIELDS
    assert set(CONFIG_CORE_FIELDS) | {"profile_document_sha256"} == set(CONFIG_CLOSED_FIELDS)
    assert config_field_set_ok(set(CONFIG_REQUIRED_FIELDS))
    assert config_field_set_ok(set(CONFIG_CLOSED_FIELDS))
    assert not config_field_set_ok(set(CONFIG_REQUIRED_FIELDS) | {"admission_sha256"})
    assert not config_field_set_ok(set(CONFIG_REQUIRED_FIELDS) - {"schema"})


def test_broker_config_accepts_the_closed_nested_receipt_channel(tmp_path):
    document = {**_config_document(tmp_path), "receipt_channel": _channel_publication()}
    path = tmp_path / "broker-receipt.json"
    path.write_text(json.dumps(document, sort_keys=True, separators=(",", ":")),
                    encoding="utf-8")
    loaded, _raw = load_broker_config(str(path))
    assert loaded == document
    core = config_core_sha256(document)
    # Presence is itself inside the pin: identical base fields hash to a
    # different core with and without the nested channel, so the profile pin
    # decides which shape the frozen bytes must carry.
    assert core != config_core_sha256(_config_document(tmp_path))
    # A shape-valid but content-drifted nested field moves the pin, so the
    # profile-pinned core catches any re-pointed store, pipe, key or owner.
    for field, value in (("store_path", "C:/COMSOL/other/ledger.jsonl"),
                         ("verification_key_hex", "9" * 64),
                         ("pipe_name", PIPE_PREFIX + "other-receipts"),
                         ("installer_pid", 4243),
                         ("expected_file_sd_sha256", "8" * 64)):
        mutated = {**document, "receipt_channel": {**document["receipt_channel"], field: value}}
        assert config_core_sha256(mutated) != core, field


def test_broker_config_nested_channel_refuses_cycle_fields_and_malformed_shapes(tmp_path):
    document = _config_document(tmp_path)
    # The nested set is closed: pinning the profile digest, the config digest
    # or the companion intent inside the publication would close a hash loop
    # (the companion plan already covers the frozen bytes), so it is refused.
    for cycle_field in ("profile_document_sha256", "config_sha256",
                        "companion_intent_sha256", "intent_sha256"):
        hostile = {**document,
                   "receipt_channel": {**_channel_publication(), cycle_field: "2" * 64}}
        with pytest.raises(WindowsBrokerError) as refused:
            load_broker_config(_write_config(tmp_path, hostile, "cycle-" + cycle_field + ".json"))
        assert refused.value.code == "HOST_BROKER_CONFIG_INVALID", cycle_field
    for label, damage in (
            ("drop_verification_key", lambda c: c.pop("verification_key_hex")),
            ("drop_store_pin", lambda c: c.pop("expected_file_sd_sha256")),
            ("extra_pipe_field", lambda c: c.update({"pipe_sha256": "5" * 64})),
            ("wrong_schema", lambda c: c.update({"schema": "comsol-mcp.receipt-channel/2"})),
            ("pid_zero", lambda c: c.update({"installer_pid": 0})),
            ("pid_float", lambda c: c.update({"installer_pid": 4242.0})),
            ("filetime_not_hex", lambda c: c.update({"installer_birth_filetime_hex": "zz"})),
            ("negative_file_id", lambda c: c.update({"expected_file_id": -1})),
            ("empty_pipe", lambda c: c.update({"pipe_name": ""})),
            ("uppercase_sha", lambda c: c.update({"verification_key_hex": "E" * 64}))):
        channel = _channel_publication()
        damage(channel)
        hostile = {**document, "receipt_channel": channel}
        with pytest.raises(WindowsBrokerError) as refused:
            load_broker_config(_write_config(tmp_path, hostile, "damage-" + label + ".json"))
        assert refused.value.code == "HOST_BROKER_CONFIG_INVALID", label
    with pytest.raises(WindowsBrokerError) as not_object:
        load_broker_config(_write_config(tmp_path, {**document, "receipt_channel": []},
                                         "damage-not-object.json"))
    assert not_object.value.code == "HOST_BROKER_CONFIG_INVALID"


def test_broker_config_nested_duplicate_key_is_refused(tmp_path):
    document = {**_config_document(tmp_path), "receipt_channel": _channel_publication()}
    text = json.dumps(document, sort_keys=True, separators=(",", ":"))
    inner = '"installer_pid":4242'
    assert text.count(inner) == 1
    doubled = text.replace(inner, inner + ',"installer_pid":4243')
    path = tmp_path / "nested-duplicate.json"
    path.write_text(doubled, encoding="utf-8")
    with pytest.raises(WindowsBrokerError) as caught:
        load_broker_config(str(path))
    assert caught.value.code == "HOST_BROKER_CONFIG_INVALID"


def test_file_security_sha256_probe_limit_is_the_class_constant():
    # The bound is a named class constant, and the allocation never exceeds
    # exactly what the probe reported.
    limit = CtypesBrokerIdentityApi.FILE_SECURITY_MAX_BYTES
    at = _scripted_file_security_api(probe_ok=False, probe_error=122, probe_size=limit)
    assert (at.file_security_sha256(r"C:\\COMSOL\\launcher.exe")
            == at.security_descriptor_sha256)
    assert at.file_security_calls[1] == (True, limit)
    over = _scripted_file_security_api(probe_ok=False, probe_error=122, probe_size=limit + 1)
    with pytest.raises(LookupError) as caught:
        over.file_security_sha256(r"C:\\COMSOL\\launcher.exe")
    assert "size probe is unbounded" in str(caught.value)
    assert over.file_security_calls == [(False, 0)]


def test_store_descriptor_pin_drift_blocks_every_effect(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        pair["identity"].values["store_descriptor"] = "3" * 64
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_AUTHORITY_DESCRIPTOR_MISMATCH"
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_state_descriptor_pin_drift_blocks_every_effect(tmp_path):
    pair = _wired_pair(tmp_path)
    try:
        pair["identity"].values["state_descriptor"] = "3" * 64
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_JOURNAL_DESCRIPTOR_MISMATCH"
        assert pair["backend"].effects == []
    finally:
        _close(pair)

def test_client_factory_refuses_a_profile_without_the_pinned_broker():
    assert host_broker_client_for_profile(_profile()) is None


# ---------------------------------------------------------------------------
# Token and SCM native structures: real layouts, fail closed on any unread
# ---------------------------------------------------------------------------

def _status_bytes(state=4, pid=None):
    value = bytearray(SERVICE_STATUS_PROCESS_SIZE)
    value[4:8] = int(state).to_bytes(4, "little")
    value[28:32] = int(pid if pid is not None else CLIENT_PID).to_bytes(4, "little")
    return bytes(value)


def test_identity_rights_are_query_only_and_reuse_one_connection():
    assert NATIVE_SC_MANAGER_RIGHTS == SC_MANAGER_CONNECT
    # winsvc.h: query-only grant Bootstrap pins (0x20005).
    assert SERVICE_QUERY_ONLY_RIGHTS == 0x00020005
    assert SERVICE_QUERY_ONLY_RIGHTS == (0x00020000 | SERVICE_QUERY_CONFIG
                                         | SERVICE_QUERY_STATUS)
    for forbidden in (0x00000010, 0x00000020, 0x00000040, 0x00000002, 0x00010000,
                      0x00040000, 0x00080000):
        # START, STOP, PAUSE_CONTINUE, CHANGE_CONFIG, DELETE, WRITE_DAC, WRITE_OWNER
        assert not SERVICE_QUERY_ONLY_RIGHTS & forbidden, hex(forbidden)


def test_service_status_read_requests_query_status_and_info_level_zero():
    api = _FakeNativeApi(service_status=_status_bytes())
    assert api.service_running_pid(BROKER_NAME) == CLIENT_PID
    assert api.scm_requests[0] == ("manager", SC_MANAGER_CONNECT)
    assert api.scm_requests[1] == ("service", BROKER_NAME, SERVICE_QUERY_STATUS)
    assert ("status", BROKER_NAME, SERVICE_QUERY_STATUS, SC_STATUS_PROCESS_INFO) in api.scm_requests
    # The service handle closes; the SCM database handle is the one this api
    # retains, opened once with SC_MANAGER_CONNECT and reused by the next read.
    assert api.scm_requests[-1] == ("close", 4001)
    assert [item[1] for item in api.scm_requests if item[0] == "close"] == [4001]
    assert api.service_running_pid(BROKER_NAME) == CLIENT_PID
    assert [item for item in api.scm_requests if item[0] == "manager"] == [
        ("manager", SC_MANAGER_CONNECT)]


def test_service_status_reads_the_pid_at_its_own_offset_not_the_state():
    # dwCurrentState 4 also looks like a plausible PID; reading [4:8] instead of
    # [28:32] would silently accept the state as the service process id.
    api = _FakeNativeApi(service_status=_status_bytes(state=4, pid=424242))
    assert api.service_running_pid(BROKER_NAME) == 424242
    for state in (1, 2, 3, 5, 6, 7):
        stopped = _FakeNativeApi(service_status=_status_bytes(state=state, pid=424242))
        with pytest.raises(LookupError):
            stopped.service_running_pid(BROKER_NAME)


def test_service_config_buffer_limit_and_complete_readback():
    rows = {"service_type": 16, "start_type": 3, "error_control": 2,
            "command_line": DAEMON_COMMAND_LINE, "load_order_group": "group",
            "tag_id": 42, "dependencies": "dep", "start_name": "LocalSystem",
            "display_name": "Display"}
    api = _FakeNativeApi(service_config_rows=rows)
    api._recorded = []
    result = api.service_config(BROKER_NAME)
    sizes = [args[2] for name, args in api._recorded if name == "QueryServiceConfigW"]
    assert sizes == [8192]
    assert result == {"service_type": 16, "start_type": 3, "error_control": 2,
                      "service_command_line": DAEMON_COMMAND_LINE,
                      "service_command_line_sha256": hashlib.sha256(
                          DAEMON_COMMAND_LINE.encode("utf-8")).hexdigest(),
                      "image_path": DAEMON_IMAGE, "start_name": "LocalSystem",
                      "display_name": "Display", "dependencies": ["dep"],
                      "load_order_group": "group", "tag_id": 42}
    assert api.scm_requests[-1] == ("close", 4001)


def test_service_config_reads_multiple_dependencies_and_null():
    api = _FakeNativeApi(service_config_rows={"dependencies": "depA\0depB\0\0"})
    assert api.service_config(BROKER_NAME)["dependencies"] == ["depA", "depB"]
    assert _FakeNativeApi(service_config_rows={}).service_config(BROKER_NAME)["dependencies"] == []


@pytest.mark.parametrize("fault", ["outside", "unterminated", "bad_utf16"])
def test_service_config_refuses_invalid_dependency_buffer(fault):
    class Invalid(_FakeNativeApi):
        def call_QueryServiceConfigW(self, service, buffer, size, needed):
            result = super().call_QueryServiceConfigW(service, buffer, size, needed)
            config = QUERY_SERVICE_CONFIGW.from_buffer(buffer)
            if fault == "outside":
                config.lpDependencies = ctypes.addressof(buffer) + size
            elif fault == "unterminated":
                _deref(needed).value -= 2
            else:
                ctypes.memmove(config.lpDependencies, b"\x00\xd8", 2)
            return result

    api = Invalid(service_config_rows={"dependencies": "dep"})
    with pytest.raises(LookupError):
        api.service_config(BROKER_NAME)
    assert api.scm_requests[-1] == ("close", 4001)


def test_service_config_error_includes_win32_code_and_closes_service():
    class Denied(_FakeNativeApi):
        def call_QueryServiceConfigW(self, service, buffer, size, needed):
            assert size == 8192
            self.error = 5
            return 0

    api = Denied()
    with pytest.raises(LookupError, match=r"QueryServiceConfigW failed.*5"):
        api.service_config(BROKER_NAME)
    assert api.scm_requests[-1] == ("close", 4001)


def test_fake_query_service_config_enforces_rpc_limit():
    api = _FakeNativeApi()
    buffer = ctypes.create_string_buffer(8193)
    needed = ctypes.c_uint32()
    assert api.call_QueryServiceConfigW(0, buffer, len(buffer), ctypes.byref(needed)) == 0
    assert api.last_error() == 1783


def test_service_config_and_sid_type_read_the_real_structures():
    api = _FakeNativeApi(service_config_rows={
        "command_line": DAEMON_COMMAND_LINE, "start_name": "LocalSystem", "sid_type": 3})
    row = api.service_config("ComsolMCP_ControlDaemon")
    assert row["service_command_line"] == DAEMON_COMMAND_LINE
    # lpBinaryPathName is the full command line: the image is parsed out of it
    # and can never be compared equal to it.
    assert row["image_path"] == DAEMON_IMAGE
    assert row["service_command_line_sha256"] == hashlib.sha256(
        DAEMON_COMMAND_LINE.encode("utf-8")).hexdigest()
    assert api.service_sid_type("ComsolMCP_ControlDaemon") == SERVICE_SID_TYPE_RESTRICTED
    assert api.scm_requests[1] == ("service", "ComsolMCP_ControlDaemon", SERVICE_QUERY_CONFIG)
    # SERVICE_CONFIG_SERVICE_SID_INFO is the documented literal 5, not the
    # preferred-node information level 9.
    assert broker_module.SERVICE_CONFIG_SERVICE_SID_INFO == 5
    assert ("config2", "ComsolMCP_ControlDaemon", SERVICE_QUERY_CONFIG, 5) in api.scm_requests


def test_identity_api_refuses_an_unexpected_service_acl_instead_of_using_it():
    class _Api(_FakeNativeApi):
        def call_GetSecurityInfo(self, handle, object_type, mask, owner, group, dacl, sacl,
                                 descriptor):
            return 5 if self.error == 5 else 0

    denied = _Api()
    denied.error = 5
    with pytest.raises(LookupError):
        denied.service_security_sha256(BROKER_NAME)
    # The service handle is released even though the read failed, and the SCM
    # database handle is the one this api retains: opened once with
    # SC_MANAGER_CONNECT, reused by the next read, never per call.
    assert [item[0] for item in denied.scm_requests] == [
        "manager", "service", "close"]
    assert denied.scm_requests[0] == ("manager", SC_MANAGER_CONNECT)
    assert denied._scm is not None


def test_token_identity_walks_real_token_structures_and_reads_the_base_classes():
    api = _FakeNativeApi(tokens={
        1: {"kind": "sid_and_attributes", "entries": [(LOCAL_SYSTEM_SID, 7)]},
        2: {"entries": [(LOCAL_SYSTEM_SID, 7), (SERVICE_SID, 0)]},
        11: {"entries": [(SERVICE_SID, 0), (SERVICE_SID_WRITE_WELL_KNOWN, 0),
                         ("S-1-1-0", 0)]},
    })
    observed = api.process_identity(CLIENT_PID)
    # every variable-size class is probed for its size and then read; the
    # fixed-size elevation class is read once, with its own extent
    assert sorted(set(api.token_requests)) == [1, 2, 11, 20]
    assert api.token_requests == [1, 1, 2, 2, 11, 11, 20]
    assert sorted(api.token_probes) == [1, 2, 11]
    assert observed["token_elevation"] is True
    assert observed["token_user_sid"] == LOCAL_SYSTEM_SID
    assert SERVICE_SID in observed["token_group_sids"]
    assert observed["token_restricted_sids"] == [SERVICE_SID, SERVICE_SID_WRITE_WELL_KNOWN,
                                                 "S-1-1-0"]
    assert observed["token_restricted_sids_read"] is True
    assert observed["image_path"] == DAEMON_IMAGE
    assert observed["creation_epoch_ms"] == CLIENT_BIRTH


def test_token_query_that_cannot_be_read_is_refused_not_reported_empty():
    # TOKEN_GROUPS absent: no empty fallback.
    groups = _FakeNativeApi(tokens={1: {"kind": "sid_and_attributes",
                                        "entries": [(LOCAL_SYSTEM_SID, 7)]},
                                    11: {"entries": []}})
    with pytest.raises(BrokerClientUnverified) as caught:
        groups.process_identity(CLIENT_PID)
    assert "TOKEN_GROUPS" in str(caught.value)
    # TOKEN_RESTRICTED_SIDS absent: the base class must still answer.
    restricted = _FakeNativeApi(tokens={1: {"kind": "sid_and_attributes",
                                            "entries": [(LOCAL_SYSTEM_SID, 7)]},
                                        2: {"entries": [(SERVICE_SID, 0)]}})
    with pytest.raises(BrokerClientUnverified) as other:
        restricted.process_identity(CLIENT_PID)
    assert "TOKEN_RESTRICTED_SIDS" in str(other.value)
    # winnt.h TOKEN_INFORMATION_CLASS: 11 is TokenRestrictedSids; 23 is
    # TokenVirtualizationAllowed and would read the wrong structure.
    assert CtypesBrokerIdentityApi.TOKEN_RESTRICTED_SIDS == 11
    assert CtypesBrokerIdentityApi.TOKEN_GROUPS == 2
    assert CtypesBrokerIdentityApi.TOKEN_USER == 1


def test_readble_zero_count_is_the_only_proof_of_an_empty_restriction_list():
    api = _FakeNativeApi(tokens={1: {"kind": "sid_and_attributes",
                                     "entries": [(LOCAL_SYSTEM_SID, 7)]},
                                 2: {"entries": [(SERVICE_SID, 0)]},
                                 11: {"entries": [], "count_override": 0}})
    observed = api.process_identity(CLIENT_PID)
    assert observed["token_restricted_sids"] == []
    assert observed["token_restricted_sids_read"] is True


class _LocalFreeSurvivesNative(_FakeNativeApi):
    """Stand-in where LocalFree fails by its documented contract.

    LocalFree answers NULL when the block is released and the block's own
    address when the release failed.  Every conversion path must recognize
    that answer, leave the surviving allocation untouched (never a second
    release over an unknown heap state), and refuse the identity result that
    was rendered through it.
    """

    def call_LocalFree(self, pointer):
        value = getattr(pointer, "value", pointer)
        self.freed.append(int(value) if isinstance(value, int) else str(value or ""))
        return 0x112233


def test_token_identity_refuses_a_sid_string_block_that_survives_localfree():
    api = _LocalFreeSurvivesNative(tokens={
        1: {"kind": "sid_and_attributes", "entries": [(LOCAL_SYSTEM_SID, 7)]},
        2: {"entries": [(LOCAL_SYSTEM_SID, 7), (SERVICE_SID, 0)]},
        11: {"entries": []},
    })
    with pytest.raises(BrokerClientUnverified) as caught:
        api.process_identity(CLIENT_PID)
    assert "survived LocalFree" in str(caught.value)
    # TOKEN_USER's SID is the first string rendered: exactly one release was
    # attempted and nothing after it ran -- no second LocalFree over an
    # unknown heap state, and no identity dict over an uncertain read.
    assert len(api.freed) == 1
    assert api.token_requests == [1, 1]


def test_service_sid_lookup_refuses_a_surviving_string_block():
    api = _LocalFreeSurvivesNative()
    with pytest.raises(LookupError) as caught:
        api.lookup_service_sid(BROKER_NAME)
    assert "survived LocalFree" in str(caught.value)
    assert len(api.freed) == 1


def test_acl_sid_rendering_refuses_a_surviving_string_block():
    api = _LocalFreeSurvivesNative().set_acl(
        LOCAL_SYSTEM_SID, [(0, 0x1F01FF, 0, BROKER_SID)])
    with pytest.raises(LookupError) as caught:
        api.security_acl("C:\\COMSOL\\broker-state")
    assert "survived LocalFree" in str(caught.value)
    # The ACE trustee release failed: owner/group rendering never ran, and the
    # one failed release is not retried.
    assert len(api.freed) == 1


def _peer_tokens(elevation):
    # The service token the identity reader is written against, with the caller
    # choosing only how the elevation class answers.
    return {1: {"kind": "sid_and_attributes", "entries": [(LOCAL_SYSTEM_SID, 7)]},
            2: {"entries": [(LOCAL_SYSTEM_SID, 7), (SERVICE_SID, 0)]},
            11: {"entries": [(SERVICE_SID, 0), (SERVICE_SID_WRITE_WELL_KNOWN, 0)]},
            20: elevation}


def _closed_values(api):
    # CloseHandle is handed the caller's own ctypes handle object, so the
    # recorded entries only compare by identity unless the value is read out.
    return [int(getattr(item, "value", item) or 0) for item in api.closed]


def test_token_elevation_is_measured_as_its_own_dword_and_never_assumed():
    elevated = _FakeNativeApi(tokens=_peer_tokens({"value": 1}))
    lowered = _FakeNativeApi(tokens=_peer_tokens({"value": 0}))
    assert elevated.process_identity(CLIENT_PID)["token_elevation"] is True
    assert lowered.process_identity(CLIENT_PID)["token_elevation"] is False
    # winnt.h TOKEN_INFORMATION_CLASS: 20 is TokenElevation.  23 is
    # TokenVirtualizationAllowed and 25 TokenVirtualizationEnabled; both answer a
    # different structure and neither may be queried for elevation.
    assert CtypesBrokerIdentityApi.TOKEN_ELEVATION == 20
    assert set(elevated.token_requests) == {1, 2, 11, 20}
    # A fixed-size class is read once with exactly sizeof(TOKEN_ELEVATION) of
    # storage, never through a NULL-buffer size probe.
    assert elevated.token_requests.count(20) == 1
    assert 20 not in elevated.token_probes
    assert elevated.token_lengths[elevated.token_requests.index(20)] == 4
    # The read runs on the token handle the identity read opened, and that handle
    # is closed exactly once.
    assert _closed_values(elevated).count(8000) == 1


def test_token_elevation_refuses_a_wrong_extent_or_a_non_boolean_value():
    for label, spec in (("two-byte extent", {"raw": b"\x01\x00"}),
                        ("eight-byte extent", {"raw": bytes(8)}),
                        ("no extent reported", {"raw": b""}),
                        ("BOOLEAN value 2", {"raw": b"\x02\x00\x00\x00"}),
                        ("BOOLEAN value 0xffffffff", {"raw": b"\xff\xff\xff\xff"})):
        api = _FakeNativeApi(tokens=_peer_tokens(spec))
        with pytest.raises(BrokerClientUnverified) as caught:
            api.process_identity(CLIENT_PID)
        assert "TOKEN_ELEVATION" in str(caught.value), label
        assert _closed_values(api).count(8000) == 1, label


def test_an_unreadable_token_elevation_class_produces_no_elevation_claim():
    # GetTokenInformation answers ERROR_INVALID_PARAMETER for the class: the
    # identity read fails closed, and neither elevation answer is published.
    refused = _FakeNativeApi(tokens=_peer_tokens(None))
    with pytest.raises(BrokerClientUnverified) as caught:
        refused.process_identity(CLIENT_PID)
    assert "TOKEN_ELEVATION" in str(caught.value)
    assert _closed_values(refused).count(8000) == 1
    # A token handle that could not be opened at all never reaches the class.
    class _NoToken(_FakeNativeApi):
        def call_OpenProcessToken(self, handle, access, token):
            return 0

    without = _NoToken(tokens=_peer_tokens({"value": 1}))
    with pytest.raises(BrokerClientUnverified):
        without.process_identity(CLIENT_PID)
    assert 20 not in getattr(without, "token_requests", [])


def test_token_array_bounds_are_checked_before_any_pointer_is_used():
    base_tokens = {1: {"kind": "sid_and_attributes", "entries": [(LOCAL_SYSTEM_SID, 7)]},
                   2: {"entries": [(SERVICE_SID, 0)]}}

    def only_groups(spec):
        api = _FakeNativeApi(tokens={**base_tokens, 2: spec})
        with pytest.raises(BrokerClientUnverified) as caught:
            api.process_identity(CLIENT_PID)
        return str(caught.value)

    assert "leaves the returned buffer" in only_groups(
        {"entries": [(SERVICE_SID, 0)], "pointer_bias": 4096})
    assert "does not fit the returned buffer" in only_groups(
        {"entries": [(SERVICE_SID, 0)], "count_override": 64})
    assert "does not fit the returned buffer" in only_groups(
        {"entries": [(SERVICE_SID, 0)], "subauth_claim": 9})
    assert "null SID" in only_groups({"entries": [(SERVICE_SID, 0)], "null_pointer": True})


def test_a_return_length_beyond_the_allocation_is_refused_before_any_walk():
    """A ReturnLength above nSize is not a bigger structure, it is another answer.

    Every in-blob pointer and array bound below the fill is measured against the
    reported length, so a length above the buffer this reader allocated makes the
    bounds meaningless.  The read is refused before any SID is rendered.
    """
    base_tokens = {1: {"kind": "sid_and_attributes", "entries": [(LOCAL_SYSTEM_SID, 7)]},
                   2: {"entries": [(SERVICE_SID, 0)]}}

    def with_class(number, spec):
        api = _FakeNativeApi(tokens={**base_tokens, number: spec})
        with pytest.raises(BrokerClientUnverified) as caught:
            api.process_identity(CLIENT_PID)
        return api, str(caught.value)

    inflated_user, message = with_class(
        1, {"kind": "sid_and_attributes", "entries": [(LOCAL_SYSTEM_SID, 7)],
            "returned_size": 90_000})
    assert "TOKEN_USER return length 90000 exceeds the allocated" in message
    # nothing downstream trusted the inflated extent: no SID text was requested
    # and no later token class was read.
    assert getattr(inflated_user, "sid_conversions", []) == []
    assert inflated_user.token_requests == [1, 1]

    inflated_groups, message = with_class(2, {"entries": [(SERVICE_SID, 0)],
                                             "returned_size": 90_000})
    assert "TOKEN_GROUPS return length 90000 exceeds the allocated" in message
    # only TOKEN_USER (a separately bounded read) was rendered; the array walk
    # that would have dereferenced beyond the allocation never ran.
    assert len(inflated_groups.sid_conversions) == 1
    assert inflated_groups.token_requests == [1, 1, 2, 2]

    # A short report is refused through the same bound: the walk may only trust
    # the extent the kernel reported, and that extent cannot hold the array the
    # blob declares.
    truncated, message = with_class(2, {"entries": [(SERVICE_SID, 0)], "returned_size": 8})
    assert "does not fit the returned buffer" in message
    assert len(truncated.sid_conversions) == 1


class _CloseHandleRefusesNative(_FakeNativeApi):
    """Stand-in for a CloseHandle that answers FALSE.

    CloseHandle returns non-zero when the handle was released and zero when it
    was not, with the reason in the calling thread's last error.  A caller that
    drops that return value reports an unproven release as a completed one.
    """

    def call_CloseHandle(self, handle):
        self.closed.append(handle)
        self.error = 6                                  # ERROR_INVALID_HANDLE
        return 0


def test_a_refused_closehandle_retains_the_handle_and_reports_unknown():
    api = _CloseHandleRefusesNative(tokens=_peer_tokens({"value": 1}))
    handle = ctypes.c_void_p(9001)
    with pytest.raises(BrokerEffectUnknown) as caught:
        api.close_pipe(handle)
    assert caught.value.code == "HOST_BROKER_HANDLE_CLOSE_UNKNOWN"
    # An ambiguous release is never retried, and the ORIGINAL object stays
    # retained so the unproven close is nameable.
    assert caught.value.safe_retry is False
    assert len(api.unknown_close_retained) == 1
    row = api.unknown_close_retained[0]
    assert row["handle"] is handle and row["handle_value"] == 9001
    assert row["winerror"] == 6
    assert row["released"] == "UNKNOWN" and row["retried"] is False
    # one refused close is one close: the value is never handed back, because a
    # retry could release an unrelated handle that reused it meanwhile.
    assert len(api.closed) == 1


def test_a_refused_close_does_not_mask_the_failure_it_was_cleaning_up_after():
    # The token read fails and the cleanup closes cannot close either: the
    # caller still sees the read failure, while both unproven releases are
    # recorded instead of hidden or retried.
    api = _CloseHandleRefusesNative(tokens=_peer_tokens(None))
    with pytest.raises(BrokerClientUnverified) as caught:
        api.process_identity(CLIENT_PID)
    assert "TOKEN_ELEVATION" in str(caught.value)
    assert [row["handle_value"] for row in api.unknown_close_retained] == [8000,
                                                                          7000 + CLIENT_PID]
    assert all(row["released"] == "UNKNOWN" and row["retried"] is False
               for row in api.unknown_close_retained)
    assert len(api.closed) == 2


class _DescriptorFreeSurvivesNative(_FakeNativeApi):
    """Stand-in where every callee-allocated block survives LocalFree."""

    def call_LocalFree(self, pointer):
        value = getattr(pointer, "value", pointer)
        self.freed.append(int(value) if isinstance(value, int) else str(value or ""))
        return ctypes.addressof(self.descriptor_buffer)


def test_a_pipe_descriptor_that_survives_localfree_becomes_unknown_not_a_digest():
    api = _DescriptorFreeSurvivesNative()
    with pytest.raises(BrokerEffectUnknown) as caught:
        api.pipe_security_sha256(1234)
    assert caught.value.code == "HOST_BROKER_LOCAL_FREE_UNKNOWN"
    assert caught.value.safe_retry is False
    assert caught.value.cause_code == "LocalFree(pipe descriptor)"
    # the ORIGINAL allocation address is retained, with the pointer object kept
    # alive; the block is never handed to LocalFree a second time.
    assert len(api.retained_allocations) == 1
    row = api.retained_allocations[0]
    assert row["address"] == api.descriptor_address
    assert row["released"] == "UNKNOWN" and row["retried"] is False
    assert row["block"] is not None
    assert len(api.freed) == 1


def test_a_failed_free_in_cleanup_does_not_replace_the_parse_failure():
    # The descriptor parse fails inside the try, and the cleanup free fails too:
    # the caller still sees the parse refusal, with the unproven free retained
    # once and never retried.
    class _BadLengthFreeSurvives(_DescriptorFreeSurvivesNative):
        def call_GetSecurityDescriptorLength(self, descriptor):
            return 8                                    # below the self-relative minimum

    api = _BadLengthFreeSurvives()
    with pytest.raises(LookupError) as caught:
        api.pipe_security_sha256(1234)
    assert "self-relative descriptor size is unbounded" in str(caught.value)
    assert [row["label"] for row in api.retained_allocations] == ["pipe descriptor"]
    assert len(api.freed) == 1


def test_a_service_descriptor_that_survives_localfree_becomes_unknown_not_a_digest():
    api = _DescriptorFreeSurvivesNative().set_acl(
        LOCAL_SYSTEM_SID, [(0, 0x1F01FF, 0, BROKER_SID)])
    with pytest.raises(BrokerEffectUnknown) as caught:
        api.service_security_sha256(BROKER_NAME)
    assert caught.value.code == "HOST_BROKER_LOCAL_FREE_UNKNOWN"
    assert caught.value.cause_code == "LocalFree(service descriptor)"
    assert [row["label"] for row in api.retained_allocations] == ["service descriptor"]
    # the service handle is still released once, and the failed free is not
    # retried on the way out.
    assert [item[0] for item in api.scm_requests] == ["manager", "service", "close"]
    assert len(api.freed) == 1


def test_a_failed_free_on_the_getsecurityinfo_error_path_keeps_the_status_error():
    class _DeniedFreeSurvives(_DescriptorFreeSurvivesNative):
        def call_GetSecurityInfo(self, handle, object_type, mask, owner, group, dacl,
                                 sacl, descriptor):
            self.descriptor_sources = getattr(self, "descriptor_sources", set())
            _deref(descriptor).value = self.descriptor_address
            self.descriptor_sources.add(self.descriptor_address)
            return 5                                   # ERROR_ACCESS_DENIED

    api = _DeniedFreeSurvives()
    with pytest.raises(LookupError) as caught:
        api.service_security_sha256(BROKER_NAME)
    assert "GetSecurityInfo(SE_SERVICE) failed: 5" in str(caught.value)
    # the retained leak is recorded, but it does not replace the status code that
    # explains why the read failed.
    assert [row["label"] for row in api.retained_allocations] == ["service descriptor"]
    assert len(api.freed) == 1


def test_security_information_is_read_for_the_object_type_the_handle_actually_is():
    # accctrl.h SE_OBJECT_TYPE: UNKNOWN=0 FILE=1 SERVICE=2 PRINTER=3 REGISTRY_KEY=4
    # LMSHARE=5 KERNEL=6.  A named pipe is a FILE object and an OpenServiceW
    # handle is a SERVICE object; asking the kernel-object or LANSHARE parser
    # about them can succeed while describing the wrong object.
    assert (CtypesBrokerIdentityApi.SE_FILE_OBJECT, CtypesBrokerIdentityApi.SE_SERVICE
            ) == (1, 2)
    pipe_api = _FakeNativeApi()
    assert pipe_api.pipe_security_sha256(1234) == pipe_api.security_descriptor_sha256
    assert pipe_api.security_object_types == [CtypesBrokerIdentityApi.SE_FILE_OBJECT]
    service_api = _FakeNativeApi().set_acl(LOCAL_SYSTEM_SID, [(0, 0x1F01FF, 0, BROKER_SID)])
    service_api.service_security_acl(BROKER_NAME)
    assert service_api.security_object_types == [CtypesBrokerIdentityApi.SE_SERVICE]


AUTH_USERS_SID = "S-1-5-11"
OWNERS_SID = "S-1-5-32-544"
DENY_ONLY_SID = "S-1-5-21-4-4-4-1001"
SE_GROUP_MANDATORY, SE_GROUP_ENABLED_BY_DEFAULT = 0x1, 0x2
SE_GROUP_ENABLED_LOCAL, SE_GROUP_OWNER_LOCAL = 0x4, 0x8
SE_GROUP_DENY_ONLY_LOCAL = 0x10


def test_one_token_groups_read_publishes_enabled_sids_with_deny_only_excluded():
    api = _FakeNativeApi(tokens={
        1: {"kind": "sid_and_attributes", "entries": [(LOCAL_SYSTEM_SID, 7)]},
        2: {"entries": [
            (LOCAL_SYSTEM_SID, SE_GROUP_MANDATORY | SE_GROUP_ENABLED_BY_DEFAULT
                                | SE_GROUP_ENABLED_LOCAL),                    # 7: enabled
            (SERVICE_SID, SE_GROUP_ENABLED_LOCAL),                            # enabled
            (AUTH_USERS_SID, SE_GROUP_ENABLED_BY_DEFAULT),                    # not currently enabled
            (OWNERS_SID, SE_GROUP_OWNER_LOCAL),                               # owner only: not enabled
            (DENY_ONLY_SID, SE_GROUP_ENABLED_LOCAL | SE_GROUP_DENY_ONLY_LOCAL),
            # A forged/deny combination with the enabled bit set anyway is still
            # excluded: SE_GROUP_USE_FOR_DENY_ONLY can never authorize.
        ]},
        11: {"entries": [], "count_override": 0},
    })
    observed = api.process_identity(CLIENT_PID)
    # TOKEN_GROUPS is size-probed once and read exactly once: the enabled list
    # is a projection of that same measurement, never a second query whose token
    # may have moved.
    assert api.token_requests.count(2) == 2 and api.token_probes.count(2) == 1
    assert observed["token_group_sids"] == [LOCAL_SYSTEM_SID, SERVICE_SID, AUTH_USERS_SID,
                                            OWNERS_SID, DENY_ONLY_SID]
    assert observed["token_enabled_group_sids"] == [LOCAL_SYSTEM_SID, SERVICE_SID]
    assert set(observed["token_enabled_group_sids"]).issubset(observed["token_group_sids"])
    assert observed["token_group_attributes_read"] is True
    assert CtypesBrokerIdentityApi.SE_GROUP_ENABLED == SE_GROUP_ENABLED_LOCAL
    assert CtypesBrokerIdentityApi.SE_GROUP_USE_FOR_DENY_ONLY == SE_GROUP_DENY_ONLY_LOCAL


def test_a_readable_zero_count_groups_array_measures_empty_not_missing():
    api = _FakeNativeApi(tokens={
        1: {"kind": "sid_and_attributes", "entries": [(LOCAL_SYSTEM_SID, 7)]},
        2: {"entries": [], "count_override": 0},
        11: {"entries": [], "count_override": 0},
    })
    observed = api.process_identity(CLIENT_PID)
    assert observed["token_group_sids"] == []
    assert observed["token_enabled_group_sids"] == []
    # The kernel really answered with a readable count of zero, so the
    # attributes were measured; only a failed walk hides the keys.
    assert observed["token_group_attributes_read"] is True


def test_token_group_attributes_are_never_published_over_a_broken_array():
    base_tokens = {1: {"kind": "sid_and_attributes", "entries": [(LOCAL_SYSTEM_SID, 7)]},
                   11: {"entries": [], "count_override": 0}}
    broken = {
        "pointer leaves buffer": {"entries": [(SERVICE_SID, 4)], "pointer_bias": 4096},
        "count does not fit": {"entries": [(SERVICE_SID, 4)], "count_override": 64},
        "subauthority claim overruns": {"entries": [(SERVICE_SID, 4)], "subauth_claim": 9},
        "null entry pointer": {"entries": [(SERVICE_SID, 4)], "null_pointer": True},
        "body truncated": {"entries": [(SERVICE_SID, 4)], "truncate": 40},
        "count field truncated": {"entries": [(SERVICE_SID, 4)], "truncate": 50},
        "read fails": {"entries": [(SERVICE_SID, 4)], "read_error": 5},
        "size probe reports nothing": {"entries": [(SERVICE_SID, 4)], "probe_size": 0},
    }
    for label, spec in broken.items():
        api = _FakeNativeApi(tokens={**base_tokens, 2: spec})
        with pytest.raises(BrokerClientUnverified) as caught:
            api.process_identity(CLIENT_PID)
        assert "TOKEN_GROUPS" in str(caught.value), label
        # Fail closed at the source: no partial row escapes, and the enabled
        # projection therefore has no unproven array behind it.
        assert _closed_values(api).count(8000) == 1, label


def _measured_broker_identity(**changes):
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile, **changes)
    return profile, identity, identity.process_identity(BROKER_PID)


def test_self_identity_requires_a_readable_empty_restriction_list():
    profile, identity, measured = _measured_broker_identity()
    verify_broker_self_identity(api=identity, identity=profile.windows_isolation.broker,
                                measured=measured,
                                config_path=profile.windows_isolation.broker.config_path,
                                daemon_sid=SERVICE_SID)
    no_measurement = dict(measured)
    no_measurement.pop("token_restricted_sids")
    with pytest.raises(WindowsBrokerError) as unreadable:
        verify_broker_self_identity(api=identity, identity=profile.windows_isolation.broker,
                                    measured=no_measurement,
                                    config_path=profile.windows_isolation.broker.config_path,
                                    daemon_sid=SERVICE_SID)
    assert unreadable.value.code == "HOST_BROKER_SELF_RESTRICTED_SID_UNREADABLE"
    _profile, restricted, _measured = _measured_broker_identity(
        broker_restricted=[BROKER_SID, SERVICE_SID_WRITE_WELL_KNOWN])
    with pytest.raises(WindowsBrokerError) as mismatch:
        verify_broker_self_identity(api=restricted,
                                    identity=_profile.windows_isolation.broker,
                                    measured=_measured,
                                    config_path=_profile.windows_isolation.broker.config_path,
                                    daemon_sid=SERVICE_SID)
    assert mismatch.value.code == "HOST_BROKER_SELF_RESTRICTED_SID_MISMATCH"


def test_client_restriction_proof_needs_the_real_restricted_sid_set():
    profile = _profile_with_broker()
    server = _server_for(profile, FakeBackend(profile), FakeIdentityApi(profile))
    hello = {"client_pid": CLIENT_PID, "client_image": DAEMON_IMAGE,
             "client_creation_epoch_ms": CLIENT_BIRTH,
             "client_creation_filetime_hex": CLIENT_BIRTH_HEX,
             "client_nonce": new_nonce()}

    class _Blind(FakeIdentityApi):
        def process_identity(self, pid):
            row = super().process_identity(pid)
            row.pop("token_restricted_sids", None)
            return row

    blind = _server_for(profile, FakeBackend(profile), _Blind(profile))
    with pytest.raises(WindowsBrokerError) as unreadable:
        blind.verify_client(hello, CLIENT_PID)
    assert unreadable.value.code == "HOST_BROKER_CLIENT_RESTRICTED_SID_UNREADABLE"

    missing_write = _server_for(profile, FakeBackend(profile), FakeIdentityApi(
        profile, client_restricted=[SERVICE_SID]))
    with pytest.raises(WindowsBrokerError) as caught:
        missing_write.verify_client(hello, CLIENT_PID)
    assert caught.value.code == "HOST_BROKER_CLIENT_RESTRICTED_SID_MISSING"

    missing_sid = _server_for(profile, FakeBackend(profile), FakeIdentityApi(
        profile, client_restricted=[SERVICE_SID_WRITE_WELL_KNOWN]))
    with pytest.raises(WindowsBrokerError) as other:
        missing_sid.verify_client(hello, CLIENT_PID)
    assert other.value.code == "HOST_BROKER_CLIENT_RESTRICTED_SID_MISSING"

    # A token whose restriction list is readable but empty is not a RESTRICTED
    # service token, even when the SCM configuration says RESTRICTED.
    empty = _server_for(profile, FakeBackend(profile),
                        FakeIdentityApi(profile, client_restricted=[]))
    with pytest.raises(WindowsBrokerError) as third:
        empty.verify_client(hello, CLIENT_PID)
    assert third.value.code == "HOST_BROKER_CLIENT_RESTRICTED_SID_MISSING"


# ---------------------------------------------------------------------------
# Durable admission authority: store state, not wire claims
# ---------------------------------------------------------------------------

def test_internally_consistent_rewritten_plan_cannot_retarget_the_effect(tmp_path):
    """A durable plan rewritten to stay self-consistent is still refused.

    Recomputing baseline_sha256 satisfies the baseline digest recheck, so the
    only thing that can stop the rewrite is the journaled intent, which stays
    bound to the action the daemon actually committed.
    """
    pair = _wired_pair(tmp_path, verified=0)
    try:
        admission_id = pair["admission"]["admission_id"]
        row = pair["store"].db.execute(
            "SELECT baseline_json, baseline_sha256 FROM host_control_admissions"
        ).fetchone()
        forged = json.loads(row["baseline_json"])
        original = json.loads(json.dumps(forged))
        assert forged["mutation_sequence"]["steps"][0]["resource_key"] == PROVIDER_KEY
        # Retarget step 0 at a different provider while keeping the closed step
        # shape, the single shared dependency digest and the GUID encoding.
        for step in forged["mutation_sequence"]["steps"]:
            if step["step_index"] == 0:
                step["action_id"] = "act-provider-other"
                step["resource_key"] = FILTER_KEY
        digest = _store_digest(forged)
        assert digest != row["baseline_sha256"]
        pair["store"].db.execute(
            "UPDATE host_control_admissions SET baseline_json=?, baseline_sha256=?"
            " WHERE admission_id=?",
            (json.dumps(forged, sort_keys=True, separators=(",", ":")), digest,
             admission_id))
        with pytest.raises(WindowsBrokerRefusedError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_ADMISSION_JOURNAL_MISMATCH", caught.value.code
        assert pair["backend"].effects == []
        # Writing the original document back re-admits the same step, so the
        # refusal came from the rewrite rather than a one-shot fence.
        pair["store"].db.execute(
            "UPDATE host_control_admissions SET baseline_json=?, baseline_sha256=?"
            " WHERE admission_id=?",
            (json.dumps(original, sort_keys=True, separators=(",", ":")),
             row["baseline_sha256"], admission_id))
        again = pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert again == {"provider_key": PROVIDER_KEY}, again
        assert [item[0] for item in pair["backend"].effects] == ["wfp.create_provider"]
    finally:
        _close(pair)


# ---------------------------------------------------------------------------
# ctypes conformance: every argument production passes must convert through the
# prototype production declares.  A fake Python callable never checks argtypes,
# so the only offline proof is to replay the recorded arguments through a real
# ctypes function pointer.
# ---------------------------------------------------------------------------

def _prototype_for(name, signatures):
    argtypes, restype = signatures[name]
    result = restype
    if restype == LPW:
        # ctypes refuses POINTER(c_wchar) as a *callback* result type.  The
        # behaviour under test is argument conversion, which is unaffected; the
        # declared result type is proven separately by reading the returned
        # address back through POINTER(c_wchar).
        result = ctypes.c_void_p
    function = ctypes.CFUNCTYPE(result, *argtypes)(lambda *received: 0)
    function.argtypes = list(argtypes)
    return function


def _exercised_native_api():
    api = _FakeNativeApi(tokens={
        1: {"kind": "sid_and_attributes", "entries": [(LOCAL_SYSTEM_SID, 7)]},
        2: {"entries": [(LOCAL_SYSTEM_SID, 7), (SERVICE_SID, 0)]},
        11: {"entries": [(SERVICE_SID, 0), (SERVICE_SID_WRITE_WELL_KNOWN, 0)]},
    }, service_status=_status_bytes(), accept_states=["PENDING", "CONNECTED"],
        read_chunks=[],
        file_entries={r"C:\COMSOL\state\operations.sqlite3": {
            "attributes": 0x20, "volume": 7, "file_id": 80, "final": "FINAL:store"}})
    api.set_acl(LOCAL_SYSTEM_SID, [(0, 0x10000000, 0, LOCAL_SYSTEM_SID),
                                   (0, 0x00020005, 0, SERVICE_SID)])
    api._recorded = []
    observed = api.process_identity(CLIENT_PID)
    assert observed["token_restricted_sids"], observed
    assert api.lookup_service_sid(BROKER_NAME) == BROKER_SID
    assert api.service_running_pid(BROKER_NAME) == CLIENT_PID
    assert api.service_sid_type(BROKER_NAME) == SERVICE_SID_TYPE_UNRESTRICTED
    assert api.service_config(BROKER_NAME)["service_command_line"] == BROKER_COMMAND_LINE
    assert api.service_security_sha256(BROKER_NAME) == api.security_descriptor_sha256
    assert api.service_security_acl(BROKER_NAME)["owner"] == LOCAL_SYSTEM_SID
    assert api.command_line_sha256()
    broker_profile = _profile_with_broker()
    handle = api.create_pipe(broker_profile.windows_isolation.broker.pipe_name,
                             broker_pipe_sddl(broker_profile))
    assert api.pipe_security_sha256(handle) == api.security_descriptor_sha256
    assert api.pipe_client_pid(handle) == CLIENT_PID
    pinned, identity = api.open_pinned_handle(r"C:\COMSOL\state\operations.sqlite3")
    assert api.identity_from_handle(pinned) == identity
    assert api.file_security_sha256(r"C:\COMSOL\state\operations.sqlite3")
    assert api.file_identity(r"C:\COMSOL\state\operations.sqlite3")
    acl = api.security_acl(r"C:\COMSOL\state\operations.sqlite3")
    assert acl["owner"] == LOCAL_SYSTEM_SID and len(acl["aces"]) == 2, acl
    api._close_handle(pinned)
    # First accept exercises the pending/timeout branch (WaitForSingleObject +
    # CancelIoEx), the second the immediately-connected branch.
    assert api.pipe_accept(handle, 1) == "TIMEOUT"
    assert api.pipe_accept(handle, 1) == "CONNECTED"
    names = [name for name, _args in api._recorded]
    expected = ("GetCommandLineW", "QueryFullProcessImageNameW", "GetTokenInformation",
                "ConvertSidToStringSidW",
                "LookupAccountNameW", "QueryServiceStatusEx", "QueryServiceConfig2W",
                "QueryServiceConfigW", "CreateNamedPipeW",
                "ConvertStringSecurityDescriptorToSecurityDescriptorW", "GetFileSecurityW",
                "GetFinalPathNameByHandleW", "OpenSCManagerW", "GetSecurityInfo",
                "GetSecurityDescriptorControl", "GetSecurityDescriptorLength",
                "GetSecurityDescriptorOwner", "GetSecurityDescriptorDacl",
                "GetAclInformation", "GetAce", "ConnectNamedPipe",
                "WaitForSingleObject", "CancelIoEx", "CreateEventW", "CreateFileW",
                "GetFileInformationByHandle", "CloseHandle", "GetFileAttributesW")
    missing = [name for name in expected if name not in names]
    assert not missing, missing
    return api


def test_every_recorded_native_argument_converts_through_its_declared_prototype():
    signatures = {key: _Stub() for _, key, _ in NATIVE_EXPORTS}
    configure_broker_native_signatures(signatures)
    table = {name: (signatures[name].argtypes, signatures[name].restype)
             for name in NATIVE_SIGNATURE_NAMES}
    api = _exercised_native_api()
    exercised = set()
    for name, args in api._recorded:
        argtypes, _restype = table[name]
        assert len(argtypes) == len(args), (name, len(argtypes), len(args))
        _prototype_for(name, table)(*args)
        exercised.add(name)
    assert len(exercised) >= 25, sorted(exercised)


def test_declared_wchar_result_type_reads_back_from_the_returned_address():
    # GetCommandLineW answers an LPWSTR pointer and production reads it with
    # ctypes.wstring_at.  The restype therefore has to stay a raw pointer: with
    # c_wchar_p ctypes converts the result into a Python str first, and the
    # production read would then raise TypeError on the very call that decides
    # whether this process may act on its binPath at all.
    signatures = {key: _Stub() for _, key, _ in NATIVE_EXPORTS}
    configure_broker_native_signatures(signatures)
    argtypes = signatures["GetCommandLineW"].argtypes
    restype = signatures["GetCommandLineW"].restype
    assert argtypes == [] and restype == ctypes.c_void_p, (argtypes, restype)
    buffer = ctypes.create_unicode_buffer(BROKER_COMMAND_LINE)
    caller = ctypes.CFUNCTYPE(ctypes.c_void_p)(lambda: ctypes.addressof(buffer))
    address = caller()
    assert ctypes.wstring_at(address) == BROKER_COMMAND_LINE
    # the shape this pin prevents: a c_wchar_p result is converted by ctypes into a
    # Python str, which carries no address for the production wstring_at read to
    # use.  Declaring the pointer and reading the pointer are one decision.
    converted = ctypes.cast(caller(), ctypes.c_wchar_p).value
    assert isinstance(converted, str) and converted == BROKER_COMMAND_LINE
    assert not isinstance(caller(), str)


def test_a_null_command_line_answer_is_unknown_not_an_empty_command_line():
    # Reading a null pointer as "" would look exactly like a launch command that
    # lost the barrier switch, i.e. a refusal instead of an unanswerable question.
    api = _FakeNativeApi()
    answered = api._fn["GetCommandLineW"]
    api._fn["GetCommandLineW"] = lambda: 0
    with pytest.raises(BrokerEffectUnknown) as caught:
        api.command_line()
    assert caught.value.code == "HOST_BROKER_COMMAND_LINE_UNAVAILABLE"
    assert caught.value.safe_retry is False
    with pytest.raises(BrokerEffectUnknown) as again:
        api.command_line_sha256()
    assert again.value.code == "HOST_BROKER_COMMAND_LINE_UNAVAILABLE"
    # and the normal path still reads the process' own launch command
    api._fn["GetCommandLineW"] = answered
    assert api.command_line() == BROKER_COMMAND_LINE
    import hashlib
    assert (api.command_line_sha256()
            == hashlib.sha256(BROKER_COMMAND_LINE.encode("utf-8")).hexdigest())


def test_prototypes_reject_the_wrong_wchar_and_sid_pointer_shapes():
    # The same replay must fail when the call shape is the one that used to be
    # declared, otherwise the conformance test above proves nothing.
    signatures = {key: _Stub() for _, key, _ in NATIVE_EXPORTS}
    configure_broker_native_signatures(signatures)
    table = {name: (signatures[name].argtypes, signatures[name].restype)
             for name in NATIVE_SIGNATURE_NAMES}
    argtypes, restype = table["ConvertSidToStringSidW"]
    wrong = ctypes.CFUNCTYPE(restype, ctypes.c_void_p,
                             ctypes.POINTER(ctypes.c_uint16))(lambda *a: 1)
    wrong.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint16)]
    with pytest.raises(ctypes.ArgumentError):
        wrong(0, ctypes.create_unicode_buffer("x"))
    wrong2 = ctypes.CFUNCTYPE(restype, ctypes.c_void_p,
                              ctypes.POINTER(ctypes.POINTER(ctypes.c_uint16)))(lambda *a: 1)
    wrong2.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(ctypes.c_uint16))]
    with pytest.raises(ctypes.ArgumentError):
        wrong2(0, ctypes.byref(ctypes.c_wchar_p()))




# ---------------------------------------------------------------------------
# Closed-document parsing, path forms, and the SQLite URI actually opened
# ---------------------------------------------------------------------------

def _write_config(tmp_path, document, name="broker.json"):
    path = tmp_path / name
    path.write_text(json.dumps(document, sort_keys=True, separators=(",", ":")),
                    encoding="utf-8")
    return str(path)


def test_strict_json_refuses_duplicate_keys_and_every_non_finite_number():
    for text in ('{"a": 1, "a": 2}', '{"a": NaN}', '{"a": Infinity}',
                 '{"a": -Infinity}', '{"a": 1e999}', '{"a": -1e999}',
                 '{"a": {"b": 1, "b": 2}}'):
        with pytest.raises(StrictJSONError):
            strict_json_loads(text)
    assert strict_json_loads('{"a": 1.5, "b": 1e3, "c": -0.0}') == {
        "a": 1.5, "b": 1000.0, "c": -0.0}


def test_config_and_wire_frame_refuse_duplicate_keys(tmp_path):
    document = _config_document(tmp_path)
    text = json.dumps(document, sort_keys=True, separators=(",", ":"))
    # One document text that repeats a key can carry two meanings: the decoder
    # has to refuse it rather than keep the last value.
    doubled = text[:-1] + ',"schema": "' + CONFIG_SCHEMA + '"}'
    assert doubled.count('"schema"') == 2
    path = tmp_path / "broker-duplicate.json"
    path.write_text(doubled, encoding="utf-8")
    with pytest.raises(WindowsBrokerError) as config:
        load_broker_config(str(path))
    assert config.value.code == "HOST_BROKER_CONFIG_INVALID", config.value.code

    body = ('{"schema": "' + WIRE_SCHEMA + '", "type": "HELLO", "client_nonce": "n",'
            ' "client_nonce": "n", "client_pid": 1, "client_creation_epoch_ms": 1,'
            ' "client_image": "x"}').encode("utf-8")
    with pytest.raises(WindowsBrokerError) as wire:
        decode_frames(len(body).to_bytes(4, "big") + body)
    assert wire.value.code == "HOST_BROKER_FRAME_INVALID", wire.value.code


def test_config_paths_must_be_plain_absolute_local_objects(tmp_path):
    document = _config_document(tmp_path)
    bad = {"unc": "\\\\server\\share\\state.db",
           "device_namespace": "\\\\?\\C:\\state.db",
           "drive_relative": "C:state.db",
           "traversal": str(tmp_path / "state") + "/../other.db",
           "dot_component": str(tmp_path / "state") + "/./x.db",
           "alternate_data_stream": str(tmp_path / "state.db") + ":ads",
           "wildcard": str(tmp_path / "stat?") + ".db",
           "empty_component": str(tmp_path / "state") + "//x.db",
           "relative": "state.db",
           "not_a_string": 7}
    for label, value in bad.items():
        for field in ("store_path", "state_directory"):
            with pytest.raises(WindowsBrokerError) as caught:
                load_broker_config(_write_config(tmp_path, {**document, field: value}))
            assert caught.value.code == "HOST_BROKER_CONFIG_INVALID", (
                label, field, caught.value.code)
    for good in (str(tmp_path / "operations.sqlite3"), "/private/tmp/x.db",
                 "C:\\COMSOL\\state\\operations.sqlite3", "C:/COMSOL/state.db"):
        assert validate_local_absolute_path(good, "store_path") == good


def test_sqlite_uri_for_a_awkward_path_opens_only_that_object(tmp_path):
    import sqlite3
    name = "oper#ati%ons.sqlite3"
    path = tmp_path / name
    # The daemon creates the store by path; only the broker opens it, and only
    # through the escaped read-only URI.
    writer = sqlite3.connect(str(path))
    try:
        writer.execute("CREATE TABLE probe(v INTEGER)")
        writer.execute("INSERT INTO probe VALUES (7)")
        writer.commit()
    finally:
        writer.close()
    opened = sqlite3.connect(sqlite_local_uri(str(path), mode="ro",
                                              code="HOST_BROKER_PATH_INVALID"), uri=True)
    try:
        assert opened.execute("SELECT v FROM probe").fetchall() == [(7,)]
    finally:
        opened.close()

    uri = sqlite_local_uri(str(path), mode="ro", code="HOST_BROKER_PATH_INVALID")
    # A raw question mark or hash would end the filename inside the URI parser and
    # a bare percent sign would decode into something else, so none of them may
    # appear unescaped in the path component.
    assert "?" not in uri[len("file:"):-len("?mode=ro")]
    assert "#" not in uri and "%" in uri
    # A question mark in an authority path is refused outright: it is both a file
    # name wildcard and the URI parameter boundary.
    with pytest.raises(WindowsBrokerError) as question:
        sqlite_local_uri(str(tmp_path / "oper?ations.sqlite3"), mode="ro",
                         code="HOST_BROKER_PATH_INVALID")
    assert question.value.code == "HOST_BROKER_PATH_INVALID", question.value.code
    assert sqlite_local_uri("C:\\COMSOL\\state.db", mode="ro",
                            code="HOST_BROKER_PATH_INVALID") == (
        "file:C:\\COMSOL\\state.db?mode=ro")

    # The concatenation this replaces really does name a different object.
    naive = sqlite3.connect("file:" + str(path) + "?mode=ro", uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError):
            naive.execute("SELECT v FROM probe").fetchall()
    finally:
        naive.close()
    # The unescaped form opened a different object and created it, so the pinned
    # authority file and its pinned descriptor would no longer be what the broker
    # read and re-checked.
    assert (tmp_path / "oper").exists(), "the naive URI silently created another file"


# ---------------------------------------------------------------------------
# Request digest, session lifetime, and note binding
# ---------------------------------------------------------------------------

class _PayloadRewriter:
    """Keep a valid token and digest but swap the payload the server reads."""

    def __init__(self, inner, replacement):
        self._inner = inner
        self._replacement = replacement
        self.rewritten = 0

    def request(self, frame):
        frames = decode_frames(frame)
        if self.rewritten == 0 and frames and frames[0].get("type") == "REQ":
            message = dict(frames[0])
            message["payload"] = self._replacement
            self.rewritten += 1
            frame = encode_frame(message)
        return self._inner.request(frame)

    def peer_pid(self):
        return self._inner.peer_pid()

    def close(self):
        self._inner.close()


def test_server_recomputes_the_request_digest_over_the_payload_it_reads():
    profile = _profile_with_broker()
    identity = FakeIdentityApi(profile)
    backend = FakeBackend(profile)
    transport = _PayloadRewriter(
        SoftwareBrokerTransport(_server_for(profile, backend, identity), BROKER_PID,
                                CLIENT_PID), {"entries": []})
    client = WindowsHostBrokerClient(profile, identity_api=identity,
                                    transport_factory=lambda: transport)
    client.open()
    try:
        with pytest.raises(WindowsBrokerError) as caught:
            client.call("loopback.read", {})
        assert caught.value.code == "HOST_BROKER_REQUEST_SHA_MISMATCH", caught.value.code
        assert transport.rewritten == 1
        # The same unaltered read now succeeds, so the refusal came from the
        # payload swap and not from a poisoned session.
        assert client.call("loopback.read", {}) == []
        assert backend.effects == []
    finally:
        client.close()


def test_admission_note_never_survives_close_and_reopen():
    client, server, backend, _ = _pair()
    client.note_admission(phase="APPLY", plan_sha256=PLAN, admission_id="adm-bound-1")
    assert client._note is not None
    client.close()
    assert client._note is None
    client.open()
    assert client._note is None
    with pytest.raises(WindowsBrokerError) as caught:
        client.wfp_mutation_api().create_provider(action=_provider_action())
    assert caught.value.code == "HOST_BROKER_BINDING_REQUIRED", caught.value.code
    assert backend.effects == []
    client.close()


def test_closed_connection_revokes_its_session_but_not_the_durable_claims(tmp_path):
    pair = _wired_pair(tmp_path)
    client, server = pair["client"], pair["server"]
    key = client._key
    assert key in server._session_peer
    assert client.wfp_mutation_api().create_provider(action=_provider_action())
    assert key in server._session_used
    claims_before = server._journal._db.execute(
        "SELECT claim_sha256, state FROM broker_effect_claims ORDER BY claim_sha256"
    ).fetchall()
    assert claims_before, "an admitted effect must leave a durable claim"
    client.close()
    assert key not in server._session_peer
    assert key not in server._session_used

    request_sha = canonical_sha({"op": "wfp.read_provider",
                                 "payload": {"provider_key": PROVIDER_KEY}})
    stale = {"schema": WIRE_SCHEMA, "type": "REQ", "request_id": new_nonce(),
             "op": "wfp.read_provider", "phase": "OBSERVE",
             "plan_sha256": pair["profile"].sha256,
             "profile_sha256": pair["profile"].sha256, "admission_id": None,
             "request_sha256": request_sha,
             "token": request_token(key=key, request_id="unused", op="wfp.read_provider",
                                    phase="OBSERVE", plan_sha256=pair["profile"].sha256,
                                    profile_sha256=pair["profile"].sha256,
                                    admission_id=None, request_sha256=request_sha),
             "payload": {"provider_key": PROVIDER_KEY}}
    answers = server.handle_frames([stale], key)
    assert answers[0]["status"] == "REFUSED"
    assert answers[0]["code"] == "HOST_BROKER_SESSION_REQUIRED", answers[0]["code"]
    claims_after = server._journal._db.execute(
        "SELECT claim_sha256, state FROM broker_effect_claims ORDER BY claim_sha256"
    ).fetchall()
    assert claims_after == claims_before
    _close(pair)


def test_client_refuses_a_broker_peer_with_unreadable_or_nonempty_restricted_sids():
    profile = _profile_with_broker()
    identity = FakeIdentityApi(profile, broker_restricted=[BROKER_SID])
    client = WindowsHostBrokerClient(
        profile, identity_api=identity,
        transport_factory=lambda: SoftwareBrokerTransport(
            _server_for(profile, FakeBackend(profile), identity), BROKER_PID, CLIENT_PID))
    with pytest.raises(WindowsBrokerError) as nonempty:
        client.open()
    assert nonempty.value.code == "HOST_BROKER_SERVER_RESTRICTED_SID_UNEXPECTED"
    assert client._transport is None

    class _Blind(FakeIdentityApi):
        def process_identity(self, pid):
            row = super().process_identity(pid)
            if pid == BROKER_PID:
                row.pop("token_restricted_sids", None)
            return row

    blind = _Blind(profile)
    other = WindowsHostBrokerClient(
        profile, identity_api=blind,
        transport_factory=lambda: SoftwareBrokerTransport(
            _server_for(profile, FakeBackend(profile), blind), BROKER_PID, CLIENT_PID))
    with pytest.raises(WindowsBrokerError) as unreadable:
        other.open()
    assert unreadable.value.code == "HOST_BROKER_SERVER_RESTRICTED_SID_UNREADABLE"
    assert other._transport is None


def test_managed_side_never_duplicates_handles_into_the_broker():
    client, server, backend, _ = _pair()
    try:
        with pytest.raises(WindowsBrokerError) as caught:
            client.duplicate_to_broker(1234)
        assert caught.value.code == "HOST_BROKER_HANDLE_DIRECTION_REFUSED"
        with pytest.raises(WindowsBrokerError) as adapter:
            client.launch_api().duplicate_to_broker(1234)
        assert adapter.value.code == "HOST_BROKER_HANDLE_DIRECTION_REFUSED"
        assert backend.effects == []
    finally:
        client.close()


def test_launch_route_refuses_without_a_restricted_primary_token_authority():
    for authority in (None, object(), SimpleNamespace(restricted_primary_token=None)):
        with pytest.raises(ExecutionContractError) as caught:
            validate_launch_token_authority(authority)
        assert caught.value.code == "HOST_BROKER_LAUNCH_TOKEN_PROVENANCE_UNVERIFIED"


def test_pipe_read_accumulates_a_frame_split_across_many_short_reads():
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    backend = FakeBackend(profile)
    api = _native_api(accept_states=["CONNECTED"], client_pid=CLIENT_PID)
    hello = _hello_frame(profile, new_nonce())
    # Byte-mode pipes end ReadFile early on purpose; a 262144-byte frame against
    # a 65536-byte pipe buffer is the production case this stands in for.
    api.read_chunks = [hello[i:i + 7] for i in range(0, len(hello), 7)]
    assert len(api.read_chunks) > 5
    stops = iter([False, True])
    WindowsBrokerPipeServer(_server_for(profile, backend, identity), api,
                            profile.windows_isolation.broker.pipe_name,
                            api.security_descriptor_sha256).serve(stop_check=lambda: next(stops))
    responses = decode_frames(bytes(api.written))
    assert [item["type"] for item in responses] == ["ACK"], responses
    assert backend.effects == []


def test_pipe_read_stops_on_a_body_shorter_than_its_length_prefix():
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    backend = FakeBackend(profile)
    api = _native_api(accept_states=["CONNECTED"], client_pid=CLIENT_PID)
    hello = _hello_frame(profile, new_nonce())
    # The declared body never arrives: the stream breaks inside it.
    api.read_chunks = [hello[:4], hello[4:len(hello) - 9]]
    stops = iter([False, True])
    WindowsBrokerPipeServer(_server_for(profile, backend, identity), api,
                            profile.windows_isolation.broker.pipe_name,
                            api.security_descriptor_sha256).serve(stop_check=lambda: next(stops))
    assert api.written == b"", "a partial frame must never be answered as if complete"
    # The connection handler disconnects and the accept loop tears down the same
    # instance; no other pipe object is touched.
    assert set(api.disconnected) == {1234} and len(api.disconnected) == 2, api.disconnected
    assert backend.effects == []


# ---------------------------------------------------------------------------
# Overlapped I/O lifetime: nothing is released while the kernel may still write
# ---------------------------------------------------------------------------

def _cancel_api(cancel_completes):
    profile = _profile_with_broker()
    api = _native_api(accept_states=["PENDING"], client_pid=CLIENT_PID)
    api.cancel_completes = cancel_completes
    return api


def test_confirmed_cancel_releases_the_completion_event():
    api = _cancel_api(True)
    handle = api.create_pipe("pipe", broker_pipe_sddl(_profile_with_broker()))
    assert api.pipe_accept(handle, 1) == "TIMEOUT"
    assert api.cancelled == [handle]
    assert api.closed == [55555], api.closed         # exactly the one event handle
    assert api._orphaned_overlapped() == []


def test_unconfirmed_cancel_retains_event_overlapped_and_buffers():
    with _reserved_orphans() as kept:
        api = _cancel_api(False)
        handle = api.create_pipe("pipe", broker_pipe_sddl(_profile_with_broker()))
        # Never submit new I/O or close against an unconfirmed accept.
        assert api.pipe_accept(handle, 1) == "UNKNOWN"
        assert api.cancelled == [handle] and api.closed == []
        assert len(kept) == 1
        (overlapped, event), _buffers, _handle = kept[0]
        assert event == 55555 and overlapped is not None and _handle == handle
        for action in (lambda: api.pipe_read(handle, 64, 1),
                       lambda: api.pipe_write(handle, b"payload", 1),
                       lambda: api.close_pipe(handle)):
            with pytest.raises(WindowsBrokerError):
                action()
        assert api.cancelled == [handle] and api.closed == [] and len(kept) == 1


def test_cancelled_read_is_never_reported_as_end_of_stream():
    api = _cancel_api(True)
    handle = api.create_pipe("pipe", broker_pipe_sddl(_profile_with_broker()))
    # ERROR_OPERATION_ABORTED from GetOverlappedResult: the read is a transport
    # failure, not a clean end of stream that _read_exact could treat as a frame.
    api.read_chunks = [b"abcd"]
    api.overlapped_result = 0
    api.error = 995
    assert api.pipe_read(handle, 32, 1) is None


def test_pinned_object_ancestors_may_not_be_reparse_points():
    api = _native_api(store_path=Path(r"C:\COMSOL\state\operations.sqlite3"))
    api.ancestor_attributes = {r"C:\COMSOL": FILE_ATTRIBUTE_DIRECTORY,
                               r"C:\COMSOL\state": (FILE_ATTRIBUTE_DIRECTORY
                                                    | FILE_ATTRIBUTE_REPARSE_POINT)}
    with pytest.raises(LookupError) as caught:
        api.open_pinned_handle(r"C:\COMSOL\state\operations.sqlite3")
    assert "reparse point" in str(caught.value), caught.value
    # Nothing was opened for the junction chain: the pin refuses before CreateFileW
    # would follow it.
    assert api.opened == []


def test_unreadable_pinned_object_ancestor_fails_closed():
    api = _native_api(store_path=Path(r"C:\COMSOL\state\operations.sqlite3"))
    api.ancestor_attributes = None
    with pytest.raises(LookupError) as caught:
        api.open_pinned_handle(r"C:\COMSOL\state\operations.sqlite3")
    assert "GetFileAttributesW" in str(caught.value), caught.value
    assert api.opened == []


def test_plain_ancestor_chain_pins_the_leaf_object():
    api = _native_api(store_path=Path(r"C:\COMSOL\state\operations.sqlite3"))
    api.ancestor_attributes = {"C:\\": FILE_ATTRIBUTE_DIRECTORY,
                               r"C:\COMSOL": FILE_ATTRIBUTE_DIRECTORY,
                               r"C:\COMSOL\state": FILE_ATTRIBUTE_DIRECTORY}
    handle, identity = api.open_pinned_handle(r"C:\COMSOL\state\operations.sqlite3")
    assert identity[3] == "FINAL:store" and api.identity_from_handle(handle) == identity
    assert api.opened[0]["share"] == PINNED_FILE_SHARE
    assert not api.opened[0]["share"] & FILE_SHARE_DELETE
    api.close_pinned_handle(handle)


def test_server_refuses_a_peer_that_is_the_server_or_worker_image_not_the_launcher():
    # launch_images also names the COMSOL server and worker binaries; only the
    # single launcher row is the ControlDaemon service identity.
    for label, image, sha in (("server", SERVER_PATH, "e" * 64),
                              ("worker", r"C:\COMSOL\java.exe", "1" * 64)):
        with pytest.raises(WindowsBrokerError) as caught:
            _pair(identity_changes={"client_image": image, "client_image_sha": sha})
        assert caught.value.code == "HOST_BROKER_CLIENT_IMAGE_NOT_LAUNCHER", (
            label, caught.value.code)


# The exactly-one-launcher branch inside verify_client is defence in depth:
# validate_profile already refuses a profile that does not bind exactly one
# launcher, server and worker role, so a doubled launcher row never reaches the
# broker.  The reachable confusion - the COMSOL server or worker image standing
# in for the launcher - is covered by the test above.



# ---------------------------------------------------------------------------
# Admitted-sequence bounds, plan/group closure, birth precision and close fences
# ---------------------------------------------------------------------------

SEQUENCE2 = "comsol-mcp.host-control-mutation-sequence/2"
SEQUENCE3 = "comsol-mcp.host-control-mutation-sequence/3"


def _guid(index: int) -> str:
    import uuid
    return "{" + str(uuid.UUID(int=index)).upper() + "}"


def _seq_step(index: int, kind: str, phase: str, key: str, dependency: str) -> dict:
    return {"step_index": index, "action_id": "action-" + str(index),
            "resource_kind": kind, "resource_key": key,
            "identity_sha256": hashlib.sha256(("id" + str(index)).encode("utf-8")).hexdigest(),
            "dependency_sha256": dependency,
            "expected_resource_sha256": (
                None if phase == "APPLY"
                else hashlib.sha256(("ex" + str(index)).encode("utf-8")).hexdigest())}


def _sequence_documents(schema: str, phase: str, kinds: list) -> tuple:
    dependency = "1" * 64
    steps = [_seq_step(index, kind, phase, _guid(index), dependency)
             for index, kind in enumerate(kinds)]
    return ({"phase": phase, "plan_sha256": PLAN},
            {"mutation_sequence": {"schema": schema, "phase": phase,
                                   "plan_sha256": PLAN, "steps": steps}})


def _wfp_kinds(count: int) -> list:
    return ["wfp_provider", "wfp_sublayer"] + ["wfp_filter"] * (count - 2)


def test_wfp_sequence_bounds_follow_the_stored_plan_schema(tmp_path):
    """sequence/2 is 2-3 steps; sequence/3 is the store's 6..4098 group.

    The broker used to compare one length against a sample set, which refused
    every legal owned group of 6..4097 steps while still accepting a four-step
    sequence/2.  The bounds are re-derived per schema, at both edges, at a middle
    value and one step outside each edge, in both phase orders.
    """
    pair = _wired_pair(tmp_path)
    authority = pair["authority"]

    def accepted(schema, phase, kinds):
        row, baseline = _sequence_documents(schema, phase, kinds)
        return [step["resource_kind"] for step in authority._verify_sequence(row, baseline)]

    def refused(schema, phase, kinds):
        row, baseline = _sequence_documents(schema, phase, kinds)
        with pytest.raises(WindowsBrokerError) as caught:
            authority._verify_sequence(row, baseline)
        assert caught.value.code == "HOST_BROKER_ADMISSION_SEQUENCE_INVALID", caught.value.code

    try:
        assert accepted(SEQUENCE2, "APPLY", _wfp_kinds(2)) == _wfp_kinds(2)
        assert accepted(SEQUENCE2, "APPLY", _wfp_kinds(3)) == _wfp_kinds(3)
        refused(SEQUENCE2, "APPLY", ["wfp_provider", "wfp_sublayer", "wfp_filter",
                                     "wfp_filter"])
        refused(SEQUENCE2, "APPLY", ["wfp_provider"])
        for count in (6, 700, 4097, 4098):
            assert len(accepted(SEQUENCE3, "APPLY", _wfp_kinds(count))) == count
        refused(SEQUENCE3, "APPLY", _wfp_kinds(5))
        # 4099 also breaks the store's outer bound; either way nothing dispatches.
        refused(SEQUENCE3, "APPLY", _wfp_kinds(4099))
        # The phase decides the dependency order: the same rows are only legal reversed.
        assert accepted(SEQUENCE2, "RESTORE", list(reversed(_wfp_kinds(3)))) == (
            list(reversed(_wfp_kinds(3))))
        refused(SEQUENCE2, "RESTORE", _wfp_kinds(3))
        assert accepted(SEQUENCE3, "RESTORE", list(reversed(_wfp_kinds(6)))) == (
            list(reversed(_wfp_kinds(6))))
        refused(SEQUENCE2, "APPLY", ["wfp_sublayer", "wfp_provider"])
        refused(SEQUENCE3, "APPLY", _wfp_kinds(6)[::-1][:2] + _wfp_kinds(6)[2:])
    finally:
        _close(pair)


def test_single_filter_sequence_binds_its_existing_provider_and_sublayer(tmp_path):
    """sequence/11 is exactly one filter step against the persisted existing pair."""
    pair = _wired_pair(tmp_path)
    authority = pair["authority"]
    provider_row = {"provider_key": PROVIDER_KEY, "name": "existing-provider"}
    sublayer_row = {"sublayer_key": SUBLAYER_KEY, "name": "existing-sublayer"}
    dependency = _store_digest({"provider": provider_row, "sublayer": sublayer_row})
    row = {"phase": "APPLY", "plan_sha256": PLAN}

    def baseline_for(steps, dependency_value=dependency):
        return {"mutation_sequence": {"schema": SINGLE_FILTER_SEQUENCE_SCHEMA,
                                      "phase": "APPLY", "plan_sha256": PLAN, "steps": steps},
                "provider": provider_row, "sublayer": sublayer_row,
                "dependency_sha256": dependency_value}

    one = [_seq_step(0, "wfp_filter", "APPLY", _guid(9), dependency)]
    try:
        assert [step["resource_kind"] for step in
                authority._verify_sequence(row, baseline_for(one))] == ["wfp_filter"]
        with pytest.raises(WindowsBrokerError) as second:
            authority._verify_sequence(row, baseline_for(
                one + [_seq_step(1, "wfp_filter", "APPLY", _guid(10), dependency)]))
        assert second.value.code == "HOST_BROKER_ADMISSION_SEQUENCE_INVALID", second.value.code
        with pytest.raises(WindowsBrokerError) as create:
            authority._verify_sequence(row, baseline_for(
                [_seq_step(0, "wfp_provider", "APPLY", PROVIDER_KEY, dependency)]))
        assert create.value.code == "HOST_BROKER_ADMISSION_SEQUENCE_INVALID", create.value.code
        # A dependency digest that does not recompute from the persisted rows names a
        # provider/sublayer pair nobody ever observed.
        with pytest.raises(WindowsBrokerError) as drift:
            authority._verify_sequence(row, baseline_for(one, "2" * 64))
        assert drift.value.code == "HOST_BROKER_ADMISSION_SEQUENCE_INVALID", drift.value.code
    finally:
        _close(pair)


def _group_plan_for_broker(profile):
    """A genuine approved filter-group plan bound to this exact broker profile."""
    from comsol_mcp import _windows_filter_group as group
    import uuid
    isolation = profile.windows_isolation
    seed = isolation.wfp_grants[0]
    grants = []
    for index, (key, (direction, family, layer)) in enumerate(group.LAYERS.items()):
        role = "server" if index % 2 == 0 else "worker"
        image = next(item for item in profile.launch_images if item.role == role)
        grants.append(replace(
            seed, role=role, application_path=image.path, direction=direction, layer=layer,
            layer_key=key, address_family=family, protocol=6 if index < 2 else 17,
            local_addresses=("127.0.0.1/32",) if family == "IPV4" else ("::1/128",),
            remote_addresses=("127.0.0.1/32",) if family == "IPV4" else ("::1/128",),
            local_ports=(4000 + index,), remote_ports=(5000 + index,)))
    keys = tuple("{" + str(uuid.UUID(int=1000 + index)).upper() + "}"
                 for index in range(4 + len(grants)))
    scoped = replace(profile, windows_isolation=replace(
        isolation, wfp_grants=tuple(grants), wfp_filter_keys=keys))
    parents = resources.validate_host_change_plan(
        _provider_sublayer_plan(scoped))["change_manifest"]
    members = []
    group_id = "{" + str(uuid.UUID(int=900)).upper() + "}"
    for index, key in enumerate(group.LAYERS):
        direction, family, _layer = group.LAYERS[key]
        members.append({"schema": group.SCHEMA, "group_id": group_id, "group_sha256": "0" * 64,
                        "filter_key": keys[index], "provider_key": isolation.wfp_provider_key,
                        "sublayer_key": isolation.wfp_sublayer_key, "action": "BLOCK",
                        "weight": 10, "flags": 1, "layer_key": key, "direction": direction,
                        "address_family": family, "principal_sid": isolation.appcontainer_sid,
                        "grant_sha256": None})
    for index, grant in enumerate(grants):
        members.append({**members[index], "filter_key": keys[4 + index], "action": "PERMIT",
                        "weight": 100 + index, "grant_sha256": group.digest(grant.as_dict())})
    fingerprint = group.group_fingerprint(scoped, members)
    for member in members:
        member["group_sha256"] = fingerprint
    actions = [{field: item[field] for field in
                ["action_id", "resource_kind", "resource_name", "operation", "desired"]}
               for item in parents]
    actions += [{"action_id": "filter-" + str(index), "resource_kind": "wfp_filter",
                 "resource_name": "filter-" + str(index), "operation": "CREATE",
                 "desired": member} for index, member in enumerate(members)]
    for item in actions:
        item.update(baseline_identity=None, baseline_sha256=None, backup_path=None,
                    backup_sha256=None)
    return scoped, resources.build_host_change_plan(scoped, change_manifest=actions,
                                                    operator_inputs={})


def test_a_group_member_action_must_carry_the_admitted_group_plan(tmp_path):
    """The wire may not supply its own filter-group payload.

    The plan, the group and every derived action come from the production
    normalizer over a genuine approved group plan bound to this broker profile, so
    the honest action passing is a real closed chain and not a fixture tautology.
    """
    scoped, plan = _group_plan_for_broker(_profile_with_broker())
    store = OperationStore(tmp_path / "operations.sqlite3")
    identity = FakeAclIdentity(scoped)
    identity.values["store_descriptor"] = STORE_PIN
    authority = OperationStoreAdmissionAuthority(
        scoped, store_path=str(store.path), store_security_descriptor_sha256=STORE_PIN,
        identity_api=identity, allowed_writer_sids=STORE_WRITERS[0],
        forbidden_writer_sids=STORE_WRITERS[1])
    try:
        actions = list(_normalize_supported_actions(plan, scoped)[1])
        assert actions[0].get("group_plan_payload"), "the normalizer must bind the group"
        dependency = _store_digest({"provider": dict(actions[0]["expected_resource"]),
                                   "sublayer": dict(actions[1]["expected_resource"])})
        steps = [{"step_index": index, "action_id": action["action_id"],
                  "resource_kind": action["resource_kind"],
                  "resource_key": action["resource_key"],
                  "identity_sha256": action["desired_identity_sha256"],
                  "dependency_sha256": dependency, "expected_resource_sha256": None}
                 for index, action in enumerate(actions)]
        row = {"phase": "APPLY", "plan_sha256": plan.sha256, "source_plan_sha256": None}
        baseline = {
            "mutation_sequence": {"schema": SEQUENCE3, "phase": "APPLY",
                                  "plan_sha256": plan.sha256, "steps": steps},
            "broker_authority_plan": {"payload_json": plan.payload_json,
                                      "sha256": plan.sha256},
            "filter_group_plan": actions[0]["group_plan_payload"]}
        index = next(position for position, action in enumerate(actions)
                     if action["resource_kind"] == "wfp_filter")
        pending = {"step_index": index}
        honest = dict(actions[index])
        authority._verify_plan_action(row, baseline, steps, pending, {"action": honest})

        def refused(action, code="HOST_BROKER_ACTION_UNBOUND"):
            with pytest.raises(WindowsBrokerError) as caught:
                authority._verify_plan_action(row, baseline, steps, pending, {"action": action})
            assert caught.value.code == code, caught.value.code

        forged = dict(honest)
        forged["group_plan_payload"] = {
            **honest["group_plan_payload"],
            "change_manifest": honest["group_plan_payload"]["change_manifest"][:-1]}
        refused(forged)
        dropped = {key: value for key, value in honest.items() if key != "group_plan_payload"}
        refused(dropped)
        # A group payload that no longer binds this profile is not the admitted one.
        foreign = dict(honest)
        foreign["group_plan_payload"] = {**honest["group_plan_payload"],
                                         "profile_sha256": "0" * 64}
        refused(foreign)
        for field, value in (("grant", {**honest["grant"], "action": "PERMIT"}),
                             ("desired", {**honest["desired"], "weight": 11}),
                             ("resource_key", _guid(4242))):
            tampered = dict(honest)
            tampered[field] = value
            refused(tampered)
        if "ownership_guid" in honest:
            tampered = dict(honest)
            tampered["ownership_guid"] = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
            refused(tampered)
        refused({"action_id": honest["action_id"]})
    finally:
        authority.close()
        store.close()


def test_a_client_pid_recycled_one_tick_in_the_same_millisecond_cannot_mutate(tmp_path):
    """The daemon PID reused with a one-tick newer birth is refused before any effect.

    The truncated millisecond birth would describe both processes identically; the
    raw 100ns creation FILETIME is what separates them.
    """
    pair = _wired_pair(tmp_path)
    try:
        assert (CLIENT_FILETIME + 1) // 10_000 == CLIENT_FILETIME // 10_000
        assert filetime_to_hex(CLIENT_FILETIME + 1) != filetime_to_hex(CLIENT_FILETIME)
        pair["identity"].values["client_filetime"] = CLIENT_FILETIME + 1
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_CLIENT_BIRTH_FORGED", caught.value.code
        assert pair["backend"].effects == []
        with pytest.raises(WindowsBrokerError) as again:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert again.value.code == "HOST_BROKER_CLIENT_BIRTH_FORGED", again.value.code
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_a_broker_pid_recycled_one_tick_in_the_same_millisecond_cannot_serve(tmp_path):
    """The client re-proves the broker peer per request, so a one-tick reuse blocks
    the request before it is even written to the pipe."""
    pair = _wired_pair(tmp_path)
    try:
        assert (BROKER_FILETIME + 1) // 10_000 == BROKER_FILETIME // 10_000
        pair["identity"].values["broker_filetime"] = BROKER_FILETIME + 1
        with pytest.raises(WindowsBrokerError) as caught:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert caught.value.code == "HOST_BROKER_SERVER_BIRTH_FORGED", caught.value.code
        assert pair["client"]._poisoned is True
        with pytest.raises(WindowsBrokerError) as again:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert again.value.code == "HOST_BROKER_SESSION_REQUIRED", again.value.code
        assert pair["backend"].effects == []
    finally:
        _close(pair)


def test_the_broker_refuses_its_own_service_restart_one_tick_inside_the_millisecond():
    """A same-PID broker restart is caught by the full-precision self birth re-read."""
    client, server, backend, identity = _pair()
    try:
        peers = list(server._session_peer.values())
        assert len(peers) == 1
        identity.values["broker_filetime"] = BROKER_FILETIME + 1
        with pytest.raises(WindowsBrokerError) as caught:
            server._reverify_peer(dict(peers[0]))
        assert caught.value.code == "HOST_BROKER_SELF_SERVICE_DRIFT", caught.value.code
        assert backend.effects == []
        client.close()
    except BaseException:
        client.close()
        raise


class _UnclosableTransport(SoftwareBrokerTransport):
    """Delivers frames, then fails its close: the handle outcome is unknown."""

    def close(self):
        raise OSError("simulated pipe close failure")


def test_an_unconfirmed_transport_close_fences_the_client_against_a_new_session():
    profile = _profile_with_broker()
    identity = FakeIdentityApi(profile)
    server = _server_for(profile, FakeBackend(profile), identity)
    client = WindowsHostBrokerClient(
        profile, identity_api=identity,
        transport_factory=lambda: _UnclosableTransport(server, BROKER_PID, CLIENT_PID))
    client.open()
    with pytest.raises(WindowsBrokerError) as caught:
        client.close()
    assert caught.value.code == "HOST_BROKER_IPC_CLOSE_UNKNOWN", caught.value.code
    assert client._close_unknown is not None and len(client._close_unconfirmed) == 1
    with pytest.raises(WindowsBrokerError) as again:
        client.close()
    assert again.value.code == "HOST_BROKER_IPC_CLOSE_UNKNOWN", again.value.code
    assert len(client._close_unconfirmed) == 1, "a possibly live handle is never closed twice"
    with pytest.raises(WindowsBrokerError) as reopen:
        client.open()
    assert reopen.value.code == "HOST_BROKER_IPC_CLOSE_UNKNOWN", reopen.value.code
    assert client._transport is None


def test_a_failed_open_with_an_uncertain_cleanup_cannot_be_retried():
    class _DeadTransport(SoftwareBrokerTransport):
        def request(self, frame):
            raise ConnectionError("the pipe died before the ack")

        def close(self):
            raise OSError("simulated pipe close failure")

    profile = _profile_with_broker()
    identity = FakeIdentityApi(profile)
    server = _server_for(profile, FakeBackend(profile), identity)
    client = WindowsHostBrokerClient(
        profile, identity_api=identity,
        transport_factory=lambda: _DeadTransport(server, BROKER_PID, CLIENT_PID))
    with pytest.raises(ConnectionError):
        client.open()
    assert client._close_unknown is not None and len(client._close_unconfirmed) == 1
    with pytest.raises(WindowsBrokerError) as retry:
        client.open()
    assert retry.value.code == "HOST_BROKER_IPC_CLOSE_UNKNOWN", retry.value.code


def test_a_failed_store_handle_close_fences_the_authority_without_a_second_close(tmp_path):
    pair = _wired_pair(tmp_path)
    pair["identity"].values["close_pinned_fails"] = True
    try:
        with pytest.raises(WindowsBrokerError) as caught:
            pair["authority"].close()
        assert caught.value.code == "HOST_BROKER_STORE_CLOSE_UNKNOWN", caught.value.code
        assert pair["authority"]._pinned_handle is not None, "the handle stays owned"
        assert pair["authority"]._close_unknown is True
        with pytest.raises(WindowsBrokerError) as again:
            pair["authority"].close()
        assert again.value.code == "HOST_BROKER_STORE_CLOSE_UNKNOWN", again.value.code
        # Repairing the fake close hook must not unlock a second close of a handle
        # whose disposition this process can no longer account for.
        pair["identity"].values["close_pinned_fails"] = False
        with pytest.raises(WindowsBrokerError) as still:
            pair["authority"].close()
        assert still.value.code == "HOST_BROKER_STORE_CLOSE_UNKNOWN", still.value.code
        # The fence is about handle ownership: the authority keeps the handle it
        # already owns and never re-pins a second object in its place, so a later
        # close attempt is refused even after the fake close hook stops failing.
    finally:
        pair["identity"].values["close_pinned_fails"] = False
        pair["authority"]._pinned_handle = None
        pair["client"].close()
        pair["provider"].close()
        pair["journal"].close()
        pair["store"].close()


def test_a_failed_journal_close_keeps_the_ledger_connection_owned(tmp_path):
    pair = _wired_pair(tmp_path)
    pair["identity"].values["close_pinned_fails"] = True
    try:
        with pytest.raises(WindowsBrokerError) as caught:
            pair["journal"].close()
        assert caught.value.code == "HOST_BROKER_JOURNAL_CLOSE_UNKNOWN", caught.value.code
        assert pair["journal"]._db is not None, "the ledger connection is not dropped"
        assert pair["journal"]._pinned_handle is not None
        with pytest.raises(WindowsBrokerError) as again:
            pair["journal"].close()
        assert again.value.code == "HOST_BROKER_JOURNAL_CLOSE_UNKNOWN", again.value.code
    finally:
        pair["identity"].values["close_pinned_fails"] = False
        # This fixture, not the fenced object, releases the connection it opened;
        # the journal object itself must never retry a close whose outcome is unknown.
        pair["journal"]._db.close()
        pair["journal"]._db = None
        pair["client"].close()
        pair["provider"].close()
        pair["authority"].close()
        pair["store"].close()


def test_a_short_binding_write_retains_the_partial_object_and_fences_provisioning(tmp_path):
    """os.write may return a short count; a truncated binding is never replaced."""
    from unittest import mock
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    state = tmp_path / "broker-state"
    state.mkdir(mode=0o700)
    real_write = os.write
    attempts = []
    target = []

    def truncated_write(descriptor, data):
        # Only the ledger binding write is shorted; every other write is real.  The
        # target is chosen by its first payload chunk and then followed by descriptor,
        # because the continuation chunk carries no marker of its own.
        if not target and data.startswith(b'{"claim_file"'):
            target.append(descriptor)
        if descriptor not in target:
            return real_write(descriptor, data)
        if not attempts:
            attempts.append(1)
            return real_write(descriptor, data[:8])
        return 0

    with mock.patch("os.write", truncated_write):
        with pytest.raises(WindowsBrokerError) as caught:
            _journal_for(profile, identity, state, provision_generation=1)
    assert caught.value.code == "HOST_BROKER_JOURNAL_PROVISION_INCOMPLETE", caught.value.code
    assert getattr(caught.value.__cause__, "code", None) == "HOST_BROKER_JOURNAL_UNAVAILABLE"
    assert len(attempts) == 1, "the short write is attempted once and nobody repairs it behind the fence"
    binding = state / BrokerEffectClaimJournal.PROVISION_FILE
    assert binding.exists() and len(binding.read_bytes()) == 8
    assert (state / BrokerEffectClaimJournal.CLAIM_FILE).exists()
    with pytest.raises(WindowsBrokerError) as again:
        _journal_for(profile, FakeAclIdentity(profile), state, provision_generation=1)
    assert again.value.code == "HOST_BROKER_JOURNAL_ALREADY_PROVISIONED", again.value.code


def test_a_ledger_descriptor_drift_fences_the_journal_even_after_it_is_restored(tmp_path):
    """A WindowsBrokerError inside the re-check fences permanently."""
    pair = _wired_pair(tmp_path)
    try:
        assert pair["client"].wfp_mutation_api().create_provider(
            action=_provider_action())["provider_key"] == PROVIDER_KEY
        pair["identity"].values["state_descriptor"] = "3" * 64
        with pytest.raises(WindowsBrokerError) as drift:
            pair["journal"]._recheck()
        assert drift.value.code == "HOST_BROKER_JOURNAL_DESCRIPTOR_MISMATCH", drift.value.code
        assert pair["journal"]._fenced is True
        pair["identity"].values["state_descriptor"] = STATE_PIN
        with pytest.raises(WindowsBrokerError) as still:
            pair["journal"]._recheck()
        assert still.value.code == "HOST_BROKER_JOURNAL_LEDGER_LOST", still.value.code
        with pytest.raises(WindowsBrokerError) as refused:
            pair["client"].wfp_mutation_api().create_provider(action=_provider_action())
        assert refused.value.code in {"HOST_BROKER_JOURNAL_LEDGER_LOST",
                                      "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED"}, refused.value.code
        assert [kind for kind, _ in pair["backend"].effects] == ["wfp.create_provider"]
    finally:
        _close(pair)


# ---------------------------------------------------------------------------
# Overlapped I/O lifetime and named-pipe teardown: an unproven in-flight
# operation keeps its buffers alive without any live API object, and an
# unproven disconnect is never re-attempted or silently reused.
# ---------------------------------------------------------------------------

class _reserved_orphans:
    """Isolate the process-level orphan reserve AND its fence for one test."""

    def __enter__(self):
        self._saved = list(broker_module._ORPHANED_OVERLAPPED)
        self._saved_fenced = broker_module._ORPHAN_FENCED
        broker_module._ORPHANED_OVERLAPPED.clear()
        broker_module._ORPHAN_FENCED = False
        return broker_module._ORPHANED_OVERLAPPED

    def __exit__(self, *exc_info):
        broker_module._ORPHANED_OVERLAPPED[:] = self._saved
        broker_module._ORPHAN_FENCED = self._saved_fenced
        return False


def test_an_unproven_orphan_outlives_the_identity_api_that_created_it():
    with _reserved_orphans() as kept:
        api = _cancel_api(False)
        handle = api.create_pipe("pipe", broker_pipe_sddl(_profile_with_broker()))
        assert api.pipe_accept(handle, 1) == "UNKNOWN"
        # Retention is process-level: the list the API hands out is the module
        # object, not state that dies with the API instance.
        assert api._orphaned_overlapped() is kept
        assert len(kept) == 1, kept
        reference = weakref.ref(api)
        del api
        gc.collect()
        assert reference() is None, "the identity API must be collectable"
        # service_main has released the API, yet a cancelled ConnectNamedPipe
        # may still write here: the objects stay alive until process exit.
        assert len(kept) == 1, kept
        (overlapped, event), _buffers, kept_handle = kept[0]
        assert isinstance(overlapped, CtypesBrokerIdentityApi._OVERLAPPED)
        assert ctypes.addressof(overlapped) and event == 55555
        assert kept_handle == handle


def test_failed_accept_wait_is_unknown_even_if_cancel_later_confirms():
    with _reserved_orphans():
        api = _cancel_api(True)
        original_wait = api._fn["WaitForSingleObject"]
        first = [True]

        def wait(handle, timeout):
            if first.pop() if first else False:
                return 0xFFFFFFFF  # WAIT_FAILED, not WAIT_TIMEOUT
            return original_wait(handle, timeout)

        api._fn["WaitForSingleObject"] = wait
        handle = api.create_pipe("pipe", broker_pipe_sddl(_profile_with_broker()))
        assert api.pipe_accept(handle, 1) == "UNKNOWN"


def test_unconfirmed_read_fences_the_pipe_and_its_handle():
    with _reserved_orphans() as kept:
        api = _cancel_api(False)
        handle = api.create_pipe("pipe", broker_pipe_sddl(_profile_with_broker()))
        api.pending_io = True
        assert api.pipe_read(handle, 64, 1) is None
        assert len(kept) == 1
        _pair, (buffer, counter), kept_handle = kept[0]
        assert kept_handle == handle and ctypes.sizeof(buffer) >= 64 and ctypes.sizeof(counter) == 4
        assert ctypes.addressof(buffer) and ctypes.addressof(counter)
        with pytest.raises(WindowsBrokerError):
            api.pipe_write(handle, b"must-not-send", 1)
        with pytest.raises(WindowsBrokerError):
            api.close_pipe(handle)
        assert api.cancelled == [handle] and api.closed == []


def test_server_retains_a_pipe_with_an_unconfirmed_read():
    with _reserved_orphans() as kept:
        profile = _profile_with_broker()
        api = _native_api(accept_states=["CONNECTED"], client_pid=CLIENT_PID)
        api.cancel_completes = False
        api.pending_io = True
        server = WindowsBrokerPipeServer(
            _server_for(profile, FakeBackend(profile), FakeAclIdentity(profile)),
            api, profile.windows_isolation.broker.pipe_name, api.security_descriptor_sha256)
        stops = iter([False, True])
        with pytest.raises(WindowsBrokerError) as caught:
            server.serve(stop_check=lambda: next(stops))
        assert caught.value.details["execution_state"] == "UNKNOWN"
        assert caught.value.safe_retry is False
        # CONNECTED accept completed and closed its event; the pending read's
        # event and the pipe handle are still retained.
        assert len(kept) == 1 and api.disconnected == [] and api.closed == [55555]
        assert server._handle == 1234


def test_a_full_orphan_reserve_refuses_instead_of_accumulating_unproven_io():
    with _reserved_orphans() as kept:
        bound = broker_module._ORPHANED_OVERLAPPED_BOUND
        api = _cancel_api(False)
        handle = api.create_pipe("pipe", broker_pipe_sddl(_profile_with_broker()))
        kept.extend([(None, (), 0)] * bound)
        with pytest.raises(WindowsBrokerError) as caught:
            api.pipe_accept(handle, 1)
        assert caught.value.code == "HOST_BROKER_PIPE_ORPHAN_OVERFLOW"
        assert caught.value.safe_retry is False
        # The bound is not a retry allowance, and it is not a truncation rule:
        # the operation that CROSSED the bound was still live, so it is
        # retained (the reserve grows to bound+1) and the overflow refuses
        # every LATER operation.  Nothing was released.
        assert api.closed == [] and api.cancelled == [handle], (api.closed, api.cancelled)
        assert len(kept) == bound + 1, kept
        (overlapped, event), _buffers, kept_handle = kept[bound]
        assert isinstance(overlapped, CtypesBrokerIdentityApi._OVERLAPPED)
        assert event == 55555 and kept_handle == handle
        # With the fence armed, a later operation is refused before it can
        # submit any new I/O: no second cancel, no new event.
        api.pending_io = True
        with pytest.raises(WindowsBrokerError) as again:
            api.pipe_read(handle, 64, 1)
        assert again.value.code == "HOST_BROKER_PIPE_ORPHAN_OVERFLOW"
        assert len(kept) == bound + 1 and api.closed == []
        assert api.cancelled == [handle], "the fence refuses before submitting new I/O"


def test_the_orphan_overflow_ends_the_accept_loop_without_a_second_cancel():
    with _reserved_orphans() as kept:
        bound = broker_module._ORPHANED_OVERLAPPED_BOUND
        profile = _profile_with_broker()
        identity = FakeAclIdentity(profile)
        backend = FakeBackend(profile)
        api = _native_api(accept_states=["PENDING"], client_pid=CLIENT_PID)
        api.cancel_completes = False
        kept.extend([(None, (), 0)] * bound)
        surface = WindowsBrokerPipeServer(_server_for(profile, backend, identity), api,
                                          profile.windows_isolation.broker.pipe_name,
                                          api.security_descriptor_sha256)
        with pytest.raises(WindowsBrokerError) as caught:
            # A stop_check that never trips: only the failed I/O can end this.
            surface.serve(stop_check=lambda: False)
        assert caught.value.code == "HOST_BROKER_PIPE_ORPHAN_OVERFLOW"
        assert api.cancelled == [1234], api.cancelled
        # Neither the still-live pipe nor its event may be closed on teardown.
        assert api.closed == [] and api.disconnected == []
        assert surface._handle == 1234 and backend.effects == []


class _CountingPipeNative(_FakeNativeApi):
    """Counts ConnectNamedPipe so reuse of one pipe instance is observable."""

    disconnect_error = 0    # non-zero models a failed disconnect

    def __init__(self, **changes):
        super().__init__(**changes)
        self.connects = 0

    def call_ConnectNamedPipe(self, handle, overlapped):
        self.connects += 1
        return super().call_ConnectNamedPipe(handle, overlapped)

    def call_DisconnectNamedPipe(self, handle):
        if self.disconnect_error:
            self.disconnected.append(handle)
            self.error = self.disconnect_error     # ERROR_BROKEN_PIPE
            return 0
        return super().call_DisconnectNamedPipe(handle)


class _DisconnectFails(_CountingPipeNative):
    """DisconnectNamedPipe fails: the instance state is unknown, not clean."""

    disconnect_error = 109


def test_an_unproven_disconnect_stops_serving_on_that_pipe_instance():
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    backend = FakeBackend(profile)
    api = _DisconnectFails(accept_states=["CONNECTED", "CONNECTED"], client_pid=CLIENT_PID)
    api.read_chunks = [_hello_frame(profile, new_nonce())]
    server = _server_for(profile, backend, identity)
    surface = WindowsBrokerPipeServer(server, api,
                                      profile.windows_isolation.broker.pipe_name,
                                      api.security_descriptor_sha256)
    stops = iter([False, False, False, False, True])
    with pytest.raises(WindowsBrokerError) as caught:
        surface.serve(stop_check=lambda: next(stops))
    assert caught.value.code == "HOST_BROKER_PIPE_DISCONNECT_UNKNOWN"
    assert caught.value.safe_retry is False
    assert caught.value.details["execution_state"] == "UNKNOWN"
    assert caught.value.details["host_change_state"] == "RECOVERY_REQUIRED"
    # The failure is kept as reportable evidence instead of being swallowed.
    assert surface.disconnect_unknown == {"stage": "connection", "winerror": 109}, \
        surface.disconnect_unknown
    # The instance whose disconnect could not be proven is never handed another
    # ConnectNamedPipe: serving stopped instead of reusing an unknown state.
    assert api.connects == 1, api.connects
    # Teardown never re-attempts disconnect or closes any handle twice. It may
    # retain the original when the native disposition cannot be established.
    assert api.disconnected == [1234], api.disconnected
    if surface._handle is None:
        assert api.closed.count(1234) == 1
    else:
        assert surface._handle == 1234 and 1234 not in api.closed
    # The session still ends with the connection: no stale peer binding is left
    # for a later reconnect to inherit.
    assert server._session_peer == {} and server._session_used == {}
    assert backend.effects == []
    assert [item["type"] for item in decode_frames(bytes(api.written))] == ["ACK"]


def test_a_proven_disconnect_leaves_the_same_instance_serving_the_next_client():
    profile = _profile_with_broker()
    identity = FakeAclIdentity(profile)
    backend = FakeBackend(profile)
    api = _CountingPipeNative(accept_states=["CONNECTED", "CONNECTED"], client_pid=CLIENT_PID)
    api.read_chunks = [_hello_frame(profile, new_nonce())]
    surface = WindowsBrokerPipeServer(_server_for(profile, backend, identity), api,
                                      profile.windows_isolation.broker.pipe_name,
                                      api.security_descriptor_sha256)
    stops = iter([False, False, True])
    surface.serve(stop_check=lambda: next(stops))
    # Control for the fence above: a proven disconnect is what lets one pipe
    # instance be reused at all.
    assert surface.disconnect_unknown is None
    assert api.connects == 2, api.connects
    # Two connection disconnects plus the teardown disconnect, all proven.
    assert api.disconnected == [1234, 1234, 1234], api.disconnected
    assert backend.effects == []


# -- managed broker session ownership ---------------------------------------


def test_a_session_scope_opens_and_closes_its_session_for_one_admitted_step():
    """Each admitted step owns one authenticated session, and parks nothing.

    The broker is a single-instance service whose pipe carries one authenticated
    connection.  A birth step may therefore neither dispatch without one nor keep
    one open while it does other work: the scope opens, uses and closes exactly
    one session, and the admission note dies with it.
    """
    client, server, _backend, _identity = _pair()
    client.close()
    assert client._transport is None and server._session_peer == {}
    owner = "birth:" + "a" * 32
    with client.session_scope(owner):
        assert client._transport is not None
        assert client._session_owner == owner and client._session_depth == 1
        assert len(server._session_peer) == 1, "one authenticated session per step"
    assert client._transport is None and server._session_peer == {}
    assert client._session_owner is None and client._session_depth == 0
    assert client._note is None, "an admission note never outlives its session"


def test_a_nested_scope_for_one_step_reuses_the_same_authenticated_session():
    """A step that notes and dispatches inside one session keeps that session.

    close() drops the admission note, so a step whose note and dispatch must
    share one authenticated session nests a scope; the inner scope may not close
    the session, drop the note, or hand the pipe to a different admission.
    """
    client, server, _backend, _identity = _pair()
    client.close()
    owner = "birth:" + "f" * 32
    with client.session_scope(owner):
        client.note_admission(phase="LAUNCH", plan_sha256=client.profile.sha256,
                              admission_id=owner)
        with client.session_scope(owner):
            assert client._session_depth == 2 and client._transport is not None
        assert client._transport is not None, "the inner scope closed the step session"
        assert client._note is not None, "the inner scope dropped the step binding"
        assert client._session_depth == 1 and len(server._session_peer) == 1
    assert client._transport is None and server._session_peer == {}
    with client.session_scope("birth:" + "g" * 32):
        with pytest.raises(WindowsBrokerError) as nested:
            with client.session_scope("birth:" + "h" * 32):
                pass
        assert nested.value.code == "HOST_BROKER_SESSION_BUSY", nested.value.code
        assert client._transport is not None


def test_a_scope_adopts_a_live_session_only_when_it_already_names_this_admission():
    """The binding note, not pipe availability, decides whose session this is."""
    client, server, _backend, _identity = _pair()
    owner = client.launch_admission_id("d" * 64)
    client.note_admission(phase="LAUNCH", plan_sha256=client.profile.sha256,
                          admission_id=owner)
    with client.session_scope(owner):
        assert client._transport is not None
    assert client._transport is not None, "a scope never closes a session it did not open"
    assert len(server._session_peer) == 1
    with pytest.raises(WindowsBrokerError) as ride:
        with client.session_scope("birth:" + "e" * 32):
            pass
    assert ride.value.code == "HOST_BROKER_SESSION_OWNED_ELSEWHERE", ride.value.code
    assert client._transport is not None
    assert client._session_owner is None and client._session_depth == 0


def test_a_scope_refuses_to_drive_a_session_another_admission_owns():
    """A host-change APPLY session is never a launch session.

    The refusal happens before a request leaves this process, so the birth
    dispatches nothing, and the other admission keeps both its session and its
    handles.
    """
    client, server, _backend, _identity = _pair()
    client.note_admission(phase="APPLY", plan_sha256=client.profile.sha256,
                          admission_id="host:job-op-start")
    with pytest.raises(WindowsBrokerError) as ride:
        with client.session_scope("birth:" + "i" * 32):
            pass
    assert ride.value.code == "HOST_BROKER_SESSION_OWNED_ELSEWHERE", ride.value.code
    assert ride.value.safe_retry is False
    assert client._transport is not None, "the other admission keeps its session"
    assert client._session_owner is None and client._session_depth == 0
    assert len(server._session_peer) == 1


def test_a_live_scope_serialises_a_second_admission_instead_of_sharing_the_pipe():
    """Concurrent admissions queue or refuse; they never interleave on a session."""
    profile = _profile_with_broker()
    identity = FakeIdentityApi(profile)
    server = _server_for(profile, FakeBackend(profile), identity)
    client = WindowsHostBrokerClient(
        profile, identity_api=identity,
        transport_factory=lambda: SoftwareBrokerTransport(server, BROKER_PID, CLIENT_PID))
    client.SESSION_SCOPE_WAIT_S = 0.05
    holding = threading.Event()
    release = threading.Event()
    failures = []

    def holder():
        try:
            with client.session_scope("birth:" + "b" * 32):
                holding.set()
                release.wait(5.0)
        except BaseException as exc:
            failures.append(exc)

    worker = threading.Thread(target=holder, daemon=True)
    worker.start()
    assert holding.wait(5.0), "the first scope never took ownership"
    try:
        assert client._transport is not None and len(server._session_peer) == 1
        with pytest.raises(WindowsBrokerError) as busy:
            with client.session_scope("birth:" + "c" * 32):
                pass
    finally:
        release.set()
        worker.join(5.0)
    assert failures == []
    assert busy.value.code == "HOST_BROKER_SESSION_BUSY", busy.value.code
    assert busy.value.safe_retry is False
    assert client._session_owner is None and client._session_depth == 0
    assert len(client._close_unconfirmed) == 0
    assert client._transport is None and server._session_peer == {}


def test_a_scope_close_that_ends_unknown_blocks_the_next_admitted_step():
    """An unresolved close keeps its handle and fences every later scope.

    The broker still lists the session as live because this side could not prove
    its own close: that ambiguity must stay visible as UNKNOWN for the admitted
    step and must not be papered over by opening another session.
    """
    profile = _profile_with_broker()
    identity = FakeIdentityApi(profile)
    server = _server_for(profile, FakeBackend(profile), identity)
    client = WindowsHostBrokerClient(
        profile, identity_api=identity,
        transport_factory=lambda: _UnclosableTransport(server, BROKER_PID, CLIENT_PID))
    with pytest.raises(WindowsBrokerError) as caught:
        with client.session_scope("birth:" + "j" * 32):
            pass
    assert caught.value.code == "HOST_BROKER_IPC_CLOSE_UNKNOWN", caught.value.code
    assert len(server._session_peer) == 1, "the broker still believes that session lives"
    assert client._session_owner is None and client._session_depth == 0
    with pytest.raises(WindowsBrokerError) as later:
        with client.session_scope("birth:" + "k" * 32):
            pass
    assert later.value.code == "HOST_BROKER_IPC_CLOSE_UNKNOWN", later.value.code
    assert len(client._close_unconfirmed) == 1


def test_a_session_scope_owner_must_be_a_bounded_admission_id():
    client, server, _backend, _identity = _pair()
    for bad in ("", "birth:" + "z" * 200, "birth x", None):
        with pytest.raises(WindowsBrokerError) as caught:
            client.session_scope(bad)
        assert caught.value.code == "HOST_BROKER_BINDING_INVALID", caught.value.code
    assert client._transport is not None
    assert client._session_owner is None and client._session_depth == 0


# ---------------------------------------------------------------------------
# Private desktop create thread affinity (CreateDesktopW / CloseDesktop)
# ---------------------------------------------------------------------------

def _desktop_create_call(binding):
    return {"phase": "LAUNCH", "resource_kind": "session0_desktop",
            "intent_record_sha256": binding, "step_index": 1}


def _desktop_session():
    return {"client_pid": CLIENT_PID,
            "creation_filetime_hex": format(CLIENT_FILETIME, "016x"),
            "creation_epoch_ms": CLIENT_BIRTH}


def _native_backend(profile, *, launch_api):
    from comsol_mcp._windows_t037_privileged_broker import WindowsNativeBrokerBackend
    return WindowsNativeBrokerBackend(profile, t037_profile=object(), launch_api=launch_api,
                                      wfp_api=object(), loopback_api=object(),
                                      launch_authority=None)


def test_private_desktop_create_runs_on_a_thread_that_has_already_exited(monkeypatch):
    # Microsoft documents CreateDesktopW as assigning the new desktop to the
    # calling thread, and CloseDesktop as failing while any thread in the
    # process is still using that handle.  The broker answers its pipe from the
    # SCM service thread, so the create must run on a thread that has already
    # exited before desktop_create returns; the settle then closes from a
    # thread that never held the assignment.
    import comsol_mcp._windows_t037_desktop as desktop_module
    profile = _profile_with_broker()
    observed = {}

    class _Owner:
        station_name, lp_desktop = "cmcp0-aaaa", "cmcp0-aaaa\\Default"

        def settle_owned(self):
            observed["settle_thread"] = threading.get_ident()

    def _create(_api, _t037_profile):
        observed["creator_thread"] = threading.get_ident()
        observed["alive_while_running"] = (
            threading.current_thread() in threading.enumerate())
        return _Owner()

    monkeypatch.setattr(desktop_module, "create_private_session0_desktop", _create)
    backend = _native_backend(profile, launch_api=object())
    binding = "8" * 64
    created = backend.desktop_create(binding, _desktop_session(),
                                     launch_proof=_desktop_create_call(binding))
    assert created["desktop_id"] and created["station_name"] == "cmcp0-aaaa"
    assert observed["alive_while_running"] is True
    assert observed["creator_thread"] != threading.get_ident()
    assert not any(thread.name == "w30-broker-private-desktop-create"
                   for thread in threading.enumerate()), "create thread still alive"
    settled = backend.desktop_settle(created["desktop_id"], False, _desktop_session(),
                                     launch_proof=_desktop_create_call(binding))
    assert settled["state"] == "CLOSED_NO_CHILD"
    assert observed["settle_thread"] == threading.get_ident()


def test_failed_desktop_create_keeps_its_entries_in_the_brokers_registry(monkeypatch):
    # NativeOwnedRegistry is attached to the launch adapter, not to a thread:
    # a create that fails on the short create thread must leave its entries in
    # the very registry the broker later releases from, and that later
    # cross-thread release is what desktop.settle depends on.
    import comsol_mcp._windows_t037_desktop as desktop_module
    from comsol_mcp._windows_owned_resources import own, registry_for
    profile = _profile_with_broker()
    api = SimpleNamespace()
    registry = registry_for(api)
    entries = []

    class _DeskFail(Exception):
        pass

    def _create(adapter, _t037_profile):
        entries.append(own(adapter, 11, lambda handle: None, mode="VOID",
                           label="private_window_station"))
        entries.append(own(adapter, 12, lambda handle: None, mode="VOID",
                           label="private_desktop"))
        raise _DeskFail("station/desktop acquisition failed")

    monkeypatch.setattr(desktop_module, "create_private_session0_desktop", _create)
    backend = _native_backend(profile, launch_api=api)
    binding = "9" * 64
    with pytest.raises(BrokerEffectUnknown) as caught:
        backend.desktop_create(binding, _desktop_session(),
                               launch_proof=_desktop_create_call(binding))
    assert caught.value.code == "HOST_BROKER_DESKTOP_CREATE_UNKNOWN"
    unresolved = list(registry.unresolved())
    assert [entry.label for entry in unresolved] == [entry.label for entry in entries]
    assert all(entry.thread_id != threading.get_ident() for entry in unresolved)
    # A create that leaves native entries unresolved in the broker's own registry
    # has not shown that CloseDesktop/CloseWindowStation succeeded, so the effect
    # stays UNKNOWN and the residual ownership is recorded, not dropped.
    assert caught.value.cause_code == "OWNERSHIP_UNRESOLVED:2"
    assert backend._desktop_create_unsettled == (
        ("private_desktop", "ACQUIRED"), ("private_window_station", "ACQUIRED"))
    for entry in unresolved:
        entry.release_owned(registry.owner)
    assert registry.unresolved() == ()
    assert backend._desktops == {}


def test_unaccounted_desktop_create_thread_fences_later_native_creates(monkeypatch):
    # A create thread this broker can no longer account for may still be inside
    # a process-global SetProcessWindowStation switch.  Its outcome is UNKNOWN,
    # and no further native desktop create may stack another switch on top of
    # it.  The record is never created, so no settle is ever attempted.
    import comsol_mcp._windows_t037_desktop as desktop_module
    profile = _profile_with_broker()
    calls = []
    started = threading.Event()
    release = threading.Event()

    def _create(_api, _t037_profile):
        calls.append(threading.current_thread().name)
        started.set()
        release.wait(5.0)
        return object()

    monkeypatch.setattr(desktop_module, "create_private_session0_desktop", _create)
    backend = _native_backend(profile, launch_api=object())
    monkeypatch.setattr(backend, "DESKTOP_CREATE_JOIN_LIMIT_S", 0.2)
    binding = "7" * 64
    with pytest.raises(BrokerEffectUnknown) as caught:
        backend.desktop_create(binding, _desktop_session(),
                               launch_proof=_desktop_create_call(binding))
    assert caught.value.code == "HOST_BROKER_DESKTOP_CREATE_THREAD_UNJOINED"
    assert started.wait(2.0) is True
    with pytest.raises(BrokerEffectUnknown) as again:
        backend.desktop_create(binding, _desktop_session(),
                               launch_proof=_desktop_create_call(binding))
    assert again.value.code == "HOST_BROKER_DESKTOP_CREATE_THREAD_UNJOINED"
    assert calls == ["w30-broker-private-desktop-create"]
    assert backend._desktops == {}
    release.set()


# ---------------------------------------------------------------------------
# Pre-birth admission barrier: the broker-side consumer of the owner's gates
# ---------------------------------------------------------------------------

class _GateApi:
    """Stand-in for the four EVENT objects; every decision stays production code."""

    SYNCHRONIZE = 0x00100000
    EVENT_MODIFY_STATE = 0x00000002

    def __init__(self, *, admit_open=False, close_open=False, host_open_allowed=False,
                 open_refused=False, denial_error=5, set_fails=False):
        self.admit_open = admit_open
        self.close_open = close_open
        self.host_open_allowed = host_open_allowed
        self.open_refused = open_refused
        self.denial_error = denial_error
        self.set_fails = set_fails
        self.opens = []
        self.sets = []
        self.closed = []
        self._error = 0

    def open_event(self, name, mask):
        self.opens.append((name, mask))
        if self.open_refused:
            self._error = 2
            return 0
        if mask != broker_gate_service_mask(name):
            # The host half of the DACL: only granted when a test forges it.
            self._error = self.denial_error if not self.host_open_allowed else 0
            return 4242 if self.host_open_allowed else 0
        return 1000 + len(self.opens)

    def last_error(self):
        return self._error

    def wait(self, handle, timeout_ms):
        if handle == self._handles["admit"] and self.admit_open:
            return 0
        if handle == self._handles["close"] and self.close_open:
            return 0
        return 258

    def set_event(self, handle):
        if self.set_fails:
            return False
        self.sets.append(handle)
        return True

    def close_handle(self, handle):
        self.closed.append(handle)

    def service_config(self, service_name):
        return {"service_command_line": self._bin_path}


def broker_gate_service_mask(name):
    # The owner module pins the exact EVENT right the service side holds on
    # each gate object; the stand-in accepts exactly that mask for the
    # service-side open and refuses the host-half right with its own denial.
    from comsol_mcp import _windows_bootstrap_service_quiescence as quiescence
    role = name.rsplit("-", 1)[-1]
    return quiescence.GATE_SERVICE_MASKS[role]


def _admission_integration(**changes):
    # The pinned integration shape belongs to the fence owner, so the fixture
    # takes its key set from that module: a drift in what the owner requires is a
    # visible test failure, not a broker that quietly accepts a different shape.
    from comsol_mcp import _windows_bootstrap_service_quiescence as quiescence
    full = {"protocol": quiescence.ADMISSION_PROTOCOL,
            "service_name": BROKER_NAME, "service_sid": BROKER_SID,
            "plan_sha256": "a" * 64, "barrier_flag": "--w30-birth-barrier",
            # Bootstrap inventory paths are canonical slash-separated (its
            # _relative refuses a backslash), so a backslash relpath can never
            # hit bootstrap.nodes and the owner-side integration refuses.
            "barrier_source_relpath": "comsol_mcp/_windows_t037_privileged_broker.py",
            "barrier_source_sha256": "b" * 64,
            "service_role": "companion", "primary_service_name": "ComsolMCP_primary",
            "bootstrap_request_path": None, "bootstrap_request_sha256": None}
    record = {key: value for key, value in full.items()
              if key in quiescence.ADMISSION_INTEGRATION_KEYS}
    record.update(changes)
    return record, quiescence.gate_names(record["plan_sha256"], record["service_name"])


def _barrier(api, **integration_changes):
    from comsol_mcp._windows_t037_privileged_broker import BrokerBirthAdmissionBarrier
    record, names = _admission_integration(**integration_changes)
    barrier = BrokerBirthAdmissionBarrier(api, integration=record, gate_names=names)
    api._handles = barrier.handles if barrier.pinned else {}
    return barrier


def _prepared_barrier(**api_changes):
    from comsol_mcp._windows_t037_privileged_broker import BrokerBirthAdmissionBarrier
    api = _GateApi(**api_changes)
    barrier = _barrier(api)
    barrier.pin()
    api._handles = barrier.handles
    return api, barrier


def test_admission_barrier_refuses_a_protocol_or_name_mismatch():
    # A broker that speaks a different barrier version, or that was handed gate
    # names its own derivation did not produce, must refuse to pin at all.
    api = _GateApi()
    stale = _admission_integration()[0]["protocol"] + ".bogus"
    with pytest.raises(WindowsBrokerError) as caught:
        _barrier(api, protocol=stale)
    assert caught.value.code == "HOST_BROKER_ADMISSION_INTEGRATION_INVALID"
    record, names = _admission_integration()
    tampered = dict(names)
    tampered["admit"] = tampered["admit"] + "-x"
    from comsol_mcp._windows_t037_privileged_broker import BrokerBirthAdmissionBarrier
    with pytest.raises(WindowsBrokerError) as caught:
        BrokerBirthAdmissionBarrier(api, integration=record, gate_names=tampered)
    assert caught.value.code == "HOST_BROKER_ADMISSION_INTEGRATION_INVALID"
    with pytest.raises(WindowsBrokerError) as caught:
        BrokerBirthAdmissionBarrier(api, integration={k: v for k, v in record.items()
                                                  if k != "barrier_flag"}, gate_names=names)
    assert caught.value.code == "HOST_BROKER_ADMISSION_INTEGRATION_INVALID"
    assert api.opens == []


def test_companion_startup_builds_real_barrier_with_all_owner_keys(monkeypatch):
    from types import SimpleNamespace
    from comsol_mcp import _windows_service_admission as receiver
    from comsol_mcp import _windows_bootstrap_service_quiescence as owner
    from comsol_mcp import _windows_t037_privileged_broker as broker

    monkeypatch.setattr(receiver.WindowsServiceStartupAdmission, "start", lambda self: None)
    identity = SimpleNamespace(service_name="ComsolMCP_W30_BRK64", service_sid=BROKER_SID)
    profile = SimpleNamespace(windows_isolation=SimpleNamespace(service_name="ComsolMCP_W30_SVC64"))
    server = SimpleNamespace(profile=profile, bind_startup_admission=lambda admission: None)
    bound = []
    backend = SimpleNamespace(require_birth_admission_barrier=lambda: None,
                              bind_birth_admission_barrier=bound.append)
    publication = {"installer_pid": 412,
                   "installer_birth_filetime_hex": "01e0000000000000",
                   "installer_image_path": r"C:\Protected\python.exe",
                   "installer_image_sha256": "1" * 64,
                   "installer_image_security_sha256": "2" * 64}
    admission = broker._startup_admission_for_broker(
        SimpleNamespace(command_line=lambda: "python " + receiver.BARRIER_FLAG),
        identity=identity, server=server, backend=backend, native=object(),
        owner_publication=publication)
    record, _ = _admission_integration(service_name=identity.service_name)
    record = {k: v for k, v in record.items() if k not in {
        "service_role", "primary_service_name", "bootstrap_request_path", "bootstrap_request_sha256"}}
    barrier = admission._build_barrier(record)
    assert type(barrier) is broker.BrokerBirthAdmissionBarrier
    assert set(barrier.integration) == set(owner.ADMISSION_INTEGRATION_KEYS)
    assert barrier.integration == {**record, "service_role": "companion",
                                   "primary_service_name": "ComsolMCP_W30_SVC64",
                                   "bootstrap_request_path": None,
                                   "bootstrap_request_sha256": None}
    assert bound == [barrier]
    from comsol_mcp._windows_host_bootstrap import BootstrapError
    with pytest.raises(BootstrapError):
        admission._build_barrier({**record, "plan_sha256": "not-a-digest"})


def test_admission_barrier_pin_proves_the_split_by_capability():
    api, barrier = _prepared_barrier()
    assert barrier.pinned is True
    assert len(api.opens) == 8, "each gate opened once for its right and once as a probe"
    assert all(mask in (0x00100000, 0x2) for _name, mask in api.opens)

    # A gate this service could also set/reset is not the owner's barrier.
    forged = _GateApi(host_open_allowed=True)
    with pytest.raises(WindowsBrokerError) as caught:
        _barrier(forged).pin()
    assert caught.value.code == "HOST_BROKER_ADMISSION_GATE_RIGHTS_UNPINNED"
    assert forged.closed, "partially opened handles are known-closed"

    # A denial that is not the pinned ERROR_ACCESS_DENIED proves nothing.
    odd = _GateApi(denial_error=1314)
    with pytest.raises(WindowsBrokerError) as caught:
        _barrier(odd).pin()
    assert caught.value.code == "HOST_BROKER_ADMISSION_GATE_RIGHTS_UNPROVEN"

    # No gate at all: this process cannot see the barrier, so it may not birth.
    missing = _GateApi(open_refused=True)
    with pytest.raises(WindowsBrokerError) as caught:
        _barrier(missing).pin()
    assert caught.value.code == "HOST_BROKER_ADMISSION_GATE_UNAVAILABLE"


def test_birth_requires_the_owners_admit_signal_and_rechecks_close():
    api, barrier = _prepared_barrier()
    with pytest.raises(WindowsBrokerError) as caught:
        barrier.begin_birth()
    assert caught.value.code == "HOST_BROKER_ADMISSION_CLOSED"
    assert barrier.inflight() == 0

    api.admit_open = True
    api.close_open = True
    with pytest.raises(WindowsBrokerError) as caught:
        barrier.begin_birth()
    assert caught.value.code == "HOST_BROKER_ADMISSION_FROZEN"
    assert barrier.inflight() == 0

    fresh_api, fresh = _prepared_barrier(admit_open=True)
    ticket = fresh.begin_birth()
    assert fresh.inflight() == 1
    fresh.end_birth(ticket)
    assert fresh.inflight() == 0
    with pytest.raises(WindowsBrokerError) as caught:
        fresh.end_birth(ticket)
    assert caught.value.code == "HOST_BROKER_ADMISSION_TICKET_UNKNOWN"
    with pytest.raises(WindowsBrokerError) as caught:
        _prepared_barrier()[1].begin_birth()
    assert caught.value.code == "HOST_BROKER_ADMISSION_CLOSED"


def test_drain_waits_for_inflight_zero_and_acknowledges_exactly_once():
    api, barrier = _prepared_barrier(admit_open=True)
    ticket = barrier.begin_birth()
    with pytest.raises(BrokerEffectUnknown) as caught:
        barrier.freeze_and_drain(limit_s=0.05)
    assert caught.value.code == "HOST_BROKER_ADMISSION_DRAIN_UNKNOWN"
    assert api.sets == [], "no DRAINED assertion while a birth is in flight"
    barrier.end_birth(ticket)
    api.close_open = True
    first = barrier.freeze_and_drain(limit_s=0.2)
    assert first["acknowledged"] == "ONCE" and api.sets == [barrier.handles["drained"]]
    second = barrier.freeze_and_drain(limit_s=0.2)
    assert second["acknowledged"] == "ALREADY"
    assert api.sets == [barrier.handles["drained"]]
    with pytest.raises(WindowsBrokerError) as caught:
        barrier.begin_birth()
    assert caught.value.code == "HOST_BROKER_ADMISSION_FROZEN"


def test_drain_never_acknowledges_an_unsignalled_gate():
    api, barrier = _prepared_barrier(admit_open=True)
    with pytest.raises(WindowsBrokerError) as caught:
        barrier.freeze_and_drain(limit_s=0.05)
    assert caught.value.code == "HOST_BROKER_ADMISSION_NOT_CLOSED"
    assert api.sets == []


class _ClosePauseGateApi(_GateApi):
    """One thread's CLOSE observation pauses while the owner's lands closed."""

    def __init__(self, **changes):
        super().__init__(**changes)
        self.paused_thread = None
        self.observation_started = threading.Event()
        self.release_observation = threading.Event()

    def wait(self, handle, timeout_ms):
        if handle == self._handles["admit"] and self.admit_open:
            return 0
        if handle == self._handles["close"]:
            if (self.paused_thread is not None
                    and threading.get_ident() == self.paused_thread):
                self.observation_started.set()
                assert self.release_observation.wait(5)
                return 258  # taken before the owner signalled CLOSE
            return 0 if self.close_open else 258
        return 258


def test_a_birth_paused_after_its_close_observation_cannot_take_a_slot_after_drain():
    # freeze_and_drain latches frozen under the barrier lock before it waits
    # the drain or asserts DRAINED, and begin_birth re-checks frozen under that
    # same lock at the point where it would take the slot.  A birth whose own
    # gate observations both predate the close must therefore lose the race to
    # the drain: no ticket may exist after the owner was told DRAINED.
    api = _ClosePauseGateApi(admit_open=True, close_open=True)
    barrier = _barrier(api)
    barrier.pin()
    api._handles = barrier.handles
    outcome = {}

    def start_birth():
        api.paused_thread = threading.get_ident()
        try:
            outcome["ticket"] = barrier.begin_birth()
        except WindowsBrokerError as error:
            outcome["error"] = error

    thread = threading.Thread(target=start_birth)
    thread.start()
    try:
        assert api.observation_started.wait(5)
        assert barrier.freeze_and_drain(limit_s=1)["drained"] is True
    finally:
        api.release_observation.set()
        thread.join(5)
    assert not thread.is_alive()
    assert "ticket" not in outcome
    assert outcome["error"].code == "HOST_BROKER_ADMISSION_FROZEN"
    assert barrier.inflight() == 0
    assert api.sets == [barrier.handles["drained"]]


def test_birth_report_is_a_single_assertion_and_unknown_on_failure():
    api, barrier = _prepared_barrier()
    barrier.report_barrier_arrived()
    barrier.report_barrier_arrived()
    assert api.sets == [barrier.handles["report"]]
    failing_api, failing = _prepared_barrier(set_fails=True)
    with pytest.raises(BrokerEffectUnknown) as caught:
        failing.report_barrier_arrived()
    assert caught.value.code == "HOST_BROKER_ADMISSION_REPORT_UNKNOWN"


class _DrainGateApi(_GateApi):
    """Gate stand-in that counts DRAINED asserts and can hold one open.

    Holding SetEvent(DRAINED) open is how a second concurrent drain caller is made
    to overlap the first, so the one-shot fence is exercised rather than assumed.
    """

    def __init__(self, *, drain_block=None, drain_fails_after=None, **kwargs):
        super().__init__(**kwargs)
        self.drain_entered = threading.Event()
        self.drain_block = drain_block
        self.drain_fails_after = drain_fails_after
        self.drain_attempts = 0

    def set_event(self, handle):
        if handle == self._handles["drained"]:
            self.drain_attempts += 1
            self.drain_entered.set()
            if self.drain_block is not None:
                self.drain_block.wait(5.0)
            if self.drain_fails_after is not None:
                # the first attempt reaches the kernel and comes back ambiguous
                self._error = self.drain_fails_after
                return False
        return super().set_event(handle)


def _pinned_drain_barrier(**api_changes):
    # The owner must have asserted CLOSE before any drain may be acknowledged, so
    # these fixtures start with the CLOSE gate signalled unless a row says other.
    api_changes.setdefault("close_open", True)
    api = _DrainGateApi(**api_changes)
    barrier = _barrier(api)
    barrier.pin()
    api._handles = barrier.handles
    return api, barrier


def test_two_drains_at_once_assert_drained_exactly_once():
    # A CLOSE watcher and a stop path can call freeze_and_drain simultaneously.
    # Exactly one SetEvent(DRAINED) may reach the kernel; the other caller waits
    # for that answer and is told ALREADY.
    release = threading.Event()
    api, barrier = _pinned_drain_barrier(drain_block=release)
    outcomes = []

    def drain():
        try:
            outcomes.append(("ok", barrier.freeze_and_drain(limit_s=5.0)))
        except BaseException as exc:  # pragma: no cover - surfaced by the assert
            outcomes.append(("err", exc))

    first = threading.Thread(target=drain)
    first.start()
    assert api.drain_entered.wait(5.0) is True
    second = threading.Thread(target=drain)
    second.start()
    # the second caller is live and blocked behind the one attempt
    release.wait(0.2)
    assert api.drain_attempts == 1
    release.set()
    for thread in (first, second):
        thread.join(5)
        assert not thread.is_alive()
    assert api.drain_attempts == 1 and api.sets == [barrier.handles["drained"]]
    assert sorted(item[1]["acknowledged"] for item in outcomes
                  if item[0] == "ok") == ["ALREADY", "ONCE"], outcomes
    assert barrier.drained_acknowledged is True
    assert barrier.freeze_and_drain(limit_s=1)["acknowledged"] == "ALREADY"
    assert api.drain_attempts == 1


def test_an_ambiguous_drained_assert_is_never_retried_by_the_next_caller():
    # SetEvent(DRAINED) returned FALSE: the kernel answer is unknown, so neither a
    # later stop nor the watcher may push the gate again -- the fence needs
    # operator recovery, and every caller gets the same UNKNOWN.
    api, barrier = _pinned_drain_barrier(drain_fails_after=5)
    with pytest.raises(BrokerEffectUnknown) as first:
        barrier.freeze_and_drain(limit_s=1.0)
    assert first.value.code == "HOST_BROKER_ADMISSION_DRAIN_ACK_UNKNOWN"
    assert first.value.safe_retry is False
    assert api.drain_attempts == 1 and api.sets == []
    assert barrier.drained_acknowledged is False
    with pytest.raises(BrokerEffectUnknown) as again:
        barrier.freeze_and_drain(limit_s=1.0)
    assert again.value.code == "HOST_BROKER_ADMISSION_DRAIN_ACK_UNKNOWN"
    assert "not replayed" in str(again.value.cause_code)
    assert api.drain_attempts == 1, "a second SetEvent(DRAINED) was attempted"
    assert barrier.drained_acknowledged is False


def test_a_failed_close_probe_is_never_answered_with_drained():
    # WAIT_FAILED on the CLOSE probe says nothing about whether the owner closed;
    # the barrier answers UNKNOWN and asserts nothing rather than guessing either
    # way.
    class _BlindCloseApi(_DrainGateApi):
        def wait(self, handle, timeout_ms):
            if handle == self._handles["close"]:
                return 0xFFFFFFFF
            return super().wait(handle, timeout_ms)

    api = _BlindCloseApi()
    barrier = _barrier(api)
    barrier.pin()
    api._handles = barrier.handles
    with pytest.raises(BrokerEffectUnknown) as caught:
        barrier.freeze_and_drain(limit_s=0.1)
    assert caught.value.code == "HOST_BROKER_ADMISSION_DRAIN_ACK_UNKNOWN"
    assert caught.value.cause_code == "WaitForSingleObject(CLOSE) failed"
    assert api.drain_attempts == 0 and api.sets == []
    assert barrier.drained_acknowledged is False


def _unproved_fence_receiver():
    """The real receive side, proved by nothing: the service starts inside CLOSED."""
    from comsol_mcp import _windows_service_admission as receiver

    class _NothingProvenNative:
        unknown_close_retained = []

        def command_line(self):
            return ('"C:\\svc.exe" -B -I -m comsol_mcp._windows_t037_privileged_broker '
                    "--windows-t037-broker-service " + BROKER_NAME + " "
                    + receiver.BARRIER_FLAG)

        def own_identity(self):
            return {"pid": BROKER_PID, "birth_100ns": BROKER_BIRTH}

        def open_admission_channel(self, name):
            return None

        def last_error(self):
            return 0

    return receiver.WindowsServiceStartupAdmission(
        native=_NothingProvenNative(), service_name=BROKER_NAME, service_sid=BROKER_SID,
        barrier_builder=lambda record: None, channel_limit_s=0.01,
        admit_limit_s=0.01, drain_limit_s=0.01, sleep=lambda _s: None)


def test_an_unproved_startup_fence_refuses_every_broker_mutation(tmp_path):
    # The broker's own dispatch gate: a service that was started for the barrier but
    # has not proved the handoff refuses on the wire, attempts no effect, and leaves
    # no claim behind.  Reads keep answering, because observing is not an effect.
    from comsol_mcp import _windows_service_admission as receiver
    pair = _wired_pair(tmp_path)
    client, server, backend = pair["client"], pair["server"], pair["backend"]
    fence = _unproved_fence_receiver()
    with pytest.raises(WindowsBrokerError) as wrong:
        server.bind_startup_admission(object())
    assert wrong.value.code == "HOST_BROKER_SERVICE_ADMISSION_INVALID"
    server.bind_startup_admission(fence)
    with pytest.raises(WindowsBrokerError) as twice:
        server.bind_startup_admission(fence)
    assert twice.value.code == "HOST_BROKER_SERVICE_ADMISSION_ALREADY_BOUND"
    assert fence.state == receiver.STATE_CLOSED
    assert server.startup_admission_status()["state"] == receiver.STATE_CLOSED

    claims_before = server._journal._db.execute(
        "SELECT COUNT(*) FROM broker_effect_claims").fetchone()[0]
    with pytest.raises(WindowsBrokerError) as refused:
        client.wfp_mutation_api().create_provider(action=_provider_action())
    assert refused.value.code == "HOST_BROKER_SERVICE_ADMISSION_CLOSED"
    assert refused.value.safe_retry is False
    assert backend.effects == []
    assert fence.inflight_effects() == 0
    assert server._journal._db.execute(
        "SELECT COUNT(*) FROM broker_effect_claims").fetchone()[0] == claims_before
    # observation is still served: the owner has to be able to look at this service
    assert client.wfp_mutation_api().read_provider(PROVIDER_KEY) is not None

    fence.latch(receiver.STATE_CONFIRMED, "test: the owner asserted ADMIT")
    assert client.wfp_mutation_api().create_provider(action=_provider_action())
    assert backend.effects, "the admitted effect must really have been dispatched"
    # the slot that covered the dispatch is given back: a later CLOSE can drain
    assert fence.inflight_effects() == 0

    fence.latch(receiver.STATE_UNKNOWN, "test: an ambiguous native answer")
    with pytest.raises(WindowsBrokerError) as unknown:
        client.wfp_mutation_api().create_provider(action=_provider_action())
    assert unknown.value.code == "HOST_BROKER_SERVICE_ADMISSION_UNKNOWN"
    assert unknown.value.safe_retry is False
    assert fence.inflight_effects() == 0
    # the fence gate is asked before the claim journal, so an ambiguous fence does
    # not even consume a claim slot that a RESTORE would later need
    assert server._journal._db.execute(
        "SELECT COUNT(*) FROM broker_effect_claims").fetchone()[0] == claims_before + 1
    _close(pair)


def test_the_service_entry_accepts_the_barrier_switch_exactly_once(monkeypatch):
    # The installed binPath has to stay parseable while the barrier switch carries
    # no value; anything else about the command is still exactly one config path.
    from comsol_mcp import _windows_service_admission as receiver
    from comsol_mcp import _windows_t037_broker as scm_broker
    from comsol_mcp._windows_t037_privileged_broker import main

    for argv in ([], [receiver.BARRIER_FLAG], ["a.json", "b.json"],
                 [receiver.BARRIER_FLAG, receiver.BARRIER_FLAG, "a.json"]):
        with pytest.raises(WindowsBrokerError) as caught:
            main(argv)
        assert caught.value.code == "HOST_BROKER_USAGE"
        assert caught.value.safe_retry is False

    entered = {}

    def fake_service_main_for(config_path):
        entered["config"] = config_path
        return BROKER_NAME, lambda status: None

    class _NoRun:
        def __init__(self, service_name, service_main):
            entered["service_name"] = service_name

        def run(self):
            entered["ran"] = True

    monkeypatch.setattr(broker_module, "service_main_for", fake_service_main_for)
    monkeypatch.setattr(scm_broker, "WindowsScmServiceBroker", _NoRun)
    assert main([receiver.BARRIER_FLAG, "C:\\svc.json"]) == 0
    assert entered == {"config": "C:\\svc.json", "service_name": BROKER_NAME,
                       "ran": True}


def test_installed_service_requires_the_declared_bin_path_flag():
    from comsol_mcp._windows_t037_privileged_broker import BrokerBirthAdmissionBarrier
    record, _names = _admission_integration()
    api = _GateApi()
    api._bin_path = '"C:\\svc.exe" -m comsol_mcp._control_daemon --daemon'
    with pytest.raises(WindowsBrokerError) as caught:
        BrokerBirthAdmissionBarrier.for_installed_service(api, record)
    assert caught.value.code == "HOST_BROKER_ADMISSION_BARRIER_FLAG_MISSING"
    api._bin_path = ('"C:\\svc.exe" -m comsol_mcp._control_daemon --daemon '
                    "--w30-birth-barrier")
    barrier = BrokerBirthAdmissionBarrier.for_installed_service(api, record)
    assert barrier.names == _admission_integration()[1]
    api._bin_path = ('"C:\\svc.exe" --w30-birth-barrier '
                     "--windows-scm-bootstrap-request")
    with pytest.raises(WindowsBrokerError) as caught:
        BrokerBirthAdmissionBarrier.for_installed_service(api, record)
    assert caught.value.code == "HOST_BROKER_ADMISSION_AUTOSTART_FLAG_PRESENT"


def test_a_declared_but_unbound_barrier_refuses_every_birth():
    profile = _profile_with_broker()
    backend = _native_backend(profile, launch_api=object())
    with pytest.raises(WindowsBrokerError) as caught:
        backend.bind_birth_admission_barrier(object())
    assert caught.value.code == "HOST_BROKER_ADMISSION_INTEGRATION_INVALID"
    assert backend._admission_barrier is None
    # Unwired is not the same as advertised: without the requirement the broker
    # still runs its pre-W30 route, and only a declared barrier turns a missing
    # binding into a refusal.
    backend.require_birth_admission_barrier()
    with pytest.raises(WindowsBrokerError) as caught:
        backend.desktop_launch_create({"creation_flags": 0}, _desktop_session())
    assert caught.value.code == "HOST_BROKER_ADMISSION_UNBOUND"
