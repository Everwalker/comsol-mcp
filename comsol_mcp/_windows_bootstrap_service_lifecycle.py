"""W30 bounded SCM service lifecycle for the original Bootstrap owner only.

The original in-process Bootstrap owner defines guarded start and stop for
the separate primary RESTRICTED (SID type 3) service and its distinct
UNRESTRICTED (SID type 1) companion.  The native effect path remains
gated by the pre-birth admission barrier and the owner fence witness in
_windows_bootstrap_service_quiescence, reachable only from the pinned
broker-profile admission declaration.  Authority is
never self-reported: every operation requires both exact approved plan
digests (the primary plan and the companion plan this owner actually
installed), the same already-capable local-administrator token context the
install required, and live readback that both service objects still match
the original pinned SCM config, raw service security descriptors, actual
service SIDs and the pinned broker binary/config bytes and ACLs.  The
installed services keep their query-only service-SID rights: a lifecycle
operation never adds an ACE, never weakens a SID pin, and the primary
daemon is never granted start/stop/config rights through this path.

Start order is companion (broker) then primary. A receipted stop closes both
effect gates, stops and removes the companion, transfers its genuine RESTORE
while the primary remains running, and then stops the primary. The legacy
unreceipted stop orders primary then companion. Each attempt issues exactly one StartServiceW or
ControlServiceW(SERVICE_CONTROL_STOP) per service through a freshly opened
query-plus-start (0x14) or query-plus-stop (0x24) handle, followed only by
QueryServiceStatusEx observations inside a bounded window.  An ambiguous
start or stop is never retried and never compensated by an action on the
other service: it leaves the owner in the terminal AMBIGUOUS lifecycle
phase, refuses every further lifecycle effect and every restore, and
retains all installed resources for the local administrator to decide.
Bootstrap.restore itself refuses restore while either owned service runs or
an attempt is ambiguous.

Two preconditions bound the effects, and both fail closed:

* Before any start, the complete original static inventory comparison runs
  (Bootstrap._compare): every owned install-tree object re-read through its
  original HANDLE and again fresh by path (identity, bytes, raw security
  descriptor, label), the plan's source/anchor pins, and the frozen profile/
  broker-config chain.  A pinned python.exe image, -B/-I flags or an
  interpreter hash prove nothing about the imported module tree or its
  cache provenance, so only the whole pass counts, and a pass that cannot be
  performed (missing original HANDLE, unproven owned children, any tree or
  ACL drift) refuses the start before any SCM call.

* Before any START, that same witness must already be reachable, so a start can
  never strand a live pair with no authorized clean stop or restore route.  A
  service whose runtime child resources this owner cannot later observe is not
  started at all.  Reachable means the whole pre-birth admission barrier is
  already bound for BOTH services: the witness SDK surface, and the admission
  integration record derived ONLY from the pinned broker-profile admission
  declaration (protocol, one barrier binPath flag, the barrier consumer's owned
  source path and digest, exact service name and the readback-pinned service
  SID) AND verified against the install: each service's binPath, both the one
  pinned at install and the one the SCM reports live, must really carry that
  flag; the named consumer source must be an owned byte-pinned install-tree
  object whose digest matches; and the service must be reported stopped with pid
  zero. A config string that no installed code ever reads proves nothing about
  the code, so it is never sufficient on its own. The plan materializer emits
  the declaration from byte-pinned consumer source. The owner still requires an
  authenticated channel and bound witness; missing components refuse startup
  before any SCM effect.

* Before any STOP, the exact original runtime resource owner must prove that
  the service parents no live child process.  A service can hold private
  desktops and kill-on-close Job objects around real COMSOL children, so a
  STOP can terminate work this installer never owned or observed.  The only
  accepted witness is an actual observation this owner can check, obtained
  from HANDLEs it owns, naming the recorded pid and reporting an empty live
  child set.  The route the lifecycle actually runs: gate objects provisioned
  (UNNAMED, owner-only SD, never addressable by name) before any StartServiceW;
  the service reports RUNNING and this owner binds the birth-proven process into
  its fence FIRST, then duplicates the four gate HANDLEs into that exact process
  - each carrying only the one event right its role needs - through the
  authenticated startup channel, and only then does the service assert on the
  handed REPORT handle before its first birth; admission opens after that.  A
  named barrier with a per-side DACL is not available here: this Bootstrap actor
  and the fenced services share the LocalSystem account, so no grantee SID can be
  claimed to belong to one side alone (see _windows_bootstrap_service_quiescence).
  The startup channel and the handoff attester belong to the daemon/Broker
  components; with no channel bound this lifecycle refuses the start before any
  SCM effect, and that state is BLOCKED, not a pass.  The fence binds the birth-proven
  process BEFORE admission opens, so every admitted birth inherits the owner's
  Job (desktops are irrelevant to Job membership) and Job assignment is never
  relied on retroactively.  A pre-bind birth is detectable only while it is still
  live: an already-exited pre-bind child leaves nothing in the Job's
  total-association count, which starts at the bind, and nothing in a
  point-in-time snapshot, so the fenced service's own default-closed start path is
  a requirement of this route, not an optional extra.  Stop closes admission,
  takes the service's DRAINED acknowledgment, and then proves the live chain from
  the owner's Job, which
  stays limit-free for its whole life.  No kernel limit is ever armed: the
  documented effect of an over-limit association is that the process is
  TERMINATED, so an active-process limit could kill children this owner only
  meant to count, and it is not used.  What replaces it is detection rather than
  prevention -- the count of processes that ever associated with the fence is
  monotonic, so a birth after the drain acknowledgment, or between the
  quiescence proof and the STOP, shows up as a count change and refuses the
  stop, and a child still live inside the fence refuses it outright; every chain
  answer is a
  direct QueryInformationJobObject read on the owner's Job HANDLE, never a Job
  completion-port message (documented not guaranteed to arrive).  A daemon or
  service report remains bookkeeping and is never accepted as proof here.
  A failed gate step leaves admission closed, marks the lifecycle ambiguous,
  retains the original handles, and issues no STOP or automatic retry.
  The QueryServiceStatusEx pid is only ever
  read in the stable RUNNING state; START_PENDING/STOP_PENDING pids are
  documented as unreliable and never opened.  The native Job/event
  behavior involved is NOT_RUN: the offline checks run the shipped refusal and
  the full barrier route against a modelled kernel only, never evidence that
  native start/stop works.

Liveness is judged by liveness_drift against the exact observation this
owner recorded, so legitimately runtime-changing SCM status counters
(state, controls accepted, exit codes, checkpoint, wait hint, pid) never
produce false drift, while state and pid must still equal the recorded
observation.  The birth of a started service is read on the ORIGINAL process
HANDLE the owner opened for that pid (PROCESS_QUERY_LIMITED_INFORMATION plus
SYNCHRONIZE only) and that HANDLE is retained across the stop: every later
comparison re-reads GetProcessTimes on it instead of re-opening a pid, and a
claimed stop is only accepted after WaitForSingleObject reports the process
object signaled plus GetExitCodeProcess reports a real exit code.  An
unsignaled process keeps the lifecycle AMBIGUOUS with the HANDLE retained,
and restore refuses until that termination is proven.  A pid replacement in
the window between a status query and the process open is narrowed, not
excluded (the pid is re-read on the same SCM handle after the open); native
Windows SCM behavior remains NOT_RUN and nothing here is native acceptance.

Receipt linkage: the original companion installer can mint and verify its
own in-process APPLY/RESTORE receipts. The host.change broker-SID leaf cannot
mint the same pair because Bootstrap already created the companion with SID
type 1, and it refuses an already-configured service. A durable authenticated
cross-process link to the original installer remains unimplemented. This
lifecycle binds authority to the original plan digests and never treats a
daemon-authored receipt or bookkeeping as proof of the installer effect.

Host-effect restoration: before ANY stop control reaches the companion (SID1
broker), the original owner must prove by its own read on the live host
through the documented Firewallapi and Filter Platform APIs that no
profile-pinned loopback exemption target and no profile-pinned WFP
provider/sublayer/filter object is present
(_windows_bootstrap_host_restore_guard). The witness runs once effect-free
while admission is still open (a refusal then leaves the pair running and the
stop retryable) and again after both barriers are closed and drained, the
closest point the owner controls to the STOP control; a refusal there follows
the post-close rule (ambiguous, retained, no control call). Before the
companion's SCM object is ever removed, the same guard binds the documented
last-reference destruction of the broker's process-scoped WindowStation/
Desktop/Job references to the retained-original-HANDLE termination witness.
Pre-exit per-object desktop attestation is NOT claimed: no such broker-side
lane exists in this tree and the guard records it as unavailable, never
stubbed.  The post-CLOSE host-effect RPC window is bounded by the pinned
effect-slot contract (the broker takes one fence slot around every mutation
frame and re-asks the fence before claiming; the pinned consumer's
open_effect/state latch is one-lock, its drain waits for every held slot, and
DRAINED latches one-way): the guard re-proves the companion's pinned files
and the barrier consumer node's bytes at both witnesses, so the proof binds
that actual contract, not an assumption of it.
"""
from __future__ import annotations

