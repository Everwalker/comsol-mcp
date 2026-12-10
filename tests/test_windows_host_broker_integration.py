"""Broker-route integration tests for the production Windows host-change executor.

SOFTWARE_ONLY evidence.  These tests run offline on macOS: the SCM, token,
process-image, file-identity and ACL queries are in-memory stand-ins, and the
transport is the software pipe stand-in.  Everything that decides is production
code: the executor admission and durable mutation journal, the broker wire
codec, the two-way peer-identity checks, the read-only OperationStore admission
authority, the broker claim ledger, and the ControlDaemon broker-lifecycle
glue.  No Windows SCM service, named pipe, WFP call or Firewallapi call is
made, so nothing here is Windows or product acceptance.

The safety properties under test are the ones the pinned-profile route exists
for: a broker-pinned profile never executes an in-process privileged native, a
client-side admission note authorizes nothing by itself, and every ambiguous
broker outcome lands on durable UNKNOWN + RECOVERY_REQUIRED + safe_retry=false
with the session closed and no replay.
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from comsol_mcp import _w26_os_resources as resources
from comsol_mcp import _windows_host_change as changes
from comsol_mcp._control_daemon import ControlDaemon
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._operation_store import OperationStore
from comsol_mcp._project_authority import ProjectAuthority
from comsol_mcp._windows_host_change import WindowsHostChangeError
from comsol_mcp._windows_loopback_exemption import config_bridge, config_sha, target_entry
from comsol_mcp._windows_t037 import WindowsT037ProfileV2
from comsol_mcp._windows_t037_privileged_broker import (
    BROKER_SEQUENCE_SCHEMAS, BrokerEffectClaimJournal, FILETIME_EPOCH_100NS,
    LOCAL_SYSTEM_SID, OperationStoreAdmissionAuthority,
    SERVICE_SID_TYPE_RESTRICTED, SERVICE_SID_TYPE_UNRESTRICTED, SoftwareBrokerTransport,
    WindowsBrokerError, WindowsHostBrokerClient, WindowsHostBrokerServer,
    host_broker_client_for_profile, install_host_broker_client, parse_service_binary_path)
from comsol_mcp._windows_t037_wfp import CtypesWindowsWfpMutationApi, sha256
from tests.test_windows_broker_profile import _broker
from tests.test_windows_host_change import (
    FILTER_KEY, PROVIDER_KEY, SERVER_PATH, SERVICE_SID, SUBLAYER_KEY,
    _grant, _plan, _profile, _provider_sublayer_plan, _row, _write_provider)

BROKER_NAME = "ComsolMCP_Broker_1"
BROKER_SID = "S-1-5-80-3581144472-189456294-431191884-367324597-1426451689"
BROKER_IMAGE = r"C:\COMSOL\broker\python.exe"
BROKER_CONFIG = r"C:\COMSOL\broker\broker.json"
CLIENT_PID, CLIENT_BIRTH = 4242, 1_600_000_000_000
BROKER_PID, BROKER_BIRTH = 9100, 1_700_000_000_000
# The wire proves process birth at full 100ns FILETIME precision, so every
# stand-in birth claim carries both closed forms of the same start.
def _birth_forms(epoch_ms: int) -> tuple[int, str]:
    hundred_ns = FILETIME_EPOCH_100NS + epoch_ms * 10_000
    return hundred_ns, format(hundred_ns, "016x")
CLIENT_BIRTH_100NS, CLIENT_BIRTH_HEX = _birth_forms(CLIENT_BIRTH)
BROKER_BIRTH_100NS, BROKER_BIRTH_HEX = _birth_forms(BROKER_BIRTH)
BROKER_COMMAND_LINE = ('"' + BROKER_IMAGE + '" -B -I -m '
                       'comsol_mcp._windows_t037_privileged_broker "' + BROKER_CONFIG + '"')
BROKER_COMMAND_SHA = hashlib.sha256(BROKER_COMMAND_LINE.encode("utf-8")).hexdigest()
CLIENT_IMAGE = r"C:\COMSOL\launcher.exe"
CLIENT_IMAGE_SHA = "c" * 64
CLIENT_ARGV = [CLIENT_IMAGE, "-B", "-I", "-m", "comsol_mcp._control_daemon"]
CLIENT_COMMAND_LINE = '"' + CLIENT_IMAGE + '" -B -I -m comsol_mcp._control_daemon'
CLIENT_ARGV_SHA = hashlib.sha256(json.dumps(
    CLIENT_ARGV, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    allow_nan=False).encode("utf-8")).hexdigest()
STATE_PIN, STORE_PIN = "7" * 64, "8" * 64
WRITE_RIGHTS = 0x1F01FF


_JOURNAL_BROKEN: bool | None = None
_OPEN_HARNESSES: list[dict] = []


def _ledger_probe_broken() -> bool:
    """Probe once whether the companion-owned claim ledger can be built at all.

    A prior broker snapshot failed with a missing sqlite3 import.  Keep the
    probe so that a recurrence fails the fixture explicitly; it must never
    silently skip the ledger-dependent integration tests.
    """
    global _JOURNAL_BROKEN
    if _JOURNAL_BROKEN is not None:
        return _JOURNAL_BROKEN
    import tempfile
    profile = _pinned_profile()
    try:
        with tempfile.TemporaryDirectory() as scratch:
            directory = Path(scratch) / "broker-state"
            directory.mkdir(mode=0o700)
            identity = IdentityStandIn(profile, store_path=str(Path(scratch) / "store.sqlite3"),
                                       state_directory=str(directory))
            journal = BrokerEffectClaimJournal.provision(
                state_directory=str(directory),
                state_directory_security_descriptor_sha256=STATE_PIN, identity_api=identity,
                profile_sha256=profile.sha256,
                allowed_writer_sids=(LOCAL_SYSTEM_SID, BROKER_SID),
                forbidden_writer_sids=(SERVICE_SID,))
            journal.close()
        _JOURNAL_BROKEN = False
    except BaseException as exc:
        cause, broken = exc, False
        while cause is not None:
            if (isinstance(cause, NameError)
                    and (getattr(cause, "name", "") == "sqlite3"
                         or "sqlite3" in str(cause))):
                broken = True
                break
            cause = cause.__cause__
        if not broken:
            raise
        _JOURNAL_BROKEN = True
    return _JOURNAL_BROKEN



def _pinned_profile() -> resources.HostResourceProfile:
    profile = _profile()
    return replace(profile, launch_images=tuple(
        replace(image, argv_sha256=CLIENT_ARGV_SHA) if image.role == "launcher" else image
        for image in profile.launch_images), windows_isolation=replace(
        profile.windows_isolation,
        broker=_broker(command_line_sha256=BROKER_COMMAND_SHA)))


class IdentityStandIn:
    """Stand-in for the OS identity/ACL queries only; no decision lives here."""

    def __init__(self, profile, *, store_path: str, state_directory: str, **changes_):
        self.profile = profile
        self.identity = profile.windows_isolation.broker
        self.store_path = str(store_path)
        self.state_directory = str(state_directory)
        self.values = {
            "client_birth": CLIENT_BIRTH, "client_birth_tick": 0, "client_session": 0,
            "client_image": CLIENT_IMAGE,
            "client_command_line": CLIENT_COMMAND_LINE,
            "client_token_user": LOCAL_SYSTEM_SID, "client_groups": [SERVICE_SID],
            "client_restricted_sids": [SERVICE_SID, "S-1-5-33", "S-1-1-0", "S-1-5-6"],
            # Group attributes are their own measurement axis: production accepts
            # the pinned SID only when the kernel's own TOKEN_GROUPS row said
            # SE_GROUP_ENABLED and not SE_GROUP_USE_FOR_DENY_ONLY.
            "client_group_attrs": True, "client_groups_disabled": (),
            "client_groups_extra_enabled": (),
            "main_running_pid": CLIENT_PID, "main_sid_type": SERVICE_SID_TYPE_RESTRICTED,
            "main_sid": SERVICE_SID, "broker_birth": BROKER_BIRTH,
            "broker_birth_tick": 0, "broker_session": 0,
            "broker_image": BROKER_IMAGE, "broker_token_user": LOCAL_SYSTEM_SID,
            "broker_groups": [BROKER_SID], "broker_running_pid": BROKER_PID,
            "broker_group_attrs": True, "broker_groups_disabled": (),
            "broker_groups_extra_enabled": (),
            "broker_sid_type": SERVICE_SID_TYPE_UNRESTRICTED,
            "broker_lookup_sid": BROKER_SID, "broker_command_line": BROKER_COMMAND_LINE,
            "broker_start_name": "LocalSystem",
        }
        self.values.update(changes_)
        self._handles: dict = {}

    # -- process / SCM --------------------------------------------------------
    def current_process_id(self):
        return CLIENT_PID

    def _group_measurement(self, side):
        """Model one GetTokenInformation(TOKEN_GROUPS) read with its attributes."""
        groups = list(self.values[side + "_groups"])
        measured = {"token_group_sids": groups}
        if self.values.get(side + "_group_attrs", True) is not True:
            # SIDs came back but the SE_GROUP_* attributes never did: every
            # group-membership claim stays unproven.
            return measured
        disabled = {str(item).casefold() for item in self.values[side + "_groups_disabled"]}
        measured["token_enabled_group_sids"] = (
            [item for item in groups if str(item).casefold() not in disabled]
            + list(self.values[side + "_groups_extra_enabled"]))
        measured["token_group_attributes_read"] = True
        return measured

    def process_identity(self, pid):
        if pid == CLIENT_PID:
            client_birth = _birth_forms(self.values["client_birth"])[0] + self.values["client_birth_tick"]
            return {"pid": pid, "creation_epoch_ms": self.values["client_birth"],
                    "creation_filetime_100ns": client_birth,
                    "creation_filetime_hex": format(client_birth, "016x"),
                    "session_id": self.values["client_session"],
                    "image_path": self.values["client_image"],
                    "token_user_sid": self.values["client_token_user"],
                    **self._group_measurement("client"),
                    "token_restricted_sids": list(self.values["client_restricted_sids"]),
                    "token_restricted_sids_read": True}
        if pid == BROKER_PID:
            broker_birth = _birth_forms(self.values["broker_birth"])[0] + self.values["broker_birth_tick"]
            return {"pid": pid, "creation_epoch_ms": self.values["broker_birth"],
                    "creation_filetime_100ns": broker_birth,
                    "creation_filetime_hex": format(broker_birth, "016x"),
                    "session_id": self.values["broker_session"],
                    "image_path": self.values["broker_image"],
                    "token_user_sid": self.values["broker_token_user"],
                    **self._group_measurement("broker"),
                    "token_restricted_sids": [], "token_restricted_sids_read": True}
        raise LookupError("unknown pid")

    def lookup_service_sid(self, service_name):
        return (self.values["broker_lookup_sid"] if service_name == BROKER_NAME
                else self.values["main_sid"])

    def service_sid_type(self, service_name):
        return (self.values["broker_sid_type"] if service_name == BROKER_NAME
                else self.values["main_sid_type"])

    def service_running_pid(self, service_name):
        return (self.values["broker_running_pid"] if service_name == BROKER_NAME
                else self.values["main_running_pid"])

    def service_security_sha256(self, service_name):
        if service_name != BROKER_NAME:
            raise LookupError("unexpected service")
        return self.identity.service_security_descriptor_sha256

    def service_security_acl(self, service_name):
        if service_name != BROKER_NAME:
            raise LookupError("unexpected service")
        return {"owner": LOCAL_SYSTEM_SID, "dacl_present": True,
                "aces": [[0, 0xF01FF, 0, LOCAL_SYSTEM_SID],
                         [0, 0xF01FF, 0, "S-1-5-32-544"],
                         [0, 0x20005, 0, SERVICE_SID]]}

    def service_config(self, service_name):
        if service_name != BROKER_NAME:
            return {"service_command_line": self.values["client_command_line"],
                    "image_path": CLIENT_IMAGE, "start_name": "LocalSystem"}
        line = self.values["broker_command_line"]
        return {"service_command_line": line,
                "service_command_line_sha256": hashlib.sha256(line.encode("utf-8")).hexdigest(),
                "image_path": parse_service_binary_path(line) or "",
                "start_name": self.values["broker_start_name"]}

    def command_line_sha256(self):
        line = self.values["broker_command_line"]
        return hashlib.sha256(line.encode("utf-8")).hexdigest()

    # -- files, descriptors, object identity ---------------------------------
    def _under_state(self, path):
        return str(path).startswith(self.state_directory + os.sep)

    def file_sha256(self, path):
        if str(path).lower() == BROKER_IMAGE.lower():
            return self.identity.binary_sha256
        if str(path).lower() == CLIENT_IMAGE.lower():
            return CLIENT_IMAGE_SHA
        return self.values.get("other_file_sha", "0" * 64)

    def file_security_sha256(self, path):
        text = str(path)
        if text.lower() == self.store_path.lower():
            return STORE_PIN
        if text.lower().startswith(self.state_directory.lower()):
            return STATE_PIN
        if text.lower() == BROKER_IMAGE.lower():
            return self.identity.binary_security_descriptor_sha256
        return self.values.get("other_descriptor", "9" * 64)

    def security_acl(self, path):
        text = str(path)
        if text.lower() == self.store_path.lower():
            writers = (LOCAL_SYSTEM_SID, SERVICE_SID)
        else:
            writers = (LOCAL_SYSTEM_SID, BROKER_SID)
        return {"owner": LOCAL_SYSTEM_SID, "dacl_present": True,
                "aces": [[0, WRITE_RIGHTS, 0, LOCAL_SYSTEM_SID],
                         [0, WRITE_RIGHTS, 0, writers[1]]]}

    def file_identity(self, path):
        info = os.stat(str(path))
        attributes = 0x10 if os.path.isdir(str(path)) else 0x20
        return (info.st_dev, info.st_ino, attributes, str(path))

    def open_pinned_handle(self, path):
        handle = ("handle", len(self._handles) + 1, str(path))
        identity = self.file_identity(path)
        self._handles[handle] = identity
        return handle, identity

    def identity_from_handle(self, handle):
        if handle not in self._handles:
            raise LookupError("handle is not open")
        return self._handles[handle]

    def close_pinned_handle(self, handle):
        self._handles.pop(handle, None)


class BrokerWfpBackendStandIn:
    """Effect surface inside the stand-in broker process, production shapes."""

    def __init__(self, profile):
        self.profile = profile
        self.providers: dict = {}
        self.sublayers: dict = {}
        self.filters: dict = {}
        self.entries: list = []
        self.effects: list = []

    def snapshot(self):
        from comsol_mcp import _windows_t037_native as native
        providers = [dict(row) for row in self.providers.values()]
        sublayers = [dict(row) for row in self.sublayers.values()]
        filters = [dict(row) for row in self.filters.values()]
        content = {"providers": sorted(providers, key=lambda row: row["provider_key"]),
                   "sublayers": sorted(sublayers, key=lambda row: row["sublayer_key"]),
                   "filters": sorted(filters, key=lambda row: (row["layer_key"], row["filter_id"])),
                   "provider_contexts": []}
        encoded = json.dumps(content, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":"), allow_nan=False).encode("utf-8")
        counts = {"providers": len(providers), "sublayers": len(sublayers),
                  "filters": len(filters), "provider_contexts": 0,
                  "conditions": sum(len(row.get("conditions", [])) for row in filters),
                  "pages": 4, "pages_by_kind": {"Provider": 1, "SubLayer": 1,
                  "Filter": 1, "ProviderContext": 1},
                  "total_records": len(providers) + len(sublayers) + len(filters),
                  "total_bytes": len(encoded), "elapsed_ms": 1}
        limits = {"max_page_size": native.MAX_ENUM_PAGE,
                  "max_pages_per_kind": native.MAX_ENUM_PAGES,
                  "max_total_pages": native.MAX_ENUM_PAGES * 4,
                  "max_total_records": native.MAX_ENUM_ROWS,
                  "max_total_bytes": native.MAX_ENUM_TOTAL_BYTES,
                  "max_elapsed_ms": native.MAX_ENUM_SECONDS * 1000}
        return {"state": "COMPLETE_READ_ONLY", "counts": counts, "limits": limits,
                "snapshot_sha256": hashlib.sha256(encoded).hexdigest(),
                "reasons": ["WFP_EFFECTIVE_ARBITRATION_NOT_PROVEN"], **content}

    # -- server-side (payload-shaped) entry points ---------------------------
    def observe_snapshot(self, payload):
        assert payload == {}
        return self.snapshot()

    def preflight_security_descriptors(self, actions):
        self.effects.append(("wfp.preflight", len(tuple(actions))))
        return None

    def create_provider(self, payload):
        action = payload["action"]
        row = dict(action["expected_resource"])
        self.providers[action["resource_key"].casefold()] = row
        self.effects.append(("wfp.create_provider", action["resource_key"]))
        return dict(row)

    def create_sublayer(self, payload):
        action = payload["action"]
        row = dict(action["expected_resource"])
        self.sublayers[action["resource_key"].casefold()] = row
        self.effects.append(("wfp.create_sublayer", action["resource_key"]))
        return dict(row)

    def create_filter(self, profile, *, profile_sha256, action, rest):
        row = _row(profile, action)
        self.filters[action["resource_key"].casefold()] = row
        self.effects.append(("wfp.create_filter", action["resource_key"]))
        return dict(row)

    def delete_filter(self, profile, *, profile_sha256, action, rest):
        row = self.filters.pop(action["resource_key"].casefold(), None)
        if row is None or sha256(row) != rest["expected_resource_sha256"]:
            raise RuntimeError("broker WFP filter drift")
        self.effects.append(("wfp.delete_filter", action["resource_key"]))
        return None

    def delete_sublayer(self, payload):
        row = self.sublayers.pop(payload["action"]["resource_key"].casefold(), None)
        if row is None or sha256(row) != payload["expected_resource_sha256"]:
            raise RuntimeError("broker WFP sublayer drift")
        self.effects.append(("wfp.delete_sublayer", payload["action"]["resource_key"]))
        return None

    def delete_provider(self, payload):
        row = self.providers.pop(payload["action"]["resource_key"].casefold(), None)
        if row is None or sha256(row) != payload["expected_resource_sha256"]:
            raise RuntimeError("broker WFP provider drift")
        self.effects.append(("wfp.delete_provider", payload["action"]["resource_key"]))
        return None

    def loopback_read(self):
        return [dict(entry) for entry in self.entries]

    def loopback_write(self, entries, expected_post_sha256):
        self.entries = [dict(entry) for entry in entries]
        self.effects.append(("loopback.write", expected_post_sha256))
        return {"post_config_sha256": config_sha(self.entries)}


class CorruptingTransport(SoftwareBrokerTransport):
    """Delivers one mutation, then hands back a response that will not validate."""

    def __init__(self, server, corrupt_op):
        super().__init__(server, BROKER_PID, CLIENT_PID)
        self.corrupt_op = corrupt_op
        self.corrupted = False

    def request(self, frame):
        op = json.loads(frame[4:].decode("utf-8")).get("op")
        answered = super().request(frame)
        if op == self.corrupt_op and not self.corrupted:
            self.corrupted = True
            from comsol_mcp._windows_t037_privileged_broker import encode_frame
            good = json.loads(answered[4:].decode("utf-8"))
            forged = {**good, "request_id": "0" * 32}
            return encode_frame(forged)
        return answered


class LosingTransport(SoftwareBrokerTransport):
    """Delivers one mutation to the broker, then loses the connection."""

    def __init__(self, server, lose_op):
        super().__init__(server, BROKER_PID, CLIENT_PID)
        self.lose_op = lose_op
        self.lost = False

    def request(self, frame):
        op = json.loads(frame[4:].decode("utf-8")).get("op")
        if op == self.lose_op and not self.lost:
            self.lost = True
            super().request(frame)
            raise ConnectionError("broker pipe disconnected after dispatch")
        return super().request(frame)


@pytest.fixture
def ledger_gate():
    """A broken ledger is an integration failure, never a passing skip."""
    assert not _ledger_probe_broken(), "the broker claim ledger cannot be provisioned"


@pytest.fixture
def broker_v11_gate():
    """The requested single-filter route must be implemented, not skipped."""
    assert changes.SINGLE_FILTER_SEQUENCE_SCHEMA in BROKER_SEQUENCE_SCHEMAS


@pytest.fixture(autouse=True)
def _clear_installed_client():
    install_host_broker_client(None)
    yield
    try:
        for harness in reversed(_OPEN_HARNESSES):
            harness["client"].close()
            harness["server"].stop()
            harness["admission_authority"].close()
            if harness["journal"] is not None:
                harness["journal"].close()
            harness["store"].close()
    finally:
        _OPEN_HARNESSES.clear()
        install_host_broker_client(None)


def _harness(tmp_path, *, transport_factory=None, ledger: bool = True, open_session: bool = True):
    """Real broker server+authority+ledger against a real store, plus one client.

    ledger=False keeps the ledger out of the pairing; it is only used by tests
    that must not attempt a mutation, because a server without a ledger refuses
    every mutation before dispatch.
    open_session=False constructs the pair with no live session: session-scope
    tests must own the next open/close themselves and count every HELLO.
    """
    profile = _pinned_profile()
    store = OperationStore(tmp_path / "operations.sqlite3")
    state_directory = tmp_path / "broker-state"
    state_directory.mkdir(mode=0o700)
    identity = IdentityStandIn(profile, store_path=str(store.path),
                               state_directory=str(state_directory))
    backend = BrokerWfpBackendStandIn(profile)
    journal = (BrokerEffectClaimJournal.provision(
        state_directory=str(state_directory),
        state_directory_security_descriptor_sha256=STATE_PIN, identity_api=identity,
        profile_sha256=profile.sha256,
        allowed_writer_sids=(LOCAL_SYSTEM_SID, BROKER_SID),
        forbidden_writer_sids=(SERVICE_SID,)) if ledger else None)
    authority = OperationStoreAdmissionAuthority(
        profile, store_path=str(store.path), store_security_descriptor_sha256=STORE_PIN,
        allowed_writer_sids=(LOCAL_SYSTEM_SID, SERVICE_SID),
        forbidden_writer_sids=(BROKER_SID,), identity_api=identity)
    server = WindowsHostBrokerServer(
        profile, backend=backend, identity_api=identity, authority=authority, journal=journal,
        verified_self={"service_name": BROKER_NAME, "service_sid": BROKER_SID,
                       "pid": BROKER_PID, "process_start_epoch_ms": BROKER_BIRTH,
                       "process_start_filetime_hex": BROKER_BIRTH_HEX})
    factory = (lambda: transport_factory(server) if transport_factory is not None
               else SoftwareBrokerTransport(server, BROKER_PID, CLIENT_PID))
    client = WindowsHostBrokerClient(profile, identity_api=identity, transport_factory=factory)
    harness = {"profile": profile, "store": store, "client": client, "server": server,
               "backend": backend, "identity": identity, "admission_authority": authority,
               "state_directory": state_directory, "journal": journal}
    # Even an authentication failure after the real SQLite-backed objects were
    # constructed must leave them reachable for the autouse fixture to close.
    _OPEN_HARNESSES.append(harness)
    if open_session:
        client.open()
    install_host_broker_client(client)
    return harness


def _daemon_authority(tmp_path, store, profile, grants, grant_dir):
    provider = _write_provider(Path(tmp_path) / grant_dir, profile, grants)
    authority = ProjectAuthority(store, workspace_root=tmp_path,
                                permission_provider=lambda: {"host_control"},
                                grant_ceiling={"host_control"},
                                authorization_verifier=provider)
    # A Darwin test cannot own a C:\ workspace; keep the real provider/store
    # gate and return the exact Windows workspace a real project row yields.
    authority.authorize_operation = lambda project_id, permission: {
        "project_id": project_id, "workspace": profile.root.path,
        "policy": {"permissions": [permission]}}
    return provider, authority


def _native_executor(store, authority, profile, monkeypatch, tmp_path):
    """Build the production (non-software-only) executor off the trusted loader shape."""
    wrapper = WindowsT037ProfileV2(
        profile, "d" * 64, {"device": profile.root.volume_id, "inode": profile.root.file_id},
        "windows-read-control-owner-dacl-persistent-acls")
    profile_path = Path(tmp_path) / "trusted-profile.json"
    profile_path.write_text("{}", encoding="utf-8")
    origin = changes._TrustedProfileLoadOrigin(
        wrapper=wrapper, profile_path=str(profile_path),
        seal=changes._NATIVE_PROFILE_LOADER_TOKEN)

    def fake_binding(_profile):
        policy = _profile.windows_isolation
        return {"host_id": _profile.host_id, "host_fingerprint_sha256":
                policy.host_fingerprint_sha256,
                "root_identity": {"device": _profile.root.volume_id,
                                  "inode": _profile.root.file_id},
                "root_security_sha256": "f" * 64,
                "service_token_sid": policy.service_logon_sid}

    monkeypatch.setattr(changes, "_current_windows_binding", fake_binding)
    api = object.__new__(CtypesWindowsWfpMutationApi)
    return changes.WindowsHostChangeExecutor(
        store=store, authority=authority, profile=profile, api=api, software_only=False,
        _construction_token=changes._NATIVE_PROFILE_LOADER_TOKEN,
        _trusted_profile_load_origin=origin), api


def test_pinned_profile_refuses_executor_without_installed_broker_client(tmp_path, monkeypatch):
    profile = _pinned_profile()
    store = OperationStore(tmp_path / "operations.sqlite3")
    provider, authority = _daemon_authority(tmp_path, store, profile, [], "provider-none")
    wrapper = WindowsT037ProfileV2(
        profile, "d" * 64, {"device": profile.root.volume_id, "inode": profile.root.file_id},
        "windows-read-control-owner-dacl-persistent-acls")
    with pytest.raises(WindowsHostChangeError) as refused:
        changes.WindowsHostChangeExecutor(
            store=store, authority=authority, profile=profile,
            api=object.__new__(CtypesWindowsWfpMutationApi), software_only=False,
            _construction_token=changes._NATIVE_PROFILE_LOADER_TOKEN,
            _trusted_profile_load_origin=changes._TrustedProfileLoadOrigin(
                wrapper=wrapper, profile_path=str(tmp_path / "trusted-profile.json"),
                seal=changes._NATIVE_PROFILE_LOADER_TOKEN))
    assert refused.value.code == "HOST_CHANGE_BROKER_CLIENT_UNINSTALLED"
    assert refused.value.safe_retry is False
    assert refused.value.details["cause_code"] == "HOST_BROKER_CLIENT_NOT_INSTALLED"
    assert store.db.execute("SELECT count(*) FROM host_control_admissions").fetchone()[0] == 0
    provider.close()
    store.close()


def test_pinned_profile_refuses_a_client_from_another_profile(tmp_path):
    # A different pinned companion identity must never be adopted for this
    # profile: the client is a real broker client, just for another profile.
    stranger_profile = replace(
        _pinned_profile(),
        windows_isolation=replace(
            _pinned_profile().windows_isolation,
            broker=_broker(command_line_sha256=BROKER_COMMAND_SHA,
                           pipe_security_descriptor_sha256="8" * 64)))
    stranger = WindowsHostBrokerClient(
        stranger_profile,
        identity_api=IdentityStandIn(stranger_profile, store_path=str(tmp_path),
                                     state_directory=str(tmp_path)),
        transport_factory=lambda: None)
    install_host_broker_client(stranger)
    profile = _pinned_profile()
    store = OperationStore(tmp_path / "operations.sqlite3")
    provider, authority = _daemon_authority(tmp_path, store, profile, [], "provider-mismatch")
    wrapper = WindowsT037ProfileV2(
        profile, "d" * 64, {"device": profile.root.volume_id, "inode": profile.root.file_id},
        "windows-read-control-owner-dacl-persistent-acls")
    with pytest.raises(WindowsHostChangeError) as refused:
        changes.WindowsHostChangeExecutor(
            store=store, authority=authority, profile=profile,
            api=object.__new__(CtypesWindowsWfpMutationApi), software_only=False,
            _construction_token=changes._NATIVE_PROFILE_LOADER_TOKEN,
            _trusted_profile_load_origin=changes._TrustedProfileLoadOrigin(
                wrapper=wrapper, profile_path=str(tmp_path / "trusted-profile.json"),
                seal=changes._NATIVE_PROFILE_LOADER_TOKEN))
    assert refused.value.code == "HOST_CHANGE_BROKER_CLIENT_UNINSTALLED"
    assert refused.value.details["cause_code"] == "HOST_BROKER_CLIENT_PROFILE_MISMATCH"
    provider.close()
    store.close()


def test_pinned_profile_routes_wfp_and_loopback_onto_the_pinned_client(tmp_path, monkeypatch):
    harness = _harness(tmp_path, ledger=False)
    profile, store = harness["profile"], harness["store"]
    harness["backend"].entries = [target_entry(profile.windows_isolation)]
    provider, authority = _daemon_authority(tmp_path, store, profile, [], "provider-route")
    executor, native_api = _native_executor(store, authority, profile, monkeypatch, tmp_path)
    assert executor._host_broker_client is harness["client"]
    assert type(executor._wfp_api).__name__ == "_BrokerEffectBoundary"
    assert executor._wfp_api is not native_api and executor.api is native_api
    bridge = config_bridge(executor)
    assert bridge.api is executor._loopback_native_api
    # Both reads really cross the authenticated wire and land on the broker side.
    assert bridge.read() == harness["backend"].entries
    snapshot = executor._wfp_api.observe_snapshot()
    assert snapshot["state"] == "COMPLETE_READ_ONLY"
    assert [(kind, key) for kind, key in harness["backend"].effects] == []
    harness["client"].close()
    provider.close()
    store.close()


def test_profile_without_broker_keeps_the_in_process_native_route(tmp_path, monkeypatch):
    profile = _profile()
    store = OperationStore(tmp_path / "operations.sqlite3")
    provider, authority = _daemon_authority(tmp_path, store, profile, [], "provider-nonative")
    executor, native_api = _native_executor(store, authority, profile, monkeypatch, tmp_path)
    assert executor._host_broker_client is None
    assert executor._wfp_api is native_api
    assert not hasattr(executor, "_loopback_native_api")
    # The private software-test entry point is untouched by the broker route.
    pinned = _pinned_profile()
    software = changes.WindowsHostChangeExecutor._for_software_test(
        store=store, authority=authority, profile=pinned, api="synthetic",
        token=changes._SOFTWARE_TEST_TOKEN)
    assert software._host_broker_client is None and software._wfp_api == "synthetic"
    provider.close()
    store.close()


@pytest.mark.parametrize(("field", "value", "code"), [
    ("client_birth_tick", 1, "HOST_BROKER_CLIENT_BIRTH_FORGED"),
    ("broker_birth_tick", 1, "HOST_BROKER_SERVER_BIRTH_FORGED"),
    ("client_session", 1, "HOST_BROKER_CLIENT_SESSION_MISMATCH"),
    ("broker_session", 1, "HOST_BROKER_SERVER_SESSION_MISMATCH"),
])
def test_peer_birth_and_session_drift_refuses_before_privileged_dispatch(
        tmp_path, field, value, code):
    harness = _harness(tmp_path, ledger=False)
    client = harness["client"]
    client.note_admission(phase="APPLY", plan_sha256=harness["profile"].sha256,
                          admission_id="admission-original")
    harness["identity"].values[field] = value
    boundary = changes._BrokerEffectBoundary(client, client.wfp_mutation_api())
    with pytest.raises(WindowsHostChangeError) as refused:
        boundary.create_provider(action={})
    assert refused.value.code == code
    assert refused.value.safe_retry is False
    assert refused.value.details["execution_state"] == "UNKNOWN"
    assert refused.value.details["host_change_state"] == "RECOVERY_REQUIRED"
    assert harness["backend"].effects == []
    assert client._transport is None


def test_broker_route_admits_single_filter_plan_only_on_the_v11_sequence(tmp_path, monkeypatch,
                                                                        broker_v11_gate):
    """The pinned profile runs the legacy single-filter plan on the closed /11 sequence.

    The broker must admit that same /11 sequence on its side; this ledger-less
    harness then refuses at the claim-ledger gate (HOST_BROKER_JOURNAL_UNBOUND).
    This refusal is pre-dispatch: the daemon keeps its durable /11 admission and journal,
    records UNKNOWN/RECOVERY_REQUIRED with safe_retry=false, closes the
    session, and refuses replay.
    """
    harness = _harness(tmp_path, ledger=False)
    profile, store, backend = harness["profile"], harness["store"], harness["backend"]
    provider_row, sublayer_row = _present_dependency_rows(profile)
    backend.providers[PROVIDER_KEY.casefold()] = dict(provider_row)
    backend.sublayers[SUBLAYER_KEY.casefold()] = dict(sublayer_row)
    plan = _plan(profile)
    apply_ref = "v11-apply"
    provider, authority = _daemon_authority(tmp_path, store, profile,
                                            [_grant(profile, "host.change.apply", apply_ref,
                                                     plan.sha256, phase="APPLY")],
                                            "provider-v11")
    executor, _api = _native_executor(store, authority, profile, monkeypatch, tmp_path)
    _payload, actions, baseline, use_v2 = executor._preflight_sequence(plan)
    assert use_v2 is True
    assert [action["resource_kind"] for action in actions] == ["wfp_filter"]
    sequence = baseline["mutation_sequence"]
    assert sequence["schema"] == changes.SINGLE_FILTER_SEQUENCE_SCHEMA
    assert sequence["phase"] == "APPLY" and sequence["plan_sha256"] == plan.sha256
    assert [step["resource_kind"] for step in sequence["steps"]] == ["wfp_filter"]
    with pytest.raises(WindowsHostChangeError) as unknown:
        executor.apply(plan, approval=resources.HostChangeApproval(plan.sha256, apply_ref))
    assert unknown.value.code == "HOST_CHANGE_RECOVERY_REQUIRED"
    assert unknown.value.safe_retry is False
    assert unknown.value.details["cause_code"] == "HOST_BROKER_JOURNAL_UNBOUND"
    admission = store.db.execute("SELECT * FROM host_control_admissions").fetchone()
    assert admission["state"] == "RECOVERY_REQUIRED"
    admitted = json.loads(admission["baseline_json"])
    assert admitted["mutation_sequence"]["schema"] == changes.SINGLE_FILTER_SEQUENCE_SCHEMA
    assert admitted["broker_authority_plan"]["sha256"] == plan.sha256
    assert _events(store, admission["job_id"]) == ["APPLY_STEP_INTENT", "RECOVERY_REQUIRED"]
    record = store.get_operation(admission["operation_id"])
    assert record["status"] == "UNKNOWN"
    assert record["result"]["execution_state"] == "UNKNOWN"
    assert record["result"]["host_change_state"] == "RECOVERY_REQUIRED"
    assert record["result"]["safe_retry"] is False
    # The explicit preflight above and apply's own recheck are both read-only;
    # no mutation crossed the wire and the refusal closed the session.
    assert [kind for kind, _key in harness["backend"].effects] == [
        "wfp.preflight", "wfp.preflight"]
    assert harness["client"]._transport is None
    # A fresh session reopens, but the consumed one-use reference can never
    # re-admit this plan and a malformed restore is refused before admission.
    harness["client"].open()
    with pytest.raises(resources.ResourcePolicyError) as replay:
        executor.apply(plan, approval=resources.HostChangeApproval(plan.sha256, apply_ref))
    assert replay.value.code == "HOST_CONTROL_AUTHORIZATION_REPLAYED"
    assert store.db.execute(
        "SELECT count(*) FROM host_control_admissions").fetchone()[0] == 1
    with pytest.raises(WindowsHostChangeError) as restore_refused:
        executor.restore(plan, None, authorization_ref="v11-restore")
    assert restore_refused.value.code == "HOST_CHANGE_RECEIPT_INVALID"
    assert store.db.execute(
        "SELECT count(*) FROM host_control_admissions").fetchone()[0] == 1
    provider.close()
    store.close()


def _present_dependency_rows(profile):
    """The profile provider and sublayer a /11 filter plan finds already present."""
    policy = profile.windows_isolation
    empty_sha = hashlib.sha256(b"").hexdigest()
    provider_row = {"provider_key": PROVIDER_KEY, "display_name": "COMSOL MCP",
                    "description": "pre-existing profile provider", "flags": 1,
                    "service_name": policy.service_name,
                    "provider_data_sha256": empty_sha, "security_sha256": "a" * 64}
    sublayer_row = {"sublayer_key": SUBLAYER_KEY, "display_name": "COMSOL MCP",
                    "description": "pre-existing profile sublayer", "flags": 1,
                    "provider_key": PROVIDER_KEY, "provider_data_sha256": empty_sha,
                    "weight": 2048, "security_sha256": "b" * 64}
    return provider_row, sublayer_row


def test_wfp_single_filter_v11_apply_and_restore_over_the_broker(
        tmp_path, monkeypatch, ledger_gate, broker_v11_gate):
    """Exercise the complete single-filter apply/restore wire contract."""
    harness = _harness(tmp_path)
    profile, store, backend = harness["profile"], harness["store"], harness["backend"]
    provider_row, sublayer_row = _present_dependency_rows(profile)
    backend.providers[PROVIDER_KEY.casefold()] = dict(provider_row)
    backend.sublayers[SUBLAYER_KEY.casefold()] = dict(sublayer_row)
    plan = _plan(profile)
    apply_ref = "broker-v11-apply"
    provider, authority = _daemon_authority(tmp_path, store, profile,
                                            [_grant(profile, "host.change.apply", apply_ref,
                                                     plan.sha256, phase="APPLY")],
                                            "provider-v11-apply")
    executor, _api = _native_executor(store, authority, profile, monkeypatch, tmp_path)
    receipt = executor.apply(plan, approval=resources.HostChangeApproval(plan.sha256, apply_ref))
    assert [item["resource_kind"] for item in receipt.actions] == ["wfp_filter"]
    assert set(receipt.actions[0]) == {
        "action_id", "resource_kind", "resource_key", "created_resource_sha256",
        "prior_resource_sha256", "prior_backup_path"}
    apply_row = store.db.execute(
        "SELECT * FROM host_control_admissions WHERE phase='APPLY'").fetchone()
    assert apply_row["state"] == "APPLIED"
    apply_baseline = json.loads(apply_row["baseline_json"])
    apply_step = apply_baseline["mutation_sequence"]["steps"][0]
    assert apply_baseline["mutation_sequence"] == {
        "schema": changes.SINGLE_FILTER_SEQUENCE_SCHEMA, "phase": "APPLY",
        "plan_sha256": plan.sha256, "steps": [{
            "step_index": 0, "action_id": "filter-server-loopback",
            "resource_kind": "wfp_filter", "resource_key": FILTER_KEY,
            "identity_sha256": apply_step["identity_sha256"],
            "dependency_sha256": apply_baseline["dependency_sha256"],
            "expected_resource_sha256": None}]}
    assert apply_baseline["provider"] == provider_row
    assert apply_baseline["sublayer"] == sublayer_row
    assert apply_baseline["broker_authority_plan"]["sha256"] == plan.sha256
    assert _events(store, apply_row["job_id"]) == [
        "APPLY_STEP_INTENT", "APPLY_STEP_READBACK_VERIFIED"]
    assert backend.effects == [("wfp.preflight", 1), ("wfp.create_filter", FILTER_KEY)]
    assert backend.providers == {PROVIDER_KEY.casefold(): provider_row}
    assert backend.sublayers == {SUBLAYER_KEY.casefold(): sublayer_row}
    assert len(backend.filters) == 1

    _payload, actions = changes._normalize_supported_actions(plan, profile)
    body, _expected = _restore_digest(profile, plan, actions, backend.snapshot())
    body["source_receipt_sha256"] = receipt.receipt_sha256
    restore_sha = hashlib.sha256(changes._canonical(body).encode("utf-8")).hexdigest()
    restore_ref = "broker-v11-restore"
    provider.close()
    provider = _write_provider(Path(tmp_path) / "provider-v11-restore", profile, [
        _grant(profile, "host.change.apply", apply_ref, plan.sha256, phase="APPLY"),
        _grant(profile, "host.change.restore", restore_ref, restore_sha, phase="RESTORE",
               source_plan=plan.sha256, source_receipt=receipt.receipt_sha256)])
    authority.authorization_verifier = provider
    executor.provider = provider
    result = executor.restore(plan, receipt, authorization_ref=restore_ref)
    assert result["execution_state"] == "SUCCEEDED"
    restore_row = store.db.execute(
        "SELECT * FROM host_control_admissions WHERE phase='RESTORE'").fetchone()
    assert restore_row["state"] == "RESTORED"
    assert restore_row["source_plan_sha256"] == plan.sha256
    assert restore_row["source_receipt_sha256"] == receipt.receipt_sha256
    restore_baseline = json.loads(restore_row["baseline_json"])
    assert restore_baseline["mutation_sequence"]["schema"] == changes.SINGLE_FILTER_SEQUENCE_SCHEMA
    assert restore_baseline["mutation_sequence"]["phase"] == "RESTORE"
    assert restore_baseline["broker_authority_plan"]["sha256"] == plan.sha256
    assert _events(store, restore_row["job_id"]) == [
        "RESTORE_STEP_INTENT", "RESTORE_STEP_READBACK_VERIFIED"]
    # Exactly one create and one delete crossed the wire; the pre-existing
    # profile provider and sublayer were never created or removed.
    assert [kind for kind, _key in backend.effects] == [
        "wfp.preflight", "wfp.create_filter", "wfp.delete_filter"]
    assert backend.filters == {}
    assert backend.providers == {PROVIDER_KEY.casefold(): provider_row}
    assert backend.sublayers == {SUBLAYER_KEY.casefold(): sublayer_row}
    assert store.get_operation(restore_row["operation_id"])["status"] == "SUCCEEDED"
    harness["client"].close()
    provider.close()
    store.close()


def test_wfp_restore_refuses_when_original_apply_receipt_was_removed(
        tmp_path, monkeypatch, ledger_gate, broker_v11_gate):
    """A caller's self-consistent receipt alone is not original APPLY evidence."""
    harness = _harness(tmp_path)
    profile, store, backend = harness["profile"], harness["store"], harness["backend"]
    provider_row, sublayer_row = _present_dependency_rows(profile)
    backend.providers[PROVIDER_KEY.casefold()] = dict(provider_row)
    backend.sublayers[SUBLAYER_KEY.casefold()] = dict(sublayer_row)
    plan, apply_ref, restore_ref = _plan(profile), "receipt-apply", "receipt-restore"
    provider, authority = _daemon_authority(
        tmp_path, store, profile,
        [_grant(profile, "host.change.apply", apply_ref, plan.sha256, phase="APPLY")],
        "provider-receipt-apply")
    executor, _api = _native_executor(store, authority, profile, monkeypatch, tmp_path)
    receipt = executor.apply(plan, approval=resources.HostChangeApproval(plan.sha256, apply_ref))
    apply_row = store.db.execute("SELECT * FROM host_control_admissions WHERE phase='APPLY'").fetchone()
    raw_result = store.db.execute("SELECT result FROM operations WHERE operation_id=?",
                                  (apply_row["operation_id"],)).fetchone()[0]
    damaged = json.loads(raw_result)
    del damaged["applied_receipt"]
    store.db.execute("UPDATE operations SET result=? WHERE operation_id=?",
                     (json.dumps(damaged), apply_row["operation_id"]))
    store.db.commit()
    _payload, actions = changes._normalize_supported_actions(plan, profile)
    body, _expected = _restore_digest(profile, plan, actions, backend.snapshot())
    body["source_receipt_sha256"] = receipt.receipt_sha256
    restore_sha = hashlib.sha256(changes._canonical(body).encode("utf-8")).hexdigest()
    provider.close()
    provider = _write_provider(Path(tmp_path) / "provider-receipt-restore", profile, [
        _grant(profile, "host.change.restore", restore_ref, restore_sha, phase="RESTORE",
               source_plan=plan.sha256, source_receipt=receipt.receipt_sha256)])
    authority.authorization_verifier = provider
    executor.provider = provider
    try:
        with pytest.raises(ExecutionContractError) as refused:
            executor.restore(plan, receipt, authorization_ref=restore_ref)
        assert refused.value.safe_retry is False
        assert len(backend.filters) == 1
        assert not any(kind.startswith("wfp.delete_") for kind, _value in backend.effects)
    finally:
        provider.close()


