"""W30 pre-birth admission barrier and the owner's child-quiescence fence witness.

STATUS - this is the real child witness the production start/stop gate uses, not
a bypass, and it is reachable only when a genuinely enforceable route exists.
Before any StartServiceW the lifecycle must already be able to prove all three
of: (1) every child the services ever produced sits inside the object this same
original owner observes, (2) that ORIGINAL chain still covers them at the stop,
and (3) nothing new was born between the last check and the stop.  Two kernel
facts decide what can and cannot be claimed, and this module respects both.

NO KERNEL NO-NEW-BIRTH FENCE IS USED, AND NONE IS CLAIMED.  The only Job limit
that could refuse an association, JOB_OBJECT_LIMIT_ACTIVE_PROCESS (0x8), is
documented to make the association fail AND terminate the process; arming it on
a live service chain is a way to KILL children, not a way to observe them, so
this module never sets any Job limit and never calls SetInformationJobObject on
the fence.  The earlier design's "arm the active-process limit as a non-
cooperative backstop" step is removed as unsafe, and if any limit at all appears
on the owner's Job - breakaway or active-process - the witness refuses the whole
route (FENCE_FOREIGN_JOB_LIMIT), because a limit this owner never set could
terminate a child it never observed.

What the owner CAN then prove, and from where:

* A birth cannot escape the chain.  The fence Job is created limit-free
  (CreateJobObjectW(NULL, NULL), so it is unnamed and its HANDLE is never
  addressable by another process) and is re-read at bind and at every census:
  with neither JOB_OBJECT_LIMIT_BREAKAWAY_OK 0x800 nor
  JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK 0x1000 set, a chain member's
  CreateProcess(CREATE_BREAKAWAY_FROM_JOB) fails, so any process born of a chain
  member is inside this owner's Job from the instant it is created - on any
  desktop, because a desktop is not a process container and desktop membership
  is irrelevant to Job membership.
* Assignment is not retroactive, so the pre-bind window is removed instead of
  observed.  The owner provisions the four named SD-pinned gate objects BEFORE
  StartServiceW; the service reports RUNNING and then authenticates at the
  barrier by setting the REPORT object (only the pinned service SID holds
  EVENT_MODIFY_STATE there, so asserting it requires running under that exact
  SID); the owner binds the birth-proven process into its Job while admission is
  STILL CLOSED, requires that the Job's own accounting reports exactly one
  process ever associated, and refuses any live out-of-band descendant; only
  then does ADMIT open, so every admitted birth is inside the fence at creation.
  A birth that nevertheless preceded the bind is refused (FENCE_PREBIND_BIRTH,
  FENCE_CHAIN_MISMATCH) with every object retained.
* New births after the drain are DETECTED, never prevented.
  JOBOBJECT_BASIC_ACCOUNTING_INFORMATION.total_processes counts every process
  that ever joined the Job, so the owner snapshots it immediately after the
  DRAINED acknowledgment and again at the acceptance, and retire refuses with
  FENCE_BIRTH_DURING_STOP if that count moved at all between the quiescence
  proof and the stop.  A service that violates its barrier therefore ends the
  attempt AMBIGUOUS with all objects retained and no STOP issued.  The refusal
  mode is detection plus fail-closed; it is never termination.
* Cooperative coverage of every birth path cannot be observed from outside the
  service, so it is never inferred from a config string.  capability() opens
  only when the pinned profile declares the protocol AND names a barrier flag
  that the service's binPath actually carries - read live from the SCM and
  pinned at install - AND the service then really performs the handshake inside
  a bounded window.  A declaration without that flag, a binPath without it, an
  unreported service, or a service already live all refuse.  The wait itself
  stays a property of the pinned code that the flag selects; no kernel guarantee
  is claimed for it.

Job object completion-port messages (JOB_OBJECT_MSG_NEW_PROCESS and friends) are
documented as not guaranteed to arrive, so they are NEVER used and no message
stream is ever treated as a child census.  Every chain answer is a direct
QueryInformationJobObject read (live process ids, basic accounting, limits) on
the Job HANDLE this owner created, exactly as proven_by ORIGINAL_OWNED_JOB_QUERY
claims.  The bounded parent-pid Toolhelp descent is only a hint that catches a
process which was never inside the fence; absence proves nothing.

QueryServiceStatusEx is only trusted for pid in the stable RUNNING state: the SCM
documents the pid as possibly meaningless in START_PENDING/STOP_PENDING, so the
lifecycle opens a process object only after a stable RUNNING report with pid > 0
and re-reads the pid on the same SCM HANDLE.

NO NAME-BASED SEPARATION IS CLAIMED HERE, BECAUSE NONE IS PROVABLE.  The earlier
design granted each side one right on four NAMED gate events and assumed the other
side could not open it.  Both halves of that were wrong.  (a) The right bits were
wrong: SYNCHRONIZE is 0x00100000 and EVENT_MODIFY_STATE 0x0002, while 0x00000010
is not an event right at all, so a real host could neither wait on nor assert its
own barrier.  (b) The grantee was wrong: this deployment pins BOTH the Bootstrap
actor (host.service_account_id == SY) and the fenced services
(policy.service_start_name == "LocalSystem") to the same account, Microsoft
documents the SYSTEM logon session as having a fixed logon LUID, and a LocalSystem
token as containing the built-in administrators group - so the owner and a service
can hold the same user SID and belong to the same logon session.  The actual SIDs
are read from the live token (gate_owner_identity) and are never written here as
constants, and no grantee - BA, a logon SID or anything else - can be claimed to
be held by one side and refused to the other.

WHAT THE BARRIER IS INSTEAD.  The four gate objects are created UNNAMED, so no
process can OpenEventW them and the object namespace is not an attack surface.
After this owner has bound the birth-proven service process into its fence, it
duplicates each gate HANDLE into that exact process with DuplicateHandle, asking
for exactly the one event right that role needs (SYNCHRONIZE for ADMIT/CLOSE,
EVENT_MODIFY_STATE for REPORT/DRAINED); the kernel enforces the granted mask
recorded in the service's own handle table, so a wait-only handle can never assert
and an assert-only handle can never be waited on.  The capability is therefore the
HANDLE plus its mask, delivered over an authenticated startup channel, and not a
name plus a DACL.  gate_names() survives as the binding token pair sent with each
handle value so both sides prove they are talking about the same barrier instance;
the values are no longer object names.

TWO LIMITS THAT CANNOT BE WRITTEN AWAY.  (1) A child birthed BEFORE this owner
binds is invisible once it has exited: the Job's total-association count only
begins at the bind and a Toolhelp pass sees only what is alive at that instant, so
the bind census (exactly one association, exact live ids, no out-of-band
descendant) detects a pre-bind birth only while it is still live or if it later
joins the fence.  It is not a detector for every past birth.  Covering an
already-exited pre-bind birth requires the service's own default-closed start path
- a ServiceMain that refuses any birth before it has been handed its barrier - and
that is evidence about byte-pinned source, never kernel detection.  (2) The
handoff is not self-authenticating: bind_delivery records a channel label, a
caller-supplied attester and a source descriptor that must match the pinned
consumer source; matching that descriptor does not prove where the attester's
code came from. Handoff refuses unless that attester accepted this exact pid and
birth. A string label is not a peer proof; an unforgeable authenticated session
capability has to sit behind that attester, and until the daemon/Broker side ships
it this route is BLOCKED and the start gate stays shut.  A hostile LocalSystem
service can additionally enable SeDebugPrivilege and duplicate handles out of any
process, so handle passing constrains nothing against a deliberately hostile
service; what does is this owner's own Job census and the refusals it produces.

CROSS-COMPONENT INTEGRATION (owned by the daemon/broker and pinned-profile
components; the exact contract is reported to the coordinating agent):

  1. the pinned broker profile's materialized config must carry
     {"admission": {"protocol": ADMISSION_PROTOCOL, "barrier_flag": FLAG,
     "barrier_source_relpath": RELPATH, "barrier_source_sha256": DIGEST}}; the
     installed services' binPath pins must carry that same FLAG, and RELPATH
     must be an owned install-tree file whose pinned bytes really are DIGEST
     (the same whole-tree comparison this start already runs re-proves them);
  2. the daemon/broker ServiceMain path sets REPORT after it reports RUNNING and
     before its first child birth, then blocks on ADMIT;
  3. EVERY child launch path waits ADMIT and re-checks CLOSE immediately before
     CreateProcess and aborts the birth when CLOSE is set;
     a process that starts with no barrier bound must refuse births outright -
     treating "no barrier" as "no fence" is the one shape of this protocol that
     would turn a missing integration into a silent pass;
  4. a barrier watcher serializes the birth path on CLOSE (the engine queue
     already serializes engine work), lets already-decided births complete, then
     sets DRAINED.
Gate labels are derived by gate_names(plan_sha256, service_name); they bind
the protocol and are not kernel object names. Per-role rights are carried on
the duplicated unnamed handles. A shipped install whose pinned bytes lack the
declaration, or whose binPath lacks the flag, keeps the fail-closed refusal, so
the start gate stays shut until the route is actually wired.

CURRENT WIRING, stated plainly (software reading, not native evidence): the
plan materializer emits a byte-pinned consumer declaration and the services
construct receive-side admission code. The owner still requires an independently
authenticated handoff capability; without it startup remains blocked. A
declaration alone is not a verified IPC session or native acceptance.

Every native rule cited here (implicit CreateProcess association, nested-Job
aggregation, breakaway refusal without the two breakaway limit flags, active-
process-limit termination, unsignaled Job HANDLE on ordinary exits, event object
SD enforcement at open, SCM pid reliability) is documentation-derived and NOT_RUN
on a real host.  Nothing in this file is, or may be reported as, native start,
stop or restore acceptance; offline checks run the shipped refusal and the full
barrier route against a modelled kernel only.
"""

