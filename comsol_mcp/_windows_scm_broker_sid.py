"""Closed SCM lifecycle for the companion sid_type=1 LocalSystem broker.

The primary ControlDaemon service keeps its pinned RESTRICTED (sid_type 3)
configuration; this leaf only ever changes the separate companion service.
Every phase first re-verifies the primary service against the exact trusted
profile and refuses the whole broker operation when the primary drifted.
Only the genuinely harmless stable status counters (controls/exit codes/
checkpoint/wait hint) may differ between separate observations.  state and
process id stay strictly bound: every broker SID configuration effect must
start and end against a provably stopped, process-less service, because
SCM applies the service SID type only at the next service start and a
running broker keeps its old token.  Every name, SID, image, argv, and
security-descriptor pin is verified fail closed.

Reachability note for the Bootstrap-installed companion: the original
elevated Bootstrap owner creates the companion service already UNRESTRICTED
and pins its service DACL so the primary service SID holds only
READ_CONTROL|SERVICE_QUERY_CONFIG|SERVICE_QUERY_STATUS (0x20005).  Under
that pinned identity/plan/ACL the daemon-side ChangeServiceConfig2 effect
below has no reachable real-effect path (the change lane opens the service
with SERVICE_CHANGE_CONFIG 0x20007), so the install APPLY and RESTORE
receipts belong to the Bootstrap owner that performed the SCM acts; this
leaf must never record an observation in place of such an owner-side
effect.

Token facts: while the broker service runs, its token's TokenUser is
S-1-5-18; once the service is UNRESTRICTED, Windows additionally lists the
pinned S-1-5-80 per-service SID among the token's group SIDs, because the
virtual account is a token group and not the token user. That group
membership is a target state which native readback must confirm; it is not
asserted offline here. The pinned S-1-5-80 broker SID anchors the SCM
service object and virtual account; daemon admission and the pipe DACL
(which authorizes the primary daemon service SID plus SYSTEM) remain the
message security boundary.
"""
from __future__ import annotations
import ctypes as C
import hashlib
import json
import ntpath
import os
import re
import secrets
from pathlib import Path

from . import _w26_os_resources as resources
from ._windows_sid import normalize_scm_account_name
from ._windows_service_sid import (canonical, digest, fail, check_subject,
                                   read_backup, retain_preflight)

DESIRED_SCHEMA = 'comsol-mcp.windows-broker-service-sid-desired/1'
PRIMARY_DESIRED_SCHEMA = 'comsol-mcp.windows-service-sid-config/1'
BACKUP_SCHEMA = 'comsol-mcp.windows-broker-service-sid-backup/1'
RESTORE_SCHEMA = 'comsol-mcp.windows-broker-service-sid-restore/1'
SEQUENCE_SCHEMA_APPLY = 'comsol-mcp.host-control-mutation-sequence/9'
SEQUENCE_SCHEMA_RESTORE = 'comsol-mcp.host-control-mutation-sequence/10'
RECEIPT_SCHEMA = 'comsol-mcp.applied-host-change-receipt/4'
MESSAGE_BINDING_SCHEMA = 'comsol-mcp.windows-scm-broker-message-binding/1'
LOCAL_SYSTEM_SID = 'S-1-5-18'
OWN_PROCESS = 0x10
# Only stable counters that are harmless for one pinned, stopped service
# instance drift here.  state and process_id are pinned for every broker
# SID mutation: folding them would admit a restarted service (a different
# token) into the APPLY/RESTORE identity and durable digests.
MUTABLE_STATUS_KEYS = ('controls', 'win32_exit', 'service_exit',
                       'checkpoint', 'wait_hint')
# Module-fixed broker SCM attributes: the profile pins identity and hashes;
# these remaining service attributes are pinned here and must stay equal
# across backup, apply, and restore observations.
ALLOWED_START_TYPES = (2, 3)
PINNED_ERROR_CONTROL = 1
_SHA_TEXT = re.compile(r'\A[0-9a-f]{64}\Z')
# The single-object file pin shared with the companion installer:
# canonical_security_descriptor_sha256(GetKernelObjectSecurity(handle, 7)).
SD_OWNER_GROUP_DACL = 0x7
MAX_SINGLE_SD_BYTES = 64 * 1024


def _status_shape(subject):
    status = subject.get('status')
    if (not isinstance(status, dict)
            or any(type(status.get(key)) is not int or status.get(key) < 0
                   for key in ('service_type', 'state', 'controls', 'win32_exit',
                               'service_exit', 'checkpoint', 'wait_hint',
                               'process_id', 'flags'))):
        fail('HOST_CHANGE_SCM_BROKER_SUBJECT_INVALID', 'broker service status is malformed')
    return status


def broker_identity(row):
    """Exact subject with only the runtime status counters folded out."""
    status = dict(_status_shape(row))
    for key in MUTABLE_STATUS_KEYS:
        status[key] = 0
    return {**row, 'status': status}


def check_broker_status(subject):
    status = _status_shape(subject)
    if subject.get('service_type') != OWN_PROCESS or status['service_type'] != OWN_PROCESS:
        fail('HOST_CHANGE_SCM_BROKER_SUBJECT_INVALID', 'broker must be an own-process service')
    if status['state'] == 4 and not status['process_id'] > 0:
        fail('HOST_CHANGE_SCM_BROKER_STATE_INVALID', 'running broker reports no process id')
    if status['state'] == 1 and status['process_id'] != 0:
        fail('HOST_CHANGE_SCM_BROKER_STATE_INVALID', 'stopped broker reports a process id')
    if status['state'] not in (1, 4):
        fail('HOST_CHANGE_SCM_BROKER_STATE_UNSTABLE', 'broker is mid start/stop transition')


def require_broker_stopped(subject):
    """Mutation lanes never touch a live or mid-transition broker.

    SERVICE_SID_INFO is applied by SCM at the next service start: while any
    process exists, the running broker token reflects the old SID settings.
    APPLY, RESTORE and the original backup capture therefore require a
    stopped service with no process id, and configure_broker re-proves the
    same state on both readbacks after the effect.
    """
    status = _status_shape(subject)
    if status['state'] != 1 or status['process_id'] != 0:
        fail('HOST_CHANGE_SCM_BROKER_STATE_INVALID',
             'broker SID configuration requires a stopped companion with no process id; '
             'SCM configuration is never equivalent to a running token')


