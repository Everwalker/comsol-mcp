"""Restricted-token + stdio handle handoff for one broker birth: proven and refused.

The Session-0 (sid_type=1) broker performs the real CreateProcessAsUserW for a
birth the sid_type=3 ControlDaemon was admitted for.  The wire never carries
authority and never pushes a handle: the daemon publishes only integers naming
objects in its own handle table (its original submitted primary token slot and
its stdio pipes), and the broker resolves each integer inside the handle table of
the process the pipe authenticated by PID plus the raw creation FILETIME,
duplicates it into its own process, and reads the duplicate back with its own OS
queries.  These checks pin what that read-back must prove and what is refused.

The pulled token must be exactly the peer's live primary token with every
privilege except SeChangeNotifyPrivilege deleted: same TokenUser, same
AuthenticationId, same group rows, same restricting SID rows (which must carry
the pinned service SID plus SERVICE_SID_WRITE_WELL_KNOWN), same integrity label,
a distinct TokenId, TokenPrimary, never AppContainer.  The peer PID must still
carry the creation FILETIME this session authenticated before anything is
pulled, so a recycled PID or restarted daemon is useless.  The broker never
duplicates its own LocalSystem token, and its own authenticated pipe can never
become child stdio.  One verified handoff per birth is handed to the native
create exactly once: a forged, unreadable, abandoned or already-used handoff is
never re-pulled, and an interrupted read stays unproven rather than a pass.

Every check drives the production launch authority, broker server, claim
journal, desktop record and native create path.  Only the OS handle/token
queries, the private desktop object and the child are stand-ins: no native
Windows or COMSOL acceptance is claimed (native Windows/COMSOL = NOT_RUN).
"""
from __future__ import annotations

import ctypes
import hashlib
import inspect
import ntpath
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from comsol_mcp import _windows_t037 as win
from comsol_mcp import _windows_t037_desktop as desktop_module
from comsol_mcp import _windows_t037_primary as primary
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._operation_store import LAUNCH_BIRTH_ABANDONED_EVENT, OperationStore
from comsol_mcp._w26_os_resources import LaunchImage, ResourcePolicyError
from comsol_mcp._windows_loopback_exemption import sid_bytes_from_text
from comsol_mcp._windows_t037_desktop import ERROR_DESKTOP_FAILED, PrivateDesktopError
from comsol_mcp._windows_t037_broker_birth import (
    ALLOWED_BIRTH_PRIVILEGE, OperationStoreLaunchAdmissionAuthority)
from comsol_mcp._windows_t037_privileged_broker import (
    LAUNCH_REQUIRED_FLAGS, LOCAL_SYSTEM_SID, SERVICE_SID_WRITE_WELL_KNOWN,
    BrokerEffectClaimJournal, BrokerEffectUnknown, SoftwareBrokerTransport, WindowsBrokerError,
    WindowsBrokerEffectUnknownError, WindowsHostBrokerClient, WindowsHostBrokerServer,
    WindowsNativeBrokerBackend, _CANONICAL_MODULE_NAME, service_main_for,
    validate_launch_token_authority)
from tests.test_windows_host_change import SERVER_PATH, SERVICE_SID
from tests.test_windows_t037_broker_birth import (
    APPLY_HASH, HOST_ID, PROJECT_ID, QUALIFICATION_ADMISSION, QUALIFICATION_PLAN,
    START_HASH, _admission, _operations)
from tests.test_windows_t037_privileged_broker import (
    BROKER_BIRTH, BROKER_BIRTH_HEX, BROKER_NAME, BROKER_PID, BROKER_SID, CLIENT_BIRTH,
    CLIENT_BIRTH_HEX, CLIENT_FILETIME, CLIENT_PID, LEDGER_WRITERS, STATE_PIN, STORE_PIN,
    FakeAclIdentity, FakeIdentityApi, _profile_with_broker)

REPO = Path(__file__).resolve().parent.parent
BS = chr(92)
TOKEN_CODE = "HOST_BROKER_LAUNCH_TOKEN_PROVENANCE_UNVERIFIED"
FORGED = "HOST_BROKER_BIRTH_TOKEN_FORGED"
REPLAYED = "HOST_BROKER_BIRTH_TOKEN_REPLAYED"
UNOBSERVED = "HOST_BROKER_BIRTH_TOKEN_UNOBSERVED"
STDIO_FORGED = "HOST_BROKER_BIRTH_STDIO_FORGED"
UNVERIFIED = "HOST_BROKER_BIRTH_TOKEN_UNVERIFIED"

# The peer's live token as the pinned RESTRICTED(3) ControlDaemon really looks:
# LocalSystem TokenUser, the pinned service SID in TokenGroups, and the service
# SID plus the write well-known SID in TOKEN_RESTRICTED_SIDS.
SOURCE_GROUPS = ((LOCAL_SYSTEM_SID, 7), (SERVICE_SID, 0), ("S-1-5-11", 0))
SOURCE_RESTRICTED = ((SERVICE_SID, 0), (SERVICE_SID_WRITE_WELL_KNOWN, 0), ("S-1-1-0", 0))
SOURCE_PRIVILEGES = ((23, ALLOWED_BIRTH_PRIVILEGE, 3), (20, "SeShutdownPrivilege", 0),
                     (19, "SeBackupPrivilege", 0), (43, "SeUndockPrivilege", 0))
REDUCED_PRIVILEGES = ((23, ALLOWED_BIRTH_PRIVILEGE, 3),)
INTEGRITY_SID = "S-1-16-16384"
SOURCE_AUTH_ID = 141_716
SOURCE_TOKEN_ID = 0x1111_0000_0000_0001
CANDIDATE_TOKEN_ID = 0x2222_0000_0000_0002
PIPE_DEVICE_STDIO = BS + BS + "Device" + BS + "NamedPipe" + BS + "comsol-mcp-daemon-io"
PIPE_DEVICE_BROKER = (BS + BS + "Device" + BS + "NamedPipe" + BS
                      + _profile_with_broker().windows_isolation.broker.pipe_name.split(BS)[-1])


def _observation(*, token_id, authentication_id=SOURCE_AUTH_ID, user_sid=LOCAL_SYSTEM_SID,
                 kind="primary", appcontainer=False, groups=SOURCE_GROUPS,
                 restricted=SOURCE_RESTRICTED, privileges=REDUCED_PRIVILEGES,
                 integrity_sid=INTEGRITY_SID, integrity_attributes=0x60, omit=()):
    observation = {"state": "OBSERVED", "token_kind": kind,
                   "is_appcontainer": appcontainer, "user_sid": user_sid,
                   "token_id": token_id, "authentication_id": authentication_id,
                   "modified_id": token_id + 1,
                   "groups": [{"sid": text, "attributes": attrs} for text, attrs in groups],
                   "restricted_sids": [{"sid": text, "attributes": attrs}
                                       for text, attrs in restricted],
                   "privileges": [{"luid": luid, "name": name, "attributes": attrs}
                                  for luid, name, attrs in privileges],
                   "integrity_sid": integrity_sid,
                   "integrity_attributes": integrity_attributes}
    for key in omit:
        observation.pop(key, None)
    return observation


def source_token(**changes):
    values = {"token_id": SOURCE_TOKEN_ID, "privileges": SOURCE_PRIVILEGES}
    values.update(changes)
    return _observation(**values)


def reduced_token(**changes):
    values = {"token_id": CANDIDATE_TOKEN_ID}
    values.update(changes)
    return _observation(**values)


def stdio_rows(count=3, *, object_type="pipe", inheritable=True, path=PIPE_DEVICE_STDIO):
    return [{"object_type": object_type, "inheritable": inheritable, "object_path": path}
            for _index in range(count)]


IMAGE_BYTES = b"W30 software stand-in launch image content"


def _image_sha256(path, table):
    """Only the file open is scripted; the pinned-content comparison stays real."""
    return hashlib.sha256(table[str(path)]).hexdigest()


def _profile_with_server_image(image_path, image_sha256):
    """Pin the server launch image to the content this birth actually carries."""
    profile = _profile_with_broker()
    images = [item if item.role != "server" else LaunchImage(
        "server", str(image_path), image_sha256, item.argv_sha256)
        for item in profile.launch_images]
    return replace(profile, launch_images=tuple(images))


def _image(profile, role="server"):
    return next(item for item in profile.launch_images if item.role == role)


def _birth(store, profile, command, *, operation_id="op-start", job_id=None,
           session_id="session-1", runtime_id="runtime-1"):
    return store.record_launch_birth_admission(
        purpose="PROJECT", operation_id=operation_id, job_id=job_id or ("job-" + operation_id),
        profile_sha256=profile.sha256, project_id=PROJECT_ID, host_id=HOST_ID,
        session_id=session_id, runtime_id=runtime_id, role="server", command=list(command))


def _committed_origin(store, profile, *, operation_id="op-start",
                      admission_id=QUALIFICATION_ADMISSION, plan_sha256=QUALIFICATION_PLAN):
    """The committed qualification APPLY plus the session.start rooting a birth.

    The admission row is inserted against this exact profile digest: a birth
    whose profile hash differs from the plan behind it is refused by production,
    so the fixture cannot borrow another profile's origin.
    """
    apply_operation = "apply-" + operation_id
    apply_job = _operations(store, apply_operation, "host.change.apply", "RUNNING",
                            {"host_control": {"admission_id": admission_id,
                                              "plan_sha256": plan_sha256}}, APPLY_HASH)
    _admission(store, admission_id, apply_operation, apply_job, plan_sha256, "APPLIED",
               profile_sha256=profile.sha256)
    _operations(store, operation_id, "session.start", "RUNNING",
                {"project_id": PROJECT_ID, "session_id": "session-1",
                 "runtime_id": "runtime-1", "qualification_admission_id": admission_id},
                START_HASH)


def _launch_authority(store, profile, *, settlement_journal=None, identity=None):
    return OperationStoreLaunchAdmissionAuthority(
        profile, store_path=str(store.path),
        store_security_descriptor_sha256=STORE_PIN,
        allowed_writer_sids=(LOCAL_SYSTEM_SID, SERVICE_SID),
        forbidden_writer_sids=(BROKER_SID,),
        identity_api=identity or FakeAclIdentity(profile),
        settlement_journal=settlement_journal)


def _session(**changes):
    values = {"client_pid": CLIENT_PID, "creation_epoch_ms": CLIENT_BIRTH,
              "creation_filetime_hex": CLIENT_BIRTH_HEX}
    values.update(changes)
    return values


