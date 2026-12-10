"""SOFTWARE_ONLY fake-native contracts for the durable companion-receipt ledger.

The fake-native backend models the exact Win32 facts the decisions depend on:
DACL evaluation for a restricted token (effective grant = intersection of the
normal-token half and the TOKEN_RESTRICTED_SIDS half), per-open share modes
(an open that shares only FILE_SHARE_READ blocks every later write/delete/
replace open), append-only write semantics (FILE_APPEND_DATA without
FILE_WRITE_DATA can only extend EOF), stable per-object file IDs, final-path
resolution and self-relative security-descriptor bytes digested by the real
canonical_security_descriptor_sha256. Nothing here is native Windows
acceptance: no host SDK call happens and CREATE_NEW, FileIdInfo, flush and
share exclusivity remain NOT_RUN natively. What is proven is that the
decision logic is exercised against signed APPLY/RESTORE, restart, tampering,
truncation, swap, widened DACLs and unknown write/flush. The valid-prefix
truncation test below checks a distinct restart-time rollback threat.

Runnable without pytest:
    python -B -W error -m tests.test_windows_bootstrap_receipt_store
"""
from __future__ import annotations

import contextlib
import ntpath
import sys
import threading
import types

try:  # offline no-pytest runs: the imported fixture modules need decorators only
    import pytest  # noqa: F401
except ModuleNotFoundError:  # pragma: no cover - offline driver path
    class _ImportStub:
        def __getattr__(self, name):
            return self

        def __call__(self, *args, **kwargs):
            if len(args) == 1 and not kwargs and callable(args[0]):
                return args[0]
            return lambda fn: fn

    _stub = types.ModuleType("pytest")
    _stub.__getattr__ = lambda name: _ImportStub()
    sys.modules["pytest"] = _stub

from comsol_mcp import _windows_bootstrap_companion_receipts as rcpts
from comsol_mcp import _windows_bootstrap_receipt_channel as ch
from comsol_mcp import _windows_bootstrap_receipt_store as st
from comsol_mcp._execution_contract import ExecutionContractError
from tests.test_windows_host_bootstrap import PREFIX, SERVICE_SID, policy_sd
from tests.test_windows_host_bootstrap_companion import environment, owner_of
from tests.test_windows_bootstrap_companion_receipts import fresh_companion_retention
from tests.test_windows_bootstrap_receipt_channel import (
    CLIENT_PID, DAEMON_PID, OWNER_BIRTH, Env, FakePipe, proc_row)

ACTOR_SID = "S-1-5-21-1-2-3-1001"
ADMINISTRATORS = "S-1-5-32-544"
LOCAL_SYSTEM = "S-1-5-18"
STORE_PARENT = PREFIX + r"\receipt-store"
STORE_NAME = "companion-receipts.ledger"
STORE_PATH = ntpath.join(STORE_PARENT, STORE_NAME)
WITNESS_PARENT = PREFIX + r"\receipt-witness"
WITNESS_NAME = "chain-witness.ledger"
WITNESS_PATH = ntpath.join(WITNESS_PARENT, WITNESS_NAME)
INSTALLER_IMAGE = PREFIX + r"\tools\bootstrap-installer.exe"
DAEMON_IMAGE = PREFIX + r"\python312\tools\python.exe"
PIPE_NAME = r"\\.\pipe\comsol-mcp-w30-receipt-fixture"

DAEMON_TOKEN = {"user": LOCAL_SYSTEM, "groups": [LOCAL_SYSTEM, SERVICE_SID],
                "restricted": [SERVICE_SID, "S-1-5-33"]}
ACTOR_TOKEN = {"user": ACTOR_SID, "groups": [ACTOR_SID, ADMINISTRATORS], "restricted": []}


def raises_store(action, code):
    try:
        action()
    except st.ReceiptStoreError as exc:
        assert exc.code == code, (exc.code, code, str(exc))
        assert exc.safe_retry is False
        return exc
    raise AssertionError("expected a fail-closed ReceiptStoreError " + code)


def raises_denied(action):
    try:
        handle = action()
    except (PermissionError, OSError):
        return
    raise AssertionError("expected access denial or sharing violation, got handle " + str(handle))


# ---------------------------------------------------------------------------
# Fake-native Win32 model
# ---------------------------------------------------------------------------


class FakeObject:
    def __init__(self, path, *, directory, owner):
        self.path = path
        self.normpath = ntpath.normcase(path)
        self.directory = directory
        self.owner = owner
        self.aces = []
        self.data = b""
        self.links = 1
        self.file_id = None
        self.attributes = st.FILE_ATTRIBUTE_DIRECTORY if directory else st.FILE_ATTRIBUTE_NORMAL