def check_broker_subject(subject, profile, *, allowed_sid_types):
    policy = profile.windows_isolation
    broker = policy.broker if policy is not None else None
    if broker is None:
        fail('HOST_CHANGE_SCM_BROKER_UNBOUND', 'trusted profile carries no broker identity binding')
    if type(subject.get('sid_type')) is not int or subject['sid_type'] not in allowed_sid_types:
        fail('HOST_CHANGE_SCM_BROKER_SID_TYPE_INVALID', 'broker sid_type is outside the allowed set')
    if (subject.get('service_name') != broker.service_name
            or subject.get('service_start_name') != broker.service_start_name
            or normalize_scm_account_name(subject.get('service_start_name')) != r'NT AUTHORITY\SYSTEM'
            or subject.get('service_start_sid') != LOCAL_SYSTEM_SID
            or subject.get('service_sid') != broker.service_sid
            or subject.get('service_binary_image_path') != broker.binary_path
            or subject.get('service_binary_argv_sha256') != broker.command_line_sha256
            or subject.get('image_sha256') != broker.binary_sha256
            or subject.get('service_security_sha256') != broker.service_security_descriptor_sha256):
        fail('HOST_CHANGE_SCM_BROKER_SUBJECT_INVALID', 'current broker differs from the exact trusted identity')
    if (subject.get('start_type') not in ALLOWED_START_TYPES
            or subject.get('error_control') != PINNED_ERROR_CONTROL
            or subject.get('load_order_group') != '' or subject.get('dependencies') != []
            or not isinstance(subject.get('display_name'), str) or not subject.get('display_name')):
        fail('HOST_CHANGE_SCM_BROKER_SUBJECT_INVALID', 'broker SCM attributes differ from the module-pinned shape')
    check_broker_status(subject)
    if (not isinstance(subject.get('argv'), list)
            or any(type(arg) is not str for arg in subject['argv'])
            or not subject['argv'] or subject['argv'][0] != broker.binary_path
            or any(resources._is_secret_key(arg.lstrip('-/').split('=', 1)[0]) for arg in subject['argv'])):
        fail('HOST_CHANGE_SCM_BROKER_SUBJECT_INVALID', 'broker command line is malformed or credential-bearing')


def check_primary_subject(subject, profile, pid):
    # Reuse the primary leaf's full strict pinned-launcher check, then require
    # the RESTRICTED bit: this lifecycle never tolerates a lost primary SID
    # type and never mutates the primary service.
    check_subject(subject, profile, pid)
    if subject['sid_type'] != 3:
        fail('HOST_CHANGE_SCM_BROKER_PRIMARY_UNCONFIGURED',
             'broker lifecycle requires the exact primary service already RESTRICTED')


def is_leaf(actions):
    return any(isinstance(a, dict) and isinstance(a.get('desired'), dict)
               and a['desired'].get('schema') == DESIRED_SCHEMA for a in actions)


def validate_desired(desired, profile):
    fields = {'schema', 'service_name', 'service_start_name', 'service_logon_sid',
              'service_sid', 'service_sid_type'}
    policy = profile.windows_isolation
    broker = policy.broker if policy is not None else None
    if (set(desired) != fields or desired['schema'] != DESIRED_SCHEMA
            or profile.platform != 'windows' or broker is None):
        fail('HOST_CHANGE_SCM_BROKER_DESIRED_INVALID', 'closed broker service SID desired fields required')
    if broker.service_sid_type != 'UNRESTRICTED' or broker.service_start_name != 'LocalSystem':
        fail('HOST_CHANGE_SCM_BROKER_DESIRED_INVALID', 'broker binding is not an explicit unrestricted LocalSystem service')
    expected = {'service_name': broker.service_name, 'service_start_name': broker.service_start_name,
                'service_logon_sid': LOCAL_SYSTEM_SID, 'service_sid': broker.service_sid,
                'service_sid_type': 'UNRESTRICTED'}
    for field, value in expected.items():
        if type(desired[field]) is not str or desired[field] != value:
            fail('HOST_CHANGE_SCM_BROKER_PROFILE_MISMATCH', 'broker desired differs from the exact trusted binding')


def normalize(payload, profile):
    sources = payload['change_manifest']
    if not is_leaf(sources):
        fail('HOST_CHANGE_SCM_BROKER_LEAF_REQUIRED', 'broker plan requires the closed broker desired schema')
    if any(isinstance(a, dict) and isinstance(a.get('desired'), dict)
           and a['desired'].get('schema') == PRIMARY_DESIRED_SCHEMA for a in sources):
        fail('HOST_CHANGE_SCM_BROKER_MIXED_PLAN', 'a broker plan may not mix the primary service SID leaf')
    if len(sources) != 1:
        fail('HOST_CHANGE_SCM_BROKER_MIXED_PLAN', 'broker setup requires exactly one explicit UPDATE')
    source = sources[0]
    validate_desired(source['desired'], profile)
    if source['resource_kind'] != 'windows_service' or source['operation'] != 'UPDATE':
        fail('HOST_CHANGE_SCM_BROKER_MIXED_PLAN', 'broker setup requires windows_service UPDATE')
    return {**source, 'resource_key': source['ownership_guid'], 'plan_sha256': resources._sha256(payload)}


def _read_pinned_file(executor, path, *, _limit=2 * 1024 ** 3, with_bytes=False):
    """Read one pinned file through the original Windows handle/ACL chain.

    Alongside the provider whole-path-chain verification, the final pinned
    handle yields the single-object OWNER|GROUP|DACL descriptor digest used
    for the file pins.
    """
    from ._host_scoped_provider import _verify_windows_private_path
    from ._windows_service_sid import _read_original_backup

    def callback(api, handle, metadata):
        answer = _read_original_backup(api, handle, metadata, _limit=_limit,
                                       _hash_only=not with_bytes)
        answer['security_descriptor_sha256'] = _single_object_security_descriptor_sha256(api, handle)
        return answer

    return _verify_windows_private_path(Path(path), directory=False, expected_identity=None,
                                        _retained_callback=callback,
                                        _original_owner_callback=(lambda owner: retain_preflight(executor, owner))
                                        if executor is not None else None)


def _single_object_security_descriptor_sha256(api, handle):
    """Canonical single-file OWNER|GROUP|DACL digest read from the pinned handle.

    The companion installer pins each broker file with exactly this
    definition: canonical_security_descriptor_sha256 of the
    GetKernelObjectSecurity(handle, OWNER|GROUP|DACL) descriptor bytes. The
    provider whole-path-chain digest (metadata security_sha256) covers the
    ancestor chain plus the file under a different query and encoding, so
    only this single-object value may be compared against the file pins.
    """
    from ._windows_host_preflight_owner import scalar
    from ._windows_parameter_publish import DWORD
    from ._windows_t037_native import canonical_security_descriptor_sha256

    owner = api._readonly_preflight_owner
    owner.check_owner()
    advapi = C.WinDLL("advapi32", use_last_error=True)
    # Windows HANDLE is pointer-sized; without an explicit prototype ctypes
    # converts an integer handle to a 32-bit C int on Win64.
    advapi.GetKernelObjectSecurity.argtypes = [
        C.c_void_p, C.c_uint32, C.c_void_p, C.c_uint32, C.POINTER(C.c_uint32)]
    advapi.GetKernelObjectSecurity.restype = C.c_int32
    getter = owner.function("GetKernelObjectSecurity", advapi)
    buffer = C.create_string_buffer(MAX_SINGLE_SD_BYTES)
    needed = DWORD()
    owner.hold(handle, buffer, needed)
    result = getter(handle, SD_OWNER_GROUP_DACL, buffer, MAX_SINGLE_SD_BYTES, C.byref(needed))
    if scalar(result, "BOOL") == 0:
        raise owner._original_win_error(owner._original_get_last_error())
    size = needed.value
    if not 20 <= size <= MAX_SINGLE_SD_BYTES:
        fail('HOST_CHANGE_SCM_BROKER_FILE_SECURITY_INVALID',
             'broker file security descriptor is outside the supported bound')
    try:
        return canonical_security_descriptor_sha256(bytes(buffer.raw[:size]))
    except ValueError:
        fail('HOST_CHANGE_SCM_BROKER_FILE_SECURITY_INVALID',
             'broker file security descriptor is not a supported self-relative descriptor')