def _wire_payload(profile, *, desktop_id="d" * 24, application_path=None, command=None,
                  working_directory=None, stdio_handles=(601, 602, 603), token_handle=555,
                  environment=None, creation_flags=LAUNCH_REQUIRED_FLAGS):
    """One closed desktop.launch_create request, as the daemon sends it."""
    command = list(command if command is not None
                   else [_image(profile).path, "-port", "2040"])
    line = subprocess.list2cmdline(command)
    return {"desktop_id": desktop_id,
            "application_path": application_path if application_path is not None else command[0],
            "command_line": line,
            "command_line_sha256": hashlib.sha256(line.encode("utf-16-le")).hexdigest(),
            "environment": (["PATH=C:" + BS + "windows"] if environment is None
                            else list(environment)),
            "creation_flags": creation_flags,
            "working_directory": (working_directory if working_directory is not None
                                  else ntpath.dirname(command[0])),
            "stdio_handles": list(stdio_handles), "token_handle": token_handle}


def _launch_proof(authority, birth, payload, *, session=None):
    """The recomputed birth proof the broker server hands its own backend."""
    return authority.verify_launch_admission(
        admission_id="birth:" + birth["birth_sha256"][:32], phase="LAUNCH",
        plan_sha256=authority.profile.sha256, profile_sha256=authority.profile.sha256,
        op="desktop.launch_create", payload=payload,
        session=session or {"client_pid": CLIENT_PID})


def _admitted_authority(tmp_path, profile, name="operations", operation_id="op-start"):
    """Real store, real committed birth, real authority reading it back."""
    directory = tmp_path / name
    directory.mkdir()
    # The pinned-descriptor stand-in recognises the store by its name, so
    # one birth gets its own directory instead of its own file name.
    store = OperationStore(directory / "operations.sqlite3")
    _committed_origin(store, profile, operation_id=operation_id,
                      admission_id="adm-" + operation_id)
    birth = _birth(store, profile, [_image(profile).path, "-port", "2040"],
                   operation_id=operation_id)
    return store, birth, _launch_authority(store, profile)


def test_a_verified_handoff_is_handed_to_the_native_create_exactly_once(tmp_path):
    profile = _profile_with_broker()
    store, birth, authority = _admitted_authority(tmp_path, profile)
    try:
        proof = _launch_proof(authority, birth, _wire_payload(profile))
        handed = authority.admit_restricted_token_handoff(
            birth_proof=proof, session=_session(), token_handle=9101,
            stdio_handles=[9201, 9202, 9203], stdio_observations=stdio_rows(),
            source_observation=source_token(), candidate_observation=reduced_token())
        assert handed["state"] == "VERIFIED" and handed["token_handle"] == 9101
        binding = authority.token_binding_sha256(proof)
        assert binding == handed["token_binding_sha256"]
        assert authority.token_binding_sha256(proof) == binding
        # Only the verified handoff may reach the native create, and only once.
        first = authority.restricted_primary_token(proof)
        assert first["token_handle"] == 9101 and first["stdio_handles"] == [9201, 9202, 9203]
        with pytest.raises(WindowsBrokerError) as second:
            authority.restricted_primary_token(proof)
        assert second.value.code == UNVERIFIED, second.value.code
        with pytest.raises(WindowsBrokerError) as again:
            authority.admit_restricted_token_handoff(
                birth_proof=proof, session=_session(), token_handle=9101,
                stdio_handles=[9201, 9202, 9203], stdio_observations=stdio_rows(),
                source_observation=source_token(), candidate_observation=reduced_token())
        assert again.value.code == REPLAYED, again.value.code
        assert authority.token_binding_sha256(proof) == binding
    finally:
        store.close()