class FakeNativeIO:
    """File-ID-stable, ACL- and share-modelled stand-in for the Win32 seam."""

    def __init__(self, token):
        self.token = token
        self.volume_serial = 0x5A5B5C5D
        self.objects = {}
        self.opens = {}
        self._next_id = 1000
        self._next_handle = 100
        self.fail_write = None
        self.fail_flush = False
        self.fail_read = False
        self.fail_close = False
        # Path-targeted one-shot faults: the durable pair must fail closed when
        # only one half of it lands, which needs a fault that hits the witness
        # object and not the store object.
        self.fail_append_on = None
        self.fail_flush_on = None
        # (path, byte_count): the write lands part of the payload and then
        # fails, which is what a torn WriteFile looks like on the wire.
        self.partial_append_on = None
        # Fault hooks for the grant read-back: widen_grants models the OS
        # recording more GrantedAccess than the requested mask (what a
        # backup-intent open with SeRestorePrivilege does natively), and
        # fail_granted models the query itself failing.
        self.widen_grants = 0
        self.fail_granted = False
        # Unproven-effect ledger mirroring the production seam: unproven
        # allocations and unconfirmed HANDLEs land here for reconciliation
        # instead of being silently dropped.
        self.unproven_native_allocations: list = []

    # -- trusted setup (models the installer machine, bypasses access checks)
    def seed_directory(self, path, sddl, owner):
        obj = FakeObject(path, directory=True, owner=owner)
        obj.aces = list(st.expected_ace_rows(sddl))
        self._next_id += 1
        obj.file_id = self._next_id
        self.objects[obj.normpath] = obj
        return obj

    # -- access model: the restricted-token check admits a request only when
    # BOTH the normal-token half AND the restricted-SID half grant the mask.
    def _effective_mask(self, obj, token):
        rows = tuple(obj.aces)
        user = str(token["user"]).casefold()
        groups = frozenset({user} | {str(s).casefold() for s in token["groups"]})
        normal = st._half_grant(rows, groups)
        restricted_sids = [str(s).casefold() for s in token["restricted"]]
        if not restricted_sids:
            return normal
        return normal & st._half_grant(rows, frozenset(restricted_sids))

    def _object_at(self, path):
        obj = self.objects.get(ntpath.normcase(path))
        if obj is None:
            raise OSError("ERROR_FILE_NOT_FOUND for " + path)
        return obj

    def _open(self, path, requested, share, token):
        obj = self._object_at(path)
        # Requested rights, including SYNCHRONIZE, must be granted by the
        # modeled DACL rather than supplied by the fake unconditionally.
        effective = self._effective_mask(obj, token)
        if requested & ~effective:
            raise PermissionError("ERROR_ACCESS_DENIED on " + path
                                  + " (missing " + hex(requested & ~effective) + ")")
        # MS-FSA 2.1.5.1.2.2: an opener that cannot obtain FILE_WRITE_DATA on
        # the parent link is forced into share-read, so it can never claim an
        # exclusive open it has no right to.
        parent = self.objects.get(ntpath.normcase(ntpath.dirname(path)))
        if parent is not None and not self._effective_mask(parent, token) & st.FILE_WRITE_DATA:
            share |= st.FILE_SHARE_READ
        # The access check runs first, and MS-FSA 2.1.5.1.2.2 then compares
        # Open.GrantedAccess - not the requested mask - against the share modes
        # already on the object.  widen_grants models an OS-side grant above the
        # DACL (what a backup-intent open with SeRestorePrivilege gets).
        granted = (requested & effective) | self.widen_grants
        conflict = self._sharing_conflict(obj, requested, granted, share)
        if conflict is not None:
            raise PermissionError("ERROR_SHARING_VIOLATION on " + path + " (" + conflict + ")")
        handle = self._next_handle
        self._next_handle += 1
        self.opens[handle] = {"object": obj, "requested": requested, "share": share,
                              "access": granted}
        return handle

    # MS-FSA 2.1.5.1.2.2 gates the sharing check by ACCESS CLASS in both
    # directions: it runs only if the new open requests FILE_READ_DATA,
    # FILE_EXECUTE, FILE_WRITE_DATA, FILE_APPEND_DATA or DELETE, and an
    # existing open is consulted only if it was granted one of those bits.  An
    # attributes-only or READ_CONTROL-only HANDLE is therefore invisible to the
    # model: it never blocks a rename or delete and is never blocked.  The
    # model keeps that asymmetry on purpose so a pin that forgot to request
    # share-counted access would fail here exactly as it does natively.
    def _sharing_conflict(self, obj, requested, granted, share):
        if not requested & st.SHARE_COUNTED_ACCESS:
            return None
        for existing in self.opens.values():
            if existing["object"] is not obj:
                continue
            held = existing["access"]
            if not held & st.SHARE_COUNTED_ACCESS:
                continue
            old_share = existing["share"]
            read_class = st.FILE_READ_DATA | st.FILE_EXECUTE
            write_class = st.FILE_WRITE_DATA | st.FILE_APPEND_DATA
            if not old_share & st.FILE_SHARE_READ and granted & read_class:
                return "existing open denies share-read"
            if not old_share & st.FILE_SHARE_WRITE and granted & write_class:
                return "existing open denies share-write"
            if not old_share & st.FILE_SHARE_DELETE and granted & st.DELETE:
                return "existing open denies share-delete"
            if not share & st.FILE_SHARE_READ and held & read_class:
                return "new open denies share-read to an existing open"
            if not share & st.FILE_SHARE_WRITE and held & write_class:
                return "new open denies share-write to an existing open"
            if not share & st.FILE_SHARE_DELETE and held & st.DELETE:
                return "new open denies share-delete to an existing open"
        return None

    # -- ledger/provision seam
    def open_directory(self, path, share=st.PARENT_PIN_SHARE):
        obj = self._object_at(path)
        if not obj.directory:
            raise OSError("not a directory")
        return self._open(path, st.DAEMON_DIR_REQUEST, share, self.token)

    def open_file(self, parent_path, name):
        path = ntpath.join(parent_path, name)
        obj = self._object_at(path)
        if obj.directory:
            raise OSError("not a file")
        return self._open(path, st.DAEMON_FILE_REQUEST, st.FILE_PIN_SHARE, self.token)

    def create_child(self, parent_path, name, *, creation_sddl):
        path = ntpath.join(parent_path, name)
        # The production seam refuses a birth SDDL outside the protected
        # SYSTEM+original-actor form before any native call (and the fake-ABI
        # lane proves the real CreateFileW is handed a non-NULL
        # SECURITY_ATTRIBUTES carrying exactly this descriptor).
        birth_rows = st.creation_ace_rows(creation_sddl)
        parent = self._object_at(parent_path)
        # MS-FSA 2.1.5.1.1: a create is gated by an AccessCheck of FILE_ADD_FILE
        # against the PARENT's descriptor.
        if not self._effective_mask(parent, self.token) & st.FILE_ADD_FILE:
            raise st.ReceiptStoreError(
                "RECEIPT_LEDGER_NATIVE_IO",
                "CreateFileW CREATE_NEW failed (Win32 5) for " + path
                + ": no FILE_ADD_FILE on " + parent_path)
        if ntpath.normcase(path) in self.objects:
            raise st.ReceiptStoreError("RECEIPT_LEDGER_NATIVE_IO",
                                       "CreateFileW CREATE_NEW failed (Win32 80) for " + path)
        obj = FakeObject(path, directory=False, owner=str(self.token["user"]).casefold())
        self._next_id += 1
        obj.file_id = self._next_id
        # CreateFileW CREATE_NEW with an explicit lpSecurityDescriptor: the
        # object is BORN under exactly the supplied protected descriptor, never
        # under a parent DEFAULT DACL inherited through a NULL
        # lpSecurityAttributes.  The provisioning open below is access-checked
        # against those birth rows, as the OS checks the requested mask
        # against the creation descriptor.
        obj.aces = list(birth_rows)
        self.objects[obj.normpath] = obj
        # share 0 only excludes anyone if the granted access is share-counted,
        # exactly as in the production seam.
        return self._open(path,
                          st.FILE_READ_DATA | st.FILE_APPEND_DATA | st.WRITE_DAC | st.WRITE_OWNER
                          | st.READ_CONTROL | st.FILE_READ_ATTRIBUTES | st.SYNCHRONIZE,
                          0, self.token)

    def create_child_directory(self, parent_path, name, *, actor_user_sid):
        """Model NtCreateFile(FILE_CREATE | FILE_DIRECTORY_FILE) for a directory.

        The gate is the parent's FILE_ADD_SUBDIRECTORY right, and an existing
        name is ERROR_ALREADY_EXISTS: a partially provisioned witness is never
        silently adopted by a later provisioning pass.
        """
        path = ntpath.join(parent_path, name)
        parent = self._object_at(parent_path)
        if not self._effective_mask(parent, self.token) & st.FILE_ADD_SUBDIRECTORY:
            raise st.ReceiptStoreError(
                "RECEIPT_LEDGER_NATIVE_IO",
                "CreateFileW CREATE_NEW failed (Win32 5) for " + path
                + ": no FILE_ADD_SUBDIRECTORY on " + parent_path)
        if ntpath.normcase(path) in self.objects:
            raise st.ReceiptStoreError("RECEIPT_LEDGER_NATIVE_IO",
                                       "CreateFileW CREATE_NEW failed (Win32 80) for " + path)
        obj = FakeObject(path, directory=True, owner=str(self.token["user"]).casefold())
        self._next_id += 1
        obj.file_id = self._next_id
        assert str(actor_user_sid).casefold() == str(self.token["user"]).casefold()
        obj.aces = [(0, 0, st.FILE_ALL_ACCESS, st.LOCAL_SYSTEM_SID),
                    (0, 0, st.FILE_ALL_ACCESS, obj.owner)]
        self.objects[obj.normpath] = obj
        return self._open(path,
                          st.FILE_READ_DATA | st.FILE_APPEND_DATA | st.WRITE_DAC | st.WRITE_OWNER
                          | st.READ_CONTROL | st.FILE_READ_ATTRIBUTES | st.SYNCHRONIZE,
                          0, self.token)

    def set_dacl(self, handle, sddl):
        open_row = self.opens[handle]
        if not open_row["access"] & st.WRITE_DAC:
            raise PermissionError("set_dacl without WRITE_DAC")
        open_row["object"].aces = list(st.expected_ace_rows(sddl))

    def set_owner(self, handle, owner_sid):
        """SetSecurityInfo(OWNER_SECURITY_INFORMATION) through the retained HANDLE."""
        open_row = self.opens[handle]
        if not open_row["access"] & st.WRITE_OWNER:
            raise PermissionError("set_owner without WRITE_OWNER on the retained HANDLE")
        open_row["object"].owner = str(owner_sid).casefold()

    def close(self, handle):
        if self.fail_close:
            raise OSError("CloseHandle failed")
        self.opens.pop(handle, None)

    def identity(self, handle):
        obj = self.opens[handle]["object"]
        return {"file_id": obj.file_id, "volume_serial": self.volume_serial,
                "size": len(obj.data), "attributes": obj.attributes, "links": obj.links}

    def final_path(self, handle):
        return self.opens[handle]["object"].path

    def security(self, handle):
        obj = self.opens[handle]["object"]
        raw_sd = policy_sd(obj.owner.upper(), LOCAL_SYSTEM,
                           [(row[0], row[1], row[2], row[3].upper()) for row in obj.aces])
        return {"raw_sd": raw_sd, "owner_sid": obj.owner, "aces": list(obj.aces),
                "dacl_present": True}

    def granted_access(self, handle):
        if self.fail_granted:
            raise OSError("NtQueryInformationFile(FileAccessInformation) failed")
        return self.opens[handle]["access"]

    def write_append(self, handle, payload):
        open_row = self.opens[handle]
        if open_row["object"].directory:
            raise PermissionError("append to directory")
        if not open_row["access"] & st.FILE_APPEND_DATA:
            raise PermissionError("write on a handle without FILE_APPEND_DATA")
        if (self.fail_append_on is not None
                and open_row["object"].normpath == ntpath.normcase(self.fail_append_on)):
            raise OSError("WriteFile failed on " + open_row["object"].path)
        if (self.partial_append_on is not None
                and open_row["object"].normpath
                == ntpath.normcase(self.partial_append_on[0])):
            open_row["object"].data += payload[:self.partial_append_on[1]]
            raise OSError("WriteFile failed mid-write on " + open_row["object"].path)
        if self.fail_write == "raise":
            raise OSError("WriteFile failed")
        if isinstance(self.fail_write, tuple):
            open_row["object"].data += payload[:self.fail_write[1]]
            raise OSError("WriteFile failed mid-write")
        open_row["object"].data += payload
        return len(payload)

    def flush(self, handle):
        if self.fail_flush:
            raise OSError("FlushFileBuffers failed")
        if (self.fail_flush_on is not None
                and self.opens[handle]["object"].normpath
                == ntpath.normcase(self.fail_flush_on)):
            raise OSError("FlushFileBuffers failed on " + self.opens[handle]["object"].path)

    def read(self, handle, size):
        if self.fail_read:
            raise OSError("ReadFile failed")
        open_row = self.opens[handle]
        if not open_row["access"] & st.FILE_READ_DATA:
            raise PermissionError("read on a handle without FILE_READ_DATA")
        data = open_row["object"].data
        if len(data) != size:
            raise OSError("pinned-length read mismatch (EOF probe)")
        return data

    # -- probes and tampering (other principals / corruption; the ledger never
    # calls these)
    def probe_open(self, path, requested_mask, token, share=0):
        return self._open(path, requested_mask, share, token)

    # -- modelled destructive namespace operations.  A rename or delete is not
    # a bypass here: MS-FSA 2.1.5.15.3 and 2.1.5.15.12 both require the caller
    # to hold a HANDLE already GRANTED DELETE, and FileRenameInformation opens
    # the destination directory with FILE_ADD_FILE and share READ|WRITE|DELETE.
    # Those steps run through the same access and sharing checks as any other
    # open, so the pins' denied share classes are what refuse them.
    def _under(self, obj, parent_obj):
        return obj.normpath != parent_obj.normpath and obj.normpath.startswith(
            parent_obj.normpath + ntpath.sep)

    def _delete_open(self, path, token):
        return self.probe_open(path, st.DELETE | st.SYNCHRONIZE, token,
                               st.FILE_SHARE_READ | st.FILE_SHARE_WRITE | st.FILE_SHARE_DELETE)

    def try_delete(self, path, token):
        handle = self._delete_open(path, token)
        try:
            obj = self.opens[handle]["object"]
            if obj.directory and any(self._under(row, obj) for row in self.objects.values()):
                raise PermissionError("ERROR_DIRECTORY_NOT_EMPTY for " + path)
        finally:
            self.close(handle)
        del self.objects[obj.normpath]
        return True

    def try_rename(self, old_path, new_path, token):
        handle = self._delete_open(old_path, token)
        try:
            obj = self.opens[handle]["object"]
            new_parent = self._object_at(ntpath.dirname(new_path))
            if new_parent.normpath != ntpath.normcase(ntpath.dirname(old_path)):
                dest_handle = self.probe_open(new_parent.path, st.FILE_ADD_FILE | st.SYNCHRONIZE,
                                              token, st.FILE_SHARE_READ | st.FILE_SHARE_WRITE
                                              | st.FILE_SHARE_DELETE)
                self.close(dest_handle)
            if obj.directory and any(self._under(row["object"], obj)
                                     for row in self.opens.values()):
                raise PermissionError("ERROR_ACCESS_DENIED: renamed directory has open files")
        finally:
            self.close(handle)
        return self.move_object(old_path, new_path)

    def try_create_in_parent(self, parent_path, name, token):
        """Modelled create, per MS-FSA 2.1.5.1.1: a new child is gated by an
        AccessCheck of FILE_ADD_FILE against the PARENT'S DESCRIPTOR, not by the
        share mode of any open on the parent.  The model keeps that asymmetry so
        it cannot flatter the design: the daemon's sealed grant refuses it, a
        full-control principal is allowed, and the store's protection against
        name displacement comes from the file pin instead."""
        parent = self._object_at(parent_path)
        if not self._effective_mask(parent, token) & st.FILE_ADD_FILE:
            raise PermissionError("ERROR_ACCESS_DENIED: no FILE_ADD_FILE on " + parent_path
                                  + " for this token")
        path = ntpath.join(parent_path, name)
        if ntpath.normcase(path) in self.objects:
            raise PermissionError("ERROR_OBJECT_NAME_COLLISION for " + path)
        new_obj = FakeObject(path, directory=False, owner=str(token["user"]).casefold())
        self._next_id += 1
        new_obj.file_id = self._next_id
        new_obj.aces = list(parent.aces)
        self.objects[new_obj.normpath] = new_obj
        return new_obj.file_id

    def bypass_truncate(self, path, size):
        self._object_at(path).data = self._object_at(path).data[:size]

    def bypass_append(self, path, payload):
        self._object_at(path).data += payload

    def widen_dacl(self, path, sid, mask):
        obj = self._object_at(path)
        target = str(sid).casefold()
        obj.aces = [(row[0], row[1], mask if row[3] == target else row[2], row[3])
                    for row in obj.aces]

    def swap_object_at(self, path):
        # OUT OF MODEL: this plants a different object at the pinned NAME
        # without going through any open.  Natively that ordering is not
        # available while a ledger is bound - a same-name replacement first has
        # to remove the pinned object, and the file pin refuses the DELETE grant
        # that removal needs (see test_ledger_pins_are_share_counted_...).  The
        # helper therefore stands for an out-of-band edit of the volume or a
        # restore from backup, and the assertions it feeds are object-identity
        # refusals, not share-mode ones.
        old = self._object_at(path)
        replacement = FakeObject(old.path, directory=False, owner=old.owner)
        replacement.aces = list(old.aces)
        self._next_id += 1
        replacement.file_id = self._next_id
        self.objects[old.normpath] = replacement
        return old, replacement

    def move_object(self, old_path, new_path):
        # OUT OF MODEL namespace move; see swap_object_at.
        obj = self._object_at(old_path)
        del self.objects[obj.normpath]
        obj.path = new_path
        obj.normpath = ntpath.normcase(new_path)
        self.objects[obj.normpath] = obj
        return obj



# ---------------------------------------------------------------------------
# Fixtures: real minted+signed receipts from the original owner, and a
# provisioned store whose plan pins the provisioned object exactly.
# ---------------------------------------------------------------------------