def verify_broker_files(executor):
    """Bind both pinned broker files through the original handle/ACL chain.

    The binary keeps its original-bytes hash pin plus the single-object
    descriptor pin. The config file has no raw-bytes pin by design: the
    cycle-free layout in _windows_t037_privileged_broker pins only the
    closed config CORE digest. So the exact config bytes are read through
    the same pinned Windows handle/ACL chain, parsed, and compared using
    the broker module's own config_core_sha256 rule; the one core-excluded
    field (profile_document_sha256) is then bound to the real trusted T037
    profile source digest. Binary bytes/ACL stay raw-hash checked.
    """
    from ._windows_t037_privileged_broker import MAX_FRAME_BYTES
    broker = executor.profile.windows_isolation.broker
    binary = _read_pinned_file(executor, broker.binary_path)
    config = _read_pinned_file(executor, broker.config_path,
                               _limit=MAX_FRAME_BYTES + 1, with_bytes=True)
    for actual, sha_field, sd_field, label in (
            (binary, 'binary_sha256', 'binary_security_descriptor_sha256', 'broker binary'),
            (config, None, 'config_security_descriptor_sha256', 'broker configuration')):
        security = actual.get('security')
        if not isinstance(security, dict) or not isinstance(security.get('security_sha256'), str):
            fail('HOST_CHANGE_SCM_BROKER_FILE_INVALID', label + ' pinned path chain verification is incomplete')
        if actual.get('security_descriptor_sha256') != getattr(broker, sd_field):
            fail('HOST_CHANGE_SCM_BROKER_FILE_SECURITY_CHANGED',
                 label + ' single-object descriptor differs from the pinned descriptor digest')
        if sha_field is not None and actual['sha256'] != getattr(broker, sha_field):
            fail('HOST_CHANGE_SCM_BROKER_FILE_INVALID', label + ' bytes differ from the pinned hash')
    _verify_broker_config_document(executor, config['raw'])


def _verify_broker_config_document(executor, raw):
    from ._windows_t037_privileged_broker import (
        CONFIG_SCHEMA, MAX_FRAME_BYTES, config_core_sha256, strict_json_loads,
        validate_local_absolute_path)
    broker = executor.profile.windows_isolation.broker
    if len(raw) > MAX_FRAME_BYTES:
        fail('HOST_CHANGE_SCM_BROKER_CONFIG_INVALID', 'broker config exceeds the bounded size')
    try:
        document = strict_json_loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        fail('HOST_CHANGE_SCM_BROKER_CONFIG_INVALID', 'broker config bytes are not bounded UTF-8 JSON')
    if (not isinstance(document, dict) or document.get('schema') != CONFIG_SCHEMA
            or not isinstance(document.get('profile_path'), str) or not document['profile_path']):
        fail('HOST_CHANGE_SCM_BROKER_CONFIG_INVALID',
             'broker config schema differs from the closed broker config schema')
    try:
        for field in ('profile_path', 'store_path', 'state_directory'):
            validate_local_absolute_path(document[field], 'config ' + field)
        for field in ('profile_document_sha256', 'store_security_descriptor_sha256',
                      'state_directory_security_descriptor_sha256'):
            if type(document[field]) is not str or not _SHA_TEXT.fullmatch(document[field]):
                raise ValueError('malformed descriptor or profile digest')
    except Exception:
        fail('HOST_CHANGE_SCM_BROKER_CONFIG_INVALID',
             'broker config paths or descriptor digests are invalid')
    try:
        core_sha256 = config_core_sha256(document)
    except Exception:
        fail('HOST_CHANGE_SCM_BROKER_CONFIG_INVALID', 'broker config fields are not the closed broker schema')
    if core_sha256 != broker.config_sha256:
        fail('HOST_CHANGE_SCM_BROKER_FILE_INVALID',
             'broker config core digest differs from the profile-pinned config digest')
    profile_digest = document['profile_document_sha256']
    if type(profile_digest) is not str or not _SHA_TEXT.fullmatch(profile_digest):
        fail('HOST_CHANGE_SCM_BROKER_CONFIG_INVALID', 'broker config profile digest is malformed')
    origin = getattr(executor, '_trusted_profile_load_origin', None)
    if origin is not None:
        # Native execution always carries the exact unforgeable trusted-load
        # receipt; bind both its source path and the core-excluded config
        # digest, and recheck the immutable wrapper before accepting it.
        from ._windows_host_change import _TrustedProfileLoadOrigin
        if (type(origin) is not _TrustedProfileLoadOrigin
                or origin.profile_wrapper.host_resource_profile is not executor.profile
                or not origin.matches(origin.profile_wrapper, origin.profile_path)
                or ntpath.normcase(ntpath.normpath(origin.profile_path))
                   != ntpath.normcase(ntpath.normpath(document['profile_path']))
                or origin.host_resource_sha256 != executor.profile.sha256
                or origin.source_sha256 != profile_digest):
            fail('HOST_CHANGE_SCM_BROKER_PROFILE_DIGEST_CHANGED',
                 'broker config profile digest differs from the trusted profile load owning this executor')
        return
    if not getattr(executor, 'software_only', False):
        fail('HOST_CHANGE_SCM_BROKER_PROFILE_SOURCE_UNKNOWN',
             'no real trusted profile load source is available to bind the broker config profile digest')
    _verify_broker_profile_document(executor, document['profile_path'], profile_digest)


def _verify_broker_profile_document(executor, profile_path, profile_digest):
    """SOFTWARE_ONLY binding: pinned-handle read of the exact profile bytes.

    The profile is never re-adopted from a bare path read: the same original
    Windows handle/ACL chain supplies the bytes whose digest must equal the
    config's profile_document_sha256, and the parsed closed T037 v2/v3/v4 profile
    must be exactly the host profile this executor runs.
    """
    from ._windows_t037 import MAX_PROFILE_BYTES, parse_closed_profile_wrapper_document
    from ._windows_t037_privileged_broker import strict_json_loads
    actual = _read_pinned_file(executor, profile_path, _limit=MAX_PROFILE_BYTES, with_bytes=True)
    if actual['sha256'] != profile_digest:
        fail('HOST_CHANGE_SCM_BROKER_PROFILE_DIGEST_CHANGED',
             'pinned profile document bytes differ from the broker config profile digest')
    try:
        parsed = strict_json_loads(actual['raw'].decode('utf-8'))
        wrapper = parse_closed_profile_wrapper_document(
            parsed, source_sha256=actual['sha256'],
            source_identity=actual['security']['identity'],
            security_semantics=actual['security']['security_semantics'])
    except Exception:
        fail('HOST_CHANGE_SCM_BROKER_PROFILE_INVALID',
             'pinned profile document is not a closed Windows T037 v2/v3/v4 profile')
    if wrapper.host_resource_profile.sha256 != executor.profile.sha256:
        fail('HOST_CHANGE_SCM_BROKER_PROFILE_HOST_MISMATCH',
             'pinned profile document is not the host profile this executor runs')