import re
import time

from . import _windows_host_bootstrap as b
from . import _windows_bootstrap_service_quiescence as fence
from . import _windows_bootstrap_host_restore_guard as host_restore

# Bounded post-effect observation.  The clock/wait hooks are module-private
# so software tests replace the passage of time without touching any guard,
# exactly like the service-delete observation hooks.
LIFECYCLE_OBSERVATION_LIMIT_S = 10.0
LIFECYCLE_POLL_INTERVAL_S = 0.25
LIFECYCLE_TERMINATION_LIMIT_MS = 30_000
SERVICE_STOPPED, SERVICE_RUNNING = 1, 4
STOP_CONTROL = 1  # SERVICE_CONTROL_STOP
# The SCM entrypoint flag that makes the daemon auto-run one pinned private
# request (including child births) at service start before any owner fence
# could bind.  A service whose pinned readback binPath carries it is never
# started through this lifecycle.  The definition lives with the barrier that
# refuses it, so the two guards can never drift apart.
AUTOSTART_REQUEST_FLAG = fence.BARRIER_FORBIDDEN_AUTOSTART_FLAG
# The only accepted shape of a child-quiescence witness, and the only accepted
# provenance: an actual query on a Job object HANDLE this owner owns.
CHILD_QUIESCENCE_KEYS = {"service_name", "pid", "live_child_pids", "proven_by"}
QUIESCENCE_PROVENANCE = "ORIGINAL_OWNED_JOB_QUERY"
# The capability answer a start needs: the same owned-HANDLE witness must already
# be reachable for both services before either one is started.
CAPABILITY_KEYS = {"service_name", "child_quiescence_available",
                   "process_termination_observable", "proven_by", "barrier_coverage"}


def _lifecycle_clock():
    return time.monotonic()


def _lifecycle_wait(seconds):
    time.sleep(seconds)


def _authority(bootstrap, approved_plan_sha256, approved_companion_plan_sha256):
    if (type(approved_plan_sha256) is not str
            or approved_plan_sha256 != bootstrap.intent.sha256
            or approved_companion_plan_sha256 != bootstrap._companion.intent.sha256
            or type(approved_companion_plan_sha256) is not str):
        b.fail("LIFECYCLE_APPROVAL_REQUIRED",
               "explicit exact local administrator approval of both installed plans required")


def _actor_context(bootstrap):
    """The same already-capable actor the install needed; no privilege is acquired.

    The static source/anchor and frozen configuration proofs are not repeated
    here: the full Bootstrap._compare() pass below covers them.
    """
    context = bootstrap.backend.context()
    if not (context.get("elevated_admin") and context.get("can_assign_SYSTEM_owner")):
        b.fail("SYSTEM_OWNER_CONTEXT_REQUIRED",
               "the same already capable local administrator actor is required; no privilege is acquired here")


def _stopped_witness(bootstrap, companion):
    """Live readback that both services are stopped and exactly the original pins."""
    backend = bootstrap.backend
    if bootstrap._lifecycle["phase"] == "STOPPED" and not bootstrap._lifecycle_exit_proven():
        b.fail("LIFECYCLE_EXIT_UNPROVEN",
               "a claimed stop whose original process HANDLE never proved termination is not a settled state")
    actual = backend.service_image(bootstrap.service)
    if bootstrap._lifecycle["phase"] == "NEVER":
        if (b.service_image_pinned_drift(actual, bootstrap.service_image)
                or actual["state"] != SERVICE_STOPPED or actual["pid"] != 0
                or actual.get("dependents")):
            b.fail("SERVICE_DRIFT", "primary config/raw SD/status differs or is live before a lifecycle effect")
    else:
        drift = b.liveness_drift(actual, bootstrap.service_image,
                                 {"state": SERVICE_STOPPED, "pid": 0, "birth": 0})
        if drift:
            b.fail("SERVICE_DRIFT", "primary differs outside stopped liveness before a lifecycle effect ("
                   + ",".join(drift) + ")")
    backend.compare_service_name(bootstrap.manager, bootstrap.intent.service_name, actual)
    if backend.lookup_service_sid(bootstrap.intent.service_name) != bootstrap.service_sid:
        b.fail("SERVICE_SID", "actual primary service SID differs from the original installer readback")
    if companion.state == "RESTORED":
        if not (bootstrap._companion_restored and bootstrap._lifecycle.get("receipted_stop")):
            b.fail("COMPANION_RESTORE_UNPROVEN", "companion removal is not owned by the receipted stop")
        from ._windows_bootstrap_companion_receipts import verify_restore_receipt
        verify_restore_receipt(companion, companion._restore_receipt)
    else:
        companion.compare()
    companion._verify_primary_untouched(None if bootstrap._lifecycle["phase"] == "NEVER"
                                        else {"state": SERVICE_STOPPED, "pid": 0, "birth": 0})