class FakeIdentity:
    """Identity seam shaped exactly like the production process-identity API."""

    def __init__(self, row):
        self.row = row

    def current_process_id(self):
        return DAEMON_PID

    def process_identity(self, pid):
        return dict(self.row)


def daemon_row(**changes):
    row = proc_row(DAEMON_PID, 133_000_000_000_000_000, DAEMON_IMAGE, LOCAL_SYSTEM,
                   [LOCAL_SYSTEM, SERVICE_SID], [SERVICE_SID, "S-1-5-33"], 0, False)
    row.update(changes)
    return row


@contextlib.contextmanager
def receipt_session():
    """One install session whose owner mints genuine signed APPLY/RESTORE receipts."""
    with fresh_companion_retention():
        plan, backend = environment()
        installer, intent = owner_of(plan, backend)
        signing = rcpts.mint_receipt_signing_authority()
        rcpts.provision_receipt_signing_authority(installer, signing)
        installer.prepare()
        yield {"plan": plan, "backend": backend, "installer": installer, "intent": intent,
               "signing": signing}


def authority_for(env, verification_key_hex):
    plan, intent = env["plan"], env["intent"]
    return ch.TrustedChannelAuthority(
        pipe_name=PIPE_NAME, actor_user_sid=ACTOR_SID,
        installer_image_path=INSTALLER_IMAGE, installer_image_sha256="11" * 32,
        installer_image_security_sha256="22" * 32, installer_pid=CLIENT_PID,
        installer_birth_filetime_hex=format(OWNER_BIRTH, "016x"), verification_key_hex=verification_key_hex,
        primary_service_name=plan.service_name, primary_service_sid=SERVICE_SID,
        broker_service_name=intent.service_name, broker_service_sid=intent.service_sid,
        broker_binary_path=intent.binary_path, broker_binary_sha256=intent.binary_sha256,
        broker_service_security_sha256=intent.service_security_sha256,
        expected_intent_sha256=intent.sha256, expected_plan_sha256=plan.sha256)


def provisioned_store():
    """Seal the parent, provision the store as the actor, hand back daemon-mode IO."""
    native = FakeNativeIO(ACTOR_TOKEN)
    # The fixture root exists as a namespace object so a cross-directory rename
    # has a real destination directory to open.
    native.seed_directory(PREFIX,
                          st.store_parent_sddl(daemon_service_sid=SERVICE_SID,
                                               actor_user_sid=ACTOR_SID),
                          ACTOR_SID.casefold())
    native.seed_directory(STORE_PARENT,
                          st.store_parent_sddl(daemon_service_sid=SERVICE_SID,
                                               actor_user_sid=ACTOR_SID),
                          ACTOR_SID.casefold())
    # The witness namespace is NOT seeded: provisioning creates it, seals it and
    # pins its owner, exactly as it must on a real host.  Only its parent exists.
    completion = st.provision_receipt_store(native=native, parent_path=STORE_PARENT,
                                            file_name=STORE_NAME,
                                            witness_parent_path=WITNESS_PARENT,
                                            witness_file_name=WITNESS_NAME,
                                            daemon_service_sid=SERVICE_SID,
                                            actor_user_sid=ACTOR_SID)
    native.token = DAEMON_TOKEN  # from here on the seam acts as the SID3 daemon
    return native, completion


class BirthRecordingNativeIO(FakeNativeIO):
    """FakeNativeIO that records the birth descriptor of every file create.

    provision_receipt_store must hand create_child the exact protected
    creation descriptor on BOTH file creates; this subclass makes that call
    argument observable to the assertions.
    """

    def __init__(self, token):
        super().__init__(token)
        self.creation_sddls = []

    def create_child(self, parent_path, name, *, creation_sddl):
        self.creation_sddls.append(creation_sddl)
        return super().create_child(parent_path, name, creation_sddl=creation_sddl)


def store_plan(completion, env_plan_sha, env_intent_sha):
    return st.ReceiptStorePlan.from_provisioning(completion,
                                                 primary_plan_sha256=env_plan_sha,
                                                 intent_sha256=env_intent_sha)


def daemon_ledger(native, completion, authority, plan, *, identity_row=None):
    return st.CompanionReceiptLedger(native=native,
                                     identity_api=FakeIdentity(identity_row or daemon_row()),
                                     authority=authority, plan=plan)


def receipt_of(env, phase):
    if phase == "APPLY":
        if env["installer"]._apply_receipt is None:
            env["installer"].apply()
        return env["installer"]._apply_receipt
    if env["installer"]._restore_receipt is None:
        env["installer"].restore()
    return env["installer"]._restore_receipt


def make_transfer(env, receipt, phase, *, source=None):
    return {"request_id": "req-0001", "phase": phase,
            "intent_sha256": env["intent"].sha256,
            "primary_plan_sha256": env["bootstrap_plan"].sha256,
            "receipt_sha256": receipt.receipt_sha256,
            "source_apply_receipt_sha256": source,
            "document": receipt.document(), "signature": receipt.signature.hex(),
            "request_sha256": "ab" * 32, "token": "cd" * 32}


# The authority pins the exact original Bootstrap process instance, so the
# record fixture must name the same PID/birth the channel measured; a
# hand-written birth would fail the authority re-bind for every record test.
PEER = {"pid": CLIENT_PID, "birth_hex": format(OWNER_BIRTH, "016x"), "image": INSTALLER_IMAGE,
        "token_user": ACTOR_SID.casefold()}
SELF_MEASURED = {"pid": DAEMON_PID, "birth_hex": "fedcba9876543210", "image": DAEMON_IMAGE}


def make_record(authority, transfer):
    return st.build_transfer_record_body(authority=authority, transfer=transfer, peer=PEER,
                                         daemon_self=SELF_MEASURED, session_key="k" * 32)


@contextlib.contextmanager
def durable_env():
    """Real owner receipts + provisioned pinned store + daemon-side ledger."""
    with receipt_session() as env:
        native, completion = provisioned_store()
        authority = authority_for(env, env["signing"].public_key.hex())
        plan = store_plan(completion, env["plan"].sha256, env["intent"].sha256)
        ledger = daemon_ledger(native, completion, authority, plan)
        # "plan" is the store plan the ledgers take; the host-bootstrap plan that
        # the transfer body names stays reachable under its own key.
        env.update({"native": native, "completion": completion, "authority": authority,
                    "plan": plan, "bootstrap_plan": env["plan"], "ledger": ledger})
        yield env


def commit_apply(env):
    transfer = make_transfer(env, receipt_of(env, "APPLY"), "APPLY")
    env["ledger"].commit(transfer, make_record(env["authority"], transfer))
    return transfer


class DurableSink(ch.BootstrapReceiptSink):
    """The integration contract: durable check before ACK, durable commit once.

    The in-memory _check_ledger/_record pair is replaced by ledger.check and
    ledger.commit; RESULT frames keep the exact channel shape.
    """

    def __init__(self, *, ledger, **kwargs):
        super().__init__(**kwargs)
        self.ledger = ledger

    def _check_ledger(self, transfer):
        self.ledger.check(transfer)

    def _record(self, transfer, peer, key):
        body = st.build_transfer_record_body(authority=self.authority, transfer=transfer,
                                             peer=peer, daemon_self=self._self_measured,
                                             session_key=key)
        return self.ledger.commit(transfer, body)


def run_channel_session(env, receipt, sink):
    """Drive one real client session end to end; results/faults land in a holder."""
    pipe = FakePipe()
    holder = {}

    def serve():
        try:
            holder["result"] = sink.serve_session(pipe.server)
        except BaseException as exc:  # noqa: BLE001 - surfaced to the assertions
            holder["error"] = exc

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    client = env.client(receipt, pipe)
    try:
        client.open()
        client.transfer()
    except BaseException as exc:  # noqa: BLE001 - surfaced to the assertions
        holder["client_error"] = exc
    thread.join(timeout=10)
    return holder


def owner_process_restart(receipt):
    """Model a FRESH owner process holding the same original receipt.

    CompanionReceipt is mint-only and bound to the minting installer, and the
    channel client refuses any other object outright - so a stand-in receipt
    can never drive a real session, and that is a deliberate fence, not an
    accident.  The only fence that is genuinely per-owner-process is the
    one-shot reservation, whose own docstring says it is not a durable
    receiver-side anti-replay ledger.  Clearing exactly that flag models a new
    owner process that re-loaded the original; everything the session carries
    (document, digest, signature, minting installer identity) is unchanged.

    Production has no reload path for a minted receipt yet - durable original
    Bootstrap state does not carry one - so this stays a fixture for the
    receiver-side durable-ledger claim and nothing more.  It never touches the
    receipt body, signature or installer binding.
    """
    receipt._transfer_claimed = False
    return receipt


# ---------------------------------------------------------------------------
# Contracts
# ---------------------------------------------------------------------------


def test_provision_completion_pins_the_exact_object_and_sealed_acl():
    native, completion = provisioned_store()
    assert completion["store_path"] == STORE_PATH
    assert completion["expected_owner_sid"] == ACTOR_SID.casefold()
    plan = st.ReceiptStorePlan.from_provisioning(completion, primary_plan_sha256="ab" * 32)
    assert plan.expected_file_id == completion["expected_file_id"]
    assert plan.expected_parent_file_id == completion["expected_parent_file_id"]
    # The witness is provisioned in the same pass and is pinned the same way,
    # with LocalSystem - not the store's full-control actor - as its owner.
    assert completion["witness_path"] == WITNESS_PATH
    assert completion["witness_owner_sid"] == st.LOCAL_SYSTEM_SID
    assert plan.witness_path == WITNESS_PATH
    assert plan.expected_witness_file_id == completion["expected_witness_file_id"]
    assert plan.expected_witness_parent_file_id == completion["expected_witness_parent_file_id"]
    witness_obj = native.objects[ntpath.normcase(WITNESS_PATH)]
    witness_parent_obj = native.objects[ntpath.normcase(WITNESS_PARENT)]
    assert witness_obj.owner == st.LOCAL_SYSTEM_SID.casefold()
    assert witness_parent_obj.owner == st.LOCAL_SYSTEM_SID.casefold()
    assert st._normalized_ace_rows(witness_obj.aces) == st.expected_ace_rows(
        st.witness_file_sddl(daemon_service_sid=SERVICE_SID, actor_user_sid=ACTOR_SID))
    assert st._normalized_ace_rows(witness_parent_obj.aces) == st.expected_ace_rows(
        st.witness_parent_sddl(daemon_service_sid=SERVICE_SID, actor_user_sid=ACTOR_SID))
    # A plan cannot smuggle a wider DACL: it must equal the sealed builder text.
    widened = dict(completion)
    widened["file_sddl"] = st.store_file_sddl(daemon_service_sid=SERVICE_SID,
                                              actor_user_sid=ACTOR_SID).replace(
        format(st.DAEMON_FILE_ACCESS, "x"), format(st.FILE_ALL_ACCESS, "x"))
    raises_store(lambda: st.ReceiptStorePlan.from_provisioning(widened,
                                                               primary_plan_sha256="ab" * 32),
                 "RECEIPT_LEDGER_PLAN_INVALID")
    # The same rule guards the witness: a plan naming a witness DACL other than
    # the builder text is refused before any object is opened.
    widened_witness = dict(completion)
    widened_witness["witness_file_sddl"] = st.witness_file_sddl(
        daemon_service_sid=SERVICE_SID, actor_user_sid=ACTOR_SID).replace(
        format(st.WITNESS_ACTOR_ACCESS, "x"), format(st.FILE_ALL_ACCESS, "x"))
    raises_store(lambda: st.ReceiptStorePlan.from_provisioning(widened_witness,
                                                               primary_plan_sha256="ab" * 32),
                 "RECEIPT_LEDGER_PLAN_INVALID")
    # Re-provisioning refuses: CREATE_NEW never adopts or replaces an object.
    native.token = ACTOR_TOKEN
    raises_store(lambda: st.provision_receipt_store(native=native, parent_path=STORE_PARENT,
                                                    file_name=STORE_NAME,
                                                    witness_parent_path=WITNESS_PARENT,
                                                    witness_file_name=WITNESS_NAME,
                                                    daemon_service_sid=SERVICE_SID,
                                                    actor_user_sid=ACTOR_SID),
                 "RECEIPT_LEDGER_NATIVE_IO")