def check_backup(actual, profile, source, subject):
    doc = actual['document']
    expected = {'schema': BACKUP_SCHEMA, 'profile_sha256': profile.sha256, 'project_id': profile.project_id,
                'host_id': profile.host_id, 'root': profile.root.as_dict(), 'subject': subject}
    if type(doc) is not dict or set(doc) != set(expected) or canonical(doc) != canonical(expected):
        fail('HOST_CHANGE_BACKUP_MISMATCH', 'actual closed broker backup differs from the original profile baseline')
    if digest(subject) != source['proposed_baseline_sha256'] or canonical(source['proposed_baseline']) != canonical(subject):
        fail('HOST_CHANGE_BACKUP_MISMATCH', 'broker backup baseline differs from the live pre-effect observation')


def broker_backup_document(api, profile):
    """Author the exact original-state backup bytes for the companion service."""
    policy = profile.windows_isolation
    if profile.platform != 'windows' or policy is None or policy.broker is None:
        fail('HOST_CHANGE_SCM_BROKER_UNBOUND', 'broker backup requires the Windows broker binding')
    subject = api._service_sid_observe(policy.broker.service_name)
    check_broker_subject(subject, profile, allowed_sid_types=(0, 1))
    require_broker_stopped(subject)
    return canonical({'schema': BACKUP_SCHEMA, 'profile_sha256': profile.sha256, 'project_id': profile.project_id,
                      'host_id': profile.host_id, 'root': profile.root.as_dict(), 'subject': subject})


def _validate_journal_shape(baseline, *, restore):
    sequence = baseline.get('mutation_sequence', {})
    steps = sequence.get('steps', [])
    schema = SEQUENCE_SCHEMA_RESTORE if restore else SEQUENCE_SCHEMA_APPLY
    if (sequence.get('schema') != schema or len(steps) != 1
            or steps[0].get('resource_kind') != 'windows_service'
            or baseline.get('broker_service_sid_leaf_schema') != DESIRED_SCHEMA
            or not isinstance(baseline.get('primary_subject'), dict)
            or not isinstance(baseline.get('broker_subject'), dict)
            or not isinstance(baseline.get('original_backup'), dict)):
        fail('HOST_CONTROL_JOURNAL_CORRUPT', 'broker SID journal does not bind exact primary/broker/backup set')
    if restore:
        expected = steps[0].get('expected_resource_sha256')
        if type(expected) is not str or not _SHA_TEXT.fullmatch(expected):
            fail('HOST_CONTROL_JOURNAL_CORRUPT', 'broker restore journal lacks an exact expected-resource binding')
    if digest({'primary': baseline['primary_subject'], 'subject': baseline['broker_subject'],
               'backup': baseline['original_backup']}) != baseline.get('dependency_sha256'):
        fail('HOST_CONTROL_JOURNAL_CORRUPT', 'broker SID journal subject/backup digest mismatch')


def validate_journal_leaf(baseline, row):
    _validate_journal_shape(baseline, restore=False)


def validate_restore_journal_leaf(baseline, row):
    _validate_journal_shape(baseline, restore=True)


def _preflight(executor, plan):
    from ._windows_host_change import _current_windows_binding
    profile = executor.profile
    payload = resources.validate_host_change_plan(plan)
    if (payload['project_id'] != profile.project_id or payload['profile_sha256'] != profile.sha256
            or payload['host'] != {'platform': 'windows', 'host_id': profile.host_id}
            or payload['profile'] != profile.as_dict()):
        fail('HOST_CHANGE_SCM_BROKER_SCOPE_MISMATCH', 'broker plan does not bind the exact trusted profile/host')
    action = normalize(payload, profile)
    current = ({'host_id': profile.host_id,
                'host_fingerprint_sha256': profile.windows_isolation.host_fingerprint_sha256,
                'root_identity': profile.root.as_dict(),
                'service_token_sid': profile.windows_isolation.service_logon_sid,
                'evidence_classification': 'SOFTWARE_ONLY'} if executor.software_only
               else _current_windows_binding(profile))
    primary = executor.api._service_sid_observe(profile.windows_isolation.service_name)
    check_primary_subject(primary, profile, os.getpid())
    subject = executor.api._service_sid_observe(profile.windows_isolation.broker.service_name)
    check_broker_subject(subject, profile, allowed_sid_types=(0, 1))
    return action, current, primary, subject


def _baseline(action, current, primary, subject, actual, *, phase, plan_sha, expected=None):
    backup = {'path': action['proposed_backup_path'], 'raw_sha256': actual['raw_sha256'],
              'security': actual['security'], 'file_fingerprint': json.loads(canonical(actual['file_fingerprint'])),
              'document_sha256': digest(actual['document'])}
    dep = digest({'primary': primary, 'subject': subject, 'backup': backup})
    return {'broker_service_sid_leaf_schema': DESIRED_SCHEMA, 'primary_subject': primary,
            'broker_subject': subject, 'original_backup': backup, 'current_binding': current,
            'dependency_sha256': dep,
            'mutation_sequence': {'schema': SEQUENCE_SCHEMA_APPLY if phase == 'APPLY' else SEQUENCE_SCHEMA_RESTORE,
                                  'phase': phase, 'plan_sha256': plan_sha,
                                  'steps': [{'step_index': 0, 'action_id': action['action_id'],
                                             'resource_kind': 'windows_service', 'resource_key': action['resource_key'],
                                             'identity_sha256': action['desired_identity_sha256'],
                                             'dependency_sha256': dep, 'expected_resource_sha256': expected}]}}


def receipt_body(plan, profile, actions):
    return {'schema': RECEIPT_SCHEMA, 'plan_sha256': plan.sha256, 'host_id': profile.host_id,
            'platform': 'windows', 'actions': [dict(a) for a in actions]}


def verify_receipt(plan, profile, receipt):
    """Verify the closed one-row broker SID receipt against its exact source plan.

    Same contract as the primary service SID leaf: the SCM Bootstrap RESTORE
    parser accepts only the dedicated one-row receipt APPLY committed for this
    plan, with the non-null prior/created subject digests (the companion
    restore is bound to the captured original subject), the exact plan backup
    path, and the canonical receipt digest bound to this plan/host/profile.
    Shape consistency here is never authorization: restore() re-reads the
    pinned original backup, re-checks the live primary and broker subjects, and
    re-verifies the durable successful APPLY job before any effect.
    """
    from ._windows_host_change import _normalize_supported_actions
    payload, actions = _normalize_supported_actions(plan, profile)
    if len(actions) != 1 or not is_leaf(payload['change_manifest']):
        fail('HOST_CHANGE_SCM_BROKER_MIXED_PLAN', 'one exclusive broker SID leaf is required')
    action = actions[0]
    if (type(receipt) is not resources.AppliedHostChangeReceipt or receipt.plan_sha256 != plan.sha256
            or receipt.host_id != profile.host_id or receipt.platform != 'windows'
            or len(receipt.actions) != 1):
        fail('HOST_CHANGE_SCM_BROKER_RECEIPT_MISMATCH', 'exact original broker SID receipt required')
    item = receipt.actions[0]
    fields = {'action_id', 'resource_kind', 'resource_key', 'created_resource_sha256',
              'prior_resource_sha256', 'prior_backup_path'}
    if (not isinstance(item, dict) or set(item) != fields
            or item['action_id'] != action['action_id'] or item['resource_kind'] != 'windows_service'
            or item['resource_key'] != action['resource_key']
            or not all(type(item[key]) is str and _SHA_TEXT.fullmatch(item[key])
                       for key in ('created_resource_sha256', 'prior_resource_sha256'))
            or type(item['prior_backup_path']) is not str or not item['prior_backup_path']
            or item['prior_backup_path'] != action['proposed_backup_path']
            or digest(receipt_body(plan, profile, receipt.actions)) != receipt.receipt_sha256):
        fail('HOST_CHANGE_SCM_BROKER_RECEIPT_MISMATCH', 'receipt closed row/schema/source plan binding differs')
    return dict(action)