def test_wfp_restore_refuses_forged_readback_after_foreign_filter_replacement(
        tmp_path, monkeypatch, ledger_gate, broker_v11_gate):
    """A DONE claim cannot authenticate a result hash written only by the daemon."""
    harness = _harness(tmp_path)
    profile, store, backend = harness["profile"], harness["store"], harness["backend"]
    provider_row, sublayer_row = _present_dependency_rows(profile)
    backend.providers[PROVIDER_KEY.casefold()] = dict(provider_row)
    backend.sublayers[SUBLAYER_KEY.casefold()] = dict(sublayer_row)
    plan, apply_ref, restore_ref = _plan(profile), "forged-result-apply", "forged-result-restore"
    provider, authority = _daemon_authority(
        tmp_path, store, profile,
        [_grant(profile, "host.change.apply", apply_ref, plan.sha256, phase="APPLY")],
        "provider-forged-result-apply")
    executor, _api = _native_executor(store, authority, profile, monkeypatch, tmp_path)
    executor.apply(plan, approval=resources.HostChangeApproval(plan.sha256, apply_ref))
    apply_row = store.db.execute("SELECT * FROM host_control_admissions WHERE phase='APPLY'").fetchone()

    # Simulate an independent replacement under the same WFP key, then tamper
    # with both daemon-writable copies of the claimed readback. The broker's
    # own original claim still says DONE for the old effect, not this object.
    replacement = dict(backend.filters[FILTER_KEY.casefold()])
    replacement["filter_id"] += 1
    backend.filters[FILTER_KEY.casefold()] = replacement
    replacement_sha = sha256(replacement)
    stored = store.db.execute("SELECT result FROM operations WHERE operation_id=?",
                              (apply_row["operation_id"],)).fetchone()[0]
    result = json.loads(stored)
    document = result["applied_receipt"]
    document["actions"][0]["created_resource_sha256"] = replacement_sha
    receipt_sha = hashlib.sha256(changes._canonical(
        {key: value for key, value in document.items() if key != "receipt_sha256"}
    ).encode("utf-8")).hexdigest()
    document["receipt_sha256"] = result["receipt_sha256"] = receipt_sha
    store.db.execute("UPDATE operations SET result=? WHERE operation_id=?",
                     (json.dumps(result), apply_row["operation_id"]))
    event_row = store.db.execute(
        "SELECT id, metadata FROM job_events WHERE job_id=? AND event=? ORDER BY id DESC LIMIT 1",
        (apply_row["job_id"], "HostControlMutationJournalV2")).fetchone()
    record = json.loads(event_row["metadata"])
    assert record["event"] == "APPLY_STEP_READBACK_VERIFIED"
    record["payload"]["created_resource_sha256"] = replacement_sha
    record["record_sha256"] = hashlib.sha256(changes._canonical(
        {key: value for key, value in record.items() if key != "record_sha256"}
    ).encode("utf-8")).hexdigest()
    store.db.execute("UPDATE job_events SET metadata=? WHERE id=?",
                     (json.dumps(record), event_row["id"]))
    store.db.commit()
    receipt = resources.AppliedHostChangeReceipt(
        plan.sha256, profile.host_id, "windows", tuple(document["actions"]), receipt_sha)
    _payload, actions = changes._normalize_supported_actions(plan, profile)
    expected = {actions[0]["action_id"]: replacement_sha}
    body, _ = _restore_digest(profile, plan, actions, backend.snapshot(), expected_override=expected)
    body["source_receipt_sha256"] = receipt_sha
    restore_sha = hashlib.sha256(changes._canonical(body).encode("utf-8")).hexdigest()
    provider.close()
    provider = _write_provider(Path(tmp_path) / "provider-forged-result-restore", profile, [
        _grant(profile, "host.change.restore", restore_ref, restore_sha, phase="RESTORE",
               source_plan=plan.sha256, source_receipt=receipt_sha)])
    authority.authorization_verifier = provider
    executor.provider = provider
    try:
        with pytest.raises(ExecutionContractError) as refused:
            executor.restore(plan, receipt, authorization_ref=restore_ref)
        assert refused.value.safe_retry is False
        assert backend.filters[FILTER_KEY.casefold()] == replacement
        assert not any(kind.startswith("wfp.delete_") for kind, _value in backend.effects)
    finally:
        provider.close()