def _running_witness(bootstrap, companion):
    """Live readback that both services run exactly as this owner recorded them."""
    backend = bootstrap.backend
    primary = bootstrap._lifecycle["primary"]
    actual = backend.service_image(bootstrap.service)
    drift = b.liveness_drift(actual, bootstrap.service_image, primary)
    if drift:
        b.fail("SERVICE_DRIFT", "primary differs outside the recorded liveness (" + ",".join(drift) + ")")
    process = bootstrap._lifecycle["processes"].get("primary")
    if process is None or process.closed:
        b.fail("PROCESS_HANDLE_UNRETAINED",
               "the running primary must stay bound to the ORIGINAL process HANDLE opened at its start")
    if backend.process_birth(process) != primary["birth"]:
        b.fail("PROCESS_BIRTH_DRIFT",
               "the retained primary process HANDLE reports a creation time other than the recorded birth")
    backend.compare_service_name_liveness(bootstrap.manager, bootstrap.intent.service_name,
                                          actual, primary)
    if backend.lookup_service_sid(bootstrap.intent.service_name) != bootstrap.service_sid:
        b.fail("SERVICE_SID", "actual primary service SID differs from the original installer readback")
    companion.compare()
    companion._verify_primary_untouched(primary)


def _await_stable(backend, handle, want):
    deadline = _lifecycle_clock() + LIFECYCLE_OBSERVATION_LIMIT_S
    while True:
        status = backend.service_status(handle)
        stable = (status["state"] == SERVICE_RUNNING and status["pid"] > 0
                  if want == "running" else
                  status["state"] == SERVICE_STOPPED and status["pid"] == 0)
        if stable:
            return status
        if _lifecycle_clock() >= deadline:
            b.fail("LIFECYCLE_OBSERVATION_AMBIGUOUS",
                   "the SCM did not report a stable " + want + " state within the bounded window"
                   + " (last state=" + str(status["state"]) + " pid=" + str(status["pid"])
                   + "); no retry, resources retained")
        _lifecycle_wait(LIFECYCLE_POLL_INTERVAL_S)


def _start_one(bootstrap, key, manager, name):
    backend = bootstrap.backend
    handle = backend.service_lifecycle_handle(manager, name, start=True)
    try:
        backend.start_service(handle)  # exactly one attempt; never replayed
        status = _await_stable(backend, handle, "running")
        pid = status["pid"]
        # The original HANDLE for that pid is opened and RETAINED, and the pid is
        # re-read on this same SCM handle afterwards: a pid that already changed
        # is refused rather than recorded.  The remaining window between the
        # stable status and this open is narrowed, not closed, and is stated as
        # NOT_RUN native behavior.
        process = backend.open_service_process(pid)
        bootstrap._lifecycle["processes"][key] = process
        if backend.service_status(handle)["pid"] != pid:
            b.fail("PROCESS_ID_UNBOUND",
                   "the running service pid changed between the status read and the original process open")
        birth = backend.process_birth(process)
    finally:
        handle.close()
    return {"state": SERVICE_RUNNING, "pid": pid, "birth": birth}


def _stop_one(bootstrap, key, manager, name):
    backend = bootstrap.backend
    process = bootstrap._lifecycle["processes"].get(key)
    recorded = bootstrap._lifecycle[key]
    if (process is None or process.closed or type(recorded) is not dict
            or type(recorded.get("pid")) is not int or recorded["pid"] <= 0):
        b.fail("PROCESS_HANDLE_UNRETAINED",
               "stop requires the still-retained original process HANDLE of the service this owner started")
    handle = backend.service_lifecycle_handle(manager, name, start=False)
    try:
        backend.stop_service(handle)  # exactly one attempt; never replayed
        _await_stable(backend, handle, "stopped")
    finally:
        handle.close()
    # A stopped SCM report with pid zero is not the end of the witness: the same
    # retained HANDLE must signal and report a real exit code, otherwise nothing
    # may be claimed about this process and the HANDLE stays open.
    exit_code = backend.process_termination(process, timeout_ms=LIFECYCLE_TERMINATION_LIMIT_MS)
    if exit_code is None:
        b.fail("LIFECYCLE_PROCESS_TERMINATION_UNPROVEN",
               "the SCM reports " + name + " stopped but the retained original process HANDLE did not signal;"
               + " no retry, the HANDLE is retained and every later lifecycle action refuses")
    process.close()
    bootstrap._lifecycle["exit"][key] = {"pid": recorded["pid"], "birth": recorded["birth"],
                                        "exit_code": exit_code, "handle_closed": True}
    return {"state": SERVICE_STOPPED, "pid": 0, "birth": 0}


def _stop_route_gate(bootstrap):
    """Refuse any start unless an authorized clean stop route already exists."""
    backend = bootstrap.backend
    # The answer is checked against the LIVE SCM config readback of each owned
    # service: the declared barrier flag must be in the actual binPath the SCM
    # will exec, and the service must be stopped with pid zero, so it describes
    # the exact object about to be started.  A pinned declaration whose flag the
    # installed binPath does not carry keeps the gate closed.
    for target in (bootstrap._companion, bootstrap):
        name = target.intent.service_name
        service_image = backend.service_image(target.service)
        try:
            capability = backend.service_child_quiescence_capability(name, service_image)
        except b.BootstrapError as exc:
            raise b.BootstrapError(
                "LIFECYCLE_NO_CLEAN_STOP_ROUTE",
                "nothing is started because the exact original runtime resource owner cannot supply the "
                "child-quiescence/exit witness a clean stop of " + name + " requires (cause "
                + str(exc.code) + ")", owner=bootstrap) from exc
        if (type(capability) is not dict or set(capability) != CAPABILITY_KEYS
                or capability["service_name"] != name
                or capability["proven_by"] != QUIESCENCE_PROVENANCE
                or capability["barrier_coverage"]
                != "PINNED_BINPATH_FLAG_AND_BOUND_HANDSHAKE_AND_OWNED_JOB_CENSUS"
                or capability["child_quiescence_available"] is not True
                or capability["process_termination_observable"] is not True):
            b.fail("LIFECYCLE_NO_CLEAN_STOP_ROUTE",
                   name + " has no verified clean stop route, so starting it would strand a live pair")