def test_witness_namespace_is_a_separate_witness_not_a_counter():
    """Provisioning refuses a witness that shares the store's writable domain."""
    for nested_parent in (STORE_PARENT, ntpath.join(STORE_PARENT, "inner")):
        native = FakeNativeIO(ACTOR_TOKEN)
        native.seed_directory(PREFIX,
                              st.store_parent_sddl(daemon_service_sid=SERVICE_SID,
                                                   actor_user_sid=ACTOR_SID),
                              ACTOR_SID.casefold())
        native.seed_directory(STORE_PARENT,
                              st.store_parent_sddl(daemon_service_sid=SERVICE_SID,
                                                   actor_user_sid=ACTOR_SID),
                              ACTOR_SID.casefold())
        raises_store(lambda nested_parent=nested_parent: st.provision_receipt_store(
            native=native, parent_path=STORE_PARENT, file_name=STORE_NAME,
            witness_parent_path=nested_parent, witness_file_name=WITNESS_NAME,
            daemon_service_sid=SERVICE_SID, actor_user_sid=ACTOR_SID),
            "RECEIPT_LEDGER_PROVISION_INVALID")
    # A partial witness never completes: the second pass cannot adopt the
    # directory the first pass already left behind.
    native, _ = provisioned_store()
    native.token = ACTOR_TOKEN
    native.seed_directory(PREFIX + r"\receipt-store-2",
                          st.store_parent_sddl(daemon_service_sid=SERVICE_SID,
                                               actor_user_sid=ACTOR_SID),
                          ACTOR_SID.casefold())
    raises_store(lambda: st.provision_receipt_store(
        native=native, parent_path=PREFIX + r"\receipt-store-2", file_name=STORE_NAME,
        witness_parent_path=WITNESS_PARENT, witness_file_name=WITNESS_NAME,
        daemon_service_sid=SERVICE_SID, actor_user_sid=ACTOR_SID),
        "RECEIPT_LEDGER_NATIVE_IO")


def test_provision_bakes_the_protected_birth_descriptor_into_every_file_create():
    """Both file creates carry the exact protected birth SDDL, never a NULL."""
    expected = st.initial_creation_sddl(actor_user_sid=ACTOR_SID)
    native = BirthRecordingNativeIO(ACTOR_TOKEN)
    native.seed_directory(PREFIX,
                          st.store_parent_sddl(daemon_service_sid=SERVICE_SID,
                                               actor_user_sid=ACTOR_SID),
                          ACTOR_SID.casefold())
    native.seed_directory(STORE_PARENT,
                          st.store_parent_sddl(daemon_service_sid=SERVICE_SID,
                                               actor_user_sid=ACTOR_SID),
                          ACTOR_SID.casefold())
    st.provision_receipt_store(native=native, parent_path=STORE_PARENT, file_name=STORE_NAME,
                               witness_parent_path=WITNESS_PARENT, witness_file_name=WITNESS_NAME,
                               daemon_service_sid=SERVICE_SID, actor_user_sid=ACTOR_SID)
    # The store file is created first, then the witness file; the witness
    # directory arrives through create_child_directory, which carries the
    # same descriptor natively through OBJECT_ATTRIBUTES.
    assert native.creation_sddls == [expected, expected]


def test_provision_parent_pin_refuses_delete_while_creating_the_store():
    class DeleteRaceNative(BirthRecordingNativeIO):
        def create_child(self, parent_path, name, *, creation_sddl):
            if ntpath.normcase(parent_path) == ntpath.normcase(STORE_PARENT):
                try:
                    competing = self._open(parent_path, st.DELETE, 7, ACTOR_TOKEN)
                except PermissionError:
                    self.delete_was_blocked = True
                else:
                    self.delete_was_blocked = False
                    self.close(competing)
            return super().create_child(parent_path, name, creation_sddl=creation_sddl)

    native = DeleteRaceNative(ACTOR_TOKEN)
    sealed = st.store_parent_sddl(daemon_service_sid=SERVICE_SID, actor_user_sid=ACTOR_SID)
    native.seed_directory(PREFIX, sealed, ACTOR_SID.casefold())
    native.seed_directory(STORE_PARENT, sealed, ACTOR_SID.casefold())
    st.provision_receipt_store(native=native, parent_path=STORE_PARENT, file_name=STORE_NAME,
                               witness_parent_path=WITNESS_PARENT, witness_file_name=WITNESS_NAME,
                               daemon_service_sid=SERVICE_SID, actor_user_sid=ACTOR_SID)
    assert native.delete_was_blocked is True


def test_birth_descriptor_names_only_system_and_the_original_actor():
    """Before any SetSecurityInfo, the newborn object is already sealed-narrow."""
    native = FakeNativeIO(ACTOR_TOKEN)
    native.seed_directory(STORE_PARENT,
                          st.store_parent_sddl(daemon_service_sid=SERVICE_SID,
                                               actor_user_sid=ACTOR_SID),
                          ACTOR_SID.casefold())
    birth = st.initial_creation_sddl(actor_user_sid=ACTOR_SID)
    handle = native.create_child(STORE_PARENT, "birth-probe", creation_sddl=birth)
    path = ntpath.join(STORE_PARENT, "birth-probe")
    obj = native.objects[ntpath.normcase(path)]
    # This is the create -> seal window the NULL lpSecurityAttributes version
    # left open to whatever the parent's DEFAULT DACL named.
    assert st._normalized_ace_rows(obj.aces) == st.creation_ace_rows(birth)
    stranger = {"user": ADMINISTRATORS, "groups": [ADMINISTRATORS], "restricted": []}
    # An attribute-class open never enters the MS-FSA sharing check, so the
    # create's share 0 could not refuse this WRITE_DAC probe: the birth DACL
    # is what refuses it.
    raises_denied(lambda: native.probe_open(path, st.WRITE_DAC | st.READ_CONTROL | st.SYNCHRONIZE,
                                            stranger))
    system_token = {"user": LOCAL_SYSTEM, "groups": [LOCAL_SYSTEM], "restricted": []}
    system_handle = native.probe_open(path, st.WRITE_DAC | st.WRITE_OWNER | st.READ_CONTROL
                                      | st.SYNCHRONIZE, system_token)
    native.close(system_handle)
    native.close(handle)


def test_creation_descriptor_must_be_the_strict_two_ace_protected_form():
    native = FakeNativeIO(ACTOR_TOKEN)
    native.seed_directory(STORE_PARENT,
                          st.store_parent_sddl(daemon_service_sid=SERVICE_SID,
                                               actor_user_sid=ACTOR_SID),
                          ACTOR_SID.casefold())
    # A three-ACE sealed grant is a FINAL descriptor (it pre-decides the
    # daemon's later rights and, for the witness, removes the actor's
    # WRITE_OWNER before set_owner can run); an unprotected D( inherits
    # parent defaults.  Both are refused at the create gate, mirroring
    # st.creation_ace_rows in the production seam.
    raises_store(lambda: native.create_child(
        STORE_PARENT, "birth-refused",
        creation_sddl=st.witness_file_sddl(daemon_service_sid=SERVICE_SID,
                                           actor_user_sid=ACTOR_SID)),
        "RECEIPT_LEDGER_PLAN_INVALID")
    raises_store(lambda: native.create_child(
        STORE_PARENT, "birth-refused",
        creation_sddl="D(A;;1f01ff;;;SY)(A;;1f01ff;;;" + ACTOR_SID + ")"),
        "RECEIPT_LEDGER_PLAN_INVALID")
    assert ntpath.normcase(ntpath.join(STORE_PARENT, "birth-refused")) not in native.objects


def test_provision_close_failure_retains_every_raw_handle_as_unknown():
    """A failed CloseHandle records the still-open handle; never retried."""
    native = FakeNativeIO(ACTOR_TOKEN)
    native.seed_directory(PREFIX,
                          st.store_parent_sddl(daemon_service_sid=SERVICE_SID,
                                               actor_user_sid=ACTOR_SID),
                          ACTOR_SID.casefold())
    native.seed_directory(STORE_PARENT,
                          st.store_parent_sddl(daemon_service_sid=SERVICE_SID,
                                               actor_user_sid=ACTOR_SID),
                          ACTOR_SID.casefold())
    native.fail_close = True
    refusal = raises_store(lambda: st.provision_receipt_store(
        native=native, parent_path=STORE_PARENT, file_name=STORE_NAME,
        witness_parent_path=WITNESS_PARENT, witness_file_name=WITNESS_NAME,
        daemon_service_sid=SERVICE_SID, actor_user_sid=ACTOR_SID),
        "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN")
    assert refusal.__cause__ is not None, "the close failure itself stays visible"
    whats = [row.get("what") for row in native.unproven_native_allocations]
    for expected_what in ("unconfirmed store file close",
                          "unconfirmed witness file close",
                          "unconfirmed witness parent directory close",
                          "unconfirmed receipt-store parent directory close"):
        assert expected_what in whats
    # One record per unproven close, one distinct raw handle each: every
    # still-open handle survives for reconciliation.
    handles = [row["handle"] for row in native.unproven_native_allocations]
    assert len(handles) == 4 and len(set(handles)) == 4


def test_close_failure_never_masks_the_provisioning_decision():
    """The body's refusal is the decision; the failed close is only recorded."""
    native = FakeNativeIO(ACTOR_TOKEN)
    native.seed_directory(PREFIX,
                          st.store_parent_sddl(daemon_service_sid=SERVICE_SID,
                                               actor_user_sid=ACTOR_SID),
                          ACTOR_SID.casefold())
    # The parent carries the witness seal instead of the store seal: the
    # exact-parent check refuses before any create, and that refusal must
    # surface even though the retained parent close also fails.
    native.seed_directory(STORE_PARENT,
                          st.witness_parent_sddl(daemon_service_sid=SERVICE_SID,
                                                 actor_user_sid=ACTOR_SID),
                          ACTOR_SID.casefold())
    native.fail_close = True
    raises_store(lambda: st.provision_receipt_store(
        native=native, parent_path=STORE_PARENT, file_name=STORE_NAME,
        witness_parent_path=WITNESS_PARENT, witness_file_name=WITNESS_NAME,
        daemon_service_sid=SERVICE_SID, actor_user_sid=ACTOR_SID),
        "RECEIPT_LEDGER_PROVISION_PARENT_NOT_SEALED")
    assert [row.get("what") for row in native.unproven_native_allocations] == [
        "unconfirmed receipt-store parent directory close"]