def test_loopback_apply_and_restore_over_the_broker(tmp_path, monkeypatch, ledger_gate):
    from tests.test_windows_w15_loopback import BASELINE, loopback_plan, restore_grant

    harness = _harness(tmp_path)
    profile, store, backend = harness["profile"], harness["store"], harness["backend"]
    baseline = [dict(entry) for entry in BASELINE]
    backend.entries = [dict(entry) for entry in baseline]
    plan, apply_ref, restore_ref = loopback_plan(profile), "loopback-apply", "loopback-restore"
    provider, authority = _daemon_authority(
        tmp_path, store, profile,
        [_grant(profile, "host.change.apply", apply_ref, plan.sha256, phase="APPLY")],
        "provider-loopback-apply")
    executor, _api = _native_executor(store, authority, profile, monkeypatch, tmp_path)
    receipt = executor.apply(plan, approval=resources.HostChangeApproval(plan.sha256, apply_ref))
    assert backend.entries == baseline + [target_entry(profile.windows_isolation)]
    apply_row = store.db.execute("SELECT * FROM host_control_admissions WHERE phase='APPLY'").fetchone()
    assert apply_row["state"] == "APPLIED"
    assert _events(store, apply_row["job_id"]) == ["APPLY_STEP_INTENT", "APPLY_STEP_READBACK_VERIFIED"]
    provider.close()
    provider = _write_provider(Path(tmp_path) / "provider-loopback-restore", profile, [
        restore_grant(profile, plan, receipt, baseline, ref=restore_ref)])
    authority.authorization_verifier = provider
    executor.provider = provider
    result = executor.restore(plan, receipt, authorization_ref=restore_ref)
    assert result["execution_state"] == "SUCCEEDED"
    assert backend.entries == baseline
    restore_row = store.db.execute("SELECT * FROM host_control_admissions WHERE phase='RESTORE'").fetchone()
    assert restore_row["state"] == "RESTORED"
    assert restore_row["source_plan_sha256"] == plan.sha256
    assert restore_row["source_receipt_sha256"] == receipt.receipt_sha256
    assert _events(store, restore_row["job_id"]) == ["RESTORE_STEP_INTENT", "RESTORE_STEP_READBACK_VERIFIED"]
    assert [kind for kind, _value in backend.effects] == ["loopback.write", "loopback.write"]
    provider.close()