def _configure_broker(executor, subject, target):
    from ._windows_service_sid_native import hash_image, configure_broker
    before = executor.api._service_sid_observe(executor.profile.windows_isolation.broker.service_name)
    if before.get('image_sha256') != executor.profile.windows_isolation.broker.binary_sha256:
        fail('HOST_CHANGE_SCM_BROKER_IMAGE_CHANGED', 'pinned broker image changed before effect')
    after = configure_broker(executor.api, subject['service_name'],
                             {k: v for k, v in subject.items() if k != 'image_sha256'}, target)
    after = {**after, 'image_sha256': hash_image(executor.api, after['service_binary_image_path'])}
    if after['image_sha256'] != executor.profile.windows_isolation.broker.binary_sha256:
        fail('HOST_CHANGE_SCM_BROKER_IMAGE_CHANGED', 'pinned broker image changed after effect')
    return after


def apply(executor, plan, approval):
    action, current, primary, subject = _preflight(executor, plan)
    if subject['sid_type'] == 1:
        fail('HOST_CHANGE_SCM_BROKER_ALREADY_CONFIGURED', 'broker SID already unrestricted; no new applied receipt')
    require_broker_stopped(subject)
    verify_broker_files(executor)
    actual = read_backup(action['proposed_backup_path'], action['proposed_backup_sha256'], _executor=executor)
    check_backup(actual, executor.profile, action, subject)
    baseline = _baseline(action, current, primary, subject, actual, phase='APPLY', plan_sha=plan.sha256)
    admission = executor._admit(phase='APPLY', plan_sha256=plan.sha256, approval=approval, baseline=baseline, plan=plan)
    try:
        executor._start(admission)
        intent = {'step_index': 0, 'action_id': action['action_id'], 'resource_kind': 'windows_service',
                  'resource_key': action['resource_key'], 'desired_identity_sha256': action['desired_identity_sha256'],
                  'dependency_sha256': baseline['dependency_sha256']}
        executor.store.append_host_control_mutation_step_event(
            admission_id=admission.admission_id, event='APPLY_STEP_INTENT', payload=intent)
        after = _configure_broker(executor, subject, 1)
        # Readback: configure_broker already refused any non-stopped state on
        # both readbacks, and broker_identity folds only the stable
        # exit/checkpoint/wait-hint counters; state and process_id stay
        # bound.  SID type, ACL, image, name, argv and every other field
        # stay strictly bound.  The durable created digest is taken over the
        # canonical pre-effect subject plus the target SID type, so the
        # harmless counters cannot shift the receipt that the RESTORE lane
        # re-derives from the backup.
        check_broker_status(after)
        if broker_identity(after) != {**broker_identity(subject), 'sid_type': 1}:
            fail('HOST_CHANGE_SCM_BROKER_READBACK_UNKNOWN',
                 'configured broker differs outside the bounded runtime status counters')
        created_resource_sha256 = digest({**subject, 'sid_type': 1})
        executor.store.append_host_control_mutation_step_event(
            admission_id=admission.admission_id, event='APPLY_STEP_READBACK_VERIFIED',
            payload={**intent, 'created_resource_sha256': created_resource_sha256})
        rows = ({'action_id': action['action_id'], 'resource_kind': 'windows_service',
                 'resource_key': action['resource_key'],
                 'created_resource_sha256': created_resource_sha256,
                 'prior_resource_sha256': digest(subject), 'prior_backup_path': action['proposed_backup_path']},)
        body = receipt_body(plan, executor.profile, rows)
        receipt_sha = digest(body)
        receipt = resources.AppliedHostChangeReceipt(plan.sha256, executor.profile.host_id, 'windows', rows, receipt_sha)
        result = {'success': True, 'operation': 'host.change.apply', 'execution_state': 'SUCCEEDED',
                  'host_change_state': 'BROKER_CONFIGURED_BROKER_RESTART_REQUIRED', 'plan_sha256': plan.sha256,
                  'profile_sha256': executor.profile.sha256,
                  'applied_receipt': {**body, 'receipt_sha256': receipt_sha}, 'receipt_sha256': receipt_sha,
                  'primary_sid_type': 3, 'broker_sid_type': 1,
                  'effective_policy_state': 'UNVERIFIED', 't037_state': 'NOT_VERIFIED', 'safe_retry': False,
                  'evidence_classification': 'SOFTWARE_ONLY' if executor.software_only else 'WINDOWS_NATIVE_READBACK_ONLY'}
        accepted, state = executor._finish_apply(admission, result)
        if not accepted or state != 'SUCCEEDED':
            fail('HOST_CHANGE_RESULT_PERSISTENCE_UNKNOWN', 'broker config readback terminal receipt not durable')
        return receipt
    except BaseException as error:
        executor._finish_unknown_sequence(admission, phase='APPLY', action=action, step_index=0, cause=error)
        raise


