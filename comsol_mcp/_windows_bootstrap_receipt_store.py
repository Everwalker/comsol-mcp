"""Durable anti-replay companion-receipt ledger for the SID3 ControlDaemon.

This is the missing durable half of the W30 Bootstrap companion APPLY/RESTORE
transfer: the in-memory consumed/accepted_apply maps inside
BootstrapReceiptSink cannot prove what a previous daemon instance committed,
so a refused or lost transfer today has to stay UNKNOWN forever.  This module
gives the same sink decisions a durable authority: ONE append-only NTFS file
object, opened once by the SID3 daemon and pinned for the ledger's whole
lifetime, whose single-use semantics survive daemon restart.

Native Windows derivation (the reason a real design exists here):

* The ledger is one exact original object.  The install-time Bootstrap lane
  creates it once with CREATE_NEW under a sealed parent directory, sets the
  sealed DACL, and the resulting identity pins (volume serial, NTFS FileIdInfo,
  final path, raw security-descriptor digest, owner SID) are carried into the
  profile-pinned config CORE as ReceiptStorePlan fields.  The daemon opens it
  only with OPEN_EXISTING, keeps both the parent directory HANDLE and the file
  HANDLE open for the ledger's lifetime, and re-proves object identity, final
  path, reparse/link posture and the raw security descriptor through those
  retained HANDLEs before and after every append.  A transient path swap cannot
  retarget a session: the parent is opened with FILE_FLAG_OPEN_REPARSE_POINT,
  every I/O goes through the retained HANDLE, never a re-resolved path.
* Share-mode exclusivity follows MS-FSA 2.1.5.1.2.2 (Algorithm to Check
  Sharing Access to an Existing Stream or Directory), which gates the sharing
  check by ACCESS CLASS rather than raw bits: it runs only when the new open's
  DesiredAccess contains one of FILE_READ_DATA|FILE_EXECUTE|FILE_WRITE_DATA|
  FILE_APPEND_DATA|DELETE, and an existing open is consulted only when its
  GrantedAccess contains one of those same bits.  A HANDLE that asks only for
  attributes or READ_CONTROL is invisible to the sharing model and can never
  keep anything open, so both ledger pins deliberately request share-counted
  access: the store-file pin is granted FILE_READ_DATA|FILE_APPEND_DATA, the
  parent-directory pin FILE_TRAVERSE (the directory form of FILE_EXECUTE).
  Sharing is then refused in the two classes that matter.  The file pin shares
  FILE_SHARE_READ only, so no other principal can get the DELETE grant that
  FileDispositionInformation and FileRenameInformation both require, nor a
  write/append grant, and the same denial blocks a backup-intent write by a
  privileged principal because the sharing check is independent of the DACL
  (even where the access check would satisfy DELETE through the parent's
  FILE_DELETE_CHILD, the sharing refusal lands at open time).  The parent pin
  shares FILE_SHARE_READ only, which refuses a DELETE-granted open of the
  namespace object itself, so it cannot be renamed or moved; and because
  MS-FSA 2.1.5.15.12 opens the rename destination directory with FILE_ADD_FILE
  at share READ|WRITE|DELETE, no rename can land in or leave the sealed parent
  while the pin lives.  Renaming a directory that still contains open files is
  separately refused, which the retained file HANDLE guarantees.  A plain
  create inside the parent is NOT blocked that way: 2.1.5.1.1 gates a create by
  an AccessCheck of FILE_ADD_FILE against the parent's descriptor, so a
  full-control principal can add a sibling name.  That cannot retarget the
  ledger, because replacing the pinned NAME first requires removing the pinned
  object, and the file pin refuses exactly that.  The check is
  bidirectional: because the file pin itself holds FILE_APPEND_DATA, any later
  open must share write as well, which is why a pre-existing writer or
  delete-pending HANDLE aborts the daemon's own bind (fail closed) rather than
  letting two writers coexist.  Attribute-only opens are never refused and are
  never a lock: the ledger never treats one as protection and reads nothing
  through a path-based probe.
* The daemon's effective access is append/read, and only that, by DACL plus
  its own RESTRICTED-token identity.  The file DACL grants SID3 exactly
  FILE_READ_DATA|FILE_APPEND_DATA|FILE_READ_ATTRIBUTES|READ_CONTROL; the
  parent grants SID3 exactly FILE_TRAVERSE|FILE_READ_ATTRIBUTES|READ_CONTROL
  and never FILE_ADD_FILE/FILE_ADD_SUBDIRECTORY/FILE_DELETE_CHILD.  Because
  SID3 has no FILE_WRITE_DATA it cannot rewrite or truncate; no DELETE right
  and no parent DELETE_CHILD means it cannot delete or replace; no WRITE_DAC
  or WRITE_OWNER means it cannot widen its own grant.  The SID3 ControlDaemon
  runs as a sid_type 3 restricted service token: the OS access check admits a
  request only when BOTH halves pass - the full-token groups AND the
  TOKEN_RESTRICTED_SIDS half.  The sealed DACL grants LocalSystem broad rights
  (service-host recovery) but puts NOTHING in the restricted-SID half except
  the SID3 service SID's append/read entry, so the effective grant of the
  restricted daemon token is exactly append/read.  The store re-derives that
  statement from the live parsed DACL against the measured TOKEN_GROUPS and
  TOKEN_RESTRICTED_SIDS of its own process (the same proven identity reads the
  receipt channel uses) and refuses if either half is missing, if restricted
  SIDs do not include the pinned SID3, or if the intersection differs from
  the append/read ceiling (SYNCHRONIZE tolerated).  The CreateFileW access
  check against the real token is the primary enforcement; this gate makes it
  impossible for the pinned ACE model and the OS decision to diverge silently.
  As the OS-side anchor, each retained HANDLE's own GrantedAccess is read back
  (MS-FSA 2.1.5.12.1 FileAccessInformation returns exactly the value the
  sharing algorithm uses) and must equal the sealed grant.  The mask handed to
  CreateFileW is never taken as the grant: MS-FSA 2.1.5.1 phase 4 shows a
  backup-intent open whose token carries SeRestorePrivilege is granted DELETE
  and write access outside the DACL, which would make every share-mode and
  append/read statement about that HANDLE false.
* Every append is bound to the original signed receipt, not to caller claims.
  The signature is verified only under the authority's install-session
  verification key (never a request-supplied key; a supplied signature is a
  datum to verify, never a trust anchor), the document is re-validated
  structurally against the profile pins through the unmodified leaf validator,
  and the sink's record body is re-bound field by field to the authority and
  the plan before anything is written.
* The file is a hash chain: each entry embeds phase, receipt_sha256, the
  verified signature digest, the source APPLY link, intent/plan digests, the
  record digest, the plan store pin and the previous chain digest.  An append
  is one single WriteFile at EOF (FILE_APPEND_DATA makes the EOF offset
  kernel-serialized), followed by FlushFileBuffers and a full read-back and
  chain re-verification through the same HANDLE.  Replay of any consumed
  receipt, a second APPLY or RESTORE for one intent, a RESTORE without its
  exact APPLY, a torn tail (a partial length prefix or a cut entry body), an
  omitted or re-ordered entry, a chain digest that does not recompute, a
  foreign or replaced object (identity pins), a widened or altered DACL (SD
  digest and ACE-set pins), a failed or short write, a failed flush or a
  failed read-back all end in the same posture: REFUSE with UNKNOWN/
  RECOVERY_REQUIRED and safe_retry=false.  The ledger then fences itself:
  nothing in-process repairs, truncates, replays or re-decides.  A restarted
  daemon reconstructs the ledger only by reading and re-verifying the same
  pinned object.
* A separately pinned durable witness detects a one-sided valid-prefix rollback.
  It is a second sealed namespace, not a counter inside the store.  A rollback
  that deletes whole trailing entries
  leaves a still-valid prefix of the store chain, so the chain alone cannot see
  it; the witness is what the store is compared against.  Two objects live in a
  separate namespace (witness_parent_path / witness_path) provisioned in the
  same install-time pass.  Their OWNER is pinned to LocalSystem and their DACLs
  are built by witness_parent_sddl/witness_file_sddl: the SID3 daemon gets only
  the directory traverse/read class plus FILE_READ_DATA|FILE_APPEND_DATA on the
  witness file, so it can extend the witness but can never truncate, delete,
  rename, re-own or re-secure it under the modeled restricted-token access
  check. A non-SYSTEM receipt actor is granted read-only by the DACL; a SYSTEM
  actor is the trusted OS root and retains full recovery access. Each
  witness entry binds the exact store state that was durable when it landed
  (store plan digest, entry count, byte size, store tail chain digest) and
  chains to the previous witness entry, so the witness is a monotonic
  high-water for the store.  Both witness objects are pinned exactly like the
  store (volume serial, FileIdInfo, final path, raw SD digest, owner SID) in
  ReceiptStorePlan, re-opened and re-proved at bind, and re-proved before and
  after every append; bind fails closed if any of the four pins cannot be held.
  At bind and at commit the two halves of the durable pair must agree EXACTLY.
  Any divergence, in either direction, is REFUSED as UNKNOWN/RECOVERY_REQUIRED
  with safe_retry=false, and the ledger then serves NOTHING: not the receipt
  whose pair is unproven, and not a different receipt either.

  Crash and ambiguous-native-result posture.  One commit writes store append,
  store flush, store read-back, witness append, witness flush, witness
  read-back, in that order, and every possible break point stays fail-closed:
  a store-side write/flush/read-back failure raises APPEND/FLUSH/READBACK
  UNKNOWN and fences the instance; a store entry that landed while the witness
  row did not leaves the store ahead of its witness, which the next bind
  refuses as RECEIPT_LEDGER_WITNESS_UNCONFIRMED_COMMIT; a witness half-write
  (torn length prefix or cut body) fails the witness chain digest and ends
  RECEIPT_LEDGER_WITNESS_CHAIN_UNKNOWN; a witness that lost more than one row
  ends RECEIPT_LEDGER_WITNESS_STALE.  In this crash model no already-consumed
  receipt become committable again, and nothing is ever repaired by writing the
  witness row behind the fact: a later commit advancing the witness would
  launder an ambiguous crash into a normal-looking history, which is the exact
  failure this ledger exists to refuse.  Clearing such a state is an explicit
  out-of-band act by the install lane against its own durable state, never a
  write by the daemon.

  Conditional protection, enforced rather than assumed. For a non-SYSTEM actor
  the descriptor model requires its explicit grant to be read-only and neither
  its SID nor the daemon service SID to own the witness.  Privileges, group
  memberships and OS administrators can defeat an ACE-only independence
  assumption, so that model is not a defense against a privileged OS root.
  For the product's original LocalSystem installer, the actor and witness owner
  are the same principal.  The plan explicitly reports
  RESTRICTED_DAEMON_SYSTEM_TRUSTED: it verifies the SID3 daemon's restricted
  access, trusts the original pinned SYSTEM installer, and never claims the
  witness is independent of that installer. Every verification pass rechecks
  the live descriptors and the daemon's measured token.

  Residual limits, stated rather than hidden.  A principal holding
  SeBackupPrivilege/SeRestorePrivilege can open with backup semantics and be
  granted write and DELETE outside the DACL (MS-FSA 2.1.5.1 phase 4),
  SeTakeOwnershipPrivilege can seize ownership, and an offline volume edit or a
  backup/restore of an older image rewrites object contents the DACL never sees.
  Those classes are OUT OF MODEL for the store and apply identically to the
  witness.  The pinned descriptor, owner and object identity can detect changes
  to those attributes, but cannot guarantee detection of an in-place rewrite
  or a matched rollback of both objects with unchanged identities and ACLs.
  No pairing rule
  can catch a rollback of BOTH objects at once, because whoever can write the
  witness can always bring the two halves back into agreement.  The load-bearing
  defense against the valid-prefix attack is therefore the protection domain:
  a daemon append-only witness and, for non-SYSTEM actors, a read-only actor
  DACL. The detection rules above catch one-sided tampering. A durable journal only adds protection when
  its trust domain really is independent of the actor and the volume rollback;
  a second file controlled by the same principal is not such a domain.

What is NOT claimed here.  All native semantics above (CREATE_NEW, FileIdInfo,
final-path, restricted-token access, share-mode exclusivity, append EOF
serialization, FlushFileBuffers, and the FileAccessInformation class value used
to read a HANDLE's GrantedAccess) remain SOFTWARE_ONLY until the native Windows
lane runs them; the executable evidence in this repository is the fake-native
model, which implements the DACL, both-halves access, share-mode semantics and
granted-access read-back the decisions depend on.  A wrong native class value
can only make the ledger refuse, never accept.  The production gate stays
closed until the owning units land the call sites recorded below: provisioning
and plan publication in the install lane, and sink wiring in
_windows_bootstrap_receipt_channel.
The witness objects add the same native obligations (CreateFileW CREATE_NEW
with reparse awareness and a non-NULL SECURITY_ATTRIBUTES carrying the exact
protected birth descriptor, SetSecurityInfo with a real PACL, SetSecurityInfo
owner write, GetSecurityDescriptorDacl, LocalFree, FileIdInfo on both objects),
and the sealing seam is now one-effect: the descriptor is converted with
ConvertStringSecurityDescriptorToSecurityDescriptorW, the ACL is extracted with
GetSecurityDescriptorDacl and MUST be present and non-NULL before any effect
call, because SetSecurityInfo's pDacl parameter takes a PACL, never the
SECURITY_DESCRIPTOR pointer, and a NULL pDacl with DACL_SECURITY_INFORMATION
removes the descriptor instead of sealing it (the call is refused before any
effect with RECEIPT_LEDGER_DACL_NULL_REFUSED).  The write passes
DACL_SECURITY_INFORMATION|PROTECTED_DACL_SECURITY_INFORMATION so the stored
descriptor cannot inherit later, exactly as the read-back comparison against a
pinned raw SD digest assumes.  Once SetSecurityInfo has been attempted, a
failing status, a failing read-back or a LocalFree that cannot release the
allocation is never treated as "did not happen" and never retried: the
allocation is recorded in unproven_native_allocations and the seam raises
RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN.  Likewise the GrantedAccess read-back
accepts a result only when the NTSTATUS returned by NtQueryInformationFile,
the IO_STATUS_BLOCK.Status and IO_STATUS_BLOCK.Information all agree with a
full FILE_ACCESS_INFORMATION; a short or inconsistent query is
RECEIPT_LEDGER_GRANTED_ACCESS_UNKNOWN, never an accepted grant.  Native ABIs
are pinned with fixed-width ctypes typedefs because host wintypes widths on the
offline interpreter are not LLP64 widths; that only makes the offline evidence
sound, it does not make any native behaviour verified.

The create-to-seal window is closed AT creation, not after it.  CreateFileW
with lpSecurityAttributes=NULL derives the newborn object's DACL from the
parent's DEFAULT DACL, which is not under this module's control: a default-named
principal can hold the fresh ledger or witness file for WRITE_DAC/WRITE_OWNER
before SetSecurityInfo lands, and share 0 cannot refuse that open because MS-FSA
gates the sharing check by file ACCESS CLASS.  So every CREATE_NEW supplies the
exact protected birth descriptor (initial_creation_sddl: LocalSystem and the
pinned original actor, full control only) through SECURITY_ATTRIBUTES, and the
seam refuses a birth SDDL of any other shape.  The one-effect accounting covers
the create path too: a conversion that fails with a non-NULL out-pointer, a
CreateFileW that raises, and a create that succeeded while LocalFree failed all
stay RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN, with the allocation AND - when the
create succeeded - the raw creation HANDLE retained in unproven_native_allocations
for reconciliation; nothing is ever retried.  The same retention rule covers the
provisioning lane's parent/child close bookkeeping: a failed CloseHandle records
the still-open raw handle and must never mask a refusal already raised by the
provisioning body.

Integration contract (owned by the main lane, NOT applied by this module):

1. Install lane (Bootstrap owner, after the primary service exists): create a
   receipt-store directory sealed to exactly store_parent_sddl(daemon SID3,
   actor SID) and a separate witness namespace path, call
   provision_receipt_store(native, store_parent, store_file, witness_parent,
   witness_file, daemon_sid3, actor_sid), and publish the returned completion
   dict's pins - store AND witness, including witness_owner_sid - into the
   broker config CORE (which the trusted profile digest-pins) before any
   transfer can occur.  provision_receipt_store creates the witness directory
   and file itself, seals them to witness_parent_sddl/witness_file_sddl with
   owner LocalSystem, and refuses if either namespace object already exists, so
   a partial provisioning never silently completes.  Provisioning must run
   while no daemon holds the pins (before the primary service starts, or after
   the quiescence lane stopped it): the daemon's parent pin denies the parent's
   write class for its whole lifetime, so a create inside the sealed namespace
   is refused while a daemon is running.  The seam must expose granted_access;
   a ledger without it cannot state its own effective access and refuses.
2. Daemon lane: construct CompanionReceiptLedger(native=..., identity_api=...,
   authority=..., plan=ReceiptStorePlan.from_provisioning(completion,
   primary_plan_sha256=..., intent_sha256=...)) once at sink construction;
   construction is fail-closed (no pins, no sealed object, no proven restricted
   token -> no sink).  The sink's _check_ledger plus _record pair becomes the
   single call record = ledger.commit(transfer, record_body) where record_body
   is exactly the dict the sink builds today; commit performs the durable
   replay/pairing checks, appends, and returns the record with record_sha256.
   Any ReceiptStoreError raised by commit keeps the sink's existing
   pending-UNKNOWN path: refusal with transfer_state UNKNOWN and
   safe_retry=false, never an automatic retry.
3. Optional owner-side confirmation of the same durable pair, in Bootstrap's
   own durable state (the install lane's two-phase witness): write a durable,
   install-session-signed PREPARE(seq, receipt_sha256, intent_sha256,
   plan_sha256) BEFORE the TRANSFER frame is sent, let the daemon run
   check/commit, then write COMMIT after ACCEPTED.  On restart a PREPARE with
   no matching ledger entry, a ledger entry with no matching PREPARE, or a
   shortened Bootstrap journal is UNKNOWN with no replay, exactly like the
   store/witness pair.  This lane is complementary to the store witness - it
   also settles the actor-side question of a transfer that was refused or lost
   in flight - and neither side substitutes for the other.  The journal must be
   durable owner state on a path the daemon cannot write, not process memory.

This module performs no Broker operation, delegates no privilege, and the SID1
broker principal appears nowhere in the store DACL or plan.
"""
from __future__ import annotations

import ctypes as C
import dataclasses
import hashlib
import json
import ntpath
import re
import sys
import threading
from typing import Any, Mapping

from ._execution_contract import ExecutionContractError
from ._windows_bootstrap_receipt_channel import (
    LOCAL_SYSTEM_SID,
    SESSION_ZERO,
    WRITE_RESTRICTED_SID,
    TrustedChannelAuthority,
    canonical_sha256,
    ed25519_verify,
    transfer_sign_message,
    RECORD_SCHEMA as CHANNEL_RECORD_SCHEMA,
)
from ._windows_t037_native import canonical_security_descriptor_sha256

PLAN_SCHEMA = "comsol-mcp.windows-bootstrap-receipt-store-plan/2"
PROVISION_SCHEMA = "comsol-mcp.windows-bootstrap-receipt-store-provision/2"
ENTRY_SCHEMA = "comsol-mcp.windows-bootstrap-receipt-ledger-entry/1"
WITNESS_ENTRY_SCHEMA = "comsol-mcp.windows-bootstrap-receipt-witness-entry/1"

MAX_ENTRY_BYTES = 8_192
MAX_LEDGER_BYTES = 1_048_576
MAX_WITNESS_BYTES = 262_144
_SHA = re.compile(r"\A[0-9a-f]{64}\Z")
_SID = re.compile(r"\AS-[0-9-]+[0-9]\Z")

# Win32 access-mask facts for the sealed store DACL and the effective-access
# derivation.  STANDARD_RIGHTS and FILE_* bits are the same values for files
# and directories; the low bits mean different things per object kind.
FILE_READ_DATA = 0x00000001
FILE_WRITE_DATA = 0x00000002
FILE_APPEND_DATA = 0x00000004
FILE_TRAVERSE = 0x00000020
FILE_ADD_FILE = 0x00000002
# winnt.h aliases the directory access names onto the shared low bits:
# FILE_ADD_FILE is FILE_WRITE_DATA and FILE_ADD_SUBDIRECTORY is FILE_APPEND_DATA
# (0x4), NOT FILE_DELETE_CHILD (0x40).  The sealed parent grant carries neither
# 0x2 nor 0x4 nor 0x40, so it adds neither file nor subdirectory and deletes no
# child; a constant that conflated ADD_SUBDIRECTORY with DELETE_CHILD would
# quietly merge two different sealed-model statements.
FILE_ADD_SUBDIRECTORY = 0x00000004
FILE_DELETE_CHILD = 0x00000040
FILE_READ_ATTRIBUTES = 0x00000080
DELETE = 0x00010000
READ_CONTROL = 0x00020000
WRITE_DAC = 0x00040000
WRITE_OWNER = 0x00080000
SYNCHRONIZE = 0x00100000
FILE_ALL_ACCESS = 0x001F01FF
FILE_ATTRIBUTE_DIRECTORY = 0x00000010
FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
ERROR_SHARING_VIOLATION = 32
ERROR_ACCESS_DENIED = 5
ERROR_FILE_EXISTS = 80