from __future__ import annotations

import re
import time

from . import _windows_host_bootstrap as b

PROVEN_BY = "ORIGINAL_OWNED_JOB_QUERY"
# One literal shared with the in-service consumer in
# _windows_t037_privileged_broker (BrokerBirthAdmissionBarrier), which restates
# this protocol plus the same right split on purpose so the broker never
# imports the host-side lifecycle.  tests/test_windows_bootstrap_service_quiescence
# .py asserts the two sides never drift apart.
ADMISSION_PROTOCOL = "w30-admission-barrier/v1"
ADMISSION_INTEGRATION_KEYS = {"protocol", "service_name", "service_sid", "plan_sha256",
                              "barrier_flag", "barrier_source_relpath", "barrier_source_sha256",
                              "service_role", "primary_service_name",
                              "bootstrap_request_path", "bootstrap_request_sha256"}
BARRIER_FLAG_PATTERN = r"--[a-z0-9][a-z0-9-]{2,63}"
BARRIER_SOURCE_PATTERN = r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*\.py"
# The private request switch is accepted on a barrier start only for the exact
# primary service path and digest carried by the original V3 owner record.
BARRIER_FORBIDDEN_AUTOSTART_FLAG = "--windows-scm-bootstrap-request"
SERVICE_STOPPED = 1
# The authenticated startup channel must name itself; a bare callback with no
# stated channel is refused, because the peer proof lives inside that channel.
PROVENANCE_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{2,127}")
# The four gate objects per service and the single event right each side needs on
# them.  The right bits are the object manager's own: SYNCHRONIZE 0x00100000 to
# wait, EVENT_MODIFY_STATE 0x0002 to assert.  They are taken from the pinned
# bootstrap backend so no call site can restate a wrong number: 0x00000010, which
# an earlier revision used, is not an event right and honors neither operation.
GATE_ROLES = ("admit", "report", "close", "drained")
EVENT_RIGHT_SYNCHRONIZE = b.EVENT_RIGHT_SYNCHRONIZE
EVENT_RIGHT_MODIFY_STATE = b.EVENT_RIGHT_MODIFY_STATE
GATE_SERVICE_MASKS = {"admit": EVENT_RIGHT_SYNCHRONIZE, "report": EVENT_RIGHT_MODIFY_STATE,
                      "close": EVENT_RIGHT_SYNCHRONIZE, "drained": EVENT_RIGHT_MODIFY_STATE}
GATE_HOST_MASKS = {"admit": EVENT_RIGHT_MODIFY_STATE, "report": EVENT_RIGHT_SYNCHRONIZE,
                   "close": EVENT_RIGHT_MODIFY_STATE, "drained": EVENT_RIGHT_SYNCHRONIZE}
# The right split an in-service consumer must see, exported so the daemon/Broker
# side validates against this owner's pinned values instead of its own literals.
GATE_RIGHT_SPLIT = frozenset({EVENT_RIGHT_SYNCHRONIZE, EVENT_RIGHT_MODIFY_STATE})
FENCE_SDK_FUNCTIONS = ("CreateJobObjectW", "QueryInformationJobObject",
                       "AssignProcessToJobObject", "OpenProcess", "GetProcessTimes",
                       "WaitForSingleObject", "GetExitCodeProcess", "CreateToolhelp32Snapshot",
                       "Process32FirstW", "Process32NextW", "CloseHandle",
                       "CreateEventW", "SetEvent", "ResetEvent", "GetKernelObjectSecurity",
                       "OpenProcessToken", "GetTokenInformation", "DuplicateHandle")