def _child_quiescence_gate(bootstrap):
    """Refuse before ANY stop unless the closed barrier proves the chain quiescent.

    Per service: close admission (ResetEvent ADMIT, signal CLOSE), take the
    service's DRAINED acknowledgment, and prove from the owner's own limit-free
    Job that the live chain is exactly the service.  Nothing is armed at any
    point: the documented effect of an over-limit association is that the
    process is terminated, so a JOB_OBJECT_LIMIT_ACTIVE_PROCESS backstop could
    kill children this owner only meant to count, and it is not used.  The
    fence's monotonic count of processes that ever associated is snapshotted at
    the drain, re-checked at the acceptance and again when the fence retires, so
    a birth after the drain acknowledgment or between the proof and the STOP is
    detected and refuses the stop. Once a close is attempted its outcome can
    be unknown and the consumer's freeze is irreversible. Any later failure
    therefore retains the owner and handles in an ambiguous state; it must
    never reopen admission or replay the close.
    """
    backend = bootstrap.backend
    attempted = False
    try:
        for key, name in (("companion", bootstrap._companion.intent.service_name),
                          ("primary", bootstrap.intent.service_name)):
            record = bootstrap._lifecycle[key]
            try:
                attempted = True
                backend.service_child_admission_close(name)
                backend.service_child_admission_drained(name)
                proof = backend.service_child_quiescence(name, record["pid"])
            except b.BootstrapError as exc:
                raise b.BootstrapError(
                    "LIFECYCLE_CHILD_QUIESCENCE_UNPROVEN",
                    "no STOP is issued because the exact original runtime resource owner cannot prove "
                    + name + "'s children quiescent behind a closed, drained admission barrier "
                    "(cause " + str(exc.code) + ")", owner=bootstrap) from exc
            if (type(proof) is not dict or set(proof) != CHILD_QUIESCENCE_KEYS
                    or proof["service_name"] != name or proof["pid"] != record["pid"]
                    or proof["proven_by"] != QUIESCENCE_PROVENANCE
                    or type(proof["live_child_pids"]) is not tuple or proof["live_child_pids"]):
                b.fail("LIFECYCLE_CHILD_QUIESCENCE_UNPROVEN",
                       name + " still parents a live or unproven child process; stopping it could terminate "
                       + "work this installer never owned, so no STOP is issued")
    except BaseException as exc:
        if attempted:
            _mark_ambiguous(bootstrap, "QUIESCENCE", exc)
        raise


def _mark_ambiguous(bootstrap, operation, cause):
    bootstrap.state = "SERVICE_LIFECYCLE_AMBIGUOUS"
    bootstrap._lifecycle = {**bootstrap._lifecycle, "phase": "AMBIGUOUS"}
    error = b.BootstrapError(getattr(cause, "code", "LIFECYCLE_" + operation + "_AMBIGUOUS"),
                             str(cause), owner=bootstrap)
    error.safe_retry = False
    error.execution_state = "UNKNOWN"
    error.host_change_state = "RECOVERY_REQUIRED"
    raise error from cause


def _no_autostart_effect(bootstrap, records=None):
    """Allow only the exact primary request path/digest sealed by this owner.

    A companion request is always refused. The primary may carry one only when
    the materialized integration record and both pinned/live SCM command lines
    agree with the original V3 request pin. The lifecycle repeats this check
    after its post-ledger Bootstrap._compare() and before provisioning gates.
    """
    by_name = ({row["service_name"]: row for row in records}
               if records is not None else {})
    for target in (bootstrap._companion, bootstrap):
        record = by_name.get(target.intent.service_name)
        role = "companion" if target is bootstrap._companion else "primary"
        expected_path = record.get("bootstrap_request_path") if record is not None else None
        expected_sha256 = record.get("bootstrap_request_sha256") if record is not None else None
        for label, binary in (
                ("pinned", target.service_image.get("binary")
                 if type(target.service_image) is dict else None),
                ("live", bootstrap.backend.service_image(target.service)["binary"])):
            if type(binary) is not str:
                b.fail("LIFECYCLE_AUTOSTART_REQUEST_REFUSED",
                       target.intent.service_name + " has no " + label + " command line to verify")
            count = fence.request_argument_count(binary)
            if count == 0 and expected_path is None and expected_sha256 is None:
                continue
            if (role != "primary" or record is None or expected_path is None
                    or type(expected_sha256) is not str or count != 1
                    or not fence.request_argument_matches(binary, expected_path)):
                b.fail("LIFECYCLE_AUTOSTART_REQUEST_REFUSED",
                       target.intent.service_name + "'s " + label + " request token is not the exact "
                       "V3 primary path and digest pin, so no service is started")


def _report(bootstrap, operation):
    lifecycle = bootstrap._lifecycle
    # The barrier fields describe only what THIS run actually completed, never
    # what the design would allow: a start that never provisioned or bound a
    # fence must report NOT_CLOSED rather than the closed-window wording.
    bound = tuple(name for name, done in (lifecycle.get("barrier") or {}).items() if done)
    both = len(bound) == 2

    def row(name, record):
        return None if record is None else {"service_name": name, **record}

    return {"operation": operation, "lifecycle": lifecycle["phase"], "state": bootstrap.state,
            "start_order": ["companion", "primary"],
            "stop_order": (["companion", "primary"] if lifecycle.get("receipted_stop")
                           else ["primary", "companion"]),
            "companion": row(bootstrap._companion.intent.service_name, lifecycle["companion"]),
            "companion_service_removed": bool(bootstrap._companion_restored),
            "primary": row(bootstrap.intent.service_name, lifecycle["primary"]),
            "authority": "EXACT_BOTH_PLAN_DIGESTS_LOCAL_ADMINISTRATOR",
            "start_static_inventory_proof": "FULL_ORIGINAL_TREE_ACL_IDENTITY_COMPARE",
            "child_quiescence_authority_required": QUIESCENCE_PROVENANCE,
            "clean_stop_route_required_before_start": True,
            "process_exit_proven": bootstrap._lifecycle_exit_proven(),
            # Host-effect restoration is a witness this owner read from the
            # live host, not a daemon report: required before the first stop
            # effect, re-taken after the close, and process-object release is
            # bound to the retained-HANDLE exit witness before companion
            # removal.  Absent values below are refusals-in-waiting, never
            # passes.
            "host_effect_restoration": (
                lifecycle["host_restore"]["proven_by"] if lifecycle.get("host_restore")
                else ("REQUIRED_BEFORE_FIRST_STOP_EFFECT" if lifecycle["phase"] == "RUNNING"
                      else "NOT_PROVEN")),
            "host_effect_witness_repeated_after_close": bool(lifecycle.get("host_restore_pre_close")),
            "broker_process_object_release": (
                lifecycle["process_object_release"]["process_scoped_objects"]
                if lifecycle.get("process_object_release") else "REQUIRED_BEFORE_COMPANION_REMOVAL"),
            "window_station_desktop_pre_exit_attestation": "UNAVAILABLE_BROKER_LANE_NOT_WIRED",
            "automatic_retry": False, "service_acl_or_sid_delta": "NONE",
            "child_witness": ("OWNER_LIMIT_FREE_JOB_CHAIN_BEHIND_ADMISSION_BARRIER" if both
                              else "NONE_OWNER_CAPABILITY_REFUSED"),
            "barrier_bound_services": bound,
            # ARMED here means this run bound a limit-free owner fence; no kernel
            # process limit is ever armed on it, at any point, for any reason.
            "fence_diagnostic": ("ARMED_LIMIT_FREE_NO_KERNEL_LIMIT" if both
                                  else "DISABLED_NOT_A_CAPABILITY"),
            "admission_barrier": "PINNED_DECLARATION_AND_BARRIER_FLAG_IN_INSTALLED_BINPATH",
            "admission_consumer_source": "BYTE_PINNED_OWNED_INSTALL_TREE_OBJECT",
            # True only for a service actually bound before its admission opened;
            # an already-exited pre-bind birth is still invisible to the Job
            # count and the snapshot, so this never claims full census coverage.
            "prebind_birth_window": ("CLOSED_AT_BIND_BY_ADMISSION_BARRIER" if both
                                      else "NOT_CLOSED"),
            "kernel_no_new_birth_fence": "NOT_USED_ACTIVE_PROCESS_LIMIT_TERMINATES_PROCESSES",
            "post_drain_birth_detection": "MONOTONIC_OWNED_JOB_ASSOCIATION_COUNT",
            "scm_pid_reliability": "STABLE_RUNNING_PID_ONLY",
            "job_completion_port_messages": "NEVER_USED_NOT_GUARANTEED",
            "native_start_acceptance": "NOT_RUN_OFFLINE_WITNESS_ONLY",
            "native_stop_acceptance": "NOT_RUN_OFFLINE_WITNESS_ONLY"}


