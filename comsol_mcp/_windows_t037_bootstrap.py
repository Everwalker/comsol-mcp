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
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import os
import re
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ._windows_t037_broker import WindowsScmError

SCHEMA = 'COMSOL_MCP_WINDOWS_SCM_BOOTSTRAP_V1'
SEQUENCE_SCHEMA = 'COMSOL_MCP_WINDOWS_SCM_BOOTSTRAP_SEQUENCE_V1'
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


def validate_bootstrap_document(path, profile):
    """Read and validate one private V1 or sequence document for this profile."""
    raw = read_private_bootstrap(path)
    _require_profile(profile)
    value = _decode(raw)
    source_sha256 = hashlib.sha256(raw).hexdigest()
    if isinstance(value, dict) and value.get('schema') == SEQUENCE_SCHEMA:
        return _parse_sequence_value(value, source_sha256, profile)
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
    if isinstance(request, BootstrapSequenceRequest):
        return daemon._submit_scm_host_control_sequence(runtime, request)
    return daemon._submit_scm_host_control(runtime, phase=request.phase, plan=request.plan,
                                           authorization_ref=request.authorization_ref, receipt=request.receipt)