def test_apply_restart_restore_pairing_across_ledger_instances():
    with durable_env() as env:
        transfer_apply = make_transfer(env, receipt_of(env, "APPLY"), "APPLY")
        record = env["ledger"].commit(transfer_apply, make_record(env["authority"], transfer_apply))
        assert record["receipt_sha256"] == transfer_apply["receipt_sha256"]
        env["ledger"].close()
        # Restart: a fresh ledger instance re-derives everything from the object.
        env["ledger"] = daemon_ledger(env["native"], env["completion"], env["authority"], env["plan"])
        state = env["ledger"].read_state()
        assert state["entry_count"] == 1
        assert state["accepted_apply_by_intent"] == {env["intent"].sha256:
                                                     transfer_apply["receipt_sha256"]}
        transfer_restore = make_transfer(env, receipt_of(env, "RESTORE"), "RESTORE",
                                         source=transfer_apply["receipt_sha256"])
        env["ledger"].commit(transfer_restore, make_record(env["authority"], transfer_restore))
        env["ledger"].close()
        env["ledger"] = daemon_ledger(env["native"], env["completion"], env["authority"], env["plan"])
        state = env["ledger"].read_state()
        assert state["entry_count"] == 2
        assert state["restored_intents"] == [env["intent"].sha256]
        env["ledger"].close()


def test_restore_without_apply_refused():
    with durable_env() as env:
        # The owner mints a genuine, correctly signed APPLY and never lets this
        # daemon record it.  The RESTORE therefore names a real APPLY that this
        # store has nothing durable about, which is exactly the case that must
        # never be bridged by inference.
        transfer_apply = make_transfer(env, receipt_of(env, "APPLY"), "APPLY")
        transfer_restore = make_transfer(env, receipt_of(env, "RESTORE"), "RESTORE",
                                         source=transfer_apply["receipt_sha256"])
        raises_store(lambda: env["ledger"].commit(transfer_restore,
                                                  make_record(env["authority"], transfer_restore)),
                     "RECEIPT_LEDGER_RESTORE_WITHOUT_APPLY")
        # And the un-recorded APPLY is still free to be committed afterwards;
        # refusing the RESTORE fabricated no state either way.
        assert env["ledger"].read_state()["entry_count"] == 0
        env["ledger"].close()


def test_replay_survives_restart():
    with durable_env() as env:
        transfer_apply = make_transfer(env, receipt_of(env, "APPLY"), "APPLY")
        env["ledger"].commit(transfer_apply, make_record(env["authority"], transfer_apply))
        raises_store(lambda: env["ledger"].commit(transfer_apply,
                                                  make_record(env["authority"], transfer_apply)),
                     "RECEIPT_LEDGER_RECEIPT_REPLAY")
        raises_store(lambda: env["ledger"].check(transfer_apply),
                     "RECEIPT_LEDGER_RECEIPT_REPLAY")
        env["ledger"].close()
        env["ledger"] = daemon_ledger(env["native"], env["completion"], env["authority"], env["plan"])
        raises_store(lambda: env["ledger"].commit(transfer_apply,
                                                  make_record(env["authority"], transfer_apply)),
                     "RECEIPT_LEDGER_RECEIPT_REPLAY")
        transfer_restore = make_transfer(env, receipt_of(env, "RESTORE"), "RESTORE",
                                         source=transfer_apply["receipt_sha256"])
        env["ledger"].commit(transfer_restore, make_record(env["authority"], transfer_restore))
        raises_store(lambda: env["ledger"].commit(transfer_restore,
                                                  make_record(env["authority"], transfer_restore)),
                     "RECEIPT_LEDGER_RECEIPT_REPLAY")
        env["ledger"].close()


def test_durable_pairing_table_refuses_a_second_receipt_for_one_intent():
    """The intent-level guards are decided from this store's own durable state.

    A second genuinely minted APPLY or RESTORE for one intent cannot be
    produced inside one install session: the owner journal and the receipt
    minters refuse it themselves, so no honest fixture can present it.  The
    ledger must not depend on that mint-side state machine for its single-use
    guarantee, so the pairing decision is exercised directly on the ledger's
    real view of the committed chain.  Nothing here forges a receipt or a
    signature: only the already-decided envelope fields and the chain view are
    handed to the decision function.
    """
    with durable_env() as env:
        transfer_apply = make_transfer(env, receipt_of(env, "APPLY"), "APPLY")
        env["ledger"].commit(transfer_apply, make_record(env["authority"], transfer_apply))
        ledger = env["ledger"]
        base = {"receipt_sha256": "ee" * 32, "intent_sha256": env["intent"].sha256,
                "source_apply_receipt_sha256": transfer_apply["receipt_sha256"]}
        after_apply = ledger._policy_view(ledger._entries)
        raises_store(lambda: ledger._pairing_decision(dict(base, phase="APPLY"), after_apply),
                     "RECEIPT_LEDGER_INTENT_APPLY_REPLAY")
        # A RESTORE that chains to an APPLY this store never accepted is refused
        # even though the intent itself has no RESTORE yet, so a pair can never
        # be recombined across records.
        raises_store(lambda: ledger._pairing_decision(
            dict(base, phase="RESTORE", source_apply_receipt_sha256="0f" * 32), after_apply),
            "RECEIPT_LEDGER_RESTORE_WITHOUT_APPLY")
        transfer_restore = make_transfer(env, receipt_of(env, "RESTORE"), "RESTORE",
                                         source=transfer_apply["receipt_sha256"])
        env["ledger"].commit(transfer_restore, make_record(env["authority"], transfer_restore))
        after_restore = ledger._policy_view(ledger._entries)
        raises_store(lambda: ledger._pairing_decision(dict(base, phase="RESTORE"), after_restore),
                     "RECEIPT_LEDGER_RESTORE_REPLAY")
        assert ledger.read_state()["entry_count"] == 2
        ledger.close()


def test_tampered_document_and_foreign_signature_refused():
    with durable_env() as env:
        receipt = receipt_of(env, "APPLY")
        transfer = make_transfer(env, receipt, "APPLY")
        tampered = dict(transfer["document"])
        tampered["created_resource_sha256"] = "00" * 32
        transfer["document"] = tampered
        raises_store(lambda: env["ledger"].commit(transfer, make_record(env["authority"], transfer)),
                     "RECEIPT_LEDGER_RECEIPT_DOCUMENT_INVALID")
        transfer = make_transfer(env, receipt, "APPLY")
        other = rcpts.mint_receipt_signing_authority()
        message = ch.transfer_sign_message(receipt_sha256=transfer["receipt_sha256"],
                                           intent_sha256=transfer["intent_sha256"],
                                           primary_plan_sha256=transfer["primary_plan_sha256"])
        transfer["signature"] = other.sign(message).hex()
        raises_store(lambda: env["ledger"].commit(transfer, make_record(env["authority"], transfer)),
                     "RECEIPT_LEDGER_SIGNATURE_INVALID")
        # Nothing landed: the ledger is still usable and empty.
        assert env["ledger"].read_state()["entry_count"] == 0
        env["ledger"].close()


def test_record_must_match_the_authority_and_transfer():
    with durable_env() as env:
        transfer = make_transfer(env, receipt_of(env, "APPLY"), "APPLY")
        forged = make_record(env["authority"], transfer)
        forged["owner_token_user_sid"] = SERVICE_SID  # daemon-minted APPLY is never authority
        raises_store(lambda: env["ledger"].commit(transfer, forged),
                     "RECEIPT_LEDGER_RECORD_INVALID")
        forged = make_record(env["authority"], transfer)
        forged["session_binding_sha256"] = "00" * 32
        raises_store(lambda: env["ledger"].commit(transfer, forged),
                     "RECEIPT_LEDGER_RECORD_INVALID")
        env["ledger"].close()


def test_swapped_same_name_object_refused_after_restart():
    with durable_env() as env:
        commit_apply(env)
        env["ledger"].close()
        env["native"].swap_object_at(STORE_PATH)
        raises_store(lambda: daemon_ledger(env["native"], env["completion"], env["authority"],
                                           env["plan"]),
                     "RECEIPT_LEDGER_OBJECT_DRIFT")


def test_retained_handle_defeats_mid_session_path_swap():
    with durable_env() as env:
        transfer = commit_apply(env)
        original_obj = env["native"]._object_at(STORE_PATH)
        after_apply = bytes(original_obj.data)
        env["native"].swap_object_at(STORE_PATH)
        # The session's I/O runs through the retained HANDLE of the pinned
        # object: the namespace swap is inert while the ledger is open.
        transfer_restore = make_transfer(env, receipt_of(env, "RESTORE"), "RESTORE",
                                         source=transfer["receipt_sha256"])
        env["ledger"].commit(transfer_restore, make_record(env["authority"], transfer_restore))
        replacement = env["native"]._object_at(STORE_PATH)
        assert replacement.data == b""
        assert len(original_obj.data) > len(after_apply)
        env["ledger"].close()
        # A restarted daemon refuses to adopt the replacement at the pinned name.
        raises_store(lambda: daemon_ledger(env["native"], env["completion"], env["authority"],
                                           env["plan"]),
                     "RECEIPT_LEDGER_OBJECT_DRIFT")


def test_renamed_object_never_adopted():
    with durable_env() as env:
        commit_apply(env)
        env["ledger"].close()
        env["native"].move_object(STORE_PATH, STORE_PARENT + r"\renamed.ledger")
        raises_store(lambda: daemon_ledger(env["native"], env["completion"], env["authority"],
                                           env["plan"]),
                     "RECEIPT_LEDGER_IO_UNKNOWN")



def test_torn_tail_truncation_is_recovery_required_and_never_repaired():
    with durable_env() as env:
        commit_apply(env)
        env["ledger"].close()
        original_bytes = env["native"]._object_at(STORE_PATH).data
        env["native"].bypass_truncate(STORE_PATH, len(original_bytes) - 5)
        raises_store(lambda: daemon_ledger(env["native"], env["completion"], env["authority"],
                                           env["plan"]),
                     "RECEIPT_LEDGER_CHAIN_UNKNOWN")
        # Refusal repairs nothing: the damaged tail stays exactly as found.
        assert env["native"]._object_at(STORE_PATH).data == original_bytes[:-5]


def test_trailing_garbage_tamper_is_recovery_required():
    with durable_env() as env:
        commit_apply(env)
        env["ledger"].close()
        env["native"].bypass_append(STORE_PATH, b"tamper")
        raises_store(lambda: daemon_ledger(env["native"], env["completion"], env["authority"],
                                           env["plan"]),
                     "RECEIPT_LEDGER_CHAIN_UNKNOWN")


def test_within_session_truncation_refused_and_fenced():
    with durable_env() as env:
        commit_apply(env)
        env["native"].bypass_truncate(STORE_PATH, 0)
        transfer_restore = make_transfer(env, receipt_of(env, "RESTORE"), "RESTORE", source=None)
        raises_store(lambda: env["ledger"].commit(transfer_restore,
                                                  make_record(env["authority"], transfer_restore)),
                     "RECEIPT_LEDGER_OBJECT_DRIFT")
        assert env["ledger"].fence == "RECEIPT_LEDGER_OBJECT_DRIFT"
        raises_store(lambda: env["ledger"].read_state(), "RECEIPT_LEDGER_OBJECT_DRIFT")


def test_restart_rejects_valid_prefix_truncation_and_apply_replay():
    """A retained identity and valid hash prefix must not erase consumed receipts.

    The provisioned actor can write while the daemon's handles are closed.
    Truncation here represents an accident or modification by that authorized
    actor, not an assertion that a restricted daemon can open the file for write.
    """
    with durable_env() as env:
        transfer = commit_apply(env)
        env["ledger"].close()
        native = env["native"]
        writer = native.probe_open(STORE_PATH, st.FILE_WRITE_DATA, ACTOR_TOKEN)
        native.close(writer)
        native.bypass_truncate(STORE_PATH, 0)
        reopened = None
        try:
            try:
                reopened = daemon_ledger(native, env["completion"], env["authority"],
                                         env["plan"])
                reopened.commit(transfer, make_record(env["authority"], transfer))
            except st.ReceiptStoreError as exc:
                assert exc.safe_retry is False
            else:
                raise AssertionError("valid-prefix rollback permitted a consumed APPLY replay")
        finally:
            if reopened is not None:
                reopened.close()


