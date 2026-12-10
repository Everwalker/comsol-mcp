"""Durable per-birth launch admission: mint-side builders and the broker verifier.

The Session-0 companion broker may execute a desktop birth only against a row
its pinned read-only OperationStore shows it committed itself, never against a
note the asking ControlDaemon authors on the wire.  A birth row is minted by
the daemon's original same-thread birth preparation (the only path that may
observe the native handle/gate facts) and is durable: it binds the original
qualified purpose to its committed operation/job/request_hash pair, the
profile, the real origin plan digest behind a committed host-control
admission, the session/runtime, a store-assigned never-reused birth sequence,
and the exact child role plus argv and command-line digests.

The broker recomputes the birth digest from the stored row and re-reads every
durable twin itself: the operations/jobs pair, the host-control admission and
*its* committed host.change.apply pair, and - when this birth supersedes an
earlier one for the same origin/role/argv/session - the closed predecessor,
its durable termination event on the predecessor's own job, and the fresh
session.connect operation that authorizes the new birth.  A self-described
digest or role on the pipe is never authority: the wire only names the
admission, while the actual role, application path, argv and command line are
checked against the stored row and the broker's own profile image pins.  The
server's claim ledger then consumes exactly one dispatch per (birth admission,
operation), so create, launch and settle each run at most once per birth and
a crash, refusal, or ambiguity is never retried.

Successor authorization (fail closed).  The store's CLOSED row and its
durable termination event are daemon-writable bookkeeping: the ControlDaemon
owns the operations database and can rewrite any row there, so neither can
prove that the predecessor child exited, and
OperationStore.close_launch_birth_admission now refuses every caller-
supplied close for that reason.  The authority for termination is only the
broker's own protected claim ledger: a desktop.settle claim reaches DONE on
the broker side only after the broker itself polled an exit code on the
original process handle it retained at launch and re-confirmed the same
creation birth (process_times) on that handle.  A superseding birth is
therefore verified only when this authority holds the broker's live
BrokerEffectClaimJournal (settlement_journal kwarg, pinned to the same
profile) and that ledger records claim_key("birth:<predecessor32>",
"desktop.settle", predecessor sequence, predecessor digest) as DONE.  A
broker restart that lost the original handle can never produce that DONE:
desktop records are per-process, and an unfinished, failed or ambiguous
settle claim is never re-dispatched, so the triple stays permanently
unsettled and no re-birth is authorized.

Residual trust, stated plainly: the broker cannot itself observe the daemon's
native same-thread owner facts (held A pins, Gate activity, purpose-owner
thread).  The durable row records that those gates passed at mint time; the
mint path enforces them, and a row alone can never mint a new birth on the
daemon side.  Serialization here supplements those same-thread constraints;
it does not replace them.

Restricted token + stdio handoff.  A desktop.launch_create request names, by
integer, one token handle and up to three stdio handles inside the
pipe-authenticated ControlDaemon process.  Those integers authorize nothing:
the backend resolves each one in the live peer handle table, duplicates it
into the broker, and reads the duplicate back.  This authority then performs
the security verdict on the read-backs.  The candidate token must be exactly
the documented birth restriction applied to the peer's own live primary
token: same user, same AuthenticationId, same full group rows, same
restricting SID rows (which must carry the pinned service SID plus the
SERVICE_SID_WRITE_WELL_KNOWN SID), same integrity level, a distinct TokenId,
TokenPrimary, never AppContainer, and a privilege list equal to the source
privileges with every entry except SeChangeNotifyPrivilege deleted.  That
reduction is what OriginalBirthPreparation derives for one birth, and no
other token in the peer's handle table satisfies it.  Every stdio row must
be an inheritable named pipe whose device path is not this broker's own
pipe.  One admission per birth digest, recorded before the verdict is
computed: a refused, forged or unreadable handoff can never be re-attempted,
and the verified handoff is handed to the native create exactly once.
"""
from __future__ import annotations

import hashlib
import threading
import ntpath
import re
import subprocess
from typing import Any, Mapping, Sequence

from ._execution_contract import ExecutionContractError
from ._operation_store import (LAUNCH_BIRTH_ABANDONED_EVENT,
                               LAUNCH_BIRTH_CLOSED_EVENT,
                               LAUNCH_BIRTH_ORIGIN_INDEX_COLUMNS)
from ._windows_t037_privileged_broker import (
    OperationStoreAdmissionAuthority,
    LOCAL_SYSTEM_SID,
    BrokerEffectClaimJournal,
    SERVICE_SID_WRITE_WELL_KNOWN,
    WindowsBrokerError,
    _LAUNCH_OPS,
    _fail,
    canonical_sha,
    launch_birth_admission_sha256,
    strict_json_loads,
    validate_launch_flags,
    policy_service_sid,
)

_SHA = re.compile(r"[0-9a-f]{64}")
_BIRTH_ADMISSION = re.compile(r"birth:[0-9a-f]{32}")
_ORIGIN_ID = re.compile(r"[A-Za-z0-9_.:-]{1,256}")
_FILETIME_HEX = re.compile(r"[0-9a-f]{16}")
_SID = re.compile(r"S-1-[0-9]+(-[0-9]+){1,15}")

ALLOWED_BIRTH_PRIVILEGE = "SeChangeNotifyPrivilege"
_ALLOWED_PRIVILEGE_KEY = ALLOWED_BIRTH_PRIVILEGE.casefold()
_MAX_HANDOFF_STDIO = 3
_PIPE_CLIENT_PREFIX = "\\\\.\\pipe\\"
_PIPE_DEVICE_PREFIX = "\\\\device\\namedpipe\\"

PURPOSE_ROOTS = {"PROJECT": "session.start",
                 "QUALIFY_OS": "host.change.apply",
                 "QUALIFY_VENDOR": "host.change.apply"}
BIRTH_ROLES = frozenset({"server", "worker"})
# Only a PENDING birth may drive desktop work.  CLOSED means a durable
# termination event was recorded against that child - bookkeeping only; the
# broker claim ledger's DONE settle receipt is the proof.  UNKNOWN means an
# abandoned dispatch nobody can verify.  Neither state may re-launch.
BIRTH_DISPATCH_STATE = "PENDING"