def test_loopback_ipc_loss_after_dispatch_is_unknown_and_never_compensated(
        tmp_path, monkeypatch, ledger_gate):
    from tests.test_windows_w15_loopback import BASELINE, loopback_plan

    harness = _harness(tmp_path, transport_factory=lambda server: LosingTransport(server, "loopback.write"))
    profile, store, backend = harness["profile"], harness["store"], harness["backend"]
    baseline = [dict(entry) for entry in BASELINE]
    backend.entries = [dict(entry) for entry in baseline]
    plan, apply_ref = loopback_plan(profile), "loopback-loss-apply"
    provider, authority = _daemon_authority(
        tmp_path, store, profile,
        [_grant(profile, "host.change.apply", apply_ref, plan.sha256, phase="APPLY")],
        "provider-loopback-loss")
    executor, _api = _native_executor(store, authority, profile, monkeypatch, tmp_path)
    with pytest.raises(ExecutionContractError) as unknown:
        executor.apply(plan, approval=resources.HostChangeApproval(plan.sha256, apply_ref))
    assert unknown.value.code == "HOST_CHANGE_LOOPBACK_RECOVERY_REQUIRED"
    assert unknown.value.safe_retry is False
    assert backend.entries == baseline + [target_entry(profile.windows_isolation)]
    assert [kind for kind, _value in backend.effects] == ["loopback.write"]
    admission = store.db.execute("SELECT * FROM host_control_admissions WHERE phase='APPLY'").fetchone()
    assert admission["state"] == "RECOVERY_REQUIRED"
    operation = store.get_operation(admission["operation_id"])
    assert operation["status"] == "UNKNOWN"
    assert operation["result"]["host_change_state"] == "RECOVERY_REQUIRED"
    assert operation["result"]["safe_retry"] is False
    assert harness["client"]._transport is None
    # Explicitly attempting the exact old admission on a new, healthy pipe
    # must still refuse: the uncertain first dispatch is durable and cannot
    # become a second write just because a connection was re-established.
    harness["client"]._transport_factory = lambda: SoftwareBrokerTransport(
        harness["server"], BROKER_PID, CLIENT_PID)
    harness["client"].open()
    harness["client"].note_admission(phase="APPLY", plan_sha256=plan.sha256,
                                      admission_id=admission["admission_id"])
    with pytest.raises(WindowsBrokerError) as replay:
        harness["client"].loopback_api().write(backend.entries)
    assert replay.value.safe_retry is False
    assert [kind for kind, _value in backend.effects] == ["loopback.write"]
    provider.close()