# JOBOBJECT_LIMIT_ACTIVE_PROCESS plus the two breakaway flags: every one of them
# is a limit this owner refuses to have on its fence.  Breakaway would let a
# chain member's child escape the census; the active-process limit would let the
# kernel terminate a process.  Their presence is therefore a refusal, never a
# tool.
JOB_ACTIVE_PROCESS_LIMIT = 0x00000008
JOB_BREAKAWAY_FLAGS = 0x00000800 | 0x00001000
FENCE_QUIESCENCE_LIMIT_S = 20.0
FENCE_QUIESCENCE_POLL_S = 0.25
FENCE_TERMINATION_LIMIT_MS = 30_000
FENCE_ANCESTRY_DEPTH = 64
GATE_HANDSHAKE_LIMIT_S = 20.0
GATE_DRAIN_LIMIT_S = 20.0


def _fence_clock():
    return time.monotonic()


def _fence_wait(seconds):
    time.sleep(seconds)


def gate_names(plan_sha256, service_name):
    """The four binding tokens for one service's barrier.

    These are not object names any more: the gate objects are unnamed and reach
    the service only as duplicated HANDLEs.  The tokens are the opaque labels
    sent alongside each handle value so both sides prove they mean the same
    barrier instance of the same pinned plan, and they deliberately carry no
    namespace prefix that could be handed to CreateEventW or OpenEventW.
    """
    if (type(plan_sha256) is not str or not re.fullmatch(r"[0-9a-f]{64}", plan_sha256)
            or type(service_name) is not str or not service_name or "\\" in service_name):
        b.fail("ADMISSION_INTEGRATION", "the gate binding needs the exact plan digest and name")
    slug = b.digest(service_name.encode("utf-8"))[:16]
    base = "W30-ADMISSION-BINDING-" + plan_sha256[:16] + "-" + slug
    return {role: base + "-" + role for role in GATE_ROLES}


class ServiceChildFenceWitness:
    """Per-backend registry: admission gates plus the owner's fence entries.

    proven_retired() is True solely when every fence completed bind -> closed
    and drained gate -> empty live chain -> known-closed (including the gate
    event HANDLEs) with no association ever entering after the acceptance.  It
    covers every process the services could birth while admission was open,
    because admission only opened after the bind and only a process inside this
    owner's Job can have been born of the chain; it is still an offline model
    until a native run.
    """

    def __init__(self, backend):
        self.backend = backend
        self.entries = {}
        self.gates = {}

    def proven_retired(self):
        return bool(self.entries) and all(
            entry.get("proven") is not None and entry.get("retired") is True
            for entry in self.entries.values())


_WITNESSES: dict[int, ServiceChildFenceWitness] = {}
_INTEGRATIONS: dict[int, dict] = {}


def _surface(backend):
    sdk = getattr(backend, "sdk", None)
    if sdk is None:
        b.fail("LIFECYCLE_CHILD_QUIESCENCE_UNAVAILABLE",
               "no backend SDK surface is bound to this owner, so no admission barrier "
               "or fence witness can exist")
    missing = [name for name in FENCE_SDK_FUNCTIONS if name not in sdk]
    if missing:
        b.fail("LIFECYCLE_CHILD_QUIESCENCE_UNAVAILABLE",
               "this backend exposes no witness surface for " + ", ".join(missing)
               + ", so no clean stop route exists")


def _witness(backend):
    witness = _WITNESSES.get(id(backend))
    if witness is not None and witness.backend is not backend:
        b.fail("FENCE_WITNESS_STALE", "the registered fence witness belongs to a different backend owner")
    return witness


def _ensure_witness(backend):
    witness = _witness(backend)
    if witness is None:
        witness = ServiceChildFenceWitness(backend)
        _WITNESSES[id(backend)] = witness
    return witness


def _integration(backend, service_name):
    record = _INTEGRATIONS.get(id(backend), {}).get(service_name)
    if record is None:
        b.fail("LIFECYCLE_CHILD_QUIESCENCE_UNAVAILABLE",
               "no admission integration is bound for " + str(service_name) + ": the pinned broker-profile "
               "admission declaration for " + ADMISSION_PROTOCOL + " is absent, so the daemon-side launcher "
               "contract is unwired and no start may proceed on an unbound barrier")
    return record


def valid_barrier_source(value):
    """Use the same canonical slash-separated inventory path as Bootstrap."""
    if type(value) is not str or not re.fullmatch(BARRIER_SOURCE_PATTERN, value):
        return False
    try:
        return b._relative(value) == value
    except b.BootstrapError:
        return False


def exact_argument_present(command, argument):
    """Match one complete Windows command-line argument, never a substring."""
    if type(command) is not str or type(argument) is not str or not argument:
        return False
    return re.search(r"(?<!\S)" + re.escape(argument) + r"(?=\s|$)", command) is not None


def request_argument_count(command):
    """Count request options, including unsupported equals-form options."""
    if type(command) is not str:
        return 0
    pattern = (r"(?<!\S)\"?" + re.escape(BARRIER_FORBIDDEN_AUTOSTART_FLAG)
               + r"\"?(?=\s|=|$)")
    return len(re.findall(pattern, command))


def request_argument_matches(command, approved_path):
    """Require exactly one request option/value pair as rendered by service_argv."""
    if type(command) is not str or type(approved_path) is not str or not approved_path:
        return False
    rendered = b.subprocess.list2cmdline([BARRIER_FORBIDDEN_AUTOSTART_FLAG, approved_path])
    prefix = BARRIER_FORBIDDEN_AUTOSTART_FLAG + " "
    if not rendered.startswith(prefix):
        return False
    value = rendered[len(prefix):]
    pair = (r"(?<!\S)" + re.escape(BARRIER_FORBIDDEN_AUTOSTART_FLAG)
            + r"\s+" + re.escape(value) + r"(?=\s|$)")
    return request_argument_count(command) == 1 and re.search(pair, command) is not None


def _gate(backend, service_name):
    witness = _witness(backend)
    gate = witness.gates.get(service_name) if witness is not None else None
    if gate is None:
        b.fail("FENCE_GATE_UNPROVISIONED",
               str(service_name) + " has no owner-provisioned admission gate; a barrier this owner "
               "never created cannot admit, report, close or drain")
    return gate