def validate_birth_command(command: Any) -> list[str]:
    """Closed, bounded argv form shared by the mint and the store."""
    if (isinstance(command, (str, bytes)) or not isinstance(command, Sequence)
            or not command or len(command) > 256):
        _fail("HOST_BROKER_BIRTH_COMMAND_INVALID",
              "the birth command must be a nonempty bounded argument array", refused=False)
    for argument in command:
        if (not isinstance(argument, str) or not argument or len(argument) > 32767
                or chr(0) in argument):
            _fail("HOST_BROKER_BIRTH_COMMAND_INVALID",
                  "a birth command argument is malformed", refused=False)
    return list(command)


def argv_sha256(command: Sequence[str]) -> str:
    from . import _windows_host_bootstrap as bootstrap
    return bootstrap.digest(bootstrap.canonical(list(command)))


def command_line_sha256(command: Sequence[str]) -> str:
    return hashlib.sha256(
        subprocess.list2cmdline(list(command)).encode("utf-16-le")).hexdigest()


class OperationStoreLaunchAdmissionAuthority(OperationStoreAdmissionAuthority):
    """Read-only verifier of one durable per-birth launch admission.

    Authority is the committed launch_birth_admissions row plus its durable
    origin rows (session.start or host.change.apply operation and job, the
    committed host-control admission behind the plan, and for a superseding
    birth the closed predecessor with its termination event plus the fresh
    session.connect authorizer).  Every authorizing value is read back from the
    pinned store and compared against the broker's own profile pins; the wire
    contributes only the admission id and the payload it claims to run.  For a
    superseding birth the predecessor's termination must additionally be
    proven DONE in the broker's own claim ledger passed as settlement_
    journal; without that journal this authority refuses every supersession
    instead of trusting store CLOSED bookkeeping.
    """

    def __init__(self, profile: Any, *, settlement_journal: Any = None,
                 **kwargs: Any) -> None:
        super().__init__(profile, **kwargs)
        # WindowsHostBrokerServer pins the mutation authority at construction
        # but never the launch authority, so this pin is taken here exactly
        # once; an unpinned launch authority is never usable.
        self.verify_store_identity()
        if settlement_journal is not None:
            # The journal must be the broker service's own live ledger: its
            # provisioned object chain (binding marker, retained delete-
            # denying handle, pinned DACL) is what makes a DONE settle claim
            # unforgeable, and only that instance carries the fence state.
            if (not isinstance(settlement_journal, BrokerEffectClaimJournal)
                    or settlement_journal.profile_sha256 != self.profile.sha256):
                _fail("HOST_BROKER_BIRTH_SETTLEMENT_JOURNAL_UNBOUND",
                      "the settlement journal must be the broker's own "
                      "provisioned claim ledger for this exact profile",
                      refused=False)
        self._settlement_journal = settlement_journal
        # One admitted token/stdio handoff per birth digest, kept for the
        # life of this authority object: the state machine (UNKNOWN,
        # UNOBSERVED, VERIFIED, HANDED, ABANDONED) is what makes the pull
        # one-shot even across concurrent sessions in one broker process.
        self._launch_handoffs: dict[str, dict[str, Any]] = {}
        self._handoff_lock = threading.Lock()

    def verify_launch_admission(self, *, admission_id: Any, phase: str, plan_sha256: str,
                                profile_sha256: str, op: str, payload: Any,
                                session: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(session, Mapping) or not isinstance(session.get("client_pid"), int):
            _fail("HOST_BROKER_SESSION_REQUIRED",
                  "birth verification needs the authenticated session peer", refused=False)
        if phase != "LAUNCH" or op not in _LAUNCH_OPS:
            _fail("HOST_BROKER_BINDING_INVALID",
                  "birth verification is LAUNCH-phase desktop work only")
        if not isinstance(admission_id, str) or not _BIRTH_ADMISSION.fullmatch(admission_id):
            _fail("HOST_BROKER_BINDING_INVALID", "admission_id is not a birth admission id")
        if (not isinstance(profile_sha256, str) or not _SHA.fullmatch(profile_sha256)
                or profile_sha256 != self.profile.sha256
                or not isinstance(plan_sha256, str) or plan_sha256 != self.profile.sha256):
            # The LAUNCH wire pins plan==profile by client contract; anything
            # else is a drifted binding, not a lookup key.  The real plan is
            # read from the stored admission chain, never from the wire.
            _fail("HOST_BROKER_ADMISSION_BINDING_MISMATCH",
                  "the wire profile/plan binding differs from the broker profile pins")
        self._recheck_store()
        handle = self._connect()
        try:
            rows = handle.execute(
                "SELECT * FROM launch_birth_admissions WHERE substr(birth_sha256,1,32)=?",
                (admission_id[6:],)).fetchall()
            if not rows:
                self._refuse("HOST_BROKER_BIRTH_UNRECORDED",
                             "the pinned store holds no per-birth launch admission for this id")
            if len(rows) > 1:
                self._refuse("HOST_BROKER_BIRTH_AMBIGUOUS",
                             "more than one stored birth admission shares this admission id")
            row = dict(rows[0])
            origin = handle.execute(
                "SELECT o.operation_id, o.operation, o.status, o.request_hash, o.metadata,"
                " j.job_id, j.status AS job_status"
                " FROM operations o JOIN jobs j ON j.operation_id=o.operation_id"
                " WHERE o.operation_id=? AND j.job_id=?",
                (row["operation_id"], row["job_id"])).fetchone()
            admission = None
            apply_pair = None
            if isinstance(row.get("host_admission_id"), str) and row["host_admission_id"]:
                admission = handle.execute(
                    "SELECT * FROM host_control_admissions WHERE admission_id=?",
                    (row["host_admission_id"],)).fetchone()
                if admission is not None:
                    apply_pair = handle.execute(
                        "SELECT o.operation_id, o.operation, o.status, o.metadata,"
                        " j.job_id, j.status AS job_status"
                        " FROM operations o JOIN jobs j ON j.operation_id=o.operation_id"
                        " WHERE o.operation_id=? AND j.job_id=?",
                        (admission["operation_id"], admission["job_id"])).fetchone()
            prior = None
            close_event = None
            if isinstance(row.get("supersedes_birth_sha256"), str) and row["supersedes_birth_sha256"]:
                prior = handle.execute(
                    "SELECT * FROM launch_birth_admissions WHERE birth_sha256=?",
                    (row["supersedes_birth_sha256"],)).fetchone()
                if prior is not None and type(prior["close_event_id"]) is int:
                    close_event = handle.execute(
                        "SELECT id,job_id,event,metadata FROM job_events WHERE id=?",
                        (prior["close_event_id"],)).fetchone()
            authorization = None
            if (isinstance(row.get("authorization_operation_id"), str)
                    and row["authorization_operation_id"]):
                authorization = handle.execute(
                    "SELECT o.operation_id, o.operation, o.status, o.metadata,"
                    " j.job_id, j.status AS job_status"
                    " FROM operations o JOIN jobs j ON j.operation_id=o.operation_id"
                    " WHERE o.operation_id=? AND j.job_id=?",
                    (row["authorization_operation_id"], row["authorization_job_id"])).fetchone()
            open_rows = handle.execute(
                "SELECT birth_sha256 FROM launch_birth_admissions"
                " WHERE operation_id=? AND role=? AND argv_sha256=? AND session_id=?"
                " AND birth_state <> 'CLOSED'",
                tuple(row[column] for column in LAUNCH_BIRTH_ORIGIN_INDEX_COLUMNS)).fetchall()
            auth_users = handle.execute(
                "SELECT birth_sha256 FROM launch_birth_admissions"
                " WHERE authorization_operation_id=?",
                (row["authorization_operation_id"],)).fetchall() \
                if row.get("authorization_operation_id") else []
            abandon_events = handle.execute(
                "SELECT id,metadata FROM job_events WHERE job_id=?"
                " AND CAST(event AS TEXT)=?",
                (row["job_id"], LAUNCH_BIRTH_ABANDONED_EVENT)).fetchall()
        except WindowsBrokerError:
            raise
        except BaseException as exc:
            raise WindowsBrokerError(
                "HOST_BROKER_AUTHORITY_UNREADABLE",
                "the durable per-birth admission could not be read back",
                safe_retry=False, stage="execution") from exc
        finally:
            handle.close()

        digest = self._verify_birth_row(row, admission_id=admission_id)
        self._verify_origin(row, origin)
        self._verify_lineage(row, admission, apply_pair, prior, close_event,
                             authorization, open_rows, auth_users, abandon_events)
        self._verify_payload(op, payload, row)
        return {"admission_id": admission_id, "phase": "LAUNCH",
                "plan_sha256": plan_sha256, "step_index": int(row["birth_sequence"]),
                "action_id": "session0_birth:" + str(row["role"]),
                "resource_kind": "session0_desktop", "resource_key": op,
                "intent_record_sha256": digest}

    def _verify_birth_row(self, row: dict[str, Any], *, admission_id: str) -> str:
        sequence = row["birth_sequence"]
        if type(sequence) is not int or sequence < 1:
            self._refuse("HOST_BROKER_BIRTH_BINDING_MISMATCH",
                         "the stored birth sequence is not a positive integer")
        for column in ("operation_id", "job_id", "project_id", "host_id", "session_id",
                       "runtime_id", "purpose", "root_operation", "role",
                       "host_admission_id"):
            value = row.get(column)
            if not isinstance(value, str) or not value or not _ORIGIN_ID.fullmatch(value):
                self._refuse("HOST_BROKER_BIRTH_BINDING_MISMATCH",
                             "a stored birth admission identity field is unreadable")
        if (row["purpose"] not in PURPOSE_ROOTS
                or PURPOSE_ROOTS[row["purpose"]] != row["root_operation"]
                or row["role"] not in BIRTH_ROLES):
            self._refuse("HOST_BROKER_BIRTH_BINDING_MISMATCH",
                         "the stored birth purpose/root/role combination is invalid")
        if row["birth_state"] == "CLOSED":
            self._refuse("HOST_BROKER_BIRTH_CLOSED",
                         "the store record for this birth is CLOSED; that child's lifecycle is"
                         " over and a new child needs its own birth admission")
        if row["birth_state"] != BIRTH_DISPATCH_STATE:
            self._refuse("HOST_BROKER_BIRTH_STATE_UNKNOWN",
                         "the stored birth state is " + str(row["birth_state"])
                         + "; an abandoned or malformed birth is never relaunched")
        if (not isinstance(row["profile_sha256"], str)
                or not _SHA.fullmatch(row["profile_sha256"])
                or row["profile_sha256"] != self.profile.sha256
                or row["project_id"] != self.profile.project_id
                or row["host_id"] != self.profile.host_id):
            self._refuse("HOST_BROKER_ADMISSION_SCOPE_MISMATCH",
                         "the stored birth scope differs from the broker profile pins")
        for column in ("request_hash", "argv_sha256", "command_line_sha256", "plan_sha256"):
            if not isinstance(row.get(column), str) or not _SHA.fullmatch(row[column]):
                self._refuse("HOST_BROKER_BIRTH_BINDING_MISMATCH",
                             "a stored birth digest column is not a SHA-256 digest")
        if row["plan_sha256"] == row["profile_sha256"]:
            self._refuse("HOST_BROKER_BIRTH_PLAN_UNBOUND",
                         "a stored birth whose plan digest equals the profile digest has no"
                         " independent plan binding")
        if not isinstance(row.get("application_path"), str) or not row["application_path"]:
            self._refuse("HOST_BROKER_BIRTH_BINDING_MISMATCH",
                         "the stored birth application path is unreadable")
        supersession = (row.get("supersedes_birth_sha256"),
                        row.get("authorization_operation_id"), row.get("authorization_job_id"))
        if any(value is None for value in supersession) and any(
                value is not None for value in supersession):
            self._refuse("HOST_BROKER_BIRTH_BINDING_MISMATCH",
                         "the stored supersession fields are only partially recorded")
        image_rows = [image for image in self.profile.launch_images
                      if ntpath.normcase(image.path) == ntpath.normcase(row["application_path"])]
        if (len(image_rows) != 1 or image_rows[0].role != row["role"]
                or image_rows[0].role not in BIRTH_ROLES):
            self._refuse("HOST_BROKER_BIRTH_ROLE_MISMATCH",
                         "the stored birth application path is not the profile-pinned image "
                         "for its stored role")
        recomputed = launch_birth_admission_sha256(
            operation_id=row["operation_id"], job_id=row["job_id"],
            request_hash=row["request_hash"], birth_sequence=sequence,
            role=row["role"], argv_sha256=row["argv_sha256"],
            profile_sha256=row["profile_sha256"])
        if recomputed != row["birth_sha256"] or recomputed[:32] != admission_id[6:]:
            self._refuse("HOST_BROKER_BIRTH_BINDING_MISMATCH",
                         "the stored birth digest does not recompute from its own row")
        return recomputed

    def _verify_origin(self, row: dict[str, Any], origin: Any) -> dict[str, Any]:
        if origin is None:
            self._refuse("HOST_BROKER_BIRTH_ORIGIN_UNCOMMITTED",
                         "the birth names no committed durable operation/job pair")
        origin = dict(origin)
        if (origin["operation"] != row["root_operation"]
                or not isinstance(origin["request_hash"], str)
                or origin["request_hash"] != row["request_hash"]):
            self._refuse("HOST_BROKER_BIRTH_ORIGIN_MISMATCH",
                         "the durable operation no longer matches the birth request identity")
        status, job_status = origin["status"], origin["job_status"]
        try:
            operation_metadata = strict_json_loads(origin["metadata"] or "{}")
        except (TypeError, ValueError):
            operation_metadata = {}
        if row["root_operation"] == "session.start":
            if (status not in ("QUEUED", "RUNNING", "SUCCEEDED")
                    or job_status not in ("QUEUED", "RUNNING", "SUCCEEDED")
                    or job_status != status):
                self._refuse("HOST_BROKER_BIRTH_ORIGIN_NOT_ACTIVE",
                             "the PROJECT origin operation/job is no longer an active or "
                             "succeeded start; a terminal or unknown start cannot birth a child")
            for column, field in (("project_id", "project_id"), ("session_id", "session_id"),
                                  ("runtime_id", "runtime_id")):
                if operation_metadata.get(field) != row[column]:
                    self._refuse("HOST_BROKER_BIRTH_ORIGIN_MISMATCH",
                                 "the session.start metadata no longer names the birth "
                                 "project/session/runtime")
            if operation_metadata.get("project_id") != self.profile.project_id:
                self._refuse("HOST_BROKER_ADMISSION_SCOPE_MISMATCH",
                             "the session.start metadata project differs from the broker profile")
            if operation_metadata.get("qualification_admission_id") != row["host_admission_id"]:
                self._refuse("HOST_BROKER_BIRTH_PLAN_UNBOUND",
                             "the session.start metadata does not name the stored"
                             " qualification admission behind this birth plan")
            return origin
        if status != "RUNNING" or job_status != "RUNNING":
            self._refuse("HOST_BROKER_BIRTH_ORIGIN_NOT_ACTIVE",
                         "the APPLY origin operation/job is not still running; a completed, "
                         "failed or unknown APPLY cannot birth a qualification child")
        return origin

    def _verify_lineage(self, row: dict[str, Any], admission: Any, apply_pair: Any,
                        prior: Any, close_event: Any, authorization: Any,
                        open_rows: Sequence[Any], auth_users: Sequence[Any],
                        abandon_events: Sequence[Any]) -> None:
        if abandon_events:
            self._refuse("HOST_BROKER_BIRTH_STATE_UNKNOWN",
                         "a durable abandon event exists for this birth, so its outcome is"
                         " unverified and it is never relaunched")
        if len(open_rows) != 1 or open_rows[0]["birth_sha256"] != row["birth_sha256"]:
            self._refuse("HOST_BROKER_BIRTH_AMBIGUOUS",
                         "more than one open birth shares this origin/role/argv/session;"
                         " which child would be launched is not provable")
        if admission is None:
            self._refuse("HOST_BROKER_BIRTH_PLAN_UNBOUND",
                         "the stored birth admission id names no committed host-control"
                         " admission, so the plan behind this birth is unbound")
        admission = dict(admission)
        if (admission["admission_id"] != row["host_admission_id"]
                or admission["phase"] != "APPLY"
                or admission["plan_sha256"] != row["plan_sha256"]
                or admission["profile_sha256"] != row["profile_sha256"]
                or admission["project_id"] != row["project_id"]
                or admission["host_id"] != row["host_id"]):
            self._refuse("HOST_BROKER_BIRTH_ORIGIN_MISMATCH",
                         "the host-control admission no longer matches the birth binding")
        if admission["state"] not in ("ADMITTED", "APPLIED"):
            self._refuse("HOST_BROKER_BIRTH_ORIGIN_RECOVERY_REQUIRED",
                         "the origin admission is " + str(admission["state"])
                         + "; a recovery-fenced or withdrawn mutation may not birth a child")
        if row["root_operation"] == "session.start":
            if (apply_pair is None or apply_pair["operation"] != "host.change.apply"
                    or apply_pair["status"] not in ("QUEUED", "RUNNING", "SUCCEEDED")
                    or apply_pair["job_status"] != apply_pair["status"]):
                self._refuse("HOST_BROKER_BIRTH_PLAN_UNBOUND",
                             "the qualification admission has no committed active"
                             " host.change.apply operation/job pair")
            try:
                apply_metadata = strict_json_loads(apply_pair["metadata"] or "{}")
            except (TypeError, ValueError):
                apply_metadata = {}
            host_control = (apply_metadata.get("host_control")
                            if isinstance(apply_metadata, Mapping) else None)
            if (not isinstance(host_control, Mapping)
                    or host_control.get("admission_id") != admission["admission_id"]
                    or host_control.get("plan_sha256") != admission["plan_sha256"]):
                self._refuse("HOST_BROKER_BIRTH_PLAN_UNBOUND",
                             "the APPLY operation no longer names this admission and plan digest")
        else:
            if (admission["operation_id"] != row["operation_id"]
                    or admission["job_id"] != row["job_id"]):
                self._refuse("HOST_BROKER_BIRTH_ORIGIN_MISMATCH",
                             "the APPLY admission belongs to a different operation/job than"
                             " this birth")
        try:
            root_identity = strict_json_loads(admission["root_identity_json"])
        except (TypeError, ValueError):
            self._refuse("HOST_BROKER_BIRTH_ORIGIN_MISMATCH",
                         "the origin admission root identity is not readable")
        if root_identity != self.profile.root.as_dict():
            self._refuse("HOST_BROKER_ADMISSION_SCOPE_MISMATCH",
                         "the origin admission root identity differs from the broker profile")
        if row.get("supersedes_birth_sha256") is None:
            if authorization is not None or auth_users:
                self._refuse("HOST_BROKER_BIRTH_BINDING_MISMATCH",
                             "a first birth for this triple carries an authorization record")
            return
        if prior is None:
            self._refuse("HOST_BROKER_BIRTH_SUPERSEDE_UNBOUND",
                         "the stored predecessor birth is not a committed row")
        prior = dict(prior)
        for column in LAUNCH_BIRTH_ORIGIN_INDEX_COLUMNS:
            if prior.get(column) != row[column]:
                self._refuse("HOST_BROKER_BIRTH_SUPERSEDE_UNBOUND",
                             "the stored predecessor is not the same origin/role/argv/session")
        if (prior["birth_state"] != "CLOSED"
                or type(prior["close_event_id"]) is not int
                or prior["birth_sequence"] >= row["birth_sequence"]):
            self._refuse("HOST_BROKER_BIRTH_SUPERSEDE_UNBOUND",
                         "the predecessor birth is not durably closed before this sequence")
        if (close_event is None or close_event["id"] != prior["close_event_id"]
                or close_event["job_id"] != prior["job_id"]
                or close_event["event"] != LAUNCH_BIRTH_CLOSED_EVENT):
            self._refuse("HOST_BROKER_BIRTH_TERMINATION_UNPROVEN",
                         "no durable termination event on the predecessor's own job proves"
                         " that child exited")
        try:
            close_metadata = strict_json_loads(close_event["metadata"] or "{}")
        except (TypeError, ValueError):
            self._refuse("HOST_BROKER_BIRTH_TERMINATION_UNPROVEN",
                         "the predecessor termination event metadata is not readable")
        if (not isinstance(close_metadata, Mapping)
                or close_metadata.get("birth_sha256") != prior["birth_sha256"]
                or close_metadata.get("birth_sequence") != prior["birth_sequence"]):
            self._refuse("HOST_BROKER_BIRTH_TERMINATION_UNPROVEN",
                         "the termination event does not bind the predecessor birth")
        if authorization is None:
            self._refuse("HOST_BROKER_BIRTH_AUTHORIZATION_UNBOUND",
                         "the fresh authorizing operation/job pair is not committed")
        authorization = dict(authorization)
        if (authorization["operation_id"] != row["authorization_operation_id"]
                or authorization["job_id"] != row["authorization_job_id"]
                or authorization["operation"] != "session.connect"):
            self._refuse("HOST_BROKER_BIRTH_AUTHORIZATION_UNBOUND",
                         "only a committed durable session.connect authorizes a re-birth")
        if (authorization["status"] not in ("QUEUED", "RUNNING")
                or authorization["job_status"] != authorization["status"]):
            self._refuse("HOST_BROKER_BIRTH_AUTHORIZATION_NOT_ACTIVE",
                         "the authorizing session.connect is terminal or unknown")
        try:
            auth_metadata = strict_json_loads(authorization["metadata"] or "{}")
        except (TypeError, ValueError):
            auth_metadata = {}
        for field, column in (("project_id", "project_id"), ("session_id", "session_id"),
                              ("runtime_id", "runtime_id")):
            if auth_metadata.get(field) != row[column]:
                self._refuse("HOST_BROKER_BIRTH_AUTHORIZATION_UNBOUND",
                             "the authorizing session.connect names a different"
                             " project/session/runtime")
        if (len(auth_users) != 1
                or auth_users[0]["birth_sha256"] != row["birth_sha256"]):
            self._refuse("HOST_BROKER_BIRTH_AUTHORIZATION_REPLAYED",
                         "this durable connect already authorized another birth")
        # The predecessor's CLOSED row and termination event are daemon-
        # writable bookkeeping.  Termination authority is the broker's own
        # claim ledger: desktop.settle reaches DONE only after the broker
        # proved this exact child's exit on the original handle it retained,
        # the ledger object is identity- and DACL-pinned where the daemon
        # cannot write, and a settle claim that ended CLAIMED, UNKNOWN or
        # REFUSED (crash, refused settle, restart that lost the handle) can
        # never be re-dispatched into DONE.  Without the journal wired, no
        # supersession is verifiable at all and this refuses fail closed.
        journal = self._settlement_journal
        if journal is None:
            self._refuse("HOST_BROKER_BIRTH_SETTLEMENT_JOURNAL_UNBOUND",
                         "this launch authority holds no broker claim journal, so the"
                         " predecessor's termination can never be proven and a"
                         " superseding birth is not dispatched on store bookkeeping")
        settlement_state = journal.state_of(journal.claim_key(
            "birth:" + prior["birth_sha256"][:32], "desktop.settle",
            int(prior["birth_sequence"]), prior["birth_sha256"]))
        if settlement_state != "DONE":
            self._refuse("HOST_BROKER_BIRTH_SETTLEMENT_UNPROVEN",
                         "the broker claim journal records the predecessor's"
                         " desktop.settle as " + str(settlement_state) + "; only a DONE"
                         " settlement proven by the broker on its retained original"
                         " child handle authorizes a superseding birth")

    def _verify_payload(self, op: str, payload: Any, row: dict[str, Any]) -> None:
        if not isinstance(payload, Mapping):
            self._refuse("HOST_BROKER_PAYLOAD_INVALID", "the desktop payload is not a mapping")
        if op == "desktop.create":
            if (set(payload) != {"birth_binding_sha256"}
                    or payload["birth_binding_sha256"] != row["birth_sha256"]):
                self._refuse("HOST_BROKER_BIRTH_BINDING_MISMATCH",
                             "the desktop.create wire birth binding differs from the stored row")
            return
        if op == "desktop.launch_create":
            if payload.get("command_line_sha256") != row["command_line_sha256"]:
                self._refuse("HOST_BROKER_BIRTH_ARGV_MISMATCH",
                             "the launch command-line digest differs from the minted birth")
            command_line = payload.get("command_line")
            if (not isinstance(command_line, str) or not command_line
                    or hashlib.sha256(command_line.encode("utf-16-le")).hexdigest()
                    != payload.get("command_line_sha256")):
                self._refuse("HOST_BROKER_BIRTH_ARGV_MISMATCH",
                             "the launch wire command line does not match its own digest")
            application_path = payload.get("application_path")
            if (not isinstance(application_path, str)
                    or ntpath.normcase(application_path)
                    != ntpath.normcase(row["application_path"])):
                self._refuse("HOST_BROKER_BIRTH_ARGV_MISMATCH",
                             "the launch application path differs from the minted birth")
            image_rows = [image for image in self.profile.launch_images
                          if ntpath.normcase(image.path) == ntpath.normcase(application_path)]
            if (len(image_rows) != 1 or image_rows[0].role != row["role"]
                    or image_rows[0].role not in BIRTH_ROLES):
                self._refuse("HOST_BROKER_BIRTH_ROLE_MISMATCH",
                             "the launch image/role pairing differs from the profile pins")
            # The handle integers are peer-process locators, never authority;
            # they still have to be well formed before any later pull begins.
            if type(payload.get("token_handle")) is not int or payload["token_handle"] <= 0:
                self._refuse("HOST_BROKER_PAYLOAD_INVALID",
                             "the birth token handle value is malformed")
            stdio = payload.get("stdio_handles")
            if (not isinstance(stdio, list) or len(stdio) > _MAX_HANDOFF_STDIO
                    or any(type(item) is not int or item <= 0 for item in stdio)):
                self._refuse("HOST_BROKER_PAYLOAD_INVALID",
                             "the birth stdio handle values are malformed")
            validate_launch_flags(payload.get("creation_flags"))
            return
        # desktop.settle: the desktop id itself is bound by the broker backend's
        # own created-desktop state; the birth admission makes the release
        # exactly-once per birth, and no other birth's claim can release it.
        if (set(payload) != {"desktop_id", "child_exit_attested"}
                or not isinstance(payload.get("desktop_id"), str)
                or not 0 < len(payload["desktop_id"]) <= 128
                or type(payload.get("child_exit_attested")) is not bool):
            self._refuse("HOST_BROKER_PAYLOAD_INVALID",
                         "the desktop.settle payload is not closed and bounded")
    # -- restricted token + stdio handoff ---------------------------------
    #
    # Observation contract (produced by the broker backend after it reads
    # each duplicated object back with its own OS queries): a mapping with
    # state="OBSERVED", token_kind in {"primary","impersonation"}, user_sid,
    # token_id and authentication_id as positive ints, is_appcontainer as a
    # strict bool, groups/restricted_sids as lists of {"sid","attributes"}
    # rows, privileges as a list of {"luid","name","attributes"} rows, and
    # integrity_sid plus integrity_attributes.  A missing or malformed field
    # is reported as UNOBSERVED (unproven), never silently accepted.

    def _handoff_proof_fields(self, birth_proof: Any) -> tuple[str, int]:
        if (not isinstance(birth_proof, Mapping)
                or birth_proof.get("phase") != "LAUNCH"
                or birth_proof.get("resource_kind") != "session0_desktop"
                or not isinstance(birth_proof.get("intent_record_sha256"), str)
                or _SHA.fullmatch(birth_proof["intent_record_sha256"]) is None
                or type(birth_proof.get("step_index")) is not int
                or birth_proof["step_index"] < 1):
            self._refuse("HOST_BROKER_BIRTH_BINDING_MISMATCH",
                         "the token handoff carries no recomputed birth proof")
        return str(birth_proof["intent_record_sha256"]), int(birth_proof["step_index"])

    @staticmethod
    def _handoff_session_fields(session: Any) -> tuple[int, str]:
        if (not isinstance(session, Mapping) or type(session.get("client_pid")) is not int
                or not isinstance(session.get("creation_filetime_hex"), str)
                or _FILETIME_HEX.fullmatch(session["creation_filetime_hex"]) is None):
            self._refuse("HOST_BROKER_BIRTH_HANDOFF_SESSION_UNBOUND",
                         "the token handoff needs the authenticated peer PID and its "
                         "raw creation FILETIME")
        return int(session["client_pid"]), str(session["creation_filetime_hex"])

    @staticmethod
    def _observation_defect(observation: Any) -> str | None:
        if not isinstance(observation, Mapping) or observation.get("state") != "OBSERVED":
            return "the token observation is absent or incomplete"
        if observation.get("token_kind") not in ("primary", "impersonation"):
            return "TOKEN_TYPE was not observed"
        if type(observation.get("is_appcontainer")) is not bool:
            return "TokenIsAppContainer was not observed"
        user = observation.get("user_sid")
        if not isinstance(user, str) or _SID.fullmatch(user) is None:
            return "TokenUser is not a canonical SID"
        for field in ("token_id", "authentication_id"):
            if type(observation.get(field)) is not int or observation[field] <= 0:
                return f"TOKEN_STATISTICS.{field} is unavailable"
        integrity_sid = observation.get("integrity_sid")
        if (not isinstance(integrity_sid, str) or _SID.fullmatch(integrity_sid) is None
                or type(observation.get("integrity_attributes")) is not int
                or not 0 <= observation["integrity_attributes"] <= 0xFFFFFFFF):
            return "the integrity label row is incomplete"
        for field in ("groups", "restricted_sids"):
            rows = observation.get(field)
            if not isinstance(rows, list) or not 1 <= len(rows) <= 4096:
                return f"{field} was not observed as a bounded complete list"
        privileges = observation.get("privileges")
        if not isinstance(privileges, list) or len(privileges) > 4096:
            return "TokenPrivileges was not observed as a bounded complete list"
        return None

    @staticmethod
    def _sid_row_map(rows: Any) -> dict[str, int] | None:
        out: dict[str, int] = {}
        for row in rows:
            if (not isinstance(row, Mapping) or not isinstance(row.get("sid"), str)
                    or _SID.fullmatch(row["sid"]) is None
                    or type(row.get("attributes")) is not int
                    or not 0 <= row["attributes"] <= 0xFFFFFFFF):
                return None
            key = row["sid"].casefold()
            if key in out:
                return None
            out[key] = row["attributes"]
        return out

    @staticmethod
    def _privilege_row_map(rows: Any) -> dict[str, tuple[str, int]] | None:
        out: dict[str, tuple[str, int]] = {}
        for row in rows:
            if (not isinstance(row, Mapping) or not isinstance(row.get("name"), str)
                    or not 0 < len(row["name"]) <= 256
                    or type(row.get("attributes")) is not int
                    or not 0 <= row["attributes"] <= 0xFFFFFFFF
                    or type(row.get("luid")) is not int or row["luid"] <= 0):
                return None
            key = row["name"].casefold()
            if key in out:
                return None
            out[key] = (row["name"], row["attributes"])
        return out

    def _verify_restricted_reduction(self, source: Mapping[str, Any],
                                     candidate: Mapping[str, Any]) -> None:
        """Refuse unless candidate == source minus every unapproved privilege.

        This is the exact restriction OriginalBirthPreparation applies to the
        admitted birth's own submitted primary token, verified against the
        peer's live process token that the broker read independently.  An
        unrestricted copy, a foreign token, an impersonation token, a reused
        token object, or any drift in user/logon/groups/restricting SIDs or
        integrity fails here even if the wire claimed it was restricted.
        """
        def forged(detail: str) -> None:
            raise ExecutionContractError(
                "HOST_BROKER_BIRTH_TOKEN_FORGED",
                "the pulled birth token is not the exact restricted primary "
                "derived from the authenticated peer's live token: " + detail,
                safe_retry=False, stage="validation")

        if candidate["token_kind"] != "primary" or source["token_kind"] != "primary":
            forged("a birth token must be a primary token")
        if candidate["is_appcontainer"] or source["is_appcontainer"]:
            forged("the pre-child birth tokens are not AppContainer tokens")
        if candidate["user_sid"].casefold() != source["user_sid"].casefold():
            forged("TokenUser differs from the peer's live process token")
        if candidate["user_sid"].casefold() != LOCAL_SYSTEM_SID.casefold():
            forged("a birth token must carry the LocalSystem TokenUser that the "
                   "authenticated service peer was verified to have")
        if policy_service_sid(self.profile).casefold() not in (
                row["sid"].casefold() for row in source["groups"]):
            forged("the peer's live token groups lack the pinned ControlDaemon "
                   "service SID, so this is not the authenticated service process")
        if candidate["authentication_id"] != source["authentication_id"]:
            forged("AuthenticationId differs from the peer's live process token")
        if candidate["token_id"] == source["token_id"]:
            forged("TokenId names the peer process token itself, not a derived token")
        if (self._sid_row_map(candidate["groups"]) != self._sid_row_map(source["groups"])
                or self._sid_row_map(candidate["groups"]) is None):
            forged("TokenGroups differs from the peer's live process token")
        restricting = self._sid_row_map(candidate["restricted_sids"])
        if restricting != self._sid_row_map(source["restricted_sids"]) or restricting is None:
            forged("the restricting SID rows differ from the peer's live process token")
        policy = self.profile.windows_isolation
        if (policy is None
                or policy_service_sid(self.profile).casefold() not in restricting
                or SERVICE_SID_WRITE_WELL_KNOWN.casefold() not in restricting):
            forged("the restricting SID list lacks the pinned RESTRICTED(3) service "
                   "SID plus SERVICE_SID_WRITE_WELL_KNOWN proof")
        if (candidate["integrity_sid"].casefold() != source["integrity_sid"].casefold()
                or candidate["integrity_attributes"] != source["integrity_attributes"]):
            forged("the integrity label differs from the peer's live process token")
        source_privileges = self._privilege_row_map(source["privileges"])
        candidate_privileges = self._privilege_row_map(candidate["privileges"])
        if source_privileges is None or candidate_privileges is None:
            forged("a privilege row is malformed")
        expected = {key: row for key, row in source_privileges.items()
                    if key == _ALLOWED_PRIVILEGE_KEY}
        if candidate_privileges != expected:
            forged("the privilege list is not the source privileges with every entry "
                   "except " + ALLOWED_BIRTH_PRIVILEGE + " deleted")

    def _verify_stdio_rows(self, stdio_observations: Any) -> None:
        if not isinstance(stdio_observations, list):
            self._refuse("HOST_BROKER_BIRTH_STDIO_FORGED",
                         "the stdio observations are not a closed list")
        broker_pipe = str(self.profile.windows_isolation.broker.pipe_name)
        tail = broker_pipe
        if tail.casefold().startswith(_PIPE_CLIENT_PREFIX):
            tail = tail[len(_PIPE_CLIENT_PREFIX):]
        forbidden_path = (_PIPE_DEVICE_PREFIX + tail).casefold()
        for row in stdio_observations:
            if (not isinstance(row, Mapping)
                    or set(row) != {"object_type", "inheritable", "object_path"}
                    or row["object_type"] != "pipe"
                    or type(row["inheritable"]) is not bool
                    or row["inheritable"] is not True
                    or not isinstance(row["object_path"], str)
                    or not 0 < len(row["object_path"]) <= 32768):
                self._refuse("HOST_BROKER_BIRTH_STDIO_FORGED",
                             "a birth stdio object is not a verified inheritable named pipe")
            if row["object_path"].casefold() == forbidden_path:
                self._refuse("HOST_BROKER_BIRTH_STDIO_FORGED",
                             "the broker's own authenticated pipe may never become child stdio")

    def admit_restricted_token_handoff(self, *, birth_proof: Any, session: Any,
                                       token_handle: Any, stdio_handles: Any,
                                       stdio_observations: Any,
                                       source_observation: Any,
                                       candidate_observation: Any) -> dict[str, Any]:
        """One verified pull of this birth's token and stdio, never retried.

        The attempt is recorded before any verdict: a forged, unreadable or
        abandoned handoff leaves the birth fenced, and a later request can
        never re-pull or re-present it.  Only a VERIFIED handoff may be
        handed to the native create, and only through the matching birth
        proof, exactly once.
        """
        digest, step_index = self._handoff_proof_fields(birth_proof)
        client_pid, birth_hex = self._handoff_session_fields(session)
        values = [token_handle] + (list(stdio_handles)
                                   if isinstance(stdio_handles, list) else [object()])
        if any(type(value) is not int or value <= 0 for value in values):
            self._refuse("HOST_BROKER_BIRTH_HANDOFF_INVALID",
                         "a handed-over peer handle value is malformed")
        if len(stdio_handles) > _MAX_HANDOFF_STDIO:
            self._refuse("HOST_BROKER_BIRTH_HANDOFF_INVALID",
                         "a birth handoff carries more than the three stdio slots")
        with self._handoff_lock:
            if digest in self._launch_handoffs:
                self._refuse("HOST_BROKER_BIRTH_TOKEN_REPLAYED",
                             "this birth already had its one token handoff attempt; "
                             "a pull is never re-attempted after refusal, ambiguity or use")
            record = {"state": "UNKNOWN", "intent_record_sha256": digest,
                      "step_index": step_index, "client_pid": client_pid,
                      "creation_filetime_hex": birth_hex,
                      "token_handle": int(token_handle),
                      "stdio_handles": [int(value) for value in stdio_handles]}
            self._launch_handoffs[digest] = record
        for observation in (source_observation, candidate_observation):
            defect = self._observation_defect(observation)
            if defect is not None:
                with self._handoff_lock:
                    record["state"] = "UNOBSERVED"
                raise ExecutionContractError(
                    "HOST_BROKER_BIRTH_TOKEN_UNOBSERVED",
                    "the broker could not completely read back a pulled birth token: "
                    + defect, safe_retry=False, stage="execution",
                    details={"ambiguous": True})
        self._verify_restricted_reduction(source_observation, candidate_observation)
        self._verify_stdio_rows(stdio_observations)
        binding = canonical_sha({
            "birth_sha256": digest, "birth_sequence": step_index,
            "client_pid": client_pid, "client_creation_filetime_hex": birth_hex,
            "token_kind": candidate_observation["token_kind"],
            "is_appcontainer": candidate_observation["is_appcontainer"],
            "user_sid": candidate_observation["user_sid"].casefold(),
            "token_id": candidate_observation["token_id"],
            "authentication_id": candidate_observation["authentication_id"],
            "groups": sorted((row["sid"].casefold(), row["attributes"])
                             for row in candidate_observation["groups"]),
            "restricted_sids": sorted((row["sid"].casefold(), row["attributes"])
                                      for row in candidate_observation["restricted_sids"]),
            "privileges": sorted((row["name"].casefold(), row["attributes"])
                                 for row in candidate_observation["privileges"]),
            "integrity_sid": candidate_observation["integrity_sid"].casefold(),
            "integrity_attributes": candidate_observation["integrity_attributes"]})
        with self._handoff_lock:
            record["state"] = "VERIFIED"
            record["token_binding_sha256"] = binding
        return dict(record)

    def _live_handoff(self, birth_proof: Any, allowed_states: tuple[str, ...],
                      code: str, message: str) -> dict[str, Any]:
        digest, step_index = self._handoff_proof_fields(birth_proof)
        with self._handoff_lock:
            record = self._launch_handoffs.get(digest)
            if (record is None or record["state"] not in allowed_states
                    or record["step_index"] != step_index):
                self._refuse(code, message)
            return record

    def restricted_primary_token(self, birth_proof: Any) -> dict[str, Any]:
        """Hand the verified one-shot token+stdio record to the native create.

        Only the matching verified handoff qualifies, and handing it over
        flips its state so no second dispatch can use the same pull.
        """
        digest, step_index = self._handoff_proof_fields(birth_proof)
        with self._handoff_lock:
            record = self._launch_handoffs.get(digest)
            if (record is None or record["state"] != "VERIFIED"
                    or record["step_index"] != step_index):
                self._refuse(
                    "HOST_BROKER_BIRTH_TOKEN_UNVERIFIED",
                    "no verified unconsumed token handoff exists for this exact birth proof")
            assert record is not None  # _refuse always raises
            record["state"] = "HANDED"
            return dict(record)

    def token_binding_sha256(self, birth_proof: Any) -> str:
        """The broker-read token identity digest bound to one birth."""
        record = self._live_handoff(
            birth_proof, ("VERIFIED", "HANDED"), "HOST_BROKER_BIRTH_TOKEN_UNVERIFIED",
            "no broker-read token binding exists for this exact birth proof")
        return str(record["token_binding_sha256"])

    def abandon_restricted_token_handoff(self, birth_proof: Any) -> None:
        """Fence a verified handoff the native path will never consume."""
        digest, step_index = self._handoff_proof_fields(birth_proof)
        with self._handoff_lock:
            record = self._launch_handoffs.get(digest)
            if (record is not None and record["state"] == "VERIFIED"
                    and record["step_index"] == step_index):
                record["state"] = "ABANDONED"


__all__ = ["BIRTH_DISPATCH_STATE", "BIRTH_ROLES", "PURPOSE_ROOTS",
           "ALLOWED_BIRTH_PRIVILEGE",
           "OperationStoreLaunchAdmissionAuthority", "argv_sha256",
           "command_line_sha256", "validate_birth_command"]