def test_widened_dacl_refused_mid_session_and_on_restart():
    with durable_env() as env:
        commit_apply(env)
        env["native"].widen_dacl(STORE_PATH, SERVICE_SID, st.FILE_ALL_ACCESS)
        transfer = make_transfer(env, receipt_of(env, "RESTORE"), "RESTORE", source=None)
        raises_store(lambda: env["ledger"].commit(transfer, make_record(env["authority"], transfer)),
                     "RECEIPT_LEDGER_SECURITY_DESCRIPTOR_MISMATCH")
        assert env["ledger"].fence == "RECEIPT_LEDGER_SECURITY_DESCRIPTOR_MISMATCH"
        env["ledger"].close()
        raises_store(lambda: daemon_ledger(env["native"], env["completion"], env["authority"],
                                           env["plan"]),
                     "RECEIPT_LEDGER_SECURITY_DESCRIPTOR_MISMATCH")


def test_daemon_cannot_rewrite_truncate_delete_or_enter_the_namespace():
    with durable_env() as env:
        commit_apply(env)
        # OS-level: the restricted daemon token cannot even open for write,
        # delete, or namespace changes, despite the LocalSystem ACE covering
        # the normal half of the access check.
        raises_denied(lambda: env["native"].probe_open(
            STORE_PATH, st.DAEMON_FILE_ACCESS | st.FILE_WRITE_DATA, DAEMON_TOKEN))
        raises_denied(lambda: env["native"].probe_open(STORE_PATH, st.DELETE, DAEMON_TOKEN))
        raises_denied(lambda: env["native"].probe_open(STORE_PARENT, st.FILE_ADD_FILE,
                                                       DAEMON_TOKEN))
        raises_denied(lambda: env["native"].probe_open(STORE_PARENT, st.FILE_DELETE_CHILD,
                                                       DAEMON_TOKEN))
        # Even the full-control actor cannot reach the object with a
        # delete-open while the daemon's share-READ-only HANDLE is held.
        raises_denied(lambda: env["native"].probe_open(STORE_PATH, st.DELETE, ACTOR_TOKEN))
        env["ledger"].close()


def test_ledger_pins_are_share_counted_and_refuse_every_destructive_open():
    """MS-FSA 2.1.5.1.2.2 only protects a HANDLE that is share-counted.

    The sharing check runs only when the new open requests FILE_READ_DATA,
    FILE_EXECUTE, FILE_WRITE_DATA, FILE_APPEND_DATA or DELETE, and an existing
    open is consulted only when it was GRANTED one of those bits.  So the first
    assertion is about the pins themselves: each retained HANDLE must carry a
    share-counted grant, or the denied share classes would be decoration.  Then
    the denied classes are exercised against the principal that legitimately
    owns the object.
    """
    with durable_env() as env:
        commit_apply(env)
        native = env["native"]
        store_obj = native._object_at(STORE_PATH)
        parent_obj = native._object_at(STORE_PARENT)
        file_pins = [row for row in native.opens.values() if row["object"] is store_obj]
        parent_pins = [row for row in native.opens.values() if row["object"] is parent_obj]
        assert file_pins and parent_pins
        for row in file_pins + parent_pins:
            assert row["access"] & st.SHARE_COUNTED_ACCESS, hex(row["access"])
            assert not row["share"] & (st.FILE_SHARE_WRITE | st.FILE_SHARE_DELETE), hex(row["share"])
        # DELETE is the grant FileDispositionInformation and FileRenameInformation
        # both require, so the pinned object can be neither deleted nor renamed.
        raises_denied(lambda: native.try_delete(STORE_PATH, ACTOR_TOKEN))
        raises_denied(lambda: native.try_rename(STORE_PATH, ntpath.join(PREFIX, "moved.ledger"),
                                                ACTOR_TOKEN))
        raises_denied(lambda: native.probe_open(STORE_PATH, st.FILE_WRITE_DATA, ACTOR_TOKEN))
        raises_denied(lambda: native.try_rename(STORE_PARENT, ntpath.join(PREFIX, "store-moved"),
                                                ACTOR_TOKEN))
        raises_denied(lambda: native.try_delete(STORE_PARENT, ACTOR_TOKEN))
        # The sealed parent DACL keeps the daemon out of the namespace, but a
        # create is only ever gated by that DACL (MS-FSA 2.1.5.1.1), not by the
        # parent pin's share mode, so the full-control actor CAN add a sibling
        # name.  That is recorded here rather than hidden: a sibling cannot
        # displace the pinned object, because the pinned object cannot be
        # removed and the ledger resolves the pinned name only at bind time.
        raises_denied(lambda: native.try_create_in_parent(STORE_PARENT, "sibling", DAEMON_TOKEN))
        native.try_create_in_parent(STORE_PARENT, "sibling", ACTOR_TOKEN)
        assert native._object_at(STORE_PATH) is store_obj
        assert native._object_at(STORE_PARENT) is parent_obj
        assert store_obj.data
        # Reading through the retained pin still returns the pinned chain.
        assert env["ledger"].read_state()["entry_count"] == 1
        env["ledger"].close()


def test_attribute_only_handle_is_invisible_to_the_sharing_model():
    """Counterexample that keeps the pin claim honest.

    With the pins released, an attributes-only HANDLE that shares nothing does
    NOT hold the object open: MS-FSA skips the sharing check entirely for an
    open that requests no share-counted access, so the rename still lands.  Any
    design that tried to pin the store with attributes or READ_CONTROL alone
    would look protected in a weaker fixture and fail natively.
    """
    with durable_env() as env:
        commit_apply(env)
        env["ledger"].close()
        native = env["native"]
        handle = native.probe_open(STORE_PATH, st.FILE_READ_ATTRIBUTES, ACTOR_TOKEN)
        native.try_rename(STORE_PATH, ntpath.join(PREFIX, "moved.ledger"), ACTOR_TOKEN)
        native.close(handle)
        assert ntpath.normcase(STORE_PATH) not in native.objects
        raises_store(lambda: daemon_ledger(native, env["completion"], env["authority"], env["plan"]),
                     "RECEIPT_LEDGER_IO_UNKNOWN")


def test_retained_writer_or_delete_handle_aborts_ledger_binding():
    """The sharing check is bidirectional, and the ledger fails closed on it.

    A foreign HANDLE already holding WRITE (or DELETE) forces any later open to
    share that class; the ledger refuses instead of taking the share-write
    grant that would let two writers coexist, and reports the bind as UNKNOWN
    with safe_retry=false rather than adopting a half-locked object.
    """
    with receipt_session() as env:
        native, completion = provisioned_store()
        authority = authority_for(env, env["signing"].public_key.hex())
        plan = store_plan(completion, env["plan"].sha256, env["intent"].sha256)
        writer = native.probe_open(STORE_PATH, st.FILE_WRITE_DATA, ACTOR_TOKEN)
        raises_store(lambda: daemon_ledger(native, completion, authority, plan),
                     "RECEIPT_LEDGER_IO_UNKNOWN")
        native.close(writer)
        deleter = native.probe_open(STORE_PATH, st.DELETE | st.SYNCHRONIZE, ACTOR_TOKEN)
        raises_store(lambda: daemon_ledger(native, completion, authority, plan),
                     "RECEIPT_LEDGER_IO_UNKNOWN")
        native.close(deleter)
        ledger = daemon_ledger(native, completion, authority, plan)
        assert ledger.read_state()["entries"] == []
        ledger.close()


def test_unexpected_os_grant_on_a_pin_refuses_the_ledger():
    """The ledger reasons about the grant it HOLDS, not the mask it asked for.

    MS-FSA 2.1.5.12.1 exposes an open's GrantedAccess, and MS-FSA 2.1.5.1
    phase 4 grants DELETE plus write access to a backup-intent open whenever
    the token carries SeRestorePrivilege, outside the DACL.  Asking for a
    narrow mask therefore proves nothing on its own, so the store reads the
    grant back for both retained HANDLEs.  Here the OS is made to record an
    extra DELETE grant on the pins: the append/read statement and the denied
    share classes stop being facts about the HANDLE, and construction refuses.
    An unreadable grant is treated like an unknown write.
    """
    with receipt_session() as env:
        native, completion = provisioned_store()
        authority = authority_for(env, env["signing"].public_key.hex())
        plan = store_plan(completion, env["plan"].sha256, env["intent"].sha256)
        native.widen_grants = st.DELETE
        raises_store(lambda: daemon_ledger(native, completion, authority, plan),
                     "RECEIPT_LEDGER_GRANTED_ACCESS_MISMATCH")
        native.widen_grants = 0
        native.fail_granted = True
        raises_store(lambda: daemon_ledger(native, completion, authority, plan),
                     "RECEIPT_LEDGER_GRANTED_ACCESS_UNKNOWN")
        native.fail_granted = False
        # The refusals wrote nothing: the same pinned object still binds clean.
        ledger = daemon_ledger(native, completion, authority, plan)
        assert ledger.read_state()["entry_count"] == 0
        ledger.close()
def test_unknown_write_fences_and_torn_tail_survives_restart():
    with durable_env() as env:
        env["native"].fail_write = "raise"
        transfer = make_transfer(env, receipt_of(env, "APPLY"), "APPLY")
        raises_store(lambda: env["ledger"].commit(transfer, make_record(env["authority"], transfer)),
                     "RECEIPT_LEDGER_APPEND_UNKNOWN")
        assert env["ledger"].fence == "RECEIPT_LEDGER_APPEND_UNKNOWN"
        raises_store(lambda: env["ledger"].commit(transfer, make_record(env["authority"], transfer)),
                     "RECEIPT_LEDGER_APPEND_UNKNOWN")
        env["ledger"].close()
        # Partial-write variant: the torn tail forces RECOVERY_REQUIRED at the
        # next open, and recovery never repairs the tail.
        env["native"].fail_write = ("partial", 6)
        ledger2 = daemon_ledger(env["native"], env["completion"], env["authority"], env["plan"])
        transfer2 = make_transfer(env, receipt_of(env, "APPLY"), "APPLY")
        raises_store(lambda: ledger2.commit(transfer2, make_record(env["authority"], transfer2)),
                     "RECEIPT_LEDGER_APPEND_UNKNOWN")
        env["native"].fail_write = None
        ledger2.close()
        damaged = env["native"]._object_at(STORE_PATH).data
        raises_store(lambda: daemon_ledger(env["native"], env["completion"], env["authority"],
                                           env["plan"]),
                     "RECEIPT_LEDGER_CHAIN_UNKNOWN")
        assert env["native"]._object_at(STORE_PATH).data == damaged