def _admission_records(bootstrap):
    """Derive the admission integration ONLY from the pinned profile declaration.

    cfg.broker["admission"] is materialization output whose bytes are pinned
    and re-compared by the same static inventory pass this lifecycle already
    runs immediately before any effect, so a declaration here is a pinned fact
    about the installed broker build.  A declaration is NOT evidence that the
    installed code implements the protocol, so it is never sufficient by
    itself: it must also name the exact binPath switch that selects the barrier
    implementation, and each service's binPath -- the one pinned at install and
    the one the SCM reports live -- must really carry it.  No declaration, a
    declaration of another shape, or a flag the installed launch command does
    not carry means the daemon-side launcher contract is unwired for this
    install: no integration is bound, capability() refuses and the start stays
    closed.  The gate names and DACLs are derived deterministically from the
    plan digest and the readback-pinned service SIDs; they are not inputs any
    caller may choose.
    """
    cfg = bootstrap._configuration
    broker = getattr(cfg, "broker", None)
    block = broker.get("admission") if type(broker) is dict else None
    if block is None:
        return None
    request_path = bootstrap.intent.bootstrap_request
    request_sha256 = bootstrap.intent.bootstrap_request_sha256
    if (type(block) is not dict
            or set(block) != {"protocol", "barrier_flag", "barrier_source_relpath",
                              "barrier_source_sha256", "bootstrap_request_path",
                              "bootstrap_request_sha256"}
            or block["protocol"] != fence.ADMISSION_PROTOCOL
            or type(block["barrier_flag"]) is not str
            or not re.fullmatch(fence.BARRIER_FLAG_PATTERN, block["barrier_flag"])
            or not fence.valid_barrier_source(block["barrier_source_relpath"])
            or type(block["barrier_source_sha256"]) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", block["barrier_source_sha256"])
            or block["bootstrap_request_path"] != request_path
            or block["bootstrap_request_sha256"] != request_sha256
            or ((request_path is None) != (request_sha256 is None))
            or (request_path is not None and
                (type(request_path) is not str or not b.ntpath.isabs(request_path)
                 or not b.ntpath.dirname(request_path)
                 or type(request_sha256) is not str
                 or not re.fullmatch(r"[0-9a-f]{64}", request_sha256)))):
        b.fail("ADMISSION_INTEGRATION_MISMATCH",
               "the pinned broker-profile admission declaration must state exactly protocol "
               + fence.ADMISSION_PROTOCOL + ", one barrier binPath/source pin and the original "
               "primary request path/digest pair")
    flag = block["barrier_flag"]
    for target in (bootstrap._companion, bootstrap):
        pinned = target.service_image.get("binary") if type(target.service_image) is dict else None
        live = bootstrap.backend.service_image(target.service)["binary"]
        if (type(pinned) is not str or not fence.exact_argument_present(pinned, flag)
                or not fence.exact_argument_present(live, flag)):
            b.fail("ADMISSION_BARRIER_FLAG_NOT_PINNED",
                   target.intent.service_name + "'s installed binPath does not carry the declared barrier "
                   + "flag " + flag + ", so nothing pinned selects the barrier implementation and a config "
                   + "string alone never opens the start gate")
    # The declaration must name the installed code that actually honours the
    # barrier, and that code must be one of this owner's owned install-tree
    # objects whose bytes the whole-tree comparison re-proves immediately before
    # the effect.  A runtime-mutable object is not pinned by digest, so naming
    # one is refused.
    node = bootstrap.nodes.get(block["barrier_source_relpath"])
    if (node is None or node.image is None or node.image.directory
            or node.image.sha256 != block["barrier_source_sha256"]
            or block["barrier_source_relpath"] in bootstrap.runtime_mutable):
        b.fail("ADMISSION_BARRIER_SOURCE_UNPINNED",
               block["barrier_source_relpath"] + " is no byte-pinned owned install-tree object of this "
               "install, so the barrier consumer is not pinned code and no start may proceed on the "
               "declaration alone")
    if request_path is not None:
        bootstrap._compare_bootstrap_request_pin()
        request_relative = bootstrap.intent.bootstrap_request_relative
        request_node = bootstrap.nodes.get(request_relative)
        if (request_node is None or request_node.image is None or request_node.image.directory
                or request_node.image.sha256 != request_sha256
                or request_node.image.size != bootstrap.intent.bootstrap_request_size
                or request_relative in bootstrap.runtime_mutable):
            b.fail("LIFECYCLE_BOOTSTRAP_REQUEST_UNPINNED",
                   "the original V3 primary request is not one static owned file at its approved "
                   "absolute path, size and SHA-256")
    source = {"barrier_source_relpath": block["barrier_source_relpath"],
              "barrier_source_sha256": block["barrier_source_sha256"]}
    companion_record = {"protocol": fence.ADMISSION_PROTOCOL, "barrier_flag": flag,
                        **source,
                        "service_name": bootstrap._companion.intent.service_name,
                        "service_sid": bootstrap._companion.service_sid,
                        "plan_sha256": bootstrap.intent.sha256,
                        "service_role": "companion",
                        "primary_service_name": bootstrap.intent.service_name,
                        "bootstrap_request_path": None,
                        "bootstrap_request_sha256": None}
    primary_record = {"protocol": fence.ADMISSION_PROTOCOL, "barrier_flag": flag,
                      **source,
                      "service_name": bootstrap.intent.service_name,
                      "service_sid": bootstrap.service_sid,
                      "plan_sha256": bootstrap.intent.sha256,
                      "service_role": "primary",
                      "primary_service_name": bootstrap.intent.service_name,
                      "bootstrap_request_path": request_path,
                      "bootstrap_request_sha256": request_sha256}
    return companion_record, primary_record