def test_concurrent_handoff_consumers_cannot_both_take_the_same_token(tmp_path):
    profile = _profile_with_broker()
    store, birth, authority = _admitted_authority(tmp_path, profile)
    try:
        proof = _launch_proof(authority, birth, _wire_payload(profile))
        authority.admit_restricted_token_handoff(
            birth_proof=proof, session=_session(), token_handle=9101,
            stdio_handles=[9201, 9202, 9203], stdio_observations=stdio_rows(),
            source_observation=source_token(), candidate_observation=reduced_token())

        # Force both threads to reach the boundary immediately after releasing
        # the first lock.  A split check/transition permits both to observe
        # VERIFIED; an atomic transition permits exactly one consumer.
        class InterleavingLock:
            def __init__(self):
                self.lock = threading.Lock()
                self.barrier = threading.Barrier(2, timeout=5)

            def __enter__(self):
                self.lock.acquire()

            def __exit__(self, *exc):
                self.lock.release()
                self.barrier.wait()

        setattr(authority, "_handoff_lock", InterleavingLock())
        outcomes = []

        def take():
            try:
                outcomes.append(authority.restricted_primary_token(proof)["state"])
            except WindowsBrokerError as exc:
                outcomes.append(exc.code)

        threads = [threading.Thread(target=take) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert not any(thread.is_alive() for thread in threads)
        assert sorted(outcomes) == sorted(["HANDED", UNVERIFIED])
    finally:
        store.close()


def test_the_token_binding_binds_the_token_semantics_to_this_exact_birth(tmp_path):
    """Another birth of the same image never inherits this handoff's identity."""
    profile = _profile_with_broker()
    first_store, first_birth, first_authority = _admitted_authority(tmp_path, profile, "first")
    second_store, second_birth, second_authority = _admitted_authority(
        tmp_path, profile, "second", operation_id="op-start-b")
    try:
        assert first_birth["birth_sha256"] != second_birth["birth_sha256"]
        for store, birth, authority in ((first_store, first_birth, first_authority),
                                        (second_store, second_birth, second_authority)):
            proof = _launch_proof(authority, birth, _wire_payload(profile))
            authority.admit_restricted_token_handoff(
                birth_proof=proof, session=_session(), token_handle=9101,
                stdio_handles=[9201, 9202, 9203], stdio_observations=stdio_rows(),
                source_observation=source_token(), candidate_observation=reduced_token())
        first = first_authority.token_binding_sha256(
            _launch_proof(first_authority, first_birth, _wire_payload(profile)))
        second = second_authority.token_binding_sha256(
            _launch_proof(second_authority, second_birth, _wire_payload(profile)))
        assert first != second, "one token identity may not bind two births"
    finally:
        first_store.close()
        second_store.close()


def test_every_weakening_of_the_pulled_token_is_refused_as_a_forgery(tmp_path):
    """An unrestricted or foreign token is refused even when the wire swears."""
    mutations = {
        "unreduced": dict(privileges=SOURCE_PRIVILEGES),
        "one-privilege-kept": dict(privileges=(SOURCE_PRIVILEGES[0], SOURCE_PRIVILEGES[2])),
        "impersonation": dict(kind="impersonation"),
        "appcontainer": dict(appcontainer=True),
        "other-user": dict(user_sid="S-1-5-21-4-5-6-1001"),
        "foreign-logon": dict(authentication_id=SOURCE_AUTH_ID + 1),
        "same-token-object": dict(token_id=SOURCE_TOKEN_ID),
        "drifted-groups": dict(groups=((LOCAL_SYSTEM_SID, 7),)),
        "foreign-groups": dict(groups=(("S-1-5-21-1-2-3-500", 7), (SERVICE_SID, 0))),
        "no-write-well-known": dict(restricted=((SERVICE_SID, 0), ("S-1-1-0", 0))),
        "no-service-sid": dict(restricted=((SERVICE_SID_WRITE_WELL_KNOWN, 0),)),
        "drifted-integrity": dict(integrity_sid="S-1-16-8192"),
    }
    profile = _profile_with_broker()
    for index, (label, change) in enumerate(mutations.items()):
        store, birth, authority = _admitted_authority(tmp_path, profile, "forged-%d" % index)
        try:
            proof = _launch_proof(authority, birth, _wire_payload(profile))
            with pytest.raises((WindowsBrokerError, ExecutionContractError)) as caught:
                authority.admit_restricted_token_handoff(
                    birth_proof=proof, session=_session(), token_handle=9101,
                    stdio_handles=[9201, 9202, 9203], stdio_observations=stdio_rows(),
                    source_observation=source_token(),
                    candidate_observation=reduced_token(**change))
            assert caught.value.code == FORGED, (label, caught.value.code)
            with pytest.raises((WindowsBrokerError, ExecutionContractError)) as retry:
                authority.admit_restricted_token_handoff(
                    birth_proof=proof, session=_session(), token_handle=9101,
                    stdio_handles=[9201, 9202, 9203], stdio_observations=stdio_rows(),
                    source_observation=source_token(), candidate_observation=reduced_token())
            assert retry.value.code == REPLAYED, (label, retry.value.code)
            with pytest.raises(WindowsBrokerError) as handover:
                authority.restricted_primary_token(proof)
            assert handover.value.code == UNVERIFIED, label
        finally:
            store.close()


def test_an_incomplete_token_read_back_is_unproven_and_never_retried(tmp_path):
    """A partially readable token is never presented as a usable birth token."""
    profile = _profile_with_broker()
    cases = [(missing, {"omit": (missing,)})
             for missing in ("privileges", "restricted_sids", "groups", "token_id",
                             "integrity_sid")]
    cases.append(("empty-restricting-list", {"restricted": ()}))
    for index, (label, change) in enumerate(cases):
        store, birth, authority = _admitted_authority(tmp_path, profile, "unread-%d" % index)
        try:
            proof = _launch_proof(authority, birth, _wire_payload(profile))
            with pytest.raises(ExecutionContractError) as caught:
                authority.admit_restricted_token_handoff(
                    birth_proof=proof, session=_session(), token_handle=9101,
                    stdio_handles=[9201, 9202, 9203], stdio_observations=stdio_rows(),
                    source_observation=source_token(), candidate_observation=reduced_token(**change))
            assert caught.value.code == UNOBSERVED, (label, caught.value.code)
            # An unproven read must never look like a safe pre-effect refusal:
            # the broker cannot know what it already duplicated.
            assert caught.value.details.get("ambiguous") is True, label
            with pytest.raises(WindowsBrokerError) as retry:
                authority.admit_restricted_token_handoff(
                    birth_proof=proof, session=_session(), token_handle=9101,
                    stdio_handles=[9201, 9202, 9203], stdio_observations=stdio_rows(),
                    source_observation=source_token(), candidate_observation=reduced_token())
            assert retry.value.code == REPLAYED, label
            with pytest.raises(WindowsBrokerError) as handover:
                authority.restricted_primary_token(proof)
            assert handover.value.code == UNVERIFIED, label
        finally:
            store.close()


def test_stdio_that_is_not_a_distinct_inheritable_pipe_is_refused(tmp_path):
    cases = (("char-device", dict(object_type="char")),
             ("disk", dict(object_type="disk")),
             ("not-inheritable", dict(inheritable=False)),
             ("broker-own-pipe", dict(path=PIPE_DEVICE_BROKER)))
    profile = _profile_with_broker()
    for index, (label, change) in enumerate(cases):
        store, birth, authority = _admitted_authority(tmp_path, profile, "stdio-%d" % index)
        try:
            proof = _launch_proof(authority, birth, _wire_payload(profile))
            with pytest.raises(WindowsBrokerError) as caught:
                authority.admit_restricted_token_handoff(
                    birth_proof=proof, session=_session(), token_handle=9101,
                    stdio_handles=[9201, 9202, 9203], stdio_observations=stdio_rows(**change),
                    source_observation=source_token(), candidate_observation=reduced_token())
            assert caught.value.code == STDIO_FORGED, (label, caught.value.code)
        finally:
            store.close()



# ---------------------------------------------------------------------------
# The reachable path: pull from the authenticated peer, verify, one suspended birth
# ---------------------------------------------------------------------------

CURRENT_PROCESS = -1                    # what GetCurrentProcess() actually returns
PEER_PROCESS_HANDLE = 7000              # broker's OpenProcess(authenticated peer)
PEER_LIVE_TOKEN = 7500                  # broker's OpenProcessToken(peer)
DAEMON_TOKEN_HANDLE = 555               # the daemon's own primary-slot value
DAEMON_STDIO = (601, 602, 603)          # the daemon's own stdio pipe values
PULLED_TOKEN = 9101                     # the broker's own duplicate of that token
PULLED_STDIO = (9201, 9202, 9203)       # the broker's own stdio duplicates
CHILD_PROCESS_HANDLE, CHILD_THREAD_HANDLE = 9301, 9302
CLIENT_CHILD_HANDLES = (9401, 9402)     # child handles pushed to the daemon
CLIENT_TABLE_HANDLE = 9500              # broker's OpenProcess(client pid)
CHILD_PID, CHILD_TID = 7777, 7778
CHILD_BIRTH = CLIENT_FILETIME + 5_000_000_000
DUPLICATE_SAME_ACCESS = 0x00000002
ERROR_INSUFFICIENT_BUFFER = 122
WAIT_OBJECT_0, WAIT_TIMEOUT = 0, 258
_MISSING = object()
STILL_ACTIVE = 259
# Off Windows, ctypes.wintypes maps DWORD/ULONG/LONG/BOOL to the LP64 widths,
# which would build STARTUPINFOEXW and friends with the wrong field offsets.
# The fixture installs these pinned Windows widths for its whole lifetime so
# the production structures really are the 104/112-byte Win32 ABI here.
WINDOWS_WIDTHS = {"DWORD": ctypes.c_uint32, "ULONG": ctypes.c_uint32,
                  "LONG": ctypes.c_int32, "BOOL": ctypes.c_int32}


class _FileTime(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [("hProcess", ctypes.c_void_p), ("hThread", ctypes.c_void_p),
                ("dwProcessId", ctypes.c_uint32), ("dwThreadId", ctypes.c_uint32)]


# Byte-for-byte the production layout: STARTUPINFOEXW is STARTUPINFOW plus the
# attribute-list pointer, so the kernel reads exactly what the broker wrote.
class _StartupInfoW(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_uint32), ("lpReserved", ctypes.c_wchar_p),
                ("lpDesktop", ctypes.c_wchar_p), ("lpTitle", ctypes.c_wchar_p),
                ("dwX", ctypes.c_uint32), ("dwY", ctypes.c_uint32),
                ("dwXSize", ctypes.c_uint32), ("dwYSize", ctypes.c_uint32),
                ("dwXCountChars", ctypes.c_uint32), ("dwYCountChars", ctypes.c_uint32),
                ("dwFillAttribute", ctypes.c_uint32), ("dwFlags", ctypes.c_uint32),
                ("wShowWindow", ctypes.c_uint16), ("cbReserved2", ctypes.c_uint16),
                ("lpReserved2", ctypes.POINTER(ctypes.c_ubyte)),
                ("hStdInput", ctypes.c_void_p), ("hStdOutput", ctypes.c_void_p),
                ("hStdError", ctypes.c_void_p)]


class _StartupInfoEx(ctypes.Structure):
    _fields_ = [("StartupInfo", _StartupInfoW), ("lpAttributeList", ctypes.c_void_p)]


class _BasicInformation(ctypes.Structure):
    _fields_ = [("ExitStatus", ctypes.c_int32), ("PebBaseAddress", ctypes.c_void_p),
                ("AffinityMask", ctypes.c_size_t), ("BasePriority", ctypes.c_int32),
                ("UniqueProcessId", ctypes.c_size_t),
                ("InheritedFromUniqueProcessId", ctypes.c_size_t)]


def _u32(pointer):
    return ctypes.cast(pointer, ctypes.POINTER(ctypes.c_uint32)).contents


def _c_wchar_p(pointer):
    return ctypes.cast(pointer, ctypes.POINTER(ctypes.c_wchar_p)).contents


class HandoffKernel:
    """Scripted kernel32/advapi32/ntdll answers under the real production readers.

    Every structure the production launch api parses is laid out here byte for
    byte (TOKEN_USER/GROUPS/PRIVILEGES/TYPE/STATISTICS/RESTRICTED_SIDS/
    INTEGRITY_LEVEL/IS_APPCONTAINER, SID binary, FILETIME, PROCESS_INFORMATION,
    STARTUPINFOEXW, PROCESS_BASIC_INFORMATION).  So every assertion below is
    about what production actually read back, never about what a stand-in was
    told to report.
    """

    def __init__(self, *, source=None, candidate=None, peer_birth=CLIENT_FILETIME,
                 resolves=None, parent=BROKER_PID, create_fails=False,
                 stdio_kind=3, stdio_inheritable=True, stdio_path=PIPE_DEVICE_STDIO,
                 fail_reads=None, raise_reads=None, child_parent_probe=True):
        self.events = []
        self.token_reads = []
        self.duplications = []
        self.opened_process_tokens = []
        self.opened_processes = []
        self.closed = []
        self.freeds = []
        self.create_calls = []
        self.attribute_lists = []
        self.sids = {}
        self.privilege_names = {}
        self.allocated_sids = {}
        self.sid_strings = []
        # Addresses handed out by ConvertSidToStringSidW: the production reader
        # must LocalFree each of these exactly as many times as it was given.
        self.string_sid_allocations = set()
        self.peer_birth = peer_birth
        self.resolves = set(DAEMON_STDIO) | {DAEMON_TOKEN_HANDLE} if resolves is None else set(resolves)
        self.parent = parent
        self.child_parent_probe = child_parent_probe
        self.create_fails = create_fails
        self.stdio_kind = stdio_kind
        self.stdio_inheritable = stdio_inheritable
        self.stdio_path = stdio_path
        self.fail_reads = dict(fail_reads or {})
        # fail_reads is the OS answering "no" to one information class;
        # raise_reads is the different failure class where the call itself
        # dies halfway and the outcome of the read is unknowable.
        self.raise_reads = dict(raise_reads or {})
        self.child_exited = False
        self.startup = None
        self.tokens = {PEER_LIVE_TOKEN: self._specs(source or source_token()),
                       PULLED_TOKEN: self._specs(candidate or reduced_token())}

    # --- real-layout token blobs ------------------------------------------
    def _one_sid(self, text, attributes):
        raw = sid_bytes_from_text(text)
        blob = bytearray(16)
        blob[8:12] = int(attributes).to_bytes(4, "little")
        blob += raw
        return bytes(blob), [(0, 16, text)]

    def _rows(self, rows):
        align = ctypes.sizeof(ctypes.c_void_p)
        stride = ((align + 4 + align - 1) // align) * align
        head = align + len(rows) * stride
        blob = bytearray(head)
        blob[0:4] = len(rows).to_bytes(4, "little")
        places, cursor = [], head
        for index, row in enumerate(rows):
            text, attributes = row["sid"], row["attributes"]
            raw = sid_bytes_from_text(text)
            field = align + index * stride
            places.append((field, cursor, text))
            blob[field + align:field + align + 4] = int(attributes).to_bytes(4, "little")
            blob += raw
            cursor += len(raw)
        return bytes(blob), places

    def _privileges(self, rows):
        blob = bytearray(4)
        blob[0:4] = len(rows).to_bytes(4, "little")
        for luid, attributes in rows:
            blob += int(luid).to_bytes(8, "little") + int(attributes).to_bytes(4, "little")
        return bytes(blob), []

    def _specs(self, observation):
        kinds = {"primary": 1, "impersonation": 2}
        kind = observation.get("token_kind", "primary")
        statistics = bytearray(56)
        statistics[0:8] = int(observation["token_id"]).to_bytes(8, "little")
        statistics[8:16] = int(observation["authentication_id"]).to_bytes(8, "little")
        statistics[48:56] = int(observation.get("modified_id", 1)).to_bytes(8, "little")
        for row in observation["privileges"]:
            self.privilege_names[row["luid"]] = row["name"]
        return {
            1: self._one_sid(observation["user_sid"], 7),
            2: self._rows(observation["groups"]),
            3: self._privileges([(row["luid"], row["attributes"])
                                 for row in observation["privileges"]]),
            8: (bytes(int(kinds.get(kind, 99)).to_bytes(4, "little")), []),
            10: (bytes(statistics), []),
            11: self._rows(observation["restricted_sids"]),
            25: self._one_sid(observation["integrity_sid"], observation["integrity_attributes"]),
            29: (bytes((1 if observation["is_appcontainer"] else 0).to_bytes(4, "little")), []),
        }

    # --- advapi32 ---------------------------------------------------------
    def dll_OpenProcessToken(self, process, access, output):
        value = int(getattr(process, "value", process) or 0)
        self.opened_process_tokens.append(value)
        if value != PEER_PROCESS_HANDLE:
            return 0                     # the broker's own token is never opened
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p)).contents.value = PEER_LIVE_TOKEN
        return 1

    def dll_GetTokenInformation(self, token, info_class, buffer, size, needed):
        handle = int(getattr(token, "value", token) or 0)
        info_class = int(info_class)
        self.token_reads.append((handle, info_class, buffer is not None))
        if info_class in self.raise_reads.get(handle, ()):
            raise RuntimeError("GetTokenInformation call interrupted mid-read")
        spec = self.tokens.get(handle, {}).get(info_class)
        if spec is None or info_class in self.fail_reads.get(handle, ()):
            _u32(needed).value = 0
            return 0
        blob, places = spec
        if not buffer:
            _u32(needed).value = len(blob)
            return 0
        if len(blob) > int(size):
            _u32(needed).value = 0
            return 0
        ctypes.memmove(buffer, blob, len(blob))
        base = ctypes.addressof(buffer)
        for field, offset, text in places:
            address = base + offset
            ctypes.memmove(ctypes.cast(base + field, ctypes.POINTER(ctypes.c_uint64)),
                           ctypes.byref(ctypes.c_uint64(address)), 8)
            self.sids[address] = text
        _u32(needed).value = len(blob)
        return 1

    def dll_LookupPrivilegeNameW(self, system, luid, storage, used):
        value = ctypes.cast(luid, ctypes.POINTER(ctypes.c_uint64)).contents.value
        text = self.privilege_names.get(value)
        if text is None:
            return 0
        # Written one wchar_t at a time so the scripted answer is correct for
        # whatever wchar_t width the offline host happens to use; the pinned
        # Windows runtime uses two bytes.
        for index, character in enumerate(text):
            storage[index] = character
        storage[len(text)] = chr(0)
        _u32(used).value = len(text)
        return 1

    def dll_IsValidSid(self, pointer):
        return 1 if int(getattr(pointer, "value", pointer) or 0) in self.sids else 0

    def dll_GetLengthSid(self, pointer):
        text = self.sids.get(int(getattr(pointer, "value", pointer) or 0))
        return 0 if text is None else len(sid_bytes_from_text(text))

    def dll_ConvertSidToStringSidW(self, pointer, output):
        text = self.sids.get(int(getattr(pointer, "value", pointer) or 0))
        if text is None:
            return 0
        # The string is real writable memory the production reader dereferences
        # after this call returns, so the kernel keeps it alive; LocalFree is
        # still the production release path being observed.
        storage = ctypes.create_unicode_buffer(text)
        self.sid_strings.append(storage)
        address = ctypes.addressof(storage)
        self.string_sid_allocations.add(address)
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p)).contents.value = address
        return 1

    def dll_CreateProcessAsUserW(self, token, application, command_line, process_security,
                                 thread_security, inherit, flags, environment, working,
                                 startup, information):
        token_value = int(getattr(token, "value", token) or 0)
        self.create_calls.append({"token": token_value, "application": str(application),
                                  "command_line": command_line.value,
                                  "inherit_handles": bool(inherit), "flags": int(flags),
                                  "environment": (ctypes.wstring_at(environment.value)
                                                  if environment else "")})
        if self.create_fails:
            return 0
        info = ctypes.cast(startup, ctypes.POINTER(_StartupInfoEx)).contents
        self.startup = {"cb": int(info.StartupInfo.cb),
                        "dwFlags": int(info.StartupInfo.dwFlags),
                        "lp_desktop": info.StartupInfo.lpDesktop,
                        "std": [int(info.StartupInfo.hStdInput or 0),
                                int(info.StartupInfo.hStdOutput or 0),
                                int(info.StartupInfo.hStdError or 0)],
                        "attribute_list": int(info.lpAttributeList or 0)}
        slot = ctypes.cast(information, ctypes.POINTER(_ProcessInformation)).contents
        slot.hProcess = CHILD_PROCESS_HANDLE
        slot.hThread = CHILD_THREAD_HANDLE
        slot.dwProcessId = CHILD_PID
        slot.dwThreadId = CHILD_TID
        self.events.append("CREATE_SUSPENDED")
        return 1

    def dll_ConvertStringSidToSidW(self, text, output):
        allocation = 60_000 + len(self.allocated_sids)
        self.allocated_sids[allocation] = str(text)
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p)).contents.value = allocation
        return 1

    # --- kernel32 ---------------------------------------------------------
    def dll_GetCurrentProcess(self):
        return CURRENT_PROCESS

    def dll_GetCurrentProcessId(self):
        return BROKER_PID

    def dll_OpenProcess(self, access, inherit, pid):
        access, pid = int(access), int(pid)
        self.opened_processes.append((access, pid))
        if pid != CLIENT_PID:
            return 0
        # The birth pull needs PROCESS_QUERY_INFORMATION (what OpenProcessToken
        # requires) and is answered with its own handle; the child-handle push
        # asks only for PROCESS_DUP_HANDLE.
        if access & 0x0400:
            return PEER_PROCESS_HANDLE
        return CLIENT_TABLE_HANDLE

    def dll_GetProcessTimes(self, handle, creation, exit_time, kernel, user):
        value = self.peer_birth if int(getattr(handle, "value", handle) or 0) == PEER_PROCESS_HANDLE \
            else CHILD_BIRTH
        ended = CHILD_BIRTH + 1_000 if self.child_exited else 0
        for target, item in ((creation, value), (exit_time, ended),
                             (kernel, 100), (user, 200)):
            slot = ctypes.cast(target, ctypes.POINTER(_FileTime))
            slot.contents.dwLowDateTime = item & 0xFFFFFFFF
            slot.contents.dwHighDateTime = (item >> 32) & 0xFFFFFFFF
        return 1

    def dll_DuplicateHandle(self, source, source_handle, target, output, bytes_needed,
                            inheritable, options):
        source_value = int(getattr(source, "value", source) or 0)
        handle_value = int(getattr(source_handle, "value", source_handle) or 0)
        target_value = int(getattr(target, "value", target) or 0)
        self.duplications.append((source_value, handle_value, target_value,
                                  bool(inheritable), int(options)))
        pulled = (source_value == PEER_PROCESS_HANDLE and handle_value in self.resolves)
        pushed = (source_value == CURRENT_PROCESS and handle_value in
                  (CHILD_PROCESS_HANDLE, CHILD_THREAD_HANDLE) and target_value == CLIENT_TABLE_HANDLE)
        if not (pulled or pushed):
            return 0
        wanted = {DAEMON_TOKEN_HANDLE: PULLED_TOKEN}
        wanted.update({value: PULLED_STDIO[index] for index, value in enumerate(DAEMON_STDIO)})
        wanted.update({CHILD_PROCESS_HANDLE: CLIENT_CHILD_HANDLES[0],
                       CHILD_THREAD_HANDLE: CLIENT_CHILD_HANDLES[1]})
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p)).contents.value = wanted[handle_value]
        return 1

    def dll_GetFileType(self, handle):
        value = int(getattr(handle, "value", handle) or 0)
        return self.stdio_kind if value in PULLED_STDIO else 0

    def dll_GetHandleInformation(self, handle, flags):
        value = int(getattr(handle, "value", handle) or 0)
        inheritable = self.stdio_inheritable if value in PULLED_STDIO else False
        _u32(flags).value = 1 if inheritable else 0
        return 1

    def dll_GetFinalPathNameByHandleW(self, handle, buffer, capacity, flags):
        value = int(getattr(handle, "value", handle) or 0)
        text = self.stdio_path if value in PULLED_STDIO else ""
        for index, character in enumerate(text):
            buffer[index] = character
        buffer[len(text)] = chr(0)
        return len(text)

    def dll_WaitForSingleObject(self, handle, millis):
        return WAIT_OBJECT_0 if self.child_exited else WAIT_TIMEOUT

    def dll_GetExitCodeProcess(self, handle, code):
        _u32(code).value = 0 if self.child_exited else STILL_ACTIVE
        return 1

    def dll_CloseHandle(self, handle):
        self.closed.append(int(getattr(handle, "value", handle) or 0))
        return 1

    def dll_LocalFree(self, pointer):
        self.freeds.append(int(getattr(pointer, "value", pointer) or 0))
        return None

    def dll_DeleteProcThreadAttributeList(self, pointer):
        self.events.append(("delete-attribute-list", int(getattr(pointer, "value", pointer) or 0)))

    # --- ntdll ------------------------------------------------------------
    def dll_NtQueryInformationProcess(self, process, info_class, buffer, size, returned):
        if not self.child_parent_probe or int(info_class) != 0:
            return 0xC0000003            # STATUS_INVALID_PARAMETER: never a pass
        slot = ctypes.cast(buffer, ctypes.POINTER(_BasicInformation)).contents
        slot.InheritedFromUniqueProcessId = self.parent
        ctypes.cast(returned, ctypes.POINTER(ctypes.c_uint32)).contents.value = \
            ctypes.sizeof(_BasicInformation)
        return 0