def restore(executor, plan, receipt, *, approval=None, authorization_ref=None):
    action, current, primary, subject = _preflight(executor, plan)
    if (type(receipt) is not resources.AppliedHostChangeReceipt or receipt.plan_sha256 != plan.sha256
            or receipt.host_id != executor.profile.host_id or receipt.platform != 'windows'
            or len(receipt.actions) != 1):
        fail('HOST_CHANGE_SCM_BROKER_RECEIPT_MISMATCH', 'exact original broker SID receipt required')
    if subject['sid_type'] != 1:
        fail('HOST_CHANGE_SCM_BROKER_SUBJECT_CHANGED', 'broker service is not in the applied unrestricted state')
    require_broker_stopped(subject)
    backup = read_backup(action['proposed_backup_path'], action['proposed_backup_sha256'], _executor=executor)
    original = backup['document'].get('subject')
    if not isinstance(original, dict) or type(original.get('sid_type')) is not int or original['sid_type'] not in (0, 1):
        fail('HOST_CHANGE_BACKUP_MISMATCH', 'original broker baseline SID type absent')
    check_backup(backup, executor.profile, action, original)
    if broker_identity(subject) != {**broker_identity(original), 'sid_type': 1}:
        fail('HOST_CHANGE_SCM_BROKER_SUBJECT_CHANGED', 'foreign or changed broker service preserved for recovery')
    expected_row = {'action_id': action['action_id'], 'resource_kind': 'windows_service',
                    'resource_key': action['resource_key'],
                    'created_resource_sha256': digest({**original, 'sid_type': 1}),
                    'prior_resource_sha256': digest(original), 'prior_backup_path': action['proposed_backup_path']}
    if dict(receipt.actions[0]) != expected_row \
            or digest(receipt_body(plan, executor.profile, receipt.actions)) != receipt.receipt_sha256:
        fail('HOST_CHANGE_SCM_BROKER_RECEIPT_MISMATCH', 'receipt body/schema/original backup differs')
    with executor.store.lock:
        durable = executor.store.db.execute(
            "SELECT result,metadata FROM operations WHERE operation='host.change.apply' AND status='SUCCEEDED' "
            "AND json_extract(result,'$.receipt_sha256')=? LIMIT 2", (receipt.receipt_sha256,)).fetchall()
    if len(durable) != 1:
        fail('HOST_CHANGE_SCM_BROKER_RECEIPT_MISMATCH', 'original successful durable apply receipt is absent or ambiguous')
    applied = json.loads(durable[0]['result'])
    metadata = json.loads(durable[0]['metadata'])
    expected_document = {**receipt_body(plan, executor.profile, receipt.actions), 'receipt_sha256': receipt.receipt_sha256}
    binding = metadata.get('host_control', {})
    if (applied.get('applied_receipt') != expected_document or applied.get('profile_sha256') != executor.profile.sha256
            or applied.get('host_change_state') != 'BROKER_CONFIGURED_BROKER_RESTART_REQUIRED'
            or applied.get('primary_sid_type') != 3 or applied.get('broker_sid_type') != 1
            or binding.get('plan_sha256') != plan.sha256 or binding.get('profile_sha256') != executor.profile.sha256
            or binding.get('root_identity') != executor.profile.root.as_dict() or binding.get('phase') != 'APPLY'):
        fail('HOST_CHANGE_SCM_BROKER_RECEIPT_MISMATCH', 'original receipt does not match durable original profile/job/root')
    restore_body = {'schema': RESTORE_SCHEMA, 'source_plan_sha256': plan.sha256,
                    'source_receipt_sha256': receipt.receipt_sha256, 'profile_sha256': executor.profile.sha256,
                    'subject_sha256': digest(subject), 'backup_sha256': backup['raw_sha256'],
                    'original_subject_sha256': digest(original), 'resource_key': action['resource_key']}
    restore_sha = digest(restore_body)
    if authorization_ref is not None:
        approval = resources.HostChangeApproval(restore_sha, authorization_ref)
    baseline = _baseline(action, current, primary, subject, backup, phase='RESTORE',
                         plan_sha=restore_sha, expected=digest(subject))
    admission = executor._admit(phase='RESTORE', plan_sha256=restore_sha, approval=approval, baseline=baseline,
                                source_plan_sha256=plan.sha256, source_receipt_sha256=receipt.receipt_sha256, plan=plan)
    try:
        executor._start(admission)
        intent = {'step_index': 0, 'action_id': action['action_id'], 'resource_kind': 'windows_service',
                  'resource_key': action['resource_key'], 'expected_resource_sha256': digest(subject),
                  'dependency_sha256': baseline['dependency_sha256']}
        executor.store.append_host_control_mutation_step_event(
            admission_id=admission.admission_id, event='RESTORE_STEP_INTENT', payload=intent)
        after = _configure_broker(executor, subject, original['sid_type'])
        if broker_identity(after) != broker_identity(original) or after['sid_type'] != original['sid_type']:
            fail('HOST_CHANGE_SCM_BROKER_READBACK_UNKNOWN', 'restored broker identity differs from the original')
        executor.store.append_host_control_mutation_step_event(
            admission_id=admission.admission_id, event='RESTORE_STEP_READBACK_VERIFIED',
            payload={**intent, 'removed_resource_sha256': digest(subject)})
        result = {'success': True, 'operation': 'host.change.restore', 'execution_state': 'SUCCEEDED',
                  'host_change_state': 'BROKER_RESTORED_UNVERIFIED', 'plan_sha256': restore_sha,
                  'source_plan_sha256': plan.sha256, 'source_receipt_sha256': receipt.receipt_sha256,
                  'primary_sid_type': 3, 'broker_sid_type': original['sid_type'],
                  'effective_policy_state': 'UNVERIFIED', 't037_state': 'NOT_VERIFIED', 'safe_retry': False,
                  'evidence_classification': 'SOFTWARE_ONLY' if executor.software_only else 'WINDOWS_NATIVE_READBACK_ONLY'}
        accepted, state = executor.store.finish(admission.operation_id, status='SUCCEEDED', result=result)
        if not accepted or state != 'SUCCEEDED':
            fail('HOST_CHANGE_RESULT_PERSISTENCE_UNKNOWN', 'broker restore readback terminal result not durable')
        return result
    except BaseException as error:
        executor._finish_unknown_sequence(admission, phase='RESTORE', action=action, step_index=0, cause=error)
        raise


MESSAGE_BINDING_FIELDS = {'schema', 'admission_id', 'apply_receipt_sha256', 'plan_sha256',
                          'profile_sha256', 'phase', 'operation', 'request_sha256', 'nonce'}


def new_message_nonce():
    return secrets.token_hex(16)


def validate_message_binding(message, *, apply_receipt_sha256, plan_sha256, profile_sha256, phase):
    """Validate one broker message envelope against its sealed bootstrap session.

    Session constants come from the durable apply/restore admission, never from
    the message itself; the 128-bit nonce keeps replays of an identical request
    distinguishable. There is no profile/config hash cycle: the profile pins
    only the broker config CORE digest (every closed config field except
    profile_document_sha256), while the config file pins the profile document
    digest; neither digest covers bytes containing the other, and the message
    binding pins the profile digest.
    """
    if (type(message) is not dict or set(message) != MESSAGE_BINDING_FIELDS
            or message['schema'] != MESSAGE_BINDING_SCHEMA):
        fail('SCM_BROKER_BINDING_INVALID', 'broker message binding fields must match the closed schema')
    if phase not in ('APPLY', 'RESTORE') or message['phase'] != phase:
        fail('SCM_BROKER_BINDING_PHASE_MISMATCH', 'broker message phase differs from the sealed bootstrap phase')
    for field, expected in (('apply_receipt_sha256', apply_receipt_sha256), ('plan_sha256', plan_sha256),
                            ('profile_sha256', profile_sha256)):
        if type(message[field]) is not str or not _SHA_TEXT.fullmatch(message[field]) or message[field] != expected:
            fail('SCM_BROKER_BINDING_SESSION_MISMATCH', 'broker message does not bind the sealed apply session')
    if type(message['request_sha256']) is not str or not _SHA_TEXT.fullmatch(message['request_sha256']):
        fail('SCM_BROKER_BINDING_INVALID', 'broker request digest must be a lowercase SHA-256 digest')
    if type(message['nonce']) is not str or not re.fullmatch(r'[0-9a-f]{32}', message['nonce']):
        fail('SCM_BROKER_BINDING_INVALID', 'broker nonce must be 128 random bits in lowercase hex')
    if (type(message['admission_id']) is not str or not message['admission_id']
            or len(message['admission_id']) > 256 or any(ord(c) < 32 for c in message['admission_id'])):
        fail('SCM_BROKER_BINDING_INVALID', 'broker admission id is malformed')
    if type(message['operation']) is not str or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', message['operation']):
        fail('SCM_BROKER_BINDING_INVALID', 'broker operation name is malformed')