def test_admission_note_alone_authorizes_no_effect(tmp_path, monkeypatch):
    harness = _harness(tmp_path, ledger=False)
    profile, store = harness["profile"], harness["store"]
    plan = _provider_sublayer_plan(profile, with_filter=True)
    provider, authority = _daemon_authority(tmp_path, store, profile,
                                            [_grant(profile, "host.change.apply", "note-only",
                                                     plan.sha256, phase="APPLY")],
                                            "provider-note")
    executor, _api = _native_executor(store, authority, profile, monkeypatch, tmp_path)
    _payload, actions, baseline, use_v2 = executor._preflight_sequence(plan)
    admission = executor._admit(phase="APPLY", plan_sha256=plan.sha256,
                                approval=resources.HostChangeApproval(plan.sha256, "note-only"),
                                baseline=dict(baseline), plan=plan)
    assert harness["client"]._note == {"phase": "APPLY", "plan_sha256": plan.sha256,
                                      "admission_id": admission.admission_id}
    executor._start(admission)
    provider_action = next(item for item in actions if item["resource_kind"] == "wfp_provider")
    with pytest.raises(WindowsBrokerError) as refused:
        harness["client"].call("wfp.create_provider", {"action": dict(provider_action)})
    assert refused.value.code == "HOST_BROKER_ADMISSION_NO_PENDING_STEP"
    # Only the OBSERVE-phase preflight reached the broker side: the note, the
    # committed admission and the RUNNING job authorized no effect by themselves.
    assert [kind for kind, _key in harness["backend"].effects] == ["wfp.preflight"]
    assert harness["backend"].providers == harness["backend"].sublayers == {}
    harness["client"].close()
    provider.close()
    store.close()


def _planned_rows(profile, actions):
    rows = {}
    for action in actions:
        rows[action["action_id"]] = (dict(_row(profile, action))
                                      if action["resource_kind"] == "wfp_filter"
                                      else dict(action["expected_resource"]))
    return rows


def _restore_digest(profile, plan, actions, snapshot, expected_override=None):
    """Mirror the production restore fingerprint from the read-back snapshot."""
    expected = (dict(expected_override) if expected_override is not None else
                {item["action_id"]: sha256(_planned_rows(profile, actions)[item["action_id"]])
                 for item in actions})
    preliminary = changes._snapshot_sequence_dependencies(
        snapshot, profile, actions, phase="RESTORE", expected_resources=expected,
        admitted_plan_sha256=plan.sha256)
    body = {"schema": "comsol-mcp.host-change-restore/2", "profile_sha256": profile.sha256,
            "source_plan_sha256": plan.sha256, "source_receipt_sha256": None,
            "resource_hashes": [{"action_id": action["action_id"],
                                 "resource_kind": action["resource_kind"],
                                 "resource_key": action["resource_key"],
                                 "created_resource_sha256": expected[action["action_id"]]}
                                for action in actions],
            "dependency_sha256": preliminary["dependency_sha256"],
            "snapshot_sha256": preliminary["snapshot_sha256"]}
    return body, expected


def test_wfp_provider_sublayer_filter_apply_and_restore_over_the_broker(
        tmp_path, monkeypatch, ledger_gate):
    harness = _harness(tmp_path)
    profile, store, backend = harness["profile"], harness["store"], harness["backend"]
    plan = _provider_sublayer_plan(profile, with_filter=True)
    apply_ref = "broker-wfp-apply"
    provider, authority = _daemon_authority(tmp_path, store, profile,
                                            [_grant(profile, "host.change.apply", apply_ref,
                                                     plan.sha256, phase="APPLY")],
                                            "provider-wfp-apply")
    executor, _api = _native_executor(store, authority, profile, monkeypatch, tmp_path)
    receipt = executor.apply(plan, approval=resources.HostChangeApproval(plan.sha256, apply_ref))
    assert [item["resource_kind"] for item in receipt.actions] == [
        "wfp_provider", "wfp_sublayer", "wfp_filter"]
    apply_row = store.db.execute("SELECT * FROM host_control_admissions WHERE phase='APPLY'")
    assert apply_row.fetchone()["state"] == "APPLIED"
    assert backend.effects[:4] == [("wfp.preflight", 3), ("wfp.create_provider", PROVIDER_KEY),
                                   ("wfp.create_sublayer", backend.effects[2][1]),
                                   ("wfp.create_filter", backend.effects[3][1])]

    _payload, actions = changes._normalize_supported_actions(plan, profile)
    body, expected = _restore_digest(profile, plan, actions, backend.snapshot())
    body["source_receipt_sha256"] = receipt.receipt_sha256
    restore_sha = hashlib.sha256(changes._canonical(body).encode("utf-8")).hexdigest()
    restore_ref = "broker-wfp-restore"
    provider.close()
    provider = _write_provider(Path(tmp_path) / "provider-wfp-restore", profile, [
        _grant(profile, "host.change.apply", apply_ref, plan.sha256, phase="APPLY"),
        _grant(profile, "host.change.restore", restore_ref, restore_sha, phase="RESTORE",
               source_plan=plan.sha256, source_receipt=receipt.receipt_sha256)])
    authority.authorization_verifier = provider
    executor.provider = provider
    result = executor.restore(plan, receipt, authorization_ref=restore_ref)
    assert result["execution_state"] == "SUCCEEDED"
    assert backend.providers == backend.sublayers == backend.filters == {}
    restore_row = store.db.execute(
        "SELECT * FROM host_control_admissions WHERE phase='RESTORE'").fetchone()
    assert restore_row["state"] == "RESTORED"
    kinds = [kind for kind, _key in backend.effects]
    assert kinds == ["wfp.preflight", "wfp.create_provider", "wfp.create_sublayer",
                     "wfp.create_filter", "wfp.delete_filter", "wfp.delete_sublayer",
                     "wfp.delete_provider"]
    assert store.get_operation(restore_row["operation_id"])["status"] == "SUCCEEDED"
    harness["client"].close()
    provider.close()
    store.close()