def test_flush_failure_unknown_then_reconciled_not_retried():
    """An unconfirmed durable pair serves NOTHING - not this receipt, not another.

    A failed FlushFileBuffers leaves the store half of the pair unproven, so the
    restarted ledger must not resume normal service on the strength of a chain it
    cannot pair.  It stays UNKNOWN/RECOVERY_REQUIRED with safe_retry=false until
    the install lane reconciles out of band; a later commit must not be allowed to
    advance the witness and make the ambiguous history look confirmed.  (This is
    deliberately stricter than "read the object, see the entry, carry on": an
    ambiguous crash outcome is never laundered into availability.)
    """
    with durable_env() as env:
        transfer = make_transfer(env, receipt_of(env, "APPLY"), "APPLY")
        env["native"].fail_flush = True
        raises_store(lambda: env["ledger"].commit(transfer, make_record(env["authority"], transfer)),
                     "RECEIPT_LEDGER_FLUSH_UNKNOWN")
        env["native"].fail_flush = False
        # The fenced instance cannot be talked into a different receipt either.
        restore = make_transfer(env, receipt_of(env, "RESTORE"), "RESTORE",
                                source=transfer["receipt_sha256"])
        raises_store(lambda: env["ledger"].commit(restore, make_record(env["authority"], restore)),
                     "RECEIPT_LEDGER_FLUSH_UNKNOWN")
        env["ledger"].close()
        # A restarted daemon re-reads both halves, finds the pair unconfirmed and
        # refuses to serve at all.  The evidence stays on the objects: the store
        # entry is still there and the witness was never advanced behind the fact.
        raises_store(lambda: daemon_ledger(env["native"], env["completion"], env["authority"],
                                           env["plan"]),
                     "RECEIPT_LEDGER_WITNESS_UNCONFIRMED_COMMIT")
        assert len(env["native"].objects[ntpath.normcase(STORE_PATH)].data) > 0
        assert len(env["native"].objects[ntpath.normcase(WITNESS_PATH)].data) == 0


def test_witness_append_unknown_fences_and_refuses_a_different_receipt():
    """Store half landed, witness half unknown: the pair is terminal for now."""
    with durable_env() as env:
        transfer = make_transfer(env, receipt_of(env, "APPLY"), "APPLY")
        env["native"].fail_append_on = WITNESS_PATH
        raises_store(lambda: env["ledger"].commit(transfer, make_record(env["authority"], transfer)),
                     "RECEIPT_LEDGER_WITNESS_APPEND_UNKNOWN")
        assert env["ledger"].fence == "RECEIPT_LEDGER_WITNESS_APPEND_UNKNOWN"
        restore = make_transfer(env, receipt_of(env, "RESTORE"), "RESTORE",
                                source=transfer["receipt_sha256"])
        raises_store(lambda: env["ledger"].commit(restore, make_record(env["authority"], restore)),
                     "RECEIPT_LEDGER_WITNESS_APPEND_UNKNOWN")
        env["ledger"].close()
        raises_store(lambda: daemon_ledger(env["native"], env["completion"], env["authority"],
                                           env["plan"]),
                     "RECEIPT_LEDGER_WITNESS_UNCONFIRMED_COMMIT")


def test_witness_flush_unknown_fences_and_refuses_restart():
    """A witness flush failure is a durability UNKNOWN: the instance fences, forever.

    Pairing compares CONTENT, and a failed FlushFileBuffers says nothing about
    content - it says the bytes may not survive a power loss.  So this state is
    not detectable as a pair mismatch, and the design does not pretend it is:
    the transfer outcome stays UNKNOWN with safe_retry=false, the instance is
    fenced so no later receipt can be pushed through it, and no automatic repair
    happens.  If the host never lost the buffered write, the pair agrees after a
    restart and the consumed receipt still replays REFUSED.
    """
    with durable_env() as env:
        transfer = make_transfer(env, receipt_of(env, "APPLY"), "APPLY")
        env["native"].fail_flush_on = WITNESS_PATH
        raises_store(lambda: env["ledger"].commit(transfer, make_record(env["authority"], transfer)),
                     "RECEIPT_LEDGER_WITNESS_FLUSH_UNKNOWN")
        assert env["ledger"].fence == "RECEIPT_LEDGER_WITNESS_FLUSH_UNKNOWN"
        restore = make_transfer(env, receipt_of(env, "RESTORE"), "RESTORE",
                                source=transfer["receipt_sha256"])
        raises_store(lambda: env["ledger"].commit(restore, make_record(env["authority"], restore)),
                     "RECEIPT_LEDGER_WITNESS_FLUSH_UNKNOWN")
        env["native"].fail_flush_on = None
        env["ledger"].close()
        env["ledger"] = daemon_ledger(env["native"], env["completion"], env["authority"],
                                      env["plan"])
        state = env["ledger"].read_state()
        assert state["witness_entry_count"] == 1 and state["witness_confirmed"] is True
        raises_store(lambda: env["ledger"].commit(transfer, make_record(env["authority"], transfer)),
                     "RECEIPT_LEDGER_RECEIPT_REPLAY")
        env["ledger"].close()


def test_witness_torn_half_write_is_chain_unknown_never_repaired():
    """A partial witness write lands bytes that no digest will ever confirm."""
    with durable_env() as env:
        transfer = make_transfer(env, receipt_of(env, "APPLY"), "APPLY")
        env["native"].partial_append_on = (WITNESS_PATH, 3)
        raises_store(lambda: env["ledger"].commit(transfer, make_record(env["authority"], transfer)),
                     "RECEIPT_LEDGER_WITNESS_APPEND_UNKNOWN")
        env["native"].partial_append_on = None
        env["ledger"].close()
        raises_store(lambda: daemon_ledger(env["native"], env["completion"], env["authority"],
                                           env["plan"]),
                     "RECEIPT_LEDGER_WITNESS_CHAIN_UNKNOWN")
        assert len(env["native"].objects[ntpath.normcase(WITNESS_PATH)].data) == 3


def test_witness_truncation_by_more_than_one_row_refuses_restart():
    """Rows the witness lost are not a history the ledger will agree to."""
    with durable_env() as env:
        transfer_apply = commit_apply(env)
        restore = make_transfer(env, receipt_of(env, "RESTORE"), "RESTORE",
                                source=transfer_apply["receipt_sha256"])
        env["ledger"].commit(restore, make_record(env["authority"], restore))
        assert env["ledger"].read_state()["witness_entry_count"] == 2
        env["ledger"].close()
        env["native"].bypass_truncate(WITNESS_PATH, 0)
        raises_store(lambda: daemon_ledger(env["native"], env["completion"], env["authority"],
                                           env["plan"]),
                     "RECEIPT_LEDGER_WITNESS_STALE")


def test_witness_is_write_delete_and_replace_denied_to_actor_and_daemon():
    """The protection domain, checked while bound and after the pins are gone.

    The share-mode pins only protect while a ledger holds them.  The durable
    anti-rollback claim rests on the descriptor, so the denials are asserted
    with the ledger open AND with it closed, for both the store's full-control
    actor and the restricted daemon.
    """
    for bound in (True, False):
        with durable_env() as env:
            commit_apply(env)
            native = env["native"]
            if not bound:
                env["ledger"].close()
            for token in (ACTOR_TOKEN, DAEMON_TOKEN):
                raises_denied(lambda: native.probe_open(WITNESS_PATH, st.FILE_WRITE_DATA, token))
                raises_denied(lambda: native.probe_open(WITNESS_PATH, st.DELETE, token))
                raises_denied(lambda: native.probe_open(WITNESS_PATH, st.WRITE_DAC, token))
                raises_denied(lambda: native.probe_open(WITNESS_PATH, st.WRITE_OWNER, token))
                raises_denied(lambda: native.try_delete(WITNESS_PATH, token))
                raises_denied(lambda: native.try_rename(
                    WITNESS_PATH, PREFIX + r"\elsewhere-witness.ledger", token))
                raises_denied(lambda: native.try_create_in_parent(
                    WITNESS_PARENT, "extra.ledger", token))
            if not bound:
                # Read-only really is read-only once the ledger's share-READ pin
                # is released: the actor may read the witness back and nothing
                # else.  (While a ledger is bound, the witness pin shares only
                # FILE_SHARE_READ, so even this read open is refused - which is
                # the pin doing its job, not a DACL statement.)
                probe = native.probe_open(WITNESS_PATH, st.WITNESS_ACTOR_ACCESS, ACTOR_TOKEN)
                native.close(probe)
                raises_denied(lambda: native.probe_open(
                    WITNESS_PATH, st.WITNESS_ACTOR_ACCESS | st.FILE_WRITE_DATA, ACTOR_TOKEN))


def test_witness_object_swap_and_dacl_widening_refused_at_bind():
    with durable_env() as env:
        commit_apply(env)
        env["ledger"].close()
        env["native"].swap_object_at(WITNESS_PATH)
        raises_store(lambda: daemon_ledger(env["native"], env["completion"], env["authority"],
                                           env["plan"]),
                     "RECEIPT_LEDGER_OBJECT_DRIFT")
    with durable_env() as env:
        commit_apply(env)
        env["native"].widen_dacl(WITNESS_PATH, SERVICE_SID, st.FILE_ALL_ACCESS)
        restore = make_transfer(env, receipt_of(env, "RESTORE"), "RESTORE",
                                source=None)
        raises_store(lambda: env["ledger"].commit(restore, make_record(env["authority"], restore)),
                     "RECEIPT_LEDGER_SECURITY_DESCRIPTOR_MISMATCH")
        env["ledger"].close()
        raises_store(lambda: daemon_ledger(env["native"], env["completion"], env["authority"],
                                           env["plan"]),
                     "RECEIPT_LEDGER_SECURITY_DESCRIPTOR_MISMATCH")


def test_witness_independence_is_derived_not_asserted():
    """A LocalSystem receipt actor collapses the witness domain; nothing claims otherwise."""
    file_rows = st.expected_ace_rows(st.witness_file_sddl(daemon_service_sid=SERVICE_SID,
                                                          actor_user_sid=ACTOR_SID))
    dir_rows = st.expected_ace_rows(st.witness_parent_sddl(daemon_service_sid=SERVICE_SID,
                                                           actor_user_sid=ACTOR_SID))
    honest = st.witness_independence(file_rows, actor_user_sid=ACTOR_SID,
                                     daemon_service_sid=SERVICE_SID,
                                     witness_owner_sid=st.LOCAL_SYSTEM_SID, kind="file")
    assert honest["ok"] is True, honest["problems"]
    assert st.witness_independence(dir_rows, actor_user_sid=ACTOR_SID,
                                   daemon_service_sid=SERVICE_SID,
                                   witness_owner_sid=st.LOCAL_SYSTEM_SID,
                                   kind="directory")["ok"] is True
    collapsed = st.witness_independence(file_rows, actor_user_sid=st.LOCAL_SYSTEM_SID,
                                        daemon_service_sid=SERVICE_SID,
                                        witness_owner_sid=st.LOCAL_SYSTEM_SID, kind="file")
    assert collapsed["ok"] is False
    assert "ACTOR_OWNS_WITNESS" in collapsed["problems"]
    assert any(problem.startswith("ACTOR_GRANT_WIDER_THAN_READ_ONLY")
               for problem in collapsed["problems"]), collapsed["problems"]
    assert collapsed["actor_grant"] & st.FILE_WRITE_DATA
    owned_by_daemon = st.witness_independence(file_rows, actor_user_sid=ACTOR_SID,
                                              daemon_service_sid=SERVICE_SID,
                                              witness_owner_sid=SERVICE_SID, kind="file")
    assert owned_by_daemon["ok"] is False
    assert "DAEMON_OWNS_WITNESS" in owned_by_daemon["problems"]
    # A live descriptor that hands the actor write rights is caught from the rows
    # alone, which is what _verify_bound re-derives on every pass.
    widened = [(kind, flags, mask, sid) if sid != ACTOR_SID.casefold()
               else (kind, flags, st.FILE_ALL_ACCESS, sid) for kind, flags, mask, sid in file_rows]
    loose = st.witness_independence(widened, actor_user_sid=ACTOR_SID,
                                    daemon_service_sid=SERVICE_SID,
                                    witness_owner_sid=st.LOCAL_SYSTEM_SID, kind="file")
    assert loose["ok"] is False
    assert any(problem.startswith("ACTOR_GRANT_WIDER_THAN_READ_ONLY")
               for problem in loose["problems"]), loose["problems"]


