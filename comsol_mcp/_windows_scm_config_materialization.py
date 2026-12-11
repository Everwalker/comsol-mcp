"""Versioned original-Bootstrap four-config continuation, not runtime admission.

Pure template checking is intent only. Native substitutions are obtained solely
from this original Bootstrap's newly created nodes and stopped service. No wire
dict, callback, manifest or parsed profile can become an installation owner.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import ntpath
import re
import struct

from . import _windows_host_bootstrap as b
from . import _windows_scm_config_native as native
from . import _windows_bootstrap_service_quiescence as fence

SCHEMA = "comsol-mcp.windows-scm-config-recipe/3"
SCHEMA_V4 = "comsol-mcp.windows-scm-config-recipe/4"
STOP_GRANT_SCHEMA = "comsol-mcp.windows-original-managed-stop-grant/1"
QUALIFICATION_GRANT_SCHEMA = "comsol-mcp.windows-original-managed-qualification-grant/1"
LOOPBACK_GRANT_SCHEMA = "comsol-mcp.windows-original-managed-loopback-grant/1"
QUALIFICATION_ACTIONS = {"host.change.apply": "APPLY", "host.change.restore": "RESTORE"}
CONFIG_PATHS = ("profiles/trusted-profile.json", "profiles/host-provider.json",
                "profiles/memory-resource.json", "profiles/disk-resource.json")
SLOT = "$bootstrap"

# Optional pinned companion (host broker) materialization.  The closed broker
# config schema itself belongs to _windows_t037_privileged_broker (load_broker_
# config/config_core_sha256); these constants only name the resources the
# original installer owns: the fifth generated config under the closed
# profiles/ namespace, the claim-ledger directory, and the empty OperationStore
# provisioning file whose name must track ControlDaemon's OperationStore path.
BROKER_RECIPE_SCHEMA = "comsol-mcp.windows-broker-companion-recipe/1"
BROKER_CONFIG_PATH = "profiles/broker-config.json"
BROKER_STORE_RELATIVE = "service-state/operations.sqlite3"
# Runtime-writable class (SOFTWARE_ONLY model): the two original-owned objects above keep their
# installer-pinned identity/parent/security forever, but after the static handoff the store's
# bytes and exactly the broker journal's two ledger children may change/appear.  SQLite WAL
# sidecars have no entry anywhere: their presence after both services are proven stopped means
# the shutdown was not clean, so restore preserves them and refuses instead of blind-deleting.
BROKER_LEDGER_MASK = 0x1F01FF
BROKER_STORE_MASK = 0x1301BF
BROKER_LATE_BOUND = {"config_sha256": "broker_config_core_sha256",
                     "binary_security_descriptor_sha256": "broker_binary_descriptor_sha256",
                     "config_security_descriptor_sha256": "broker_config_descriptor_sha256",
                     "service_security_descriptor_sha256": "broker_service_descriptor_sha256"}

# Only the discarded intent projection below ever needs a service-SID-shaped principal before the
# real LookupAccountNameW result exists.  It is labelled and never reaches emitted bytes:
# compile() rebinds every one of these digests from the actual created service and nodes.
_PROJECTION_SERVICE_SID = "S-1-5-80-0-0-0-0-0"


def _slot(name):
    return {SLOT: name}


def _replace(value, bindings, trail=()):
    if type(value) is dict:
        if SLOT in value:
            b._fields(value, {SLOT})
            name = value[SLOT]
            if type(name) is not str or name not in bindings:
                b.fail("CONFIG_SLOT", "unknown/unresolved Bootstrap slot")
            return bindings[name]
        return {k: _replace(v, bindings, (*trail, k)) for k, v in value.items()}
    if type(value) is list:
        return [_replace(v, bindings, (*trail, i)) for i, v in enumerate(value)]
    if type(value) not in (str, int, bool, float, type(None)):
        b.fail("CONFIG_TEMPLATE", "JSON templates only; no caller function/object")
    return value


def _planned_sd(directory):
    """Exact initial/exclusive-create DACL, checked against SDK conversion.

    Private startup sources keep this SYSTEM-owned, protected SY/BA policy.
    Other code targets retain service RX after original SCM SID lookup; the
    separate state directory receives its explicit approved Modify template.
    """
    aces = []
    for subject in (b.SY, b.BA):
        sid = b._sid_bytes(subject)
        aces.append(struct.pack('<BBHI', 0, 3 if directory else 0, 8 + len(sid), 0x1F01FF) + sid)
    pack = struct.pack
    acl = pack('<BBHHH', 2, 0, 8 + sum(map(len, aces)), 2, 0) + b''.join(aces)
    owner, group = b._sid_bytes(b.SY), b._sid_bytes(b.BA)
    raw = pack('<BBHIIII', 1, 0, 0x9004, 20, 20 + len(owner), 0, 20 + len(owner) + len(group)) + owner + group + acl
    b.check_security(raw, directory=directory)
    return raw


SE_DACL_AUTO_INHERITED = 0x0400


def _same_security_policy(actual_raw, expected_raw, *, allow_auto_inherited=False,
                          receipt_actor_sid=None):
    """Fail-closed SD policy equality across Windows serialization layouts.

    Windows never re-serializes a security descriptor in the shape it was handed.
    ConvertStringSecurityDescriptorToSecurityDescriptorW emits an ACL-first
    self-relative image, the image NTFS keeps from SECURITY_ATTRIBUTES is
    owner-first, and a DACL assigned through SetSecurityInfo is read back with
    SE_DACL_AUTO_INHERITED added. Raw byte equality therefore cannot be the
    policy gate. Owner, group and the exact ordered ACE sequence must still
    match, and every remaining control bit (SE_DACL_PROTECTED,
    SE_SELF_RELATIVE, SE_DACL_PRESENT, ...) stays exactly as approved.
    """
    try:
        actual, expected = b.decode_sd(actual_raw), b.decode_sd(expected_raw)
    except b.BootstrapError:
        return False
    if actual['owner'] != expected['owner'] or actual['group'] != expected['group']:
        return False
    # SetSecurityInfo writes the protected DACL verbatim, so the approved ACE
    # order survives the readback; any reordering is treated as drift.
    # The receipt-only path also permits collapse of identical SYSTEM ACEs.
    if receipt_actor_sid is None:
        if actual['aces'] != expected['aces']:
            return False
    else:
        from . import _windows_bootstrap_receipt_store as receipt_store
        expected_rows = receipt_store._normalized_ace_rows(expected['aces'])
        if not receipt_store.aces_match_expected(actual['aces'], expected_rows,
                                                  actor_user_sid=receipt_actor_sid):
            return False
    if actual['control'] == expected['control']:
        return True
    return (allow_auto_inherited
            and actual['control'] == (expected['control'] | SE_DACL_AUTO_INHERITED))


def _state_policy(policy):
    b._fields(policy, {'service_sid','service_access_mask','client'})
    if (policy['service_sid'] != _slot('service_sid') or type(policy['service_access_mask']) is not int
            or not 0 < policy['service_access_mask'] <= 0x1301BF or policy['service_access_mask'] & ~0x1301BF):
        b.fail('CONFIG_STATE_POLICY', 'explicit original service SID and bounded data Modify required')
    client=policy['client']
    if client is not None:
        from ._windows_sid import is_canonical_sid
        b._fields(client,{'sid','directory_access_mask'})
        if (type(client['sid']) is not str or not is_canonical_sid(client['sid'])
                or not client['sid'].startswith('S-1-5-21-')
                or type(client['directory_access_mask']) is not int or client['directory_access_mask'] != 0x1200A0):
            b.fail('CONFIG_STATE_POLICY', 'one explicit actual User client with non-inheritable directory RX required')


def _state_sd(policy,sid):
    _state_policy(policy)
    if type(sid) is not str or not re.fullmatch(r'S-1-5-80-(\d+-){4}\d+',sid):
        b.fail('CONFIG_STATE_POLICY','original SCM-observed service SID required')
    rows=[(b.SY,0x1F01FF,3),(b.BA,0x1F01FF,3),(sid,policy['service_access_mask'],3)]
    if policy['client'] is not None:
        if policy['client']['sid'] in (b.SY,b.BA,sid):
            b.fail('CONFIG_STATE_POLICY','client is not a service/TCB principal')
        rows.append((policy['client']['sid'],policy['client']['directory_access_mask'],0))
    aces=[]
    for subject,mask,flags in rows:
        binary=b._sid_bytes(subject)
        aces.append(struct.pack('<BBHI',0,flags,8+len(binary),mask)+binary)
    acl=struct.pack('<BBHHH',2,0,8+sum(map(len,aces)),len(aces),0)+b''.join(aces)
    owner,group=b._sid_bytes(b.SY),b._sid_bytes(b.BA)
    return struct.pack('<BBHIIII',1,0,0x9004,20,20+len(owner),0,20+len(owner)+len(group))+owner+group+acl


def _pack_principal_sd(rows):
    aces = []
    for subject, mask, flags in rows:
        binary = b._sid_bytes(subject)
        aces.append(struct.pack('<BBHI', 0, flags, 8 + len(binary), mask) + binary)
    acl = struct.pack('<BBHHH', 2, 0, 8 + sum(map(len, aces)), len(aces), 0) + b''.join(aces)
    owner, group = b._sid_bytes(b.SY), b._sid_bytes(b.BA)
    return (struct.pack('<BBHIIII', 1, 0, 0x9004, 20, 20 + len(owner), 0,
                        20 + len(owner) + len(group)) + owner + group + acl)


def _broker_state_sid(value):
    if type(value) is not str or not re.fullmatch(r'S-1-5-80-(\d+-){4}\d+', value):
        b.fail('CONFIG_BROKER_STATE', 'derived per-service broker SID required')
    return value


def _broker_state_sd(broker_sid):
    """Broker claim-ledger directory: SYSTEM plus the broker service only.

    Administrators deliberately holds no ACE because the broker runtime's
    verify_ledger_acl refuses any other write-capable trustee, and the
    inheritable flags mirror the shared state directory so the claim table
    file the broker creates later inherits exactly this closed policy. The
    DACL alone does not establish effective access: whether the primary
    RESTRICTED (sid_type 3) service is actually denied on this object is
    Windows restricted-SID secondary-access semantics and stays UNVERIFIED
    until native observation.
    """
    return _pack_principal_sd(((b.SY, BROKER_LEDGER_MASK, 3),
                               (_broker_state_sid(broker_sid), BROKER_LEDGER_MASK, 3)))


def _broker_store_sd(service_sid):
    """Closed provisioning descriptor for the daemon OperationStore target.

    SQLite later owns the bytes but the DACL stays what the original installer
    set: SYSTEM plus the actual primary service SID with bounded data modify,
    and no Administrators or broker-service-SID ACE. A LocalSystem service,
    including the UNRESTRICTED broker, keeps SYSTEM as its TokenUser, so this
    DACL cannot make the broker effectively read-only by itself: the store
    authority rests on the broker's fixed read-only open path plus this
    descriptor pin, and the runtime ACL-semantics check there detects
    misconfiguration rather than proving broker write-denial.
    """
    if type(service_sid) is not str or not re.fullmatch(r'S-1-5-80-(\d+-){4}\d+', service_sid):
        b.fail('CONFIG_BROKER_STORE', 'actual original new service SID required')
    return _pack_principal_sd(((b.SY, 0x1F01FF, 0), (service_sid, BROKER_STORE_MASK, 0)))


def _planned_service_sd(service_sid):
    return _pack_principal_sd(((b.SY, 0xF01FF, 0), (b.BA, 0xF01FF, 0), (service_sid, 0x20005, 0)))


def _check_broker_sd(raw, rows, *, code, why):
    sd = b.decode_sd(raw)
    if (sd['owner'] != b.SY or sd['group'] != b.BA or not sd['control'] & 0x1000
            or len(sd['aces']) != len(rows) or set(sd['aces']) != set(rows)):
        b.fail(code, why)


def _check_broker_state_sd(raw, broker_sid):
    _check_broker_sd(raw, ((0, 3, BROKER_LEDGER_MASK, b.SY), (0, 3, BROKER_LEDGER_MASK, broker_sid)),
                     code='CONFIG_BROKER_STATE',
                     why='broker ledger directory DACL must be exactly SYSTEM plus the broker SID')


def _check_broker_store_sd(raw, service_sid):
    _check_broker_sd(raw, ((0, 0, 0x1F01FF, b.SY), (0, 0, BROKER_STORE_MASK, service_sid)),
                     code='CONFIG_BROKER_STORE',
                     why='broker store DACL must be exactly SYSTEM plus the primary service SID')


def _broker_identity_section(section, template_identity):
    """Closed optional recipe section plus the profile identity it belongs to."""
    if (section is None) != (template_identity is None):
        b.fail('CONFIG_BROKER',
               'the broker recipe section and the profile broker identity are both required or both absent')
    if section is None:
        return None
    b._fields(section, {'schema', 'state_directory_relative'})
    if section['schema'] != BROKER_RECIPE_SCHEMA:
        b.fail('CONFIG_BROKER', 'closed broker companion recipe section required')
    return section


def _broker_intent(section, identity, prefix, files, directories):
    """Resolver for the three installer-owned broker paths; None when absent."""
    if section is None:
        return None
    relative = b._relative(section['state_directory_relative'])
    if relative not in directories:
        b.fail('CONFIG_BROKER', 'broker state directory must be one approved newly owned directory')
    paths = {f.path for f in files}
    if BROKER_CONFIG_PATH in paths or BROKER_STORE_RELATIVE in paths or relative in paths:
        b.fail('CONFIG_BROKER', 'broker generated paths collide with the staged plan inventory')
    if ntpath.normcase(identity.get('config_path')) in (ntpath.normcase(identity.get('binary_path')),):
        b.fail('CONFIG_BROKER', 'broker binary and config paths must differ')
    return {'state_relative': relative,
            'state_path': ntpath.join(prefix, *relative.split('/')),
            'store_relative': BROKER_STORE_RELATIVE,
            'store_path': ntpath.join(prefix, 'service-state', 'operations.sqlite3'),
            'config_relative': BROKER_CONFIG_PATH,
            'config_path': ntpath.join(prefix, 'profiles', 'broker-config.json'),
            'profile_path': ntpath.join(prefix, *CONFIG_PATHS[0].split('/')),
            'identity_sid': _broker_state_sid(identity.get('service_sid'))}


def _broker_document(raw):
    """Pure closed-schema parse of broker config bytes (loader semantics, no IO).

    load_broker_config remains the normal on-file loader; this projection
    applies the identical closed-field, bounded-string and digest rules to the
    bytes the original installer itself froze.
    """
    from . import _windows_t037_privileged_broker as pb
    if type(raw) is not bytes or not 0 < len(raw) <= pb.MAX_FRAME_BYTES:
        b.fail('CONFIG_BROKER_DOCUMENT', 'broker config bytes are outside the bounded size')
    # Strict parse, exactly as the broker's own on-file loader parses these bytes:
    # json.loads silently keeps the last of two identical keys, so one text could
    # carry two documents and this lane would pin a different one than the broker
    # later reads.  Non-finite literals are refused for the same reason.
    try:
        document = pb.strict_json_loads(raw.decode('utf-8'))
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise b.BootstrapError('CONFIG_BROKER_DOCUMENT',
                               'broker config is not bounded strict closed JSON') from exc
    if (not isinstance(document, dict) or not pb.config_field_set_ok(document)
            or document['schema'] != pb.CONFIG_SCHEMA):
        b.fail('CONFIG_BROKER_DOCUMENT', 'broker config fields are not the closed schema')
    for field in ('profile_path', 'store_path', 'state_directory'):
        if not isinstance(document[field], str) or not 0 < len(document[field]) <= 32_000:
            b.fail('CONFIG_BROKER_DOCUMENT', f'{field} must be a bounded nonempty string')
    for field in ('profile_document_sha256', 'store_security_descriptor_sha256',
                  'state_directory_security_descriptor_sha256'):
        b._hex(document[field])
    if "receipt_channel" in document:
        # Same closed nested document the daemon later consumes; shape-only
        # here (the trust decision is the profile-pinned core digest).
        from . import _windows_bootstrap_receipt_authority as ra
        ra.validate_receipt_channel_document(document['receipt_channel'])
    return document


def _typed_stop_grant(recipe, document, project_id):
    """Closed recipe/4 authoring selector only; no projected scope is minted."""
    if recipe['schema'] != SCHEMA_V4:
        return None
    from . import _host_scoped_provider as p
    b._fields(document, {'schema', 'destinations', 'grants'})
    grants = document['grants']
    if type(grants) is not list or len(grants) > p.MAX_GRANTS:
        b.fail('CONFIG_STOP_GRANT', 'bounded approved grant rows required')
    selected = None
    for index, row in enumerate(grants):
        b._fields(row, {'project_id','action','authorization_ref_sha256','scope_sha256','expires_at_utc'})
        marker = row['scope_sha256']
        if type(marker) is not dict:
            continue  # Existing literal grants keep their existing rules.
        if marker.get('schema') in (QUALIFICATION_GRANT_SCHEMA, LOOPBACK_GRANT_SCHEMA):
            continue  # The respective typed-grant audit owns these markers.
        b._fields(marker, {'schema','platform','ownership_mode','source','runtime_id'})
        runtime = marker['runtime_id']
        b._fields(runtime, {'id','class'})
        if (selected is not None or marker['schema'] != STOP_GRANT_SCHEMA
                or marker['platform'] != 'windows' or marker['ownership_mode'] != 'originalManagedLifetime'
                or marker['source'] != 'FINAL_TRUSTED_PROFILE'
                or type(runtime['id']) is not str or not p._IDENTIFIER.fullmatch(runtime['id'])
                or runtime['class'] != 'comsol_mcp._session_context.SessionRuntimeConfig'
                or row['project_id'] != project_id or row['action'] != 'session.stop'):
            b.fail('CONFIG_STOP_GRANT', 'one exact original-managed Stop authoring row required')
        selected = index
    if selected is not None:
        row = grants[selected]
        identity = tuple(row[k] for k in ('project_id','action','authorization_ref_sha256'))
        if any(i != selected and tuple(other[k] for k in ('project_id','action','authorization_ref_sha256')) == identity
               for i, other in enumerate(grants)):
            b.fail('CONFIG_STOP_GRANT', 'typed row conflicts with another approved grant')
    permitted = ('templates', CONFIG_PATHS[1], 'grants', selected, 'scope_sha256')
    def audit(value, trail=()):
        if type(value) is dict:
            schema = value.get('schema')
            if type(schema) is str and schema in {QUALIFICATION_GRANT_SCHEMA, LOOPBACK_GRANT_SCHEMA}:
                pass  # Each separate audit owns its marker kind.
            elif ((type(schema) is str and schema.startswith('comsol-mcp.windows-original-managed-stop-grant'))
                    or value.get('source') == 'FINAL_TRUSTED_PROFILE') and trail != permitted:
                b.fail('CONFIG_STOP_GRANT', 'Stop marker outside its one approved scope position')
            for key, child in value.items(): audit(child, (*trail, key))
        elif type(value) is list:
            for i, child in enumerate(value): audit(child, (*trail, i))
    audit(recipe)
    return selected


def _typed_qualification_grants(recipe, document, project_id):
    """Closed recipe/4 qualification authoring selector; mints no scope digest.

    Returns the (apply, restore) grant-row indexes, either or both None. Only
    the exact five-field qualification marker is accepted, and only in its own
    approved provider-grant positions; the phase is never marker supplied, it
    is derived from each row's action. The marker's closed qualification
    intent carries exactly the five recipe-intent fields; the Bootstrap plan
    digest is never author supplied and is late-bound by compile() alone from
    the original plan bytes being applied, together with the actual B/R/H and
    the observed root. Like the Stop grant, a typed row must not share one
    (project, action, authorization reference) with another approved grant,
    and this audit coexists with the Stop audit.
    """
    if recipe['schema'] != SCHEMA_V4:
        return None, None
    from . import _host_scoped_provider as p
    from . import _windows_t037_qualification_recipe as recipes
    b._fields(document, {'schema', 'destinations', 'grants'})
    grants = document['grants']
    if type(grants) is not list or len(grants) > p.MAX_GRANTS:
        b.fail('CONFIG_QUALIFICATION_GRANT', 'bounded approved grant rows required')
    apply_row = restore_row = None
    for index, row in enumerate(grants):
        b._fields(row, {'project_id','action','authorization_ref_sha256','scope_sha256','expires_at_utc'})
        marker = row['scope_sha256']
        if type(marker) is not dict or marker.get('schema') != QUALIFICATION_GRANT_SCHEMA:
            continue  # Literal and Stop-marked rows keep their own existing rules.
        b._fields(marker, {'schema','platform','ownership_mode','source','qualification'})
        qualification = marker['qualification']
        b._fields(qualification, {'schema','runtime_id','comsol_version','vendor_roles','os_controls'})
        roles, controls = qualification['vendor_roles'], qualification['os_controls']
        if (marker['platform'] != 'windows' or marker['ownership_mode'] != 'originalManagedLifetime'
                or marker['source'] != 'FINAL_TRUSTED_PROFILE' or row['project_id'] != project_id
                or row['action'] not in QUALIFICATION_ACTIONS):
            b.fail('CONFIG_QUALIFICATION_GRANT', 'one exact original-managed qualification authoring row required')
        if (type(qualification['schema']) is not str or qualification['schema'] != recipes.SCHEMA
                or type(qualification['runtime_id']) is not str
                or not recipes._ID.fullmatch(qualification['runtime_id'])
                or type(qualification['comsol_version']) is not str
                or not recipes._VERSION.fullmatch(qualification['comsol_version'])
                or type(roles) is not list or not roles
                or roles != [role for role in recipes.ROLES if role in roles]
                or type(controls) is not list or controls != list(recipes.CONTROLS)):
            b.fail('CONFIG_QUALIFICATION_GRANT', 'qualification recipe intent differs from the closed contract')
        if row['action'] == 'host.change.apply':
            if apply_row is not None:
                b.fail('CONFIG_QUALIFICATION_GRANT', 'one exact Apply qualification authoring row required')
            apply_row = index
        else:
            if restore_row is not None:
                b.fail('CONFIG_QUALIFICATION_GRANT', 'one exact Restore qualification authoring row required')
            restore_row = index
    for index in (apply_row, restore_row):
        if index is None:
            continue
        row = grants[index]
        identity = tuple(row[k] for k in ('project_id','action','authorization_ref_sha256'))
        if any(i != index and tuple(other[k] for k in ('project_id','action','authorization_ref_sha256')) == identity
               for i, other in enumerate(grants)):
            b.fail('CONFIG_QUALIFICATION_GRANT', 'typed row conflicts with another approved grant')
    permitted = {('templates', CONFIG_PATHS[1], 'grants', index, 'scope_sha256')
                 for index in (apply_row, restore_row) if index is not None}
    def audit(value, trail=()):
        if type(value) is dict:
            if value.get('schema') == QUALIFICATION_GRANT_SCHEMA and trail not in permitted:
                b.fail('CONFIG_QUALIFICATION_GRANT', 'qualification marker outside its approved scope positions')
            for key, child in value.items(): audit(child, (*trail, key))
        elif type(value) is list:
            for i, child in enumerate(value): audit(child, (*trail, i))
    audit(recipe)
    return apply_row, restore_row


def _typed_loopback_grants(recipe, document, project_id):
    """Select only closed loopback markers and reject collisions or misplaced markers."""
    if recipe['schema'] != SCHEMA_V4:
        return None, None
    from . import _host_scoped_provider as p
    b._fields(document, {'schema', 'destinations', 'grants'})
    grants = document['grants']
    if type(grants) is not list or len(grants) > p.MAX_GRANTS:
        b.fail('CONFIG_LOOPBACK_GRANT', 'bounded approved grant rows required')
    selected = {'host.change.apply': None, 'host.change.restore': None}
    for index, row in enumerate(grants):
        b._fields(row, {'project_id', 'action', 'authorization_ref_sha256', 'scope_sha256', 'expires_at_utc'})
        marker = row['scope_sha256']
        if type(marker) is not dict or marker.get('schema') != LOOPBACK_GRANT_SCHEMA:
            continue
        b._fields(marker, {'schema', 'platform', 'ownership_mode', 'source'})
        if (marker['platform'] != 'windows' or marker['ownership_mode'] != 'originalManagedLifetime'
                or marker['source'] != 'FINAL_TRUSTED_PROFILE' or row['project_id'] != project_id
                or type(row['action']) is not str or row['action'] not in selected
                or selected[row['action']] is not None):
            b.fail('CONFIG_LOOPBACK_GRANT', 'one exact original-managed loopback row per phase required')
        selected[row['action']] = index
    for index in selected.values():
        if index is None:
            continue
        identity = tuple(grants[index][k] for k in ('project_id', 'action', 'authorization_ref_sha256'))
        if any(i != index and tuple(row[k] for k in ('project_id', 'action', 'authorization_ref_sha256')) == identity
               for i, row in enumerate(grants)):
            b.fail('CONFIG_LOOPBACK_GRANT', 'typed row conflicts with another approved grant')
    permitted = {('templates', CONFIG_PATHS[1], 'grants', index, 'scope_sha256')
                 for index in selected.values() if index is not None}
    def audit(value, trail=()):
        if type(value) is dict:
            if value.get('schema') == LOOPBACK_GRANT_SCHEMA and trail not in permitted:
                b.fail('CONFIG_LOOPBACK_GRANT', 'loopback marker outside its approved scope positions')
            for key, child in value.items():
                audit(child, (*trail, key))
        elif type(value) is list:
            for index, child in enumerate(value):
                audit(child, (*trail, index))
    audit(recipe)
    return selected['host.change.apply'], selected['host.change.restore']


def _provider_intent(document, *, typed_stop=None, typed_qualification=(None, None),
                     typed_loopback=(None, None)):
    """Filesystem-independent portion only; normal provider load remains required.

    Reuse production action/bound constants. Sink ownership/identity and grant
    expiry are rechecked by the unchanged real loader, never certified here.
    """
    from . import _host_scoped_provider as p
    typed = {index for index in (typed_stop, *typed_qualification, *typed_loopback) if index is not None}
    b._fields(document, {"schema", "destinations", "grants"})
    if document["schema"] != p.CONFIG_SCHEMA:
        b.fail("CONFIG_PROVIDER", "existing provider schema required")
    destinations, grants = document["destinations"], document["grants"]
    if (type(destinations) is not list or len(destinations) > p.MAX_DESTINATIONS
            or type(grants) is not list or len(grants) > p.MAX_GRANTS):
        b.fail("CONFIG_PROVIDER", "bounded approved destinations/grants required")
    seen = set()
    for row in destinations:
        b._fields(row, {"project_id", "destination_ref", "sink_root"})
        if (type(row["project_id"]) is not str or not 0 < len(row["project_id"]) <= 128
                or type(row["destination_ref"]) is not str or not p._IDENTIFIER.fullmatch(row["destination_ref"])):
            b.fail("CONFIG_PROVIDER", "malformed approved destination")
        b._absolute(row["sink_root"])
        key = row["project_id"], row["destination_ref"]
        if key in seen:
            b.fail("CONFIG_PROVIDER", "duplicate destination")
        seen.add(key)
    seen = set()
    for index, row in enumerate(grants):
        b._fields(row, {"project_id", "action", "authorization_ref_sha256", "scope_sha256", "expires_at_utc"})
        if (type(row["project_id"]) is not str or not 0 < len(row["project_id"]) <= 128
                or type(row["action"]) is not str or row["action"] not in p._GRANT_ACTIONS):
            b.fail("CONFIG_PROVIDER", "only published, operator-approved grant actions supported")
        b._hex(row["authorization_ref_sha256"])
        if index not in typed:
            b._hex(row["scope_sha256"])
        expiry = row["expires_at_utc"]
        try:
            parsed = datetime.strptime(expiry, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != expiry or (parsed - datetime.now(timezone.utc)).total_seconds() > 366 * 86400:
                raise ValueError()
        except (TypeError, ValueError) as exc:
            raise b.BootstrapError("CONFIG_PROVIDER", "canonical bounded approved expiry required") from exc
        # The marker is checked as intent, never replaced by a provisional hash.
        scope_key = b.canonical(row['scope_sha256']) if index in typed else row['scope_sha256']
        key = (row['project_id'], row['action'], row['authorization_ref_sha256'], scope_key)
        if key in seen:
            b.fail("CONFIG_PROVIDER", "duplicate grant")
        seen.add(key)


def _disk_intent(document, *, hostname, root, final):
    from . import _w26_os_resources as r
    from ._windows_disk_resources import _expected_root
    b._fields(document, {"schema", "host_id", "platform", "profiles"})
    if document["schema"] != r.DISK_CONFIG_SCHEMA or document["host_id"] != hostname or document["platform"] != "windows":
        b.fail("CONFIG_DISK", "hostname-bound Windows disk config required")
    rows = document["profiles"]
    # One approved project root; no arbitrary root/profile inventory expansion.
    if type(rows) is not list or len(rows) != 1:
        b.fail("CONFIG_DISK", "one exact newly owned project profile required")
    row = rows[0]
    b._fields(row, {"profile_id", "project_id", "root", "storage_id", "disk_budget", "allowed_operations", "trusted_estimates"})
    b._fields(row["root"], {"path", "volume_id", "file_id", "owner_id"})
    if row["root"] != root or row["storage_id"] != "windows-volume:" + root["volume_id"]:
        b.fail("CONFIG_DISK", "root/storage substitution differs from the original root")
    b._fields(row["disk_budget"], {"mode", "reserve_free_bytes", "max_task_reservation_bytes", "quota_profile_id"})
    if type(row["allowed_operations"]) is not list or type(row["trusted_estimates"]) is not list:
        b.fail("CONFIG_DISK", "explicit operations and estimates required")
    estimates = []
    for item in row["trusted_estimates"]:
        b._fields(item, {"operation_id", "estimate_bytes"})
        estimates.append(r.DiskOperationEstimate(**item))
    typed_root = r.PathIdentity(**root)
    if final:
        _expected_root(typed_root)
    profile = r.DiskResourceProfile(row["profile_id"], row["project_id"], "windows", hostname,
        typed_root, row["storage_id"], r.DiskBudgetPolicy(**row["disk_budget"]),
        tuple(row["allowed_operations"]), tuple(estimates))
    return profile


def _project_root(recipe, prefix, directories):
    """Approved new owned root or exact existing readonly-observed root intent."""
    spec = recipe['project_root']
    if type(spec) is not dict:
        b.fail('CONFIG_ROOT', 'closed explicit project-root recipe required')
    if spec.get('kind') == 'NEW_DIRECTORY':
        b._fields(spec, {'kind','relative'})
        project = b._relative(spec['relative'])
        if project not in directories or project.split('/')[0] in {'profiles','service-state','python312','jdk11','materials','offline'}:
            b.fail('CONFIG_ROOT', 'one disjoint newly owned project directory required')
        return dict(path=ntpath.join(prefix,*project.split('/')), volume_id='UNRESOLVED_ORIGINAL_VOLUME',
                    file_id='UNRESOLVED_ORIGINAL_FILE_ID', owner_id=b.SY)
    if spec.get('kind') == 'EXISTING_DIRECTORY':
        b._fields(spec, {'kind','identity'})
        root = spec['identity']
        b._fields(root, {'path','volume_id','file_id','owner_id'})
        b._absolute(root['path'])
        from ._w26_os_resources import PathIdentity
        from ._windows_disk_resources import _expected_root
        _expected_root(PathIdentity(**root))
        if b._within(root['path'],prefix) or b._within(prefix,root['path']):
            b.fail('CONFIG_ROOT', 'existing project root and new namespace must be disjoint')
        return dict(root)
    b.fail('CONFIG_ROOT', 'unsupported/unconfigured project-root mode')


def _validate_image_material(image, *, prefix, staged, protected, prepared_launch=None):
    """Bind an image to its approved staged, prepared, or external material."""
    target = protected.get(image.role + '_image')
    if (target is None or target.kind != 'file'
            or ntpath.normcase(target.path) != ntpath.normcase(image.path)
            or target.content_sha256 != image.image_sha256):
        b.fail('CONFIG_IMAGE', 'image must match its exact approved finite target and digest')
    item = staged.get(ntpath.normcase(image.path))
    if item is not None:
        if item.sha256 != image.image_sha256:
            b.fail('CONFIG_IMAGE', 'installed image digest differs from approved material')
        return
    if b._within(image.path, prefix):
        rows = () if prepared_launch is None else prepared_launch.vendor_files
        matches = [row for row in rows
                   if row.role == image.role + '_image'
                   and ntpath.normcase(ntpath.join(prefix, *row.target.split('/')))
                       == ntpath.normcase(image.path)]
        if len(matches) != 1 or matches[0].sha256 != image.image_sha256:
            b.fail('CONFIG_IMAGE', 'owned image must match an approved prepared vendor target and digest')
    elif prepared_launch is not None:
        # An external image can also be the pinned source of a prepared copy.
        # Bind the two approvals when they name the same actual source path.
        matches = [row for row in prepared_launch.vendor_files
                   if row.role == image.role + '_image'
                   and ntpath.normcase(ntpath.join(prepared_launch.vendor_source_root, *row.source.split('/')))
                       == ntpath.normcase(image.path)]
        if len(matches) > 1 or matches and matches[0].sha256 != image.image_sha256:
            b.fail('CONFIG_IMAGE', 'prepared vendor source digest differs from the approved external image')
    # External targets are bound above and re-read by observe_external() before use.


def _validate_documents(documents, *, recipe, prefix, name, files, argv, root, final,
                        trusted_payload=None, prepared_launch_expected=False, prepared_launch=None):
    from ._windows_t037 import parse_profile_v4_document
    from ._w26_memory_resources import parse_memory_profile_document
    from ._windows_t037_network import derive_session_network_intent
    trusted, provider, memory, disk = (documents[p] for p in CONFIG_PATHS)
    payload = b.canonical(trusted) if trusted_payload is None else trusted_payload
    if trusted_payload is not None:
        trusted = json.loads(payload)  # Parse the exact frozen bytes used for the raw source hash.
    profile = parse_profile_v4_document(trusted, source_sha256=b.digest(payload))
    if ((profile.prepared_launch_reference is not None) != prepared_launch_expected):
        b.fail("CONFIG_PREPARED_LAUNCH", "only initial Bootstrap plan V3 may bind the fixed prepared manifest")
    host = profile.host_resource_profile
    policy = host.windows_isolation
    if (host.platform != "windows" or host.host_id != recipe["host"]["hostname"]
            or policy.host_fingerprint_sha256 != recipe["host"]["machine_fingerprint_sha256"]
            or policy.service_name != name or policy.service_start_name != "LocalSystem"
            or policy.service_logon_sid != b.SY or host.service_account_id != b.SY
            or host.launcher_account_id != b.SY or host.root.as_dict() != root):
        b.fail("CONFIG_BINDING", "host domains/service/root must bind the exact Bootstrap intent")
    derive_session_network_intent(profile)  # no dynamic-port/default fallback
    by_path = {ntpath.normcase(ntpath.join(prefix, *f.path.split('/'))): f for f in files}
    protected = {r: t for t in profile.finite_targets.files for r in t.roles}
    for image in host.launch_images:
        _validate_image_material(image, prefix=prefix, staged=by_path, protected=protected,
                                 prepared_launch=prepared_launch)
        if image.role == "launcher" and (image.path != argv[0] or image.argv_sha256 != b.digest(b.canonical(list(argv)))):
            b.fail("CONFIG_ARGV", "launcher must bind the exact all-four SCM argv")
    if protected["config_rx"].path != ntpath.join(prefix, 'profiles') or protected["config_rx"].content_sha256 is not None:
        b.fail("CONFIG_CYCLE", "config_rx must be the owned directory with null content hash")
    if recipe['project_root']['kind'] == 'NEW_DIRECTORY':
        if protected['project_root'].roles != ('project_root',) or any(
                ntpath.normcase(grant.path) == ntpath.normcase(root['path']) and 'WRITE' in grant.rights
                for grant in (*host.file_grants, *policy.acl_grants)):
            b.fail('CONFIG_ROOT_ROLE', 'readonly root holder requires distinct approved mutable leaves')
    for target in profile.finite_targets.files:
        if b._within(target.path, prefix):
            expected = recipe["labels"]["directory" if target.kind == "directory" else "file"]
            if target.mandatory_label != tuple(expected[k] for k in ("rid", "mask", "flags")):
                b.fail("CONFIG_LABEL", "finite target LABEL differs from approved node LABEL")
    _provider_intent(provider, typed_stop=_typed_stop_grant(recipe, provider, host.project_id),
                     typed_qualification=_typed_qualification_grants(recipe, provider, host.project_id),
                     typed_loopback=_typed_loopback_grants(recipe, provider, host.project_id))
    parsed_memory = parse_memory_profile_document(memory, actual_host_id=recipe["host"]["machine_fingerprint_sha256"],
        actual_platform="windows", source_sha256=b.digest(b.canonical(memory)))
    parsed_disk = _disk_intent(disk, hostname=recipe["host"]["hostname"], root=root, final=final)
    if (parsed_disk.project_id != host.project_id or parsed_disk.disk_budget != host.disk_budget
            or set(parsed_disk.allowed_operations) != set(host.allowed_operations)
            or not set(parsed_memory.allowed_operations) <= set(host.allowed_operations)):
        b.fail("CONFIG_BUDGET", "approved project/operations/disk budgets must agree")
    return profile


def validate_recipe(recipe, *, prefix, service_name, files, argv, prepared_launch_required=False):
    """Intent checks only. No native acquisition, source flag, grant or authority.

    Check service-SID-independent schema relations using the *approved existing
    AppContainer SID* as a discarded projection. This is not a service SID
    observation or output. Final compilation reruns every production validator
    with the original LookupAccountName result; no provisional bytes are emitted.
    Root IDs are symbolic strings in this discarded projection, never fake IDs.
    """
    try:
        b._fields(recipe, {"schema", "host", "project_root", "owned_directories", "labels", "templates",
                           "state_policy"}
                   | ({"broker"} if 'broker' in recipe else set())
                   | ({"receipts"} if 'receipts' in recipe else set()))
        if recipe["schema"] not in (SCHEMA, SCHEMA_V4):
            b.fail("CONFIG_RECIPE", "versioned finite recipe required")
        if prepared_launch_required and recipe["schema"] != SCHEMA_V4:
            b.fail("CONFIG_PREPARED_LAUNCH", "Bootstrap plan V3 requires the existing four-config recipe version 4")
        b._fields(recipe["host"], {"hostname", "machine_fingerprint_sha256"})
        hostname = recipe["host"]["hostname"]
        if type(hostname) is not str or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", hostname):
            b.fail("CONFIG_HOST", "explicit actual hostname required")
        b._hex(recipe["host"]["machine_fingerprint_sha256"])
        _state_policy(recipe['state_policy'])
        directories = recipe["owned_directories"]
        if type(directories) is not list or not 0 <= len(directories) <= 64:
            b.fail("CONFIG_DIRECTORIES", "bounded explicit new directories required")
        all_dirs = {"", "profiles", "service-state"}
        for item in files:
            parts = item.path.split('/')[:-1]
            all_dirs.update('/'.join(parts[:n]) for n in range(1, len(parts)+1))
        seen = set()
        for p in directories:
            b._relative(p)
            if len(ntpath.join(prefix, *p.split('/'))) > 240:
                b.fail('CONFIG_DIRECTORIES', 'owned directory exceeds the bounded native path')
            if p.casefold() in seen or p.casefold() in {d.casefold() for d in all_dirs} or any(
                    p.casefold() == f.path.casefold() or p.casefold().startswith(f.path.casefold() + '/') for f in files):
                b.fail("CONFIG_DIRECTORIES", "duplicate/file-colliding owned directory")
            seen.add(p.casefold())
        all_dirs.update(directories)
        for p in directories:
            if '/' in p and p.rsplit('/', 1)[0] not in all_dirs:
                b.fail("CONFIG_DIRECTORIES", "every new directory parent must be approved")
        root = _project_root(recipe,prefix,directories)
        b._fields(recipe["labels"], {"directory", "file"})
        for policy in recipe["labels"].values():
            native.label_bytes(policy)
        templates = recipe["templates"]
        b._fields(templates, CONFIG_PATHS)
        # Only these slots and recipe/4's closed Stop and qualification markers
        # are sanctioned; no general templating, callback or incoming resolved
        # source facts.
        host = templates[CONFIG_PATHS[0]]["host_resource_profile"]
        policy = host["windows_isolation"]
        broker_section = _broker_identity_section(recipe.get('broker'), policy.get('broker'))
        broker = _broker_intent(broker_section, policy.get('broker'), prefix, files, directories)
        identity = None if broker is None else policy['broker']
        if 'receipts' in recipe:
            # The optional Bootstrap-owned receipt store/witness namespace is a
            # finite, closed, pre-declared companion to the broker plan: the
            # names, paths and channel pipe must be approved at intent time, and
            # the broker config unit must already accept the nested
            # receipt_channel CORE field before a receipt plan parses at all.
            from . import _windows_bootstrap_receipt_provision as rp
            rp.resolve_receipt_intent(recipe['receipts'], prefix=prefix, files=files,
                                      directories=directories, broker_section=recipe.get('broker'),
                                      broker_identity=identity)
        required = ((policy, "service_sid", "service_sid"), (host, "root", "project_root"),
                    (templates[CONFIG_PATHS[3]]["profiles"][0], "root", "project_root"),
                    (templates[CONFIG_PATHS[3]]["profiles"][0], "storage_id", "storage_id"))
        allowed = set()
        for container, key, name in required:
            if container[key] != _slot(name):
                b.fail("CONFIG_SLOT", "original service/root slots are mandatory")
            allowed.add(id(container[key]))
        if broker is not None:
            from ._w26_os_resources import WindowsHostBrokerIdentity, WINDOWS_HOST_BROKER_SCHEMA
            from ._windows_t037_privileged_broker import BROKER_MODULE_ARGUMENT
            if (set(identity) != set(WindowsHostBrokerIdentity.__dataclass_fields__) | {'schema'}
                    or identity['schema'] != WINDOWS_HOST_BROKER_SCHEMA):
                b.fail("CONFIG_BROKER", "closed broker identity fields/schema required")
            for field, slot_name in BROKER_LATE_BOUND.items():
                if identity[field] != _slot(slot_name):
                    b.fail("CONFIG_SLOT", "broker security and core pins must be late-bound by compile")
                allowed.add(id(identity[field]))
            python_rows = [f for f in files if f.role == 'python']
            if len(python_rows) != 1:
                b.fail("CONFIG_BROKER", "broker binary requires exactly one installed Python entrypoint")
            binary_path = ntpath.join(prefix, *python_rows[0].path.split('/'))
            # The admission gate declaration is materialized, never authored:
            # the flag is pinned in the primary plan argv, the broker launch
            # command below carries the SAME flag, and the consumer source must
            # be one exact approved inventory object.  Any missing piece refuses
            # the whole plan at parse time, before any backend effect.
            if b.ADMISSION_BARRIER_FLAG not in argv:
                b.fail("CONFIG_BROKER", "a broker-enabled plan pins the admission barrier flag in the "
                       "primary Bootstrap argv, because the fence admits the births of both services")
            source_rows = [f for f in files if f.path == b.BARRIER_SOURCE_RELATIVE]
            if (len(source_rows) != 1 or not source_rows[0].size
                    or source_rows[0].role not in {"python", "runtime"}):
                b.fail("CONFIG_BROKER", "the barrier consumer requires exactly one nonempty approved "
                       "inventory object at " + b.BARRIER_SOURCE_RELATIVE)
            if (not re.fullmatch(fence.BARRIER_FLAG_PATTERN, b.ADMISSION_BARRIER_FLAG)
                    or not fence.valid_barrier_source(b.BARRIER_SOURCE_RELATIVE)):
                b.fail("CONFIG_BROKER", "the pinned barrier flag or consumer path no longer matches "
                       "the fence owner's closed declaration shape")
            broker_command = b.subprocess.list2cmdline(
                [binary_path, '-B', '-I', '-m', BROKER_MODULE_ARGUMENT, broker['config_path'],
                 b.ADMISSION_BARRIER_FLAG])
            if (identity['binary_path'] != binary_path
                    or identity['config_path'] != broker['config_path']
                    or identity['binary_sha256'] != python_rows[0].sha256
                    or identity['command_line_sha256'] != b.digest(broker_command.encode('utf-8'))):
                b.fail("CONFIG_BROKER",
                       "broker identity literals differ from the installed Python entrypoint and pinned config path")
        for row in templates[CONFIG_PATHS[0]]["finite_targets"]["files"]:
            b._absolute(row["path"])
            if b._within(row["path"], prefix):
                relative = row["path"][len(prefix)+1:].replace('\\', '/') if row["path"] != prefix else ''
                if row["kind"] == "directory" and relative not in all_dirs or row["kind"] == "file" and relative not in {f.path for f in files}:
                    b.fail("CONFIG_TARGET", "owned finite targets must name approved material/directories")
                if relative == 'profiles':
                    if row['kind'] != 'directory' or row['roles'] != ['config_rx']:
                        b.fail('CONFIG_TARGET', 'private source directory cannot be a mutable/code target')
                    key = 'private_directory_descriptor_hex'
                elif recipe['project_root']['kind'] == 'NEW_DIRECTORY' and relative == recipe['project_root']['relative']:
                    if row['kind'] != 'directory' or row['roles'] != ['project_root']:
                        b.fail('CONFIG_ROOT_ROLE', 'exact new root holder cannot be a mutable/code target')
                    key = 'root_holder_descriptor_hex'
                else:
                    key = 'directory_descriptor_hex' if row["kind"] == "directory" else 'file_descriptor_hex'
                if row["descriptor_hex"] != _slot(key):
                    b.fail("CONFIG_SLOT", "owned finite DACL must come from the original fixed SDK policy")
                allowed.add(id(row["descriptor_hex"]))
        def audit(value):
            if type(value) is dict:
                if SLOT in value and (id(value) not in allowed or set(value) != {SLOT}):
                    b.fail("CONFIG_SLOT", "slot outside a sanctioned literal position")
                for child in value.values(): audit(child)
            elif type(value) is list:
                for child in value: audit(child)
        audit(templates)
        bindings = dict(service_sid=policy["appcontainer_sid"], project_root=root,
            storage_id="windows-volume:"+root["volume_id"], directory_descriptor_hex=_planned_sd(True).hex(),
            file_descriptor_hex=_planned_sd(False).hex(), private_directory_descriptor_hex=_planned_sd(True).hex(),
            root_holder_descriptor_hex=_planned_sd(True).hex())
        if broker is not None:
            # The discarded projection carries the same late-bound slots the
            # compile pass will bind for real, so the normal profile parser
            # sees a closed identity here without any provisional output.
            from ._windows_t037_privileged_broker import (CONFIG_SCHEMA as BROKER_CONFIG_SCHEMA,
                                                          config_core_sha256)
            from ._windows_t037_native import canonical_security_descriptor_sha256
            projected_core = {'schema': BROKER_CONFIG_SCHEMA, 'profile_path': broker['profile_path'],
                              'store_path': broker['store_path'],
                              'store_security_descriptor_sha256': canonical_security_descriptor_sha256(
                                  _broker_store_sd(_PROJECTION_SERVICE_SID)),
                              'state_directory': broker['state_path'],
                              'state_directory_security_descriptor_sha256': canonical_security_descriptor_sha256(
                                  _broker_state_sd(identity['service_sid']))}
            bindings.update({
                'broker_config_core_sha256': config_core_sha256(
                    {**projected_core, 'profile_document_sha256': '0' * 64}),
                'broker_binary_descriptor_sha256': canonical_security_descriptor_sha256(_planned_sd(False)),
                'broker_config_descriptor_sha256': canonical_security_descriptor_sha256(_planned_sd(False)),
                'broker_service_descriptor_sha256': canonical_security_descriptor_sha256(
                    _planned_service_sd(_PROJECTION_SERVICE_SID))})
        projected = _replace(templates, bindings)
        _validate_documents(projected, recipe=recipe, prefix=prefix, name=service_name, files=files,
                            argv=argv, root=root, final=False, prepared_launch_expected=False)
        return b.canonical(recipe)
    except b.BootstrapError:
        raise
    except Exception as exc:
        raise b.BootstrapError("INCOMPLETE_INPUT", "four approved config templates failed closed validation") from exc


@dataclass(frozen=True)
class ResolvedConfiguration:
    """Frozen bytes/derivation diagnostics; never a loader or native capability."""
    recipe_sha256: str
    service_sid: str
    root_identity: tuple
    files: tuple[tuple[str, bytes], ...]


@dataclass(frozen=True)
class _NodeAck:
    node: object
    handle: object
    image: object
    label: bytes
    calls_len: int
    handles_len: int
    label_call: object


class _Configuration:
    def __init__(self, original):
        self.original, self.intent, self.raw = original, original.intent, original.intent.original_raw
        self.owner, self.backend = original.owner, original.backend
        self.recipe = json.loads(original.intent.provisioning)
        self.recipe_raw = original.intent.provisioning
        self.native = native.NativeCompanion(original)
        self.resolved = None
        self._original_resolved = None
        self._resolved_bytes = None
        self._resolved_facts = None
        self.external = []
        self.actor = None
        self.pending_ack = None
        self.loaded = []
        self.loader_calls = []
        self.loader_error = None
        self.directories = tuple(sorted(set(original.intent.directories) | set(self.recipe['owned_directories']),
                                        key=lambda p: (p.count('/'), len(p), p)))
        launch = original.intent.prepared_launch
        launch_files = () if launch is None else (*launch.vendor_targets, launch.manifest_path)
        self.broker = None
        if 'broker' in self.recipe:
            template_policy = self.recipe['templates'][CONFIG_PATHS[0]]['host_resource_profile']['windows_isolation']
            self.broker = _broker_intent(_broker_identity_section(self.recipe['broker'],
                                                                  template_policy.get('broker')),
                                         template_policy.get('broker'), original.intent.prefix,
                                         original.intent.files, self.recipe['owned_directories'])
            self.broker['state_descriptor'] = _broker_state_sd(self.broker['identity_sid'])
            # Materialize the original owner's gate declaration for the pinned
            # broker profile.  Every value comes from approved plan bytes: the
            # protocol and flag shape are the fence owner's constants, the flag
            # is the same one validate_recipe already pinned into the primary
            # argv and the broker launch command, and the source digest is the
            # exact approved FileIntent row for the consumer object.  There is
            # no authored admission dict in the recipe and no fallback: without
            # that real protected inventory object the broker plan is refused.
            admission_row = next((f for f in original.intent.files
                                  if f.path == b.BARRIER_SOURCE_RELATIVE), None)
            if admission_row is None or not admission_row.size:
                b.fail("CONFIG_BROKER", "the broker plan carries no byte-pinned inventory object for "
                       "the admission barrier consumer at " + b.BARRIER_SOURCE_RELATIVE)
            self.broker["admission"] = {
                "protocol": fence.ADMISSION_PROTOCOL,
                "barrier_flag": b.ADMISSION_BARRIER_FLAG,
                "barrier_source_relpath": b.BARRIER_SOURCE_RELATIVE,
                "barrier_source_sha256": admission_row.sha256,
                "bootstrap_request_path": original.intent.bootstrap_request,
                "bootstrap_request_sha256": original.intent.bootstrap_request_sha256}
            self._admission_seal = b.digest(b.canonical(self.broker["admission"]))
        # Register the runtime-mutable owned-object class with the original
        # owner before any effect.  The store bytes and the closed ledger pair
        # are the only runtime-owned facts; the child security is the ledger
        # directory's own inheritable policy propagated to a regular file.
        self.receipts = None
        self.receipt_actor_sid = None
        if 'receipts' in self.recipe:
            # Resolve the approved receipt namespace once, before any effect and
            # before the runtime-mutable class or the closed namespace is
            # computed: the four objects (sealed store parent, store ledger,
            # witness parent, witness file) are ORIGINAL-owned static nodes that
            # apply creates and restore deletes, and their names/pipes must
            # already be fixed here so no later pass can widen the namespace.
            from . import _windows_bootstrap_receipt_provision as rp
            receipt_policy = self.recipe['templates'][CONFIG_PATHS[0]]['host_resource_profile']['windows_isolation']
            self.receipts = rp.resolve_receipt_intent(
                self.recipe['receipts'], prefix=original.intent.prefix,
                files=original.intent.files, directories=self.recipe['owned_directories'],
                broker_section=self.recipe.get('broker'),
                broker_identity=receipt_policy.get('broker'))
            self.receipt_actor_sid = original.backend.context().get('token_user_sid')
            self._receipt_intent_seal = b.digest(b.canonical(self.receipts))
        self.runtime_mutable = self.runtime_mutable_spec()
        self._runtime_mutable_seal = b._runtime_seal(self.runtime_mutable)
        original._mark_runtime_mutable(self.runtime_mutable)
        broker_paths = () if self.broker is None else (BROKER_CONFIG_PATH, self.broker['state_relative'],
                                                       BROKER_STORE_RELATIVE)
        receipt_paths = () if self.receipts is None else (
            self.receipts["store_dir_relative"], self.receipts["store_file_relative"],
            self.receipts["witness_dir_relative"], self.receipts["witness_file_relative"])
        self.expected_namespace = frozenset((*self.directories, *(f.path for f in original.intent.files),
                                             *CONFIG_PATHS, *launch_files, *broker_paths, *receipt_paths))
        self.launch_output_paths = None
        self.launch_manifest_bytes = None
        self._sealed_launch_output_paths = None
        self._sealed_launch_capture = None
        self._sealed_launch_manifest_bytes = None
        self.vendor_target_facts = {}
        self._vendor_target_facts_seal = None
        self.descriptors = {False: self.backend.sd(False), True: self.backend.sd(True)}
        for directory, raw in self.descriptors.items():
            if not _same_security_policy(raw, _planned_sd(directory)):
                b.fail("CONFIG_SD", "actual original SDK policy differs from approved exact DACL bytes")
        self.labels = {k: native.label_bytes(v) for k, v in self.recipe['labels'].items()}
        self._descriptors = tuple(sorted(self.descriptors.items()))
        self._labels = tuple(sorted(self.labels.items()))
        self._directories = self.directories
        self._expected_namespace = self.expected_namespace
        self.service_sid = None
        self.final_descriptors = None
        self.state_descriptor = None
        self.broker_store_descriptor = None
        self._broker_core = None
        self._broker_digests = None
        self._broker_core_document = None
        # The digest the broker journal binds as profile_sha256: the SAME
        # HostResourceProfile object this compile pass froze, which is exactly
        # what service_main_for later passes as profile.sha256.  Recorded here
        # so the owner's ledger provisioning never re-derives it by re-reading
        # a profile file that another principal could replace.
        self.broker_profile_sha256 = None
        # Bootstrap-pinned receipt channel state (only with a receipts section):
        # sealed birth/seal descriptors, the completion built from this owner's
        # own object readbacks at compile, the ephemeral install-session key,
        # the closed publication document, and its digest.  None until set;
        # one-shot once set.
        self.receipt_descriptors = None
        self._receipt_completion = None
        self._receipt_publication = None
        self._receipt_core = None
        self._receipt_authority = None
        self.receipt_identity_api = None
        self._receipt_api_seal = None
        self._final_security = None
        self.initial_context = self.backend.context()
        self._initial_context_facts = tuple(sorted(self.initial_context.items()))
        self._check_client(self.initial_context)

    def check_original(self, original):
        if (original is not self.original or original._configuration is not self
                or original.intent is not self.intent or original.owner is not self.owner
                or original.backend is not self.backend or self.intent.original_raw != self.raw
                or self.intent.provisioning != self.recipe_raw or b.canonical(self.recipe) != self.recipe_raw
                or self.intent.prepared_launch is not self.original._original_prepared_launch
                or self._sealed_launch_output_paths is not None and self.launch_output_paths != self._sealed_launch_output_paths
                or self._sealed_launch_capture is not None and not self._launch_capture_is_exact()
                or self._sealed_launch_manifest_bytes is not None and self.launch_manifest_bytes != self._sealed_launch_manifest_bytes
                or self._vendor_target_facts_seal is not None
                    and b.digest(b.canonical(self.vendor_target_facts)) != self._vendor_target_facts_seal
                or b.parse_plan(self.raw) != self.intent or not set(original.nodes) <= self.expected_namespace
                or self.directories != self._directories or self.expected_namespace != self._expected_namespace
                or tuple(sorted(self.descriptors.items())) != self._descriptors
                or tuple(sorted(self.labels.items())) != self._labels
                or tuple(sorted(self.initial_context.items())) != self._initial_context_facts
                or self.resolved is not self._original_resolved
                or self.resolved is not None and (self.resolved.files != self._resolved_bytes
                    or (self.resolved.recipe_sha256, self.resolved.service_sid, self.resolved.root_identity) != self._resolved_facts)):
            b.fail("CONFIG_ORIGIN", "original approved recipe/owner/closed namespace required")
        if self._final_security is not None and (self.service_sid,self.state_descriptor,self.broker_store_descriptor,tuple(sorted(self.final_descriptors.items())),None if self.receipt_descriptors is None else tuple(sorted(self.receipt_descriptors.items()))) != self._final_security:
            b.fail('CONFIG_ORIGIN','original resolved service/security facts changed')
        if original._runtime_mutable_seal != self._runtime_mutable_seal:
            b.fail('CONFIG_ORIGIN', 'runtime-mutable owned-object class changed')
        # The lifecycle derives its admission integration from this materialized
        # declaration, and the static comparison the start runs re-enters this
        # pass; a declaration swapped after compile is refused here before any
        # effect consults it.
        admission = None if self.broker is None else self.broker.get("admission")
        if (self.broker is not None and (type(admission) is not dict
                or b.digest(b.canonical(admission)) != self._admission_seal)):
            b.fail('CONFIG_ORIGIN', 'materialized admission declaration changed after compile')
        if (self.receipts is not None
                and b.digest(b.canonical(self.receipts)) != self._receipt_intent_seal):
            b.fail('CONFIG_ORIGIN', 'materialized receipt namespace changed after compile')
        if (self._receipt_api_seal is not None
                and self.receipt_identity_api is not self._receipt_api_seal):
            b.fail('CONFIG_ORIGIN', 'receipt owner identity API replaced after compile')
        self.native.check()

    def _check_client(self,context):
        client=self.recipe['state_policy']['client']
        if client is not None and client['sid'] != context.get('token_user_sid'):
            b.fail('INCOMPLETE_INPUT','optional client requires this original actual User token; external client identity producer is unavailable')

    def bind_service_security(self):
        if self._final_security is not None:
            b.fail('CONFIG_ORIGIN','service security binding is one-shot')
        self.service_sid=self.original.service_sid
        self.final_descriptors={d:self.backend.sd(d,service_sid=self.service_sid) for d in (False,True)}
        self.state_descriptor=_state_sd(self.recipe['state_policy'],self.service_sid)
        self.broker_store_descriptor=(None if self.broker is None
                                      else _broker_store_sd(self.service_sid))
        if self.receipts is not None:
            from . import _windows_bootstrap_receipt_provision as rp
            self.receipt_descriptors = rp.sealed_raw_sds(
                daemon_service_sid=self.service_sid, actor_user_sid=self.receipt_actor_sid)
        self._final_security=(self.service_sid,self.state_descriptor,self.broker_store_descriptor,
                              tuple(sorted(self.final_descriptors.items())),
                              None if self.receipt_descriptors is None
                              else tuple(sorted(self.receipt_descriptors.items())))

    def descriptor_for(self,node):
        if node.relative=='service-state':
            return self.state_descriptor
        if self._broker_special(node):
            return (self.broker['state_descriptor'] if node.relative == self.broker['state_relative']
                    else self.broker_store_descriptor)
        receipt_key = self._receipt_key(node)
        if receipt_key is not None:
            return self.receipt_descriptors[receipt_key]
        if self._private_source_or_root_holder(node):
            return self.descriptors[node.image.directory]
        return self.final_descriptors[node.image.directory]

    def runtime_mutable_spec(self):
        """The original-owned runtime-writable objects and their closed child policy.

        The OperationStore target is writable but never substitutable: after the
        static handoff the daemon owns its bytes, while this Bootstrap keeps the
        object identity, parent, LABEL and the closed store descriptor pinned.
        In the claim-ledger directory only the broker journal's exact claim and
        provisioning-binding pair may ever appear; each child must carry the
        directory's inheritable policy propagated to a regular file, and it may
        be cleaned only when THIS Bootstrap itself created it through the
        audited Bootstrap.provision_runtime_child create (original object
        identity proven at creation, re-proven at observation and at deletion).
        A present ledger child without that creation proof -- however exact its
        name, kind or DACL -- is foreign and is preserved while restore refuses;
        no name- or ACL-self-report cleanup exists.  Wiring the broker install
        unit's provisioning hook is closed by the original
        owner's ledger chain (see comsol_mcp/_windows_bootstrap_ledger_provision.py),
        which also initializes the current pinned schema inside the object it
        created and gates Bootstrap.start_installed_services on that proof.
        The journal's own install-time provision() is never used here: it
        creates the same pair itself (O_CREAT|O_EXCL) and would put a second
        creator behind these names.  This materialization still never writes
        broker ledger content, so a ledger child created by anyone else always
        refuses restore and stays retained.
        SQLite WAL sidecars appear nowhere on purpose: their presence after
        both services are proven stopped is an unclean shutdown, and restore
        preserves rather than deletes them.
        """
        if self.broker is None:
            return {}
        from ._windows_t037_privileged_broker import BrokerEffectClaimJournal
        child_sd = _pack_principal_sd(((b.SY, BROKER_LEDGER_MASK, 0),
                                       (self.broker["identity_sid"], BROKER_LEDGER_MASK, 0)))
        spec = {BROKER_STORE_RELATIVE: {"kind": "file", "children": {}},
                self.broker["state_relative"]: {"kind": "directory",
                    "children": {BrokerEffectClaimJournal.CLAIM_FILE: child_sd,
                                 BrokerEffectClaimJournal.PROVISION_FILE: child_sd}}}
        if self.receipts is not None:
            # The receipt ledger and witness bytes belong to the SID3 daemon
            # after the static handoff, exactly like the OperationStore target:
            # object identity, parent, LABEL and the sealed descriptor stay
            # pinned, no unlisted child is ever admitted under the two sealed
            # namespaces, and their ancestor chain gets the namespace-protected
            # (share READ|WRITE, no-DELETE) pin route instead of a DELETE pin.
            for relative, kind in ((self.receipts["store_dir_relative"], "directory"),
                                   (self.receipts["store_file_relative"], "file"),
                                   (self.receipts["witness_dir_relative"], "directory"),
                                   (self.receipts["witness_file_relative"], "file")):
                spec[relative] = {"kind": kind, "children": {}}
        return spec

    def check_runtime_child(self, node_relative, name, image):
        """Prove one runtime-created ledger child before the owner deletes it.

        Kind, link count, reparse status and final path were already enforced by
        the caller's bounded image read; here the exact propagated ledger
        security (owner, group, ACE order and every remaining control bit) is
        the gate.  Any ACL or trustee-SID drift refuses.
        """
        spec = self.runtime_mutable.get(node_relative)
        expected = None if spec is None else spec["children"].get(name)
        if expected is None:
            b.fail('RUNTIME_CHILD_UNKNOWN', 'the child is not an approved runtime-mutable ledger object')
        if image.directory or not _same_security_policy(image.raw_sd, expected,
                                                        allow_auto_inherited=True):
            b.fail('RUNTIME_CHILD_DRIFT',
                   'the runtime-created broker ledger child drifted in kind or security')

    def _broker_special(self, node):
        return (self.broker is not None
                and node.relative in (self.broker['state_relative'], BROKER_STORE_RELATIVE))

    def _receipt_key(self, node):
        """Which of the four sealed receipt objects a node is (None if not one)."""
        if self.receipts is None:
            return None
        return {self.receipts["store_dir_relative"]: "store_parent",
                self.receipts["store_file_relative"]: "store_file",
                self.receipts["witness_dir_relative"]: "witness_parent",
                self.receipts["witness_file_relative"]: "witness_file"}.get(node.relative)

    def _receipt_special(self, node):
        return self._receipt_key(node) is not None

    def _private_source_or_root_holder(self,node):
        root = self.recipe['project_root']
        return (node.relative == 'profiles' or node.relative in CONFIG_PATHS
            or (self.broker is not None and node.relative == BROKER_CONFIG_PATH)
            or root['kind'] == 'NEW_DIRECTORY' and node.relative == root['relative'])

    def finish_descriptor(self,node):
        record=self.native.set_descriptor(node,self.descriptor_for(node))
        image=self.backend.image(node.handle,node.path,node.image.directory)
        label=self.native.read_label(node.handle)
        if (replace(image,raw_sd=b"") != replace(record.before,raw_sd=b"")
                or not _same_security_policy(
                    image.raw_sd, record.raw, allow_auto_inherited=True,
                    receipt_actor_sid=self.receipt_actor_sid if self._receipt_special(node) else None)
                or label != record.before_label):
            b.fail('CONFIG_SET_DRIFT','DACL-only update changed original identity/content/LABEL')
        self._ack_node(node,image,label,record)

    def compare_external(self):
        for path, handle, image, label in self.external:
            if self.backend.image(handle, path, image.directory) != image or self.native.read_label(handle) != label:
                b.fail("CONFIG_EXTERNAL_DRIFT", "original pinned external finite target changed")

    def compare_generated_manifest(self):
        self.check_original(self.original)
        if self.resolved is None or set(self.original.nodes) != self.expected_namespace:
            b.fail('CONFIG_MANIFEST','complete original generated manifest required before pin transition')
        self.compare_manifest_files()
        if self.original.intent.prepared_launch is not None:
            compiler = self.original._compiler_record
            if (self.launch_manifest_bytes is None or self.launch_output_paths is None
                    or not self.launch_output_paths and (compiler is None or compiler.exit_code == 0)):
                b.fail('CONFIG_MANIFEST', 'compiler outputs and protected launch manifest are not complete')
            for relative in sorted(self.launch_output_paths | {self.original.intent.prepared_launch.manifest_path}):
                node = self.original.nodes[relative]
                self.original._compare_node(node)
                if (not _same_security_policy(node.image.raw_sd,self.final_descriptors[False],allow_auto_inherited=True)
                        or node.image.links != 1 or node.image.attributes & 0x400):
                    b.fail('CONFIG_MANIFEST', 'prepared launch output must remain protected regular single-link data')
                if relative == self.original.intent.prepared_launch.manifest_path:
                    if (node.image.size, node.image.sha256) != (len(self.launch_manifest_bytes), b.digest(self.launch_manifest_bytes)):
                        b.fail('CONFIG_MANIFEST', 'protected launch manifest bytes changed')
            compiler = self.original._compiler_record
            for relative, node in compiler.capture_nodes:
                if node.image.directory:
                    self.original._compare_node(node)
                    if (not _same_security_policy(node.image.raw_sd,self.final_descriptors[True],allow_auto_inherited=True)
                            or node.image.links != 1 or node.image.attributes & 0x400):
                        b.fail('CONFIG_MANIFEST', 'compiler-created package directory is not final protected regular data')
            if self.expected_namespace != self._expected_namespace:
                b.fail('CONFIG_MANIFEST', 'closed prepared namespace changed after compiler capture')
            for target, facts in self.vendor_target_facts.items():
                node = self.original.nodes[target]
                if ((node.image.size, node.image.sha256) != (facts['target_size'], facts['target_sha256'])
                        or not _same_security_policy(node.image.raw_sd,self.final_descriptors[False],allow_auto_inherited=True)
                        or b.digest(node.image.raw_sd) != facts['target_security_sha256']
                        or node.image.links != 1 or node.image.attributes & 0x400):
                    b.fail('CONFIG_MANIFEST', 'regular vendor copy identity/content/security drifted')
        children = {}
        for owned in self.original.nodes.values():
            children.setdefault(ntpath.dirname(owned.path), set()).add(ntpath.basename(owned.path))
        for node in self.original.nodes.values():
            if node.image.directory and self.backend.names(node.path) != children.get(node.path, set()):
                b.fail('EXTRA_CHILDREN','closed original namespace changed before pin transition')

    def compare_manifest_files(self):
        """Re-compare the four materialized manifest files through their pins.

        These are the installer-written files another process can still change
        under a retained handle, so no pin close may consume a writer while one
        of them has drifted.
        """
        if self.resolved is None:
            b.fail('CONFIG_MANIFEST', 'resolved original manifest required before pin transition')
        for relative, raw in self.resolved.files:
            node = self.original.nodes[relative]
            self.original._compare_node(node)
            if ((node.image.size, node.image.sha256) != (len(raw), b.digest(raw))
                    or not _same_security_policy(node.image.raw_sd, self.descriptors[False],
                                                 allow_auto_inherited=True)):
                b.fail('CONFIG_MANIFEST', 'four final byte/security snapshots must remain bound')

    def compare_manifest_node(self, node):
        """One node's half of compare_generated_manifest.

        The pin transition loop closes handles one node at a time and re-ran the
        whole pass on each close, which re-enumerated every unrelated directory.
        This keeps the identical per-node byte/security/namespace binding; the
        full pass still runs at apply, handoff entry and handoff exit.
        """
        if self.resolved is None or node.relative not in self.expected_namespace:
            b.fail('CONFIG_MANIFEST', 'complete original generated manifest required before pin transition')
        raw = dict(self.resolved.files).get(node.relative)
        if raw is not None and ((node.image.size, node.image.sha256) != (len(raw), b.digest(raw))
                or not _same_security_policy(node.image.raw_sd, self.descriptors[False],
                                             allow_auto_inherited=True)):
            b.fail('CONFIG_MANIFEST', 'four final byte/security snapshots must remain bound')
        launch = self.original.intent.prepared_launch
        if launch is None or self.launch_output_paths is None:
            return  # outputs are not sealed yet; the full pass binds them during apply
        if node.relative in self.launch_output_paths:
            if (not _same_security_policy(node.image.raw_sd, self.final_descriptors[False],
                                          allow_auto_inherited=True)
                    or node.image.links != 1 or node.image.attributes & 0x400):
                b.fail('CONFIG_MANIFEST', 'prepared launch output must remain protected regular single-link data')
        elif node.relative == launch.manifest_path:
            if (not _same_security_policy(node.image.raw_sd, self.final_descriptors[False],
                                          allow_auto_inherited=True)
                    or node.image.links != 1 or node.image.attributes & 0x400
                    or (node.image.size, node.image.sha256)
                    != (len(self.launch_manifest_bytes), b.digest(self.launch_manifest_bytes))):
                b.fail('CONFIG_MANIFEST', 'protected launch manifest bytes changed')
        else:
            record = self.original._compiler_record
            captured = () if record is None or record.capture_nodes is None else record.capture_nodes
            if (node.image.directory and any(relative == node.relative and captured_node.image.directory
                                             for relative, captured_node in captured)
                    and (not _same_security_policy(node.image.raw_sd, self.final_descriptors[True],
                                                   allow_auto_inherited=True)
                         or node.image.links != 1 or node.image.attributes & 0x400)):
                b.fail('CONFIG_MANIFEST', 'compiler-created package directory is not final protected regular data')
        facts = self.vendor_target_facts.get(node.relative)
        if facts is not None and ((node.image.size, node.image.sha256) != (facts['target_size'], facts['target_sha256'])
                or not _same_security_policy(node.image.raw_sd, self.final_descriptors[False], allow_auto_inherited=True)
                or b.digest(node.image.raw_sd) != facts['target_security_sha256']
                or node.image.links != 1 or node.image.attributes & 0x400):
            b.fail('CONFIG_MANIFEST', 'regular vendor copy identity/content/security drifted')

    def compare_label(self, node, handle):
        actual = self.native.read_label(handle)
        if node.label is None or actual != node.label:
            b.fail("CONFIG_LABEL_DRIFT", "original explicit node LABEL changed, even if DACL is equal")
        native.explicit_label(actual, expected=self.recipe['labels']['directory' if node.image.directory else 'file'])

    def observe_external(self):
        actual = native.host_domains()
        if actual != self.recipe['host']:
            b.fail("CONFIG_HOST", "actual hostname/fingerprint domains differ from approved host")
        for target in self.recipe['templates'][CONFIG_PATHS[0]]['finite_targets']['files']:
            path, directory = target['path'], target['kind'] == 'directory'
            if b._within(path, self.intent.prefix):
                continue
            handle = self.backend.open_node(path, directory)
            image = self.backend.image(handle, path, directory)
            label = self.native.read_label(handle)
            native.explicit_label(label, expected=target['mandatory_label'])
            if image.raw_sd.hex() != target['descriptor_hex'] or image.sha256 != target['content_sha256']:
                b.fail("CONFIG_EXTERNAL_TARGET", "approved finite external SD/content differs from original read")
            self.external.append((path, handle, image, label))
        if self.recipe['project_root']['kind'] == 'EXISTING_DIRECTORY':
            expected=self.recipe['project_root']['identity']
            rows=[row for row in self.external if row[0]==expected['path'] and row[2].directory]
            if len(rows)!=1:
                b.fail('CONFIG_ROOT', 'existing root requires one original finite readonly pin')
            image=rows[0][2]
            if (str(image.identity[0]),str(image.identity[1]),b.decode_sd(image.raw_sd)['owner']) != tuple(expected[k] for k in ('volume_id','file_id','owner_id')):
                b.fail('CONFIG_ROOT', 'actual existing project root differs from approved full identity')

    def finish_node(self, node, directory, expected=None):
        record = self.native.set_label(node, self.labels['directory' if directory else 'file'])
        image = self.backend.image(node.handle, node.path, directory)
        if image != record.before:
            b.fail('CONFIG_SET_DRIFT', 'LABEL-only operation changed identity/content/OWNER/GROUP/DACL')
        private_source = self._private_source_or_root_holder(node)
        if self.broker is not None and node.relative == BROKER_STORE_RELATIVE:
            _check_broker_store_sd(image.raw_sd, self.service_sid)
        elif self._receipt_key(node) in ("store_file", "witness_file"):
            # Born under the sealed store-lane descriptor; the generic fixed
            # template check does not apply to this closed three-ACE model.
            from . import _windows_bootstrap_receipt_provision as rp
            rp.check_sealed_sd(image.raw_sd, kind=self._receipt_key(node),
                               daemon_service_sid=self.service_sid,
                               actor_user_sid=self.receipt_actor_sid)
        else:
            b.check_security(image.raw_sd, directory=directory,
                             service_sid=None if private_source else self.service_sid)
        label = self.native.read_label(node.handle)
        native.explicit_label(label, expected=self.recipe['labels']['directory' if directory else 'file'])
        if expected is not None and (image.size, image.sha256) != expected:
            b.fail("CONFIG_READBACK", "exact original generated/copied bytes differ")
        self._ack_node(node,image,label,record)

    def _ack_node(self,node,image,label,record):
        # owner.calls/owner.handles only ever grow, so their lengths identify the
        # same history as a snapshot copy without retaining one per node.
        ack = _NodeAck(node, node.handle, image, label, len(self.owner.calls),
                       len(self.owner.handles), record)
        self.pending_ack = ack
        self.original._configuration_ack = ack
        self.owner.checkpoint('CONFIG_NODE_POSTIMAGE', ack)
        node.image, node.label = image, label
        self.pending_ack = self.original._configuration_ack = None

    def seal_launch_outputs(self, outputs, *, allow_empty=False):
        launch = self.original.intent.prepared_launch
        if launch is None or self.launch_output_paths is not None:
            b.fail('CONFIG_MANIFEST', 'one original prepared-launch capture is required')
        record = self.original._compiler_record
        if (record is None or record is not self.original._original_compiler_record
                or record.owner is not self.owner or self.original.installer_compiler_state != 'EXIT_KNOWN'
                or not record.capture_complete or record.capture_nodes is None
                or record.capture_file_paths is None or record.capture_bindings is None):
            b.fail('CONFIG_MANIFEST', 'same-original terminal compiler capture is required before sealing')
        if (type(record.capture_file_paths) is not tuple
                or type(record.capture_nodes) is not tuple or type(record.capture_bindings) is not tuple
                or type(record.namespace_before_capture) is not frozenset
                or type(record.exit_code) is not int or record.exit_code == 259):
            b.fail('CONFIG_MANIFEST', 'original compiler capture phase/storage is malformed')
        bindings = record.capture_bindings
        captured_paths = tuple(path for path, _node in record.capture_nodes)
        rows = frozenset(record.capture_file_paths)
        directories = frozenset((launch.output_dir + '/comsol_mcp',
                                 launch.output_dir + '/comsol_mcp/worker_java'))
        class_prefix = launch.output_dir + '/comsol_mcp/worker_java/'
        if (len(captured_paths) != len(set(captured_paths))
                or len(record.capture_file_paths) != len(rows)
                or set(captured_paths) != set(rows) | (set(captured_paths) & directories)
                or not set(captured_paths) - set(rows) <= directories
                or (not rows and not allow_empty)
                or record.exit_code == 0 and not rows
                or launch.manifest_path in self.original.nodes
                or record.namespace_before_capture is None
                or set(captured_paths) & set(record.namespace_before_capture)
                or set(self.original.nodes) != set(record.namespace_before_capture) | set(captured_paths)
                or len(bindings) != len(record.capture_nodes)):
            b.fail('CONFIG_MANIFEST', 'captured output namespace is not one closed compiler result')
        if any(path not in directories and (not path.startswith(class_prefix)
                or not re.fullmatch(r'PersistentComsolWorker(?:\$[A-Za-z0-9_$]+)?\.class', path[len(class_prefix):]))
                for path in captured_paths):
            b.fail('CONFIG_MANIFEST', 'compiler capture escaped the fixed package/class namespace')
        if captured_paths and not directories <= set(captured_paths):
            b.fail('CONFIG_MANIFEST', 'compiler package capture lacks both original package directories')
        if record.exit_code == 0 and launch.output_dir + '/comsol_mcp/worker_java/PersistentComsolWorker.class' not in rows:
            b.fail('CONFIG_MANIFEST', 'successful compiler capture lacks the fixed Worker main class')
        for (path, node), (bound_path, bound_node, handle, image) in zip(record.capture_nodes, bindings):
            if (path != bound_path or node is not bound_node or path != node.relative
                    or self.original.nodes.get(path) is not node or node.path != self.intent.destination(path)
                    or node.handle is not handle or type(handle) is not b._Handle
                    or handle.owner is not self.owner or handle.closed or handle.state != 'ACQUIRED'
                    or node.image is not image or image is None or image.directory != (path not in rows)
                    or path not in directories | rows
                    or self.backend.image(handle, node.path, image.directory) != image):
                b.fail('CONFIG_MANIFEST', 'compiler capture node/handle/image was replaced or drifted before seal')
        self.launch_output_paths = rows
        self.expected_namespace = frozenset((*self.expected_namespace, *captured_paths))
        self._expected_namespace = self.expected_namespace
        self._sealed_launch_output_paths = self.launch_output_paths
        self._sealed_launch_capture = tuple(bindings)

    def _launch_capture_is_exact(self):
        record = self.original._compiler_record
        if (record is None or record is not self.original._original_compiler_record
                or record.capture_bindings is None or record.capture_nodes is None
                or len(record.capture_bindings) != len(self._sealed_launch_capture)
                or len(record.capture_nodes) != len(self._sealed_launch_capture)):
            return False
        for current, current_node, sealed in zip(record.capture_bindings, record.capture_nodes,
                                                  self._sealed_launch_capture):
            if (len(current) != 4 or len(sealed) != 4
                    or any(left is not right for left, right in zip(current[1:], sealed[1:]))
                    or current[0] != sealed[0] or current_node[0] != sealed[0]
                    or current_node[1] is not sealed[1]):
                return False
            path, node, handle, image = sealed
            if (record.capture_nodes is None or self.original.nodes.get(path) is not node
                    or node.handle is not handle or node.image is not image):
                return False
        return True

    def seal_launch_manifest(self, manifest_raw):
        if (self.original.intent.prepared_launch is None or self.launch_output_paths is None
                or self.launch_manifest_bytes is not None or type(manifest_raw) is not bytes
                or not 1 <= len(manifest_raw) <= b.MAX_PLAN):
            b.fail('CONFIG_MANIFEST', 'one bounded immutable launch manifest follows complete compiler capture')
        self.launch_manifest_bytes = manifest_raw
        self._sealed_launch_manifest_bytes = manifest_raw

    def seal_vendor_copies(self):
        launch = self.original.intent.prepared_launch
        if (launch is None or self._vendor_target_facts_seal is not None
                or set(self.vendor_target_facts) != set(launch.vendor_targets)
                or self.final_descriptors is None):
            b.fail('CONFIG_MANIFEST', 'complete finite original vendor copy map is required')
        for relative, facts in self.vendor_target_facts.items():
            node = self.original.nodes.get(relative)
            if node is None or node.handle is None or node.image is None:
                b.fail('CONFIG_MANIFEST', 'original regular vendor target node is required')
            image = self.backend.image(node.handle, node.path, False)
            if (replace(image,raw_sd=b"") != replace(node.image,raw_sd=b"") or image.directory
                    or not _same_security_policy(image.raw_sd,self.final_descriptors[False],allow_auto_inherited=True)
                    or image.attributes & 0x400 or image.links != 1
                    or (image.size, image.sha256) != (facts['target_size'], facts['target_sha256'])):
                b.fail('CONFIG_MANIFEST', 'final readback of protected regular vendor target differs')
            facts['target_size'] = image.size
            facts['target_sha256'] = image.sha256
            facts['target_file_id'] = [str(image.identity[0]), str(image.identity[1])]
            facts['target_security_sha256'] = b.digest(image.raw_sd)
        self._vendor_target_facts_seal = b.digest(b.canonical(self.vendor_target_facts))

    def _descriptor_class(self, directory, *, private):
        """Owned nodes whose approved SD is the fixed directory/file template.

        private selects the pre-service private startup/root-holder class. The
        separately approved service data directory belongs to neither class.
        """
        rows = []
        for node in self.original.nodes.values():
            if (node.image is None or node.image.directory != directory
                    or node.relative == 'service-state' or self._broker_special(node)
                    or self._receipt_special(node)):
                continue
            if self._private_source_or_root_holder(node) != private:
                continue
            rows.append(node)
        return rows

    def _observed_descriptor(self, nodes, approved, *, service_sid):
        """One descriptor class' actual GetKernelObjectSecurity bytes.

        compile() must bind what the filesystem really reports, byte for byte,
        because _windows_t037_targets compares the profile intent with a live
        SDK read. Every owned node of the class must still satisfy the approved
        owner/group/DACL policy, and they must all read back identically. If no
        owned node of the class exists, the approved template stands.
        """
        observed = None
        for node in nodes:
            raw = node.image.raw_sd
            b.check_security(raw, directory=node.image.directory, service_sid=service_sid)
            if not _same_security_policy(raw, approved, allow_auto_inherited=True):
                b.fail('CONFIG_TARGET_SECURITY', 'owned node security readback differs from the approved policy')
            if observed is not None and observed != raw:
                b.fail('CONFIG_TARGET_SECURITY', 'one descriptor class must read back one identical security descriptor')
            observed = raw
        return approved if observed is None else observed

    def compile(self, sid):
        self.check_original(self.original)
        if type(sid) is not str or not re.fullmatch(r'S-1-5-80-(\d+-){4}\d+', sid):
            b.fail("CONFIG_SERVICE_SID", "actual original new service SID required")
        if self.recipe['project_root']['kind'] == 'NEW_DIRECTORY':
            node = self.original.nodes[self.recipe['project_root']['relative']]
            self.original._compare_node(node)
            path,image=node.path,node.image
        else:
            expected=self.recipe['project_root']['identity']
            self.compare_external()
            path,handle,image,label=next(row for row in self.external if row[0]==expected['path'])
        root = dict(path=path, volume_id=str(image.identity[0]), file_id=str(image.identity[1]),
                    owner_id=b.decode_sd(image.raw_sd)['owner'])
        observed_directories = self._observed_descriptor(
            self._descriptor_class(True, private=False), self.final_descriptors[True],
            service_sid=self.service_sid)
        observed_files = self._observed_descriptor(
            self._descriptor_class(False, private=False), self.final_descriptors[False],
            service_sid=self.service_sid)
        observed_private_directory = self._observed_descriptor(
            self._descriptor_class(True, private=True), self.descriptors[True], service_sid=None)
        broker_bindings = {}
        if self.broker is not None:
            from ._windows_t037_privileged_broker import (CONFIG_SCHEMA as BROKER_CONFIG_SCHEMA,
                                                          config_core_sha256)
            from ._windows_t037_native import canonical_security_descriptor_sha256
            state_node = self.original.nodes.get(self.broker['state_relative'])
            store_node = self.original.nodes.get(BROKER_STORE_RELATIVE)
            if (state_node is None or state_node.image is None or not state_node.image.directory
                    or store_node is None or store_node.image is None or store_node.image.directory):
                b.fail('CONFIG_BROKER', 'broker ledger directory and store must be original owned nodes')
            _check_broker_state_sd(state_node.image.raw_sd, self.broker['identity_sid'])
            _check_broker_store_sd(store_node.image.raw_sd, sid)
            if store_node.image.size:
                b.fail('CONFIG_BROKER_STORE',
                       'the provisioned OperationStore target must stay empty for the daemon')
            if self.backend.names(state_node.path):
                b.fail('CONFIG_BROKER_STATE', 'the broker ledger directory must be empty at compile')
            self._broker_core_document = {
                'schema': BROKER_CONFIG_SCHEMA, 'profile_path': self.broker['profile_path'],
                'store_path': self.broker['store_path'],
                'store_security_descriptor_sha256': canonical_security_descriptor_sha256(store_node.image.raw_sd),
                'state_directory': self.broker['state_path'],
                'state_directory_security_descriptor_sha256': canonical_security_descriptor_sha256(
                    state_node.image.raw_sd)}
            if any(ntpath.normcase(self._broker_core_document[field])
                   == ntpath.normcase(self.broker['config_path'])
                   for field in ('store_path', 'state_directory')):
                b.fail('CONFIG_BROKER', 'broker store and ledger paths must differ from the config file')
            self._broker_digests = {
                'binary': canonical_security_descriptor_sha256(observed_files),
                'config': canonical_security_descriptor_sha256(self.descriptors[False]),
                'service': canonical_security_descriptor_sha256(
                    self.backend.sd(False, service=True, service_sid=sid))}
            if self.receipts is not None:
                # The receipt-channel publication joins the broker CORE BEFORE
                # the core digest is computed and BEFORE the profile freezes:
                # identity.config_sha256 pins the core, the core covers the
                # nested closed publication (only profile_document_sha256 is
                # excluded from the core projection), and the publication itself
                # carries no profile or broker-service digest, so no hash cycle
                # exists. Without the broker unit's nested-field support the plan
                # never parses; half-pinned publication never exists.
                self._broker_core_document["receipt_channel"] = self._compile_receipt_namespace(sid)
            self._broker_core = config_core_sha256({**self._broker_core_document,
                                                    'profile_document_sha256': '0' * 64})
            broker_bindings = {'broker_config_core_sha256': self._broker_core,
                               'broker_binary_descriptor_sha256': self._broker_digests['binary'],
                               'broker_config_descriptor_sha256': self._broker_digests['config'],
                               'broker_service_descriptor_sha256': self._broker_digests['service']}
        documents = _replace(self.recipe['templates'], dict(service_sid=sid, project_root=root,
            storage_id='windows-volume:'+root['volume_id'], directory_descriptor_hex=observed_directories.hex(),
            file_descriptor_hex=observed_files.hex(),
            private_directory_descriptor_hex=observed_private_directory.hex(), root_holder_descriptor_hex=image.raw_sd.hex(),
            **broker_bindings))
        prepared_launch_expected = self.intent.prepared_launch is not None
        trusted_document = documents[CONFIG_PATHS[0]]
        if prepared_launch_expected:
            from ._windows_worker_bootstrap import manifest_reference
            if "prepared_launch" in trusted_document:
                b.fail("CONFIG_PREPARED_LAUNCH", "prepared manifest reference is installer-derived, never template supplied")
            trusted_document["prepared_launch"] = manifest_reference()
        elif "prepared_launch" in trusted_document:
            b.fail("CONFIG_PREPARED_LAUNCH", "V1/V2 cannot carry a prepared launch reference")
        if self.recipe['schema'] == SCHEMA_V4:
            # B is frozen once, after the original root/SID/SD observations. R
            # and H derive from these SAME bytes, never the discarded projection.
            trusted_raw = b.canonical(documents[CONFIG_PATHS[0]])
            profile = _validate_documents(documents, recipe=self.recipe, prefix=self.intent.prefix,
                name=self.intent.service_name, files=self.intent.files, argv=self.intent.argv,
                root=root, final=True, trusted_payload=trusted_raw,
                prepared_launch_expected=prepared_launch_expected, prepared_launch=self.intent.prepared_launch)
            provider = documents[CONFIG_PATHS[1]]
            host = profile.host_resource_profile
            index = _typed_stop_grant(self.recipe, provider, host.project_id)
            if index is not None:
                from . import _host_scoped_provider as p
                row = provider['grants'][index]
                scope = dict(schema=p.MANAGED_STOP_SCOPE_SCHEMA, runtime_id=dict(row['scope_sha256']['runtime_id']),
                    platform='windows', ownership_mode='originalManagedLifetime',
                    host_source=dict(t037_source_sha256=profile.source_sha256,
                        host_resource_profile_sha256=host.sha256, host_id=host.host_id))
                row['scope_sha256'] = p.scope_sha256(host.project_id, 'session.stop', scope)
            from . import _host_scoped_provider as p
            # Each qualification marker becomes one exact typed provider scope
            # over the SAME frozen B, the actual observed root and the original
            # Bootstrap plan bytes being applied. Runtime host-change plan and
            # receipt digests are deliberately absent: they do not exist here,
            # and no provisional hash is ever emitted.
            for index, action in zip(_typed_qualification_grants(self.recipe, provider, host.project_id),
                                     ('host.change.apply', 'host.change.restore')):
                if index is None:
                    continue
                row = provider['grants'][index]
                marker = row['scope_sha256']
                scope = dict(
                    schema=(p.MANAGED_QUALIFICATION_APPLY_SCOPE_SCHEMA if action == 'host.change.apply'
                            else p.MANAGED_QUALIFICATION_RESTORE_SCOPE_SCHEMA),
                    platform='windows', ownership_mode='originalManagedLifetime',
                    host_source=dict(t037_source_sha256=profile.source_sha256,
                        host_resource_profile_sha256=host.sha256, host_id=host.host_id),
                    root=dict(root),
                    qualification={**marker['qualification'],
                                   'bootstrap_plan_sha256': self.original.intent.sha256},
                    phase=QUALIFICATION_ACTIONS[action])
                row['scope_sha256'] = p.scope_sha256(host.project_id, action, scope)
            from . import _windows_loopback_exemption as loopback
            for index, action in zip(_typed_loopback_grants(self.recipe, provider, host.project_id),
                                     ('host.change.apply', 'host.change.restore')):
                if index is None:
                    continue
                scope = dict(
                    schema=(p.MANAGED_LOOPBACK_APPLY_SCOPE_SCHEMA if action == 'host.change.apply'
                            else p.MANAGED_LOOPBACK_RESTORE_SCOPE_SCHEMA),
                    platform='windows', ownership_mode='originalManagedLifetime',
                    host_source=dict(t037_source_sha256=profile.source_sha256,
                        host_resource_profile_sha256=host.sha256, host_id=host.host_id),
                    root=host.root.as_dict(),
                    loopback=dict(bootstrap_plan_sha256=self.original.intent.sha256,
                                  appcontainer_sid=loopback.target_entry(host.windows_isolation)['sid_string']),
                    phase=QUALIFICATION_ACTIONS[action])
                provider['grants'][index]['scope_sha256'] = p.scope_sha256(host.project_id, action, scope)
            _provider_intent(provider)  # Final normal provider schema: literal hashes only.
            frozen = ((CONFIG_PATHS[0], trusted_raw), *(
                (path, b.canonical(documents[path])) for path in CONFIG_PATHS[1:]))
        else:
            trusted_raw = b.canonical(documents[CONFIG_PATHS[0]])
            profile = _validate_documents(documents, recipe=self.recipe, prefix=self.intent.prefix,
                name=self.intent.service_name, files=self.intent.files, argv=self.intent.argv, root=root,
                final=True, trusted_payload=trusted_raw,
                prepared_launch_expected=prepared_launch_expected, prepared_launch=self.intent.prepared_launch)
            frozen = ((CONFIG_PATHS[0], trusted_raw), *(
                (path, b.canonical(documents[path])) for path in CONFIG_PATHS[1:]))
        if self.broker is not None:
            # Bind the journal's profile_sha256 to the SAME frozen profile this
            # compile pass produced, which is what service_main_for passes.
            self.broker_profile_sha256 = profile.host_resource_profile.sha256
            frozen = (*frozen, (BROKER_CONFIG_PATH, self._finalize_broker_config(profile, trusted_raw)))
        if any(not 0 < len(raw) <= b.MAX_PLAN for _, raw in frozen):
            b.fail("CONFIG_BYTES", "final configuration bytes exceed bound")
        return ResolvedConfiguration(b.digest(self.recipe_raw), sid, image.identity, frozen)


    def _finalize_broker_config(self, profile, trusted_raw):
        """Bind the frozen profile digest into the broker config, cycle-free.

        The profile pins only the config CORE projection; this method first
        re-proves every profile identity digest against the original observed
        objects, then writes the one remaining field (the profile document's
        own digest) and proves the core digest is unchanged by that binding.
        """
        from ._windows_t037_privileged_broker import BROKER_MODULE_ARGUMENT, config_core_sha256
        identity = profile.host_resource_profile.windows_isolation.broker
        python_rows = [f for f in self.intent.files if f.role == 'python']
        if len(python_rows) != 1:
            b.fail('CONFIG_BROKER_IDENTITY', 'the broker binary requires exactly one installed Python entrypoint')
        binary_path = self.intent.destination(python_rows[0].path)
        # The broker identity command pin binds the ACTUAL barrier-enabled
        # launch command: the companion binPath read back from SCM must hash to
        # this digest, so the declared flag lives in the pinned command SHA of
        # both services, not only in a config string.
        command_line = b.subprocess.list2cmdline(
            [binary_path, '-B', '-I', '-m', BROKER_MODULE_ARGUMENT, self.broker['config_path'],
             b.ADMISSION_BARRIER_FLAG])
        for actual, expected, label in (
                (identity.service_sid, self.broker['identity_sid'], 'broker SID'),
                (identity.binary_path, binary_path, 'binary path'),
                (identity.binary_sha256, python_rows[0].sha256, 'binary digest'),
                (identity.config_path, self.broker['config_path'], 'config path'),
                (identity.command_line_sha256, b.digest(command_line.encode('utf-8')), 'command line'),
                (identity.config_sha256, self._broker_core, 'config core'),
                (identity.binary_security_descriptor_sha256, self._broker_digests['binary'], 'binary DACL'),
                (identity.config_security_descriptor_sha256, self._broker_digests['config'], 'config DACL'),
                (identity.service_security_descriptor_sha256, self._broker_digests['service'], 'service DACL')):
            if actual != expected:
                b.fail('CONFIG_BROKER_IDENTITY',
                       f'broker profile identity {label} differs from the original materialized reality')
        document = {**self._broker_core_document, 'profile_document_sha256': b.digest(trusted_raw)}
        if config_core_sha256(document) != self._broker_core:
            b.fail('CONFIG_BROKER_CYCLE', 'binding the profile digest changed the broker config core')
        raw = b.canonical(document)
        _broker_document(raw)  # identical closed rules to the normal on-file loader
        return raw

    def _compile_receipt_namespace(self, sid):
        """Prove the owner-created receipt namespace and build the CORE publication.

        The four receipt objects were created by this original during apply as
        ordinary owned static nodes: registered before their exclusive birth,
        LABEL/READBACK proven through the retained HANDLE, and sealed to the
        store lane's closed three-ACE model by the shared finish_descriptor pass.
        Every pin consumed here comes from those actual readbacks: the NTFS
        identity pairs, the raw security-descriptor digests, the decoded owners
        and emptiness. The completion is re-validated through the store lane's
        own ReceiptStorePlan contract BEFORE the publication embeds it, the
        ephemeral install-session key is minted once on this configuration, and
        the closed publication document is built from this process's own
        measured pid/birth/image/TokenUser. No caller dict is injected into any
        proof table and no pre-existing object is ever adopted.
        """
        from . import _windows_bootstrap_receipt_provision as rp
        from . import _windows_bootstrap_receipt_authority as ra
        from . import _windows_bootstrap_receipt_store as st
        receipts = self.receipts
        nodes = {}
        for relative, directory in ((receipts["store_dir_relative"], True),
                                    (receipts["store_file_relative"], False),
                                    (receipts["witness_dir_relative"], True),
                                    (receipts["witness_file_relative"], False)):
            node = self.original.nodes.get(relative)
            if node is None or node.image is None or node.image.directory != directory:
                b.fail('CONFIG_RECEIPT_NAMESPACE',
                       'the receipt store/witness namespace requires original owned nodes of the '
                       'approved kind')
            nodes[relative] = node
        if self.backend.names(nodes[receipts["store_dir_relative"]].path) != {receipts["store_file_name"]}:
            b.fail('CONFIG_RECEIPT_NAMESPACE',
                   'the sealed receipt store parent must hold exactly its one ledger object')
        if self.backend.names(nodes[receipts["witness_dir_relative"]].path) != {receipts["witness_file_name"]}:
            b.fail('CONFIG_RECEIPT_NAMESPACE',
                   'the sealed witness namespace must hold exactly its one witness object')
        for relative, kind in ((receipts["store_dir_relative"], "store_parent"),
                               (receipts["store_file_relative"], "store_file"),
                               (receipts["witness_dir_relative"], "witness_parent"),
                               (receipts["witness_file_relative"], "witness_file")):
            rp.check_sealed_sd(nodes[relative].image.raw_sd, kind=kind,
                               daemon_service_sid=sid, actor_user_sid=self.receipt_actor_sid)
        for relative in (receipts["store_file_relative"], receipts["witness_file_relative"]):
            image = nodes[relative].image
            if image.size or image.sha256 != b.digest(b''):
                b.fail('CONFIG_RECEIPT_NAMESPACE',
                       'the provisioned receipt ledger and witness objects must be empty at compile')
        completion = rp.build_store_completion(
            daemon_service_sid=sid, actor_user_sid=self.receipt_actor_sid,
            receipts=receipts, nodes=nodes)
        try:
            st.ReceiptStorePlan.from_provisioning(
                completion, primary_plan_sha256=self.original.intent.sha256, intent_sha256=None)
        except st.ReceiptStoreError as exc:
            raise b.BootstrapError(
                'CONFIG_RECEIPT_STORE_PLAN',
                'the receipt-store completion fails the store lane plan contract') from exc
        ra.provision_bootstrap_receipt_authority(self)
        if self.receipt_identity_api is None:
            b.fail('CONFIG_RECEIPT_IDENTITY_REQUIRED',
                   'the receipt plan requires the owner OS-measurement identity API attached via '
                   '_windows_bootstrap_receipt_provision.attach_receipt_identity_api after prepare '
                   'and before apply; the publication pins a measured pid/birth/image, never an assumed one')
        publication = ra.build_bootstrap_receipt_channel_publication(
            configuration=self, identity_api=self.receipt_identity_api,
            store_completion=completion, pipe_name=receipts["pipe_name"],
            plan_sha256=self.original.intent.sha256, primary_service_sid=sid)
        self._receipt_api_seal = self.receipt_identity_api
        self._receipt_completion = completion
        self._receipt_publication = publication
        self._receipt_core = ra.receipt_channel_core_sha256(publication)
        return publication


def prepare_configuration(original):
    if type(original) is not b.Bootstrap:
        b.fail('CONFIG_ORIGIN', 'exact original Bootstrap required')
    config = _Configuration(original)
    original._configuration = config
    original._original_configuration = config
    config.observe_external()


def _service(original):
    """Same original stopped-service creation/configuration as V1; no start right."""
    api, p = original.backend, original.intent
    manager = api.manager(True)
    original.service = api.create_service(manager, p)
    original.service_image = api.service_image(original.service)
    api.check_initial_service(original.service_image, p)
    for field, value in (("sid_type", 3), ("privileges", tuple(sorted(b.PRIVILEGES))),
                         ("failure_actions", (0, "", "", ())), ("failure_flag", False)):
        before = original.service_image
        api.configure(original.service, field, value)
        actual = api.service_image(original.service)
        if actual != {**before, field: value}:
            b.fail("SCM_READBACK", "original stopped service differs from approved postimage")
        original.service_image = actual
    before = original.service_image
    api.service_security(original.service, api.sd(False, service=True))
    actual = api.service_image(original.service)
    b.check_security(actual['raw_sd'], service=True)
    if {k:v for k,v in actual.items() if k != 'raw_sd'} != {k:v for k,v in before.items() if k != 'raw_sd'}:
        b.fail("SCM_READBACK", "base SCM config changed during DACL setup")
    original.service_image = actual
    original.service_sid = api.lookup_service_sid(p.service_name)


def _copy_prepared_vendor(original, config):
    from . import _windows_worker_bootstrap as worker_bootstrap
    recipe = original.intent.prepared_launch
    if recipe is None:
        return
    for row in recipe.vendor_files:
        original._check_sources_anchors()
        source, source_image = original.vendor_sources[row.source]
        if (source_image.size, source_image.sha256) != (row.size, row.sha256):
            b.fail('PREPARED_VENDOR_SOURCE', 'original pinned vendor source differs from V3 recipe')
        relative, path = row.target, original.intent.destination(row.target)
        node = b._Node(path, relative, None)
        original.nodes[relative] = node  # exact target is retained before the exclusive birth
        if row.role == 'server_config':
            raw = original.backend.read(source, source_image.size)
            if original.backend.image(source, ntpath.join(recipe.vendor_source_root, *row.source.split('/')), False) != source_image:
                b.fail('PREPARED_VENDOR_SOURCE', 'original WebBridge config source drifted during pinned read')
            transformed = worker_bootstrap.loopback_server_config(raw)
            config.native.create_bytes(node, transformed, config.descriptors[False])
            expected_size, expected_hash = len(transformed), b.digest(transformed)
        else:
            node.handle = original.backend.create_file(path, config.descriptors[False], source, row.size)
            expected_size, expected_hash = row.size, row.sha256
        image = original.backend.image(node.handle, path, False)
        if (image.size, image.sha256) != (expected_size, expected_hash) or image.attributes & 0x400 or image.links != 1:
            b.fail('PREPARED_VENDOR_COPY', 'regular target copy/readback differs from its exact original source mapping')
        node.image = image
        config.finish_node(node, False, (expected_size, expected_hash))
        source_path = ntpath.join(recipe.vendor_source_root, *row.source.split('/'))
        config.vendor_target_facts[row.target] = {
            'target_size': image.size, 'target_sha256': image.sha256,
            'target_file_id': [str(image.identity[0]), str(image.identity[1])],
            'source_file_id': [str(source_image.identity[0]), str(source_image.identity[1])],
            'source_security_sha256': b.digest(source_image.raw_sd),
            'target_security_sha256': b.digest(image.raw_sd),
            'source_path': source_path,
            'copy_equal': image.size == source_image.size and image.sha256 == source_image.sha256,
            'fixed_transform': 'webbridge-loopback-v1' if row.role == 'server_config' else None,
        }


def _install_prepared_worker(original, config):
    from . import _windows_worker_bootstrap as worker_bootstrap
    recipe = original.intent.prepared_launch
    if recipe is None:
        return
    original._check_sources_anchors()
    windows_root, system_root = original.backend.system_roots()
    argv = worker_bootstrap.compiler_argv(recipe, original.intent.prefix)
    environment = worker_bootstrap.compiler_environment(recipe, original.intent.prefix, windows_root, system_root)
    cwd = original.intent.destination(recipe.installer_cwd)
    expected = {original.intent.destination(recipe.output_dir): 'directory', cwd: 'directory',
                argv[0]: 'file', argv[-1]: 'file'}
    expected.update({ntpath.join(original.intent.prefix, *path.split('/')): 'file'
                     for path in recipe.classpath})
    for path, kind in expected.items():
        relative = path[len(original.intent.prefix) + 1:].replace('\\', '/')
        node = original.nodes.get(relative)
        if node is None or node.image.directory != (kind == 'directory'):
            b.fail('PREPARED_COMPILER_INPUT', 'fixed compiler path is not an original owned node')
    output_node = original.nodes[recipe.output_dir]
    if original.backend.names(output_node.path):
        b.fail('PREPARED_OUTPUT', 'original protected compiler output directory must be newly empty')
    source_image = original.sources[recipe.worker_source][1]
    classpath_rows = [{"path": path, "size": original.nodes[path].image.size,
                       "sha256": original.nodes[path].image.sha256} for path in recipe.classpath]
    record = worker_bootstrap.CompilerRecord(original.owner, recipe, argv, environment, cwd)
    record.source_sha256 = source_image.sha256
    record.classpath_sha256 = b.digest(b.canonical(classpath_rows))
    record.namespace_before_capture = frozenset(original.nodes)
    # javac maps its own image, the ordered classpath JARs, the Worker source and
    # the staged JDK it loads (jli.dll, server/jvm.dll, lib/modules, jvm.cfg). Any
    # retained handle holding GENERIC_WRITE or DELETE on one of those refuses the
    # child, so each input first hands its writer to a compared read-only runtime
    # pin; restore() takes the fresh DELETE pins before any deletion.
    jdk_root = recipe.compiler.split('/', 1)[0] + '/'
    compiler_inputs = sorted({relative for relative, node in original.nodes.items()
                              if relative.startswith(jdk_root) and not node.image.directory}
                             | set(recipe.classpath) | {recipe.worker_source})
    for relative in compiler_inputs:
        node = original.nodes.get(relative)
        if node is None or node.image.directory:
            b.fail('PREPARED_COMPILER_INPUT', 'fixed compiler input is not an original owned file node')
        original.handoff_compiler_input(node)
    original.backend.start_fixed_compiler(original, record)
    if original.installer_compiler_state != 'EXIT_KNOWN':
        b.fail('COMPILER_EXIT_UNKNOWN', 'original fixed compiler did not reach its observed terminal state')
    original.backend.close_fixed_compiler(record, original)
    worker_bootstrap.clear_runtime_bookkeeping(original, recipe)
    outputs = worker_bootstrap.capture_compiler_outputs(original, config, record)
    compiler_facts = record.public_manifest_record()
    profile_raw = dict(config.resolved.files)[CONFIG_PATHS[0]]
    manifest = worker_bootstrap.manifest_document(plan_sha256=original.intent.sha256,
        recipe=recipe, prefix=original.intent.prefix, profile_sha256=b.digest(profile_raw),
        config_files=config.resolved.files, compiler_record=compiler_facts, outputs=outputs,
        vendor_target_facts=config.vendor_target_facts, original=original)
    manifest_raw = b.canonical(manifest)
    config.seal_launch_manifest(manifest_raw)
    relative = recipe.manifest_path
    node = b._Node(original.intent.destination(relative), relative, None)
    original.nodes[relative] = node  # protected manifest output registered before CreateFile
    config.native.create_bytes(node, manifest_raw, config.final_descriptors[False])
    config.finish_node(node, False, (len(manifest_raw), b.digest(manifest_raw)))
    config.finish_descriptor(node)
    original.backend.complete_fixed_compiler(record, original)
    config.compare_generated_manifest()
    if record.exit_code != 0:
        raise b.BootstrapError('COMPILER_FAILED', 'fixed original javac retired with a nonzero exit code '
                               f'{record.exit_code} (0x{record.exit_code:08x})', owner=original)


def apply_configuration(original):
    if type(original) is not b.Bootstrap:
        b.fail('CONFIG_ORIGIN', 'exact original Bootstrap required')
    original._guard({'PREPARED_READONLY'})
    config = original._configuration
    if type(config) is not _Configuration:
        b.fail("CONFIG_ORIGIN", "original prepared configuration required")
    config.check_original(original)
    try:
        context = original.backend.context()  # exact same fresh original V1 SDK gate
        if not context.get('elevated_admin') or not context.get('can_assign_SYSTEM_owner'):
            b.fail("SYSTEM_OWNER_CONTEXT_REQUIRED", "already capable elevated actor required; no privilege changes")
        config.actor = ('SYSTEM' if context.get('token_user_sid') == b.SY else 'CAPABLE_ELEVATED_ADMIN', dict(context))
        if context.get('token_user_sid') != config.initial_context.get('token_user_sid'):
            b.fail('CONFIG_ACTOR_DRIFT','original actual installer user changed')
        config._check_client(context)
        if config.broker is not None and context.get('token_user_sid') != b.SY:
            b.fail('CONFIG_BROKER_ACTOR', 'broker companion provisioning requires the actual SYSTEM '
                   'installer actor; a capable administrator token is not equivalent')
        original._check_sources_anchors()
        config.compare_external()
        if native.host_domains() != config.recipe['host']:
            b.fail("CONFIG_HOST", "host changed before first effect")
        if not original.backend.absent(original.intent.prefix) or not original.backend.service_absent(original.manager, original.intent.service_name):
            b.fail("NAMESPACE_COLLISION", "new namespace changed since original prepare")
    except BaseException as exc:
        if (original.owner.uncertain or any(c.state in {'UNKNOWN','INVOKING'} for c in original.owner.calls)
                or any(h.state in {'UNKNOWN','PENDING'} for h in original.owner.handles)):
            original.state, original.owner.uncertain = 'UNKNOWN', True
        raise b.BootstrapError(getattr(exc,'code','CONFIG_PRE_EFFECT_REFUSED'), str(exc), owner=original) from exc
    original.apply_started, original.state = True, 'APPLYING'
    try:
        for relative in config.directories:
            node = b._Node(original.intent.destination(relative), relative, None)
            original.nodes[relative] = node  # registered before potentially effective creation
            node.handle = original.backend.create_directory(node.path, config.descriptors[True], None)
            config.finish_node(node, True)
        for item in original.intent.files:
            node = b._Node(original.intent.destination(item.path), item.path, None)
            original.nodes[item.path] = node
            node.handle = original.backend.create_file(node.path, config.descriptors[False], original.sources[item.path][0], item.size)
            config.finish_node(node, False, (item.size, item.sha256))
        _copy_prepared_vendor(original, config)
        _service(original)
        config.bind_service_security()
        if config.broker is not None:
            # The daemon's OperationStore target is provisioned here as an empty file under its own
            # closed descriptor.  native.create_bytes() requires nonempty bytes, so this keeps the
            # same original create/label/readback path the other owned nodes use.  Nothing in this
            # unit ever writes broker ledger or store content.
            node = b._Node(original.intent.destination(BROKER_STORE_RELATIVE), BROKER_STORE_RELATIVE, None)
            original.nodes[BROKER_STORE_RELATIVE] = node  # registered before the potentially effective create
            node.handle = original.backend._open(node.path, False, write=True, create=True,
                                                 raw_sd=config.broker_store_descriptor)
            config.finish_node(node, False, (0, b.digest(b'')))
        if config.receipts is not None:
            # The receipt ledger and its witness are ordinary ORIGINAL-owned
            # static nodes: each is registered before its exclusive birth and
            # born under the store lane's sealed descriptor, so finish_node and
            # compile read back the exact object and the standard restore path
            # later deletes only what this owner created. No dict is injected
            # into the runtime-child proof tables and nothing is adopted.
            for relative, key in ((config.receipts["store_file_relative"], "store_file"),
                                  (config.receipts["witness_file_relative"], "witness_file")):
                node = b._Node(original.intent.destination(relative), relative, None)
                original.nodes[relative] = node  # registered before the potentially effective create
                node.handle = original.backend._open(node.path, False, write=True, create=True,
                                                     raw_sd=config.receipt_descriptors[key])
                config.finish_node(node, False, (0, b.digest(b'')))
        for node in original.nodes.values():
            config.finish_descriptor(node)
        if original.intent.prepared_launch is not None:
            config.seal_vendor_copies()
        config.resolved = config.compile(original.service_sid)  # all four frozen before first config write
        config._original_resolved = config.resolved
        config._resolved_bytes = config.resolved.files
        config._resolved_facts = (config.resolved.recipe_sha256, config.resolved.service_sid, config.resolved.root_identity)
        for relative, raw in config.resolved.files:
            config.check_original(original)
            node = b._Node(original.intent.destination(relative), relative, None)
            original.nodes[relative] = node
            config.native.create_bytes(node, raw, config.descriptors[False])
            config.finish_node(node, False, (len(raw), b.digest(raw)))
        _install_prepared_worker(original, config)
        original._compare()
        original.state = 'INSTALLED_STOPPED_START_BLOCKED'
        return {**original.preview(),
                'trusted_profile_materialization': ('STATIC_FIVE_FILES_WITH_PINNED_BROKER'
                                                    if config.broker is not None
                                                    else 'STATIC_FOUR_FILES_ONLY'),
                'static_actor': config.actor[0], 'runtime_qualification': 'NOT_QUALIFIED', 'native_start': 'NOT_RUN'}
    except BaseException as exc:
        if config.pending_ack is not None and original._configuration_ack is config.pending_ack:
            original.state = 'CONFIGURATION_ACK_PENDING'
        elif not original.owner.uncertain and original.installer_compiler_state in {
                'NEVER_STARTED', 'FAILED_NO_CHILD', 'RETIRED'}:
            try:
                original._compare()
                original.state = 'PARTIAL_KNOWN'
            except BaseException:
                original.state, original.owner.uncertain = 'UNKNOWN', True
        else:
            original.state, original.owner.uncertain = 'UNKNOWN', True
        raise b.BootstrapError(getattr(exc, 'code', 'CONFIG_APPLY_UNKNOWN'), str(exc), owner=original) from exc


def acknowledge_configuration(original):
    if type(original) is not b.Bootstrap:
        b.fail('CONFIG_ORIGIN', 'exact original Bootstrap required')
    original._guard({'CONFIGURATION_ACK_PENDING'})
    config = original._configuration
    if type(config) is not _Configuration:
        b.fail('CONFIG_ORIGIN', 'original configuration required')
    config.check_original(original)
    ack = config.pending_ack
    if (type(ack) is not _NodeAck or original._configuration_ack is not ack
            or original.nodes.get(ack.node.relative) is not ack.node or ack.node.handle is not ack.handle
            or len(original.owner.calls) != ack.calls_len or len(original.owner.handles) != ack.handles_len
            or ack.label_call not in config.native.label_calls or ack.label_call.call.state != 'SUCCEEDED'
            or ack.label_call.call.scalar != 0 or ack.label_call.handle is not ack.handle
            or ack.label_call.owner is not original.owner or ack.handle.closed
            or ack.handle.original_value != ack.label_call.value or ack.handle.argument is not ack.label_call.argument
            or ack.label_call.call.fn is not config.native.setter
            or ack.label_call.function is not config.native.setter):
        b.fail('CONFIG_ACK_UNKNOWN', 'only cached original SDK success/postimage metadata may be acknowledged')
    record = ack.label_call
    if bytes(record.storage.raw) != record.raw or record.call.args is not record.arguments or len(record.arguments) != 7:
        b.fail('CONFIG_ACK_UNKNOWN', 'whole original label buffer/arguments/postimage must remain bound')
    base=native.C.addressof(record.storage)
    if record.kind=='LABEL':
        valid=(record.raw == config.labels['directory' if ack.image.directory else 'file']
            and record.call.args[:6] == (record.argument,1,0x10,None,None,None)
            and record.call.args[6].value == base+20 and ack.image == record.before)
    elif record.kind=='DACL':
        offsets=b.decode_sd(record.raw)['offsets']
        valid=(record.raw == config.descriptor_for(ack.node) and record.call.args[:3] == (record.argument,1,0x80000007)
            and tuple(p.value for p in record.call.args[3:6]) == tuple(base+n for n in offsets)
            and record.call.args[6] is None
            and replace(ack.image,raw_sd=b"") == replace(record.before,raw_sd=b"")
            and _same_security_policy(ack.image.raw_sd,record.raw,allow_auto_inherited=True)
            and ack.label == record.before_label)
    else:
        valid=False
    if not valid:
        b.fail('CONFIG_ACK_UNKNOWN','only exact cached LABEL/DACL success and postimage are eligible')
    original._original_handle(ack.handle)  # pure original storage/owner validation; no native query
    native.explicit_label(ack.label, expected=config.recipe['labels']['directory' if ack.image.directory else 'file'])
    # No SDK query, setter, free or close. The caller may compare-and-restore,
    # never replay apply/continue a partially executed installation.
    ack.node.image, ack.node.label = ack.image, ack.label
    config.pending_ack = original._configuration_ack = None
    original.state = 'PARTIAL_KNOWN'
    return {'state': original.state, 'repeated_native_calls': 0, 'native_start': 'NOT_RUN'}


def load_configurations(original):
    if type(original) is not b.Bootstrap:
        b.fail('CONFIG_ORIGIN', 'exact original Bootstrap required')
    original._guard({'RUNTIME_READ_PINNED_START_BLOCKED'})
    config = original._configuration
    if type(config) is not _Configuration or config.loaded:
        b.fail('CONFIG_ORIGIN', 'one original four-loader observation only')
    config.check_original(original)
    if original.backend.context().get('token_user_sid') != b.SY:
        b.fail('SYSTEM_LOADER_CONTEXT_REQUIRED', 'Admin static writing is not genuine SYSTEM private-file consumption')
    original._compare()
    from ._windows_t037 import load_trusted_profile
    from ._host_scoped_provider import HostScopedProvider
    from ._w26_memory_resources import TrustedMemoryResourceConfig
    from ._w26_os_resources import TrustedDiskResourceConfig
    try:
        for (relative, raw), loader, attr in zip(config.resolved.files,
                (load_trusted_profile, HostScopedProvider.load, TrustedMemoryResourceConfig.load, TrustedDiskResourceConfig.load),
                ('source_sha256', 'config_sha256', 'source_sha256', 'source_sha256')):
            call = [loader, original.intent.destination(relative), raw, 'INVOKING', None]
            config.loader_calls.append(call)  # original path/function before potential readonly allocation
            result = loader(call[1])
            call[3], call[4] = 'RETURNED', result
            config.loaded.append(result)  # retain originals even if a later loader refuses
            if getattr(result, attr) != b.digest(raw):
                b.fail('CONFIG_LOADER_SOURCE', 'normal loader source digest differs from frozen original bytes')
        if config.broker is not None:
            # The companion's own closed config loader consumes the same original frozen bytes at the
            # same original destination path, after the four static loaders.  Its returned raw digest
            # must be the frozen digest; a re-encoded file never becomes the observation.
            from ._windows_t037_privileged_broker import load_broker_config
            raw = dict(config.resolved.files)[BROKER_CONFIG_PATH]
            call = [load_broker_config, original.intent.destination(BROKER_CONFIG_PATH), raw,
                    'INVOKING', None]
            config.loader_calls.append(call)
            loaded = load_broker_config(call[1])
            call[3], call[4] = 'RETURNED', loaded
            config.loaded.append(loaded)  # (document, raw_sha256) pair, not a typed object
            if loaded[1] != b.digest(raw):
                b.fail('CONFIG_LOADER_SOURCE',
                       'normal broker config loader digest differs from frozen original bytes')
        original._compare()
    except BaseException as exc:
        config.loader_error = exc
        original.state, original.owner.uncertain = 'UNKNOWN', True
        raise b.BootstrapError(getattr(exc,'code','CONFIG_LOADER_UNKNOWN'), str(exc), owner=original) from exc
    original.loaded_configs = tuple(config.loaded)
    return original.loaded_configs  # no start/RuntimeAck/issuer or cross-process capability


def cross_validate_companion(original, intent):
    """Prove one companion service plan against this same original materialized reality.

    This gate runs before the companion installer's first SCM acquisition.  The plan's
    binary/config/service-SID/command pins must agree with the frozen broker config bytes
    this Bootstrap wrote, with the broker identity inside the frozen trusted profile, and
    with the closed broker config document itself.  A plan that only agrees with the
    primary plan, or an identity authored somewhere else, never reaches CreateServiceW.
    The pipe name/DACL and the live service DACL are deliberately not asserted here: they
    belong to the runtime broker unit, which alone observes them.
    """
    from ._windows_t037 import parse_profile_v4_document
    from ._windows_t037_privileged_broker import config_core_sha256
    if type(original) is not b.Bootstrap or type(original._configuration) is not _Configuration:
        b.fail("COMPANION_BROKER_UNMATERIALIZED", "companion install requires this original Bootstrap")
    config = original._configuration
    config.check_original(original)
    files = {} if config.resolved is None else dict(config.resolved.files)
    if (config.resolved is None or config.broker is None or config._broker_core is None
            or BROKER_CONFIG_PATH not in files):
        b.fail("COMPANION_BROKER_UNMATERIALIZED",
               "this original Bootstrap materialized no pinned broker config")
    broker_raw, trusted_raw = files[BROKER_CONFIG_PATH], files[CONFIG_PATHS[0]]
    if (intent.config_sha256 != b.digest(broker_raw) or intent.config_size != len(broker_raw)
            or ntpath.normcase(intent.config_path)
            != ntpath.normcase(config.broker["config_path"])):
        b.fail("COMPANION_PLAN_BROKER_CONFIG",
               "companion plan config digest/size/path differ from the materialized broker config")
    document = _broker_document(broker_raw)
    if config_core_sha256(document) != config._broker_core:
        b.fail("COMPANION_BROKER_CYCLE", "broker config core is not the digest pinned in the profile")
    profile = parse_profile_v4_document(json.loads(trusted_raw), source_sha256=b.digest(trusted_raw))
    policy = profile.host_resource_profile.windows_isolation
    identity = policy.broker
    if identity is None:
        b.fail("COMPANION_BROKER_UNMATERIALIZED", "frozen trusted profile carries no broker identity")
    if policy.service_sid != intent.primary_service_sid:
        b.fail("COMPANION_PRIMARY_SID_DRIFT",
               "companion plan primary service SID differs from the materialized trusted profile")
    rows = ((identity.service_name, intent.service_name, "companion service name"),
            (identity.service_sid, intent.service_sid, "companion service SID"),
            (identity.service_sid_type, "UNRESTRICTED", "companion service SID type"),
            (identity.service_start_name, b.COMPANION_ACCOUNT, "companion logon account"),
            (identity.binary_path, intent.binary_path, "companion binary path"),
            (identity.binary_sha256, intent.binary_sha256, "companion binary digest"),
            (identity.binary_security_descriptor_sha256, intent.binary_security_sha256,
             "companion binary DACL"),
            (identity.config_path, config.broker["config_path"], "broker config path"),
            (identity.config_security_descriptor_sha256, intent.config_security_sha256,
             "broker config DACL"),
            (identity.config_sha256, config._broker_core, "broker config core"),
            (identity.service_security_descriptor_sha256, intent.service_security_sha256,
             "companion service DACL"),
            (identity.command_line_sha256, b.digest(intent.command_line.encode("utf-8")),
             "companion service command line"))
    for actual, expected, label in rows:
        if actual != expected:
            b.fail("COMPANION_PROFILE_PIN",
                   f"companion plan {label} differs from the materialized trusted profile identity")
    # The companion is one side of the pre-birth admission barrier: the
    # materialized declaration and BOTH services' pinned launch commands must
    # name the same flag and the same owned consumer source, so a companion
    # plan cannot install a service whose start would select a different (or
    # no) barrier path than the declaration the lifecycle will bind.
    admission = config.broker.get("admission")
    if (type(admission) is not dict or admission.get("barrier_flag") != b.ADMISSION_BARRIER_FLAG
            or admission.get("barrier_source_relpath") != b.BARRIER_SOURCE_RELATIVE
            or b.ADMISSION_BARRIER_FLAG not in intent.argv
            or b.ADMISSION_BARRIER_FLAG not in original.intent.argv):
        b.fail("COMPANION_PLAN_BARRIER_DECLARATION",
               "the materialized admission declaration and both services' pinned launch commands "
               "must carry the same barrier flag naming the same owned consumer source")
    for field, expected in (("profile_path", config.broker["profile_path"]),
                            ("store_path", config.broker["store_path"]),
                            ("state_directory", config.broker["state_path"]),
                            ("profile_document_sha256", b.digest(trusted_raw))):
        if document[field] != expected:
            b.fail("COMPANION_BROKER_DOCUMENT",
                   f"broker config {field} differs from the materialized original objects")
    channel = document.get("receipt_channel")
    if (channel is None) != (config._receipt_publication is None):
        b.fail("COMPANION_RECEIPT_BIND",
               "the frozen broker config and this original's compiled receipt-channel state disagree")
    if channel is not None and channel != config._receipt_publication:
        b.fail("COMPANION_RECEIPT_BIND",
               "the frozen broker config receipt-channel document differs from the one this "
               "original owner measured and minted at compile")
    # receipt_channel_core_sha256 is None exactly when this plan published no
    # receipt channel; the lifecycle uses it to decide, explicitly, whether to
    # call ra.bind_companion_receipt_authority on the constructed installer.
    return {"broker_config_sha256": b.digest(broker_raw),
            "broker_config_core_sha256": config._broker_core,
            "trusted_profile_sha256": b.digest(trusted_raw),
            "companion_service_sid": identity.service_sid,
            "primary_service_sid": policy.service_sid,
            "companion_sid_type": b.COMPANION_SID_TYPE,
            "primary_sid_type": b.COMPANION_PRIMARY_SID_TYPE,
            "receipt_channel_core_sha256": config._receipt_core,
            "pipe_and_live_service_acl": "NOT_OBSERVED_BY_THIS_UNIT"}