DAEMON_FILE_ACCESS = FILE_READ_DATA | FILE_APPEND_DATA | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE
DAEMON_DIR_ACCESS = FILE_TRAVERSE | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE
# Synchronous file I/O requires SYNCHRONIZE.  It is explicitly present in
# both the service's sealed ACE and the requested handle access; it must never
# be confused with GENERIC_ALL (0x10000000).
DAEMON_FILE_REQUEST = DAEMON_FILE_ACCESS | SYNCHRONIZE
DAEMON_DIR_REQUEST = DAEMON_DIR_ACCESS | SYNCHRONIZE
FILE_EXECUTE = FILE_TRAVERSE  # same bit; the directory form is named FILE_TRAVERSE

# MS-FSA 2.1.5.1.2.2 gates the sharing check by ACCESS CLASS, not by raw bits:
# the check runs only if the new open requests one of these five bits, and an
# existing open is consulted only if it was GRANTED one of them.  An open held
# only for attributes/READ_CONTROL therefore neither blocks nor is blocked, so
# every pin that is meant to hold an object must request share-counted access.
SHARE_COUNTED_ACCESS = FILE_READ_DATA | FILE_EXECUTE | FILE_WRITE_DATA | FILE_APPEND_DATA | DELETE
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
# FILE_PIN_SHARE denies the write and delete share classes: while the ledger is
# bound no other principal can be granted DELETE (which FileDispositionInformation
# and FileRenameInformation both require) nor a side write/append on the store
# stream, including through a backup-intent open, because the sharing check is
# independent of the DACL.  PARENT_PIN_SHARE denies write and delete on the
# namespace object too, so it cannot be renamed or moved, and no rename can
# land in or leave it because the rename algorithm opens the destination
# directory with FILE_ADD_FILE at share READ|WRITE|DELETE.  A plain create
# inside the parent is gated only by an AccessCheck of FILE_ADD_FILE against
# the parent's descriptor (MS-FSA 2.1.5.1.1), so a full-control principal can
# still add a sibling name; it can never displace the pinned object, which
# cannot be removed while the file pin lives.  Both keep FILE_SHARE_READ so a
# read-only reconciling tool can still inspect a RECOVERY_REQUIRED ledger, and
# FILE_SHARE_READ is what MS-FSA forces anyway for an opener that lacks
# FILE_WRITE_DATA on the parent.  The provisioning lane is the one place that
# legitimately needs the parent's write class, so it shares read and write but
# never delete while the create/seal/readback uses that original directory.
FILE_PIN_SHARE = FILE_SHARE_READ
PARENT_PIN_SHARE = FILE_SHARE_READ
PARENT_PROVISION_SHARE = FILE_SHARE_READ | FILE_SHARE_WRITE
# The EXACT grant each retained HANDLE must report, including its explicitly
# requested SYNCHRONIZE.  FileAccessInformation returns the open's
# GrantedAccess (MS-FSA 2.1.5.12.1), which is the very value the sharing model
# uses, so the ledger compares its HANDLEs against this instead of trusting
# that CreateFileW asked for the right mask: a backup-intent grant
# (MS-FSA 2.1.5.1 phase 4 hands out DELETE and write access to a caller whose
# token has SeRestorePrivilege, regardless of the sealed DACL) or any other
# unexpected grant makes the pin differ from the sealed model, and the ledger
# refuses rather than reasoning from a grant it does not hold.
GRANTED_FILE_ACCESS = DAEMON_FILE_REQUEST
GRANTED_DIR_ACCESS = DAEMON_DIR_REQUEST
GENESIS_CHAIN = "0" * 64
WITNESS_GENESIS = "0" * 64

# Both witness objects are pinned to LocalSystem. The restricted SID3 daemon's
# effective grant is append/read on the file and traverse/read on the parent;
# no truncation, delete, or re-security is accepted. A non-SYSTEM actor's
# explicit DACL grant is read-only. When the exact original installer is SYSTEM,
# it is the trusted OS root and can rewrite both witness and store; the witness
# makes no claim to detect a coordinated rollback by that principal.
WITNESS_ACTOR_ACCESS = FILE_READ_DATA | FILE_READ_ATTRIBUTES | READ_CONTROL | SYNCHRONIZE


class ReceiptStoreError(ExecutionContractError):
    """Durable ledger refusal; every refusal is UNKNOWN/RECOVERY_REQUIRED.

    safe_retry is always false: this ledger never authorizes an automatic
    replay.  Ambiguous I/O (unknown write, lost flush, failed read-back) and
    chain/object/tamper failures all reduce to this type; the sink must keep
    its existing UNKNOWN transfer_state and the owner must reconcile, never
    resubmit.
    """

    def __init__(self, code: str, message: str):
        super().__init__(code, message, safe_retry=False, stage="execution")


def _fail(code: str, message: str) -> None:
    raise ReceiptStoreError(code, message)