def _events(store, job_id):
    rows = store.db.execute(
        "SELECT metadata FROM job_events WHERE job_id=? AND event=? ORDER BY id",
        (job_id, "HostControlMutationJournalV2")).fetchall()
    return [json.loads(row["metadata"])["event"] for row in rows]


def test_malformed_mutation_response_is_durable_unknown_and_closes_the_session(
        tmp_path, monkeypatch, ledger_gate):
    harness = _harness(tmp_path, transport_factory=lambda server: CorruptingTransport(
        server, "wfp.create_sublayer"))
    profile, store, backend, client = (harness["profile"], harness["store"],
                                      harness["backend"], harness["client"])
    plan = _provider_sublayer_plan(profile)
    provider, authority = _daemon_authority(tmp_path, store, profile,
                                            [_grant(profile, "host.change.apply", "corrupt-apply",
                                                     plan.sha256, phase="APPLY")],
                                            "provider-corrupt")
    executor, _api = _native_executor(store, authority, profile, monkeypatch, tmp_path)
    with pytest.raises(WindowsHostChangeError) as unknown:
        executor.apply(plan, approval=resources.HostChangeApproval(plan.sha256, "corrupt-apply"))
    assert unknown.value.code == "HOST_CHANGE_RECOVERY_REQUIRED"
    assert unknown.value.safe_retry is False
    admission = store.db.execute("SELECT * FROM host_control_admissions").fetchone()
    assert admission["state"] == "RECOVERY_REQUIRED"
    record = store.get_operation(admission["operation_id"])
    assert record["status"] == "UNKNOWN"
    assert record["result"]["execution_state"] == "UNKNOWN"
    assert record["result"]["host_change_state"] == "RECOVERY_REQUIRED"
    assert record["result"]["safe_retry"] is False
    assert _events(store, admission["job_id"]) == [
        "APPLY_STEP_INTENT", "APPLY_STEP_READBACK_VERIFIED", "APPLY_STEP_INTENT",
        "RECOVERY_REQUIRED"]
    # The broker really created the sublayer; the daemon must neither pretend
    # otherwise nor dispatch anything further in this session.
    assert len(backend.providers) == 1 and len(backend.sublayers) == 1
    assert client._transport is None
    with pytest.raises(WindowsBrokerError) as closed:
        client.call("wfp.delete_provider", {"action": {}, "expected_resource_sha256": "1" * 64})
    assert closed.value.code == "HOST_BROKER_SESSION_REQUIRED"
    # Exactly the two dispatched mutations, nothing after the ambiguous answer:
    # no retry, no compensation, no second create in this or any later call.
    assert [kind for kind, _key in backend.effects] == [
        "wfp.preflight", "wfp.create_provider", "wfp.create_sublayer"]
    provider.close()
    store.close()


def test_ipc_loss_after_dispatch_stays_unknown_and_blocks_replay(
        tmp_path, monkeypatch, ledger_gate):
    harness = _harness(tmp_path, transport_factory=lambda server: LosingTransport(
        server, "wfp.create_provider"))
    profile, store, backend, client = (harness["profile"], harness["store"],
                                      harness["backend"], harness["client"])
    plan = _provider_sublayer_plan(profile)
    ref = "ipc-loss"
    provider, authority = _daemon_authority(tmp_path, store, profile,
                                            [_grant(profile, "host.change.apply", ref,
                                                     plan.sha256, phase="APPLY")],
                                            "provider-loss")
    executor, _api = _native_executor(store, authority, profile, monkeypatch, tmp_path)
    with pytest.raises(WindowsHostChangeError) as unknown:
        executor.apply(plan, approval=resources.HostChangeApproval(plan.sha256, ref))
    assert unknown.value.code == "HOST_CHANGE_RECOVERY_REQUIRED"
    admission = store.db.execute("SELECT * FROM host_control_admissions").fetchone()
    assert admission["state"] == "RECOVERY_REQUIRED"
    assert store.get_operation(admission["operation_id"])["status"] == "UNKNOWN"
    assert [kind for kind, _key in backend.effects] == [
        "wfp.preflight", "wfp.create_provider"]
    # A later host-change request is a new admitted operation and the daemon
    # opens a fresh session for it; the consumed one-use authorization and the
    # fenced journal must still refuse any replay of the lost step.
    client.open()
    with pytest.raises(WindowsHostChangeError) as replay:
        executor.apply(plan, approval=resources.HostChangeApproval(plan.sha256, ref))
    # The lost create really happened, so the fresh observation refuses before
    # any new admission or effect: no automatic replay, no overwrite.
    assert replay.value.code == "HOST_CHANGE_WFP_RESOURCE_EXISTS"
    assert replay.value.safe_retry is False
    assert [kind for kind, _key in backend.effects] == [
        "wfp.preflight", "wfp.create_provider", "wfp.preflight"]
    assert len(backend.providers) == 1 and backend.sublayers == {}
    assert admission["state"] == "RECOVERY_REQUIRED"
    assert store.db.execute(
        "SELECT count(*) FROM host_control_admissions").fetchone()[0] == 1
    provider.close()
    store.close()


def test_daemon_session_failure_reports_unknown_recovery_required(tmp_path):
    profile = _pinned_profile()

    def failing_factory():
        raise ConnectionError("broker pipe is not listening")

    client = WindowsHostBrokerClient(profile, identity_api=None,
                                     transport_factory=failing_factory)
    with pytest.raises(WindowsHostChangeError) as refused:
        ControlDaemon._open_host_broker_scope(None, client, "preflight-row-identity")
    assert refused.value.code == "HOST_CHANGE_BROKER_SESSION_UNKNOWN"
    assert refused.value.safe_retry is False
    assert refused.value.details["execution_state"] == "UNKNOWN"
    assert refused.value.details["host_change_state"] == "RECOVERY_REQUIRED"


@pytest.mark.parametrize("phase", ["APPLY", "RESTORE"])
@pytest.mark.parametrize("failure_stage", ["resolution", "handshake"])
def test_failed_initial_broker_handshake_cannot_reuse_authorization_after_restart(
        tmp_path, monkeypatch, phase, failure_stage):
    """A pre-admission IPC failure consumes this exact authorization once."""
    from comsol_mcp import _windows_t037, _windows_wfp_mutation_owner

    profile = _pinned_profile()
    wrapper = WindowsT037ProfileV2(profile, "d" * 64, {}, "fixture")
    authority = SimpleNamespace(authorize_operation=lambda *_args: None)
    provider = object()
    client = object()
    calls = []
    executor = SimpleNamespace(profile=profile, provider=provider, authority=authority,
                               api=object())
    store_path = tmp_path / "preflight-operations.sqlite3"

    def reject_open(_client, _scope_owner):
        calls.append("open")
        raise WindowsHostChangeError(
            "HOST_CHANGE_BROKER_SESSION_UNKNOWN", "injected lost handshake",
            safe_retry=False, stage="execution",
            details={"execution_state": "UNKNOWN", "host_change_state": "RECOVERY_REQUIRED"})

    def resolve(_profile):
        calls.append("resolve")
        if failure_stage == "resolution":
            raise ExecutionContractError("HOST_BROKER_IDENTITY_MISMATCH", "injected identity drift")
        return client

    owner = SimpleNamespace(
        _windows_t037_profile=wrapper, _windows_t037_profile_path="trusted-profile.json",
        project_authority=authority, store=OperationStore(store_path),
        _host_change_plan_uses_broker=lambda _plan: True,
        _ensure_host_broker_client=resolve,
        _open_host_broker_scope=reject_open,
    )
    request = SimpleNamespace(
        profile_source_sha256=wrapper.source_sha256, profile_sha256=profile.sha256,
        project_id=profile.project_id, plan=_plan(profile), phase=phase,
        receipt=None, authorization_ref="single-use-preflight-reference", approval=None,
        provider=provider, authority=authority)
    monkeypatch.setattr(_windows_t037, "load_trusted_profile", lambda _path: wrapper)
    monkeypatch.setattr(_windows_wfp_mutation_owner, "registry", lambda _api: None)
    monkeypatch.setattr(changes.WindowsHostChangeExecutor, "from_trusted_profile_path",
                        lambda **_kwargs: executor)
    with pytest.raises(ExecutionContractError) as first:
        ControlDaemon._execute_registered_host_control(owner, request, {"executor": None})
    assert first.value.details["execution_state"] == "UNKNOWN"
    assert first.value.details["host_change_state"] == "RECOVERY_REQUIRED"
    assert first.value.safe_retry is False
    row = owner.store.db.execute(
        "SELECT status,result,metadata FROM operations WHERE operation='host.broker.preflight'"
    ).fetchone()
    assert row["status"] == "UNKNOWN"
    assert json.loads(row["result"])["host_change_state"] == "RECOVERY_REQUIRED"
    assert request.authorization_ref not in row["metadata"]
    owner.store.close()
    owner.store = OperationStore(store_path)
    with pytest.raises(ExecutionContractError) as replay:
        ControlDaemon._execute_registered_host_control(owner, request, {"executor": None})
    assert replay.value.code == "HOST_CHANGE_BROKER_PREFLIGHT_REPLAY"
    assert replay.value.safe_retry is False
    assert replay.value.details["host_change_state"] == "RECOVERY_REQUIRED"
    assert calls == (["resolve"] if failure_stage == "resolution" else ["resolve", "open"])
    owner.store.close()


@pytest.mark.parametrize("changed_field", [None, "phase", "plan"])
def test_unsettled_broker_preflight_refuses_same_reference_after_reopen(tmp_path, changed_field):
    """A crash immediately after reservation and body drift cannot reopen the pipe."""
    path = tmp_path / "preflight-crash.sqlite3"
    owner = SimpleNamespace(store=OperationStore(path))
    request = SimpleNamespace(
        authorization_ref="one-use", plan=SimpleNamespace(sha256="1" * 64),
        phase="APPLY", project_id="project", profile_sha256="2" * 64, receipt=None)
    claim = ControlDaemon._claim_host_broker_preflight(owner, request)
    assert owner.store.get_operation(claim[0])["status"] == "UNKNOWN"
    owner.store.close()
    owner.store = OperationStore(path)
    if changed_field == "phase":
        request.phase = "RESTORE"
    elif changed_field == "plan":
        request.plan = SimpleNamespace(sha256="3" * 64)
    with pytest.raises(ExecutionContractError) as replay:
        ControlDaemon._claim_host_broker_preflight(owner, request)
    assert replay.value.code == "HOST_CHANGE_BROKER_PREFLIGHT_REPLAY"
    assert replay.value.safe_retry is False
    owner.store.close()