ADVAPI_NAMES = ("OpenProcessToken", "GetTokenInformation", "LookupPrivilegeNameW",
                "IsValidSid", "GetLengthSid", "ConvertSidToStringSidW", "CreateProcessAsUserW",
                "ConvertStringSidToSidW")
KERNEL_NAMES = ("GetCurrentProcess", "GetCurrentProcessId", "OpenProcess", "GetProcessTimes",
                "DuplicateHandle", "GetFileType", "GetHandleInformation",
                "GetFinalPathNameByHandleW", "WaitForSingleObject", "GetExitCodeProcess",
                "CloseHandle", "LocalFree", "DeleteProcThreadAttributeList")


class _Dll:
    """Named call surface only: every prototype/argument check stays production."""

    def __init__(self, kernel, names):
        for name in names:
            setattr(self, name, getattr(kernel, "dll_" + name))


class SoftwarePrivateDesktop:
    """Stand-in for the broker-side private desktop object; the record is real."""

    def __init__(self):
        self.station_name = "cmcp0-0123456789ab"
        self.lp_desktop = self.station_name + BS + "cmcpmain"
        self.settled = []

    def settle_owned(self):
        self.settled.append("SETTLED")
        return {"state": "SETTLED", "released": ["desktop"]}


def handoff_launch_api(kernel):
    """The production _Win32LaunchApi readers over the scripted kernel."""
    api = win._Win32LaunchApi.__new__(win._Win32LaunchApi)
    api.C = ctypes
    api.W = ctypes.wintypes
    api.k = _Dll(kernel, KERNEL_NAMES)
    api.a = _Dll(kernel, ADVAPI_NAMES)
    api.nt = _Dll(kernel, ("NtQueryInformationProcess",))

    def attribute_list(capabilities, handles):
        kernel.attribute_lists.append({
            "appcontainer_sid": kernel.allocated_sids.get(int(capabilities.AppContainerSid or 0)),
            "capability_count": int(capabilities.CapabilityCount),
            "capability_sids": [int(capabilities.Capabilities[index].Sid)
                                for index in range(capabilities.CapabilityCount)],
            "handle_list": [int(getattr(item, "value", item) or 0) for item in handles]})
        return (None, ctypes.c_void_p(4242))

    api._attribute_list = attribute_list
    return api



