"""SOFTWARE_ONLY receipt-channel CORE materialization through the broker config chain.

This exercises the ORIGINAL Bootstrap materialization of a broker-enabled plan
with a Bootstrap receipt namespace: the compile pass measures the owner-created
store/witness objects, mints the install-session key, and embeds the closed
receipt-channel publication as the nested "receipt_channel" field of the frozen
broker config whose core digest the trusted profile pins. The broker unit's
closed loader, the companion cross-validation and the authority binding
rechecks all run against those same frozen bytes. Nothing here is native: the
SDK answers are the sibling materialization fixture's recorded stand-ins, and
no COMSOL, SCM, pipe or process ever runs.
"""
import ctypes as C
import hashlib
import json
import ntpath
import socket
import subprocess

import pytest

from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp import _windows_scm_config_native as n
from comsol_mcp import _windows_scm_config_materialization as m
from comsol_mcp import _windows_bootstrap_receipt_provision as rp
from comsol_mcp import _windows_bootstrap_receipt_store as st
from comsol_mcp import _windows_bootstrap_receipt_authority as ra
from comsol_mcp import _windows_t037_privileged_broker as pb
from comsol_mcp._w26_os_resources import WINDOWS_HOST_BROKER_SCHEMA
from tests.test_windows_host_bootstrap import PREFIX, SERVICE_SID, policy_sd
from tests.test_windows_scm_config_materialization import ConfigWindows, recipe_doc

HOST = {'hostname': 'SOFTWARE-fixture', 'machine_fingerprint_sha256': 'e' * 64}
BROKER_SERVICE = "ComsolMCP_broker_fixture"
PIPE_PREFIX = chr(92) * 2 + "." + chr(92) + "pipe" + chr(92)
BROKER_PIPE = PIPE_PREFIX + "comsol-mcp-broker-fixture"
RECEIPT_PIPE = PIPE_PREFIX + "comsol-mcp-receipts-fixture"
OWNER_PID = 4242
OWNER_FILETIME = 116_444_736_100_000_123  # raw 100ns FILETIME after the 1601 epoch


@pytest.fixture(autouse=True)
def no_native(monkeypatch):
    def refused(*args, **kwargs):
        pytest.fail('SOFTWARE_ONLY: actual SDK/process/network prohibited')
    monkeypatch.setattr(C, 'WinDLL', refused, raising=False)
    monkeypatch.setattr(subprocess, 'Popen', refused)
    monkeypatch.setattr(subprocess, 'run', refused)
    monkeypatch.setattr(socket, 'create_connection', refused)
    monkeypatch.setattr(b, '_retained', [])
    monkeypatch.setattr(n, 'host_domains', lambda: dict(HOST))


def broker_sid_for(service_name):
    """The same deterministic NT SERVICE SID derivation the profile validator uses."""
    digest = hashlib.sha1(service_name.upper().encode("utf-16le"),
                          usedforsecurity=False).digest()
    return "S-1-5-80-" + "-".join(
        str(int.from_bytes(digest[index:index + 4], "little"))
        for index in range(0, len(digest), 4))