def _admit_started(bootstrap, record, service_name, *, open_gate=True):
    """Bind the fence, hand the gate handles over, then open admission.

    The start effect already settled (stable RUNNING with a pid read in that
    stable state, original process HANDLE retained, birth read on it).  The bind
    comes FIRST because it is what proves which process the handles may be
    injected into, the handoff comes next because only a running process can
    receive a duplicated HANDLE, and the service's assertion on the handed REPORT
    handle is what proves it really received and can use the barrier.  Only then
    may admission open, and every admitted birth inherits this owner's Job - the
    order that keeps non-retroactive Job assignment from being relied on.
    """
    backend = bootstrap.backend
    witness = backend.service_child_witness_bind(service_name, record["pid"], record["birth"])
    backend.service_child_admission_handoff(service_name)
    backend.service_child_admission_report(service_name)
    if open_gate:
        backend.service_child_admission_admit(service_name)
    # Only a fence this owner really bound may later be reported as closing the
    # pre-bind window; the report never infers this from a capability string.
    bootstrap._lifecycle.setdefault("barrier", {})[service_name] = True
    return witness


CHANNEL_KEYS = {"delivery", "provenance", "attester", "attester_source"}


def _admission_channel(bootstrap):
    """The authenticated startup channel plus its pinned handoff attester.

    Production uses the exact native channel created by this original owner;
    its bound methods attest the service peer before gate handles are sent.
    Private software-test owners may supply the explicit model seam instead.
    """
    channel = getattr(bootstrap, "admission_channel", None)
    if type(channel) is not dict or set(channel) != CHANNEL_KEYS:
        b.fail("ADMISSION_CHANNEL_UNBOUND",
               "no authenticated startup channel and pinned handoff attester are wired for this "
               "install, so the owner's gate HANDLEs could not be delivered to a proven peer; "
               "the admission barrier is BLOCKED and no service may be started behind it")
    if getattr(bootstrap, "_seal", None) is b._SEAL:
        from ._windows_bootstrap_admission_channel import verify_owner_channel_binding
        verify_owner_channel_binding(channel, getattr(bootstrap, "_owned_admission_channel", None))
    return channel


def _create_native_admission_channel(bootstrap, records):
    """Create the original owner's two servers from its own compared pins."""
    from ._windows_bootstrap_admission_channel import (
        ROLE_COMPANION, ROLE_PRIMARY, create_owner_admission_channel,
        verify_owner_channel_binding)
    from ._windows_t037_native import canonical_security_descriptor_sha256
    if (bootstrap._seal is not b._SEAL
            or getattr(bootstrap, "_owned_admission_channel", None) is not None
            or getattr(bootstrap, "admission_channel", None) is not None):
        b.fail("ADMISSION_CHANNEL_ORIGINAL_OWNER_REQUIRED",
               "the native original owner constructs one admission channel without caller callbacks")
    primary_path = bootstrap.intent.argv[0]
    matches = [row for row in bootstrap.intent.files
               if b.ntpath.normcase(bootstrap.intent.destination(row.path))
               == b.ntpath.normcase(primary_path) and row.role == "python"]
    if len(matches) != 1:
        b.fail("ADMISSION_CHANNEL_IMAGE_UNPINNED", "the primary executable is not one approved Python object")
    row = matches[0]
    node = bootstrap.nodes.get(row.path)
    if (node is None or node.image is None or node.image.directory
            or node.image.size != row.size or node.image.sha256 != row.sha256):
        b.fail("ADMISSION_CHANNEL_IMAGE_UNPINNED", "the original primary image pin changed")
    primary_sd = canonical_security_descriptor_sha256(node.image.raw_sd)
    companion = bootstrap._companion.intent
    pins = {
        bootstrap.intent.service_name: {"role": ROLE_PRIMARY, "image_path": primary_path,
                                        "image_sha256": row.sha256, "image_sd_sha256": primary_sd},
        companion.service_name: {"role": ROLE_COMPANION, "image_path": companion.binary_path,
                                 "image_sha256": companion.binary_sha256,
                                 "image_sd_sha256": companion.binary_security_sha256},
    }
    channel = create_owner_admission_channel(integration_records=records,
                                             service_admission_pins=pins)
    # Keep the exact native owner before any subsequent operation can fail.
    bootstrap._owned_admission_channel = channel
    binding = channel.lifecycle_channel()
    verify_owner_channel_binding(binding, channel)
    bootstrap.admission_channel = binding
    return _admission_channel(bootstrap)