class BrokerBirthFixture:
    """One broker birth through the real store, authority, ledger, server and backend.

    Only the OS answers (handle table, token reads, the created child) and the
    private-desktop object are scripted; the pipe transport, session
    authentication, birth re-derivation, claim ledger, desktop record, token
    reduction verdict, native create sequence and settlement decisions are the
    production ones.
    """

    def __init__(self, root, *, source=None, candidate=None, desktop_factory=None,
                 owner_route=False, make_desktop=True, **kernel_changes):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        # The pinned image path stays the profile's real one; only its content
        # is a scripted object, hashed by the production comparison below.
        self.image_path = SERVER_PATH
        self.profile = _profile_with_server_image(self.image_path,
                                                  hashlib.sha256(IMAGE_BYTES).hexdigest())
        self.command = [self.image_path, "-port", "2040"]
        self.working_directory = ntpath.dirname(self.image_path)
        self.environment = ["PATH=C:" + BS + "windows"]
        self.kernel = HandoffKernel(source=source, candidate=candidate, **kernel_changes)
        self.owners = []
        self._saved = []
        self._install(WindowsNativeBrokerBackend, "_file_sha256",
                      staticmethod(lambda path: _image_sha256(
                          path, {self.image_path: IMAGE_BYTES})))

        def create_desktop(api, t037_profile):
            owner = SoftwarePrivateDesktop()
            self.owners.append(owner)
            return owner

        self._install(desktop_module, "create_private_session0_desktop",
                      desktop_factory or create_desktop)
        self._install(ctypes, "get_last_error", lambda: ERROR_INSUFFICIENT_BUFFER)
        for name, width in WINDOWS_WIDTHS.items():
            self._install(ctypes.wintypes, name, width)

        store_directory = self.root / "store"
        store_directory.mkdir()
        self.store = OperationStore(store_directory / "operations.sqlite3")
        _committed_origin(self.store, self.profile)
        self.birth = _birth(self.store, self.profile, self.command)
        self.identity = FakeAclIdentity(self.profile)
        state_directory = self.root / "broker-state"
        state_directory.mkdir(mode=0o700)
        self.ledger = BrokerEffectClaimJournal.provision(
            state_directory=str(state_directory),
            state_directory_security_descriptor_sha256=STATE_PIN,
            identity_api=self.identity, profile_sha256=self.profile.sha256,
            allowed_writer_sids=LEDGER_WRITERS[0],
            forbidden_writer_sids=LEDGER_WRITERS[1])
        self.launch_authority = _launch_authority(self.store, self.profile,
                                                  settlement_journal=self.ledger,
                                                  identity=self.identity)
        self.api = handoff_launch_api(self.kernel)
        self.backend = WindowsNativeBrokerBackend(
            self.profile, t037_profile=object(), launch_api=self.api, wfp_api=object(),
            loopback_api=object(), launch_authority=self.launch_authority)
        self.server = WindowsHostBrokerServer(
            self.profile, backend=self.backend, identity_api=self.identity,
            verified_self={"service_name": BROKER_NAME, "service_sid": BROKER_SID,
                           "pid": BROKER_PID, "process_start_epoch_ms": BROKER_BIRTH,
                           "process_start_filetime_hex": BROKER_BIRTH_HEX},
            authority=None, journal=self.ledger, launch_authority=self.launch_authority)
        self.clients = [self._client()]
        self.client = self.clients[0]
        self.client.record_launch_authority(self.birth["birth_sha256"])
        self.owner = None
        self.desktop = None
        if not make_desktop:
            return
        if owner_route:
            # The owner object the production T037 launch route holds: the same
            # BrokerPrivateSession0Desktop built by the same production entry
            # point, so its settle goes through the client-side state machine
            # rather than only the wire.
            self.owner = desktop_module.create_private_session0_desktop_via_broker(
                self.client, self.api, birth_admission_sha256=self.birth["birth_sha256"])
            self.desktop = {"desktop_id": self.owner.descriptor_id()}
            return
        self.desktop = self.client.desktop_create(
            birth_admission_sha256=self.birth["birth_sha256"])

    def _install(self, module, name, value):
        # ctypes.get_last_error only exists where the platform exposes it, so an
        # absent attribute is recorded and removed again rather than assumed.
        self._saved.append((module, name, getattr(module, name, _MISSING)))
        setattr(module, name, value)

    def _client(self):
        client = WindowsHostBrokerClient(
            self.profile, identity_api=self.identity,
            transport_factory=lambda: SoftwareBrokerTransport(self.server, BROKER_PID,
                                                              CLIENT_PID))
        client.open()
        return client

    def new_client(self):
        client = self._client()
        self.clients.append(client)
        client.record_launch_authority(self.birth["birth_sha256"])
        return client

    def scoped(self, client=None, birth_sha256=None):
        """One production-shaped authenticated IPC lifecycle for one step.

        The production routes own their session (create inside
        create_private_session0_desktop_via_broker, launch inside the T037
        launch closure, settle inside the desktop owner), so the fixture must
        reach the wire the same way rather than leaning on a session it opened
        at construction time.
        """
        client = client or self.client
        return client.session_scope(
            client.launch_admission_id(birth_sha256 or self.birth["birth_sha256"]))

    def launch(self, *, token_handle=DAEMON_TOKEN_HANDLE, stdio=DAEMON_STDIO,
               desktop_id=None, client=None, application_path=None, command=None,
               working_directory=None, environment=None,
               creation_flags=LAUNCH_REQUIRED_FLAGS):
        client = client or self.client
        with self.scoped(client):
            # Mirrors the production launch closure, which records this step's
            # admission note inside the same session it dispatches in.
            client.record_launch_authority(self.birth["birth_sha256"])
            return client.launch_api().create_suspended(
                desktop_id=desktop_id or self.desktop["desktop_id"],
                application_path=application_path or self.command[0],
                command_line=subprocess.list2cmdline(command or self.command),
                environment=list(environment or self.environment),
                creation_flags=creation_flags, stdio_handles=list(stdio),
                token_handle=token_handle,
                working_directory=working_directory or self.working_directory)

    def exit_child(self):
        """The scripted child has really exited, kernel-side."""
        self.kernel.child_exited = True

    def settle(self, client=None, attested=True, desktop_id=None):
        client = client or self.client
        with self.scoped(client):
            return client.call(
                "desktop.settle",
                {"desktop_id": desktop_id or self.desktop["desktop_id"],
                 "child_exit_attested": attested},
                phase="LAUNCH", plan_sha256=client.profile.sha256,
                admission_id=client.launch_admission_id(self.birth["birth_sha256"]))

    def close(self):
        for client in self.clients:
            client.close()
        self.ledger.close()
        self.launch_authority.close()
        self.store.close()
        for module, name, value in reversed(self._saved):
            if value is _MISSING:
                delattr(module, name)
            else:
                setattr(module, name, value)


def test_handoff_fixture_restores_both_missing_and_existing_attributes():
    class Target:
        pass

    class ClosedResource:
        def close(self):
            pass

    original = object()
    target = Target()
    target.existing = original
    fixture = object.__new__(BrokerBirthFixture)
    fixture._saved, fixture.clients = [], []
    fixture.ledger = fixture.launch_authority = fixture.store = ClosedResource()
    fixture._install(target, "new_attribute", 1)
    fixture._install(target, "existing", 2)
    fixture.close()
    assert not hasattr(target, "new_attribute")
    assert target.existing is original


def pulls(kernel):
    return [entry for entry in kernel.duplications if entry[0] == PEER_PROCESS_HANDLE]


def test_the_broker_pulls_the_exact_original_token_and_stdio_and_creates_one_child(tmp_path):
    run = BrokerBirthFixture(tmp_path / "success")
    try:
        result = run.launch()
        assert result["pid"] == CHILD_PID and result["thread_id"] == CHILD_TID
        assert result["birth_filetime_100ns"] == CHILD_BIRTH
        # The pull ran against the authenticated peer only, and each published
        # locator resolved to exactly one broker-side duplicate.
        assert run.kernel.opened_processes == [
            (0x0400 | 0x0040, CLIENT_PID), (0x0040, CLIENT_PID)]
        assert sorted(pull[1] for pull in pulls(run.kernel)) == sorted(
            [DAEMON_TOKEN_HANDLE, *DAEMON_STDIO])
        assert {pull[0:1] for pull in pulls(run.kernel)} == {(PEER_PROCESS_HANDLE,)}
        assert [(pull[1], pull[3]) for pull in pulls(run.kernel)] == [
            (DAEMON_TOKEN_HANDLE, False), (601, True), (602, True), (603, True)]
        assert all(pull[4] == DUPLICATE_SAME_ACCESS for pull in pulls(run.kernel))
        # The broker opened the peer's live token as the restriction source and
        # never touched its own process token.
        assert run.kernel.opened_process_tokens == [PEER_PROCESS_HANDLE]
        assert (PEER_LIVE_TOKEN, 10, False) in run.kernel.token_reads
        assert (PULLED_TOKEN, 10, True) in run.kernel.token_reads
        assert run.kernel.token_reads and all(
            handle in (PEER_LIVE_TOKEN, PULLED_TOKEN)
            for handle, _class, _probe in run.kernel.token_reads)
        # CreateProcessAsUserW ran on the broker's duplicate of the daemon's
        # restricted primary token, never on a daemon- or broker-side original.
        created = run.kernel.create_calls
        assert len(created) == 1
        assert created[0]["token"] == PULLED_TOKEN
        assert created[0]["token"] != DAEMON_TOKEN_HANDLE
        assert created[0]["application"] == run.image_path
        assert created[0]["command_line"] == subprocess.list2cmdline(run.command)
        assert created[0]["flags"] == LAUNCH_REQUIRED_FLAGS
        assert created[0]["environment"].split(chr(0))[0] == run.environment[0]
        # STARTUPINFO and the inherited-handle list carry the broker's own
        # stdio duplicates on the pinned private desktop.
        startup = run.kernel.startup
        assert startup["std"] == list(PULLED_STDIO)
        assert startup["dwFlags"] == 0x00000100            # STARTF_USESTDHANDLES
        assert startup["lp_desktop"] == run.owners[0].lp_desktop
        assert startup["attribute_list"] == 4242
        assert run.kernel.attribute_lists[0]["handle_list"] == list(PULLED_STDIO)
        assert run.kernel.attribute_lists[0]["appcontainer_sid"] == \
            run.profile.windows_isolation.appcontainer_sid
        assert run.kernel.attribute_lists[0]["capability_count"] == \
            len(run.profile.windows_isolation.capability_sids)
        # The child handles were pushed to the daemon once; the broker keeps its
        # originals, and the pull-side objects are closed after the birth.
        pushes = [entry for entry in run.kernel.duplications if entry[0] == CURRENT_PROCESS]
        assert [(push[1], push[2], push[3]) for push in pushes] == [
            (CHILD_PROCESS_HANDLE, CLIENT_TABLE_HANDLE, False),
            (CHILD_THREAD_HANDLE, CLIENT_TABLE_HANDLE, False)]
        assert result["process_handle"] == CLIENT_CHILD_HANDLES[0]
        assert result["thread_handle"] == CLIENT_CHILD_HANDLES[1]
        assert PULLED_TOKEN in run.kernel.closed and set(PULLED_STDIO) <= set(run.kernel.closed)
        assert CHILD_PROCESS_HANDLE not in run.kernel.closed
        assert sorted(run.kernel.freeds) == sorted(
            set(run.kernel.allocated_sids) | run.kernel.string_sid_allocations)
        # A second create for this birth is refused by the durable claim ledger,
        # and the verified pull is never re-attempted.
        with pytest.raises(WindowsBrokerError) as again:
            run.launch(client=run.new_client())
        assert again.value.code == "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED", again.value.code
        assert len(run.kernel.create_calls) == 1
        assert len(pulls(run.kernel)) == 4
    finally:
        run.close()