def broker_receipt_doc(*, receipts=True):
    doc, source, server = recipe_doc()
    argv = b.service_argv(PREFIX, doc['service_name'], version=2, admission_barrier=True)
    doc['service_argv'], doc['quoted_command_line'] = list(argv), subprocess.list2cmdline(argv)
    trusted = doc['provisioning']['templates'][m.CONFIG_PATHS[0]]
    for image in trusted['host_resource_profile']['launch_images']:
        if image['role'] == 'launcher':
            image['argv_sha256'] = b.digest(b.canonical(list(argv)))
    # The barrier consumer source must be one byte-pinned approved inventory
    # object, exactly as validate_recipe requires for a broker plan.
    barrier_relative = b.BARRIER_SOURCE_RELATIVE
    source[barrier_relative] = b"# SOFTWARE_ONLY barrier consumer fixture\n"
    doc['files'].append(dict(path=barrier_relative, size=len(source[barrier_relative]),
                             sha256=b.digest(source[barrier_relative]), role='runtime'))
    python_row = next(f for f in doc['files'] if f['role'] == 'python')
    binary_path = ntpath.join(PREFIX, *python_row['path'].split('/'))
    config_path = ntpath.join(PREFIX, 'profiles', 'broker-config.json')
    command_line = subprocess.list2cmdline(
        [binary_path, '-B', '-I', '-m', pb.BROKER_MODULE_ARGUMENT, config_path,
         b.ADMISSION_BARRIER_FLAG])
    trusted['host_resource_profile']['windows_isolation']['broker'] = {
        "schema": WINDOWS_HOST_BROKER_SCHEMA,
        "service_name": BROKER_SERVICE,
        "service_start_name": "LocalSystem",
        "service_sid": broker_sid_for(BROKER_SERVICE),
        "service_sid_type": "UNRESTRICTED",
        "binary_path": binary_path,
        "binary_sha256": python_row['sha256'],
        "binary_security_descriptor_sha256": m._slot('broker_binary_descriptor_sha256'),
        "command_line_sha256": b.digest(command_line.encode('utf-8')),
        "config_path": config_path,
        "config_sha256": m._slot('broker_config_core_sha256'),
        "config_security_descriptor_sha256": m._slot('broker_config_descriptor_sha256'),
        "service_security_descriptor_sha256": m._slot('broker_service_descriptor_sha256'),
        "pipe_name": BROKER_PIPE,
        "pipe_security_descriptor_sha256": "7" * 64}
    owned = ['broker-state']
    if receipts:
        owned += ['receipts', 'witness']
        doc['provisioning']['receipts'] = {
            "schema": rp.RECEIPT_RECIPE_SCHEMA,
            "store_directory_relative": "receipts", "store_file_name": "ledger.jsonl",
            "witness_directory_relative": "witness", "witness_file_name": "witness.json",
            "pipe_name": RECEIPT_PIPE}
    doc['provisioning']['broker'] = {"schema": m.BROKER_RECIPE_SCHEMA,
                                     "state_directory_relative": "broker-state"}
    doc['provisioning']['owned_directories'] += owned
    return doc, source, server