BOOTSTRAP_RECEIPT_LINKAGE_SCHEMA = 'comsol-mcp.windows-broker-bootstrap-receipt-linkage/1'
BOOTSTRAP_RECEIPT_REQUIRED_PROOFS = (
    'AUTHENTICATED_BOOTSTRAP_TO_DAEMON_EFFECT_CHANNEL_BOUND_TO_THE_INSTALL_SESSION',
    'PROFILE_PINNED_RECEIPT_VERIFICATION_KEY_WITH_SIGNING_AT_MINT_AND_VERIFICATION_AT_READ',
    'SCM_CARRIED_CREATION_PROVENANCE_BEYOND_THE_QUERY_ONLY_READBACK_GRANT')


def bootstrap_receipt_linkage_status():
    """Honest daemon-side linkage state for audit reports; never an authorization grant.

    The genuine companion install APPLY/RESTORE receipts are minted only by the
    original in-process Bootstrap owner (_windows_bootstrap_companion_receipts):
    same original owner, original retained handles, exact approved plan/profile
    pins, closed effect/readback and restore order, one-shot with no replay and
    UNKNOWN on ambiguity. This daemon leaf can only observe the installed
    companion through the pinned query-only grant, so it records the linkage as
    blocked instead of minting, adopting or re-deriving an owner-side effect.

    The signed-transfer and durable-ledger mechanism does not itself connect
    this host.change leaf to the original owner or authorize its effects.
    """
    return {'schema': BOOTSTRAP_RECEIPT_LINKAGE_SCHEMA,
            'bootstrap_companion_receipts': 'ORIGINAL_IN_PROCESS_OWNER_ONLY',
            'daemon_side_evidence': 'QUERY_ONLY_READBACK_NOT_EFFECT',
            'host_change_receipt_linkage': 'BLOCKED_RECEIPT_OWNER_UNPROVEN_ACROSS_PROCESSES',
            'required_proofs': list(BOOTSTRAP_RECEIPT_REQUIRED_PROOFS),
            'daemon_apply_lane': 'REFUSES_ALREADY_CONFIGURED_COMPANION',
            'minting_an_apply_receipt_from_readback': 'FORBIDDEN'}


def verify_bootstrap_companion_receipt(document):
    """Fail-closed gate for any daemon consumption of a Bootstrap companion receipt.

    A bare document, including one byte-identical to a genuine receipt, does
    not authenticate its original owner or authorize a host.change effect.
    The separate signed-transfer and durable-ledger mechanism is not wired to
    this leaf's effect lifecycle, so this gate refuses until that binding exists.
    """
    fail('HOST_CHANGE_SCM_BROKER_RECEIPT_OWNER_UNPROVEN',
         'Bootstrap companion receipts bind only their minting in-process installer owner; '
         'a bare document carries no cross-process authority and the daemon-side host.change '
         'effect lane is not yet bound to the original-owner lifecycle; required proof: '
         + '; '.join(BOOTSTRAP_RECEIPT_REQUIRED_PROOFS))


APPLY_RECEIPT_FIELDS = {'schema', 'receipt_scope', 'host_change_receipt_equivalent',
                        'receipt_sha256',
                        'intent_sha256', 'primary_plan_sha256', 'service_name', 'display_name',
                        'primary_service_name', 'service_sid', 'primary_service_sid',
                        'created_sid_type', 'created_image', 'created_resource_sha256',
                        'created_service_security_sha256', 'primary_image',
                        'primary_subject_sha256', 'file_pins', 'effect_journal',
                        'service_was_started_by_owner', 'native_start'}
RESTORE_RECEIPT_FIELDS = {'schema', 'receipt_scope', 'host_change_receipt_equivalent',
                          'receipt_sha256',
                          'source_apply_receipt_sha256', 'intent_sha256', 'primary_plan_sha256',
                          'service_name', 'service_sid', 'destroyed_image',
                          'destroyed_resource_sha256', 'destroyed_service_security_sha256',
                          'delete_route', 'name_absence', 'primary_image_after',
                          'primary_subject_after_sha256', 'effect_journal',
                          'service_was_started_by_owner', 'native_start'}


def _image_executable(binary):
    """Leading executable token of a recorded service ImagePath.

    SCM stores the companion ImagePath as the whole quoted command line the owner
    pinned, so the profile binary pin must compare against that leading executable,
    never the whole argv string.  A quoted path ends at its closing quote; an
    unquoted path ends at the first space.
    """
    text = str(binary)
    if text.startswith('"'):
        end = text.find('"', 1)
        if end < 0:
            return text
        return text[1:end]
    return text.split(' ', 1)[0]