def test_the_desktop_settles_only_on_the_brokers_own_confirmed_child_exit(tmp_path):
    """SETTLED comes only from the broker's own exit read on its own handle."""
    run = BrokerBirthFixture(tmp_path / "settle")
    try:
        run.launch()
        run.exit_child()
        settled = run.settle()
        assert settled["state"] == "SETTLED"
        assert settled["exit_proof"] == "ORIGINAL_CHILD_EXIT_ON_ORIGINAL_HANDLE"
        # The broker read the exit code and the unchanged birth on its own
        # original handles, then closed both of them itself.
        assert {CHILD_PROCESS_HANDLE, CHILD_THREAD_HANDLE} <= set(run.kernel.closed)
        assert run.owners[0].settled == ["SETTLED"]
    finally:
        run.close()


def test_a_settle_dispatched_early_is_refused_and_never_replayed(tmp_path):
    """desktop.settle is one dispatch per birth: no retry, no queued settle.

    Both early attempts are deterministic refusals that leave every handle
    owned and the record BOUND, and the durable claim ledger then refuses any
    second settlement dispatch for this birth even after the child really
    exited.  This is the operational consequence of the anti-replay design and
    is pinned here deliberately: the daemon may dispatch settle only once the
    child exit is already provable, because a premature attempt permanently
    fences this birth's settlement (and therefore the DONE-settle proof the
    next birth's supersession needs).
    """
    for label, attested in (("unattested", False), ("child-live", True)):
        run = BrokerBirthFixture(tmp_path / ("settle-early-" + label))
        try:
            run.launch()
            with pytest.raises(WindowsBrokerError) as refused:
                run.settle(attested=attested)
            expected = ("HOST_BROKER_DESKTOP_EXIT_NOT_ATTESTED" if not attested
                        else "HOST_BROKER_DESKTOP_CHILD_ACTIVE")
            assert refused.value.code == expected, (label, refused.value.code)
            assert {CHILD_PROCESS_HANDLE, CHILD_THREAD_HANDLE}.isdisjoint(run.kernel.closed)
            assert run.owners[0].settled == []
            run.exit_child()
            with pytest.raises(WindowsBrokerError) as replay:
                run.settle(client=run.new_client())
            assert replay.value.code == "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED"
            assert CHILD_PROCESS_HANDLE not in run.kernel.closed
            assert run.owners[0].settled == []
        finally:
            run.close()


def test_an_unbound_broker_desktop_releases_as_closed_no_child(tmp_path):
    """OPEN with no bound child closes through the real daemon-side owner.

    create_private_session0_desktop_via_broker is the production route the T037
    launch path uses, so the object under test is the same
    BrokerPrivateSession0Desktop the daemon holds.  With no child ever bound its
    settle sends child_exit_attested=False, and the broker must still release the
    station/desktop it created: the caller boolean can never justify keeping a
    Session-0 object alive, and it can never turn an OPEN cleanup into a proven
    child exit.  CLOSED_NO_CHILD and SETTLED stay apart on both sides.
    """
    run = BrokerBirthFixture(tmp_path / "open-release", owner_route=True)
    try:
        owner = run.owner
        assert owner.state == "PINNED" and owner.child_bound is False
        assert run.owners[0].settled == []
        assert owner.settle_owned() is None
        assert owner.state == "CLOSED_NO_CHILD"
        assert owner._release_proof == "NO_CHILD_EVER_BOUND"
        # The broker released its own desktop object exactly once, and no child
        # was ever created for this birth.
        assert run.owners[0].settled == ["SETTLED"]
        assert run.kernel.create_calls == []
        # The client records the outcome, so a second settle issues no wire call.
        owner.settle_owned()
        assert owner.state == "CLOSED_NO_CHILD"
        # Another session still cannot re-dispatch this admitted step.
        with pytest.raises(WindowsBrokerError) as replay:
            run.settle(client=run.new_client())
        assert replay.value.code == "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED", replay.value.code
        # A closed desktop can never take a child: the pull is refused before any
        # native call, and every handle the broker took is closed again.
        with pytest.raises(WindowsBrokerError) as late:
            run.launch()
        assert late.value.code == "HOST_BROKER_DESKTOP_STATE_INVALID", late.value.code
        assert run.kernel.create_calls == []
        assert PULLED_TOKEN in run.kernel.closed
        assert set(PULLED_STDIO) <= set(run.kernel.closed)
    finally:
        run.close()


def test_a_malformed_broker_desktop_descriptor_fences_the_original_birth(tmp_path):
    """A broker answer this side cannot bind is never recorded as no-effect.

    desktop.create was already dispatched, so the broker may really own a
    window station and desktop for this birth.  A descriptor that does not
    match the pinned station/desktop naming must refuse at execution stage with
    safe_retry=False, must leave the broker's objects retained, must not be
    re-dispatched, and must move the original durable birth row out of PENDING
    so neither the store nor the broker accepts another step or another birth
    for that origin/role/argv/session triple.
    """
    run = BrokerBirthFixture(tmp_path / "malformed-descriptor", make_desktop=False)
    try:
        real = WindowsNativeBrokerBackend.desktop_create

        def altered(self, birth_binding_sha256, session, *, launch_proof=None):
            answer = real(self, birth_binding_sha256, session, launch_proof=launch_proof)
            # A default-station name is the realistic corruption: the object the
            # broker really created is not the private one this side may name.
            answer["station_name"] = "Winsta-Default"
            answer["lp_desktop"] = "Winsta-Default" + BS + "cmcpmain"
            return answer

        run._install(WindowsNativeBrokerBackend, "desktop_create", altered)
        with pytest.raises(PrivateDesktopError) as caught:
            desktop_module.create_private_session0_desktop_via_broker(
                run.client, run.api, birth_admission_sha256=run.birth["birth_sha256"])
        assert caught.value.code == ERROR_DESKTOP_FAILED, caught.value.code
        assert caught.value.safe_retry is False and caught.value.stage == "execution"
        assert caught.value.details["birth_binding_sha256"] == run.birth["birth_sha256"]
        issued = caught.value.details["broker_desktop_id"]
        assert isinstance(issued, str) and issued
        # Nothing here reaches into the broker's resources: no settle, no close,
        # and no second desktop.create for the admitted step.
        assert run.owners[0].settled == []
        with pytest.raises(WindowsBrokerError) as replay:
            run.client.desktop_create(birth_admission_sha256=run.birth["birth_sha256"])
        assert replay.value.code == "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED", replay.value.code
        assert run.owners[0].settled == []
        # The durable fence is the store's single-use abandon, not a local flag.
        fenced = primary.fence_birth_durable_unknown(
            run.store, run.birth["birth_sha256"], reason="broker_desktop_create_unverified")
        assert fenced["birth_state"] == "UNKNOWN"
        assert LAUNCH_BIRTH_ABANDONED_EVENT in [
            event["event"] for event in run.store.events("job-op-start")]
        # Already fenced: the fence is idempotent and never a re-open.
        assert primary.fence_birth_durable_unknown(
            run.store, run.birth["birth_sha256"],
            reason="broker_desktop_create_unverified")["birth_state"] == "UNKNOWN"
        with pytest.raises(ResourcePolicyError) as triple:
            _birth(run.store, run.profile, run.command)
        assert triple.value.code == "LAUNCH_BIRTH_PENDING_UNRESOLVED", triple.value.code
        # The broker reads the same durable state and refuses every later step
        # for this birth, before any desktop object is touched.
        run.client.record_launch_authority(run.birth["birth_sha256"])
        with pytest.raises(WindowsBrokerError) as late:
            run.client.desktop_create(birth_admission_sha256=run.birth["birth_sha256"])
        assert late.value.code == "HOST_BROKER_BIRTH_STATE_UNKNOWN", late.value.code
        assert run.owners[0].settled == []
    finally:
        run.close()


def test_the_daemon_fences_the_birth_when_a_broker_answer_cannot_be_bound():
    """The launch route cannot treat an unbound broker desktop as a clean failure."""
    body = inspect.getsource(win._Win32LaunchApi.create_suspended_appcontainer_child)
    # one import and one call: the route cannot both create the broker desktop
    # and keep an in-process owner for the same birth
    assert body.count("import create_private_session0_desktop_via_broker") == 1
    assert body.count("create_private_session0_desktop_via_broker(") == 1
    point = body.index("create_private_session0_desktop_via_broker(")
    # The create is inside a guarded region: a broker answer is only ever
    # dropped on the floor if the fence runs first.
    assert "try:" in body[point - 400:point], body[point - 400:point]
    assert "except BaseException as error:" in body[point:point + 1400]
    assert "preparation.fence_external_effect_unknown(" in body[point:point + 1600]
    assert "preparation.fence_external_effect_unknown(" in body
    assert "broker_desktop_create_unverified" in body
    # The digest and the store that minted it are both single-assign, and the
    # fence goes through the durable abandon, never a local state flag.
    assert "launch_birth_store" in primary.OriginalBirthPreparation._FIXED
    fence = inspect.getsource(primary.OriginalBirthPreparation.fence_external_effect_unknown)
    assert "fence_birth_durable_unknown" in fence
    assert "raise self.unknown(error)" in fence
    guard = inspect.getsource(primary.fence_birth_durable_unknown)
    assert "abandon_launch_birth_admission" in guard
    assert "close_launch_birth_admission" not in guard