class OwnerIdentity:
    """Stand-in for the SAME native identity API the receipt channel measures with."""

    def __init__(self, image_path):
        self.image_path = image_path

    def current_process_id(self):
        return OWNER_PID

    def process_identity(self, pid):
        return {"pid": pid, "image_path": self.image_path, "token_user_sid": b.SY,
                "session_id": 0,
                "creation_filetime_100ns": OWNER_FILETIME,
                "creation_filetime_hex": format(OWNER_FILETIME, "016x"),
                "creation_epoch_ms":
                    (OWNER_FILETIME - pb.FILETIME_EPOCH_100NS) // 10_000}

    def file_sha256(self, path):
        return "c" * 64

    def file_security_sha256(self, path):
        return "d" * 64


class BrokerConfigWindows(ConfigWindows):
    """Config fixture plus the runtime-mutable pin class a broker/receipt plan needs.

    The broker state directory and the receipt store/witness objects are the
    runtime-mutable class, so a handoff takes the production READ|WRITE-share
    pin for them; the sibling config fixture only models the static pins.
    """
    runtime_node_mutable = b._Windows.runtime_node_mutable


class CollapsingBrokerConfigWindows(BrokerConfigWindows):
    """Simulate NTFS retaining one of two identical SYSTEM ACEs."""

    @staticmethod
    def collapse(raw):
        decoded = b.decode_sd(raw)
        rows = tuple(decoded['aces'])
        duplicates = {row for row in rows if rows.count(row) > 1}
        if not duplicates or any(row[3].casefold() != st.LOCAL_SYSTEM_SID for row in duplicates):
            return raw
        return policy_sd(decoded['owner'], decoded['group'], list(dict.fromkeys(rows)),
                         control=decoded['control'])

    def add(self, path, directory, data=b'', sd=None):
        return super().add(path, directory, data, None if sd is None else self.collapse(sd))

    def _security(self, *args):
        result = super()._security(*args)
        if len(args) == 7 and args[2] == 0x80000007:
            row = self.tree[self.target(args[0])]
            row['sd'] = self.collapse(row['sd'])
        return result


def installed_broker(*, receipts=True, attach_owner=True):
    doc, source, server = broker_receipt_doc(receipts=receipts)
    backend = BrokerConfigWindows(source, server)
    original = b.Bootstrap(b.parse_plan(b.canonical(doc)), backend, seal=b._TEST_SEAL)
    original.prepare()
    if receipts and attach_owner:
        python_row = next(f for f in doc['files'] if f['role'] == 'python')
        rp.attach_receipt_identity_api(
            original, OwnerIdentity(ntpath.join(PREFIX, *python_row['path'].split('/'))))
    result = original.apply(approved_plan_sha256=original.intent.sha256)
    assert result['runtime_qualification'] == 'NOT_QUALIFIED'
    assert original.state == 'INSTALLED_STOPPED_START_BLOCKED'
    return original, backend


def test_bootstrap_apply_accepts_collapsed_receipt_readbacks_only():
    doc, source, server = broker_receipt_doc()
    backend = CollapsingBrokerConfigWindows(source, server)
    original = b.Bootstrap(b.parse_plan(b.canonical(doc)), backend, seal=b._TEST_SEAL)
    original.prepare()
    python_row = next(f for f in doc['files'] if f['role'] == 'python')
    rp.attach_receipt_identity_api(
        original, OwnerIdentity(ntpath.join(PREFIX, *python_row['path'].split('/'))))
    result = original.apply(approved_plan_sha256=original.intent.sha256)
    assert result['runtime_qualification'] == 'NOT_QUALIFIED'
    config = original._configuration
    assert config is not None
    for key, count in (("store_dir_relative", 2), ("store_file_relative", 2),
                       ("witness_dir_relative", 3), ("witness_file_relative", 3)):
        image = original.nodes[config.receipts[key]].image
        assert len(b.decode_sd(image.raw_sd)['aces']) == count
    collapsed = original.nodes[config.receipts['store_file_relative']].image.raw_sd
    expected = config.receipt_descriptors['store_file']
    assert not m._same_security_policy(collapsed, expected, allow_auto_inherited=True)
    assert m._same_security_policy(collapsed, expected, allow_auto_inherited=True,
                                   receipt_actor_sid=b.SY)
    assert not m._same_security_policy(collapsed, expected, allow_auto_inherited=True,
                                       receipt_actor_sid='S-1-5-21-1-2-3-1001')
    sd = b.decode_sd(collapsed)
    for owner, group, control in ((b.BA, sd['group'], sd['control']),
                                  (sd['owner'], b.SY, sd['control']),
                                  (sd['owner'], sd['group'], sd['control'] & ~0x1000)):
        hostile = policy_sd(owner, group, sd['aces'], control=control)
        assert not m._same_security_policy(hostile, expected, allow_auto_inherited=True,
                                           receipt_actor_sid=b.SY)


def frozen_pair(original):
    files = dict(original._configuration.resolved.files)
    return files[m.BROKER_CONFIG_PATH], files[m.CONFIG_PATHS[0]]


def companion_doc(original, *, primary_service_sid=SERVICE_SID, config_raw=None):
    """A closed companion (broker) plan bound to this original's frozen bytes."""
    broker_raw, trusted_raw = frozen_pair(original)
    identity = json.loads(trusted_raw.decode())['host_resource_profile']['windows_isolation']['broker']
    python_row = next(f for f in original.intent.files if f.role == 'python')
    argv = [identity['binary_path'], '-B', '-I', '-m', pb.BROKER_MODULE_ARGUMENT,
            identity['config_path'], b.ADMISSION_BARRIER_FLAG]
    raw = broker_raw if config_raw is None else config_raw
    return {"schema": b.COMPANION_INTENT_SCHEMA, "service_name": BROKER_SERVICE,
            "display_name": "Comsol MCP broker",
            "primary_service_name": original.intent.service_name,
            "primary_service_sid": primary_service_sid, "service_sid": identity['service_sid'],
            "binary_relative": python_row.path, "config_relative": m.BROKER_CONFIG_PATH,
            "argv": argv, "quoted_command_line": subprocess.list2cmdline(argv), "start_type": 3,
            "service_sid_type": b.COMPANION_SID_TYPE, "binary_sha256": python_row.sha256,
            "binary_size": python_row.size,
            "binary_security_sha256": identity['binary_security_descriptor_sha256'],
            "config_sha256": b.digest(raw), "config_size": len(raw),
            "config_security_sha256": identity['config_security_descriptor_sha256'],
            "service_security_sha256": identity['service_security_descriptor_sha256']}


def test_parse_plan_refuses_a_receipt_recipe_the_broker_unit_cannot_publish(monkeypatch):
    # The receipt plan exists only beside a broker config CORE that carries the
    # nested field: with the broker unit still on the old closed set, the plan
    # never parses and no half-pinned publication can exist.
    monkeypatch.setattr(pb, "CONFIG_CLOSED_FIELDS", pb.CONFIG_REQUIRED_FIELDS)
    monkeypatch.setattr(pb, "CONFIG_CORE_FIELDS",
                        tuple(name for name in pb.CONFIG_REQUIRED_FIELDS
                              if name != "profile_document_sha256"))
    doc, _, _ = broker_receipt_doc()
    with pytest.raises(b.BootstrapError) as refused:
        b.parse_plan(b.canonical(doc))
    assert refused.value.code == 'CONFIG_RECEIPT_PUBLISH_UNSUPPORTED'


def test_receipt_plan_refuses_attach_of_no_identity_api_late(monkeypatch):
    doc, source, server = broker_receipt_doc()
    backend = BrokerConfigWindows(source, server)
    original = b.Bootstrap(b.parse_plan(b.canonical(doc)), backend, seal=b._TEST_SEAL)
    original.prepare()
    with pytest.raises(b.BootstrapError) as refused:
        original.apply(approved_plan_sha256=original.intent.sha256)
    assert refused.value.code == 'CONFIG_RECEIPT_IDENTITY_REQUIRED'
    # No publication was minted and nothing was created before the refusal:
    # restore returns the tree to its staged state.
    assert original._configuration._receipt_publication is None


def test_broker_plan_without_a_receipt_namespace_freezes_the_seven_field_config():
    original, _ = installed_broker(receipts=False)
    config = original._configuration
    assert config.broker is not None and config.receipts is None
    assert config._receipt_publication is None and config._receipt_core is None
    broker_raw, trusted_raw = frozen_pair(original)
    document = json.loads(broker_raw.decode())
    assert pb.CONFIG_OPTIONAL_FIELDS[0] not in document
    assert pb.config_core_sha256(document) == config._broker_core
    profile = json.loads(trusted_raw.decode())
    assert (profile['host_resource_profile']['windows_isolation']['broker']['config_sha256']
            == config._broker_core)


def test_receipt_plan_freezes_the_nested_publication_into_the_broker_core():
    original, _ = installed_broker()
    config = original._configuration
    broker_raw, trusted_raw = frozen_pair(original)
    document = json.loads(broker_raw.decode())
    nested = document["receipt_channel"]
    assert nested == config._receipt_publication
    assert ra.receipt_channel_core_sha256(nested) == config._receipt_core

    # The nested publication is INSIDE the profile-pinned core: the same
    # loader a broker process uses re-derives the pinned digest from the
    # frozen bytes, and any re-pointed nested fact breaks the pin.
    profile = json.loads(trusted_raw.decode())
    identity = profile['host_resource_profile']['windows_isolation']['broker']
    assert identity['config_sha256'] == config._broker_core
    assert pb.config_core_sha256(document) == identity['config_sha256']
    for field, value in (("verification_key_hex", "9" * 64),
                         ("store_path", nested["store_path"] + "-moved"),
                         ("installer_pid", nested["installer_pid"] + 1)):
        moved = {**document, "receipt_channel": {**nested, field: value}}
        assert pb.config_core_sha256(moved) != config._broker_core, field
    without = {key: value for key, value in document.items() if key != "receipt_channel"}
    assert pb.config_core_sha256(without) != config._broker_core

    # Cycle fence: the publication carries no profile digest, no config digest
    # and no companion intent digest -- only the primary plan digest, which is
    # computed independently of every frozen config byte.
    for cycle_field in ("profile_document_sha256", "config_sha256",
                        "companion_intent_sha256", "intent_sha256"):
        assert cycle_field not in nested
    assert nested["expected_plan_sha256"] == original.intent.sha256

    # Every pin comes from this owner's own measurements and objects: the
    # measured process identity, the measured TokenUser, and this installation's
    # actual LookupAccountNameW result for the primary service.
    assert nested["installer_pid"] == OWNER_PID
    assert nested["installer_birth_filetime_hex"] == format(OWNER_FILETIME, "016x")
    assert nested["actor_user_sid"] == b.SY.casefold()
    assert nested["primary_service_sid"] == SERVICE_SID.casefold()
    assert nested["verification_key_hex"] == config._receipt_authority.public_key.hex()

    # The four receipt objects joined the ORIGINAL owned namespace and the
    # runtime-mutable class the same way the OperationStore target did.
    for key, kind in (("store_dir_relative", "directory"), ("store_file_relative", "file"),
                      ("witness_dir_relative", "directory"), ("witness_file_relative", "file")):
        assert config.receipts[key] in config.expected_namespace
        assert config.runtime_mutable[config.receipts[key]] == {"kind": kind, "children": {}}

    # The normal on-file loader the broker process later uses accepts exactly
    # these frozen bytes and returns the frozen raw digest.
    import pathlib
    import tempfile
    root = pathlib.Path(tempfile.mkdtemp(prefix="receipt_frozen_"))
    path = root / "broker.json"
    path.write_bytes(broker_raw)
    loaded, raw_sha = pb.load_broker_config(str(path))
    assert loaded == document and raw_sha == b.digest(broker_raw)


class LoadedConfig:
    """Digest-faithful stand-in result for one of the four static config loaders."""

    def __init__(self, raw):
        self.source_sha256 = self.config_sha256 = b.digest(raw)


def loader_chain_seam(monkeypatch, backend, broker_path, *, reencode_broker=False):
    """Stand in for the OS read seam and the four static loaders, keep the broker parser real.

    Only fixed OS exports are software here: the fake install tree lives in the
    backend fixture, so a pinned destination path is served from that tree the
    way the sibling loader fixtures serve CreateFileW.  The broker config read
    then goes through the REAL closed broker parser plus its REAL frozen-digest
    comparison.  The four static loaders are that lane's own covered path
    (tests/test_windows_scm_config_materialization.py drives them for real) and
    are digest-exact stand-ins here so the chain reaches the broker branch.
    """
    import builtins
    import io
    import json
    from comsol_mcp import _host_scoped_provider as provider
    from comsol_mcp import _w26_memory_resources as memory
    from comsol_mcp import _w26_os_resources as resources
    from comsol_mcp import _windows_t037 as win

    tree = {ntpath.normcase(path): row for path, row in backend.tree.items()}
    wanted = ntpath.normcase(broker_path)
    reads = []
    real_open = builtins.open

    def fake_open(path, mode='r', *args, **kwargs):
        key = ntpath.normcase(path) if isinstance(path, str) else None
        if key != wanted:
            return real_open(path, mode, *args, **kwargs)
        assert mode == 'rb', 'the broker config loader must read bytes'
        reads.append(path)
        raw = tree[key]['data']
        if reencode_broker:
            raw = json.dumps(json.loads(raw), indent=2).encode('utf-8')
        return io.BytesIO(raw)

    monkeypatch.setattr(builtins, 'open', fake_open)

    def static_loader(path):
        return LoadedConfig(tree[ntpath.normcase(path)]['data'])

    monkeypatch.setattr(win, 'load_trusted_profile', static_loader)
    monkeypatch.setattr(provider.HostScopedProvider, 'load', static_loader)
    monkeypatch.setattr(memory.TrustedMemoryResourceConfig, 'load', static_loader)
    monkeypatch.setattr(resources.TrustedDiskResourceConfig, 'load', static_loader)
    return reads


def test_normal_loader_chain_consumes_the_frozen_broker_bytes(monkeypatch):
    """The broker config joins the same pinned five-loader observation as the static four."""
    original, backend = installed_broker()
    original.handoff_runtime()
    destination = original.intent.destination(m.BROKER_CONFIG_PATH)
    reads = loader_chain_seam(monkeypatch, backend, destination)
    loaded = m.load_configurations(original)
    assert len(loaded) == 5 and original.loaded_configs is loaded
    document, raw_sha = loaded[-1]
    frozen = dict(original._configuration.resolved.files)[m.BROKER_CONFIG_PATH]
    assert document['receipt_channel'] == original._configuration._receipt_publication
    assert raw_sha == b.digest(frozen)
    calls = original._configuration.loader_calls
    assert len(calls) == 5 and all(call[3] == 'RETURNED' for call in calls)
    assert calls[-1][0] is pb.load_broker_config and calls[-1][1] == destination
    assert reads == [destination]


def test_loader_chain_refuses_a_reencoded_broker_config_at_the_pinned_path(monkeypatch):
    """Same content, different bytes: a re-encoded read never becomes the observation."""
    original, backend = installed_broker()
    original.handoff_runtime()
    destination = original.intent.destination(m.BROKER_CONFIG_PATH)
    reads = loader_chain_seam(monkeypatch, backend, destination, reencode_broker=True)
    with pytest.raises(b.BootstrapError) as refused:
        m.load_configurations(original)
    assert refused.value.code == 'CONFIG_LOADER_SOURCE'
    assert reads == [destination]
    calls = original._configuration.loader_calls
    assert len(calls) == 5 and calls[-1][3] == 'RETURNED'
    assert original._configuration.loaded[-1][1] != b.digest(
        dict(original._configuration.resolved.files)[m.BROKER_CONFIG_PATH])
    assert original.loaded_configs is None and original.state == 'UNKNOWN'


def test_cross_validate_companion_binds_the_exact_frozen_companion():
    original, backend = installed_broker()
    config = original._configuration
    broker_raw = frozen_pair(original)[0]
    intent = b.parse_companion_plan(b.canonical(companion_doc(original)), original.intent)
    binding = m.cross_validate_companion(original, intent)
    assert binding["receipt_channel_core_sha256"] == config._receipt_core
    assert binding["broker_config_core_sha256"] == config._broker_core
    assert binding["broker_config_sha256"] == b.digest(broker_raw)

    for label, change in (("config digest", {"config_sha256": "0" * 64}),
                          ("config size", {"config_size": len(broker_raw) + 1}),
                          ("primary SID", {"primary_service_sid": "S-1-5-80-5-4-3-2-1"})):
        hostile = b.parse_companion_plan(
            b.canonical({**companion_doc(original), **change}), original.intent)
        with pytest.raises(b.BootstrapError) as refused:
            m.cross_validate_companion(original, hostile)
        assert refused.value.code in ("COMPANION_PLAN_BROKER_CONFIG",
                                      "COMPANION_PRIMARY_SID_DRIFT"), label


def companion_installer(original, backend, **doc_changes):
    """The real CompanionServiceInstaller type under this original's exact plan."""
    intent = b.parse_companion_plan(
        b.canonical(companion_doc(original, **doc_changes)), original.intent)
    return b.CompanionServiceInstaller(intent, original.intent, backend, seal=b._TEST_SEAL)


def test_bind_companion_revalidates_key_publication_and_frozen_bytes():
    from comsol_mcp import _windows_bootstrap_companion_receipts as rcpts
    original, backend = installed_broker()
    config = original._configuration
    installer = companion_installer(original, backend)
    binding = ra.bind_companion_receipt_authority(original, installer)
    assert binding["receipt_channel_core_sha256"] == config._receipt_core
    assert binding["verification_key_sha256"] == config._receipt_authority.public_key_sha256
    # The key that bound the companion is exactly the key the publication and
    # the companion-receipts lane both now hold.
    assert installer._receipt_signing is config._receipt_authority

    # A swapped signing half never rides the pinned CORE.
    config._receipt_authority = rcpts.mint_receipt_signing_authority()
    with pytest.raises(ra.ReceiptAuthorityError) as refused:
        ra.bind_companion_receipt_authority(original, companion_installer(original, backend))
    assert refused.value.code == "RECEIPT_AUTHORITY_KEY_MISMATCH"
    config._receipt_authority = installer._receipt_signing

    # A retained publication that no longer hashes to the compiled CORE is a
    # post-compile memory edit: refuse before binding.
    original_publication = config._receipt_publication
    config._receipt_publication = {**original_publication, "installer_pid": OWNER_PID + 7}
    with pytest.raises(ra.ReceiptAuthorityError) as refused:
        ra.bind_companion_receipt_authority(original, companion_installer(original, backend))
    assert refused.value.code == "RECEIPT_AUTHORITY_CORE_MISMATCH"
    config._receipt_publication = original_publication

    # The digest bound INTO the frozen broker config core must still reproduce
    # from the frozen bytes themselves.
    original_core = config._broker_core
    config._broker_core = "1" * 64
    with pytest.raises(ra.ReceiptAuthorityError) as refused:
        ra.bind_companion_receipt_authority(original, companion_installer(original, backend))
    assert refused.value.code == "RECEIPT_AUTHORITY_BROKER_CORE_MISMATCH"
    config._broker_core = original_core

    # A companion under a different SID3 is not the exact companion.
    with pytest.raises(ra.ReceiptAuthorityError) as refused:
        ra.bind_companion_receipt_authority(
            original,
            companion_installer(original, backend,
                                primary_service_sid="S-1-5-80-5-4-3-2-1"))
    assert refused.value.code == "RECEIPT_AUTHORITY_COMPANION_BIND"


def test_receipt_bind_refuses_for_a_receipt_less_original():
    original, backend = installed_broker(receipts=False)
    # A receipt-less original has no pinned publication and no key: binding is
    # refused here and that install stays on the honest BLOCKED path.
    installer = companion_installer(original, backend)
    with pytest.raises(ra.ReceiptAuthorityError) as refused:
        ra.bind_companion_receipt_authority(original, installer)
    assert refused.value.code == "RECEIPT_AUTHORITY_UNPINNED"


BS = chr(92)
BAD_PIPES = [
    "",
    BS * 2 + ".",
    BS * 2 + "." + BS + "pipe",
    BS + "." + BS + "pipe" + BS + "comsol-mcp-receipts",
    BS * 2 + "." + BS + "PIPE" + BS + "comsol-mcp-receipts",
    BS * 2 + "localhost" + BS + "pipe" + BS + "comsol-mcp-receipts",
    PIPE_PREFIX + "comsol mcp receipts",
    PIPE_PREFIX + "comsol-mcp-receipts;drop",
    PIPE_PREFIX + "a" * 201,
]
BAD_NAMES = ["", "..", ".", "a" * 256, "ledger" + BS + "ledger.jsonl",
             "nested/ledger.jsonl", "ledger.jsonl/x"]


def _receipt_args(*, pipe_name=None, file_name=None):
    """The exact production argument set for one receipt recipe section."""
    doc, _, _ = broker_receipt_doc()
    section = dict(doc['provisioning']['receipts'])
    if pipe_name is not None:
        section['pipe_name'] = pipe_name
    if file_name is not None:
        section['store_file_name'] = file_name
    intent = b.parse_plan(b.canonical(doc))
    identity = doc['provisioning']['templates'][m.CONFIG_PATHS[0]][
        'host_resource_profile']['windows_isolation']['broker']
    return section, dict(prefix=intent.prefix, files=intent.files,
                         directories=doc['provisioning']['owned_directories'],
                         broker_section=doc['provisioning']['broker'], broker_identity=identity)


def test_receipt_recipe_resolves_the_pinned_local_pipe_namespace():
    section, kwargs = _receipt_args()
    resolved = rp.resolve_receipt_intent(section, **kwargs)
    assert rp.broker_core_publishes_receipt() is True
    assert resolved['pipe_name'] == RECEIPT_PIPE
    assert resolved['store_dir_path'] == ntpath.join(PREFIX, 'receipts')
    assert resolved['store_path'] == ntpath.join(PREFIX, 'receipts', 'ledger.jsonl')
    assert resolved['witness_dir_path'] == ntpath.join(PREFIX, 'witness')
    assert resolved['witness_path'] == ntpath.join(PREFIX, 'witness', 'witness.json')


@pytest.mark.parametrize('pipe_name', BAD_PIPES)
def test_receipt_recipe_refuses_anything_that_is_not_a_local_named_pipe(pipe_name):
    section, kwargs = _receipt_args(pipe_name=pipe_name)
    with pytest.raises(b.BootstrapError) as refused:
        rp.resolve_receipt_intent(section, **kwargs)
    assert refused.value.code == 'CONFIG_RECEIPT'
    assert 'local named pipe' in str(refused.value)


@pytest.mark.parametrize('file_name', BAD_NAMES)
def test_receipt_recipe_refuses_a_ledger_name_that_is_not_one_clean_nt_name(file_name):
    section, kwargs = _receipt_args(file_name=file_name)
    with pytest.raises(b.BootstrapError) as refused:
        rp.resolve_receipt_intent(section, **kwargs)
    assert refused.value.code == 'CONFIG_RECEIPT'
    assert 'clean single NT names' in str(refused.value)


def test_receipt_recipe_refuses_the_brokers_own_pipe_name():
    section, kwargs = _receipt_args()
    assert rp.resolve_receipt_intent(section, **kwargs)['pipe_name'] == RECEIPT_PIPE
    section['pipe_name'] = kwargs['broker_identity']['pipe_name']
    with pytest.raises(b.BootstrapError) as refused:
        rp.resolve_receipt_intent(section, **kwargs)
    assert refused.value.code == 'CONFIG_RECEIPT'
    assert 'distinct pipes' in str(refused.value)


@pytest.mark.parametrize('kind', list(rp._SEALED_KINDS))
def test_sealed_receipt_descriptors_pack_and_read_back_their_own_model(kind):
    """Store-lane SDDL rows must pack into real SD bytes and decode back intact.

    The sealed-row parser reports casefolded SIDs while the SD packer only
    accepts canonical upper-case text, so a normalization slip here either
    crashes the packer or yields a descriptor that no longer matches its model.
    """
    raws = rp.sealed_raw_sds(daemon_service_sid=SERVICE_SID, actor_user_sid=b.SY)
    assert set(raws) == set(rp._SEALED_KINDS)
    raw = raws[kind]
    decoded = b.decode_sd(raw)
    rows = st.expected_ace_rows(
        rp.sealed_sddl(kind, daemon_service_sid=SERVICE_SID, actor_user_sid=b.SY))
    assert st._normalized_ace_rows(decoded['aces']) == rows
    assert decoded['owner'].casefold() == rp.sealed_owners(kind, b.SY)
    assert decoded['control'] & 0x1000
    rp.check_sealed_sd(raw, kind=kind, daemon_service_sid=SERVICE_SID, actor_user_sid=b.SY)


@pytest.mark.parametrize('observed,claimed', [('witness_file', 'store_file'),
                                              ('store_parent', 'witness_parent')])
def test_sealed_receipt_check_refuses_a_descriptor_from_another_sealed_role(observed, claimed):
    """One sealed role's DACL never satisfies another role's pin."""
    raws = rp.sealed_raw_sds(daemon_service_sid=SERVICE_SID, actor_user_sid=b.SY)
    with pytest.raises(b.BootstrapError) as refused:
        rp.check_sealed_sd(raws[observed], kind=claimed, daemon_service_sid=SERVICE_SID,
                           actor_user_sid=b.SY)
    assert refused.value.code == 'CONFIG_RECEIPT_SECURITY'

def test_broker_config_projection_refuses_a_duplicated_nested_key():
    """One config text must describe exactly one document, here and in the broker."""
    original, _ = installed_broker()
    broker_raw = frozen_pair(original)[0]
    text_bytes = broker_raw
    fragment = b',"receipt_channel":' + b.canonical(original._configuration._receipt_publication)
    assert text_bytes.count(fragment) == 1 and text_bytes.endswith(b'}')
    duplicated = text_bytes[:-1] + fragment + b'}'
    assert duplicated.count(b'"receipt_channel"') == 2
    with pytest.raises(b.BootstrapError) as refused:
        m._broker_document(duplicated)
    assert refused.value.code == 'CONFIG_BROKER_DOCUMENT'
    with pytest.raises(pb.WindowsBrokerError):
        pb.strict_json_document(duplicated.decode(), what='broker config',
                               code='HOST_BROKER_CONFIG_INVALID')
    # The untouched frozen bytes still parse in both lanes.
    assert m._broker_document(broker_raw)['receipt_channel'] == (
        original._configuration._receipt_publication)