def start_installed_services(bootstrap, *, approved_plan_sha256, approved_companion_plan_sha256):
    if bootstrap._lifecycle["phase"] == "AMBIGUOUS":
        b.fail("LIFECYCLE_AMBIGUOUS",
               "an unresolved start/stop attempt refuses every further lifecycle effect under this owner")
    if bootstrap._lifecycle["phase"] == "RUNNING":
        b.fail("LIFECYCLE_NO_REPEAT", "this owner already started the pair and is still holding it running")
    bootstrap._guard({"COMPANION_INSTALLED_START_BLOCKED", "SERVICE_LIFECYCLE_STOPPED"})
    companion = bootstrap._companion
    if companion is None or companion.state not in {"INSTALLED_STOPPED", "SERVICES_STOPPED"}:
        b.fail("LIFECYCLE_NOT_INSTALLED",
               "start requires this owner exactly installed and stopped primary/companion services")
    _authority(bootstrap, approved_plan_sha256, approved_companion_plan_sha256)
    _actor_context(bootstrap)
    session = getattr(companion, "_receipt_transfer_session", None)
    if session is not None:
        from ._windows_bootstrap_receipt_authority import CompanionReceiptAuthoritySession
        try:
            receipt = companion._apply_receipt
            valid = (type(session) is CompanionReceiptAuthoritySession
                     and session.installer is companion and session._fence is None
                     and session._apply_record is None and session._restore_record is None
                     and session._signing is companion._receipt_signing
                     and receipt is not None and receipt._installer is companion
                     and receipt.signature is not None
                     and b.digest(b.canonical(receipt._body)) == receipt.receipt_sha256)
        except BaseException:
            valid = False
        if not valid:
            _mark_ambiguous(bootstrap, "RECEIPT", b.BootstrapError(
                "LIFECYCLE_RECEIPT_AUTHORITY_UNPROVEN",
                "the companion APPLY receipt or its original transfer session is unproven"))
    # A start is only authorized when a clean stop is already authorized too.
    # The integration that answer consults can only come from the pinned
    # broker-profile admission declaration; without it the answer is the
    # historical fail-closed refusal.
    records = _admission_records(bootstrap)
    _no_autostart_effect(bootstrap, records)
    channel = None
    if records is not None:
        for record in records:
            bootstrap.backend.service_child_admission_integration(record)
        # Refuse here, before any effect: a barrier whose handles cannot reach a
        # proven peer is not a barrier, and finding that out after StartServiceW
        # would leave a running pair with no admission control at all.
        if bootstrap._seal is b._SEAL:
            if session is None:
                b.fail("LIFECYCLE_RECEIPT_AUTHORITY_UNPROVEN",
                       "a broker-enabled native start requires the original signed receipt session")
        else:
            channel = _admission_channel(bootstrap)
    _stop_route_gate(bootstrap)
    # The complete original static inventory/ACL/identity comparison runs
    # immediately before the effect: every owned install-tree object through its
    # original HANDLE and again fresh by path, the source/anchor pins and the
    # frozen profile/broker-config chain.  A pinned interpreter image is never
    # sufficient, and a comparison that cannot be performed refuses the start.
    bootstrap._compare()
    _stopped_witness(bootstrap, companion)
    # The pinned broker binary/config bytes and their ACLs are re-proved
    # immediately before the effect; starting is allowed only against them.
    companion._pinned_files()
    # Ledger provisioning creates files, so it cannot precede plan approval,
    # actor and clean-stop checks.  It must nevertheless finish and prove a
    # normal journal open before either service starts.  Recheck the complete
    # install and service pins after that effect and immediately before SCM.
    from ._windows_bootstrap_ledger_provision import ensure_broker_claim_ledger_provisioned
    ensure_broker_claim_ledger_provisioned(bootstrap)
    bootstrap._compare()
    _stopped_witness(bootstrap, companion)
    companion._pinned_files()
    _no_autostart_effect(bootstrap, records)
    # The original owner's own loopback baseline is captured here: the only
    # point at which the pinned broker provably writes nothing (the stopped
    # witness just read it stopped with pid zero, the pinned query-only DACL
    # gives the daemon no start right, and no StartServiceW has been issued).
    # Every host effect the pinned identity can ever perform lands strictly
    # after this read, so the stop guard's NO_OP-preexisting acceptance is
    # bound to THIS witness, never to daemon bookkeeping.
    host_restore.capture_host_baseline(bootstrap)
    if records is not None and bootstrap._seal is b._SEAL:
        try:
            channel = _create_native_admission_channel(bootstrap, records)
        except BaseException as exc:
            _mark_ambiguous(bootstrap, "ADMISSION", exc)
    # Both admission barriers are provisioned BEFORE the first StartServiceW:
    # neither service can birth outside a gate this owner created and re-read.
    # A provisioning refusal is effect-free (no SCM call yet), so gates already
    # created are known-closed and the owner stays at its blocked install
    # state instead of becoming ambiguous.
    provisioned = []
    try:
        for name in (companion.intent.service_name, bootstrap.intent.service_name):
            bootstrap.backend.service_child_admission_provision(name)
            if channel is not None:
                bootstrap.backend.service_child_admission_delivery(
                    name, channel["delivery"], provenance=channel["provenance"],
                    attester=channel["attester"], attester_source=channel["attester_source"])
            provisioned.append(name)
    except BaseException:
        for name in provisioned:
            bootstrap.backend.service_child_admission_unprovision(name)
        original_channel = getattr(bootstrap, "_owned_admission_channel", None)
        if original_channel is not None:
            try:
                original_channel.close()
            except BaseException as exc:
                _mark_ambiguous(bootstrap, "ADMISSION", exc)
        raise
    bootstrap.children_state = "LIVE"
    try:
        companion_record = _start_one(bootstrap, "companion", companion.manager,
                                      companion.intent.service_name)
        bootstrap._lifecycle["companion"] = companion_record
        companion._process_handle = bootstrap._lifecycle["processes"].get("companion")
        companion._liveness = companion_record
        bootstrap._child_witness = _admit_started(
            bootstrap, companion_record, companion.intent.service_name)
        primary_record = _start_one(bootstrap, "primary", bootstrap.manager,
                                    bootstrap.intent.service_name)
        bootstrap._lifecycle["primary"] = primary_record
        companion._primary_liveness = primary_record
        companion.state = "SERVICES_RUNNING"
        bootstrap._child_witness = _admit_started(
            bootstrap, primary_record, bootstrap.intent.service_name, open_gate=session is None)
        if session is not None:
            accepted_apply = session.transfer_apply()
            receipt = companion._apply_receipt
            if (type(accepted_apply) is not dict or session._apply_record != accepted_apply
                    or accepted_apply.get("receipt_sha256") != receipt.receipt_sha256):
                b.fail("LIFECYCLE_RECEIPT_APPLY_UNPROVEN",
                       "the genuine companion APPLY was not durably accepted by this owner session")
            bootstrap.backend.service_child_admission_admit(bootstrap.intent.service_name)
            bootstrap._lifecycle["receipted_start"] = True
    except BaseException as exc:
        _mark_ambiguous(bootstrap, "START", exc)
    bootstrap._lifecycle = {**bootstrap._lifecycle, "phase": "RUNNING",
                            "primary": primary_record, "companion": companion_record}
    companion._liveness = companion_record
    companion._primary_liveness = primary_record
    companion.state = "SERVICES_RUNNING"
    bootstrap.state = "SERVICE_LIFECYCLE_RUNNING"
    return _report(bootstrap, "STARTED")