def test_a_forged_token_is_refused_before_any_create_and_never_retried(tmp_path):
    run = BrokerBirthFixture(tmp_path / "forged", candidate=reduced_token(
        privileges=SOURCE_PRIVILEGES))
    try:
        with pytest.raises(WindowsBrokerError) as caught:
            run.launch()
        assert caught.value.code == FORGED, caught.value.code
        assert run.kernel.create_calls == [] and "CREATE_SUSPENDED" not in run.kernel.events
        # The pull itself is closed even though nothing was created.
        assert PULLED_TOKEN in run.kernel.closed
        assert set(PULLED_STDIO) <= set(run.kernel.closed)
        # No second pull for this birth, from any session.
        with pytest.raises(WindowsBrokerError) as retry:
            run.launch(client=run.new_client())
        assert retry.value.code == "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED", retry.value.code
        assert run.kernel.create_calls == []
        assert run.settle()["state"] == "CLOSED_NO_CHILD"
    finally:
        run.close()


def test_a_recycled_peer_pid_pulls_nothing_at_all(tmp_path):
    """The PID must still carry the FILETIME this session authenticated."""
    run = BrokerBirthFixture(tmp_path / "recycled", peer_birth=CLIENT_FILETIME + 10_000)
    try:
        with pytest.raises(WindowsBrokerError) as caught:
            run.launch()
        assert caught.value.code == "HOST_BROKER_BIRTH_PEER_BIRTH_MISMATCH", caught.value.code
        assert run.kernel.token_reads == [] and run.kernel.duplications == []
        assert run.kernel.opened_process_tokens == []
        assert run.kernel.create_calls == []
    finally:
        run.close()


def test_a_locator_that_is_not_in_the_peers_live_handle_table_is_refused(tmp_path):
    """A locator the peer's live handle table cannot resolve pulls nothing further.

    The two cases differ in what was already pulled, and the broker must close
    exactly what it took: a dead token locator pulls nothing at all, while a
    dead stdio locator leaves the token and the earlier stdio duplicates that
    must all be closed before the refusal returns.
    """
    run = BrokerBirthFixture(tmp_path / "locator-token")
    try:
        with pytest.raises(WindowsBrokerError) as caught:
            run.launch(token_handle=999)
        assert caught.value.code == "HOST_BROKER_BIRTH_TOKEN_HANDLE_UNRESOLVED"
        assert run.kernel.create_calls == []
        # One unresolved DuplicateHandle attempt, no broker-side handle at all,
        # and the peer/source handles the pull opened are closed.
        assert [(pull[1], pull[2], pull[3]) for pull in pulls(run.kernel)] == [
            (999, CURRENT_PROCESS, False)]
        assert PEER_LIVE_TOKEN in run.kernel.closed and PEER_PROCESS_HANDLE in run.kernel.closed
        assert PULLED_TOKEN not in run.kernel.closed
    finally:
        run.close()
    run = BrokerBirthFixture(tmp_path / "locator-stdio")
    try:
        with pytest.raises(WindowsBrokerError) as caught:
            run.launch(stdio=(601, 602, 999))
        assert caught.value.code == "HOST_BROKER_BIRTH_STDIO_HANDLE_UNRESOLVED"
        assert run.kernel.create_calls == []
        assert [pull[1] for pull in pulls(run.kernel)] == [DAEMON_TOKEN_HANDLE, 601, 602, 999]
        assert {PULLED_TOKEN, PULLED_STDIO[0], PULLED_STDIO[1]} <= set(run.kernel.closed)
        assert run.kernel.closed.count(PULLED_TOKEN) == 1
        assert PULLED_STDIO[2] not in run.kernel.closed
    finally:
        run.close()


def test_an_interrupted_token_read_is_reported_unknown_and_is_never_replayed(tmp_path):
    """A read that dies mid-call is never dressed up as a clean refusal.

    The token had already been duplicated and partially read, so whether the
    broker is holding anything usable is unknowable: the wire reports UNKNOWN,
    the half-read duplicate is closed exactly once, the attempt is never
    re-read, and the claim ledger blocks a second dispatch for this birth.
    """
    run = BrokerBirthFixture(tmp_path / "unknown", raise_reads={PULLED_TOKEN: (10,)})
    try:
        with pytest.raises(WindowsBrokerEffectUnknownError) as caught:
            run.launch()
        assert caught.value.code == "HOST_BROKER_BIRTH_HANDOFF_UNKNOWN", caught.value.code
        assert run.kernel.create_calls == []
        assert PULLED_TOKEN in run.kernel.closed
        assert [read for read in run.kernel.token_reads if read[0] == PULLED_TOKEN] == [
            (PULLED_TOKEN, 1, False), (PULLED_TOKEN, 1, True),
            (PULLED_TOKEN, 8, False), (PULLED_TOKEN, 8, True), (PULLED_TOKEN, 10, False)]
        with pytest.raises(WindowsBrokerError) as retry:
            run.launch(client=run.new_client())
        assert retry.value.code == "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED", retry.value.code
        assert run.kernel.create_calls == []
    finally:
        run.close()


def test_a_clean_os_refusal_to_read_a_class_leaves_no_effect_and_no_retry(tmp_path):
    """The OS answering "no" is a definite refusal, not an ambiguous effect.

    Nothing was created, every pull is closed, the desktop record stays
    settleable as CLOSED_NO_CHILD, and the wire still gets no second shot at
    the same admitted step.
    """
    run = BrokerBirthFixture(tmp_path / "unreadable", fail_reads={PULLED_TOKEN: (10,)})
    try:
        with pytest.raises(WindowsBrokerError) as caught:
            run.launch()
        assert caught.value.code == "T037_UNSUPPORTED", caught.value.code
        assert run.kernel.create_calls == [] and "CREATE_SUSPENDED" not in run.kernel.events
        assert PULLED_TOKEN in run.kernel.closed
        assert run.kernel.closed.count(PULLED_TOKEN) == 1
        with pytest.raises(WindowsBrokerError) as retry:
            run.launch(client=run.new_client())
        assert retry.value.code == "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED"
        assert run.kernel.create_calls == []
        assert run.settle()["state"] == "CLOSED_NO_CHILD"
    finally:
        run.close()


def test_stdio_that_is_not_the_peers_inheritable_named_pipes_is_refused(tmp_path):
    cases = (("broker-own-pipe", {"stdio_path": PIPE_DEVICE_BROKER}, {}),
             ("character-device", {"stdio_kind": 2}, {}),
             ("not-inheritable", {"stdio_inheritable": False}, {}))
    for label, kernel_changes, launch_changes in cases:
        run = BrokerBirthFixture(tmp_path / ("stdio-" + label), **kernel_changes)
        try:
            with pytest.raises(WindowsBrokerError) as caught:
                run.launch(**launch_changes)
            assert caught.value.code == STDIO_FORGED, (label, caught.value.code)
            assert run.kernel.create_calls == []
        finally:
            run.close()


def test_a_definite_native_failure_leaves_no_child_and_no_replay(tmp_path):
    run = BrokerBirthFixture(tmp_path / "create-false", create_fails=True)
    try:
        with pytest.raises(WindowsBrokerError) as caught:
            run.launch()
        assert caught.value.code == "HOST_BROKER_LAUNCH_FAILED", caught.value.code
        assert run.kernel.duplications and run.kernel.create_calls == [
            run.kernel.create_calls[0]]
        assert run.settle()["state"] == "CLOSED_NO_CHILD"
        with pytest.raises(WindowsBrokerError) as retry:
            run.launch(client=run.new_client())
        assert retry.value.code == "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED"
    finally:
        run.close()


def test_an_unproven_child_parent_lineage_fences_the_birth_as_unknown(tmp_path):
    """The broker must be the recorded real father or nothing binds."""
    run = BrokerBirthFixture(tmp_path / "lineage", parent=BROKER_PID + 1)
    try:
        with pytest.raises(WindowsBrokerEffectUnknownError) as caught:
            run.launch()
        assert caught.value.code == "HOST_BROKER_LAUNCH_UNKNOWN", caught.value.code
        assert run.kernel.create_calls and "CREATE_SUSPENDED" in run.kernel.events
        # The created child keeps every handle: an ambiguous birth is never
        # cleaned up as if it had not happened, and never re-dispatched.
        assert CHILD_PROCESS_HANDLE not in run.kernel.closed
        # An UNKNOWN dispatch fences the wire session that ran it, so the
        # recovery read comes from a fresh authenticated session on the same
        # daemon PID+FILETIME; it is answered RECOVERY_REQUIRED, never settled.
        with pytest.raises(WindowsBrokerError) as settle:
            run.settle(client=run.new_client())
        assert settle.value.code == "HOST_BROKER_DESKTOP_RECOVERY_REQUIRED", settle.value.code
        assert CHILD_PROCESS_HANDLE not in run.kernel.closed
        assert run.owners[0].settled == []
        with pytest.raises(WindowsBrokerError) as retry:
            run.launch(client=run.new_client())
        assert retry.value.code == "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED"
    finally:
        run.close()


def test_an_unproven_parentage_query_is_never_treated_as_a_pass(tmp_path):
    run = BrokerBirthFixture(tmp_path / "lineage-query", child_parent_probe=False)
    try:
        with pytest.raises(WindowsBrokerEffectUnknownError) as caught:
            run.launch()
        assert caught.value.code == "HOST_BROKER_LAUNCH_UNKNOWN", caught.value.code
    finally:
        run.close()


def test_handles_are_still_never_pushed_into_the_broker(tmp_path):
    """The pull direction is one-way: the client cannot hand the broker a handle."""
    run = BrokerBirthFixture(tmp_path / "direction")
    try:
        for value in (5, DAEMON_TOKEN_HANDLE, -1, 0):
            with pytest.raises(WindowsBrokerError) as caught:
                run.client.launch_api().duplicate_to_broker(value)
            assert caught.value.code == "HOST_BROKER_HANDLE_DIRECTION_REFUSED", value
    finally:
        run.close()


def _service_route_source():
    source = Path(service_main_for.__code__.co_filename).read_text(encoding="utf-8")
    route = source[source.index("def service_main_for"):]
    return source, route[:route.index("\n    return identity.service_name, service_main")]