def test_broker_preflight_failed_unknown_persistence_still_blocks_replay_after_restart(
        tmp_path, monkeypatch):
    """A committed reservation cannot be replayed if its UNKNOWN write fails."""
    path = tmp_path / "preflight-persistence.sqlite3"
    owner = SimpleNamespace(store=OperationStore(path))
    request = SimpleNamespace(
        authorization_ref="one-use", plan=SimpleNamespace(sha256="1" * 64),
        phase="APPLY", project_id="project", profile_sha256="2" * 64, receipt=None)

    def fail_finish(*_args, **_kwargs):
        raise OSError("injected persistence failure")

    monkeypatch.setattr(owner.store, "finish", fail_finish)
    with pytest.raises(ExecutionContractError) as uncertain:
        ControlDaemon._claim_host_broker_preflight(owner, request)
    assert uncertain.value.code == "HOST_CHANGE_BROKER_PREFLIGHT_UNKNOWN"
    assert uncertain.value.details["execution_state"] == "UNKNOWN"
    owner.store.close()
    owner.store = OperationStore(path)
    owner.store.reconcile_after_restart()
    with pytest.raises(ExecutionContractError) as replay:
        ControlDaemon._claim_host_broker_preflight(owner, request)
    assert replay.value.code == "HOST_CHANGE_BROKER_PREFLIGHT_REPLAY"
    assert replay.value.safe_retry is False
    owner.store.close()


