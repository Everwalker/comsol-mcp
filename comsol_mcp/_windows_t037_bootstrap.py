"""One explicitly configured private SCM bootstrap request, without a queue.

Reading intent never establishes native policy proof. Only a live sealed SCM
runtime may submit it through the daemon's existing authority and serial lane.

The V1 schema stays exactly one single-request APPLY or RESTORE. The V2
sequence schema carries an ordered list of separately approved V1-shaped steps
that must run inside one live SCM service lifetime (for example loopback
exemption CREATE, then a qualification-bearing WFP CREATE, then the reverse
restore order). It never mixes scopes inside one plan: each step keeps its own
exact plan envelope, provider authorization reference and original receipt,
every step is validated before any dispatch, and the daemon dispatches the
next step only after the previous step confirmed terminal success.

The PAIR schema carries one APPLY-shaped V1/sequence document and one
RESTORE-shaped V1/sequence document in a fixed order, so a barrier start can
deliver BOTH phases inside one admitted service lifetime. The halves stay
separate approvals: the pair never merges plan, provider authorization or
receipt material, every half is fully validated before anything dispatches,
and the RESTORE half runs only after the APPLY half reported confirmed
terminal success. A stopping APPLY never triggers an automatic RESTORE.

How a RESTORE receipt can be known at startup: it cannot be invented for a
future effect.  It is legitimate only as the record a durable APPLY already
accepted -- the ordinary cross-lifetime restore, or an install precomputation
that happens to name exactly the record this run's APPLY will accept.  The
pair enforces that proof instead of trusting the precomputation: before the
RESTORE half dispatches, the RESTORE document's receipt is compared
field-by-field (plan digest, host, platform, every captured row, receipt
digest) against the AppliedHostChangeReceipt the daemon's APPLY half ACTUALLY
returned, and a mismatch stops the pair with no RESTORE effect.  A precomputed
document alone is not proof, and ordered-sequence APPLY halves are not
pairable at all: the sequence outcome publishes completed plan digests, not
the applied receipts, so the binding cannot be proven and sequence halves are
refused for pairs.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import os
import re
import threading
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ._windows_t037_broker import WindowsScmError

SCHEMA = 'COMSOL_MCP_WINDOWS_SCM_BOOTSTRAP_V1'
SEQUENCE_SCHEMA = 'COMSOL_MCP_WINDOWS_SCM_BOOTSTRAP_SEQUENCE_V1'
PAIR_SCHEMA = 'COMSOL_MCP_WINDOWS_SCM_BOOTSTRAP_PAIR_V1'
SEQUENCE_OUTCOME_SCHEMA = 'COMSOL_MCP_WINDOWS_SCM_BOOTSTRAP_SEQUENCE_OUTCOME_V1'
MAX_REQUEST_BYTES = 2 * 1024 * 1024
MAX_DEPTH = 32
MAX_NODES = 100_000
MAX_SEQUENCE_STEPS = 8
_WINDOWS = os.name == 'nt'
_SHA_TEXT = re.compile(r'\A[0-9a-f]{64}\Z')


def _fail(code, message):
    raise WindowsScmError(code, message, safe_retry=False, stage='validation')


def _object(pairs):
    row = {}
    for key, value in pairs:
        if key in row:
            _fail('SCM_BOOTSTRAP_DUPLICATE_KEY', 'bootstrap JSON contains a duplicate object key')
        row[key] = value
    return row


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=False, allow_nan=False)


def _decode(raw: bytes):
    if not isinstance(raw, bytes) or not 1 <= len(raw) <= MAX_REQUEST_BYTES:
        _fail('SCM_BOOTSTRAP_SIZE_INVALID', 'bootstrap JSON size is outside its bound')
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_object,
                           parse_constant=lambda _: _fail('SCM_BOOTSTRAP_JSON_INVALID', 'nonfinite JSON is forbidden'))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        _fail('SCM_BOOTSTRAP_JSON_INVALID', 'bootstrap must be bounded UTF-8 JSON')
    pending = [(value, 0)]
    count = 0
    while pending:
        item, depth = pending.pop()
        count += 1
        if depth > MAX_DEPTH or count > MAX_NODES:
            _fail('SCM_BOOTSTRAP_JSON_LIMIT', 'bootstrap JSON exceeds structural bounds')
        if isinstance(item, dict):
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            pending.extend((child, depth + 1) for child in item)
        elif isinstance(item, float) and not math.isfinite(item):
            _fail('SCM_BOOTSTRAP_JSON_INVALID', 'nonfinite JSON is forbidden')
    return value


def read_private_bootstrap(path, *, allowed_readonly_sid: str | None = None) -> bytes:
    """Read the exact owner/DACL/path-chain protected file through one handle.

    ``allowed_readonly_sid`` optionally admits that canonical NT SERVICE SID's
    read-only Allow ACE on the protected file; the daemon's own read path and
    the owner/daemon trust rules stay unchanged.
    """
    if not _WINDOWS:
        _fail('SCM_BOOTSTRAP_WINDOWS_REQUIRED', 'private bootstrap loading requires Windows handle/ACL APIs')
    target = Path(path)
    if not target.is_absolute() or '..' in target.parts or target.name in {'', '.', '..'}:
        _fail('SCM_BOOTSTRAP_PATH_INVALID', 'bootstrap requires an absolute canonical file path')
    from ._host_scoped_provider import verify_private_path_security
    from ._windows_parameter_publish import _API
    api = _API()
    allowance = {"allowed_readonly_sid": allowed_readonly_sid} if allowed_readonly_sid is not None else {}
    before = verify_private_path_security(target, directory=False, **allowance)
    chain = api.open_security_path(target.parent, directory=True)
    handle = None
    try:
        handle = api.open_source(chain[-1], target.name)
        fingerprint = api.source_fingerprint(handle)
        identity, size, _created, _written, links = fingerprint
        expected = {'device': identity[0], 'inode': identity[1],
                    'security_sha256': before['security_sha256']}
        if (before['identity'] != expected or links != 1
                or not 1 <= size <= MAX_REQUEST_BYTES
                or before['security_semantics'] != 'windows-read-control-owner-dacl-persistent-acls'):
            _fail('SCM_BOOTSTRAP_PINNING_INVALID', 'bootstrap identity, link count, ACL semantics or size is invalid')
        payload = bytearray()
        while len(payload) < size:
            block = api.read_chunk(handle, min(16384, size - len(payload)))
            if not block:
                _fail('SCM_BOOTSTRAP_FILE_CHANGED', 'bootstrap file ended before its pinned size')
            payload.extend(block)
        if api.read_chunk(handle, 1) or api.source_fingerprint(handle) != fingerprint:
            _fail('SCM_BOOTSTRAP_FILE_CHANGED', 'bootstrap file changed during pinned read')
        after = verify_private_path_security(target, directory=False, expected_identity=expected, **allowance)
        if after['security_sha256'] != before['security_sha256']:
            _fail('SCM_BOOTSTRAP_FILE_CHANGED', 'bootstrap ACL changed during pinned read')
        return bytes(payload)
    finally:
        if handle is not None:
            api.close(handle)
        for item in reversed(chain):
            api.close(item)


@dataclass(frozen=True)
class BootstrapRequest:
    phase: str
    authorization_ref: str
    plan: Any
    receipt: Any
    source_sha256: str


def _require_profile(profile):
    from ._windows_t037 import WindowsT037ProfileV2
    if type(profile) is not WindowsT037ProfileV2:
        _fail('SCM_BOOTSTRAP_PROFILE_REQUIRED', 'bootstrap requires the daemon trusted v2 profile')


def _require_binding(value, profile):
    if (value['service_name'] != profile.service_name
            or value['profile_source_sha256'] != profile.source_sha256
            or value['host_profile_sha256'] != profile.sha256
            or value['project_id'] != profile.host_resource_profile.project_id):
        _fail('SCM_BOOTSTRAP_PROFILE_MISMATCH', 'bootstrap does not bind this exact service/profile/project')


def _validated_plan(selected, profile):
    from . import _w26_os_resources as resources
    from ._windows_host_change import _normalize_supported_actions
    if not isinstance(selected, dict) or set(selected) != {'payload_json', 'sha256'}:
        _fail('SCM_BOOTSTRAP_PLAN_INVALID', 'bootstrap requires the exact immutable plan envelope')
    if not isinstance(selected['payload_json'], str):
        _fail('SCM_BOOTSTRAP_PLAN_INVALID', 'plan payload must be a JSON string')
    _decode(selected['payload_json'].encode('utf-8'))  # Nested JSON has the same duplicate/depth bounds.
    plan = resources.HostChangePlan(selected['payload_json'], selected['sha256'])
    resources.validate_host_change_plan(plan)
    actions = _normalize_supported_actions(plan, profile.host_resource_profile)[1]
    return plan, actions


def _validated_receipt(r, plan, profile):
    from . import _w26_os_resources as resources
    from ._windows_host_change import _verify_receipt, _verify_sequence_receipt
    if not isinstance(r, dict) or set(r) != {'plan_sha256', 'host_id', 'platform', 'actions', 'receipt_sha256'}:
        _fail('SCM_BOOTSTRAP_RECEIPT_INVALID', 'RESTORE requires the exact receipt envelope')
    from ._windows_filter_group import is_group
    group_restore = is_group(plan.as_dict()['change_manifest'])
    if not isinstance(r['actions'], list) or not (6 <= len(r['actions']) <= 4098 if group_restore else 1 <= len(r['actions']) <= 3):
        _fail('SCM_BOOTSTRAP_RECEIPT_INVALID', 'RESTORE receipt actions are outside the supported bound')
    receipt = resources.AppliedHostChangeReceipt(r['plan_sha256'], r['host_id'], r['platform'],
                                                 tuple(r['actions']), r['receipt_sha256'])
    # Both historical one-filter and V2 sequence receipts retain their
    # actual digest/schema. No translation may mint a replacement receipt.
    from . import _windows_loopback_exemption as loopback
    if loopback.is_leaf(plan.as_dict()['change_manifest']):
        # The loopback receipt is not a plain CREATE row: its single row
        # keeps the captured baseline digest in prior_resource_sha256, which
        # is the exact state the baseline restore is bound to. The sequence
        # receipt shape (null prior hash) does not apply to it.
        loopback.verify_receipt(plan, profile.host_resource_profile, receipt)
    else:
        from . import _windows_service_sid as service_sid
        from . import _windows_scm_broker_sid as broker_sid
        if service_sid.is_leaf(plan.as_dict()['change_manifest']):
            # The service SID receipt is also not a CREATE row: its single row
            # keeps the digest of the captured original service subject in
            # prior_resource_sha256 and the exact plan backup path. Only the
            # leaf's own closed-schema verifier may accept it here, and that
            # verifier binds the receipt to this plan/host/profile digest.
            # The actual original backup, live subject and durable successful
            # APPLY record are re-verified inside the real restore lane.
            service_sid.verify_receipt(plan, profile.host_resource_profile, receipt)
        elif broker_sid.is_leaf(plan.as_dict()['change_manifest']):
            # Same dedicated closed-row contract for the companion broker SID
            # leaf: prior_resource_sha256 is the captured original broker
            # subject digest, never null, and the row binds the exact plan
            # backup path. Parse-time shape proof is not authorization; the
            # restore lane re-verifies backup, primary/broker subjects and the
            # durable APPLY job before any effect.
            broker_sid.verify_receipt(plan, profile.host_resource_profile, receipt)
        elif len(receipt.actions) == 1 and isinstance(receipt.actions[0], dict) and 'resource_kind' not in receipt.actions[0]:
            _verify_receipt(plan, profile.host_resource_profile, receipt)
        else:
            _verify_sequence_receipt(plan, profile.host_resource_profile, receipt)
    return resources.AppliedHostChangeReceipt(
        receipt.plan_sha256, receipt.host_id, receipt.platform,
        tuple(MappingProxyType(dict(item)) for item in receipt.actions), receipt.receipt_sha256)


def _parse_v1_value(value, source_sha256, profile):
    fields = {'schema', 'service_name', 'profile_source_sha256', 'host_profile_sha256',
              'project_id', 'phase', 'authorization_ref', 'plan', 'receipt'}
    if not isinstance(value, dict) or set(value) != fields or value['schema'] != SCHEMA:
        _fail('SCM_BOOTSTRAP_SCHEMA_INVALID', 'bootstrap fields must match the exact closed schema')
    _require_binding(value, profile)
    plan, _actions = _validated_plan(value['plan'], profile)
    from ._windows_t037_broker import _authorization_ref
    authorization_ref = _authorization_ref(value['authorization_ref'])
    phase, receipt = value['phase'], None
    if phase == 'APPLY':
        if value['receipt'] is not None:
            _fail('SCM_BOOTSTRAP_RECEIPT_INVALID', 'APPLY must not carry a receipt')
    elif phase == 'RESTORE':
        receipt = _validated_receipt(value['receipt'], plan, profile)
    else:
        _fail('SCM_BOOTSTRAP_PHASE_INVALID', 'bootstrap phase must be APPLY or RESTORE')
    return BootstrapRequest(phase, authorization_ref, plan, receipt, source_sha256)


def parse_bootstrap(raw: bytes, profile) -> BootstrapRequest:
    _require_profile(profile)
    value = _decode(raw)
    return _parse_v1_value(value, hashlib.sha256(raw).hexdigest(), profile)


@dataclass(frozen=True)
class BootstrapStep:
    step_index: int
    phase: str
    authorization_ref: str
    plan: Any
    receipt: Any
    source_sha256: str


@dataclass(frozen=True)
class BootstrapSequenceRequest:
    phase: str
    steps: tuple
    apply_plan_order: Any
    source_sha256: str


def _step_scope_keys(actions):
    """One stable identity per host resource a step touches, for cross-step checks."""
    from ._windows_t037_wfp import guid_key
    keys = []
    for action in actions:
        kind = action['resource_kind']
        if kind in {'wfp_provider', 'wfp_sublayer', 'wfp_filter'}:
            keys.append((kind, guid_key(action['resource_key']).casefold()))
        elif kind == 'windows_loopback_exemption':
            keys.append((kind, action['desired']['appcontainer_sid'].casefold()))
        elif kind == 'windows_service':
            keys.append((kind, action['desired']['service_sid'].casefold()))
        else:
            keys.append((kind, _canonical(action['desired'])))
    return keys


def _parse_sequence_value(value, source_sha256, profile):
    fields = {'schema', 'service_name', 'profile_source_sha256', 'host_profile_sha256',
              'project_id', 'phase', 'apply_plan_order', 'steps'}
    if not isinstance(value, dict) or set(value) != fields or value['schema'] != SEQUENCE_SCHEMA:
        _fail('SCM_BOOTSTRAP_SCHEMA_INVALID', 'bootstrap sequence fields must match the exact closed schema')
    _require_binding(value, profile)
    phase = value['phase']
    if phase not in {'APPLY', 'RESTORE'}:
        _fail('SCM_BOOTSTRAP_PHASE_INVALID', 'bootstrap sequence phase must be APPLY or RESTORE')
    steps = value['steps']
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_SEQUENCE_STEPS:
        _fail('SCM_BOOTSTRAP_STEPS_INVALID', 'bootstrap sequence steps are outside the supported bound')
    apply_plan_order = value['apply_plan_order']
    if phase == 'APPLY':
        if apply_plan_order is not None:
            _fail('SCM_BOOTSTRAP_APPLY_ORDER_INVALID', 'an APPLY sequence must not declare an apply plan order')
    elif (not isinstance(apply_plan_order, list) or len(apply_plan_order) != len(steps)
            or any(not isinstance(item, str) or _SHA_TEXT.fullmatch(item) is None for item in apply_plan_order)
            or len(set(apply_plan_order)) != len(apply_plan_order)):
        _fail('SCM_BOOTSTRAP_APPLY_ORDER_INVALID',
              'a RESTORE sequence must declare the exact bounded apply plan order it reverses')
    from ._windows_t037_broker import _authorization_ref
    parsed: list[BootstrapStep] = []
    scope_keys: set[tuple] = set()
    plan_shas: set[str] = set()
    authorization_refs: set[str] = set()
    for index, step in enumerate(steps):
        if not isinstance(step, dict) or set(step) != {
                'step_index', 'phase', 'authorization_ref', 'plan', 'receipt'}:
            _fail('SCM_BOOTSTRAP_STEPS_INVALID', 'each step must use the exact closed step envelope')
        if type(step['step_index']) is not int or step['step_index'] != index:
            _fail('SCM_BOOTSTRAP_STEPS_INVALID', 'step_index must match the exact zero-based dispatch order')
        if step['phase'] != phase:
            _fail('SCM_BOOTSTRAP_PHASE_MISMATCH', 'every step must use the exact sequence phase')
        if phase == 'APPLY' and step['receipt'] is not None:
            _fail('SCM_BOOTSTRAP_RECEIPT_INVALID', 'APPLY steps must not carry a receipt')
        authorization_ref = _authorization_ref(step['authorization_ref'])
        if authorization_ref in authorization_refs:
            _fail('SCM_BOOTSTRAP_AUTHORIZATION_DUPLICATE',
                  'each step requires its own separate approval reference')
        authorization_refs.add(authorization_ref)
        plan, actions = _validated_plan(step['plan'], profile)
        if plan.sha256 in plan_shas:
            _fail('SCM_BOOTSTRAP_PLAN_DUPLICATE', 'a bootstrap sequence may not repeat one plan envelope')
        plan_shas.add(plan.sha256)
        for key in _step_scope_keys(actions):
            if key in scope_keys:
                _fail('SCM_BOOTSTRAP_SCOPE_DUPLICATE',
                      'bootstrap steps overlap one host resource scope; ordering would be ambiguous')
            scope_keys.add(key)
        receipt = _validated_receipt(step['receipt'], plan, profile) if phase == 'RESTORE' else None
        parsed.append(BootstrapStep(index, phase, authorization_ref, plan, receipt,
                                    hashlib.sha256(_canonical(step).encode('utf-8')).hexdigest()))
    if phase == 'RESTORE' and [step.plan.sha256 for step in parsed] != list(reversed(apply_plan_order)):
        _fail('SCM_BOOTSTRAP_APPLY_ORDER_INVALID',
              'RESTORE steps must run in the exact reverse of the declared apply order')
    return BootstrapSequenceRequest(
        phase, tuple(parsed),
        tuple(apply_plan_order) if phase == 'RESTORE' else None,
        source_sha256)


def parse_sequence(raw: bytes, profile) -> BootstrapSequenceRequest:
    """Parse one closed ordered bootstrap sequence under the same bounds as V1.

    Every step keeps its own plan envelope, authorization reference and
    (for RESTORE) original receipt. Mixed phases, repeated plans, repeated
    approval references, overlapping resource scopes, an unbounded step list,
    a RESTORE order that is not the exact reverse of the declared apply order,
    and any unknown field are refused before anything is dispatched.
    """
    _require_profile(profile)
    value = _decode(raw)
    return _parse_sequence_value(value, hashlib.sha256(raw).hexdigest(), profile)


@dataclass(frozen=True)
class BootstrapPairRequest:
    apply_request: Any
    restore_request: Any
    source_sha256: str
    phase: str = 'APPLY_THEN_RESTORE'


def _parse_pair_value(value, source_sha256, profile):
    """Parse one closed APPLY+RESTORE pair of fully validated documents.

    Each half is parsed by exactly the verifier a standalone document of that
    shape would face, including its own digest over its canonical bytes. The
    pair envelope itself only fixes the ORDER and refuses mixed or missing
    halves; it mints no approval, translates no receipt, and grants no scope
    the halves would not each have alone.

    Both halves must be single V1 requests.  A sequence APPLY publishes only
    completed plan digests in its outcome, not the applied receipts, so the
    RESTORE binding below could not be proven for it; sequence halves are
    refused at parse time rather than dispatched unproven.
    """
    fields = {'schema', 'apply_document', 'restore_document'}
    if not isinstance(value, dict) or set(value) != fields or value['schema'] != PAIR_SCHEMA:
        _fail('SCM_BOOTSTRAP_SCHEMA_INVALID',
              'bootstrap pair fields must match the exact closed schema')
    apply_raw = _canonical(value['apply_document']).encode('utf-8')
    restore_raw = _canonical(value['restore_document']).encode('utf-8')
    apply_value = _decode(apply_raw)
    restore_value = _decode(restore_raw)
    for half, half_value in (("apply", apply_value), ("restore", restore_value)):
        if isinstance(half_value, dict) and half_value.get('schema') == SEQUENCE_SCHEMA:
            _fail('SCM_BOOTSTRAP_PAIR_HALF_INVALID',
                  'a sequence ' + half + ' half cannot be pair-bound: the ordered runner '
                  'publishes completed plan digests, not the applied receipts the RESTORE '
                  'half must be compared against, so pairing would run unproven')
    apply_request = _parse_v1_value(apply_value, hashlib.sha256(apply_raw).hexdigest(), profile)
    restore_request = _parse_v1_value(restore_value,
                                      hashlib.sha256(restore_raw).hexdigest(), profile)
    if apply_request.phase != 'APPLY':
        _fail('SCM_BOOTSTRAP_PHASE_INVALID', 'the pair apply half must be phase APPLY')
    if restore_request.phase != 'RESTORE':
        _fail('SCM_BOOTSTRAP_PHASE_INVALID', 'the pair restore half must be phase RESTORE')
    if restore_request.plan.sha256 != apply_request.plan.sha256:
        _fail('SCM_BOOTSTRAP_PAIR_HALF_INVALID',
              'the RESTORE half must name the exact same source plan envelope as the '
              'APPLY half: a restore of some other plan is not the reverse of this run')
    return BootstrapPairRequest(apply_request, restore_request, source_sha256)


def validate_bootstrap_document(path, profile):
    """Read and validate one private V1 or sequence document for this profile."""
    raw = read_private_bootstrap(path)
    _require_profile(profile)
    value = _decode(raw)
    source_sha256 = hashlib.sha256(raw).hexdigest()
    if isinstance(value, dict) and value.get('schema') == SEQUENCE_SCHEMA:
        return _parse_sequence_value(value, source_sha256, profile)
    if isinstance(value, dict) and value.get('schema') == PAIR_SCHEMA:
        return _parse_pair_value(value, source_sha256, profile)
    return _parse_v1_value(value, source_sha256, profile)


def submit_bootstrap(daemon, runtime, path):
    """Submit one pinned bootstrap document through this daemon's SCM route.

    A V1 document keeps its exact original single-request behavior. A V2
    sequence document is fully parsed and validated first, then handed to the
    daemon's ordered lane runner, which dispatches each step only after the
    previous step confirmed terminal success and stops without any further
    dispatch on refusal, failure or an unconfirmed step.
    """
    request = validate_bootstrap_document(path, daemon._windows_t037_profile)
    return submit_parsed_bootstrap(daemon, runtime, request)


def submit_parsed_bootstrap(daemon, runtime, request):
    """Dispatch one fully parsed request through this daemon's SCM route once.

    The caller owns digest binding: a post-admission route must re-read the
    pinned file and compare source_sha256 before calling this. Nothing here
    reads a file, retries or replays: every half re-enters the exact sealed
    single-request or ordered-sequence SCM issuer route, so it keeps its own
    plan scope, provider grant, one-use approval, original receipt and live
    ServiceMain runtime binding, and an SCM stop fails the next issue closed.
    """
    if isinstance(request, BootstrapPairRequest):
        return _submit_pair_bootstrap(daemon, runtime, request)
    if isinstance(request, BootstrapSequenceRequest):
        return daemon._submit_scm_host_control_sequence(runtime, request)
    if isinstance(request, BootstrapRequest):
        return daemon._submit_scm_host_control(
            runtime, phase=request.phase, plan=request.plan,
            authorization_ref=request.authorization_ref, receipt=request.receipt)
    _fail('SCM_BOOTSTRAP_REQUEST_REQUIRED',
          'only a fully parsed bootstrap request may enter this route')


def _pair_confirmed_apply(result) -> bool:
    from ._w26_os_resources import AppliedHostChangeReceipt
    if isinstance(result, AppliedHostChangeReceipt):
        return True
    return (isinstance(result, dict) and result.get("sequence_state") == "SUCCEEDED"
            and result.get("phase") == "APPLY")


def _pair_confirmed_restore(result) -> bool:
    return (isinstance(result, dict) and result.get("success") is True
            and result.get("execution_state") == "SUCCEEDED")


def _pair_receipt_matches_apply(receipt, apply_result) -> bool:
    """True only when the RESTORE receipt IS this run's accepted APPLY record.

    Every field is compared: plan digest, host id, platform, each captured row
    canonically, and the receipt digest.  The APPLY side of the comparison is
    the AppliedHostChangeReceipt the durable lane actually returned, not the
    precomputed document, so a precomputation that does not name exactly what
    the APPLY accepted cannot unlock a RESTORE effect.
    """
    from ._w26_os_resources import AppliedHostChangeReceipt
    if not isinstance(apply_result, AppliedHostChangeReceipt) or receipt is None:
        return False
    try:
        apply_rows = _canonical([dict(row) for row in apply_result.actions])
        receipt_rows = _canonical([dict(row) for row in receipt.actions])
    except BaseException:
        return False
    return (apply_result.plan_sha256 == receipt.plan_sha256
            and apply_result.host_id == receipt.host_id
            and apply_result.platform == receipt.platform
            and apply_result.receipt_sha256 == receipt.receipt_sha256
            and apply_rows == receipt_rows)


def _pair_unknown_cause(cause) -> bool:
    reason = getattr(cause, "code", None) or type(cause).__name__
    if reason in {"HOST_CHANGE_RECOVERY_REQUIRED", "HOST_BROKER_IPC_UNKNOWN",
                  "HOST_BROKER_EFFECT_UNKNOWN", "HOST_BROKER_RESPONSE_UNKNOWN"}:
        return True
    details = getattr(cause, "details", None)
    return (isinstance(details, dict)
            and (details.get("execution_state") == "UNKNOWN"
                 or details.get("host_change_state") == "RECOVERY_REQUIRED"))


def _submit_pair_bootstrap(daemon, runtime, pair):
    """Run one pinned APPLY half, then its RESTORE half, in one live lifetime.

    The RESTORE half dispatches only after the APPLY half reported confirmed
    terminal success -- the sequence runner's discipline applied between the
    two halves. A refusal, failure, unconfirmed or UNKNOWN APPLY stops the
    pair there: the RESTORE never runs as automatic compensation, nothing
    accepted is cancelled, and every half keeps its own durable admission and
    retained executor owner for operator reconciliation. One attempt each,
    never replayed.
    """
    from concurrent.futures import Future

    composite = Future()

    def run():
        completed = []
        try:
            handle = submit_parsed_bootstrap(daemon, runtime, pair.apply_request)
            apply_result = handle.result() if hasattr(handle, "result") else handle
        except BaseException as cause:
            details = {"stopped_at_half": "APPLY", "restore_dispatched": False,
                       "reason_code": getattr(cause, "code", None) or type(cause).__name__,
                       "replayed": False, "cancelled": False}
            if _pair_unknown_cause(cause):
                details.update(execution_state="UNKNOWN",
                               host_change_state="RECOVERY_REQUIRED")
            composite.set_exception(WindowsScmError(
                "SCM_BOOTSTRAP_PAIR_APPLY_STOPPED",
                "the pair's APPLY half did not report confirmed terminal success, so the "
                "RESTORE half is not dispatched, automatic compensation is forbidden, and "
                "any accepted APPLY keeps its durable admission and executor owner",
                safe_retry=False, stage="execution", details=details))
            return
        if not _pair_confirmed_apply(apply_result):
            composite.set_exception(WindowsScmError(
                "SCM_BOOTSTRAP_PAIR_APPLY_UNCONFIRMED",
                "the pair's APPLY half ended in an unconfirmed terminal state, so the "
                "RESTORE half is not dispatched and the APPLY result stands for operator "
                "reconciliation",
                safe_retry=False, stage="execution",
                details={"stopped_at_half": "APPLY", "restore_dispatched": False,
                         "reason_code": "SCM_BOOTSTRAP_PAIR_APPLY_UNCONFIRMED",
                         "replayed": False, "execution_state": "UNKNOWN",
                         "host_change_state": "RECOVERY_REQUIRED"}))
            return
        if not _pair_receipt_matches_apply(pair.restore_request.receipt, apply_result):
            # The precomputed RESTORE receipt must BE this run's accepted APPLY
            # record, field by field; shape validity alone is not proof.  The
            # restore lane would re-check the durable APPLY record before any
            # effect anyway, but the pair refuses here so an unbound RESTORE is
            # never even queued, and no re-read or retry of the APPLY follows.
            composite.set_exception(WindowsScmError(
                "SCM_BOOTSTRAP_PAIR_RECEIPT_UNBOUND",
                "the pair's RESTORE receipt is not the receipt this run's APPLY actually "
                "accepted, so the precomputed RESTORE is not proof and its half never "
                "dispatches; the accepted APPLY stands for operator reconciliation",
                safe_retry=False, stage="execution",
                details={"stopped_at_half": "binding", "restore_dispatched": False,
                         "effect_attempted": False, "replayed": False,
                         "apply_plan_sha256": apply_result.plan_sha256,
                         "restore_receipt_plan_sha256":
                             pair.restore_request.receipt.plan_sha256}))
            return
        completed.append({"half": "APPLY",
                          "source_sha256": pair.apply_request.source_sha256})
        try:
            handle = submit_parsed_bootstrap(daemon, runtime, pair.restore_request)
            restore_result = handle.result() if hasattr(handle, "result") else handle
        except BaseException as cause:
            details = {"stopped_at_half": "RESTORE", "restore_dispatched": True,
                       "reason_code": getattr(cause, "code", None) or type(cause).__name__,
                       "apply_completed": completed, "replayed": False, "cancelled": False}
            if _pair_unknown_cause(cause):
                details.update(execution_state="UNKNOWN",
                               host_change_state="RECOVERY_REQUIRED")
            composite.set_exception(WindowsScmError(
                "SCM_BOOTSTRAP_PAIR_RESTORE_STOPPED",
                "the pair's RESTORE half did not complete; the accepted APPLY is not "
                "automatically compensated and no replay is attempted",
                safe_retry=False, stage="execution", details=details))
            return
        if not _pair_confirmed_restore(restore_result):
            composite.set_exception(WindowsScmError(
                "SCM_BOOTSTRAP_PAIR_RESTORE_UNCONFIRMED",
                "the pair's RESTORE half returned without success=True and "
                "execution_state=SUCCEEDED, so the pair reports UNKNOWN and neither half "
                "is re-dispatched; both durable records stand for operator reconciliation",
                safe_retry=False, stage="execution",
                details={"stopped_at_half": "RESTORE", "restore_dispatched": True,
                         "reason_code": "SCM_BOOTSTRAP_PAIR_RESTORE_UNCONFIRMED",
                         "apply_completed": completed, "replayed": False,
                         "execution_state": "UNKNOWN",
                         "host_change_state": "RECOVERY_REQUIRED"}))
            return
        composite.set_result({
            "schema": SEQUENCE_OUTCOME_SCHEMA, "sequence_state": "SUCCEEDED",
            "phase": "APPLY_THEN_RESTORE", "source_sha256": pair.source_sha256,
            "completed_steps": completed + [
                {"half": "RESTORE", "source_sha256": pair.restore_request.source_sha256}]})

    def guarded_run():
        try:
            run()
        except BaseException as internal:
            try:
                composite.set_exception(WindowsScmError(
                    "SCM_BOOTSTRAP_PAIR_INTERNAL",
                    "bootstrap pair orchestration failed internally; accepted halves "
                    "remain owned by their original durable records",
                    safe_retry=False, stage="execution",
                    details={"cause_code": getattr(internal, "code", None)
                             or type(internal).__name__, "execution_state": "UNKNOWN",
                             "host_change_state": "RECOVERY_REQUIRED", "replayed": False}))
            except Exception:
                pass  # The composite was already resolved; never overwrite an owner.

    threading.Thread(target=guarded_run, name="windows-scm-bootstrap-pair",
                     daemon=True).start()
    return composite