def _require_sid(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _SID.fullmatch(value.upper()) or len(value) > 256:
        _fail("RECEIPT_LEDGER_PLAN_INVALID", what + " must be a well-formed SID string")
    return value.casefold()


def _require_sha(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        _fail("RECEIPT_LEDGER_PLAN_INVALID", what + " must be a lowercase SHA-256 digest")
    return value


def _require_int(value: Any, what: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        _fail("RECEIPT_LEDGER_PLAN_INVALID", what + " must be an integer >= " + str(minimum))
    return value



# ---------------------------------------------------------------------------
# The sealed store namespace: exact SDDL text plus the expected ACE rows.
# LocalSystem keeps full control for install-lane recovery, the pinned
# Bootstrap actor is the creator/owner with full control, and SID3 gets
# exactly append/read on the file and traverse/read on the parent.  The SID1
# broker principal appears nowhere.
# ---------------------------------------------------------------------------


def store_file_sddl(*, daemon_service_sid: str, actor_user_sid: str) -> str:
    daemon = _require_sid(daemon_service_sid, "daemon_service_sid").upper()
    actor = _require_sid(actor_user_sid, "actor_user_sid").upper()
    return ("D:P(A;;" + format(FILE_ALL_ACCESS, "x") + ";;;SY)"
            + "(A;;" + format(FILE_ALL_ACCESS, "x") + ";;;" + actor + ")"
            + "(A;;" + format(DAEMON_FILE_ACCESS, "x") + ";;;" + daemon + ")")


def store_parent_sddl(*, daemon_service_sid: str, actor_user_sid: str) -> str:
    daemon = _require_sid(daemon_service_sid, "daemon_service_sid").upper()
    actor = _require_sid(actor_user_sid, "actor_user_sid").upper()
    return ("D:P(A;;" + format(FILE_ALL_ACCESS, "x") + ";;;SY)"
            + "(A;;" + format(FILE_ALL_ACCESS, "x") + ";;;" + actor + ")"
            + "(A;;" + format(DAEMON_DIR_ACCESS, "x") + ";;;" + daemon + ")")


def witness_file_sddl(*, daemon_service_sid: str, actor_user_sid: str) -> str:
    """The witness chain DACL: LocalSystem owns it, the daemon may only append.

    The actor-specific ACE is read-only.  If the actor is LocalSystem, its
    separate SYSTEM recovery ACE also grants full access; that explicitly
    trusted principal can modify both witness and store.
    """
    daemon = _require_sid(daemon_service_sid, "daemon_service_sid").upper()
    actor = _require_sid(actor_user_sid, "actor_user_sid").upper()
    return ("D:P(A;;" + format(FILE_ALL_ACCESS, "x") + ";;;SY)"
            + "(A;;" + format(WITNESS_ACTOR_ACCESS, "x") + ";;;" + actor + ")"
            + "(A;;" + format(DAEMON_FILE_ACCESS, "x") + ";;;" + daemon + ")")


def witness_initial_parent_sddl(*, actor_user_sid: str) -> str:
    """Protected creation-time directory ACL, before the final witness seal."""
    return initial_creation_sddl(actor_user_sid=actor_user_sid)


def initial_creation_sddl(*, actor_user_sid: str) -> str:
    """The protected SYSTEM+original-actor birth descriptor held AT creation.

    A newborn file whose descriptor is inherited from the parent's DEFAULT DACL
    can be opened for WRITE_DAC/WRITE_OWNER by any principal that default names,
    and share 0 does not refuse an attribute-class open (MS-FSA gates the
    sharing check by file access class).  Supplying this descriptor to the
    create call removes the window: the object is protected from its first
    moment and named only to LocalSystem and the pinned original actor, both
    already-pinned principals.  The full-control mask is deliberate: the
    retained creation HANDLE's later seal (WRITE_DAC) and re-owner
    (WRITE_OWNER) must stay admissible under the birth descriptor as well as
    under the requested access mask.
    """
    actor = _require_sid(actor_user_sid, "actor_user_sid").upper()
    return ("D:P(A;;" + format(FILE_ALL_ACCESS, "x") + ";;;SY)"
            + "(A;;" + format(FILE_ALL_ACCESS, "x") + ";;;" + actor + ")")


def witness_parent_sddl(*, daemon_service_sid: str, actor_user_sid: str) -> str:
    """The witness namespace DACL: traverse/read for the restricted daemon.

    The non-SYSTEM actor ACE also lacks child mutation rights. LocalSystem
    retains recovery rights, including when it is the original actor.
    """
    daemon = _require_sid(daemon_service_sid, "daemon_service_sid").upper()
    actor = _require_sid(actor_user_sid, "actor_user_sid").upper()
    return ("D:P(A;;" + format(FILE_ALL_ACCESS, "x") + ";;;SY)"
            + "(A;;" + format(DAEMON_DIR_ACCESS, "x") + ";;;" + actor + ")"
            + "(A;;" + format(DAEMON_DIR_ACCESS, "x") + ";;;" + daemon + ")")


_ACE_TEXT = re.compile(r"\(([AD]);;([0-9a-fA-F]{1,8});;;([A-Za-z0-9-]+)\)")


def expected_ace_rows(sddl: str) -> tuple:
    """Parse one closed sealed SDDL into (ace_type, flags, mask, sid) rows.

    The sealed model admits exactly three unconditional ALLOW ACEs (LocalSystem,
    the Bootstrap actor, the SID3 daemon) under protection, with no owner/group
    text, no DENY, and no inherited/object/callback ACEs.  SY normalizes to the
    LocalSystem SID because the live DACL reports SIDs, never aliases.
    """
    rows = _sealed_rows(sddl)
    if len(rows) != 3:
        _fail("RECEIPT_LEDGER_PLAN_INVALID", "sealed store SDDL must carry exactly three ACEs")
    return rows


def _sealed_rows(sddl: str) -> tuple:
    if not isinstance(sddl, str) or not sddl.startswith("D:P"):
        _fail("RECEIPT_LEDGER_PLAN_INVALID", "sealed store SDDL must be a protected D:P descriptor")
    body = sddl[3:]
    rows = []
    position = 0
    while position < len(body):
        match = _ACE_TEXT.match(body, position)
        if match is None:
            _fail("RECEIPT_LEDGER_PLAN_INVALID", "sealed store SDDL contains unparsed text")
        kind, mask_text, sid = match.group(1), match.group(2), match.group(3)
        normalized = LOCAL_SYSTEM_SID if sid.upper() == "SY" else sid.casefold()
        rows.append((0 if kind == "A" else 1, 0, int(mask_text, 16), normalized))
        position = match.end()
    return tuple(rows)


def creation_ace_rows(sddl: str) -> tuple:
    """Parse one protected birth descriptor: full control for SY plus one actor.

    The birth descriptor is what closes the create-to-seal window, so it is
    pinned to exactly two full-control ALLOW ACEs - LocalSystem and the pinned
    original actor - under D:P protection.  A third ACE, a DENY, a reduced
    mask, or missing protection is refused: those are precisely the widened
    forms (inherited defaults included) this guard exists to catch.
    """
    rows = _sealed_rows(sddl)
    if (len(rows) != 2
            or any(row[0] != 0 or row[2] != FILE_ALL_ACCESS for row in rows)
            or LOCAL_SYSTEM_SID not in {row[3] for row in rows}):
        _fail("RECEIPT_LEDGER_PLAN_INVALID",
              "the birth SDDL must be exactly two full-control ALLOW ACEs for "
              "LocalSystem and the original actor under D:P protection")
    return rows


def _normalized_ace_rows(aces: Any) -> tuple:
    rows = []
    for row in aces:
        if (not isinstance(row, tuple) or len(row) != 4
                or type(row[0]) is not int or type(row[1]) is not int or type(row[2]) is not int):
            _fail("RECEIPT_LEDGER_DACL_UNREADABLE", "live DACL ACE rows are malformed")
        if row[0] not in (0, 1) or row[1] & ~0x1F or not 0 <= row[2] <= 0x1FFFFFFF:
            _fail("RECEIPT_LEDGER_DACL_UNREADABLE", "live DACL contains an unsupported ACE type or flags")
        if not isinstance(row[3], str) or not _SID.fullmatch(row[3].upper()):
            _fail("RECEIPT_LEDGER_DACL_UNREADABLE", "live DACL ACE SID is malformed")
        rows.append((row[0], row[1], row[2], row[3].casefold()))
    return tuple(rows)


def acceptable_live_ace_tuples(expected_rows: tuple, *, actor_user_sid: str | None = None) -> tuple[tuple, ...]:
    """Allow only NTFS's collapse of identical SYSTEM ACEs, in original order."""
    if actor_user_sid is not None and actor_user_sid.casefold() != LOCAL_SYSTEM_SID:
        return (expected_rows,)
    duplicates = {row for row in expected_rows if expected_rows.count(row) > 1}
    if duplicates and all(row[3] == LOCAL_SYSTEM_SID for row in duplicates):
        return (expected_rows, tuple(dict.fromkeys(expected_rows)))
    return (expected_rows,)


def aces_match_expected(aces: Any, expected_rows: tuple, *, actor_user_sid: str | None = None) -> bool:
    return _normalized_ace_rows(aces) in acceptable_live_ace_tuples(
        expected_rows, actor_user_sid=actor_user_sid)


def _half_grant(rows: tuple, principals: frozenset) -> int:
    allow = 0
    deny = 0
    for ace_type, _flags, mask, sid in rows:
        if sid in principals:
            if ace_type == 0:
                allow |= mask
            else:
                deny |= mask
    return allow & ~deny


def evaluate_effective_access(aces: Any, *, token_user_sid: Any, token_group_sids: Any,
                              token_restricted_sids: Any, daemon_service_sid: str,
                              kind: str) -> dict:
    """Both-halves effective access for the restricted SID3 token.

    The restricted-token access check admits a request only when the normal
    token (user + TOKEN_GROUPS) AND the TOKEN_RESTRICTED_SIDS half both grant
    it; the effective mask is the intersection.  The daemon must prove its
    restricted SIDs were READ and include the pinned SID3 service SID, and the
    effective grant must sit exactly inside the append/read ceiling for the
    object kind.  An unreadable or unrestricted token is never treated as
    append/read-only: it is refused.
    """
    rows = _normalized_ace_rows(aces)
    daemon = _require_sid(daemon_service_sid, "daemon_service_sid")
    if kind not in ("file", "directory"):
        _fail("RECEIPT_LEDGER_PLAN_INVALID", "access kind must be file or directory")
    if not isinstance(token_user_sid, str) or not _SID.fullmatch(token_user_sid.upper()):
        _fail("RECEIPT_LEDGER_SELF_IDENTITY_UNPROVEN", "TokenUser was not measured")
    if not isinstance(token_group_sids, list) or any(not isinstance(s, str) for s in token_group_sids):
        _fail("RECEIPT_LEDGER_SELF_IDENTITY_UNPROVEN", "TOKEN_GROUPS were not a string list")
    if (not isinstance(token_restricted_sids, list)
            or any(not isinstance(s, str) for s in token_restricted_sids)):
        _fail("RECEIPT_LEDGER_SELF_IDENTITY_UNPROVEN", "TOKEN_RESTRICTED_SIDS were not a string list")
    user = token_user_sid.casefold()
    groups = frozenset({user} | {s.casefold() for s in token_group_sids})
    restricted = frozenset(s.casefold() for s in token_restricted_sids)
    required = DAEMON_FILE_ACCESS if kind == "file" else DAEMON_DIR_ACCESS
    problems = []
    if not restricted:
        problems.append("TOKEN_RESTRICTED_SIDS_EMPTY")
    if daemon not in restricted or daemon not in groups:
        problems.append("SID3_NOT_IN_TOKEN_HALVES")
    if WRITE_RESTRICTED_SID not in restricted:
        problems.append("WRITE_RESTRICTED_SID_ABSENT")
    normal = _half_grant(rows, groups)
    restricted_half = _half_grant(rows, restricted)
    effective = normal & restricted_half
    if required & ~effective:
        problems.append("APPEND_READ_NOT_GRANTED")
    if effective & ~(required | SYNCHRONIZE):
        problems.append("EFFECTIVE_ACCESS_WIDER_THAN_APPEND_READ")
    return {"normal_grant": normal, "restricted_grant": restricted_half,
            "effective_grant": effective, "ok": not problems, "problems": tuple(problems)}


def witness_independence(aces: Any, *, actor_user_sid: str, daemon_service_sid: str,
                         witness_owner_sid: str, kind: str) -> dict:
    """Is this witness actually independent of the principals it protects against?

    The witness only proves anything about a rollback if the principal that
    could roll the store back cannot write the witness.  That is a statement
    about the witness descriptor, so it is derived from the live/plan ACE rows
    rather than from a name check:

    * the pinned actor's grant (the ACE set evaluated for the actor SID as the
      token's user) must stay inside the read-only ceiling for this kind.  When
      the original Bootstrap actor IS LocalSystem (S-1-5-18, a Session-0 actor
      the receipt channel itself admits), the LocalSystem ACE grants full
      control, so the actor and the witness owner are the same subject and the
      witness is NOT independent of the rollback it is meant to detect;
    * neither the actor nor the daemon may OWN the witness: ownership carries
      implicit WRITE_DAC/WRITE_OWNER regardless of the DACL text, which is how
      a "read-only" descriptor becomes writable one ACL edit later;
    * the daemon's grant must stay inside its own append/read ceiling.

    What this cannot see, and does not claim: a principal holding
    SeBackupPrivilege/SeRestorePrivilege can open with backup semantics and be
    granted write and DELETE outside the DACL (MS-FSA 2.1.5.1 phase 4),
    SeTakeOwnershipPrivilege can seize ownership, and an offline volume edit or
    backup restore rewrites both objects at once.  A changed descriptor or file
    identity can be detected at bind, but a matched in-place rollback need not
    change either.  Independence against it requires a separate trust domain;
    merely adding another file under the same principal is insufficient.
    """
    rows = _normalized_ace_rows(aces)
    actor = _require_sid(actor_user_sid, "actor_user_sid")
    daemon = _require_sid(daemon_service_sid, "daemon_service_sid")
    owner = _require_sid(witness_owner_sid, "witness_owner_sid")
    if kind not in ("file", "directory"):
        _fail("RECEIPT_LEDGER_PLAN_INVALID", "witness kind must be file or directory")
    ceiling = WITNESS_ACTOR_ACCESS if kind == "file" else DAEMON_DIR_ACCESS
    actor_grant = _half_grant(rows, frozenset({actor}))
    daemon_grant = _half_grant(rows, frozenset({daemon}))
    problems = []
    if actor == owner:
        problems.append("ACTOR_OWNS_WITNESS")
    if daemon == owner:
        problems.append("DAEMON_OWNS_WITNESS")
    if actor == daemon:
        problems.append("ACTOR_AND_DAEMON_SAME_PRINCIPAL")
    if actor_grant & ~ceiling:
        problems.append("ACTOR_GRANT_WIDER_THAN_READ_ONLY_" + hex(actor_grant & ~ceiling))
    daemon_ceiling = DAEMON_FILE_ACCESS if kind == "file" else DAEMON_DIR_ACCESS
    if daemon_grant & ~daemon_ceiling:
        problems.append("DAEMON_GRANT_WIDER_THAN_APPEND_READ_"
                        + hex(daemon_grant & ~daemon_ceiling))
    return {"ok": not problems, "problems": tuple(problems),
            "actor_grant": actor_grant, "daemon_grant": daemon_grant,
            "read_only_ceiling": ceiling}


def _witness_policy_allows(verdict: Mapping[str, Any], *, actor_user_sid: str,
                           witness_owner_sid: str) -> bool:
    """Permit the pinned SYSTEM installer only as a stated OS trust root.

    The unrestricted original LocalSystem installer can rewrite both local
    objects, so this mode is *not* independent of SYSTEM or a privileged
    administrator.  It protects the separate restricted SID3 daemon, whose
    effective rights are independently measured by the ledger at bind and on
    each operation.  Non-SYSTEM actors must retain the stronger independence
    proof; this exception is not an arbitrary caller-selected mode.
    """
    if verdict.get("ok") is True:
        return True
    if (_require_sid(actor_user_sid, "actor_user_sid") != LOCAL_SYSTEM_SID
            or _require_sid(witness_owner_sid, "witness_owner_sid") != LOCAL_SYSTEM_SID):
        return False
    problems = verdict.get("problems")
    return isinstance(problems, tuple) and bool(problems) and all(
        problem == "ACTOR_OWNS_WITNESS" or problem.startswith("ACTOR_GRANT_WIDER_THAN_READ_ONLY_")
        for problem in problems)


@dataclasses.dataclass(frozen=True)
class ReceiptStorePlan:
    """Profile-pinned identity and security plan for one receipt-store object."""

    schema: str
    store_path: str
    parent_path: str
    file_name: str
    expected_file_id: int
    expected_parent_file_id: int
    volume_serial: int
    expected_owner_sid: str
    file_sddl: str
    parent_sddl: str
    expected_file_sd_sha256: str
    expected_parent_sd_sha256: str
    witness_parent_path: str
    witness_file_name: str
    witness_path: str
    witness_volume_serial: int
    expected_witness_parent_file_id: int
    expected_witness_file_id: int
    witness_parent_sddl: str
    witness_file_sddl: str
    expected_witness_parent_sd_sha256: str
    expected_witness_sd_sha256: str
    witness_owner_sid: str
    primary_service_sid: str
    actor_user_sid: str
    primary_plan_sha256: str
    intent_sha256: "str | None"

    def __post_init__(self) -> None:
        if self.schema != PLAN_SCHEMA:
            _fail("RECEIPT_LEDGER_PLAN_INVALID", "receipt store plan schema required")
        for field in ("store_path", "parent_path", "file_name",
                      "witness_parent_path", "witness_path", "witness_file_name"):
            value = getattr(self, field)
            if (not isinstance(value, str) or len(value) < 4 or len(value) > 32_766
                    or any(character in value for character in '<>"|?*')):
                _fail("RECEIPT_LEDGER_PLAN_INVALID", field + " must be a clean absolute NT path")
            # A colon is legal exactly once, as the drive separator of the pinned
            # C: volume.  Anywhere else it names an alternate data stream of the
            # object (a second, unpin-able data stream is not the ledger) or a
            # device namespace, and a single name never carries one at all.
            if ":" in value:
                drive_colon = field != "file_name" and value[1:2] == ":" and ":" not in value[2:]
                if not drive_colon:
                    _fail("RECEIPT_LEDGER_PLAN_INVALID",
                          field + " may carry only the C: drive colon; alternate data streams "
                          "and device namespaces are never the pinned ledger object")
        if (not self.store_path.startswith("C:\\") or not self.parent_path.startswith("C:\\")
                or self.file_name != ntpath.basename(self.store_path)):
            _fail("RECEIPT_LEDGER_PLAN_INVALID", "the store path must be an absolute local NT path")
        if ntpath.normcase(ntpath.join(self.parent_path, self.file_name)) != ntpath.normcase(self.store_path):
            _fail("RECEIPT_LEDGER_PLAN_INVALID", "store_path must be parent_path joined with file_name")
        if (not self.witness_path.startswith("C:\\")
                or self.witness_file_name != ntpath.basename(self.witness_path)):
            _fail("RECEIPT_LEDGER_PLAN_INVALID", "the witness path must be an absolute local NT path")
        if (ntpath.normcase(ntpath.join(self.witness_parent_path, self.witness_file_name))
                != ntpath.normcase(self.witness_path)):
            _fail("RECEIPT_LEDGER_PLAN_INVALID",
                  "witness_path must be witness_parent_path joined with witness_file_name")
        for outer, inner in ((self.parent_path, self.witness_parent_path),
                              (self.witness_parent_path, self.parent_path)):
            if ntpath.normcase(inner).startswith(ntpath.normcase(outer) + ntpath.sep):
                _fail("RECEIPT_LEDGER_PLAN_INVALID",
                      "neither ledger namespace may sit inside the other: the witness must be "
                      "outside the reach of every principal the store lane exposes")
        if ntpath.normcase(self.witness_parent_path) == ntpath.normcase(self.parent_path):
            _fail("RECEIPT_LEDGER_PLAN_INVALID",
                  "the witness parent must be a separate directory from the store parent")
        _require_int(self.expected_file_id, "expected_file_id")
        _require_int(self.expected_parent_file_id, "expected_parent_file_id")
        _require_int(self.volume_serial, "volume_serial")
        _require_int(self.witness_volume_serial, "witness_volume_serial")
        _require_int(self.expected_witness_parent_file_id, "expected_witness_parent_file_id")
        _require_int(self.expected_witness_file_id, "expected_witness_file_id")
        owner = _require_sid(self.expected_owner_sid, "expected_owner_sid")
        daemon = _require_sid(self.primary_service_sid, "primary_service_sid")
        actor = _require_sid(self.actor_user_sid, "actor_user_sid")
        if owner != actor:
            _fail("RECEIPT_LEDGER_PLAN_INVALID", "the store creator/owner pin must be the pinned actor")
        if daemon == LOCAL_SYSTEM_SID:
            _fail("RECEIPT_LEDGER_PLAN_INVALID",
                  "the SID3 primary service identity cannot be LocalSystem's user SID")
        if daemon == actor:
            _fail("RECEIPT_LEDGER_PLAN_INVALID", "SID3 and the Bootstrap actor must be distinct principals")
        _require_sha(self.expected_file_sd_sha256, "expected_file_sd_sha256")
        _require_sha(self.expected_parent_sd_sha256, "expected_parent_sd_sha256")
        _require_sha(self.expected_witness_parent_sd_sha256, "expected_witness_parent_sd_sha256")
        _require_sha(self.expected_witness_sd_sha256, "expected_witness_sd_sha256")
        if _require_sid(self.witness_owner_sid, "witness_owner_sid") != LOCAL_SYSTEM_SID:
            _fail("RECEIPT_LEDGER_PLAN_INVALID",
                  "the witness objects are pinned to LocalSystem ownership: a witness owned "
                  "by the store's full-control principal would be under that principal and "
                  "could never anchor anti-replay against it")
        _require_sha(self.primary_plan_sha256, "primary_plan_sha256")
        if self.intent_sha256 is not None:
            _require_sha(self.intent_sha256, "intent_sha256")
        if self.file_sddl != store_file_sddl(daemon_service_sid=self.primary_service_sid,
                                             actor_user_sid=self.actor_user_sid):
            _fail("RECEIPT_LEDGER_PLAN_INVALID",
                  "the store file DACL plan must grant SID3 exactly append/read, the actor and "
                  "LocalSystem full access, protected and nothing else")
        if self.parent_sddl != store_parent_sddl(daemon_service_sid=self.primary_service_sid,
                                                 actor_user_sid=self.actor_user_sid):
            _fail("RECEIPT_LEDGER_PLAN_INVALID",
                  "the parent DACL plan must grant SID3 exactly traverse/read-attributes/"
                  "read-control, never add-file/add-subdirectory/delete-child, protected and nothing else")
        if self.witness_file_sddl != witness_file_sddl(daemon_service_sid=self.primary_service_sid,
                                                       actor_user_sid=self.actor_user_sid):
            _fail("RECEIPT_LEDGER_PLAN_INVALID",
                  "the witness file DACL plan must grant the daemon exactly append/read, the "
                  "actor only read, LocalSystem full access, protected and nothing else")
        if self.witness_parent_sddl != witness_parent_sddl(daemon_service_sid=self.primary_service_sid,
                                                           actor_user_sid=self.actor_user_sid):
            _fail("RECEIPT_LEDGER_PLAN_INVALID",
                  "the witness parent DACL plan must grant traverse/read only, never any "
                  "child mutation, protected and nothing else")
        # Re-derive the DACL model. SYSTEM as the exact original installer is
        # the explicit trust-root exception; its scope is never advertised as
        # independent of SYSTEM. A broadened daemon grant is always refused.
        for witness_sddl, witness_kind in ((self.witness_file_sddl, "file"),
                                           (self.witness_parent_sddl, "directory")):
            verdict = witness_independence(
                expected_ace_rows(witness_sddl), actor_user_sid=self.actor_user_sid,
                daemon_service_sid=self.primary_service_sid,
                witness_owner_sid=self.witness_owner_sid, kind=witness_kind)
            if not _witness_policy_allows(verdict, actor_user_sid=self.actor_user_sid,
                                          witness_owner_sid=self.witness_owner_sid):
                _fail("RECEIPT_LEDGER_WITNESS_NOT_INDEPENDENT",
                      "the witness " + witness_kind + " is not independent of the pinned "
                      "principals (" + ",".join(verdict["problems"]) + "): the high-water it "
                      "records would be writable by the very principal a rollback would come "
                      "from, so this store refuses to operate rather than claim anti-replay "
                      "protection it does not have")

    @property
    def witness_protection_scope(self) -> str:
        return ("RESTRICTED_DAEMON_SYSTEM_TRUSTED"
                if self.actor_user_sid.casefold() == LOCAL_SYSTEM_SID
                else "RESTRICTED_DAEMON_ACTOR_DACL_ONLY")

    def store_sha256(self) -> str:
        return canonical_sha256(dataclasses.asdict(self))

    @classmethod
    def from_provisioning(cls, completion: Mapping[str, Any], *, primary_plan_sha256: str,
                          intent_sha256: "str | None" = None) -> "ReceiptStorePlan":
        if not isinstance(completion, Mapping) or completion.get("schema") != PROVISION_SCHEMA:
            _fail("RECEIPT_LEDGER_PLAN_INVALID", "a provisioning completion record is required")
        return cls(PLAN_SCHEMA, completion["store_path"], completion["parent_path"],
                   completion["file_name"], completion["expected_file_id"],
                   completion["expected_parent_file_id"], completion["volume_serial"],
                   completion["expected_owner_sid"], completion["file_sddl"],
                   completion["parent_sddl"], completion["expected_file_sd_sha256"],
                   completion["expected_parent_sd_sha256"],
                   completion["witness_parent_path"], completion["witness_file_name"],
                   completion["witness_path"], completion["witness_volume_serial"],
                   completion["expected_witness_parent_file_id"],
                   completion["expected_witness_file_id"], completion["witness_parent_sddl"],
                   completion["witness_file_sddl"],
                   completion["expected_witness_parent_sd_sha256"],
                   completion["expected_witness_sd_sha256"], completion["witness_owner_sid"],
                   completion["primary_service_sid"],
                   completion["actor_user_sid"], primary_plan_sha256, intent_sha256)



# ---------------------------------------------------------------------------
# Install-lane provisioning: one CREATE_NEW under the already-sealed parent,
# the sealed file DACL applied at creation time, and a completion record whose
# identity/descriptor pins become ReceiptStorePlan fields in the config CORE.
# The daemon lane never creates or repairs anything.
# ---------------------------------------------------------------------------


def _kind_guard(ident: Mapping[str, Any], *, directory: bool) -> None:
    attributes = _require_int(ident.get("attributes"), "attributes")
    reparse = bool(attributes & FILE_ATTRIBUTE_REPARSE_POINT)
    is_directory = bool(attributes & FILE_ATTRIBUTE_DIRECTORY)
    if reparse:
        _fail("RECEIPT_LEDGER_OBJECT_DRIFT", "reparse/junction objects are never the receipt store")
    if is_directory != directory:
        _fail("RECEIPT_LEDGER_OBJECT_DRIFT", "the store namespace object kind differs from the plan")


def _final_path_guard(actual: Any, expected: str, what: str) -> None:
    if not isinstance(actual, str) or not actual:
        _fail("RECEIPT_LEDGER_OBJECT_DRIFT", what + " final path could not be read")
    value = actual[4:] if actual.startswith("\\\\?\\") else actual
    if ntpath.normcase(ntpath.normpath(value)) != ntpath.normcase(ntpath.normpath(expected)):
        _fail("RECEIPT_LEDGER_OBJECT_DRIFT",
              "the retained HANDLE of the " + what + " does not resolve to the pinned path")


def _security_guard(security: Mapping[str, Any], *, expected_sd_sha256: str,
                    expected_rows: tuple, owner_actor: str, what: str,
                    actor_user_sid: str) -> None:
    if not isinstance(security, Mapping):
        _fail("RECEIPT_LEDGER_DACL_UNREADABLE", what + " security read is malformed")
    raw_sd = security.get("raw_sd")
    if type(raw_sd) is not bytes:
        _fail("RECEIPT_LEDGER_DACL_UNREADABLE", what + " raw security descriptor was not read")
    if canonical_security_descriptor_sha256(raw_sd) != expected_sd_sha256:
        _fail("RECEIPT_LEDGER_SECURITY_DESCRIPTOR_MISMATCH",
              "the live " + what + " security descriptor differs from the pinned digest; "
              "a widened or altered DACL is refused rather than re-admitted")
    if str(security.get("owner_sid", "")).casefold() != owner_actor:
        _fail("RECEIPT_LEDGER_SECURITY_DESCRIPTOR_MISMATCH",
              "the " + what + " owner is not the pinned original creator")
    if not aces_match_expected(security.get("aces"), expected_rows, actor_user_sid=actor_user_sid):
        _fail("RECEIPT_LEDGER_SECURITY_DESCRIPTOR_MISMATCH",
              "the live " + what + " DACL ACE rows differ from the sealed plan")


def _retain_unproven_close(native: Any, handle: Any, what: str) -> "ReceiptStoreError | None":
    """Attempt one close of one retained HANDLE; never retry, never drop it.

    A failed CloseHandle proves nothing about the object: the handle may still
    be open, and the sharing pins the design relies on may still be held.  The
    raw handle value is therefore recorded on the backend's unproven log (the
    same one-effect ledger used for unproven allocations and child handles) so
    reconciliation sees it, and an UNKNOWN error carrying the close failure is
    returned for the caller to raise - but only when it would not mask a
    provisioning refusal that is already the decision.
    """
    try:
        native.close(handle)
        return None
    except BaseException as error:
        log = getattr(native, "unproven_native_allocations", None)
        if isinstance(log, list):
            log.append({"handle": int(handle), "what": "unconfirmed " + what + " close"})
        refusal = ReceiptStoreError(
            "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
            "the " + what + " creation HANDLE close is unproven; the raw handle is "
            "retained for reconciliation and the close is never retried")
        refusal.__cause__ = error
        return refusal


def provision_receipt_store(*, native: Any, parent_path: str, file_name: str,
                            witness_parent_path: str, witness_file_name: str,
                            daemon_service_sid: str, actor_user_sid: str) -> dict:
    """Create the receipt-store object and its separately pinned witness.

    The parent directory must already carry exactly store_parent_sddl; a
    pre-existing, unsealed or foreign object is refused and never adopted.
    The witness is provisioned in the SAME pass as a second sealed object in a
    SEPARATE sealed directory: witness_parent_path must be neither the store
    parent nor inside either namespace, its own directory and file are created
    CREATE_NEW, sealed to the witness DACLs, and BOTH witness objects are pinned
    to LocalSystem ownership through retained creation HANDLEs. A non-SYSTEM
    actor's DACL grant is read-only; SYSTEM is explicitly trusted. The completion record's pins are what the config CORE
    publishes.  Nothing here is retryable: after any create effect a failure
    is left for the install lane to reconcile.
    """
    if (not isinstance(file_name, str) or not file_name or ntpath.basename(file_name) != file_name
            or len(file_name) > 255 or any(character in file_name for character in '<>:"|?*')):
        _fail("RECEIPT_LEDGER_PROVISION_INVALID", "file_name must be a clean single NT name")
    if (not isinstance(witness_file_name, str) or not witness_file_name
            or ntpath.basename(witness_file_name) != witness_file_name
            or len(witness_file_name) > 255
            or any(character in witness_file_name for character in '<>:"|?*')):
        _fail("RECEIPT_LEDGER_PROVISION_INVALID",
              "witness_file_name must be a clean single NT name")
    if (not isinstance(parent_path, str) or not isinstance(witness_parent_path, str)
            or ntpath.normcase(witness_parent_path) == ntpath.normcase(parent_path)
            or ntpath.normcase(witness_parent_path).startswith(ntpath.normcase(parent_path) + ntpath.sep)
            or ntpath.normcase(parent_path).startswith(ntpath.normcase(witness_parent_path) + ntpath.sep)):
        _fail("RECEIPT_LEDGER_PROVISION_INVALID",
              "the witness directory must be a separate sealed namespace: neither ledger "
              "namespace may sit inside the other")
    daemon = _require_sid(daemon_service_sid, "daemon_service_sid")
    actor = _require_sid(actor_user_sid, "actor_user_sid")
    if daemon == LOCAL_SYSTEM_SID or daemon == actor:
        _fail("RECEIPT_LEDGER_PROVISION_INVALID",
              "the daemon SID3 and elevated installer must be distinct, and the SID3 is not SYSTEM")
    parent_sddl = store_parent_sddl(daemon_service_sid=daemon_service_sid, actor_user_sid=actor_user_sid)
    file_sddl = store_file_sddl(daemon_service_sid=daemon_service_sid, actor_user_sid=actor_user_sid)
    # Both created objects are born under this protected descriptor (SECURITY_
    # ATTRIBUTES for the file creates, OBJECT_ATTRIBUTES for the directory), so
    # neither ever exists under an inherited DEFAULT DACL during the
    # create -> SetSecurityInfo -> read-back window.
    creation_sddl = initial_creation_sddl(actor_user_sid=actor_user_sid)
    parent_rows = expected_ace_rows(parent_sddl)
    file_rows = expected_ace_rows(file_sddl)
    store_path = ntpath.join(parent_path, file_name)
    witness_parent_sddl_text = witness_parent_sddl(daemon_service_sid=daemon_service_sid,
                                                   actor_user_sid=actor_user_sid)
    witness_file_sddl_text = witness_file_sddl(daemon_service_sid=daemon_service_sid,
                                               actor_user_sid=actor_user_sid)
    witness_parent_rows = expected_ace_rows(witness_parent_sddl_text)
    witness_file_rows = expected_ace_rows(witness_file_sddl_text)
    witness_path = ntpath.join(witness_parent_path, witness_file_name)
    # The provisioning lane is the one caller that legitimately needs the
    # parent's write class (it is about to create a child), so it does not take
    # the pin share; the daemon lane's later open does, and that is what locks
    # the namespace for the ledger's lifetime.
    dir_handle = native.open_directory(parent_path, PARENT_PROVISION_SHARE)
    child_handle = None
    try:
        parent_ident = native.identity(dir_handle)
        _kind_guard(parent_ident, directory=True)
        _final_path_guard(native.final_path(dir_handle), parent_path, "parent directory")
        parent_security = native.security(dir_handle)
        if not aces_match_expected(parent_security["aces"], parent_rows, actor_user_sid=actor):
            _fail("RECEIPT_LEDGER_PROVISION_PARENT_NOT_SEALED",
                  "the receipt-store parent directory does not carry the exact sealed parent DACL; "
                  "the store is never created under an unsealed or different namespace")
        parent_owner = str(parent_security.get("owner_sid", "")).casefold()
        # The plan pins expected_owner_sid to exactly the actor (ReceiptStorePlan
        # refuses any other owner), and the daemon's bind enforces that owner on
        # BOTH the parent and the file through _security_guard.  Accepting a
        # LocalSystem-owned parent here would provision a store the daemon can
        # never bind, splitting one security rule across two lanes.  The rule is
        # therefore enforced once, identically, at provision time: the sealed
        # namespace belongs to the pinned Bootstrap actor who created it.
        if parent_owner != actor:
            _fail("RECEIPT_LEDGER_PROVISION_PARENT_NOT_SEALED",
                  "the receipt-store parent is not owned by the pinned Bootstrap "
                  "actor; the same actor-owner pin the daemon enforces at bind "
                  "must already hold before anything is created")
        child_handle = native.create_child(parent_path, file_name,
                                           creation_sddl=creation_sddl)
        native.set_dacl(child_handle, file_sddl)
        file_security = native.security(child_handle)
        if not aces_match_expected(file_security["aces"], file_rows, actor_user_sid=actor):
            _fail("RECEIPT_LEDGER_PROVISION_DACL_READBACK",
                  "the created store object does not read back the sealed file DACL")
        file_owner = str(file_security.get("owner_sid", "")).casefold()
        if file_owner != actor:
            _fail("RECEIPT_LEDGER_PROVISION_OWNER_MISMATCH",
                  "the store creator is not the pinned Bootstrap actor; the original-creator pin "
                  "is established only at creation")
        file_ident = native.identity(child_handle)
        _kind_guard(file_ident, directory=False)
        if _require_int(file_ident.get("links"), "links") != 1:
            _fail("RECEIPT_LEDGER_PROVISION_LINKED", "hardlinked store objects are refused")
        if file_ident.get("size") != 0:
            _fail("RECEIPT_LEDGER_PROVISION_NOT_EMPTY", "a CREATE_NEW store object must be empty")
        _final_path_guard(native.final_path(child_handle), store_path, "store file")
        # The witness pair is created only after the store object is fully
        # proven, and every witness handle is closed exactly once below; any
        # witness failure after the store create leaves the store object in
        # place for the install lane to reconcile, never silently removed.
        witness_parent_parent = ntpath.dirname(witness_parent_path)
        if not witness_parent_parent or witness_parent_parent == witness_parent_path:
            _fail("RECEIPT_LEDGER_PROVISION_INVALID",
                  "the witness directory must itself name an existing parent namespace")
        witness_dir_handle = native.create_child_directory(
            witness_parent_parent, ntpath.basename(witness_parent_path), actor_user_sid=actor_user_sid)
        witness_file_handle = None
        try:
            # The witness FILE is created BEFORE the witness directory is sealed,
            # on purpose.  A create inside a directory is gated by an AccessCheck
            # of FILE_ADD_SUBDIRECTORY against that directory's descriptor
            # (MS-FSA 2.1.5.1.1), and the sealed witness DACL deliberately grants
            # the provisioning actor NO child-add right at all - so after the seal
            # the very principal that provisions can no longer create the witness
            # object, and creating it later would fail with ERROR_ACCESS_DENIED on
            # real Windows.  The file is created while the brand-new directory
            # still carries its protected SYSTEM/actor-only creation DACL; both
            # objects are then sealed and owner-pinned through their retained
            # creation HANDLEs. The directory HANDLE is obtained atomically at
            # share 0 and no untrusted inherited ACE can mutate its namespace
            # during the create-to-seal interval; the witness FILE is created
            # with its own protected SYSTEM/actor birth descriptor, so it too
            # is never openable for attribute-class rights under a default DACL
            # before its seal lands.
            witness_file_handle = native.create_child(witness_parent_path, witness_file_name,
                                                      creation_sddl=creation_sddl)
            native.set_dacl(witness_file_handle, witness_file_sddl_text)
            native.set_owner(witness_file_handle, LOCAL_SYSTEM_SID)
            witness_security = native.security(witness_file_handle)
            if not aces_match_expected(witness_security["aces"], witness_file_rows, actor_user_sid=actor):
                _fail("RECEIPT_LEDGER_PROVISION_DACL_READBACK",
                      "the created witness object does not read back the sealed witness DACL")
            if str(witness_security.get("owner_sid", "")).casefold() != LOCAL_SYSTEM_SID:
                _fail("RECEIPT_LEDGER_PROVISION_OWNER_MISMATCH",
                      "the witness object is not pinned to LocalSystem ownership")
            witness_ident = native.identity(witness_file_handle)
            _kind_guard(witness_ident, directory=False)
            if _require_int(witness_ident.get("links"), "links") != 1:
                _fail("RECEIPT_LEDGER_PROVISION_LINKED", "hardlinked witness objects are refused")
            if witness_ident.get("size") != 0:
                _fail("RECEIPT_LEDGER_PROVISION_NOT_EMPTY", "a CREATE_NEW witness object must be empty")
            _final_path_guard(native.final_path(witness_file_handle), witness_path, "witness file")
            # Only now is the namespace itself sealed: after this point no
            # principal but LocalSystem can add, remove or replace a child of the
            # witness directory, and the daemon's own pins keep it that way.
            native.set_dacl(witness_dir_handle, witness_parent_sddl_text)
            native.set_owner(witness_dir_handle, LOCAL_SYSTEM_SID)
            witness_parent_security = native.security(witness_dir_handle)
            if not aces_match_expected(witness_parent_security["aces"], witness_parent_rows, actor_user_sid=actor):
                _fail("RECEIPT_LEDGER_PROVISION_DACL_READBACK",
                      "the created witness directory does not read back the sealed witness "
                      "parent DACL")
            if str(witness_parent_security.get("owner_sid", "")).casefold() != LOCAL_SYSTEM_SID:
                _fail("RECEIPT_LEDGER_PROVISION_OWNER_MISMATCH",
                      "the witness directory is not pinned to LocalSystem ownership")
            witness_parent_ident = native.identity(witness_dir_handle)
            _kind_guard(witness_parent_ident, directory=True)
            _final_path_guard(native.final_path(witness_dir_handle), witness_parent_path,
                              "witness parent directory")
        finally:
            close_failures = []
            if witness_file_handle is not None:
                failure = _retain_unproven_close(native, witness_file_handle, "witness file")
                if failure is not None:
                    close_failures.append(failure)
            failure = _retain_unproven_close(native, witness_dir_handle, "witness parent directory")
            if failure is not None:
                close_failures.append(failure)
            # sys.exc_info reports a refusal the try body is already
            # propagating; that refusal is the decision and must not be masked.
            # The unproven HANDLEs are recorded either way, and no close is
            # ever retried here.
            if close_failures and sys.exc_info()[0] is None:
                raise close_failures[0]
        completion = {
            "schema": PROVISION_SCHEMA,
            "store_path": store_path,
            "parent_path": parent_path,
            "file_name": file_name,
            "expected_file_id": int(file_ident["file_id"]),
            "expected_parent_file_id": int(parent_ident["file_id"]),
            "volume_serial": int(file_ident["volume_serial"]),
            "expected_owner_sid": file_owner,
            "file_sddl": file_sddl,
            "parent_sddl": parent_sddl,
            "expected_file_sd_sha256": canonical_security_descriptor_sha256(file_security["raw_sd"]),
            "expected_parent_sd_sha256": canonical_security_descriptor_sha256(parent_security["raw_sd"]),
            "witness_parent_path": witness_parent_path,
            "witness_file_name": witness_file_name,
            "witness_path": witness_path,
            "witness_volume_serial": int(witness_ident["volume_serial"]),
            "expected_witness_parent_file_id": int(witness_parent_ident["file_id"]),
            "expected_witness_file_id": int(witness_ident["file_id"]),
            "witness_parent_sddl": witness_parent_sddl_text,
            "witness_file_sddl": witness_file_sddl_text,
            "expected_witness_parent_sd_sha256": canonical_security_descriptor_sha256(
                witness_parent_security["raw_sd"]),
            "expected_witness_sd_sha256": canonical_security_descriptor_sha256(
                witness_security["raw_sd"]),
            "witness_owner_sid": LOCAL_SYSTEM_SID,
            "primary_service_sid": daemon,
            "actor_user_sid": actor,
        }
        return completion
    finally:
        close_failures = []
        if child_handle is not None:
            failure = _retain_unproven_close(native, child_handle, "store file")
            if failure is not None:
                close_failures.append(failure)
        failure = _retain_unproven_close(native, dir_handle, "receipt-store parent directory")
        if failure is not None:
            close_failures.append(failure)
        if close_failures and sys.exc_info()[0] is None:
            raise close_failures[0]



# ---------------------------------------------------------------------------
# The append-only chain.  Each entry binds the original signed receipt, the
# sink record digest, the plan store pin and the previous entry, so any
# omission, reorder, replay or torn tail breaks verification on read.  The
# chain is the durable authority: it is re-read through the retained HANDLE
# for every decision, never from a cached dict or a daemon-writable SQLite.
# ---------------------------------------------------------------------------

ENTRY_FIELDS = frozenset({"schema", "seq", "store_binding_sha256", "phase",
                          "receipt_sha256", "signature_sha256", "source_apply_receipt_sha256",
                          "intent_sha256", "primary_plan_sha256", "record_sha256",
                          "prev_chain_sha256", "chain_sha256"})
RECORD_FIELDS = frozenset({"schema", "phase", "receipt_sha256", "receipt_schema",
                           "source_apply_receipt_sha256", "intent_sha256", "primary_plan_sha256",
                           "primary_service_name", "primary_service_sid", "broker_service_name",
                           "broker_service_sid", "owner_pid", "owner_birth_filetime_hex",
                           "owner_image", "owner_token_user_sid", "daemon_pid",
                           "daemon_birth_filetime_hex", "daemon_image",
                           "verification_key_sha256", "session_binding_sha256"})
TRANSFER_FIELDS = frozenset({"request_id", "phase", "intent_sha256", "primary_plan_sha256",
                             "receipt_sha256", "source_apply_receipt_sha256", "document",
                             "signature", "request_sha256", "token"})
_FILETIME_HEX = re.compile(r"\A[0-9a-f]{16}\Z")


def _strict_json_object(raw: bytes) -> dict:
    def pairs(items):
        document = {}
        for key, value in items:
            if key in document:
                _fail("RECEIPT_LEDGER_CHAIN_UNKNOWN", "duplicate JSON key in a ledger entry")
            document[key] = value
        return document

    def reject_constant(_text):
        _fail("RECEIPT_LEDGER_CHAIN_UNKNOWN", "a non-finite JSON constant is not accepted")

    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs,
                              parse_constant=reject_constant)
    except ReceiptStoreError:
        raise
    except (UnicodeDecodeError, ValueError):
        _fail("RECEIPT_LEDGER_CHAIN_UNKNOWN", "ledger entry body is not strict closed JSON")
    if not isinstance(document, dict):
        _fail("RECEIPT_LEDGER_CHAIN_UNKNOWN", "ledger entry body is not an object")
    return document


def _chain_digest(previous_chain: str, entry_sha256: str) -> str:
    return hashlib.sha256((ENTRY_SCHEMA + "|chain|" + previous_chain + "|"
                           + entry_sha256).encode("utf-8")).hexdigest()


def _entry_frame(entry: Mapping[str, Any]) -> bytes:
    body = json.dumps(entry, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(body) > MAX_ENTRY_BYTES:
        _fail("RECEIPT_LEDGER_ENTRY_TOO_LARGE", "a ledger entry exceeds the bounded size")
    return len(body).to_bytes(4, "big") + body


WITNESS_ENTRY_FIELDS = frozenset({"schema", "seq", "store_binding_sha256",
                                  "store_entry_count", "store_size",
                                  "store_tail_chain_sha256", "prev_witness_chain_sha256",
                                  "witness_chain_sha256"})


def _witness_digest(previous_chain: str, entry_sha256: str) -> str:
    return hashlib.sha256((WITNESS_ENTRY_SCHEMA + "|chain|" + previous_chain + "|"
                           + entry_sha256).encode("utf-8")).hexdigest()


def _witness_frame(entry: Mapping[str, Any]) -> bytes:
    body = json.dumps(entry, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(body) > MAX_ENTRY_BYTES:
        _fail("RECEIPT_LEDGER_ENTRY_TOO_LARGE", "a witness entry exceeds the bounded size")
    return len(body).to_bytes(4, "big") + body


# A failed close keeps the remaining original pins and their native backend
# reachable until process exit. An unproven CloseHandle is never retried.
_RETAINED_UNKNOWN_LEDGER_CLOSES: list = []
# A startup read/chain failure after binding must not discard the original
# handles just because __init__ cannot return the half-constructed instance.
_RETAINED_UNKNOWN_LEDGER_STARTUPS: list = []


class CompanionReceiptLedger:
    """One pinned append-only object as the durable single-use ledger.

    Construction proves: the authority and plan agree, this process is the
    restricted SID3 service token, and the opened parent/file HANDLEs resolve
    to the pinned original objects with the pinned security descriptors and
    an effective append/read-only grant under BOTH halves of the restricted
    access check.  Every commit re-proves the objects, re-reads and re-verifies
    the whole chain, appends exactly one framed entry with a single append-
    only WriteFile, flushes, and read-backs through the same HANDLEs.  The
    first ambiguous I/O, tamper or chain error fences the instance as
    RECOVERY_REQUIRED forever: no repair, truncation, replay or in-process
    retry exists here; a restarted daemon recovers state only by reading the
    same object again.
    """

    def __init__(self, *, native: Any, identity_api: Any, authority: Any, plan: Any):
        for primitive in ("open_directory", "open_file", "close", "identity", "final_path",
                          "security", "granted_access", "write_append", "flush", "read"):
            if not callable(getattr(native, primitive, None)):
                _fail("RECEIPT_LEDGER_NATIVE_MISSING",
                      "the native seam lacks the " + primitive + " primitive")
        if identity_api is None:
            _fail("RECEIPT_LEDGER_SELF_IDENTITY_UNPROVEN",
                  "the ledger requires the proven identity API to verify its own restricted token")
        if not isinstance(authority, TrustedChannelAuthority):
            _fail("RECEIPT_LEDGER_AUTHORITY_MISSING",
                  "a production ledger requires the daemon's trusted channel authority; without "
                  "the install-session verification key this daemon stays fail closed")
        if not isinstance(plan, ReceiptStorePlan):
            _fail("RECEIPT_LEDGER_PLAN_INVALID", "a pinned ReceiptStorePlan is required")
        if plan.primary_service_sid.casefold() != authority.primary_service_sid:
            _fail("RECEIPT_LEDGER_PLAN_MISMATCH", "the plan SID3 differs from the trusted authority")
        if plan.actor_user_sid.casefold() != authority.actor_user_sid:
            _fail("RECEIPT_LEDGER_PLAN_MISMATCH", "the plan actor differs from the trusted authority")
        if (authority.expected_plan_sha256 is not None
                and plan.primary_plan_sha256 != authority.expected_plan_sha256):
            _fail("RECEIPT_LEDGER_PLAN_MISMATCH", "the plan digest differs from the pinned session")
        if (authority.expected_intent_sha256 is not None
                and plan.intent_sha256 != authority.expected_intent_sha256):
            _fail("RECEIPT_LEDGER_PLAN_MISMATCH", "the intent digest differs from the pinned session")
        self.native = native
        self.plan = plan
        self.authority = authority
        self._identity = identity_api
        self._lock = threading.Lock()
        self._fence = None
        self._closed = False
        self._close_failure = None
        self._startup_failure = None
        self._dir_handle = None
        self._file_handle = None
        self._witness_dir_handle = None
        self._witness_file_handle = None
        self._size = 0
        self._entries: list = []
        self._token = self._measure_self()
        try:
            self._bind()
            self._entries = self._read_chain()
            self._witness_pairing(self._entries, self._read_witness_chain())
            self._policy_view(self._entries)
        except BaseException as exc:
            handles = (self._file_handle, self._dir_handle,
                       self._witness_file_handle, self._witness_dir_handle)
            if any(handle is not None for handle in handles) and self._close_failure is None:
                self._fence_now("RECEIPT_LEDGER_STARTUP_UNKNOWN")
                self._startup_failure = exc
                _RETAINED_UNKNOWN_LEDGER_STARTUPS.append(self)
            raise

    @property
    def fence(self) -> "str | None":
        return self._fence

    def _measure_self(self) -> dict:
        api = self._identity
        try:
            pid = api.current_process_id()
            row = api.process_identity(pid)
        except BaseException as exc:
            raise ReceiptStoreError("RECEIPT_LEDGER_SELF_IDENTITY_UNPROVEN",
                                    "the daemon process identity could not be measured") from exc
        user = str(row.get("token_user_sid", "")).casefold()
        groups = row.get("token_group_sids")
        enabled = row.get("token_enabled_group_sids")
        restricted = row.get("token_restricted_sids")
        if user != LOCAL_SYSTEM_SID:
            _fail("RECEIPT_LEDGER_SELF_IDENTITY_UNPROVEN", "the ledger process TokenUser is not LocalSystem")
        if row.get("session_id") != SESSION_ZERO:
            _fail("RECEIPT_LEDGER_SELF_IDENTITY_UNPROVEN",
                  "the ledger must run in the services session as the SID3 service")
        if row.get("token_restricted_sids_read") is not True:
            _fail("RECEIPT_LEDGER_SELF_IDENTITY_UNPROVEN",
                  "TOKEN_RESTRICTED_SIDS was not read; an unreadable list is not proof of a "
                  "restricted (sid_type 3) token")
        if (not isinstance(groups, list) or not groups
                or any(not isinstance(item, str) or not _SID.fullmatch(item.upper()) for item in groups)):
            _fail("RECEIPT_LEDGER_SELF_IDENTITY_UNPROVEN", "TOKEN_GROUPS were not a non-empty list")
        if (row.get("token_group_attributes_read") is not True or not isinstance(enabled, list)
                or any(not isinstance(item, str) or item.casefold() not in
                       [group.casefold() for group in groups] for item in enabled)):
            _fail("RECEIPT_LEDGER_SELF_IDENTITY_UNPROVEN",
                  "enabled TOKEN_GROUPS and their attributes were not measured consistently")
        daemon = self.plan.primary_service_sid
        if daemon not in [str(item).casefold() for item in enabled]:
            _fail("RECEIPT_LEDGER_SELF_IDENTITY_UNPROVEN",
                  "this process token does not carry the enabled pinned SID3 service SID")
        if (not isinstance(restricted, list) or not restricted
                or any(not isinstance(item, str) or not _SID.fullmatch(item.upper()) for item in restricted)):
            _fail("RECEIPT_LEDGER_SELF_IDENTITY_UNPROVEN",
                  "the daemon token carries no restricted SIDs; only a sid_type 3 restricted "
                  "token has append/read-only effective access")
        restricted_folded = [str(item).casefold() for item in restricted]
        if daemon not in restricted_folded or WRITE_RESTRICTED_SID not in restricted_folded:
            _fail("RECEIPT_LEDGER_SELF_IDENTITY_UNPROVEN",
                  "the service SID or write-restricted SID is absent from TOKEN_RESTRICTED_SIDS")
        return {"user": user, "groups": [str(item) for item in enabled],
                "restricted": [str(item) for item in restricted]}

    def _guard(self) -> None:
        if self._closed:
            _fail("RECEIPT_LEDGER_CLOSED",
                  "this ledger instance is closed; a restarted daemon constructs a new one by "
                  "re-reading the pinned object")
        if self._fence is not None:
            _fail(self._fence,
                  "the ledger is fenced as RECOVERY_REQUIRED after " + self._fence
                  + "; nothing may be repaired, replayed or retried in-process")

    def _fence_now(self, code: str) -> None:
        if self._fence is None:
            self._fence = code

    def _release_handles(self) -> "BaseException | None":
        for attribute in ("_file_handle", "_dir_handle",
                          "_witness_file_handle", "_witness_dir_handle"):
            handle = getattr(self, attribute)
            if handle is not None:
                try:
                    self.native.close(handle)
                except BaseException as exc:
                    self._fence_now("RECEIPT_LEDGER_CLOSE_UNKNOWN")
                    self._closed = True
                    self._close_failure = exc
                    _RETAINED_UNKNOWN_LEDGER_CLOSES.append(self)
                    return exc
                setattr(self, attribute, None)
        return None

    def _bind(self) -> None:
        # The two pins sit on different streams, so the sharing algorithm never
        # compares them against each other: the parent pin's denied write and
        # delete share classes cannot block the daemon's own child open, and the
        # component open the path walk makes carries share-read, which the
        # parent pin allows.  A foreign writer or delete-pending HANDLE on
        # either stream aborts the bind instead of being co-scheduled, which is
        # the fail-closed reading of the bidirectional check.  The witness pins
        # are bound in the same pass: a ledger that cannot hold its witness is
        # never usable, because its anti-replay decision would rest on one side
        # only; every bind failure releases every pin that was opened.
        try:
            dir_handle = self.native.open_directory(self.plan.parent_path)
        except BaseException as exc:
            raise ReceiptStoreError("RECEIPT_LEDGER_IO_UNKNOWN",
                                    "the pinned parent directory could not be opened with the "
                                    "proven append/read identity; nothing is decided") from exc
        self._dir_handle = dir_handle
        try:
            self._file_handle = self.native.open_file(self.plan.parent_path,
                                                      self.plan.file_name)
            self._witness_dir_handle = self.native.open_directory(self.plan.witness_parent_path)
            self._witness_file_handle = self.native.open_file(self.plan.witness_parent_path,
                                                              self.plan.witness_file_name)
        except BaseException as exc:
            self._release_handles()
            raise ReceiptStoreError("RECEIPT_LEDGER_IO_UNKNOWN",
                                    "a pinned store or witness HANDLE could not be opened; the "
                                    "ledger refuses to decide with half a durable pair") from exc
        try:
            self._verify_bound()
        except BaseException:
            self._release_handles()
            raise

    def _granted_access_guard(self, what: str, handle: Any, ceiling: int) -> None:
        """Compare each retained HANDLE's actual GRANTED access with the sealed model.

        Share-mode exclusivity, the append/read ceiling and the claim that a
        HANDLE is even visible to the sharing check are all statements about
        GrantedAccess (MS-FSA 2.1.5.12.1 returns exactly that value), not about
        the mask handed to CreateFileW.  A backup-intent open for a token that
        carries SeRestorePrivilege is granted DELETE and write access outside
        the DACL (MS-FSA 2.1.5.1 phase 4), so asking for a narrow mask does not
        prove a narrow grant.  A divergent grant is refused; an unreadable grant
        is an unknown that fences the instance rather than an assumption.
        """
        try:
            granted = self.native.granted_access(handle)
        except ReceiptStoreError:
            self._fence_now("RECEIPT_LEDGER_GRANTED_ACCESS_UNKNOWN")
            raise
        except BaseException as exc:
            self._fence_now("RECEIPT_LEDGER_GRANTED_ACCESS_UNKNOWN")
            raise ReceiptStoreError(
                "RECEIPT_LEDGER_GRANTED_ACCESS_UNKNOWN",
                "the granted access of the retained " + what + " HANDLE could not be read, so "
                "the ledger cannot state what it holds and decides nothing") from exc
        if type(granted) is not int:
            _fail("RECEIPT_LEDGER_GRANTED_ACCESS_UNKNOWN",
                  "the granted access of the retained " + what + " HANDLE was not an access mask")
        if granted != ceiling:
            _fail("RECEIPT_LEDGER_GRANTED_ACCESS_MISMATCH",
                  "the retained " + what + " HANDLE is granted " + hex(granted) + " rather than "
                  "the sealed " + hex(ceiling) + "; share-mode and effective-access claims are "
                  "made only about the grant actually held")

    def _verify_bound(self, expected_size: "int | None" = None) -> None:
        plan = self.plan
        if self._dir_handle is None or self._file_handle is None:
            _fail("RECEIPT_LEDGER_CLOSED", "the pinned HANDLEs are not held")
        self._granted_access_guard("store file", self._file_handle, GRANTED_FILE_ACCESS)
        self._granted_access_guard("parent directory", self._dir_handle, GRANTED_DIR_ACCESS)
        parent_rows = expected_ace_rows(plan.parent_sddl)
        file_rows = expected_ace_rows(plan.file_sddl)
        parent_security = self.native.security(self._dir_handle)
        _security_guard(parent_security, expected_sd_sha256=plan.expected_parent_sd_sha256,
                        expected_rows=parent_rows,
                        owner_actor=plan.expected_owner_sid.casefold(), what="parent directory",
                        actor_user_sid=plan.actor_user_sid)
        parent_identity = self.native.identity(self._dir_handle)
        _kind_guard(parent_identity, directory=True)
        if (int(parent_identity["file_id"]) != plan.expected_parent_file_id
                or int(parent_identity["volume_serial"]) != plan.volume_serial):
            _fail("RECEIPT_LEDGER_OBJECT_DRIFT",
                  "the parent HANDLE resolves to a different object than the pinned namespace")
        _final_path_guard(self.native.final_path(self._dir_handle), plan.parent_path, "parent directory")
        parent_access = evaluate_effective_access(
            parent_security["aces"], token_user_sid=self._token["user"],
            token_group_sids=self._token["groups"], token_restricted_sids=self._token["restricted"],
            daemon_service_sid=plan.primary_service_sid, kind="directory")
        if not parent_access["ok"]:
            _fail("RECEIPT_LEDGER_ACCESS_MODEL_REFUSED",
                  "the restricted-token effective access on the store parent is not the sealed "
                  "traverse/read-only model: " + ",".join(parent_access["problems"]))
        file_security = self.native.security(self._file_handle)
        _security_guard(file_security, expected_sd_sha256=plan.expected_file_sd_sha256,
                        expected_rows=file_rows,
                        owner_actor=plan.expected_owner_sid.casefold(), what="store file",
                        actor_user_sid=plan.actor_user_sid)
        file_identity = self.native.identity(self._file_handle)
        _kind_guard(file_identity, directory=False)
        if int(file_identity["links"]) != 1:
            _fail("RECEIPT_LEDGER_OBJECT_DRIFT",
                  "a hardlinked store object can share content with another name and is refused")
        if (int(file_identity["file_id"]) != plan.expected_file_id
                or int(file_identity["volume_serial"]) != plan.volume_serial):
            _fail("RECEIPT_LEDGER_OBJECT_DRIFT",
                  "the store HANDLE resolves to a different object than the pinned original; a "
                  "swapped or replaced path is never adopted")
        _final_path_guard(self.native.final_path(self._file_handle), plan.store_path, "store file")
        file_access = evaluate_effective_access(
            file_security["aces"], token_user_sid=self._token["user"],
            token_group_sids=self._token["groups"], token_restricted_sids=self._token["restricted"],
            daemon_service_sid=plan.primary_service_sid, kind="file")
        if not file_access["ok"]:
            _fail("RECEIPT_LEDGER_ACCESS_MODEL_REFUSED",
                  "the restricted-token effective access on the store file is not exactly "
                  "append/read: " + ",".join(file_access["problems"]))
        if self._witness_dir_handle is None or self._witness_file_handle is None:
            _fail("RECEIPT_LEDGER_CLOSED", "the pinned witness HANDLEs are not held")
        self._granted_access_guard("witness file", self._witness_file_handle,
                                   GRANTED_FILE_ACCESS)
        self._granted_access_guard("witness parent directory", self._witness_dir_handle,
                                   GRANTED_DIR_ACCESS)
        witness_parent_security = self.native.security(self._witness_dir_handle)
        _security_guard(witness_parent_security,
                        expected_sd_sha256=plan.expected_witness_parent_sd_sha256,
                        expected_rows=expected_ace_rows(plan.witness_parent_sddl),
                        owner_actor=plan.witness_owner_sid.casefold(),
                        what="witness parent directory", actor_user_sid=plan.actor_user_sid)
        witness_parent_identity = self.native.identity(self._witness_dir_handle)
        _kind_guard(witness_parent_identity, directory=True)
        if (int(witness_parent_identity["file_id"]) != plan.expected_witness_parent_file_id
                or int(witness_parent_identity["volume_serial"]) != plan.witness_volume_serial):
            _fail("RECEIPT_LEDGER_OBJECT_DRIFT",
                  "the witness parent HANDLE resolves to a different object than the pinned "
                  "witness namespace; a swapped or replaced witness is never adopted")
        _final_path_guard(self.native.final_path(self._witness_dir_handle),
                          plan.witness_parent_path, "witness parent directory")
        witness_parent_access = evaluate_effective_access(
            witness_parent_security["aces"], token_user_sid=self._token["user"],
            token_group_sids=self._token["groups"],
            token_restricted_sids=self._token["restricted"],
            daemon_service_sid=plan.primary_service_sid, kind="directory")
        if not witness_parent_access["ok"]:
            _fail("RECEIPT_LEDGER_ACCESS_MODEL_REFUSED",
                  "the restricted-token effective access on the witness parent is not the "
                  "sealed traverse/read-only model: " + ",".join(witness_parent_access["problems"]))
        witness_security = self.native.security(self._witness_file_handle)
        _security_guard(witness_security, expected_sd_sha256=plan.expected_witness_sd_sha256,
                        expected_rows=expected_ace_rows(plan.witness_file_sddl),
                        owner_actor=plan.witness_owner_sid.casefold(), what="witness file",
                        actor_user_sid=plan.actor_user_sid)
        witness_identity = self.native.identity(self._witness_file_handle)
        _kind_guard(witness_identity, directory=False)
        if int(witness_identity["links"]) != 1:
            _fail("RECEIPT_LEDGER_OBJECT_DRIFT",
                  "a hardlinked witness object can share content with another name and is refused")
        if (int(witness_identity["file_id"]) != plan.expected_witness_file_id
                or int(witness_identity["volume_serial"]) != plan.witness_volume_serial):
            _fail("RECEIPT_LEDGER_OBJECT_DRIFT",
                  "the witness HANDLE resolves to a different object than the pinned witness")
        _final_path_guard(self.native.final_path(self._witness_file_handle), plan.witness_path,
                          "witness file")
        witness_access = evaluate_effective_access(
            witness_security["aces"], token_user_sid=self._token["user"],
            token_group_sids=self._token["groups"],
            token_restricted_sids=self._token["restricted"],
            daemon_service_sid=plan.primary_service_sid, kind="file")
        if not witness_access["ok"]:
            _fail("RECEIPT_LEDGER_ACCESS_MODEL_REFUSED",
                  "the restricted-token effective access on the witness file is not exactly "
                  "append/read: " + ",".join(witness_access["problems"]))
        # Re-derive the plan's scoped policy from LIVE witness descriptors.
        # The SYSTEM installer is explicitly trusted; its ability to modify
        # both objects is not described as independent or as detected.
        for live_rows, live_kind, live_owner in (
                (witness_parent_security["aces"], "directory", plan.witness_owner_sid),
                (witness_security["aces"], "file", plan.witness_owner_sid)):
            live_verdict = witness_independence(
                live_rows, actor_user_sid=plan.actor_user_sid,
                daemon_service_sid=plan.primary_service_sid,
                witness_owner_sid=live_owner, kind=live_kind)
            if not _witness_policy_allows(live_verdict, actor_user_sid=plan.actor_user_sid,
                                          witness_owner_sid=live_owner):
                self._fence_now("RECEIPT_LEDGER_WITNESS_NOT_INDEPENDENT")
                _fail("RECEIPT_LEDGER_WITNESS_NOT_INDEPENDENT",
                      "the live witness " + live_kind + " is not independent of the pinned "
                      "principals (" + ",".join(live_verdict["problems"]) + "); the ledger "
                      "fences instead of deciding anti-replay from a witness the actor could "
                      "move")
        size = int(file_identity["size"])
        if size > MAX_LEDGER_BYTES:
            _fail("RECEIPT_LEDGER_CHAIN_UNKNOWN", "the ledger exceeds the bounded size")
        if expected_size is not None and size != expected_size:
            _fail("RECEIPT_LEDGER_OBJECT_DRIFT",
                  "the pinned object size changed within this session: a same-object truncation "
                  "or side write is refused rather than adopted")
        self._size = size


    def _read_chain(self) -> list:
        size = self._size
        if size == 0:
            return []
        try:
            data = self.native.read(self._file_handle, size)
        except BaseException as exc:
            raise ReceiptStoreError("RECEIPT_LEDGER_IO_UNKNOWN",
                                    "the pinned ledger object could not be read back") from exc
        if len(data) != size:
            _fail("RECEIPT_LEDGER_CHAIN_UNKNOWN",
                  "the pinned ledger read returned an unexpected length")
        entries: list = []
        position = 0
        previous_chain = GENESIS_CHAIN
        while position < size:
            if size - position < 4:
                _fail("RECEIPT_LEDGER_CHAIN_UNKNOWN",
                      "the ledger ends in a torn length prefix: a partial write exists at the "
                      "tail; nothing is repaired and the state is RECOVERY_REQUIRED")
            length = int.from_bytes(data[position:position + 4], "big")
            if not 0 < length <= MAX_ENTRY_BYTES or position + 4 + length > size:
                _fail("RECEIPT_LEDGER_CHAIN_UNKNOWN",
                      "the ledger tail is truncated, extended or size-invalid: RECOVERY_REQUIRED")
            entry = _strict_json_object(data[position + 4:position + 4 + length])
            if set(entry) != set(ENTRY_FIELDS) or entry["schema"] != ENTRY_SCHEMA:
                _fail("RECEIPT_LEDGER_CHAIN_UNKNOWN", "a ledger entry is outside the closed schema")
            if entry["seq"] != len(entries) + 1 or type(entry["seq"]) is not int:
                _fail("RECEIPT_LEDGER_CHAIN_UNKNOWN",
                      "ledger sequence numbers are not contiguous: entries are missing or reordered")
            if entry["store_binding_sha256"] != self.plan.store_sha256():
                _fail("RECEIPT_LEDGER_CHAIN_UNKNOWN",
                      "a ledger entry is not bound to this pinned store plan")
            if entry["phase"] not in ("APPLY", "RESTORE"):
                _fail("RECEIPT_LEDGER_CHAIN_UNKNOWN", "ledger phase is outside the closed set")
            for field in ("receipt_sha256", "signature_sha256", "intent_sha256",
                          "primary_plan_sha256", "record_sha256", "prev_chain_sha256",
                          "chain_sha256"):
                _require_sha(entry[field], field)
            if entry["phase"] == "APPLY":
                if entry["source_apply_receipt_sha256"] is not None:
                    _fail("RECEIPT_LEDGER_CHAIN_UNKNOWN", "an APPLY entry cannot carry an APPLY link")
            else:
                _require_sha(entry["source_apply_receipt_sha256"], "source_apply_receipt_sha256")
            if entry["prev_chain_sha256"] != previous_chain:
                _fail("RECEIPT_LEDGER_CHAIN_UNKNOWN",
                      "the ledger hash chain is broken at entry " + str(entry["seq"]))
            core = {key: value for key, value in entry.items() if key != "chain_sha256"}
            if entry["chain_sha256"] != _chain_digest(previous_chain, canonical_sha256(core)):
                _fail("RECEIPT_LEDGER_CHAIN_UNKNOWN",
                      "the ledger entry digest does not recompute: tampering is refused")
            entries.append(entry)
            previous_chain = entry["chain_sha256"]
            position += 4 + length
        return entries

    def _read_witness_chain(self) -> list:
        """Read the independent witness chain through its retained HANDLE.

        The witness is the store's high-water record: every entry binds the
        exact store state (entry count, byte size, tail chain digest) that was
        durable when the witness append landed, chained to the previous
        witness entry.  A witness that no longer verifies, or no longer matches
        its own pins, is a RECOVERY_REQUIRED condition: the durable pair is
        unproven and no consumed receipt may be re-decided from one side.
        """
        size = int(self.native.identity(self._witness_file_handle)["size"])
        if size > MAX_WITNESS_BYTES:
            _fail("RECEIPT_LEDGER_WITNESS_CHAIN_UNKNOWN", "the witness exceeds the bounded size")
        if size == 0:
            return []
        try:
            data = self.native.read(self._witness_file_handle, size)
        except BaseException as exc:
            raise ReceiptStoreError("RECEIPT_LEDGER_IO_UNKNOWN",
                                    "the pinned witness object could not be read back") from exc
        if len(data) != size:
            _fail("RECEIPT_LEDGER_WITNESS_CHAIN_UNKNOWN",
                  "the pinned witness read returned an unexpected length")
        rows: list = []
        position = 0
        previous_chain = WITNESS_GENESIS
        while position < size:
            if size - position < 4:
                _fail("RECEIPT_LEDGER_WITNESS_CHAIN_UNKNOWN",
                      "the witness ends in a torn length prefix: RECOVERY_REQUIRED")
            length = int.from_bytes(data[position:position + 4], "big")
            if not 0 < length <= MAX_ENTRY_BYTES or position + 4 + length > size:
                _fail("RECEIPT_LEDGER_WITNESS_CHAIN_UNKNOWN",
                      "the witness tail is truncated, extended or size-invalid")
            entry = _strict_json_object(data[position + 4:position + 4 + length])
            if set(entry) != set(WITNESS_ENTRY_FIELDS) or entry["schema"] != WITNESS_ENTRY_SCHEMA:
                _fail("RECEIPT_LEDGER_WITNESS_CHAIN_UNKNOWN",
                      "a witness entry is outside the closed schema")
            if type(entry["seq"]) is not int or entry["seq"] != len(rows) + 1:
                _fail("RECEIPT_LEDGER_WITNESS_CHAIN_UNKNOWN",
                      "witness sequence numbers are not contiguous: witness entries are "
                      "missing, reordered or the witness was shortened")
            if entry["store_binding_sha256"] != self.plan.store_sha256():
                _fail("RECEIPT_LEDGER_WITNESS_CHAIN_UNKNOWN",
                      "a witness entry is not bound to this pinned store plan")
            for field in ("store_entry_count", "store_size"):
                if type(entry[field]) is not int or entry[field] < 0:
                    _fail("RECEIPT_LEDGER_WITNESS_CHAIN_UNKNOWN",
                          field + " must be a non-negative integer")
            if entry["store_entry_count"] == 0:
                if entry["store_tail_chain_sha256"] != GENESIS_CHAIN:
                    _fail("RECEIPT_LEDGER_WITNESS_CHAIN_UNKNOWN",
                          "an empty-store witness state must name the genesis chain")
            else:
                _require_sha(entry["store_tail_chain_sha256"], "store_tail_chain_sha256")
            for field in ("prev_witness_chain_sha256", "witness_chain_sha256"):
                _require_sha(entry[field], field)
            if entry["prev_witness_chain_sha256"] != previous_chain:
                _fail("RECEIPT_LEDGER_WITNESS_CHAIN_UNKNOWN",
                      "the witness hash chain is broken at witness entry " + str(entry["seq"]))
            core = {key: value for key, value in entry.items()
                    if key != "witness_chain_sha256"}
            if entry["witness_chain_sha256"] != _witness_digest(
                    previous_chain, canonical_sha256(core)):
                _fail("RECEIPT_LEDGER_WITNESS_CHAIN_UNKNOWN",
                      "the witness entry digest does not recompute: witness tampering is refused")
            rows.append(entry)
            previous_chain = entry["witness_chain_sha256"]
            position += 4 + length
        return rows

    def _witness_pairing(self, entries: list, witness_rows: list) -> None:
        """Store high-water and witness high-water must agree EXACTLY, else UNKNOWN.

        Every disagreement is RECOVERY_REQUIRED with safe_retry=false, in both
        directions, and none of them is repaired automatically:

        * store behind the witness - the valid-prefix truncation the chain alone
          cannot see, or a witness that is ahead of anything the store can show.
        * store ahead of the witness - the durable pair of the last commit never
          landed (crash between the store append and the witness append, an
          unknown WriteFile, a failed FlushFileBuffers, an ambiguous native
          result).  The pair is unproven, so this ledger does not serve: not for
          that receipt, and not for any OTHER receipt either.  Advancing the
          witness from a later commit would be an automatic repair that launders
          an ambiguous crash into a normal-looking history, which is exactly what
          this ledger exists to refuse.  Reconciliation is an out-of-band act by
          the install lane against its own durable state, never a write here.
        * a gap larger than one row - two half-landed commits are impossible from
          one process (the first one fences its instance), so the witness itself
          lost rows.
        """
        tail = entries[-1]["chain_sha256"] if entries else GENESIS_CHAIN
        state = (len(entries), self._size, tail)
        if not witness_rows:
            if state == (0, 0, GENESIS_CHAIN):
                return
            if len(entries) == 1:
                _fail("RECEIPT_LEDGER_WITNESS_UNCONFIRMED_COMMIT",
                      "the store holds one commit that a fresh witness never confirmed: the "
                      "durable pair of that commit is unproven, so no receipt - that one or "
                      "any other - may be decided from this pair until the install lane "
                      "reconciles it out of band")
            _fail("RECEIPT_LEDGER_WITNESS_STALE",
                  "the store carries committed entries a fresh witness never confirmed by "
                  "more than one commit: the witness itself lost rows, which is "
                  "RECOVERY_REQUIRED and no consumed receipt may be re-decided from the "
                  "store alone")
        last = witness_rows[-1]
        last_state = (last["store_entry_count"], last["store_size"],
                      last["store_tail_chain_sha256"])
        if state == last_state:
            return
        earlier = {(row["store_entry_count"], row["store_size"],
                    row["store_tail_chain_sha256"]) for row in witness_rows[:-1]}
        if state in earlier:
            _fail("RECEIPT_LEDGER_WITNESS_ROLLBACK",
                  "the pinned store was shortened to an older witness-confirmed chain state "
                  "while no ledger was bound: the independent witness high-water refuses the "
                  "rollback; the ledger stays RECOVERY_REQUIRED and a consumed receipt "
                  "never becomes committable again")
        if state[0] < last["store_entry_count"]:
            _fail("RECEIPT_LEDGER_WITNESS_ROLLBACK",
                  "the pinned store is shorter than the witness high-water and matches no "
                  "confirmed state: rollback or replacement is refused, nothing replays")
        if state[0] > last["store_entry_count"] + 1:
            _fail("RECEIPT_LEDGER_WITNESS_ROLLBACK",
                  "the witness chain is shorter than the store by more than one commit: the "
                  "witness itself was shortened, which is RECOVERY_REQUIRED")
        if (state[0] == last["store_entry_count"] + 1
                and entries[last["store_entry_count"] - 1]["chain_sha256"]
                == last["store_tail_chain_sha256"]):
            _fail("RECEIPT_LEDGER_WITNESS_UNCONFIRMED_COMMIT",
                  "the store is exactly one commit ahead of its witness: that commit's "
                  "durable pair is unproven (crash, unknown WriteFile, failed flush or an "
                  "ambiguous native result), so this ledger refuses every transfer - "
                  "including a different receipt - rather than advance the witness and "
                  "present an ambiguous history as confirmed")
        _fail("RECEIPT_LEDGER_WITNESS_MISMATCH",
              "the store chain state matches no witness state: divergence between the two "
              "halves of the durable pair is refused")

    def _policy_view(self, entries: list) -> dict:
        consumed: set = set()
        apply_by_intent: dict = {}
        restored: set = set()
        for entry in entries:
            receipt = entry["receipt_sha256"]
            intent = entry["intent_sha256"]
            if receipt in consumed:
                _fail("RECEIPT_LEDGER_CHAIN_POLICY_VIOLATION",
                      "the pinned chain already contains this receipt digest")
            consumed.add(receipt)
            if entry["phase"] == "APPLY":
                if intent in apply_by_intent:
                    _fail("RECEIPT_LEDGER_CHAIN_POLICY_VIOLATION",
                          "the pinned chain already contains an APPLY for this intent")
                apply_by_intent[intent] = receipt
            else:
                if intent in restored:
                    _fail("RECEIPT_LEDGER_CHAIN_POLICY_VIOLATION",
                          "the pinned chain already contains a RESTORE for this intent")
                restored.add(intent)
                if apply_by_intent.get(intent) != entry["source_apply_receipt_sha256"]:
                    _fail("RECEIPT_LEDGER_CHAIN_POLICY_VIOLATION",
                          "a RESTORE in the pinned chain does not chain to this intent's APPLY")
        return {"consumed": consumed, "apply_by_intent": apply_by_intent, "restored": restored}

    def _validate_envelope(self, transfer: Any) -> dict:
        if not isinstance(transfer, dict) or set(transfer) != set(TRANSFER_FIELDS):
            _fail("RECEIPT_LEDGER_ENVELOPE_INVALID", "the transfer envelope fields are not closed")
        if transfer["phase"] not in ("APPLY", "RESTORE"):
            _fail("RECEIPT_LEDGER_ENVELOPE_INVALID", "the transfer phase is outside the closed set")
        for field in ("intent_sha256", "primary_plan_sha256", "receipt_sha256",
                      "request_sha256", "token"):
            _require_sha(transfer[field], field)
        source = transfer["source_apply_receipt_sha256"]
        if source is not None:
            _require_sha(source, "source_apply_receipt_sha256")
        signature = transfer["signature"]
        if (not isinstance(signature, str) or len(signature) != 128
                or any(character not in "0123456789abcdef" for character in signature)):
            _fail("RECEIPT_LEDGER_ENVELOPE_INVALID", "the receipt signature must be 64 raw hex bytes")
        document = transfer["document"]
        if not isinstance(document, dict):
            _fail("RECEIPT_LEDGER_ENVELOPE_INVALID", "the transfer document must be an object")
        if (document.get("intent_sha256") != transfer["intent_sha256"]
                or document.get("primary_plan_sha256") != transfer["primary_plan_sha256"]
                or document.get("receipt_sha256") != transfer["receipt_sha256"]):
            _fail("RECEIPT_LEDGER_ENVELOPE_INVALID",
                  "the envelope differs from the document it carries")
        if transfer["primary_plan_sha256"] != self.plan.primary_plan_sha256:
            _fail("RECEIPT_LEDGER_PLAN_MISMATCH", "the transfer plan differs from the pinned store plan")
        if self.plan.intent_sha256 is not None and transfer["intent_sha256"] != self.plan.intent_sha256:
            _fail("RECEIPT_LEDGER_PLAN_MISMATCH", "the transfer intent differs from the pinned session")
        from ._windows_bootstrap_companion_receipts import APPLY_SCHEMA, RESTORE_SCHEMA
        expected_schema = APPLY_SCHEMA if transfer["phase"] == "APPLY" else RESTORE_SCHEMA
        if document.get("schema") != expected_schema:
            _fail("RECEIPT_LEDGER_ENVELOPE_INVALID",
                  "the receipt schema differs from the transfer phase")
        from . import _windows_scm_broker_sid as leaf
        try:
            leaf.validate_companion_receipt_document(
                document,
                broker_service_name=self.authority.broker_service_name,
                broker_service_sid=self.authority.broker_service_sid,
                broker_binary_path=self.authority.broker_binary_path,
                broker_binary_sha256=self.authority.broker_binary_sha256,
                broker_service_security_sha256=self.authority.broker_service_security_sha256,
                primary_service_name=self.authority.primary_service_name,
                primary_service_sid=self.authority.primary_service_sid)
        except ExecutionContractError as exc:
            raise ReceiptStoreError("RECEIPT_LEDGER_RECEIPT_DOCUMENT_INVALID",
                                    "the pinned leaf validator refused the receipt document: "
                                    + str(exc)) from exc
        # The trust anchor is only ever the authority's install-session verification
        # key.  A caller may supply signature bytes; they are verified, never trusted.
        message = transfer_sign_message(receipt_sha256=transfer["receipt_sha256"],
                                        intent_sha256=transfer["intent_sha256"],
                                        primary_plan_sha256=transfer["primary_plan_sha256"])
        if not ed25519_verify(self.authority.verification_key(), bytes.fromhex(signature), message):
            _fail("RECEIPT_LEDGER_SIGNATURE_INVALID",
                  "the receipt signature does not verify under the pinned install-session key; "
                  "a body digest or a supplied key is never authority")
        return dict(transfer)

    def _validate_record(self, transfer: dict, record: Any) -> dict:
        if not isinstance(record, dict):
            _fail("RECEIPT_LEDGER_RECORD_INVALID", "the sink record must be an object")
        if set(record) != set(RECORD_FIELDS) | {"record_sha256"}:
            _fail("RECEIPT_LEDGER_RECORD_INVALID", "the sink record fields are not closed")
        if record["schema"] != CHANNEL_RECORD_SCHEMA:
            _fail("RECEIPT_LEDGER_RECORD_INVALID", "the sink record schema differs from the channel")
        if record["phase"] != transfer["phase"]:
            _fail("RECEIPT_LEDGER_RECORD_INVALID", "the record phase differs from the transfer")
        for field in ("receipt_sha256", "intent_sha256", "primary_plan_sha256",
                      "verification_key_sha256", "session_binding_sha256"):
            _require_sha(record[field], field)
        source = record["source_apply_receipt_sha256"]
        if source is not None:
            _require_sha(source, "source_apply_receipt_sha256")
        if (record["receipt_sha256"] != transfer["receipt_sha256"]
                or record["intent_sha256"] != transfer["intent_sha256"]
                or record["primary_plan_sha256"] != transfer["primary_plan_sha256"]
                or record["source_apply_receipt_sha256"] != transfer["source_apply_receipt_sha256"]):
            _fail("RECEIPT_LEDGER_RECORD_INVALID", "the record differs from the verified transfer")
        if record["receipt_schema"] != transfer["document"]["schema"]:
            _fail("RECEIPT_LEDGER_RECORD_INVALID", "the record receipt schema differs from the document")
        authority = self.authority
        if (record["primary_service_name"] != authority.primary_service_name
                or record["broker_service_name"] != authority.broker_service_name
                or str(record["primary_service_sid"]).casefold() != authority.primary_service_sid
                or str(record["broker_service_sid"]).casefold() != authority.broker_service_sid):
            _fail("RECEIPT_LEDGER_RECORD_INVALID",
                  "the record service identities differ from the trusted authority")
        expected_key_sha = hashlib.sha256(authority.verification_key()).hexdigest()
        if record["verification_key_sha256"] != expected_key_sha:
            _fail("RECEIPT_LEDGER_RECORD_INVALID",
                  "the record verification-key digest differs from the pinned key")
        for field in ("owner_pid", "daemon_pid"):
            _require_int(record[field], field, minimum=1)
        for field in ("owner_birth_filetime_hex", "daemon_birth_filetime_hex"):
            if not isinstance(record[field], str) or not _FILETIME_HEX.fullmatch(record[field]):
                _fail("RECEIPT_LEDGER_RECORD_INVALID",
                      field + " must be a raw 100ns creation FILETIME in 16 lowercase hex digits")
        for field in ("owner_image", "daemon_image"):
            if not isinstance(record[field], str) or not 0 < len(record[field]) <= 32_768:
                _fail("RECEIPT_LEDGER_RECORD_INVALID", field + " must be a bounded image path")
        _require_sid(record["owner_token_user_sid"], "owner_token_user_sid")
        # Shape is not identity.  The sink only ever records the transport-
        # authenticated peer after _bind_actor forced that peer to be the pinned
        # original Bootstrap process instance; the durable store must reproduce
        # the SAME conclusion against the authority pins rather than accept any
        # well-shaped owner.  A re-framed record carrying another live process's
        # PID/birth (or a different actor/image pairing) stays refused even when
        # its own digest recomputes.
        if (record["owner_pid"] != authority.installer_pid
                or record["owner_birth_filetime_hex"] != authority.installer_birth_filetime_hex):
            _fail("RECEIPT_LEDGER_RECORD_INVALID",
                  "the record owner is not the exact trusted original Bootstrap "
                  "process instance pinned in the authority")
        if str(record["owner_token_user_sid"]).casefold() != authority.actor_user_sid:
            _fail("RECEIPT_LEDGER_RECORD_INVALID",
                  "the record owner TokenUser differs from the pinned Bootstrap actor")
        if ntpath.normcase(record["owner_image"]) != ntpath.normcase(authority.installer_image_path):
            _fail("RECEIPT_LEDGER_RECORD_INVALID",
                  "the record owner image differs from the pinned installer image path")
        body = {key: value for key, value in record.items() if key != "record_sha256"}
        if record["record_sha256"] != canonical_sha256(body):
            _fail("RECEIPT_LEDGER_RECORD_INVALID", "the record digest does not recompute")
        return dict(record)

    def _pairing_decision(self, envelope: dict, view: dict) -> None:
        receipt = envelope["receipt_sha256"]
        intent = envelope["intent_sha256"]
        if receipt in view["consumed"]:
            _fail("RECEIPT_LEDGER_RECEIPT_REPLAY",
                  "this receipt is durably consumed in the pinned ledger; a second "
                  "presentation stays refused across every restart, with no automatic retry")
        if envelope["phase"] == "APPLY":
            if intent in view["apply_by_intent"]:
                _fail("RECEIPT_LEDGER_INTENT_APPLY_REPLAY",
                      "an APPLY for this intent is already durable in the pinned ledger")
        else:
            if intent in view["restored"]:
                _fail("RECEIPT_LEDGER_RESTORE_REPLAY",
                      "a RESTORE for this intent is already durable in the pinned ledger")
            if view["apply_by_intent"].get(intent) != envelope["source_apply_receipt_sha256"]:
                _fail("RECEIPT_LEDGER_RESTORE_WITHOUT_APPLY",
                      "a RESTORE must chain to the APPLY this ledger durably accepted for "
                      "this intent; a missing APPLY is never fabricated")

    def check(self, transfer: Any) -> dict:
        """Read-only pairing decision for the sink's pre-ACK refusal path.

        commit() re-runs this decision authoritatively under the same lock;
        check() exists so a durable refusal (replay, missing APPLY) keeps the
        sink's clean REFUSED/UNKNOWN classification instead of surfacing as a
        commit fault.  It writes nothing and fences nothing.
        """
        with self._lock:
            self._guard()
            envelope = self._validate_envelope(transfer)
            try:
                self._verify_bound()
                entries = self._read_chain()
                self._witness_pairing(entries, self._read_witness_chain())
                view = self._policy_view(entries)
            except ReceiptStoreError as exc:
                self._fence_now(getattr(exc, "code", "RECEIPT_LEDGER_CHAIN_UNKNOWN"))
                raise
            self._pairing_decision(envelope, view)
            return {"ledger_valid": True, "entry_count": len(entries),
                    "tail_chain_sha256": entries[-1]["chain_sha256"] if entries
                    else GENESIS_CHAIN}

    def commit(self, transfer: Any, record: Any) -> dict:
        """Check and append in one durable decision; returns the verified record.

        This is the sink integration point: the in-memory replay/pairing checks
        and the record commit are replaced by this single call.  A clean
        refusal (already-consumed receipt, missing APPLY, second RESTORE) keeps
        the ledger usable and raises with safe_retry=false; any object, chain
        or I/O ambiguity fences the instance as RECOVERY_REQUIRED forever.
        """
        with self._lock:
            self._guard()
            envelope = self._validate_envelope(transfer)
            record_body = self._validate_record(envelope, record)
            try:
                self._verify_bound(self._size)
                entries = self._read_chain()
                witness_rows = self._read_witness_chain()
                self._witness_pairing(entries, witness_rows)
                view = self._policy_view(entries)
            except ReceiptStoreError as exc:
                self._fence_now(getattr(exc, "code", "RECEIPT_LEDGER_CHAIN_UNKNOWN"))
                raise
            self._pairing_decision(envelope, view)
            receipt = envelope["receipt_sha256"]
            intent = envelope["intent_sha256"]
            previous_chain = entries[-1]["chain_sha256"] if entries else GENESIS_CHAIN
            entry = {"schema": ENTRY_SCHEMA, "seq": len(entries) + 1,
                     "store_binding_sha256": self.plan.store_sha256(),
                     "phase": envelope["phase"], "receipt_sha256": receipt,
                     "signature_sha256": hashlib.sha256(
                         bytes.fromhex(envelope["signature"])).hexdigest(),
                     "source_apply_receipt_sha256": envelope["source_apply_receipt_sha256"],
                     "intent_sha256": intent,
                     "primary_plan_sha256": envelope["primary_plan_sha256"],
                     "record_sha256": record_body["record_sha256"],
                     "prev_chain_sha256": previous_chain}
            entry["chain_sha256"] = _chain_digest(previous_chain, canonical_sha256(entry))
            frame = _entry_frame(entry)
            previous_size = self._size
            try:
                written = self.native.write_append(self._file_handle, frame)
            except BaseException as exc:
                # The bytes may or may not have reached the object: the only
                # honest statement is UNKNOWN, fenced, never retried.
                self._fence_now("RECEIPT_LEDGER_APPEND_UNKNOWN")
                raise ReceiptStoreError(
                    "RECEIPT_LEDGER_APPEND_UNKNOWN",
                    "the append outcome is unknown: the entry may or may not have landed; the "
                    "ledger is fenced and reconciliation must re-read the object after restart") from exc
            if type(written) is not int or written != len(frame):
                self._fence_now("RECEIPT_LEDGER_APPEND_UNKNOWN")
                _fail("RECEIPT_LEDGER_APPEND_UNKNOWN",
                      "the append wrote an unexpected byte count: the tail is partially proven "
                      "and the ledger is fenced")
            try:
                self.native.flush(self._file_handle)
            except BaseException as exc:
                self._fence_now("RECEIPT_LEDGER_FLUSH_UNKNOWN")
                raise ReceiptStoreError(
                    "RECEIPT_LEDGER_FLUSH_UNKNOWN",
                    "FlushFileBuffers failed: durability of the append is unproven; the ledger "
                    "is fenced and the transfer outcome must stay UNKNOWN") from exc
            try:
                identity = self.native.identity(self._file_handle)
                self._size = int(identity["size"])
                if self._size != previous_size + len(frame):
                    _fail("RECEIPT_LEDGER_READBACK_UNKNOWN",
                          "the post-append size does not match the appended frame")
                entries_after = self._read_chain()
                if len(entries_after) != len(entries) + 1 or entries_after[-1] != entry:
                    _fail("RECEIPT_LEDGER_READBACK_UNKNOWN",
                          "the read-back chain does not reproduce the appended entry exactly")
            except ReceiptStoreError as exc:
                self._fence_now(getattr(exc, "code", "RECEIPT_LEDGER_READBACK_UNKNOWN"))
                raise
            witness_entry = {"schema": WITNESS_ENTRY_SCHEMA,
                             "seq": len(witness_rows) + 1,
                             "store_binding_sha256": self.plan.store_sha256(),
                             "store_entry_count": len(entries_after),
                             "store_size": self._size,
                             "store_tail_chain_sha256": entry["chain_sha256"],
                             "prev_witness_chain_sha256": (
                                 witness_rows[-1]["witness_chain_sha256"]
                                 if witness_rows else WITNESS_GENESIS)}
            witness_core = {key: value for key, value in witness_entry.items()}
            witness_entry["witness_chain_sha256"] = _witness_digest(
                witness_entry["prev_witness_chain_sha256"], canonical_sha256(witness_core))
            witness_frame = _witness_frame(witness_entry)
            try:
                witness_written = self.native.write_append(
                    self._witness_file_handle, witness_frame)
            except BaseException as exc:
                # The store entry is durable; the witness half of the pair is not
                # proven.  Neither side may decide alone: UNKNOWN, fenced, never
                # automatically retried.
                self._fence_now("RECEIPT_LEDGER_WITNESS_APPEND_UNKNOWN")
                raise ReceiptStoreError(
                    "RECEIPT_LEDGER_WITNESS_APPEND_UNKNOWN",
                    "the store entry landed but the witness append outcome is unknown: the "
                    "durable pair is unproven and the ledger is fenced; the transfer outcome "
                    "stays UNKNOWN with safe_retry=false") from exc
            if (type(witness_written) is not int
                    or witness_written != len(witness_frame)):
                self._fence_now("RECEIPT_LEDGER_WITNESS_APPEND_UNKNOWN")
                _fail("RECEIPT_LEDGER_WITNESS_APPEND_UNKNOWN",
                      "the witness append wrote an unexpected byte count: the durable pair "
                      "is unproven and the ledger is fenced")
            try:
                self.native.flush(self._witness_file_handle)
            except BaseException as exc:
                self._fence_now("RECEIPT_LEDGER_WITNESS_FLUSH_UNKNOWN")
                raise ReceiptStoreError(
                    "RECEIPT_LEDGER_WITNESS_FLUSH_UNKNOWN",
                    "FlushFileBuffers failed on the witness: the durability of the witness "
                    "half of the pair is unproven; the ledger is fenced") from exc
            try:
                witness_rows_after = self._read_witness_chain()
                if (len(witness_rows_after) != len(witness_rows) + 1
                        or witness_rows_after[-1] != witness_entry):
                    _fail("RECEIPT_LEDGER_WITNESS_READBACK_UNKNOWN",
                          "the witness read-back does not reproduce the appended witness entry")
            except ReceiptStoreError as exc:
                self._fence_now(getattr(exc, "code",
                                        "RECEIPT_LEDGER_WITNESS_READBACK_UNKNOWN"))
                raise
            self._entries = entries_after
            return record_body

    def read_state(self) -> dict:
        """Re-prove the pinned object and reconstruct the durable ledger state."""
        with self._lock:
            self._guard()
            self._verify_bound()
            entries = self._read_chain()
            view = self._policy_view(entries)
            self._entries = entries
            witness_rows = self._read_witness_chain()
            self._witness_pairing(entries, witness_rows)
            return {"schema": "comsol-mcp.windows-bootstrap-receipt-ledger-state/1",
                    "chain_valid": True,
                    "store_binding_sha256": self.plan.store_sha256(),
                    "entry_count": len(entries),
                    "size": self._size,
                    "tail_chain_sha256": entries[-1]["chain_sha256"] if entries else GENESIS_CHAIN,
                    "witness_entry_count": len(witness_rows),
                    "witness_tail_chain_sha256": (
                        witness_rows[-1]["witness_chain_sha256"]
                        if witness_rows else WITNESS_GENESIS),
                    # _witness_pairing above only returns when the two halves
                    # agree exactly, so a ledger that can report state at all is
                    # a ledger whose pair is confirmed.  Any unconfirmed state
                    # raised before this point instead, with safe_retry=false.
                    "witness_confirmed": True,
                    "consumed_receipt_sha256": sorted(view["consumed"]),
                    "accepted_apply_by_intent": dict(view["apply_by_intent"]),
                    "restored_intents": sorted(view["restored"]),
                    "entries": [dict(entry) for entry in entries]}

    def close(self) -> None:
        with self._lock:
            if self._startup_failure is not None:
                raise ReceiptStoreError(
                    "RECEIPT_LEDGER_STARTUP_UNKNOWN",
                    "the ledger startup failed after binding; original pins remain retained "
                    "for recovery and are not automatically closed") from self._startup_failure
            if self._closed:
                if self._close_failure is not None:
                    raise ReceiptStoreError(
                        "RECEIPT_LEDGER_CLOSE_UNKNOWN",
                        "a prior pinned store HANDLE close remains unproven; it was not retried"
                    ) from self._close_failure
                return
            self._closed = True
            failure = self._release_handles()
            if failure is not None:
                raise ReceiptStoreError(
                    "RECEIPT_LEDGER_CLOSE_UNKNOWN",
                    "a pinned store HANDLE could not be proven closed; the instance is fenced") from failure



# ---------------------------------------------------------------------------
# Production Win32 seam.  Windows-only by construction: instantiating this
# backend on any other host fails closed, so no test can accidentally treat
# emulation as native evidence.  Every failure maps to a ReceiptStoreError
# with safe_retry=false; a failed WriteFile is reported as an UNKNOWN write,
# never as a clean not-applied.
# ---------------------------------------------------------------------------

OPEN_EXISTING = 3
CREATE_NEW = 1
FILE_ATTRIBUTE_NORMAL = 0x00000080
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_BEGIN = 0
_INVALID_HANDLE_VALUE = (1 << 64) - 1


FILE_INFORMATION_CLASS_ACCESS = 8  # FILE_INFORMATION_CLASS.FileAccessInformation


SE_FILE_OBJECT = 1  # SE_OBJECT_TYPE.SeFileObject
DACL_SECURITY_INFORMATION = 0x00000004
OWNER_SECURITY_INFORMATION = 0x00000001
GROUP_SECURITY_INFORMATION = 0x00000002
PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000

# Windows LLP64 fixed-width typedefs.  On non-Windows hosts ctypes.wintypes maps
# DWORD to c_ulong and BOOL to c_int (both 8 bytes on this LP64 interpreter, and
# FILETIME to 16 bytes), so every prototype and structure below is declared
# through fixed-width types: the declaration IS the Windows layout and the
# offline fake-ABI suite in tests/test_windows_bootstrap_receipt_native_abi.py
# can assert it.  Nothing here is native Windows acceptance: the real DLLs are
# never loaded in this repository's tests and every native semantic stays NOT_RUN.
DWORD32 = C.c_uint32   # Windows DWORD: always 32-bit
WIN_BOOL = C.c_int32   # Windows BOOL: always 32-bit


class _IoStatusUnion(C.Union):
    # ntioapi.h IO_STATUS_BLOCK opens with a UNION of a 4-byte NTSTATUS and a
    # pointer, not a 64-bit integer.  A union of two 8-byte members is only 8
    # bytes total, so the old layout gave NtQueryInformationFile a buffer half
    # the size it writes on x64: the kernel stores ULONG_PTR Information at
    # offset 8 and would corrupt the stack past an 8-byte union.
    # NTSTATUS is fixed-width 32-bit: a host c_long is 8 bytes on LP64 and the
    # fake-ABI tests must read exactly the 4 bytes Windows writes.
    _fields_ = [("Status", C.c_int32), ("Pointer", C.c_void_p)]


class _IoStatusBlock(C.Structure):
    # Struct{ union, ULONG_PTR } exactly as declared: on x64 the pointer-aligns
    # the union to 8 bytes and c_size_t (ULONG_PTR) lands at offset 8 for a
    # 16-byte total; on x86 it is 4+4.  ctypes derives the same offsets on the
    # LLP64 and LP64 hosts used by the fake-ABI tests.
    _fields_ = [("union", _IoStatusUnion), ("Information", C.c_size_t)]


class _UnicodeString(C.Structure):
    _fields_ = [("Length", C.c_uint16), ("MaximumLength", C.c_uint16),
                ("Buffer", C.c_wchar_p)]


class _ObjectAttributes(C.Structure):
    _fields_ = [("Length", DWORD32), ("RootDirectory", C.c_void_p),
                ("ObjectName", C.POINTER(_UnicodeString)), ("Attributes", DWORD32),
                ("SecurityDescriptor", C.c_void_p),
                ("SecurityQualityOfService", C.c_void_p)]


class _FILETIME(C.Structure):
    # FILETIME is two 32-bit DWORDs (8 bytes) on Windows; the host
    # wintypes.FILETIME is 16 bytes on this LP64 interpreter, so the seam
    # declares the fixed-width layout directly.
    _fields_ = [("dwLowDateTime", DWORD32), ("dwHighDateTime", DWORD32)]


class _ByHandleFileInfo(C.Structure):
    _fields_ = [("attributes", DWORD32), ("creation_time", _FILETIME),
                ("last_access_time", _FILETIME), ("last_write_time", _FILETIME),
                ("volume_serial", DWORD32), ("size_high", DWORD32),
                ("size_low", DWORD32), ("links", DWORD32),
                ("file_index_high", DWORD32), ("file_index_low", DWORD32)]


class _FileIdInfo(C.Structure):
    _fields_ = [("volume_serial", C.c_ulonglong), ("file_id", C.c_ubyte * 16)]


class _AclSizeInformation(C.Structure):
    _fields_ = [("ace_count", DWORD32), ("acl_bytes_in_use", DWORD32),
                ("acl_bytes_free", DWORD32)]


class _SecurityAttributes(C.Structure):
    # SECURITY_ATTRIBUTES exactly as winbase.h declares it: DWORD nLength,
    # LPVOID lpSecurityDescriptor, BOOL bInheritHandle.  ctypes derives the
    # Windows padding (the LPVOID pointer-aligns to offset 8 on x64, for a
    # 24-byte structure); the fake-ABI suite pins those offsets because
    # CreateFileW validates nLength and reads lpSecurityDescriptor ONLY when
    # the call creates the object - which is why this structure rides on the
    # CREATE_NEW opens and never on an existing-object open.
    _fields_ = [("nLength", DWORD32), ("lpSecurityDescriptor", C.c_void_p),
                ("bInheritHandle", WIN_BOOL)]


class WindowsNativeReceiptStoreIO:
    """Real kernel32/advapi32 backend for the receipt-store ledger."""

    def __init__(self):
        if sys.platform != "win32":
            _fail("RECEIPT_LEDGER_UNSUPPORTED_HOST",
                  "the production receipt-store backend requires Windows; emulated hosts must "
                  "inject an explicit fake and never pretend this path ran")
        self.kernel = C.WinDLL("kernel32", use_last_error=True)
        self.advapi = C.WinDLL("advapi32", use_last_error=True)
        self.ntdll = C.WinDLL("ntdll", use_last_error=True)
        self._bind_prototypes()

    def _bind_prototypes(self) -> None:
        kernel, advapi = self.kernel, self.advapi
        self.unproven_native_allocations: list = []
        kernel.CreateFileW.argtypes = [C.c_wchar_p, DWORD32, DWORD32, C.c_void_p,
                                       DWORD32, DWORD32, C.c_void_p]
        kernel.CreateFileW.restype = C.c_void_p
        kernel.CloseHandle.argtypes = [C.c_void_p]
        kernel.CloseHandle.restype = WIN_BOOL
        kernel.WriteFile.argtypes = [C.c_void_p, C.c_char_p, DWORD32,
                                     C.POINTER(DWORD32), C.c_void_p]
        kernel.WriteFile.restype = WIN_BOOL
        kernel.ReadFile.argtypes = [C.c_void_p, C.c_char_p, DWORD32,
                                    C.POINTER(DWORD32), C.c_void_p]
        kernel.ReadFile.restype = WIN_BOOL
        kernel.FlushFileBuffers.argtypes = [C.c_void_p]
        kernel.FlushFileBuffers.restype = WIN_BOOL
        kernel.SetFilePointerEx.argtypes = [C.c_void_p, C.c_longlong, C.POINTER(C.c_longlong),
                                            DWORD32]
        kernel.SetFilePointerEx.restype = WIN_BOOL
        kernel.GetFileInformationByHandle.argtypes = [C.c_void_p, C.POINTER(_ByHandleFileInfo)]
        kernel.GetFileInformationByHandle.restype = WIN_BOOL
        kernel.GetFileInformationByHandleEx.argtypes = [C.c_void_p, C.c_int, C.c_void_p,
                                                        DWORD32]
        kernel.GetFileInformationByHandleEx.restype = WIN_BOOL
        kernel.GetFinalPathNameByHandleW.argtypes = [C.c_void_p, C.c_wchar_p, DWORD32,
                                                     DWORD32]
        kernel.GetFinalPathNameByHandleW.restype = DWORD32
        kernel.LocalFree.argtypes = [C.c_void_p]
        kernel.LocalFree.restype = C.c_void_p
        advapi.GetSecurityInfo.argtypes = [C.c_void_p, DWORD32, DWORD32,
                                           C.POINTER(C.c_void_p), C.POINTER(C.c_void_p),
                                           C.POINTER(C.c_void_p), C.POINTER(C.c_void_p),
                                           C.POINTER(C.c_void_p)]
        advapi.GetSecurityInfo.restype = DWORD32
        advapi.GetSecurityDescriptorLength.argtypes = [C.c_void_p]
        advapi.GetSecurityDescriptorLength.restype = DWORD32
        advapi.GetSecurityDescriptorDacl.argtypes = [C.c_void_p, C.POINTER(WIN_BOOL),
                                                      C.POINTER(C.c_void_p),
                                                      C.POINTER(WIN_BOOL)]
        advapi.GetSecurityDescriptorDacl.restype = WIN_BOOL
        advapi.GetAclInformation.argtypes = [C.c_void_p, C.c_void_p, DWORD32, DWORD32]
        advapi.GetAclInformation.restype = WIN_BOOL
        advapi.GetAce.argtypes = [C.c_void_p, DWORD32, C.POINTER(C.c_void_p)]
        advapi.GetAce.restype = WIN_BOOL
        advapi.IsValidSid.argtypes = [C.c_void_p]
        advapi.IsValidSid.restype = WIN_BOOL
        advapi.GetLengthSid.argtypes = [C.c_void_p]
        advapi.GetLengthSid.restype = DWORD32
        advapi.ConvertSidToStringSidW.argtypes = [C.c_void_p, C.POINTER(C.c_wchar_p)]
        advapi.ConvertSidToStringSidW.restype = WIN_BOOL
        advapi.ConvertStringSidToSidW.argtypes = [C.c_wchar_p, C.POINTER(C.c_void_p)]
        advapi.ConvertStringSidToSidW.restype = WIN_BOOL
        advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            C.c_wchar_p, DWORD32, C.POINTER(C.c_void_p), C.POINTER(DWORD32)]
        advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = WIN_BOOL
        advapi.SetSecurityInfo.argtypes = [C.c_void_p, DWORD32, DWORD32, C.c_void_p,
                                           C.c_void_p, C.c_void_p, C.c_void_p]
        advapi.SetSecurityInfo.restype = DWORD32
        self.ntdll.NtQueryInformationFile.argtypes = [C.c_void_p, C.POINTER(_IoStatusBlock),
                                                      C.c_void_p, DWORD32, C.c_int]
        # NTSTATUS is a 32-bit LONG on Windows; a host c_long is 8 bytes on this
        # LP64 interpreter, so the return is read through a fixed-width type.
        self.ntdll.NtQueryInformationFile.restype = C.c_int32
        self.ntdll.NtCreateFile.argtypes = [C.POINTER(C.c_void_p), DWORD32,
                                            C.POINTER(_ObjectAttributes),
                                            C.POINTER(_IoStatusBlock), C.c_void_p,
                                            DWORD32, DWORD32, DWORD32, DWORD32,
                                            C.c_void_p, DWORD32]
        self.ntdll.NtCreateFile.restype = C.c_int32

    def _native_fail(self, api: str) -> None:
        # ctypes.get_last_error() only exists on Windows hosts (the DLLs are
        # loaded with use_last_error=True).  The offline fake-ABI lane exercises
        # the same refusal without it, so the code detail is read defensively:
        # a missing accessor changes the message, never the fail-closed decision.
        last_error = getattr(C, "get_last_error", lambda: 0)()
        _fail("RECEIPT_LEDGER_NATIVE_IO", api + " failed (Win32 " + str(last_error) + ")")

    def _retain_allocation(self, allocation: Any, what: str) -> None:
        if isinstance(allocation, (C.c_wchar_p, C.c_char_p)):
            address = C.cast(allocation, C.c_void_p).value
        elif hasattr(allocation, "value"):
            address = allocation.value
        else:
            address = allocation
        self.unproven_native_allocations.append({"allocation": int(address or 0), "what": what})

    def _local_free(self, allocation: Any, what: str) -> None:
        """Free one LocalAlloc result exactly once, with one-effect accounting.

        LocalFree returns NULL when the block is freed and returns the pointer
        back when it is still allocated.  A failed free is an unproven native
        allocation: it is recorded on the instance (never silently dropped) and
        reported as UNKNOWN with safe_retry=false, because the caller may have
        already attempted the object effect and cannot treat anything after the
        attempt as a clean no-op.
        """
        # Preserve the actual pointer, rather than the text in a c_wchar_p.
        if isinstance(allocation, (C.c_wchar_p, C.c_char_p)):
            address = C.cast(allocation, C.c_void_p).value
        elif hasattr(allocation, "value"):
            address = allocation.value
        else:
            address = allocation
        try:
            freed = self.kernel.LocalFree(allocation)
        except BaseException as exc:
            self.unproven_native_allocations.append(
                {"allocation": int(address or 0), "what": what})
            raise ReceiptStoreError(
                "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                "LocalFree did not return a classifiable result for " + what
                + "; the allocation is retained and the call is never retried") from exc
        if freed:
            self.unproven_native_allocations.append(
                {"allocation": int(address or 0), "what": what})
            _fail("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                  "LocalFree could not free the " + what + " allocation; the side effects "
                  "around it are UNPROVEN, it is recorded for reconciliation, and no "
                  "automatic retry may assume nothing happened")

    def _create(self, path: str, desired: int, share: int, disposition: int, flags: int) -> int:
        handle = self.kernel.CreateFileW(path, desired, share, None, disposition, flags, None)
        if not handle or handle == _INVALID_HANDLE_VALUE:
            self._native_fail("CreateFileW")
        return int(handle)

    def open_directory(self, path: str, share: int = PARENT_PIN_SHARE) -> int:
        # DAEMON_DIR_ACCESS carries FILE_TRAVERSE, so this HANDLE is visible to
        # the MS-FSA sharing check and its denied share classes actually bind;
        # an attributes-only open here would pin nothing.  BACKUP_SEMANTICS is
        # what the OS requires to open a directory at all; the access check
        # still runs against the sealed DACL unless the process has an ENABLED
        # backup privilege, which the restricted SID3 service token must not
        # rely on (see the effective-access gate, which is derived from the
        # read-back DACL and token rather than from this open's success).
        return self._create(path, DAEMON_DIR_REQUEST, share,
                            OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS)

    def open_file(self, parent_path: str, name: str) -> int:
        # FILE_PIN_SHARE = FILE_SHARE_READ only.  The granted FILE_READ_DATA and
        # FILE_APPEND_DATA make the open share-counted in both directions, so
        # while this HANDLE lives, no principal - including LocalSystem or a
        # backup-intent opener - can be granted DELETE (required by both
        # FileDispositionInformation and FileRenameInformation), FILE_WRITE_DATA
        # or FILE_APPEND_DATA on the pinned stream.
        return self._create(ntpath.join(parent_path, name), DAEMON_FILE_REQUEST,
                            FILE_PIN_SHARE, OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT)

    def create_child(self, parent_path: str, name: str, *, creation_sddl: str) -> int:
        # Share 0 is only an exclusive lock if the granted access is
        # share-counted, so the provisioning HANDLE also asks for read and
        # append: it then blocks every other FILE-class open of the brand-new
        # object for the whole create -> SetSecurityInfo -> read-back window,
        # which is the window in which the original-creator and object pins
        # are established.  Share 0 cannot block an ATTRIBUTE-class open
        # (WRITE_DAC/WRITE_OWNER opens never enter the sharing check), so the
        # rest of the window is closed at creation: the birth descriptor must
        # be the exact protected SYSTEM+original-actor SDDL supplied through
        # SECURITY_ATTRIBUTES.  A NULL lpSecurityAttributes would inherit the
        # parent's DEFAULT DACL and leave the newborn object securable by any
        # default-named principal until the seal lands.
        creation_ace_rows(creation_sddl)
        return self._create_with_creation_descriptor(
            ntpath.join(parent_path, name),
            FILE_READ_DATA | FILE_APPEND_DATA | WRITE_DAC | WRITE_OWNER
            | READ_CONTROL | FILE_READ_ATTRIBUTES | SYNCHRONIZE, 0, CREATE_NEW,
            FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, creation_sddl)

    def _create_with_creation_descriptor(self, path: str, desired: int, share: int,
                                         disposition: int, flags: int, sddl: str) -> int:
        """CreateFileW CREATE_NEW with an explicit protected birth descriptor.

        The SDDL is converted once, handed to CreateFileW through
        SECURITY_ATTRIBUTES (lpSecurityDescriptor is consumed only by the
        create itself), and the LocalAlloc result is freed exactly once on
        every path.  No ambiguous outcome is ever retried: a conversion that
        fails with a non-NULL out-pointer records the unconfirmed allocation;
        a CreateFileW that raises leaves the create outcome unproven; a create
        that SUCCEEDED while LocalFree failed retains the raw creation HANDLE
        beside the allocation in unproven_native_allocations, because the
        object demonstrably exists and may demonstrably be open even though
        its descriptor ownership is unknown.
        """
        descriptor = C.c_void_p()
        length = DWORD32()
        try:
            converted = self.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl, 1, C.byref(descriptor), C.byref(length))
        except BaseException as exc:
            if descriptor.value:
                self.unproven_native_allocations.append(
                    {"allocation": int(descriptor.value),
                     "what": "unconfirmed child birth security descriptor"})
            raise ReceiptStoreError(
                "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                "the child birth descriptor conversion result is unproven") from exc
        if not converted and descriptor.value:
            self.unproven_native_allocations.append(
                {"allocation": int(descriptor.value),
                 "what": "unconfirmed child birth security descriptor"})
            _fail("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                  "the child birth descriptor conversion failed with an unconfirmed allocation")
        if not converted or not descriptor.value:
            self._native_fail("ConvertStringSecurityDescriptorToSecurityDescriptorW")
        child = None
        try:
            if not 0 < int(length.value or 0) <= 1 << 20:
                _fail("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                      "the child birth security descriptor has an ambiguous length")
            attributes = _SecurityAttributes(C.sizeof(_SecurityAttributes), descriptor.value, 0)
            try:
                handle = self.kernel.CreateFileW(path, desired, share, C.byref(attributes),
                                                 disposition, flags, None)
            except BaseException as error:
                raise ReceiptStoreError(
                    "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                    "CreateFileW(CREATE_NEW) did not return a classifiable result; the create "
                    "outcome is unproven and must not be retried") from error
            if not handle or handle == _INVALID_HANDLE_VALUE:
                self._native_fail("CreateFileW")
            child = int(handle)
            return child
        finally:
            try:
                self._local_free(descriptor, "child birth security descriptor")
            except BaseException:
                if child is not None:
                    self.unproven_native_allocations.append(
                        {"handle": child,
                         "what": "created child after unknown birth descriptor free"})
                raise

    def create_child_directory(self, parent_path: str, name: str, *, actor_user_sid: str) -> int:
        """Create under an initial protected SYSTEM/installer-only descriptor."""
        descriptor = C.c_void_p()
        length = DWORD32()
        initial = witness_initial_parent_sddl(actor_user_sid=actor_user_sid)
        try:
            converted = self.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                initial, 1, C.byref(descriptor), C.byref(length))
        except BaseException as exc:
            if descriptor.value:
                self.unproven_native_allocations.append(
                    {"allocation": int(descriptor.value),
                     "what": "unconfirmed initial directory descriptor"})
            raise ReceiptStoreError(
                "RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                "the initial directory descriptor conversion result is unproven") from exc
        if not converted and descriptor.value:
            self.unproven_native_allocations.append(
                {"allocation": int(descriptor.value), "what": "unconfirmed initial directory descriptor"})
            _fail("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                  "the initial descriptor conversion failed with an unconfirmed allocation")
        if not converted or not descriptor.value:
            self._native_fail("ConvertStringSecurityDescriptorToSecurityDescriptorW")
        child = None
        try:
            if not 0 < int(length.value or 0) <= 1 << 20:
                _fail("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                      "the initial witness security descriptor has an ambiguous length")
            child = self._create_child_directory_with_descriptor(parent_path, name, descriptor)
            return child
        finally:
            try:
                self._local_free(descriptor, "initial witness directory security descriptor")
            except BaseException:
                if child is not None:
                    self.unproven_native_allocations.append(
                        {"handle": int(child), "what": "witness directory after unknown descriptor free"})
                raise

    def _create_child_directory_with_descriptor(self, parent_path: str, name: str,
                                                descriptor: C.c_void_p) -> int:
        """Atomically create and retain a new directory under the held parent.

        CreateFileW cannot create directories.  NtCreateFile's documented
        FILE_DIRECTORY_FILE/FILE_CREATE path creates and returns the original
        directory HANDLE in one call; opening an existing directory after
        CreateDirectoryW would leave a name-replacement window.  The parent
        HANDLE is opened without delete sharing, validated, and supplied as
        RootDirectory so the child lookup uses that exact object.  The supplied
        protected creation descriptor prevents an inherited broad DACL from
        permitting a metadata-only opener to alter the object before sealing.
        """
        if (not isinstance(name, str) or not name or ntpath.basename(name) != name
                or name in {".", ".."} or any(c in name for c in '<>:"|?*\\/')):
            _fail("RECEIPT_LEDGER_PROVISION_INVALID", "directory name must be one clean NT component")
        try:
            encoded_size = len(name.encode("utf-16-le", "strict"))
        except UnicodeError:
            _fail("RECEIPT_LEDGER_PROVISION_INVALID", "directory name is not valid UTF-16")
        if not 0 < encoded_size <= 65532:
            _fail("RECEIPT_LEDGER_PROVISION_INVALID", "directory name is outside the NT Unicode bound")
        parent = self._create(parent_path,
                              FILE_READ_DATA | FILE_ADD_SUBDIRECTORY | FILE_READ_ATTRIBUTES
                              | READ_CONTROL | SYNCHRONIZE,
                              FILE_SHARE_READ | FILE_SHARE_WRITE, OPEN_EXISTING,
                              FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT)
        child = C.c_void_p()
        handed_off = False
        try:
            _kind_guard(self.identity(parent), directory=True)
            _final_path_guard(self.final_path(parent), parent_path, "witness ancestor")
            storage = C.create_unicode_buffer(name, encoded_size // 2 + 1)
            text = _UnicodeString(encoded_size, encoded_size + 2, C.cast(storage, C.c_wchar_p))
            attributes = _ObjectAttributes(C.sizeof(_ObjectAttributes), C.c_void_p(parent),
                                           C.pointer(text), 0x40, descriptor.value, None)  # OBJ_CASE_INSENSITIVE
            io = _IoStatusBlock()
            io.union.Status = 0x103  # STATUS_PENDING sentinel; success must overwrite it
            io.Information = C.c_size_t(-1).value
            desired = (FILE_READ_DATA | FILE_APPEND_DATA | WRITE_DAC | WRITE_OWNER
                       | READ_CONTROL | FILE_READ_ATTRIBUTES | SYNCHRONIZE)
            try:
                status = int(self.ntdll.NtCreateFile(
                    C.byref(child), desired, C.byref(attributes), C.byref(io), None,
                    FILE_ATTRIBUTE_DIRECTORY, 0, 2,  # FILE_CREATE
                    0x1 | 0x20 | 0x00200000, None, 0))  # DIRECTORY|SYNC_NONALERT|OPEN_REPARSE
            except BaseException as error:
                if child.value and child.value != _INVALID_HANDLE_VALUE:
                    self.unproven_native_allocations.append(
                        {"handle": int(child.value), "what": "unconfirmed witness directory"})
                raise ReceiptStoreError("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                    "NtCreateFile directory result is unconfirmed and must not be retried") from error
            if (status != 0 or io.union.Status != 0 or io.Information != 2
                    or not child.value or child.value == _INVALID_HANDLE_VALUE):
                if child.value and child.value != _INVALID_HANDLE_VALUE:
                    self.unproven_native_allocations.append(
                        {"handle": int(child.value), "what": "unconfirmed witness directory"})
                _fail("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                      "NtCreateFile directory creation did not return an unambiguous FILE_CREATED result")
            handed_off = True
        finally:
            try:
                self.close(parent)
            except BaseException as error:
                self.unproven_native_allocations.append(
                    {"handle": int(parent), "what": "unconfirmed witness ancestor close"})
                if handed_off:
                    self.unproven_native_allocations.append(
                        {"handle": int(child.value), "what": "witness directory after unknown ancestor close"})
                raise ReceiptStoreError("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                    "the retained witness ancestor close is unconfirmed; no directory handoff is safe") from error
        return int(child.value)

    def set_dacl(self, handle: int, sddl: str) -> None:
        """Seal one freshly created object with the exact SDDL (provisioning only).

        provision_receipt_store calls this immediately after CREATE_NEW; the
        daemon lane never re-widens a descriptor.  SetSecurityInfo's pDacl
        parameter is a PACL, not the SECURITY_DESCRIPTOR pointer: the sealed
        text is converted to a self-relative descriptor FIRST, its DACL is
        extracted with GetSecurityDescriptorDacl, and only that inner ACL is
        handed to SetSecurityInfo.  A present flag of FALSE or a NULL ACL is
        refused before any effect - a NULL DACL grants everyone and can never
        seal the ledger - and the D:P protection intent is carried explicitly
        by PROTECTED_DACL_SECURITY_INFORMATION, because SetSecurityInfo does
        not propagate SE_DACL_PROTECTED by itself.  One-effect discipline: the
        conversion result is freed exactly once, and once SetSecurityInfo has
        been attempted every later outcome (non-zero status or a failed free)
        is an UNPROVEN effect reported as UNKNOWN with safe_retry=false; the
        install lane reconciles by re-reading the object, and nothing after an
        attempt may be treated as a clean no-op or replayed automatically.
        """
        descriptor = C.c_void_p()
        try:
            converted = self.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl, 1, C.byref(descriptor), None)
        except BaseException as error:
            if descriptor.value:
                self._retain_allocation(descriptor, "unconfirmed sealed descriptor")
            raise ReceiptStoreError("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                                    "the sealed descriptor conversion is unproven") from error
        if not converted or not descriptor.value:
            if descriptor.value:
                self._retain_allocation(descriptor, "unconfirmed sealed descriptor")
                _fail("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                      "the failed descriptor conversion returned an unproven allocation")
            self._native_fail("ConvertStringSecurityDescriptorToSecurityDescriptorW")
        try:
            present, defaulted, inner = WIN_BOOL(), WIN_BOOL(), C.c_void_p()
            try:
                extracted = self.advapi.GetSecurityDescriptorDacl(
                    descriptor, C.byref(present), C.byref(inner), C.byref(defaulted))
            except BaseException as error:
                raise ReceiptStoreError("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                                        "extracting the descriptor DACL is unproven") from error
            if not extracted:
                self._native_fail("GetSecurityDescriptorDacl")
            if not present.value or not inner.value:
                _fail("RECEIPT_LEDGER_DACL_NULL_REFUSED",
                      "the sealed SDDL resolved to no present non-NULL DACL; a NULL DACL "
                      "grants everyone access, so the store seal refuses before any effect")
            try:
                status = int(self.advapi.SetSecurityInfo(C.c_void_p(handle), SE_FILE_OBJECT,
                                                         DACL_SECURITY_INFORMATION
                                                         | PROTECTED_DACL_SECURITY_INFORMATION,
                                                         None, None, inner, None))
            except BaseException as error:
                raise ReceiptStoreError("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                    "SetSecurityInfo(DACL) did not return a classifiable result; no retry is safe") from error
            if status != 0:
                _fail("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                      "the SetSecurityInfo attempt returned Win32 " + str(status) + "; the "
                      "created object's DACL state is UNPROVEN, it is never auto-retried, "
                      "and the install lane must reconcile from a re-read of the object")
        finally:
            self._local_free(descriptor, "sealed security descriptor conversion result")

    def set_owner(self, handle: int, owner_sid: str) -> None:
        """Pin the owner of a freshly created receipt-ledger object (provisioning only).

        The witness objects are deliberately owned by LocalSystem rather than
        by the Bootstrap actor: the actor's full-control rights over the store
        lane must not extend through ownership (implicit WRITE_DAC/WRITE_OWNER)
        into the witness namespace.  The retained creation HANDLE carries
        WRITE_OWNER; ConvertStringSidToSidW's LocalAlloc result is freed
        exactly once, and once SetSecurityInfo(OWNER) has been attempted any
        failure is an UNPROVEN effect, never a clean no-op or automatic retry.
        """
        sid = C.c_void_p()
        try:
            converted = self.advapi.ConvertStringSidToSidW(owner_sid, C.byref(sid))
        except BaseException as error:
            if sid.value:
                self._retain_allocation(sid, "unconfirmed owner SID")
            raise ReceiptStoreError("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                                    "the owner SID conversion is unproven") from error
        if not converted or not sid.value:
            if sid.value:
                self._retain_allocation(sid, "unconfirmed owner SID")
                _fail("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                      "the failed owner SID conversion returned an unproven allocation")
            self._native_fail("ConvertStringSidToSidW")
        try:
            status = int(self.advapi.SetSecurityInfo(C.c_void_p(handle), SE_FILE_OBJECT,
                                                     OWNER_SECURITY_INFORMATION,
                                                     sid, None, None, None))
        except BaseException as error:
            self._local_free(sid, "converted owner SID")
            raise ReceiptStoreError("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                "SetSecurityInfo(OWNER) did not return a classifiable result; no retry is safe") from error
        self._local_free(sid, "converted owner SID")
        if status != 0:
            _fail("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                  "the SetSecurityInfo(OWNER) attempt returned Win32 " + str(status)
                  + "; the object's owner pin is UNPROVEN and the lane must reconcile "
                  "from a re-read, never retry automatically")

    def close(self, handle: int) -> None:
        if not self.kernel.CloseHandle(C.c_void_p(handle)):
            self._native_fail("CloseHandle")

    def identity(self, handle: int) -> dict:
        info = _ByHandleFileInfo()
        if not self.kernel.GetFileInformationByHandle(C.c_void_p(handle), C.byref(info)):
            self._native_fail("GetFileInformationByHandle")
        full = _FileIdInfo()
        if not self.kernel.GetFileInformationByHandleEx(C.c_void_p(handle), 18, C.byref(full),
                                                         C.sizeof(full)):
            self._native_fail("GetFileInformationByHandleEx(FileIdInfo)")
        return {"file_id": int.from_bytes(bytes(full.file_id), "little"),
                "volume_serial": int(full.volume_serial),
                "size": (int(info.size_high) << 32) | int(info.size_low),
                "attributes": int(info.attributes), "links": int(info.links)}

    def final_path(self, handle: int) -> str:
        buffer = C.create_unicode_buffer(32_768)
        length = self.kernel.GetFinalPathNameByHandleW(C.c_void_p(handle), buffer,
                                                       len(buffer), 0)
        if not 0 < int(length) < len(buffer):
            self._native_fail("GetFinalPathNameByHandleW")
        return buffer.value

    def _sid_text(self, sid: C.c_void_p) -> str:
        text = C.c_wchar_p()
        try:
            converted = self.advapi.ConvertSidToStringSidW(sid, C.byref(text))
        except BaseException as error:
            if text:
                self._retain_allocation(text, "unconfirmed SID string")
            raise ReceiptStoreError("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                                    "the SID string conversion is unproven") from error
        if not converted or not text:
            if text:
                self._retain_allocation(text, "unconfirmed SID string")
                _fail("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                      "the failed SID conversion returned an unproven allocation")
            self._native_fail("ConvertSidToStringSidW")
        try:
            if not text.value:
                _fail("RECEIPT_LEDGER_DACL_UNREADABLE", "the SID string is empty")
            return str(text.value)
        finally:
            # ConvertSidToStringSidW LocalAlloc-ates the string and hands its
            # POINTER back; LocalFree must receive that pointer value.  Passing
            # byref(text) would hand LocalFree the address of this function's
            # local ctypes cell - an address it never allocated - failing the
            # free and leaking (or worse) on every SID read.  text itself is a
            # c_wchar_p whose stored address is exactly the buffer to free.
            self._local_free(text, "converted SID string")

    def security(self, handle: int) -> dict:
        owner = C.c_void_p()
        dacl = C.c_void_p()
        descriptor = C.c_void_p()
        try:
            status = self.advapi.GetSecurityInfo(
                C.c_void_p(handle), 1,
                OWNER_SECURITY_INFORMATION | GROUP_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
                C.byref(owner), None, C.byref(dacl), None, C.byref(descriptor))
        except BaseException as error:
            if descriptor.value:
                self._retain_allocation(descriptor, "unconfirmed security descriptor")
            raise ReceiptStoreError("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                                    "the security descriptor query is unproven") from error
        if int(status) != 0 or not descriptor.value:
            if descriptor.value:
                self._retain_allocation(descriptor, "unconfirmed security descriptor")
                _fail("RECEIPT_LEDGER_NATIVE_EFFECT_UNKNOWN",
                      "the failed security query returned an unproven allocation")
            _fail("RECEIPT_LEDGER_NATIVE_IO",
                  "GetSecurityInfo failed (Win32 " + str(int(status)) + "); the store security "
                  "cannot be verified and every decision refuses")
        try:
            length = int(self.advapi.GetSecurityDescriptorLength(descriptor))
            if not 20 <= length <= 1_048_576:
                _fail("RECEIPT_LEDGER_DACL_UNREADABLE", "store security descriptor size is invalid")
            raw_sd = C.string_at(descriptor, length)
            base = int(descriptor.value)
            owner_offset = int(owner.value or 0) - base
            if not 0 <= owner_offset <= length - 8:
                _fail("RECEIPT_LEDGER_DACL_UNREADABLE", "store owner SID leaves the descriptor")
            owner_header = raw_sd[owner_offset:owner_offset + 8]
            owner_size = 8 + 4 * owner_header[1]
            if (owner_header[0] != 1 or owner_header[1] > 15
                    or owner_offset + owner_size > length or not self.advapi.IsValidSid(owner)
                    or int(self.advapi.GetLengthSid(owner)) != owner_size):
                _fail("RECEIPT_LEDGER_DACL_UNREADABLE", "store owner SID is absent or invalid")
            owner_sid = self._sid_text(owner)
            present = WIN_BOOL()
            defaulted = WIN_BOOL()
            inner = C.c_void_p()
            if not self.advapi.GetSecurityDescriptorDacl(descriptor, C.byref(present),
                                                          C.byref(inner), C.byref(defaulted)):
                _fail("RECEIPT_LEDGER_DACL_UNREADABLE", "store DACL could not be decoded")
            rows = []
            if present.value and inner.value:
                acl_offset = int(inner.value) - base
                if not 0 <= acl_offset <= length - 8:
                    _fail("RECEIPT_LEDGER_DACL_UNREADABLE", "store ACL leaves the descriptor")
                acl_size = int.from_bytes(raw_sd[acl_offset + 2:acl_offset + 4], "little")
                if acl_size < 8 or acl_offset + acl_size > length:
                    _fail("RECEIPT_LEDGER_DACL_UNREADABLE", "store ACL size leaves the descriptor")
                size_info = _AclSizeInformation()
                if not self.advapi.GetAclInformation(inner, C.byref(size_info),
                                                      C.sizeof(size_info), 2):
                    _fail("RECEIPT_LEDGER_DACL_UNREADABLE", "store DACL inventory could not be read")
                header_count = int.from_bytes(raw_sd[acl_offset + 4:acl_offset + 6], "little")
                if (size_info.ace_count != header_count or size_info.ace_count > 4096
                        or size_info.acl_bytes_in_use < 8
                        or size_info.acl_bytes_in_use > acl_size):
                    _fail("RECEIPT_LEDGER_DACL_UNREADABLE",
                          "store DACL inventory disagrees with its bounded ACL header")
                acl_start = int(inner.value)
                acl_end = acl_start + int(size_info.acl_bytes_in_use)
                expected_ace = acl_start + 8
                for index in range(int(size_info.ace_count)):
                    ace = C.c_void_p()
                    if not self.advapi.GetAce(inner, index, C.byref(ace)) or not ace.value:
                        _fail("RECEIPT_LEDGER_DACL_UNREADABLE", "store DACL ACE could not be read")
                    if int(ace.value) != expected_ace or int(ace.value) > acl_end - 4:
                        _fail("RECEIPT_LEDGER_DACL_UNREADABLE",
                              "store DACL ACE header is not the next bounded entry")
                    header = C.string_at(ace, 4)
                    ace_type, ace_flags = header[0], header[1]
                    ace_size = int.from_bytes(header[2:4], "little")
                    if (ace_type not in (0, 1) or ace_flags & ~0x1F or ace_size < 16
                            or int(ace.value) < acl_start or int(ace.value) + ace_size > acl_end):
                        _fail("RECEIPT_LEDGER_DACL_UNREADABLE",
                              "store DACL contains an unsupported or out-of-bounds ACE")
                    expected_ace += ace_size
                    sid_address = C.c_void_p(int(ace.value) + 8)
                    sid_offset = int(sid_address.value) - base
                    sid_header = raw_sd[sid_offset:sid_offset + 8]
                    if (len(sid_header) != 8 or sid_header[0] != 1 or sid_header[1] > 15
                            or 8 + 8 + 4 * sid_header[1] != ace_size):
                        _fail("RECEIPT_LEDGER_DACL_UNREADABLE", "store DACL ACE SID exceeds its ACE")
                    if not self.advapi.IsValidSid(sid_address):
                        _fail("RECEIPT_LEDGER_DACL_UNREADABLE", "store DACL ACE SID is invalid")
                    sid_size = int(self.advapi.GetLengthSid(sid_address))
                    if ace_size != 8 + sid_size:
                        _fail("RECEIPT_LEDGER_DACL_UNREADABLE", "store DACL ACE length is noncanonical")
                    mask = int.from_bytes(C.string_at(ace, 8)[4:8], "little")
                    rows.append((int(ace_type), int(ace_flags), mask, self._sid_text(sid_address)))
                if expected_ace != acl_end:
                    _fail("RECEIPT_LEDGER_DACL_UNREADABLE",
                          "store DACL entries do not cover the reported used bytes")
            return {"raw_sd": raw_sd, "owner_sid": owner_sid, "aces": rows,
                    "dacl_present": bool(present.value and inner.value)}
        finally:
            self._local_free(descriptor, "security descriptor read")

    def granted_access(self, handle: int) -> int:
        """Read the open's actual GrantedAccess for this HANDLE.

        FileAccessInformation is defined to return Open.GrantedAccess
        (MS-FSA 2.1.5.12.1), i.e. the same value the sharing algorithm and the
        effective-access derivation reason about.  A rejected class, a
        non-success call NTSTATUS, a failing IO_STATUS_BLOCK.Status, or an
        Information byte count other than the 4-byte FILE_ACCESS_INFORMATION
        struct is an UNKNOWN grant, never a pass: the access cell may not even
        have been written, so reading it anyway would accept uninitialized
        memory as a grant.  The class value here still has to be re-confirmed
        by the native Windows lane, and a wrong value must fail closed rather
        than silently widen.
        """
        block = _IoStatusBlock()
        access = C.c_uint32(0)
        status = int(self.ntdll.NtQueryInformationFile(C.c_void_p(handle), C.byref(block),
                                                       C.byref(access), C.sizeof(access),
                                                       FILE_INFORMATION_CLASS_ACCESS))
        if status != 0:
            _fail("RECEIPT_LEDGER_GRANTED_ACCESS_UNKNOWN",
                  "NtQueryInformationFile(FileAccessInformation) returned NTSTATUS "
                  + hex(status & 0xFFFFFFFF))
        # The call returning is not the completion: IO_STATUS_BLOCK carries the
        # operation's own NTSTATUS and the byte count actually written.  A
        # pending or failed block, or a short/odd completion count, leaves the
        # grant unproven and must stay UNKNOWN.
        io_status = int(block.union.Status)
        if io_status != 0:
            _fail("RECEIPT_LEDGER_GRANTED_ACCESS_UNKNOWN",
                  "the IO_STATUS_BLOCK of the FileAccessInformation query reports "
                  "NTSTATUS " + hex(io_status & 0xFFFFFFFF)
                  + "; the grant is unknown and is never assumed")
        if int(block.Information) != C.sizeof(access):
            _fail("RECEIPT_LEDGER_GRANTED_ACCESS_UNKNOWN",
                  "the FileAccessInformation query completed with Information "
                  + str(int(block.Information)) + " bytes, not the "
                  + str(C.sizeof(access)) + "-byte FILE_ACCESS_INFORMATION struct; a "
                  "short or inconsistent completion is UNKNOWN and is never accepted "
                  "as a grant")
        return int(access.value)

    def write_append(self, handle: int, payload: bytes) -> int:
        count = DWORD32()
        if not self.kernel.WriteFile(C.c_void_p(handle), payload, len(payload), C.byref(count),
                                     None):
            # A failed WriteFile cannot prove that zero bytes landed: the
            # append outcome is UNKNOWN and the caller must fence, never retry.
            raise ReceiptStoreError(
                "RECEIPT_LEDGER_APPEND_UNKNOWN",
                "WriteFile failed (Win32 " + str(C.get_last_error()) + "); the append outcome is "
                "unknown and must stay UNKNOWN")
        return int(count.value)

    def flush(self, handle: int) -> None:
        if not self.kernel.FlushFileBuffers(C.c_void_p(handle)):
            self._native_fail("FlushFileBuffers")

    def read(self, handle: int, size: int) -> bytes:
        if not self.kernel.SetFilePointerEx(C.c_void_p(handle), 0, None, FILE_BEGIN):
            self._native_fail("SetFilePointerEx")
        chunks = []
        consumed = 0
        buffer = C.create_string_buffer(65_536)
        while consumed < size:
            count = DWORD32()
            requested = min(len(buffer), size - consumed)
            if not self.kernel.ReadFile(C.c_void_p(handle), buffer, requested, C.byref(count),
                                         None):
                self._native_fail("ReadFile")
            if not 0 < int(count.value) <= requested:
                _fail("RECEIPT_LEDGER_IO_UNKNOWN", "short/oversized native ledger read")
            chunks.append(bytes(buffer.raw[:int(count.value)]))
            consumed += int(count.value)
        probe = DWORD32()
        if not self.kernel.ReadFile(C.c_void_p(handle), buffer, 1, C.byref(probe), None):
            self._native_fail("ReadFile(eof probe)")
        if int(probe.value) != 0:
            _fail("RECEIPT_LEDGER_OBJECT_DRIFT", "the pinned object grew beyond the pinned size "
                                                  "during verification")
        return b"".join(chunks)



def build_transfer_record_body(*, authority: TrustedChannelAuthority, transfer: Mapping[str, Any],
                               peer: Mapping[str, Any], daemon_self: Mapping[str, Any],
                               session_key: str) -> dict:
    """Exact sink-side record body for CompanionReceiptLedger.commit.

    The durable-ledger integration replaces the sink's _check_ledger + _record
    pair with exactly:

        body = build_transfer_record_body(authority=self.authority,
                                          transfer=transfer, peer=peer,
                                          daemon_self=self._self_measured,
                                          session_key=key)
        record = self._ledger.commit(transfer, body)

    The field order and digests match what the in-memory sink recorded, so the
    RESULT frame shape on the channel is unchanged; commit then re-binds every
    field against the authority and the plan before anything is durable.
    """
    body = {"schema": CHANNEL_RECORD_SCHEMA, "phase": transfer["phase"],
            "receipt_sha256": transfer["receipt_sha256"],
            "receipt_schema": transfer["document"]["schema"],
            "source_apply_receipt_sha256": transfer["source_apply_receipt_sha256"],
            "intent_sha256": transfer["intent_sha256"],
            "primary_plan_sha256": transfer["primary_plan_sha256"],
            "primary_service_name": authority.primary_service_name,
            "primary_service_sid": authority.primary_service_sid,
            "broker_service_name": authority.broker_service_name,
            "broker_service_sid": authority.broker_service_sid,
            "owner_pid": peer["pid"], "owner_birth_filetime_hex": peer["birth_hex"],
            "owner_image": peer["image"], "owner_token_user_sid": peer["token_user"],
            "daemon_pid": daemon_self["pid"],
            "daemon_birth_filetime_hex": daemon_self["birth_hex"],
            "daemon_image": daemon_self["image"],
            "verification_key_sha256": hashlib.sha256(authority.verification_key()).hexdigest(),
            "session_binding_sha256": hashlib.sha256(session_key.encode("utf-8")).hexdigest()}
    return {**body, "record_sha256": canonical_sha256(body)}