def test_concurrent_broker_preflights_consume_authorization_once(tmp_path):
    """Separate store connections cannot both pass the one-use reservation."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "preflight-concurrent.sqlite3"
    owners = [SimpleNamespace(store=OperationStore(path)) for _ in range(2)]
    request = SimpleNamespace(
        authorization_ref="one-use", plan=SimpleNamespace(sha256="1" * 64),
        phase="APPLY", project_id="project", profile_sha256="2" * 64, receipt=None)
    start = threading.Barrier(2)

    def claim(owner):
        start.wait()
        try:
            ControlDaemon._claim_host_broker_preflight(owner, request)
            return "CLAIMED"
        except ExecutionContractError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(claim, owners))
    assert sorted(outcomes) == ["CLAIMED", "HOST_CHANGE_BROKER_PREFLIGHT_REPLAY"]
    assert owners[0].store.db.execute(
        "SELECT count(*) FROM operations WHERE operation='host.broker.preflight'"
    ).fetchone()[0] == 1
    for owner in owners:
        owner.store.close()


@pytest.mark.parametrize("drift", ["state", "job_metadata", "unknown_result", "request_identity"])
def test_broker_preflight_refuses_state_drift_before_terminal_settlement(tmp_path, drift):
    owner = SimpleNamespace(store=OperationStore(tmp_path / "preflight-drift.sqlite3"))
    request = SimpleNamespace(
        authorization_ref="one-use", plan=SimpleNamespace(sha256="1" * 64),
        phase="APPLY", project_id="project", profile_sha256="2" * 64, receipt=None)
    claim = ControlDaemon._claim_host_broker_preflight(owner, request)
    if drift == "state":
        owner.store.update_job(claim[1], "RUNNING")
    elif drift == "job_metadata":
        owner.store.db.execute("UPDATE jobs SET metadata='{}' WHERE job_id=?", (claim[1],))
    elif drift == "unknown_result":
        owner.store.db.execute("UPDATE operations SET result='{}' WHERE operation_id=?", (claim[0],))
    else:
        owner.store.db.execute("UPDATE operations SET request_id='changed' WHERE operation_id=?", (claim[0],))
    with pytest.raises(ExecutionContractError) as refused:
        ControlDaemon._settle_host_broker_preflight(owner, claim)
    assert refused.value.code == "HOST_CHANGE_BROKER_PREFLIGHT_UNKNOWN"
    assert refused.value.safe_retry is False
    assert owner.store.get_operation(claim[0])["status"] != "SUCCEEDED"
    owner.store.close()


@pytest.mark.parametrize("drift", ["job_metadata", "request_identity"])
def test_broker_preflight_refuses_drift_on_initial_reservation_readback(tmp_path, monkeypatch, drift):
    owner = SimpleNamespace(store=OperationStore(tmp_path / "preflight-initial-drift.sqlite3"))
    request = SimpleNamespace(
        authorization_ref="one-use", plan=SimpleNamespace(sha256="1" * 64),
        phase="APPLY", project_id="project", profile_sha256="2" * 64, receipt=None)
    finish = owner.store.finish

    def finish_then_drift(operation_id, **kwargs):
        result = finish(operation_id, **kwargs)
        if drift == "job_metadata":
            owner.store.db.execute("UPDATE jobs SET metadata='{}' WHERE operation_id=?", (operation_id,))
        else:
            owner.store.db.execute("UPDATE operations SET request_id='changed' WHERE operation_id=?", (operation_id,))
        return result

    monkeypatch.setattr(owner.store, "finish", finish_then_drift)
    with pytest.raises(ExecutionContractError) as refused:
        ControlDaemon._claim_host_broker_preflight(owner, request)
    assert refused.value.code == "HOST_CHANGE_BROKER_PREFLIGHT_UNKNOWN"
    assert refused.value.safe_retry is False
    owner.store.close()


@pytest.mark.parametrize("close_fails", [False, True])
def test_pre_admission_broker_read_failure_is_unknown_and_fences_session(close_fails):
    calls = []

    class Client:
        def close(self):
            calls.append("close")
            if close_fails:
                raise OSError("close outcome unknown")

    class Adapter:
        def observe_snapshot(self):
            calls.append("observe")
            raise ConnectionError("pipe lost during preflight")

    boundary = changes._BrokerEffectBoundary(Client(), Adapter())
    with pytest.raises(WindowsHostChangeError) as refused:
        boundary.observe_snapshot()
    assert calls == ["observe", "close"]
    assert refused.value.code == "ConnectionError"
    assert refused.value.safe_retry is False
    assert refused.value.details["execution_state"] == "UNKNOWN"
    assert refused.value.details["host_change_state"] == "RECOVERY_REQUIRED"
    if close_fails:
        assert refused.value.details["close_cause_code"] == "OSError"


def test_daemon_session_close_failure_reports_unknown_without_retry():
    calls = []

    class Scope:
        def release(self):
            calls.append("close")
            raise OSError("indeterminate pipe close")

    with pytest.raises(WindowsHostChangeError) as refused:
        ControlDaemon._close_host_broker_scope(None, Scope())
    assert calls == ["close"]
    assert refused.value.code == "HOST_CHANGE_BROKER_SESSION_UNKNOWN"
    assert refused.value.safe_retry is False
    assert refused.value.details == {"cause_code": "OSError", "execution_state": "UNKNOWN",
                                      "host_change_state": "RECOVERY_REQUIRED"}


def test_daemon_does_not_return_success_when_broker_close_is_unknown(tmp_path, monkeypatch):
    from comsol_mcp import _windows_t037, _windows_wfp_mutation_owner

    profile = _pinned_profile()
    wrapper = WindowsT037ProfileV2(profile, "d" * 64, {}, "fixture")
    calls = []
    authority = SimpleNamespace(authorize_operation=lambda *_args: None)
    provider = object()

    class Client:
        def release(self):
            calls.append("close")
            raise OSError("indeterminate pipe close")

    client = Client()
    executor = SimpleNamespace(profile=profile, provider=provider, authority=authority,
                               api=object(), restore=lambda *_a, **_kw:
                               calls.append("restore") or {"success": True})
    owner = SimpleNamespace(
        _windows_t037_profile=wrapper, _windows_t037_profile_path="trusted-profile.json",
        project_authority=authority, store=OperationStore(tmp_path / "preflight.sqlite3"),
        _host_change_plan_uses_broker=lambda _plan: True,
        _ensure_host_broker_client=lambda _profile: client,
        _open_host_broker_scope=lambda c, _scope_owner: calls.append("open") or c,
        _close_host_broker_scope=lambda scope: ControlDaemon._close_host_broker_scope(None, scope))
    request = SimpleNamespace(profile_source_sha256=wrapper.source_sha256,
                              profile_sha256=profile.sha256, project_id=profile.project_id,
                              plan=_plan(profile), phase="RESTORE", receipt=object(),
                              authorization_ref="restore", provider=provider, authority=authority)
    monkeypatch.setattr(_windows_t037, "load_trusted_profile", lambda _path: wrapper)
    monkeypatch.setattr(_windows_wfp_mutation_owner, "registry", lambda _api: None)
    monkeypatch.setattr(changes.WindowsHostChangeExecutor, "from_trusted_profile_path",
                        lambda **_kwargs: executor)
    with pytest.raises(WindowsHostChangeError) as refused:
        ControlDaemon._execute_registered_host_control(owner, request, {"executor": None})
    assert calls == ["open", "restore", "close"]
    assert refused.value.safe_retry is False
    assert refused.value.details["execution_state"] == "UNKNOWN"
    assert refused.value.details["host_change_state"] == "RECOVERY_REQUIRED"
    owner.store.close()


@pytest.mark.parametrize("kind", ["filter", "loopback"])
@pytest.mark.parametrize("phase", ["APPLY", "RESTORE"])
@pytest.mark.parametrize("settlement", ["ok", "close_unknown", "owner_drift", "preflight_store_unknown",
                                        "admission_note_unknown"])
def test_daemon_settles_broker_before_final_result(
        tmp_path, monkeypatch, ledger_gate, broker_v11_gate, kind, phase, settlement):
    """A close failure after readback must precede the durable success receipt."""
    from comsol_mcp import _windows_t037, _windows_t037_qualification, _windows_wfp_mutation_owner
    from tests.test_windows_w15_loopback import BASELINE, loopback_plan, restore_grant

    harness = _harness(tmp_path)
    profile, store, backend = harness["profile"], harness["store"], harness["backend"]
    baseline = [dict(entry) for entry in BASELINE]
    if kind == "loopback":
        backend.entries = [dict(entry) for entry in baseline]
        plan = loopback_plan(profile)
    else:
        provider_row, sublayer_row = _present_dependency_rows(profile)
        backend.providers[PROVIDER_KEY.casefold()] = dict(provider_row)
        backend.sublayers[SUBLAYER_KEY.casefold()] = dict(sublayer_row)
        plan = _plan(profile)
    apply_ref, restore_ref = "close-unknown-apply", "close-unknown-restore"
    provider, authority = _daemon_authority(
        tmp_path, store, profile,
        [_grant(profile, "host.change.apply", apply_ref, plan.sha256, phase="APPLY")],
        "provider-close-unknown-apply")
    receipt = None
    if phase == "RESTORE":
        original, _api = _native_executor(store, authority, profile, monkeypatch, tmp_path)
        receipt = original.apply(plan, approval=resources.HostChangeApproval(plan.sha256, apply_ref))
        if kind == "loopback":
            restore = restore_grant(profile, plan, receipt, baseline, ref=restore_ref)
        else:
            _payload, actions = changes._normalize_supported_actions(plan, profile)
            body, _expected = _restore_digest(profile, plan, actions, backend.snapshot())
            body["source_receipt_sha256"] = receipt.receipt_sha256
            restore_sha = hashlib.sha256(changes._canonical(body).encode("utf-8")).hexdigest()
            restore = _grant(profile, "host.change.restore", restore_ref, restore_sha,
                             phase="RESTORE", source_plan=plan.sha256,
                             source_receipt=receipt.receipt_sha256)
        provider.close()
        provider = _write_provider(Path(tmp_path) / "provider-close-unknown-restore", profile, [
            _grant(profile, "host.change.apply", apply_ref, plan.sha256, phase="APPLY"), restore])
        authority.authorization_verifier = provider

    executor, _api = _native_executor(store, authority, profile, monkeypatch, tmp_path)
    wrapper = WindowsT037ProfileV2(profile, "d" * 64, {}, "fixture")
    calls = []

    # Earlier setup uses a session to seed RESTORE. The real daemon scope must
    # own its own freshly authenticated session, including its close-once rule.
    harness["client"].close()

    class ObservedScope:
        def __init__(self, scope):
            self.scope = scope
            self.released = False

        def release(self):
            if self.released:
                return
            self.released = True
            calls.append("close")
            self.scope.release()
            if settlement == "close_unknown":
                raise OSError("indeterminate pipe close")

    def open_scope(client, scope_owner):
        calls.append("open")
        return ObservedScope(ControlDaemon._open_host_broker_scope(None, client, scope_owner))

    owner = SimpleNamespace(
        _windows_t037_profile=wrapper, _windows_t037_profile_path="trusted-profile.json",
        project_authority=authority, store=store, _retained_host_control_executors={},
        _host_change_plan_uses_broker=lambda _plan: True,
        _ensure_host_broker_client=lambda _profile: harness["client"],
        _open_host_broker_scope=open_scope,
        _close_host_broker_scope=lambda scope: ControlDaemon._close_host_broker_scope(None, scope),
        _qualified_launch_scope_verifier=lambda _admission: lambda _birth: False)
    request = SimpleNamespace(
        profile_source_sha256=wrapper.source_sha256, profile_sha256=profile.sha256,
        project_id=profile.project_id, plan=plan, phase=phase, receipt=receipt,
        authorization_ref=apply_ref if phase == "APPLY" else restore_ref,
        approval=resources.HostChangeApproval(plan.sha256, apply_ref),
        provider=provider, authority=authority)
    record = {"key": ("fixture", phase), "executor": None}
    if settlement == "owner_drift":
        original_finish = executor._finish_apply

        def drift_before_finish(admission, result):
            record["key"] = ("changed-owner",)
            return original_finish(admission, result)

        executor._finish_apply = drift_before_finish
    monkeypatch.setattr(_windows_t037, "load_trusted_profile", lambda _path: wrapper)
    monkeypatch.setattr(_windows_t037_qualification, "enroll_executor", lambda *_args: None)
    monkeypatch.setattr(_windows_wfp_mutation_owner, "registry", lambda _api: None)
    monkeypatch.setattr(changes.WindowsHostChangeExecutor, "from_trusted_profile_path",
                        lambda **_kwargs: executor)
    if settlement == "preflight_store_unknown":
        def uncertain_preflight_finish(**_kwargs):
            raise OSError("injected settlement persistence failure")

        monkeypatch.setattr(store, "settle_windows_broker_preflight", uncertain_preflight_finish)
    if settlement == "admission_note_unknown":
        def uncertain_note(**_kwargs):
            raise ExecutionContractError("HOST_BROKER_BINDING_UNKNOWN", "injected admission-note loss")

        monkeypatch.setattr(harness["client"], "note_admission", uncertain_note)
    if settlement != "ok":
        with pytest.raises(ExecutionContractError) as refused:
            ControlDaemon._execute_registered_host_control(owner, request, record)
        assert refused.value.safe_retry is False
    else:
        result = ControlDaemon._execute_registered_host_control(owner, request, record)
        assert result is not None
    admission = store.db.execute(
        "SELECT * FROM host_control_admissions WHERE phase=?", (phase,)).fetchone()
    operation = store.get_operation(admission["operation_id"])
    assert operation["status"] == ("SUCCEEDED" if settlement == "ok" else "UNKNOWN")
    assert operation["result"]["execution_state"] == ("SUCCEEDED" if settlement == "ok" else "UNKNOWN")
    if settlement != "ok":
        assert operation["result"]["host_change_state"] == "RECOVERY_REQUIRED"
        with pytest.raises(WindowsBrokerError) as replay:
            harness["admission_authority"].verify_admission(
                admission_id=admission["admission_id"], phase=phase,
                plan_sha256=admission["plan_sha256"], profile_sha256=profile.sha256,
                op=("loopback.write" if kind == "loopback" else
                    ("wfp.create_filter" if phase == "APPLY" else "wfp.delete_filter")),
                payload={}, session={"client_pid": CLIENT_PID})
        assert replay.value.code == "HOST_BROKER_ADMISSION_NOT_RUNNING"
    assert operation["result"]["safe_retry"] is False
    preflight = store.db.execute(
        "SELECT status FROM operations WHERE operation='host.broker.preflight'"
    ).fetchone()
    assert preflight["status"] == ("SUCCEEDED" if settlement == "ok" else "UNKNOWN")
    assert calls == ["open", "close"]
    mutation = "loopback.write" if kind == "loopback" else (
        "wfp.create_filter" if phase == "APPLY" else "wfp.delete_filter")
    expected_effects = 2 if kind == "loopback" and phase == "RESTORE" else 1
    if settlement == "admission_note_unknown":
        expected_effects -= 1
    assert sum(effect == mutation for effect, _value in backend.effects) == expected_effects
    provider.close()


def test_daemon_installs_one_pinned_client_and_reuses_it(tmp_path):
    profile = _pinned_profile()
    owner = SimpleNamespace(_host_broker_client_owner=None)
    first = ControlDaemon._ensure_host_broker_client(owner, profile)
    assert isinstance(first, WindowsHostBrokerClient)
    assert first.profile.sha256 == profile.sha256
    assert owner._host_broker_client_owner is first
    second = ControlDaemon._ensure_host_broker_client(owner, profile)
    assert second is first
    assert host_broker_client_for_profile(profile) is first
    install_host_broker_client(None)
    assert ControlDaemon._ensure_host_broker_client(
        owner, _profile()) is None
    assert owner._host_broker_client_owner is first


@pytest.mark.parametrize("resource_kind", ["windows_service", "appcontainer_profile"])
def test_non_broker_leaf_installs_client_before_native_executor_without_opening_pipe(
        tmp_path, monkeypatch, resource_kind):
    """A fresh daemon must still construct an executor for other host leaves."""
    from comsol_mcp import _windows_t037, _windows_wfp_mutation_owner

    profile = _pinned_profile()
    wrapper = WindowsT037ProfileV2(
        profile, "d" * 64, {"device": profile.root.volume_id, "inode": profile.root.file_id},
        "windows-read-control-owner-dacl-persistent-acls")
    store = OperationStore(tmp_path / "operations.sqlite3")
    provider, authority = _daemon_authority(tmp_path, store, profile, [], "non-broker-leaf")
    plan = SimpleNamespace(as_dict=lambda: {"change_manifest": [{"resource_kind": resource_kind}]})
    request = SimpleNamespace(
        profile_source_sha256=wrapper.source_sha256, profile_sha256=profile.sha256,
        project_id=profile.project_id, plan=plan, phase="RESTORE", receipt={},
        authorization_ref="test-only", provider=provider, authority=authority)
    owner = SimpleNamespace(
        _windows_t037_profile=wrapper, _windows_t037_profile_path="trusted-profile.json",
        _host_broker_client_owner=None, project_authority=authority, store=store,
        _host_change_plan_uses_broker=ControlDaemon._host_change_plan_uses_broker)
    owner._ensure_host_broker_client = lambda item: ControlDaemon._ensure_host_broker_client(owner, item)
    owner._open_host_broker_session = lambda _client: pytest.fail("non-broker leaf opened the pipe")
    monkeypatch.setattr(_windows_t037, "load_trusted_profile", lambda _path: wrapper)
    monkeypatch.setattr(_windows_wfp_mutation_owner, "registry", lambda _api: None)

    def construct(**_kwargs):
        executor, _ = _native_executor(store, authority, profile, monkeypatch, tmp_path)
        assert executor._host_broker_client is owner._host_broker_client_owner
        executor.restore = lambda *_args, **_kw: {"leaf": resource_kind}
        return executor

    monkeypatch.setattr(changes.WindowsHostChangeExecutor, "from_trusted_profile_path", construct)
    try:
        result = ControlDaemon._execute_registered_host_control(owner, request, {"executor": None})
        assert result == {"leaf": resource_kind}
        assert owner._host_broker_client_owner is host_broker_client_for_profile(profile)
    finally:
        provider.close()
        store.close()


def test_a_created_pipe_with_an_unproven_descriptor_release_is_retained_not_served():
    """An ambiguous native bookkeeping result must not become a working broker.

    CreateNamedPipeW really created the pinned first instance, and LocalFree
    answered with the block's own address.  Neither "the create failed" nor
    "everything is fine" is provable, so the created HANDLE is parked: never
    closed, never served on, never re-created, and the SSDL block is never
    handed to LocalFree a second time.  (The native pipe itself stays NOT_RUN;
    this exercises the production create_pipe wrapper over stand-in DLL
    entries, imported from the broker unit module.)
    """
    from comsol_mcp import _windows_t037_privileged_broker as broker
    from tests.test_windows_t037_privileged_broker import (
        _FakeNativeApi, _profile_with_broker)

    class _SurvivingFree(_FakeNativeApi):
        def call_LocalFree(self, pointer):
            value = getattr(pointer, "value", pointer)
            self.freed.append(int(value) if isinstance(value, int) else str(value or ""))
            return self.descriptor_address          # the block survived the release

    profile = _profile_with_broker()
    api = _SurvivingFree(accept_states=["CONNECTED"])
    sddl = broker.broker_pipe_sddl(profile)
    retained = broker._RETAINED_UNPROVEN_PIPE_HANDLES
    saved = list(retained)
    try:
        with pytest.raises(broker.WindowsBrokerError) as caught:
            api.create_pipe(r"\\.\pipe\comsol-mcp-host-broker", sddl)
        assert caught.value.code == "HOST_BROKER_PIPE_SSDL_FREE_UNKNOWN"
        assert caught.value.safe_retry is False
        assert len(retained) == len(saved) + 1, retained
        record = retained[-1]
        assert record["handle"] == 1234 and record["closed"] is False
        assert record["served"] is False and record["created_again"] is False
        # The created instance is never closed behind the unproven release...
        assert 1234 not in api.closed
        # ...and the block is freed exactly once, never re-attempted.
        assert api.freed == [api.descriptor_address]
        # A second create on this API object is refused before any new native
        # call: no second host effect over the pinned FIRST_PIPE_INSTANCE name.
        with pytest.raises(broker.WindowsBrokerError) as second:
            api.create_pipe(r"\\.\pipe\comsol-mcp-host-broker", sddl)
        assert second.value.code == "HOST_BROKER_PIPE_SSDL_FREE_UNKNOWN"
        assert api.freed == [api.descriptor_address]
        assert len(retained) == len(saved) + 1

        # A definite create failure stays a definite refusal: the absence of the
        # instance is observed directly, while the unproven release is recorded
        # on the answer instead of being dropped.
        class _FailedCreate(_SurvivingFree):
            def call_CreateNamedPipeW(self, *args):
                return 0

        failed = _FailedCreate(accept_states=["CONNECTED"])
        with pytest.raises(broker.WindowsBrokerError) as refused:
            failed.create_pipe(r"\\.\pipe\comsol-mcp-host-broker", sddl)
        assert refused.value.code == "HOST_BROKER_PIPE_CREATE_FAILED"
        assert refused.value.details == {"ssdl_block_released": "UNKNOWN"}
        assert failed.freed == [failed.descriptor_address]
    finally:
        retained[:] = saved