def bind_integration(backend, record):
    """Bind the pinned admission declaration for one installed service.

    A protocol name alone is never enough: the record must also name the exact
    binPath switch that selects the barrier implementation in the installed
    launch command AND the owned install-tree file that carries the consumer
    code together with its pinned digest.  The lifecycle verifies the flag
    against the live SCM binPath readback and the digest against the owned
    node this start already re-proves, so this is where a bare config
    declaration stops being sufficient: nothing here can be satisfied by a
    string that no installed code reads.
    """
    request_path = record.get("bootstrap_request_path") if type(record) is dict else None
    request_sha256 = record.get("bootstrap_request_sha256") if type(record) is dict else None
    if (type(record) is not dict or set(record) != ADMISSION_INTEGRATION_KEYS
            or record["protocol"] != ADMISSION_PROTOCOL
            or not re.fullmatch(r"S-1-5-80-(\d+-){4}\d+", str(record["service_sid"]))
            or type(record["service_name"]) is not str or not record["service_name"]
            or "\\" in record["service_name"]
            or type(record["service_role"]) is not str
            or record["service_role"] not in {"primary", "companion"}
            or type(record["primary_service_name"]) is not str
            or not record["primary_service_name"] or "\\" in record["primary_service_name"]
            or ((record["service_role"] == "primary")
                != (record["service_name"] == record["primary_service_name"]))
            or type(record["barrier_flag"]) is not str
            or not re.fullmatch(BARRIER_FLAG_PATTERN, record["barrier_flag"])
            or not valid_barrier_source(record["barrier_source_relpath"])
            or type(record["barrier_source_sha256"]) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", record["barrier_source_sha256"])
            or type(record["plan_sha256"]) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", record["plan_sha256"])):
        b.fail("ADMISSION_INTEGRATION",
               "the admission integration must carry exactly the pinned protocol, service name, "
               "service SID, primary/companion role, primary service name, plan digest, barrier "
               "binPath flag/source pin, and primary-only request path/digest pin")
    if ((request_path is None) != (request_sha256 is None)
            or (request_path is not None and
                (record["service_role"] != "primary" or type(request_path) is not str
                 or not b.ntpath.isabs(request_path) or not b.ntpath.dirname(request_path)
                 or b.ntpath.normpath(request_path) != request_path
                 or "\x00" in request_path or type(request_sha256) is not str
                 or not re.fullmatch(r"[0-9a-f]{64}", request_sha256)))
            or (record["service_role"] == "companion" and request_path is not None)):
        b.fail("ADMISSION_INTEGRATION_REQUEST_PIN",
               "only the primary may carry one complete absolute request path and lowercase SHA-256 pin")
    registry = _INTEGRATIONS.setdefault(id(backend), {})
    previous = registry.get(record["service_name"])
    if previous is not None and previous != record:
        b.fail("ADMISSION_INTEGRATION_DRIFT",
               record["service_name"] + " already bound a different admission integration")
    for other_name, other in registry.items():
        if other_name != record["service_name"] and (
                other["plan_sha256"] != record["plan_sha256"]
                or other["primary_service_name"] != record["primary_service_name"]
                or other["service_role"] == record["service_role"]):
            b.fail("ADMISSION_INTEGRATION_SET",
                   "the two-service integration must share one plan/primary and have distinct roles")
    registry[record["service_name"]] = dict(record)
    return True


def capability(backend, service_name, service_image):
    """A start may only proceed when the whole barrier route is already provable.

    Available requires ALL of: the witness SDK surface exists; the pinned
    admission integration for this exact service is bound; the service's actual
    SCM-read binPath carries the declared barrier flag; a primary request token,
    if present, exactly matches that record's immutable path/digest pair and a
    companion never carries one; and the service is reported stopped with pid
    zero, so the answer describes the exact object this owner is about to start.
    The barrier's cooperative wait remains a property of the pinned code that
    flag selects, and the handshake is separately observed under a bounded
    timeout after the start; nothing here is claimed as a kernel guarantee.
    """
    _surface(backend)
    record = _integration(backend, service_name)
    if type(service_image) is not dict or type(service_image.get("binary")) is not str:
        b.fail("ADMISSION_BARRIER_IMAGE_UNBOUND",
               service_name + " has no actual SCM service-image readback to check the barrier against; "
               "a configuration string is never accepted as evidence of the installed launch command")
    binary = service_image["binary"]
    # A command-line token, not a substring: the in-service consumer re-checks
    # this same flag against its own live launch command with the same token
    # boundaries, so a binPath that merely CONTAINS the flag selects nothing.
    if not exact_argument_present(binary, record["barrier_flag"]):
        b.fail("ADMISSION_BARRIER_FLAG_ABSENT",
               service_name + "'s actual binPath does not carry the declared barrier flag "
               + record["barrier_flag"] + ", so nothing in the installed launch command selects the "
               "barrier implementation and no birth-admitting start may proceed")
    request_count = request_argument_count(binary)
    request_path = record["bootstrap_request_path"]
    request_sha256 = record["bootstrap_request_sha256"]
    if request_count:
        if (record["service_role"] != "primary" or request_path is None
                or request_sha256 is None
                or not request_argument_matches(binary, request_path)):
            b.fail("ADMISSION_BARRIER_AUTOSTART_REQUEST",
                   service_name + "'s request argument is not the exact original-primary path and SHA-256 pin")
    elif request_path is not None or request_sha256 is not None:
        b.fail("ADMISSION_BARRIER_REQUEST_ABSENT",
               service_name + "'s pinned primary request is absent from its actual SCM command line")
    if service_image.get("state") != SERVICE_STOPPED or service_image.get("pid") != 0:
        b.fail("ADMISSION_BARRIER_SERVICE_NOT_STOPPED",
               service_name + " is not reported stopped with pid zero, so its admission barrier cannot "
               "have been provisioned before its own births")
    return {"service_name": service_name, "child_quiescence_available": True,
            "process_termination_observable": True, "proven_by": PROVEN_BY,
            "barrier_coverage": "PINNED_BINPATH_FLAG_AND_BOUND_HANDSHAKE_AND_OWNED_JOB_CENSUS"}


def provision(backend, service_name):
    """Create the four UNNAMED gate events for one service, before any start.

    No name is ever registered, so nothing here can collide with a barrier
    another process made and no other process can open these objects by name.
    Each object is re-read through GetKernelObjectSecurity and must present
    exactly the creation security policy and pinned owner-only shape. A
    self-relative descriptor's byte offsets are not part of that policy.
    A default or permissive DACL is refused even when its bytes match
    what it was asked to create. A refused provision known-closes only the
    HANDLEs this call itself acquired; no service effect has been attempted yet.
    """
    _surface(backend)
    record = _integration(backend, service_name)
    witness = _ensure_witness(backend)
    if service_name in witness.gates:
        b.fail("FENCE_GATE_ALREADY_PROVISIONED",
               service_name + " already holds owner gate objects; one barrier per service per owner")
    if witness.entries.get(service_name) is not None:
        b.fail("FENCE_ALREADY_BOUND", service_name + " already holds an unretired fence")
    bindings = gate_names(record["plan_sha256"], service_name)
    # The identity read is not decoration: it records WHICH principal this
    # barrier's handles will be handed to, and a backend that cannot name its own
    # token cannot claim the handoff went anywhere in particular.
    identity = backend.gate_owner_identity()
    events = {}
    created = []
    try:
        for role in GATE_ROLES:
            raw_sd = backend.admission_gate_sd()
            expected = _checked_gate_sd(raw_sd, role)
            handle = backend.admission_gate_create(raw_sd)
            created.append((role, handle))
            readback = backend.admission_gate_readback(handle)
            if _checked_gate_sd(readback, role) != expected:
                b.fail("FENCE_GATE_SD", "the gate event " + role + " does not read back its exact creation policy")
            events[role] = handle
    except BaseException:
        for _role, handle in reversed(created):
            handle.close()
        raise
    witness.gates[service_name] = {"events": events, "bindings": bindings,
                                   "owner_identity": identity, "delivery": None,
                                   "delivery_provenance": None, "handed_off": False,
                                   "attester": None, "attester_source": None,
                                   "handed_values": {}, "report_observed": False, "admitted": False,
                                   "closed": False, "drained_observed": False,
                                   "drained_total": None, "drained_live": frozenset()}
    return witness


def _checked_gate_sd(raw, role):
    """Semantic shape check on the gate object the backend actually created."""
    decoded = b.decode_sd(raw)
    if decoded["owner"] != b.SY or decoded["group"] != b.BA:
        b.fail("FENCE_GATE_SD", "the gate " + role + " is not the original owner's "
               "O:SYG:BA object, so this owner cannot be the TCB side of its barrier")
    if not decoded["control"] & 0x1000:
        b.fail("FENCE_GATE_SD", "the gate " + role + " DACL must remain protected")
    if tuple(decoded["aces"]) != ((0, 0, 0x001F0003, b.SY),):
        b.fail("FENCE_GATE_SD",
               "the gate " + role + " carries a DACL other than owner-only; an unnamed barrier "
               "needs no grant to built-in administrators or to any service SID, and a grant both "
               "identities match would advertise a separation that does not exist here")
    return (decoded["owner"], decoded["group"], decoded["control"], decoded["aces"])


def bind_delivery(backend, service_name, delivery, *, provenance, attester, attester_source):
    """Bind the channel plus the attester that may carry this service's gate handles.

    What this can honestly check, and what it cannot:

    * CHECKED - the caller's attester_source descriptor must match the pinned
      consumer source's relative path and digest. Handoff refuses unless the
      supplied attester accepts the exact pid+birth.
    * NOT CHECKED - provenance is a LABEL naming the channel, nothing more.  This
      check does not prove the callable came from the named source. This owner
      cannot verify a session key, a channel handshake or the peer's identity
      from the label. A real deployment therefore needs an
      unforgeable authenticated-session capability behind the attester; until the
      daemon/Broker owner ships one, this route is BLOCKED and no start may use it.
    """
    gate = _gate(backend, service_name)
    record = _integration(backend, service_name)
    if gate["handed_off"]:
        b.fail("FENCE_GATE_ALREADY_HANDED_OFF", service_name + " already received its gate handles")
    if (not callable(delivery) or not callable(attester)
            or type(provenance) is not str or not PROVENANCE_PATTERN.fullmatch(provenance)):
        b.fail("ADMISSION_DELIVERY_UNBOUND",
               service_name + " needs a delivery, a named channel and a handoff attester bound "
               "together, so gate handles can never be sent to a peer this owner cannot name")
    if (type(attester_source) is not dict
            or attester_source.get("barrier_source_relpath") != record["barrier_source_relpath"]
            or attester_source.get("barrier_source_sha256") != record["barrier_source_sha256"]):
        b.fail("ADMISSION_DELIVERY_ATTESTER_UNPINNED",
               service_name + "'s handoff attester does not come from the byte-pinned barrier source "
               + record["barrier_source_relpath"] + " this start re-proved, so the acceptor of the "
               "handles is not pinned code and no handle may be injected")
    gate["delivery"] = delivery
    gate["delivery_provenance"] = provenance
    gate["attester"] = attester
    gate["attester_source"] = dict(attester_source)
    return True


def handoff(backend, service_name):
    """Duplicate the four gate handles into the birth-proven service process.

    Only legal after the fence bound, because the bind is what proves the target
    process is the one this owner started (SCM-reported pid read in stable RUNNING
    plus the creation time on the original HANDLE).  The handoff re-opens a second
    HANDLE with PROCESS_DUP_HANDLE|PROCESS_QUERY_LIMITED_INFORMATION, re-reads the
    creation time on it, and refuses anything whose birth differs.  Each duplicate
    is created with exactly one event right, which the kernel then enforces on
    every operation through that handle in the service's own process.

    Once a duplicate exists it lives in the service and cannot be recalled, so a
    failure after the first publication leaves the attempt ambiguous; that is the
    honest behavior of a partial handoff, and the lifecycle records it as such.
    """
    _surface(backend)
    gate = _gate(backend, service_name)
    witness, entry = _require_entry(backend, service_name)
    if gate["handed_off"]:
        b.fail("FENCE_GATE_ALREADY_HANDED_OFF", service_name + " already received its gate handles")
    if gate["delivery"] is None:
        b.fail("ADMISSION_DELIVERY_UNBOUND",
               service_name + " has no authenticated startup channel bound, so its gate handles "
               "cannot be delivered to any peer this owner can name and no admission may open")
    try:
        accepted = gate["attester"](entry["pid"], entry["birth"])
    except BaseException as exc:
        b.fail("FENCE_GATE_ATTESTATION_FAILED",
               service_name + "'s pinned handoff attester raised " + type(exc).__name__
               + ", so the process this fence bound is not proven to be the peer on the other side "
               "of the startup channel and no handle is injected")
    if accepted is not True:
        b.fail("FENCE_GATE_ATTESTATION_REFUSED",
               service_name + "'s pinned handoff attester did not answer True for pid "
               + str(entry["pid"]) + " and this recorded birth, so the channel peer is unproven "
               "and no handle is injected")
    target = backend.admission_gate_target(entry["pid"])
    published = {}
    try:
        if backend.process_birth(target) != entry["birth"]:
            b.fail("FENCE_BIRTH_MISMATCH",
                   "the handoff target pid " + str(entry["pid"]) + " reports a creation time other than "
                   "the birth this fence bound, so no handle is injected into an unproven process")
        for role in GATE_ROLES:
            published[role] = backend.admission_gate_publish(
                target, gate["events"][role], GATE_SERVICE_MASKS[role])
    except BaseException:
        if published:
            gate["handed_values"] = published
            b.fail("FENCE_GATE_HANDOFF_PARTIAL",
                   service_name + "'s handle handoff stopped after " + repr(sorted(published))
                   + " was already injected into the service process; those handles cannot be recalled, "
                   "so this attempt is ambiguous and the fence is never retired")
        raise
    finally:
        target.close()
    try:
        gate["delivery"](published, gate["bindings"], entry["pid"], entry["birth"])
    except BaseException as exc:
        gate["handed_values"] = published
        raise b.BootstrapError(
            "FENCE_GATE_DELIVERY_UNKNOWN",
            service_name + "'s gate handles were injected but the authenticated channel did not "
            "confirm delivery (" + type(exc).__name__ + "); the handles cannot be recalled, so no "
            "admission opens and the fence stays bound") from exc
    gate["handed_values"] = published
    gate["handed_off"] = True
    return dict(published)


def _wait_gate(backend, handle, limit_s, code, message):
    deadline = _fence_clock() + limit_s
    while True:
        if backend.admission_event_wait(handle, int(FENCE_QUIESCENCE_POLL_S * 1000)):
            return
        if _fence_clock() >= deadline:
            raise b.BootstrapError(code, message)
        _fence_wait(FENCE_QUIESCENCE_POLL_S)


def await_report(backend, service_name):
    """Bounded wait for the service's authenticated barrier arrival.

    The REPORT object is unnamed and reachable only through the duplicate this
    owner injected into the birth-proven process with EVENT_MODIFY_STATE alone, so
    a signal there can only come from inside that process; the bind that preceded
    the handoff is what proved that process is the service this owner started (SCM
    pid read in stable RUNNING, creation time read on the original HANDLE).  The
    service holds its first birth until ADMIT opens.
    """
    gate = _gate(backend, service_name)
    if not gate["handed_off"]:
        b.fail("FENCE_GATE_NOT_HANDED_OFF",
               service_name + " was never handed its gate handles, so a signal on this owner's private "
               "unnamed event cannot be that service's assertion and no admission opens")
    _wait_gate(backend, gate["events"]["report"], GATE_HANDSHAKE_LIMIT_S,
               "FENCE_GATE_REPORT_TIMEOUT",
               service_name + " received its admission barrier but never asserted on the handed REPORT "
               "handle inside the bounded window; no admission opens, so no child can be born unbound")
    gate["report_observed"] = True
    return True


def _entry_limits(job, backend):
    limits = backend.fence_job_limits(job)
    flags = int(limits.basic.limit_flags)
    if flags & JOB_BREAKAWAY_FLAGS:
        b.fail("FENCE_BREAKAWAY_ARMED", "the owner fence unexpectedly permits breakaway; the chain is not closed")
    if flags & JOB_ACTIVE_PROCESS_LIMIT:
        b.fail("FENCE_FOREIGN_JOB_LIMIT",
               "the owner fence carries JOB_OBJECT_LIMIT_ACTIVE_PROCESS, a limit this witness never sets: "
               "the documented behavior of an over-limit association is that the process is terminated, so "
               "no child census or stop may be built on it")
    return limits


def _outside_descendants(backend, chain_pids):
    """Live processes whose recorded parent-pid chain reaches the chain but that
    are not inside the owner fence chain themselves.  Point-in-time hint only: it
    catches a process that was never inside the fence, and an absence proves
    nothing by itself."""
    rows = backend.process_snapshot()
    parent_of = {}
    for pid, parent in rows:
        parent_of.setdefault(pid, parent)
    found = []
    for pid, parent in rows:
        if pid in chain_pids:
            continue
        cursor, depth = parent, 0
        while depth <= FENCE_ANCESTRY_DEPTH:
            if cursor in chain_pids:
                found.append(pid)
                break
            cursor = parent_of.get(cursor)
            if cursor is None:
                break
            depth += 1
    return tuple(sorted(found))


def bind(backend, service_name, pid, birth):
    """Bind the REPORT-authenticated, birth-proven service process into the fence.

    Admission is still closed at this point, so a cooperative service cannot
    have birthed anything yet; a live out-of-band descendant is refused with
    every object retained.  The fence Job is created limit-free and stays
    limit-free for its whole life: no kernel limit is ever armed on it.
    """
    _surface(backend)
    _integration(backend, service_name)
    gate = _gate(backend, service_name)
    if gate["admitted"]:
        b.fail("FENCE_BOUND_AFTER_ADMISSION",
               service_name + "'s admission opened before the fence bound; a retroactive bind would leave "
               "every pre-bind birth outside the chain, so this attempt is refused")
    if gate["handed_off"]:
        b.fail("FENCE_BOUND_AFTER_HANDOFF",
               service_name + "'s gate handles reached a service process before this fence bound; a bind "
               "after the handoff would leave every pre-bind birth outside the chain, so this is refused")
    if (type(pid) is not int or not 0 < pid <= 0xFFFFFFFF
            or type(birth) is not int or not 0 < birth < 1 << 64):
        b.fail("FENCE_BIRTH", "bind requires the exact recorded service pid and creation time")
    witness = _ensure_witness(backend)
    previous = witness.entries.get(service_name)
    if previous is not None and not previous["retired"]:
        b.fail("FENCE_ALREADY_BOUND", "this backend already holds an unretired fence for " + service_name)
    if previous is not None and not witness.proven_retired():
        b.fail("FENCE_PREVIOUS_UNPROVEN",
               "the previous fence for " + service_name + " never completed its proof, so no new fence binds")
    job = backend.fence_job_open()
    fence_process = backend.fence_open_service_process(pid)
    try:
        if backend.process_birth(fence_process) != birth:
            b.fail("FENCE_BIRTH_MISMATCH",
                   "the fence process HANDLE opened for pid " + str(pid) + " reports a creation time other "
                   "than the birth recorded at this owner's start; a recycled pid is never bound")
        limits = backend.fence_job_limits(job)
        if int(limits.basic.limit_flags) != 0:
            b.fail("FENCE_JOB_STATE", "the freshly created fence Job is not limit-free")
        backend.fence_assign(job, fence_process)
        ids = backend.fence_job_process_ids(job)
        total, active, _terminated = backend.fence_job_accounting(job)
        if ids != (pid,) or total != 1 or active != 1:
            b.fail("FENCE_CHAIN_MISMATCH",
                   "the owner fence does not report exactly the one started service process (ids="
                   + repr(ids) + " total=" + str(total) + " active=" + str(active) + ")")
        outside = _outside_descendants(backend, {pid})
        if outside:
            b.fail("FENCE_PREBIND_BIRTH",
                   "processes " + repr(outside) + " already descend from " + service_name
                   + " although admission never opened before this bind; a non-cooperative birth left stop "
                   "safety unprovable, so this start is ambiguous and every resource is retained")
    except BaseException:
        # The acquired fence Job and process HANDLE stay open: an ambiguous or
        # refused lifecycle retains the objects of what was attempted instead
        # of dropping the witness of the attempt itself.
        raise
    witness.entries[service_name] = {"job": job, "process": fence_process, "pid": pid, "birth": birth,
                                     "children": {}, "proven": None, "retired": False}
    return witness


def admit(backend, service_name):
    """Open admission only after the fence bound: every later birth inherits it."""
    gate = _gate(backend, service_name)
    witness = _ensure_witness(backend)
    if witness.entries.get(service_name) is None:
        b.fail("FENCE_NOT_BOUND",
               service_name + "'s fence must bind before its admission opens; an admitted unbound "
               "service could birth outside every owner object")
    backend.admission_event_set(gate["events"]["admit"])
    gate["admitted"] = True
    return True


def close_gate(backend, service_name):
    """Refuse further admission and signal the cooperative drain request."""
    gate = _gate(backend, service_name)
    if gate["closed"]:
        return True
    backend.admission_event_reset(gate["events"]["admit"])
    backend.admission_event_set(gate["events"]["close"])
    gate["closed"] = True
    return True


def await_drained(backend, service_name):
    """Bounded wait for the drain acknowledgment, then snapshot the census count.

    The accounting total taken immediately after the DRAINED signal is the
    baseline for the no-new-birth verification at the stop boundary: it is read
    from the owner's own Job object, so any later association is visible as a
    count change even when the process lived too briefly to be seen live.
    """
    gate = _gate(backend, service_name)
    if not gate["closed"]:
        b.fail("FENCE_GATE_NOT_CLOSED", service_name + "'s admission must close before any drain is awaited")
    _wait_gate(backend, gate["events"]["drained"], GATE_DRAIN_LIMIT_S,
               "FENCE_GATE_DRAIN_TIMEOUT",
               service_name + " never acknowledged the admission drain on the DRAINED handle this owner "
               + "handed it inside the bounded window; no STOP is issued and the gate remains closed")
    witness, entry = _require_entry(backend, service_name)
    total, _active, _terminated = backend.fence_job_accounting(entry["job"])
    gate["drained_total"] = total
    gate["drained_live"] = frozenset(backend.fence_job_process_ids(entry["job"]))
    gate["drained_observed"] = True
    return True


def readmit(backend, service_name):
    """Never reopen a service after its one-way close has been attempted."""
    gate = _gate(backend, service_name)
    if not gate["closed"]:
        return False
    b.fail("FENCE_READMIT_FORBIDDEN",
           service_name + " has a one-way admission barrier and cannot be reopened")


def unprovision(backend, service_name):
    """Known-close a gate this owner provisioned but never started a service against.

    Only legal while no fence entry exists for the service: the start preflight
    provisions BOTH services' gates before the first StartServiceW, and a
    refusal there must leave no orphan named barrier behind.  Closing an
    owner-created event HANDLE this owner still holds cannot affect any other
    object; once anything is bound or admitted, retire is the only teardown.
    """
    witness = _witness(backend)
    gate = witness.gates.get(service_name) if witness is not None else None
    if gate is None:
        return False
    if witness.entries.get(service_name) is not None:
        b.fail("FENCE_GATE_IN_USE",
               service_name + "'s gate backs a bound fence and can only retire through the full proof")
    for role in GATE_ROLES:
        gate["events"][role].close()
    del witness.gates[service_name]
    return True


def prove(backend, service_name, pid):
    """After close+drain: prove the fence chain is exactly the live service.

    The answer is accepted only from the owner's own Job object.  A child that
    was ever seen live left its own original HANDLE plus birth, and that HANDLE
    must signal with a real exit code.  Nothing is armed and nothing is
    terminated: the fence is limit-free, and any limit found on it refuses the
    route. A refusal keeps admission closed and raises a BootstrapError that
    the lifecycle gate wraps as LIFECYCLE_CHILD_QUIESCENCE_UNPROVEN.
    """
    witness, entry = _require_entry(backend, service_name)
    gate = _gate(backend, service_name)
    if not (gate["closed"] and gate["drained_observed"]):
        b.fail("FENCE_GATE_NOT_DRAINED",
               service_name + " proves a fence only after admission closed AND the service acknowledged its "
               "drain; anything earlier leaves a decided-but-unseen birth inside the window this witness "
               "would otherwise claim to have closed")
    if entry["retired"]:
        b.fail("FENCE_ALREADY_RETIRED", "the fence for " + service_name + " was already retired")
    if entry["pid"] != pid:
        b.fail("FENCE_PID_MISMATCH",
               "the lifecycle asks about pid " + str(pid) + " but this fence is bound to the birth-proven "
               + str(entry["pid"]) + "; no re-opened pid is answered")
    job = entry["job"]
    if backend.fence_wait(entry["process"], 0):
        b.fail("FENCE_SERVICE_EXITED",
               "the service process joined in this fence exited outside the stop route before quiescence "
               "was proven; its children were never fenced through a settled stop")
    _entry_limits(job, backend)
    baseline = gate["drained_total"]
    drained_live = gate["drained_live"]
    deadline = _fence_clock() + FENCE_QUIESCENCE_LIMIT_S
    while True:
        ids = backend.fence_job_process_ids(job)
        for child_pid in ids:
            if child_pid == entry["pid"] or child_pid in entry["children"]:
                continue
            child = backend.open_service_process(child_pid)
            entry["children"][child_pid] = {"handle": child, "birth": backend.process_birth(child)}
        total, active, terminated = backend.fence_job_accounting(job)
        _entry_limits(job, backend)
        joined_after_drain = len({pid for pid in entry["children"] if pid not in drained_live})
        if total > baseline + joined_after_drain:
            b.fail("FENCE_BIRTH_AFTER_DRAIN",
                   "the owner Job for " + service_name + " counted " + str(total) + " processes ever "
                   + "associated although its drain baseline was " + str(baseline) + " and only "
                   + str(joined_after_drain) + " later associations ever left a live witness; an "
                   "association followed the drain acknowledgment without one, so this service does not "
                   "honor its barrier and no STOP is issued.  The test is deliberately conservative: an "
                   "association that joined right around the acknowledgment refuses this stop too, and a "
                   "refusal retains the closed admission gate.")
        chain = set(ids)
        outside = _outside_descendants(backend, chain)
        if outside:
            b.fail("FENCE_ESCAPED_DESCENDANTS",
                   "processes " + repr(outside) + " descend from " + service_name
                   + " but sit outside the owner fence; stopping could terminate work this installer never "
                   "owned or observed, so no STOP is issued")
        if ids == (entry["pid"],) and active == 1:
            exits = {}
            for child_pid, record in entry["children"].items():
                if not backend.fence_wait(record["handle"], 0):
                    b.fail("FENCE_CHILD_INCONSISTENT",
                           "pid " + str(child_pid) + " left the fence live set yet its original HANDLE has "
                           "not signaled; that contradiction is never resolved by assumption")
                exits[child_pid] = backend.process_exit_code(record["handle"])
            entry["proven"] = {"live_child_pids": (), "children_exit_codes": exits,
                               "total_processes": total, "terminated_processes": terminated,
                               "accounting_total_at_drain": baseline,
                               "children_witnessed": len(entry["children"]),
                               "gate_closed_before_proof": True, "drain_ack_observed_before_proof": True,
                               "job_limits_armed": False}
            return {"service_name": service_name, "pid": pid,
                    "live_child_pids": (), "proven_by": PROVEN_BY}
        if _fence_clock() >= deadline:
            live = tuple(child_pid for child_pid in ids if child_pid != entry["pid"])
            raise b.BootstrapError("FENCE_CHILDREN_STILL_LIVE",
                                   "the owner fence for " + service_name + " still reports live chain members "
                                   + repr(live) + " (total=" + str(total) + ") inside the bounded window; "
                                   "admission stays closed and no STOP was issued")
        _fence_wait(FENCE_QUIESCENCE_POLL_S)


def _require_entry(backend, service_name):
    witness = _witness(backend)
    entry = witness.entries.get(service_name) if witness is not None else None
    if entry is None:
        b.fail("LIFECYCLE_CHILD_QUIESCENCE_UNAVAILABLE",
               "no owner fence is bound for " + str(service_name) + "; a service this owner never fenced "
               "is never stopped, and no daemon-reported value substitutes for the bound Job object")
    return witness, entry


def retire(backend, service_name):
    """Prove the whole chain terminated, then known-close every witness HANDLE.

    The residue answer is read from THIS owner's Job object: its live
    process-id list must be empty, its aggregated accounting must report zero
    active processes, and its total-ever-associated count must be exactly what
    the acceptance recorded, so no process can have entered the fence between
    the quiescence proof and the stop.  The fence never carried a limit, so this
    is a census of what happened, not an intervention.  Waiting on the Job
    HANDLE's signaled state would be wrong: that state is documented for
    processes terminated because the end-of-job time limit was exceeded, so a
    job whose processes exited normally keeps an unsignaled handle and offers no
    all-exited answer at all.  Every observed child HANDLE and the bound service
    HANDLE must also signal.  The gate event objects close last: until the chain
    is proven empty, admission stays closed so no birth can enter behind the
    retiring witness.
    """
    witness, entry = _require_entry(backend, service_name)
    if entry["proven"] is None:
        b.fail("FENCE_NOT_PROVEN",
               service_name + " retires a fence only after the owner's fence proved the service itself live "
               "and every observed child terminated on its original HANDLE")
    if entry["retired"]:
        return True
    accepted_total = entry["proven"]["total_processes"]
    deadline = _fence_clock() + FENCE_TERMINATION_LIMIT_MS / 1000.0
    while True:
        ids = backend.fence_job_process_ids(entry["job"])
        total, active, terminated = backend.fence_job_accounting(entry["job"])
        _entry_limits(entry["job"], backend)
        if total != accepted_total:
            b.fail("FENCE_BIRTH_DURING_STOP",
                   str(total - accepted_total) + " new process association(s) entered the " + service_name
                   + " fence after its quiescence proof, so this service birthed behind its own closed "
                   + "admission gate; the stop is unresolved and every object is retained")
        if ids == () and active == 0:
            break
        if _fence_clock() >= deadline:
            raise b.BootstrapError("FENCE_CHAIN_NOT_EMPTY",
                                   "every process that joined the " + service_name
                                   + " fence must leave the live chain before the fence retires; the owner's Job "
                                   "object still reports live pids " + repr(ids) + " (active=" + str(active)
                                   + " total=" + str(total) + "), so no residue claim exists and every fence "
                                   "HANDLE is retained")
        _fence_wait(FENCE_QUIESCENCE_POLL_S)
    for child_pid, record in entry["children"].items():
        if not backend.fence_wait(record["handle"], 0):
            b.fail("FENCE_CHILD_UNSIGNALED",
                   "pid " + str(child_pid) + " left the live set but its original HANDLE has not signaled")
        record["handle"].close()
    if not backend.fence_wait(entry["process"], 0):
        b.fail("FENCE_PROCESS_UNSIGNALED",
               "the fence chain for " + service_name + " reports no live process yet the original process "
               "HANDLE bound at start has not signaled; that contradiction is never resolved by assumption")
    gate = _gate(backend, service_name)
    if not gate["closed"] or not gate["drained_observed"]:
        b.fail("FENCE_GATE_NOT_CLOSED",
               service_name + " retires only through a gate that was closed and drained before the stop")
    entry["process"].close()
    entry["job"].close()
    for role in GATE_ROLES:
        gate["events"][role].close()
    del witness.gates[service_name]
    entry["proven"] = {**entry["proven"], "chain_live_pids_at_retire": (), "chain_active_at_retire": 0,
                       "chain_total_processes": total, "chain_terminated_processes": terminated,
                       "no_join_after_acceptance": True, "gate_handles_closed": True}
    entry["retired"] = True
    return True


def proven_retired(backend):
    witness = _witness(backend)
    return witness is not None and witness.proven_retired() is True