def test_the_service_route_now_wires_one_real_launch_authority():
    """Production reaches the birth only through the store-backed token authority."""
    source, route = _service_route_source()
    assert "OperationStoreLaunchAdmissionAuthority(" in route
    assert route.count("launch_authority=launch_authority") == 2, route
    assert "launch_authority=None" not in route
    assert "settlement_journal=journal" in route
    # Both the server and the backend receive the same object: no wire claim can
    # be verified by one authority and consumed by another.
    assert "launch_authority.close()" in route
    assert source.count("launch_authority: Any = None") == 2
    assert source.count("launch_authority=None") == 0


def test_the_launch_authority_surface_is_real_but_still_fail_closed():
    for authority in (None, object()):
        with pytest.raises(ExecutionContractError) as caught:
            validate_launch_token_authority(authority)
        assert caught.value.code == TOKEN_CODE, caught.value.code
    for name in ("restricted_primary_token", "token_binding_sha256"):
        assert hasattr(OperationStoreLaunchAdmissionAuthority, name), name
    validate_launch_token_authority(OperationStoreLaunchAdmissionAuthority)


def test_the_daemon_publishes_only_its_own_locators_after_rechecking_the_birth():
    """The daemon side pins the locator to the live submitted primary handle."""
    body = inspect.getsource(win._Win32LaunchApi.create_suspended_appcontainer_child)
    assert "duplicate_to_broker" not in body
    assert "launch_token = int(preparation.primary_slot.value)" in body
    assert "_birth.recheck_submitted()" in body
    assert "if int(_birth.primary_slot.value) != _token" in body
    assert "token_handle=_token" in body and "stdio_handles=_stdio" in body
    assert "launch_authority" not in body


PROBE = """
import runpy
import sys

CM = "comsol_mcp._windows_t037_privileged_broker"
mode, repo = sys.argv[1], sys.argv[2]
sys.path.insert(0, repo)

if mode == "dash_m":
    try:
        runpy._run_module_as_main(CM)
        print("MODULE_RAN")
    except SystemExit as exc:
        print("SYSEXIT", exc.code)
    except BaseException as exc:
        print("RAISED", type(exc).__name__)
    bound = sys.modules.get(CM)
    print("ALIAS_BOUND", bound is not None, bound is sys.modules.get("__main__"),
          getattr(bound, "__name__", None), getattr(bound, "_CANONICAL_MODULE_NAME", None))
elif mode == "canonical_first":
    import comsol_mcp._windows_t037_privileged_broker as first
    try:
        runpy._run_module_as_main(CM)
        print("SECOND_RAN")
    except BaseException as exc:
        print("REFUSED", type(exc).__name__, str(exc)[:170])
    print("STILL_ONE", sys.modules.get(CM) is first)
elif mode == "embedded":
    try:
        runpy.run_module(CM, run_name="__main__")
        print("EMBEDDED_RAN")
    except BaseException as exc:
        print("REFUSED", type(exc).__name__, str(exc)[:170])
    print("NO_ALIAS", sys.modules.get(CM) is None)
"""


def _probe(tmp_path, mode):
    script = tmp_path / "w30_main_alias_probe.py"
    script.write_text(PROBE, encoding="utf-8")
    finished = subprocess.run([sys.executable, str(script), mode, str(REPO)],
                              capture_output=True, text=True, timeout=180)
    return finished.stdout + finished.stderr


def test_minus_m_launch_binds_one_canonical_broker_module(tmp_path):
    """python -m is the pinned SCM entry point, so it must yield one class set."""
    output = _probe(tmp_path, "dash_m")
    assert "ALIAS_BOUND True True __main__ " + _CANONICAL_MODULE_NAME in output, output
    assert "main identity refused" not in output, output


def test_a_conflicting_canonical_import_refuses_before_a_second_class_set(tmp_path):
    """Canonical import first and then -m must not fork a second class registry."""
    output = _probe(tmp_path, "canonical_first")
    assert ("REFUSED RuntimeError host broker main identity refused: a different" in output), (
        output)
    assert "STILL_ONE True" in output, output
    assert "SECOND_RAN" not in output, output


def test_an_embedded_runpy_execution_is_refused(tmp_path):
    """run_module with run_name=__main__ is not a process -m launch, so it refuses."""
    output = _probe(tmp_path, "embedded")
    assert ("REFUSED RuntimeError host broker main identity refused: this code is not running"
            in output), output
    assert "NO_ALIAS True" in output, output


def test_direct_file_execution_refuses_without_package_identity():
    target = REPO / "comsol_mcp" / "_windows_t037_privileged_broker.py"
    finished = subprocess.run([sys.executable, str(target)], capture_output=True,
                              text=True, timeout=180)
    combined = finished.stdout + finished.stderr
    assert finished.returncode != 0
    assert ("host broker main identity refused: start with python -m "
            "comsol_mcp._windows_t037_privileged_broker") in combined, combined
    assert "attempted relative import" not in combined, combined


def _hellos(run):
    """Count the authenticated HELLO exchanges the broker really accepted."""
    seen = []
    real = WindowsHostBrokerServer.verify_client

    def counted(self, hello, pipe_peer_pid):
        seen.append(hello["client_nonce"])
        return real(self, hello, pipe_peer_pid)

    run._install(WindowsHostBrokerServer, "verify_client", counted)
    return lambda: len(seen)


def session_state(client):
    return (client._session_owner, client._session_depth, client._transport is not None)


def test_every_broker_birth_step_opens_and_closes_its_own_session(tmp_path):
    """No birth step may assume a session some earlier operation opened.

    The broker serves one instance and its pipe carries one authenticated
    connection, so the desktop create, launch and settle steps of one birth
    cannot share one parked session.  With the session the fixture opened
    closed again, the production create route, the wire launch step and the
    wire settle must still complete through the real server, the store-backed
    launch authority and the durable claim journal, one authenticated session
    each, and none of them may leave the pipe claimed.
    """
    run = BrokerBirthFixture(tmp_path / "per-step-sessions", make_desktop=False)
    try:
        hello_count = _hellos(run)
        run.client.close()
        assert run.client._transport is None and run.server._session_peer == {}
        assert hello_count() == 0
        owner = desktop_module.create_private_session0_desktop_via_broker(
            run.client, run.api, birth_admission_sha256=run.birth["birth_sha256"])
        run.desktop = {"desktop_id": owner.descriptor_id()}
        assert owner.state == "PINNED" and len(run.owners) == 1
        assert run.client._transport is None, "desktop.create parked the single pipe"
        assert run.server._session_peer == {} and hello_count() == 1
        run.launch()
        assert run.client._transport is None, "desktop.launch_create parked the pipe"
        assert run.server._session_peer == {} and hello_count() == 2
        assert len(run.kernel.create_calls) == 1
        assert len(pulls(run.kernel)) == 4
        run.exit_child()
        settled = run.settle()
        assert settled["state"] == "SETTLED"
        assert run.client._transport is None, "desktop.settle parked the pipe"
        assert run.server._session_peer == {} and hello_count() == 3
        # Three separate sessions still dispatched each admitted step exactly
        # once: the durable claim ledger, not the live connection, is the
        # anti-replay boundary.
        with pytest.raises(WindowsBrokerError) as replay:
            run.launch()
        assert replay.value.code == "HOST_BROKER_ADMISSION_ALREADY_DISPATCHED", replay.value.code
        assert len(run.kernel.create_calls) == 1
        assert len(pulls(run.kernel)) == 4
    finally:
        run.close()


def test_a_broker_birth_step_refuses_to_ride_another_operations_session(tmp_path):
    """A live session bound to another admission is refused, never hijacked.

    The host-control route opens its own authenticated session, and a PROJECT
    birth arriving on the same process-wide client must neither drive that
    session nor close it.  The refusal happens before any request leaves this
    process, so no window station or desktop is created, no claim is consumed,
    and the same admitted step still runs once it owns its own session.
    """
    run = BrokerBirthFixture(tmp_path / "foreign-session", make_desktop=False)
    try:
        hello_count = _hellos(run)
        run.client.note_admission(phase="APPLY", plan_sha256=run.client.profile.sha256,
                                  admission_id="host:job-op-start")
        with pytest.raises(WindowsBrokerError) as ride:
            desktop_module.create_private_session0_desktop_via_broker(
                run.client, run.api, birth_admission_sha256=run.birth["birth_sha256"])
        assert ride.value.code == "HOST_BROKER_SESSION_OWNED_ELSEWHERE", ride.value.code
        assert ride.value.safe_retry is False
        assert run.owners == [] and hello_count() == 0
        assert run.client._transport is not None, "the other admission lost its session"
        assert len(run.server._session_peer) == 1
        assert session_state(run.client) == (None, 0, True)
        # A live session already bound to a different birth is refused the same
        # way: pipe availability never stands in for a birth binding.
        run.client.record_launch_authority("a" * 64)
        with pytest.raises(WindowsBrokerError) as other_birth:
            desktop_module.create_private_session0_desktop_via_broker(
                run.client, run.api, birth_admission_sha256=run.birth["birth_sha256"])
        assert other_birth.value.code == "HOST_BROKER_SESSION_OWNED_ELSEWHERE"
        assert run.owners == [] and hello_count() == 0
        # Nothing was dispatched, so the admitted step is not consumed: once the
        # step owns its own session it runs normally.
        run.client.close()
        owner = desktop_module.create_private_session0_desktop_via_broker(
            run.client, run.api, birth_admission_sha256=run.birth["birth_sha256"])
        assert owner.state == "PINNED" and len(run.owners) == 1
        assert hello_count() == 1 and run.client._transport is None
    finally:
        run.close()


def test_the_broker_launch_route_wraps_its_dispatch_in_the_steps_session():
    """The production launch closure owns the launch session, not a fixture."""
    body = inspect.getsource(win._Win32LaunchApi.create_suspended_appcontainer_child)
    assert body.count("session_scope(") == 1, body.count("session_scope(")
    point = body.index("with _client.session_scope(_owner):")
    # The effect row and the create share one authenticated session: close()
    # drops the admission note, so a note bound outside the session could never
    # reach the wire.
    record = body.index("_desktop.record_broker_launch_effect(")
    create = body.index("created = _launch.create_suspended(")
    assert point < record < create, (point, record, create)
    # The scope owner is derived from this birth's durable admission, so it can
    # never name another operation.
    assert "_owner=broker_client.launch_admission_id(birth_admission)" in body
    assert "broker_client.session_scope(" not in body.split("def broker_create")[0]