def test_local_system_actor_is_not_misreported_as_an_independent_witness_domain():
    """SYSTEM is a trusted OS root, never an independent actor from itself."""
    verdict = st.witness_independence(
        st.expected_ace_rows(st.witness_file_sddl(daemon_service_sid=SERVICE_SID,
                                                  actor_user_sid=st.LOCAL_SYSTEM_SID)),
        actor_user_sid=st.LOCAL_SYSTEM_SID, daemon_service_sid=SERVICE_SID,
        witness_owner_sid=st.LOCAL_SYSTEM_SID, kind="file")
    assert verdict["ok"] is False and "ACTOR_OWNS_WITNESS" in verdict["problems"]
    assert st._witness_policy_allows(verdict, actor_user_sid=st.LOCAL_SYSTEM_SID,
                                     witness_owner_sid=st.LOCAL_SYSTEM_SID)
    # The SYSTEM trust exception never permits a broadened daemon grant.
    changed = dict(verdict, problems=(*verdict["problems"],
                                      "DAEMON_GRANT_WIDER_THAN_APPEND_READ_0x2"))
    assert not st._witness_policy_allows(changed, actor_user_sid=st.LOCAL_SYSTEM_SID,
                                         witness_owner_sid=st.LOCAL_SYSTEM_SID)


def test_unproven_restricted_token_refused():
    with receipt_session() as env:
        native, completion = provisioned_store()
        authority = authority_for(env, env["signing"].public_key.hex())
        plan = store_plan(completion, env["plan"].sha256, env["intent"].sha256)
        for changes in ({"token_restricted_sids": []}, {"token_restricted_sids_read": False},
                        {"token_restricted_sids": [ACTOR_SID]},
                        {"token_restricted_sids": [SERVICE_SID]},
                        {"token_group_attributes_read": False},
                        {"token_enabled_group_sids": [LOCAL_SYSTEM]}):
            raises_store(lambda changes=changes: st.CompanionReceiptLedger(
                native=native, identity_api=FakeIdentity(daemon_row(**changes)),
                authority=authority, plan=plan), "RECEIPT_LEDGER_SELF_IDENTITY_UNPROVEN")


def test_both_halves_of_the_restricted_access_check_are_the_ceiling():
    rows = st.expected_ace_rows(st.store_file_sddl(daemon_service_sid=SERVICE_SID,
                                                   actor_user_sid=ACTOR_SID))
    verdict = st.evaluate_effective_access(
        rows, token_user_sid=LOCAL_SYSTEM, token_group_sids=[LOCAL_SYSTEM, SERVICE_SID],
        token_restricted_sids=[SERVICE_SID, "S-1-5-33"], daemon_service_sid=SERVICE_SID, kind="file")
    # The normal half sees LocalSystem's full control; the restricted half only
    # sees SID3's append/read entry; the effective grant is exactly append/read.
    assert verdict["normal_grant"] & st.FILE_WRITE_DATA
    assert verdict["restricted_grant"] == st.DAEMON_FILE_ACCESS
    assert verdict["effective_grant"] == st.DAEMON_FILE_ACCESS
    assert verdict["ok"] is True
    widened = [(kind, flags, st.FILE_ALL_ACCESS if sid == SERVICE_SID.casefold() else mask, sid)
               for kind, flags, mask, sid in rows]
    verdict = st.evaluate_effective_access(
        widened, token_user_sid=LOCAL_SYSTEM, token_group_sids=[LOCAL_SYSTEM, SERVICE_SID],
        token_restricted_sids=[SERVICE_SID, "S-1-5-33"], daemon_service_sid=SERVICE_SID, kind="file")
    assert "EFFECTIVE_ACCESS_WIDER_THAN_APPEND_READ" in verdict["problems"]
    read_only = [(kind, flags,
                  mask & ~st.FILE_APPEND_DATA if sid == SERVICE_SID.casefold() else mask, sid)
                 for kind, flags, mask, sid in rows]
    verdict = st.evaluate_effective_access(
        read_only, token_user_sid=LOCAL_SYSTEM, token_group_sids=[LOCAL_SYSTEM, SERVICE_SID],
        token_restricted_sids=[SERVICE_SID, "S-1-5-33"], daemon_service_sid=SERVICE_SID, kind="file")
    assert "APPEND_READ_NOT_GRANTED" in verdict["problems"]


def test_second_concurrent_ledger_refused_by_share_exclusivity():
    with durable_env() as env:
        raises_store(lambda: daemon_ledger(env["native"], env["completion"], env["authority"],
                                           env["plan"]),
                     "RECEIPT_LEDGER_IO_UNKNOWN")
        env["ledger"].close()


def test_closed_ledger_never_reused_in_process():
    with durable_env() as env:
        env["ledger"].close()
        env["ledger"].close()  # idempotent
        transfer = make_transfer(env, receipt_of(env, "APPLY"), "APPLY")
        raises_store(lambda: env["ledger"].commit(transfer, make_record(env["authority"], transfer)),
                     "RECEIPT_LEDGER_CLOSED")


def test_unknown_close_keeps_handle_pins_and_never_reports_success_or_retries(monkeypatch):
    with durable_env() as env:
        ledger, native = env["ledger"], env["native"]
        original_handles = (ledger._file_handle, ledger._dir_handle,
                            ledger._witness_file_handle, ledger._witness_dir_handle)
        attempts = []

        def unknown_close(handle):
            attempts.append(handle)
            raise OSError("the close result is unknown")

        monkeypatch.setattr(native, "close", unknown_close)
        retained = []
        monkeypatch.setattr(st, "_RETAINED_UNKNOWN_LEDGER_CLOSES", retained, raising=False)
        raises_store(ledger.close, "RECEIPT_LEDGER_CLOSE_UNKNOWN")
        assert attempts == [original_handles[0]]
        assert (ledger._file_handle, ledger._dir_handle,
                ledger._witness_file_handle, ledger._witness_dir_handle) == original_handles
        assert retained == [ledger]
        raises_store(ledger.close, "RECEIPT_LEDGER_CLOSE_UNKNOWN")
        assert attempts == [original_handles[0]]


def test_failed_startup_read_retains_original_opened_pins(monkeypatch):
    with durable_env() as env:
        commit_apply(env)
        env["ledger"].close()
        env["native"].fail_read = True
        retained = []
        monkeypatch.setattr(st, "_RETAINED_UNKNOWN_LEDGER_STARTUPS", retained, raising=False)
        raises_store(lambda: daemon_ledger(env["native"], env["completion"],
                                           env["authority"], env["plan"]),
                     "RECEIPT_LEDGER_IO_UNKNOWN")
        assert len(retained) == 1
        ledger = retained[0]
        assert ledger.fence is not None
        assert all(handle in env["native"].opens for handle in (
            ledger._file_handle, ledger._dir_handle,
            ledger._witness_file_handle, ledger._witness_dir_handle))
        raises_store(ledger.close, "RECEIPT_LEDGER_STARTUP_UNKNOWN")
        assert len(env["native"].opens) == 4


def test_ledger_construction_refuses_plan_authority_drift():
    with receipt_session() as env:
        native, completion = provisioned_store()
        authority = authority_for(env, env["signing"].public_key.hex())
        drifted = st.ReceiptStorePlan.from_provisioning(
            completion, primary_plan_sha256="0f" * 32, intent_sha256=env["intent"].sha256)
        raises_store(lambda: st.CompanionReceiptLedger(
            native=native, identity_api=FakeIdentity(daemon_row()), authority=authority,
            plan=drifted), "RECEIPT_LEDGER_PLAN_MISMATCH")


def test_sink_durable_pairing_restart_replay_and_restore():
    with Env() as env:
        native, completion = provisioned_store()
        plan = store_plan(completion, env.plan.sha256, env.intent.sha256)
        identity_api = env.machine.api(DAEMON_PID)
        ledger = st.CompanionReceiptLedger(native=native, identity_api=identity_api,
                                           authority=env.authority, plan=plan)
        sink = DurableSink(authority=env.authority, identity_api=identity_api, ledger=ledger)
        holder = run_channel_session(env, env.applied(), sink)
        assert "error" not in holder and "client_error" not in holder, (
            holder.get("error"), holder.get("client_error"))
        result = holder["result"]
        assert result["status"] == "ACCEPTED" and result["transfer_state"] == "COMPLETED"
        assert result["record"]["receipt_sha256"] == env.installer._apply_receipt.receipt_sha256
        ledger.close()
        # Restarted daemon, fresh sink: the durable object still refuses the
        # already-consumed APPLY with the clean REFUSED/UNKNOWN classification.
        ledger2 = st.CompanionReceiptLedger(native=native, identity_api=identity_api,
                                            authority=env.authority, plan=plan)
        sink2 = DurableSink(authority=env.authority, identity_api=identity_api, ledger=ledger2)
        # The untouched original receipt is still fenced inside THIS owner
        # process: a fresh client cannot even open a second session for it, so
        # the daemon is never reached.  (Checked on the client directly: no
        # server session is started, so nothing is waiting on the pipe.)
        owner_side_client = env.client(env.installer._apply_receipt, FakePipe())
        try:
            owner_side_client.open()
        except ch.ReceiptChannelError as fence_exc:
            assert fence_exc.code == "RECEIPT_CHANNEL_RECEIPT_ONE_SHOT"
            assert fence_exc.safe_retry is False
        else:
            raise AssertionError("owner-process one-shot fence did not refuse the replay")
        # A FRESH owner process that re-loaded the same original receipt does
        # reach the daemon, and the durable ledger is what refuses it.
        holder = run_channel_session(env, owner_process_restart(env.installer._apply_receipt),
                                     sink2)
        exc = holder["client_error"]
        assert isinstance(exc, ch.ReceiptChannelError), repr(exc)
        assert exc.code == "RECEIPT_LEDGER_RECEIPT_REPLAY" and exc.safe_retry is False
        assert holder["result"]["status"] == "REFUSED"
        assert holder["result"]["transfer_state"] == "UNKNOWN"
        assert sink2.refusals[-1]["code"] == "RECEIPT_LEDGER_RECEIPT_REPLAY"
        # The genuine chained RESTORE is accepted by the restarted sink, and the
        # durable pair confirms both entries.
        holder = run_channel_session(env, env.restored(), sink2)
        assert "error" not in holder and "client_error" not in holder, (
            holder.get("error"), holder.get("client_error"))
        state = ledger2.read_state()
        assert state["entry_count"] == 2
        assert state["restored_intents"] == [env.intent.sha256]
        assert state["witness_entry_count"] == 2
        assert state["witness_confirmed"] is True
        ledger2.close()


if __name__ == "__main__":
    failures = []
    for test_name in sorted(globals()):
        test_fn = globals()[test_name]
        if test_name.startswith("test_") and callable(test_fn):
            try:
                test_fn()
                print("PASS", test_name)
            except BaseException as failure:  # noqa: BLE001 - driver reporting
                failures.append(test_name)
                print("FAIL", test_name, repr(failure))
    if failures:
        raise SystemExit("failures: " + ",".join(failures))
    print("ALL SOFTWARE_ONLY CONTRACTS PASSED")