def stop_installed_services(bootstrap, *, approved_plan_sha256, approved_companion_plan_sha256):
    if bootstrap._lifecycle["phase"] == "AMBIGUOUS":
        b.fail("LIFECYCLE_AMBIGUOUS",
               "an unresolved start/stop attempt refuses every further lifecycle effect under this owner")
    if bootstrap._lifecycle["phase"] != "RUNNING":
        b.fail("LIFECYCLE_NOT_RUNNING", "stop is valid only after this owner bounded start completed")
    bootstrap._guard({"SERVICE_LIFECYCLE_RUNNING"})
    _authority(bootstrap, approved_plan_sha256, approved_companion_plan_sha256)
    _actor_context(bootstrap)
    _running_witness(bootstrap, bootstrap._companion)
    companion = bootstrap._companion
    session = getattr(companion, "_receipt_transfer_session", None)
    if session is not None:
        from ._windows_bootstrap_receipt_authority import CompanionReceiptAuthoritySession
        apply_receipt = getattr(companion, "_apply_receipt", None)
        accepted = getattr(session, "_apply_record", None)
        try:
            invalid = (type(session) is not CompanionReceiptAuthoritySession or session.installer is not companion
                       or getattr(session, "_fence", None) is not None or apply_receipt is None
                       or apply_receipt._installer is not companion or apply_receipt.signature is None
                       or session._signing is not companion._receipt_signing
                       or session._restore_record is not None or type(accepted) is not dict
                       or accepted.get("receipt_sha256") != apply_receipt.receipt_sha256
                       or b.digest(b.canonical(apply_receipt._body)) != apply_receipt.receipt_sha256)
        except BaseException:
            invalid = True
        if invalid:
            _mark_ambiguous(bootstrap, "RECEIPT", b.BootstrapError(
                "LIFECYCLE_RECEIPT_AUTHORITY_UNPROVEN",
                "the running pair cannot stop through a drifted, unaccepted or uncertain receipt session"))
    # The global host-effect witness runs first, while admission is still
    # open: a refusal there is effect-free, leaves the pair running with its
    # barriers open, and the operator can run the daemon's host.change RESTORE
    # and retry this stop.  The guard's own chain proof re-proves the frozen
    # profile/broker-config bytes through their ORIGINAL manifest pins
    # (config.check_original + compare_external + compare_manifest_node); it
    # deliberately does NOT run Bootstrap._compare() here, because that pass
    # refuses while owned children are still LIVE -- the live child chain is
    # settled by the quiescence gate below, never by trusting state strings.
    bootstrap._lifecycle["host_restore_pre_close"] = (
        host_restore.prove_broker_host_effects_restored(bootstrap))
    # Stopping a service that still parents a live or unproven child process is
    # refused: the pair stays running with all resources retained.  Without a
    # bound barrier the running pair could never have been started, so this gate
    # only ever runs over fences that bound behind provisioned gates; an
    # unproven stop is never attempted with a control call.
    _child_quiescence_gate(bootstrap)
    # Second pass of the same witness after both barriers are closed and
    # drained: the closest host read the owner controls to the STOP control.
    # The admission freeze is irreversible at this point, so a refusal here
    # leaves the owner ambiguous with everything retained, never a retry of the
    # close and never a control call.  After the drained acknowledgment the
    # pinned broker cannot begin a new host effect: its loop takes one fence
    # slot around every mutation frame, re-asks the fence before the durable
    # claim, and the pinned consumer's drain waited for every held slot
    # before that acknowledgment (the guard re-proves those pinned bytes
    # here).  The pre-exit desktop-attestation gap stays recorded by the
    # guard, not papered over.
    try:
        bootstrap._lifecycle["host_restore"] = (
            host_restore.prove_broker_host_effects_restored(bootstrap))
    except BaseException as exc:
        _mark_ambiguous(bootstrap, "HOST_RESTORE", exc)
    try:
        if session is None:
            primary_record = _stop_one(bootstrap, "primary", bootstrap.manager, bootstrap.intent.service_name)
            companion_record = _stop_one(bootstrap, "companion", companion.manager,
                                         companion.intent.service_name)
        else:
            # The original owner must mint and transfer RESTORE while the
            # restricted primary is still alive to authenticate and durably
            # record it. Both effect gates are already closed and drained.
            companion_record = _stop_one(bootstrap, "companion", companion.manager,
                                         companion.intent.service_name)
            # The removal of the companion SCM object is the irreversible act
            # of this stop.  The broker's process-scoped private
            # WindowStation/Desktop/Job references die with their last handle,
            # so removal is only allowed on top of the termination witness read
            # on the ORIGINAL retained process HANDLE.
            bootstrap._lifecycle["process_object_release"] = (
                host_restore.assert_broker_process_objects_released(bootstrap))
            bootstrap._lifecycle["companion"] = companion_record
            companion._liveness = companion_record
            companion._primary_liveness = bootstrap._lifecycle["primary"]
            companion._process_handle = None
            companion.state = "SERVICES_STOPPED"
            companion.restore()
            bootstrap._companion_restored = True
            accepted_restore = session.transfer_restore()
            receipt = companion._restore_receipt
            if (receipt is None or receipt.signature is None or type(accepted_restore) is not dict
                    or session._restore_record != accepted_restore
                    or accepted_restore.get("receipt_sha256") != receipt.receipt_sha256):
                b.fail("LIFECYCLE_RECEIPT_RESTORE_UNPROVEN",
                       "the genuine companion RESTORE was not durably accepted by this owner session")
            primary_record = _stop_one(bootstrap, "primary", bootstrap.manager, bootstrap.intent.service_name)
            bootstrap._lifecycle["receipted_stop"] = True
    except BaseException as exc:
        _mark_ambiguous(bootstrap, "STOP", exc)
    bootstrap._lifecycle = {**bootstrap._lifecycle, "phase": "STOPPED",
                            "primary": primary_record, "companion": companion_record}
    bootstrap._companion._liveness = companion_record
    bootstrap._companion._primary_liveness = primary_record
    bootstrap._companion._process_handle = None
    if session is None:
        bootstrap._companion.state = "SERVICES_STOPPED"
    bootstrap.state = "SERVICE_LIFECYCLE_STOPPED"
    # Both process objects proved termination; retire both owner fences so the
    # armed chains must report empty and every witness HANDLE, including the
    # admission gate events, becomes known-closed.  A chain that will not
    # empty is an unresolved stop, never a clean one.  _compare still re-checks
    # the witness object itself, so a forged QUIESCENT_PROVEN string cannot
    # unlock the restore.
    try:
        bootstrap.backend.service_child_witness_retire(bootstrap.intent.service_name)
        bootstrap.backend.service_child_witness_retire(bootstrap._companion.intent.service_name)
        original_channel = getattr(bootstrap, "_owned_admission_channel", None)
        if original_channel is not None:
            answer = original_channel.close()
            if answer.get("closed") is not True or answer.get("unknown_close_retained") != 0:
                b.fail("ADMISSION_CHANNEL_CLOSE_UNKNOWN", "the original admission channel did not close cleanly")
    except BaseException as exc:
        _mark_ambiguous(bootstrap, "STOP", exc)
    # The diagnostic follows the proof instead of announcing it: a fence that
    # this owner bound but never carried through the full chain proof leaves the
    # owned children UNKNOWN, and _compare refuses restore on that basis.  Only a
    # witness that actually proved and retired its chain earns QUIESCENT_PROVEN,
    # and _compare re-checks that same object rather than trusting this string.
    bootstrap.children_state = ("QUIESCENT_PROVEN" if bootstrap._child_witness_proven()
                                else "UNKNOWN")
    return _report(bootstrap, "STOPPED")


def compare_installed_services(bootstrap):
    """Read-only service-scoped comparison; no tree, no effect, no authority."""
    if bootstrap._lifecycle["phase"] == "AMBIGUOUS":
        b.fail("LIFECYCLE_AMBIGUOUS",
               "an unresolved start/stop attempt cannot be compared as a settled state")
    bootstrap._guard({"COMPANION_INSTALLED_START_BLOCKED", "SERVICE_LIFECYCLE_RUNNING",
                      "SERVICE_LIFECYCLE_STOPPED"})
    if bootstrap._companion is None:
        b.fail("LIFECYCLE_NOT_INSTALLED", "comparison requires this owner installed pair")
    bootstrap._check_sources_anchors()
    if bootstrap.intent.schema in {b.SCHEMA_V2, b.SCHEMA_V3}:
        bootstrap._configuration.check_original(bootstrap)
        bootstrap._configuration.compare_external()
    if bootstrap._lifecycle["phase"] == "RUNNING":
        _running_witness(bootstrap, bootstrap._companion)
    else:
        _stopped_witness(bootstrap, bootstrap._companion)
    return _report(bootstrap, "VERIFIED")