def validate_companion_receipt_document(document, *, broker_service_name, broker_service_sid,
                                        broker_binary_path, broker_binary_sha256,
                                        broker_service_security_sha256, primary_service_name,
                                        primary_service_sid):
    """Daemon-side structural validation of one Bootstrap companion receipt document.

    This is tamper-evidence and exact-profile binding only -- it is deliberately
    not an authorization gate by itself and proves nothing about the sender: the
    only accepted caller is _windows_bootstrap_receipt_channel after that channel
    has (a) authenticated the OS peer PID/birth/image/token of the pinned
    Bootstrap actor and (b) verified the install-session Ed25519 signature over
    (receipt_sha256, intent_sha256, primary_plan_sha256) under the trusted
    verification key.  Callers holding only a document -- including one
    byte-identical to a genuine receipt body -- must keep using
    verify_bootstrap_companion_receipt(), which refuses.
    """
    from ._windows_bootstrap_companion_receipts import (
        APPLY_SCHEMA, EFFECT_STAGES_APPLY, EFFECT_STAGES_RESTORE, RECEIPT_SCOPE, RESTORE_SCHEMA)
    if type(document) is not dict:
        fail('SCM_BROKER_RECEIPT_DOCUMENT_INVALID', 'companion receipt document must be an object')
    is_apply = document.get('schema') == APPLY_SCHEMA
    is_restore = document.get('schema') == RESTORE_SCHEMA
    if not is_apply and not is_restore:
        fail('SCM_BROKER_RECEIPT_DOCUMENT_INVALID', 'companion receipt schema is outside the closed set')
    fields = APPLY_RECEIPT_FIELDS if is_apply else RESTORE_RECEIPT_FIELDS
    if set(document) != fields:
        fail('SCM_BROKER_RECEIPT_DOCUMENT_INVALID', 'companion receipt document fields are not closed')
    if (document['receipt_scope'] != RECEIPT_SCOPE
            or document['host_change_receipt_equivalent'] is not False
            or document['native_start'] != 'NOT_RUN'):
        fail('SCM_BROKER_RECEIPT_DOCUMENT_INVALID',
             'companion receipt scope/authority flags differ from the owner contract')
    for key in ('intent_sha256', 'primary_plan_sha256', 'created_resource_sha256' if is_apply
                else 'destroyed_resource_sha256', 'created_service_security_sha256' if is_apply
                else 'destroyed_service_security_sha256',
                'primary_subject_sha256' if is_apply else 'primary_subject_after_sha256'):
        if type(document.get(key)) is not str or not _SHA_TEXT.fullmatch(document[key]):
            fail('SCM_BROKER_RECEIPT_DOCUMENT_INVALID', key + ' must be a lowercase SHA-256 digest')
    if is_restore:
        if type(document['source_apply_receipt_sha256']) is not str or not _SHA_TEXT.fullmatch(
                document['source_apply_receipt_sha256']):
            fail('SCM_BROKER_RECEIPT_DOCUMENT_INVALID',
                 'RESTORE must bind one APPLY receipt digest')
        if (document['delete_route'] != 'ORIGINAL_CREATE_SERVICE_HANDLE'
                or document['name_absence'] != 'ERROR_SERVICE_DOES_NOT_EXIST_CONFIRMED_ABSENT'):
            fail('SCM_BROKER_RECEIPT_DOCUMENT_INVALID',
                 'RESTORE must name the original-handle delete route and confirmed absence')
    if type(document['service_was_started_by_owner']) is not bool:
        fail('SCM_BROKER_RECEIPT_DOCUMENT_INVALID',
             'service_was_started_by_owner must be a recorded boolean')
    if document['service_name'] != broker_service_name:
        fail('SCM_BROKER_RECEIPT_PROFILE_PIN_MISMATCH',
             'companion receipt service names differ from the pinned profile identity')
    if is_apply and document['primary_service_name'] != primary_service_name:
        fail('SCM_BROKER_RECEIPT_PROFILE_PIN_MISMATCH',
             'companion receipt primary service name differs from the pinned profile identity')
    if (document['service_sid'].casefold() != broker_service_sid.casefold()
            or (is_apply and document['primary_service_sid'].casefold()
                != primary_service_sid.casefold())):
        fail('SCM_BROKER_RECEIPT_PROFILE_PIN_MISMATCH',
             'companion receipt service SIDs differ from the pinned profile identity')
    if is_apply and document['created_sid_type'] != 1:
        fail('SCM_BROKER_RECEIPT_DOCUMENT_INVALID', 'the companion effect must record UNRESTRICTED (1)')
    security_pin = 'created_service_security_sha256' if is_apply else 'destroyed_service_security_sha256'
    if document[security_pin] != broker_service_security_sha256:
        fail('SCM_BROKER_RECEIPT_PROFILE_PIN_MISMATCH',
             'the companion service descriptor pin differs from the profile-pinned digest')
    image_key = 'created_image' if is_apply else 'destroyed_image'
    primary_key = 'primary_image' if is_apply else 'primary_image_after'
    for key, expected_sid_type in ((image_key, 1), (primary_key, 3)):
        image = document[key]
        if type(image) is not dict:
            fail('SCM_BROKER_RECEIPT_DOCUMENT_INVALID', key + ' must be the owner image projection')
        if (image.get('sid_type') != expected_sid_type or image.get('account') != 'LocalSystem'
                or image.get('service_type') != 16 or type(image.get('pid')) is not int
                or type(image.get('state')) is not int):
            fail('SCM_BROKER_RECEIPT_IMAGE_INVALID',
                 key + ' is not the pinned service image projection')
        if type(image.get('raw_sd')) is not str or not _SHA_TEXT.fullmatch(image['raw_sd']):
            fail('SCM_BROKER_RECEIPT_IMAGE_INVALID',
                 key + ' must carry the canonical descriptor digest, never raw bytes')
    if (document[image_key].get('pid') != 0 or document[image_key].get('state') != 1):
        fail('SCM_BROKER_RECEIPT_IMAGE_INVALID',
             'the companion effect image must be recorded against a stopped, process-less service')
    if ntpath.normcase(_image_executable(document[image_key].get('binary'))) != ntpath.normcase(
            broker_binary_path):
        fail('SCM_BROKER_RECEIPT_PROFILE_PIN_MISMATCH',
             'the recorded companion ImagePath executable differs from the profile-pinned binary')
    digest_key = 'created_resource_sha256' if is_apply else 'destroyed_resource_sha256'
    primary_digest_key = 'primary_subject_sha256' if is_apply else 'primary_subject_after_sha256'
    if digest(document[image_key]) != document[digest_key]:
        fail('SCM_BROKER_RECEIPT_TAMPERED', 'the service image does not recompute the recorded digest')
    if digest(document[primary_key]) != document[primary_digest_key]:
        fail('SCM_BROKER_RECEIPT_TAMPERED', 'the primary image does not recompute the recorded digest')
    if is_apply:
        pins = document['file_pins']
        if type(pins) is not list or not pins:
            fail('SCM_BROKER_RECEIPT_DOCUMENT_INVALID', 'file pins are required')
        binary_row = None
        for row in pins:
            if (type(row) is not dict or set(row) != {'path', 'identity', 'size', 'sha256',
                                                      'security_sha256'}
                    or type(row['path']) is not str or not row['path']
                    or type(row['size']) is not int or row['size'] < 0
                    or not all(type(row[name]) is str and _SHA_TEXT.fullmatch(row[name])
                               for name in ('sha256', 'security_sha256'))
                    or type(row['identity']) is not list):
                fail('SCM_BROKER_RECEIPT_DOCUMENT_INVALID', 'file pin rows are malformed')
            if ntpath.normcase(row['path']) == ntpath.normcase(broker_binary_path):
                binary_row = row
        if (binary_row is None or binary_row['sha256'] != broker_binary_sha256):
            fail('SCM_BROKER_RECEIPT_PROFILE_PIN_MISMATCH',
                 'the pinned companion binary bytes differ from the profile pin')
    stages = EFFECT_STAGES_APPLY if is_apply else EFFECT_STAGES_RESTORE
    journal = document['effect_journal']
    if (type(journal) is not list or len(journal) != len(stages)
            or any(type(row) is not dict or set(row) != {'stage', 'readback_sha256'}
                   or row['stage'] != stage or not _SHA_TEXT.fullmatch(str(row['readback_sha256']))
                   for row, stage in zip(journal, stages))):
        fail('SCM_BROKER_RECEIPT_JOURNAL_INVALID',
             'the closed effect/readback journal order or digests differ')
    body = {key: value for key, value in document.items() if key != 'receipt_sha256'}
    if digest(body) != document.get('receipt_sha256'):
        fail('SCM_BROKER_RECEIPT_TAMPERED', 'the document digest does not recompute')
    return {'schema': document['schema'], 'phase': 'APPLY' if is_apply else 'RESTORE',
            'receipt_sha256': document['receipt_sha256'],
            'intent_sha256': document['intent_sha256'],
            'primary_plan_sha256': document['primary_plan_sha256']}
