"""SOFTWARE_ONLY pinned broker companion config inside the original V2/V3 model.

This unit generates the fifth (broker) configuration inside the closed original-Bootstrap
namespace, pins it cycle-free in the frozen trusted profile, provisions the claim-ledger
directory plus the empty OperationStore target under closed DACLs, and then installs and
restores the companion service against those SAME bytes.  No host SDK call, no plan of
this host, no service start and no native acceptance.

The provisioned store and ledger directory form the original-owner registered runtime-
mutable class: their object identity, parent, LABEL and security descriptor stay pinned
through install -> handoff -> companion install -> restore, while the store's bytes and
the broker journal's ledger children become runtime-owned after the handoff.  A ledger
child may be cleaned only when this Bootstrap itself created it through the audited
provision_runtime_child path (creation, observation and deletion all name the same
object); a present child without that proof is preserved and restore refuses.  SQLite
WAL sidecars and unlisted children still refuse restore and are preserved.  The full
live-run / known-safe-stop / restore closure and its refusal paths are evidenced in
test_windows_bootstrap_broker_runtime.py; nothing here claims native acceptance.
"""
from __future__ import annotations

import ctypes as C
import hashlib
import json
import ntpath
import socket
import subprocess

import pytest

from comsol_mcp import _windows_host_bootstrap as b
from comsol_mcp import _windows_scm_config_materialization as m
from comsol_mcp import _windows_scm_config_native as n
from comsol_mcp._windows_t037_native import canonical_security_descriptor_sha256
from comsol_mcp._windows_t037_privileged_broker import (
    BROKER_MODULE_ARGUMENT, CONFIG_SCHEMA as BROKER_CONFIG_SCHEMA, config_core_sha256)
from tests.test_windows_host_bootstrap import PREFIX, SERVICE_SID
from tests.test_windows_host_bootstrap_companion import DualFake
from tests.test_windows_scm_config_materialization import ConfigWindows, HOST, recipe_doc

BROKER_SERVICE = "ComsolMCP_broker"
BROKER_PIPE = '\\\\.\\pipe\\ComsolMCP-broker-fixture'

# One owned inventory object carrying the barrier consumer's bytes.  SOFTWARE_ONLY
# fixture content: the real consumer ships in comsol_mcp/_windows_service_admission.py.
BARRIER_BYTES = b'SOFTWARE_ONLY admission barrier consumer fixture'


def derived_broker_sid(name):
    """Same per-service SID derivation the trusted profile parser re-derives."""
    digest = hashlib.sha1(name.upper().encode("utf-16le"), usedforsecurity=False).digest()
    return "S-1-5-80-" + "-".join(str(int.from_bytes(digest[i:i + 4], "little"))
                                  for i in range(0, len(digest), 4))


BROKER_SID = derived_broker_sid(BROKER_SERVICE)


@pytest.fixture(autouse=True)
def no_native(monkeypatch):
    def refused(*args, **kwargs):
        pytest.fail("SOFTWARE_ONLY: actual SDK/process/network prohibited")
    monkeypatch.setattr(C, "WinDLL", refused, raising=False)
    monkeypatch.setattr(subprocess, "Popen", refused)
    monkeypatch.setattr(subprocess, "run", refused)
    monkeypatch.setattr(socket, "create_connection", refused)
    monkeypatch.setattr(b, "_retained", [])
    monkeypatch.setattr(b, "_retained_companions", [])
    monkeypatch.setattr(n, "host_domains", lambda: dict(HOST))


class BrokerWindows(ConfigWindows):
    """Config-materialization fixture plus the dual-service SCM model."""

    create_companion_service = b._Windows.create_companion_service
    check_companion_initial = b._Windows.check_companion_initial
    read_service_image = b._Windows.read_service_image
    runtime_node_mutable = b._Windows.runtime_node_mutable
    _open_service = DualFake._open_service
    _create_service = DualFake._create_service
    _delete_service = DualFake._delete_service
    _close = DualFake._close

    def __init__(self, source, server_bytes, sids):
        super().__init__(source, server_bytes)
        self.services, self.sids = {}, sids
        self.handle_name, self.pending_delete, self.service_delete_stall = {}, set(), 0

    def lookup_service_sid(self, name):
        return self.sids[name]


def broker_identity(binary_path, binary_sha256, config_path, command_line):
    return dict(
        schema="comsol-mcp.windows-host-broker-identity/1", service_name=BROKER_SERVICE,
        service_start_name="LocalSystem", service_sid=BROKER_SID, service_sid_type="UNRESTRICTED",
        binary_path=binary_path, binary_sha256=binary_sha256,
        binary_security_descriptor_sha256=m._slot("broker_binary_descriptor_sha256"),
        command_line_sha256=b.digest(command_line.encode("utf-8")), config_path=config_path,
        config_sha256=m._slot("broker_config_core_sha256"),
        config_security_descriptor_sha256=m._slot("broker_config_descriptor_sha256"),
        service_security_descriptor_sha256=m._slot("broker_service_descriptor_sha256"),
        pipe_name=BROKER_PIPE, pipe_security_descriptor_sha256="9" * 64)


def broker_doc(*, state_relative="broker-state", owned=True, section=True, identity=True,
               identity_field=None, identity_value=None, slot_field=None, literal=None):
    """One recipe/3 plan whose optional broker section is fully author-pinned."""
    doc, source, server = recipe_doc()
    recipe = doc["provisioning"]
    policy = recipe["templates"][m.CONFIG_PATHS[0]]["host_resource_profile"]["windows_isolation"]
    if owned:
        recipe["owned_directories"] = list(recipe["owned_directories"]) + [state_relative]
    python_row = next(f for f in doc["files"] if f["role"] == "python")
    binary_path = ntpath.join(PREFIX, *python_row["path"].split("/"))
    config_path = ntpath.join(PREFIX, "profiles", "broker-config.json")
    # A broker-enabled plan pins the barrier flag in BOTH service launch commands and
    # carries the barrier consumer as one approved inventory object.  These edits
    # author exactly what parse_plan and the materializer then require; dropping any
    # of them must refuse (asserted in tests/test_windows_admission_materialization.py).
    doc["files"] = list(doc["files"]) + [
        {"path": b.BARRIER_SOURCE_RELATIVE, "size": len(BARRIER_BYTES),
         "sha256": b.digest(BARRIER_BYTES), "role": "runtime"}]
    source[b.BARRIER_SOURCE_RELATIVE] = BARRIER_BYTES
    argv = list(doc["service_argv"]) + [b.ADMISSION_BARRIER_FLAG]
    doc["service_argv"], doc["quoted_command_line"] = argv, b.subprocess.list2cmdline(argv)
    for image in recipe["templates"][m.CONFIG_PATHS[0]]["host_resource_profile"]["launch_images"]:
        if image["role"] == "launcher":
            image["argv_sha256"] = b.digest(b.canonical(argv))
    command_line = b.subprocess.list2cmdline(
        [binary_path, "-B", "-I", "-m", BROKER_MODULE_ARGUMENT, config_path,
         b.ADMISSION_BARRIER_FLAG])
    if identity:
        row = broker_identity(binary_path, python_row["sha256"], config_path, command_line)
        if identity_field is not None:
            row[identity_field] = identity_value
        if slot_field is not None:
            row[slot_field] = {m.SLOT: "not_a_real_slot"}
        if literal is not None:
            row["binary_sha256"] = "0" * 64
        policy["broker"] = row
    if section:
        recipe["broker"] = dict(schema=m.BROKER_RECIPE_SCHEMA,
                                state_directory_relative=state_relative)
    return doc, source, server


def materialized(**changes):
    doc, source, server = broker_doc(**changes)
    plan = b.parse_plan(b.canonical(doc))
    backend = BrokerWindows(source, server, {plan.service_name: SERVICE_SID,
                                             BROKER_SERVICE: BROKER_SID})
    original = b.Bootstrap(plan, backend, seal=b._TEST_SEAL)
    original.prepare()
    result = original.apply(approved_plan_sha256=plan.sha256)
    return original, backend, result


def plan_for_companion(original, *, config_relative=m.BROKER_CONFIG_PATH, **changes):
    """Author one companion plan from the objects this Bootstrap actually materialized.

    The config_relative argument stays overridable so the same authoring path can also
    describe a companion whose config is one of the four static configs -- exactly the plan
    a caller would try when no broker config was ever generated.  Every pin is read back
    from this original's own nodes and never invented.
    """
    node = original.nodes[config_relative]
    row = next(f for f in original.intent.files if f.role == "python")
    argv = [original.intent.destination(row.path), "-B", "-I", "-m", BROKER_MODULE_ARGUMENT,
            original.intent.destination(config_relative)]
    # Honest authoring mirrors parse_companion_plan: the companion carries the
    # barrier flag exactly when the approved primary plan pins it, never more.
    if b.ADMISSION_BARRIER_FLAG in original.intent.argv:
        argv.append(b.ADMISSION_BARRIER_FLAG)
    doc = dict(schema=b.COMPANION_INTENT_SCHEMA, service_name=BROKER_SERVICE,
               display_name="Comsol MCP broker", primary_service_name=original.intent.service_name,
               primary_service_sid=SERVICE_SID, service_sid=BROKER_SID,
               binary_relative=row.path, config_relative=config_relative, argv=argv,
               quoted_command_line=b.subprocess.list2cmdline(argv), start_type=3,
               service_sid_type=b.COMPANION_SID_TYPE, binary_sha256=row.sha256,
               binary_size=row.size,
               binary_security_sha256=canonical_security_descriptor_sha256(
                   original.nodes[row.path].image.raw_sd),
               config_sha256=node.image.sha256, config_size=node.image.size,
               config_security_sha256=canonical_security_descriptor_sha256(
                   node.image.raw_sd),
               service_security_sha256=canonical_security_descriptor_sha256(
                   original.backend.sd(False, service=True, service_sid=SERVICE_SID)))
    doc.update(changes)
    raw = b.canonical(doc)
    return raw, doc


def parsed_profile(original):
    from comsol_mcp._windows_t037 import parse_profile_v4_document
    trusted = dict(original._configuration.resolved.files)[m.CONFIG_PATHS[0]]
    return parse_profile_v4_document(json.loads(trusted), source_sha256=b.digest(trusted))


def test_generated_broker_config_is_pinned_cycle_free_in_the_closed_namespace():
    original, backend, result = materialized()
    config = original._configuration
    assert result["trusted_profile_materialization"] == "STATIC_FIVE_FILES_WITH_PINNED_BROKER"
    assert set(original.nodes) == config.expected_namespace
    files = dict(config.resolved.files)
    broker_raw, trusted_raw = files[m.BROKER_CONFIG_PATH], files[m.CONFIG_PATHS[0]]
    document = json.loads(broker_raw)
    assert document["schema"] == BROKER_CONFIG_SCHEMA
    assert document["profile_path"] == config.broker["profile_path"]
    assert document["store_path"] == config.broker["store_path"]
    assert document["state_directory"] == config.broker["state_path"]
    # The cycle break: the file pins the frozen profile, the profile pins only the core.
    assert document["profile_document_sha256"] == b.digest(trusted_raw)
    identity = parsed_profile(original).host_resource_profile.windows_isolation.broker
    assert identity is not None and identity.service_sid == BROKER_SID
    assert identity.config_sha256 == config_core_sha256(document) == config._broker_core
    node = original.nodes[m.BROKER_CONFIG_PATH]
    assert (node.image.size, node.image.sha256) == (len(broker_raw), b.digest(broker_raw))
    assert backend.tree[original.intent.destination(m.BROKER_CONFIG_PATH)]["data"] == broker_raw
    assert "$bootstrap" not in broker_raw.decode()
    # Every DACL/command pin binds this original's own objects, never an author digest.
    row = next(f.path for f in original.intent.files if f.role == "python")
    assert identity.config_security_descriptor_sha256 == canonical_security_descriptor_sha256(
        node.image.raw_sd) == canonical_security_descriptor_sha256(config.descriptors[False])
    assert identity.binary_security_descriptor_sha256 == canonical_security_descriptor_sha256(
        original.nodes[row].image.raw_sd)
    assert identity.service_security_descriptor_sha256 == canonical_security_descriptor_sha256(
        backend.sd(False, service=True, service_sid=SERVICE_SID))
    assert identity.command_line_sha256 == b.digest(b.subprocess.list2cmdline(
        [identity.binary_path, "-B", "-I", "-m", BROKER_MODULE_ARGUMENT,
         identity.config_path, b.ADMISSION_BARRIER_FLAG]).encode("utf-8"))
    # The gate declaration is materialized from this plan's own pins: exact
    # fence protocol/flag shape and the same approved source FileIntent.
    admission = config.broker["admission"]
    from comsol_mcp import _windows_bootstrap_service_quiescence as fence
    assert set(admission) == {"protocol", "barrier_flag", "barrier_source_relpath",
                              "barrier_source_sha256", "bootstrap_request_path",
                              "bootstrap_request_sha256"}
    assert admission["protocol"] == fence.ADMISSION_PROTOCOL
    assert admission["barrier_flag"] == b.ADMISSION_BARRIER_FLAG
    assert admission["barrier_source_relpath"] == b.BARRIER_SOURCE_RELATIVE
    assert admission["bootstrap_request_path"] is None
    assert admission["bootstrap_request_sha256"] is None
    barrier_row = next(f for f in original.intent.files if f.path == b.BARRIER_SOURCE_RELATIVE)
    assert admission["barrier_source_sha256"] == barrier_row.sha256
    assert b.ADMISSION_BARRIER_FLAG in original.intent.argv
    # Ledger directory and OperationStore target really exist, are empty and closed.
    state = original.nodes[config.broker["state_relative"]]
    assert state.image.directory and not backend.names(state.path)
    m._check_broker_state_sd(state.image.raw_sd, BROKER_SID)
    store = original.nodes[m.BROKER_STORE_RELATIVE]
    assert not store.image.directory and (store.image.size, store.image.sha256) == (0, b.digest(b""))
    m._check_broker_store_sd(store.image.raw_sd, SERVICE_SID)
    assert document["store_security_descriptor_sha256"] == canonical_security_descriptor_sha256(
        store.image.raw_sd)
    assert document["state_directory_security_descriptor_sha256"] == canonical_security_descriptor_sha256(
        state.image.raw_sd)
    original.handoff_runtime()
    assert original.restore()["state"] == "RESTORED"
    assert backend.tree == backend.original and backend.service is None


@pytest.mark.parametrize("mutation,code", [("missing_identity", "CONFIG_BROKER"),
                                            ("missing_section", "CONFIG_BROKER"),
                                            ("literal", "CONFIG_BROKER"),
                                            ("slot", "CONFIG_SLOT"),
                                            ("unowned_state", "CONFIG_BROKER"),
                                            ("colliding_state", "CONFIG_DIRECTORIES")])
def test_broker_recipe_section_is_refused_closed_before_any_backend_effect(mutation, code):
    changes = {"missing_identity": {"identity": False}, "missing_section": {"section": False},
               "literal": {"literal": "binary"}, "slot": {"slot_field": "config_sha256"},
               "unowned_state": {"owned": False},
               "colliding_state": {"state_relative": "profiles"}}[mutation]
    doc, _source, _server = broker_doc(**changes)
    if mutation == "missing_section":
        # With no broker section, keep the primary command in plain-plan form
        # so this case exercises the section/identity mismatch itself.
        doc["service_argv"] = [arg for arg in doc["service_argv"]
                               if arg != b.ADMISSION_BARRIER_FLAG]
        doc["quoted_command_line"] = b.subprocess.list2cmdline(doc["service_argv"])
    with pytest.raises(b.BootstrapError) as caught:
        b.parse_plan(b.canonical(doc))
    # Each authoring error is refused by one specific closed parser gate before any
    # backend handle is opened; a broker state directory that collides with an already
    # approved owned directory is rejected as a duplicate owned directory.
    assert caught.value.code == code


def test_broker_provisioning_requires_the_actual_system_installer_actor():
    doc, source, server = broker_doc()
    plan = b.parse_plan(b.canonical(doc))
    backend = BrokerWindows(source, server, {plan.service_name: SERVICE_SID,
                                             BROKER_SERVICE: BROKER_SID})
    backend.token_user = b.BA
    original = b.Bootstrap(plan, backend, seal=b._TEST_SEAL)
    original.prepare()
    with pytest.raises(b.BootstrapError) as caught:
        original.apply(approved_plan_sha256=plan.sha256)
    assert caught.value.code == "CONFIG_BROKER_ACTOR"
    assert original.state == "PREPARED_READONLY" and not original.apply_started
    assert backend.service is None and backend.tree == backend.original


def test_companion_plan_is_cross_validated_and_both_services_restore_in_order():
    original, backend, _result = materialized()
    original.handoff_runtime()
    raw, doc = plan_for_companion(original)
    report = original.install_companion(raw, approved_companion_sha256=b.digest(raw))
    assert report["sid_type"] == 1 and report["primary_sid_type"] == 3
    assert report["service_sid"] == BROKER_SID
    binding = original._companion_broker_binding
    files = dict(original._configuration.resolved.files)
    assert binding["broker_config_sha256"] == b.digest(files[m.BROKER_CONFIG_PATH])
    assert binding["trusted_profile_sha256"] == b.digest(files[m.CONFIG_PATHS[0]])
    assert binding["companion_service_sid"] == BROKER_SID and binding["primary_service_sid"] == SERVICE_SID
    assert binding["pipe_and_live_service_acl"] == "NOT_OBSERVED_BY_THIS_UNIT"
    companion = backend.services[BROKER_SERVICE]
    assert (companion["sid_type"], companion["account"]) == (1, "LocalSystem")
    assert companion["binary"] == doc["quoted_command_line"]
    assert backend.services[original.intent.service_name]["sid_type"] == 3
    assert not any(str(row[0]).startswith(("StartService", "ControlService")) for row in backend.calls)
    assert original.restore()["state"] == "RESTORED"
    assert backend.services == {} and backend.tree == backend.original


@pytest.mark.parametrize("damage", ["key", "plan", "core", "identity_api"])
def test_companion_install_refuses_receipt_pin_drift_before_effects(monkeypatch, damage):
    """Exercise owner preflight with a synthetic publication and native seam.

    The separate materialization tests own real configuration production; this
    fixture supplies a publication and substitutes only that cross-validator.
    """
    from comsol_mcp import _windows_bootstrap_companion_receipts as rcpts
    from comsol_mcp import _windows_bootstrap_receipt_authority as authority
    from tests.test_windows_bootstrap_receipt_authority import stack

    original, backend, _result = materialized()
    original.handoff_runtime()
    raw, _doc = plan_for_companion(original)
    with stack() as fixture:
        config = original._configuration
        signing = rcpts.mint_receipt_signing_authority()
        publication = dict(fixture.document)
        publication.update(expected_plan_sha256=original.intent.sha256,
                           primary_service_sid=SERVICE_SID.casefold(),
                           verification_key_hex=signing.public_key.hex())
        config._receipt_authority = signing
        config._receipt_publication = publication
        config._receipt_core = authority.receipt_channel_core_sha256(publication)
        config.receipt_identity_api = fixture.owner_api
        config._receipt_api_seal = fixture.owner_api
        original._test_receipt_pipe_native = object()
        expected_core = config._receipt_core
        if damage == "key":
            publication["verification_key_hex"] = "0" * 64
            config._receipt_core = authority.receipt_channel_core_sha256(publication)
            expected_core = config._receipt_core
        elif damage == "plan":
            publication["expected_plan_sha256"] = "0" * 64
            config._receipt_core = authority.receipt_channel_core_sha256(publication)
            expected_core = config._receipt_core
        elif damage == "core":
            expected_core = "0" * 64
        elif damage == "identity_api":
            config.receipt_identity_api = object()
        monkeypatch.setattr(m, "cross_validate_companion", lambda *_args: {
            "receipt_channel_core_sha256": expected_core})
        with pytest.raises(b.BootstrapError) as refused:
            original.install_companion(raw, approved_companion_sha256=b.digest(raw))
        assert refused.value.code == "COMPANION_RECEIPT_BIND"
        assert BROKER_SERVICE not in backend.services


@pytest.mark.parametrize("mutation", ["service_name", "service_sid", "service_security",
                                      "binary_security", "config_digest", "primary_sid"])
def test_companion_plan_mismatch_refuses_before_any_companion_scm_write(mutation):
    original, backend, _result = materialized()
    original.handoff_runtime()
    changes = {"service_name": {"service_name": "ComsolMCP_other"},
               "service_sid": {"service_sid": "S-1-5-80-11-22-33-44-55"},
               "service_security": {"service_security_sha256": "3" * 64},
               "binary_security": {"binary_security_sha256": "4" * 64},
               "config_digest": {"config_sha256": "5" * 64},
               "primary_sid": {"primary_service_sid": "S-1-5-80-9-9-9-9-9"}}[mutation]
    raw, _doc = plan_for_companion(original, **changes)
    created = [row for row in backend.calls if row[0] == "CreateServiceW"]
    with pytest.raises(b.BootstrapError) as caught:
        original.install_companion(raw, approved_companion_sha256=b.digest(raw))
    assert caught.value.code in {"COMPANION_PROFILE_PIN", "COMPANION_PLAN_BROKER_CONFIG",
                                 "COMPANION_PRIMARY_SID_DRIFT"}
    assert [row for row in backend.calls if row[0] == "CreateServiceW"] == created
    assert BROKER_SERVICE not in backend.services
    assert original.state == "RUNTIME_READ_PINNED_START_BLOCKED"


def test_unknown_child_under_the_broker_ledger_is_never_auto_deleted():
    original, backend, _result = materialized()
    config = original._configuration
    stray = ntpath.join(config.broker["state_path"], "unexpected-ledger-journal")
    backend.add(stray, False, b"unknown software child")
    with pytest.raises(b.BootstrapError) as caught:
        original.restore()
    assert caught.value.code in {"EXTRA_CHILDREN", "RESTORE_COMPARE_UNKNOWN"}
    assert original.state == "UNKNOWN" and original.owner.uncertain
    assert stray in backend.tree and m.BROKER_CONFIG_PATH in original.nodes
    # Nothing destructive ran: the primary service object and the broker config node are
    # both still present, and no companion service was ever created.
    assert original.intent.service_name in backend.services
    assert BROKER_SERVICE not in backend.services


def test_pinned_broker_config_passes_the_real_closed_broker_loader(tmp_path, monkeypatch):
    """Same frozen bytes through the runtime's own closed broker config loader."""
    import tests.test_windows_scm_config_materialization as ms
    from comsol_mcp import _windows_t037_privileged_broker as pb

    def installed_with_broker(*, actor=b.SY, existing_root=False, win11=False):
        # _normal_loader_environment performs the handoff itself; this helper only
        # substitutes the pinned five-config installer reality for the four-config one.
        return materialized()

    monkeypatch.setattr(ms, "installed", installed_with_broker)
    original, backend, _sdk, _loaders = ms._normal_loader_environment(monkeypatch, tmp_path,
                                                                     existing_root=True)
    files = dict(original._configuration.resolved.files)
    broker_raw = files[m.BROKER_CONFIG_PATH]
    destination = original.intent.destination(m.BROKER_CONFIG_PATH)
    local = tmp_path / "profiles" / "broker-config.json"
    real_open = open

    def broker_open(path, *args, **kwargs):
        # Windows names are translated to the disposable local file only at the stdio seam.
        assert str(path) == destination
        return real_open(str(local), *args, **kwargs)

    monkeypatch.setattr(pb, "open", broker_open, raising=False)
    loaded = original.load_configurations()
    calls = original._configuration.loader_calls
    assert len(loaded) == 5 and len(calls) == 5
    assert calls[4][0] is pb.load_broker_config and calls[4][1] == destination
    assert calls[4][3] == "RETURNED"
    document, raw_sha = loaded[4]
    assert raw_sha == b.digest(broker_raw) == calls[4][4][1]
    assert document == json.loads(broker_raw)
    assert document["profile_document_sha256"] == b.digest(files[m.CONFIG_PATHS[0]])
    assert config_core_sha256(document) == original._configuration._broker_core
    assert document["store_path"] == original.intent.destination(m.BROKER_STORE_RELATIVE)

def test_absent_broker_section_keeps_the_exact_four_config_behavior():
    doc, source, server = recipe_doc()
    plan = b.parse_plan(b.canonical(doc))
    backend = BrokerWindows(source, server, {plan.service_name: SERVICE_SID})
    original = b.Bootstrap(plan, backend, seal=b._TEST_SEAL)
    original.prepare()
    result = original.apply(approved_plan_sha256=plan.sha256)
    assert result["trusted_profile_materialization"] == "STATIC_FOUR_FILES_ONLY"
    assert len(original._configuration.resolved.files) == 4
    assert m.BROKER_CONFIG_PATH not in original.nodes
    assert parsed_profile(original).host_resource_profile.windows_isolation.broker is None
    original.handoff_runtime()
    # A companion plan authored honestly against this four-config install tree still has
    # no pinned broker config behind it, so the broker gate refuses it by name.
    raw, _doc = plan_for_companion(original, config_relative=m.CONFIG_PATHS[1])
    with pytest.raises(b.BootstrapError) as caught:
        original.install_companion(raw, approved_companion_sha256=b.digest(raw))
    assert caught.value.code == "COMPANION_BROKER_UNMATERIALIZED"
    assert BROKER_SERVICE not in backend.services


def test_the_pinned_store_takes_a_runtime_writer_under_the_owner_identity_pins():
    """SOFTWARE_ONLY: the runtime-mutable store is writable but never substitutable.

    After the handoff the original owner's runtime pin on the provisioned store shares
    READ|WRITE|DELETE while holding no write access itself, so the known runtime writer can
    open and rewrite bytes.  Restore still re-proves object identity, parent path, LABEL and
    the closed store DACL through the pinned HANDLE plus a fresh path acquisition, and it
    restores with changed bytes.  The deeper live-run/known-safe-stop closure and every
    refusal path (sidecars, ledger children, replacement, ACL and service/SID drift) are
    asserted in test_windows_bootstrap_broker_runtime.py; neither unit claims native proof.
    """
    original, backend, _result = materialized()
    original.handoff_runtime()
    store = original.intent.destination(m.BROKER_STORE_RELATIVE)
    writer = backend._open_node(store, 0xC0000000, 0x3, 0, 3, 0x80, None)
    assert writer != C.c_void_p(-1).value and backend.error == 0
    backend._write(C.c_void_p(writer), b"daemon operation rows")
    backend._close(C.c_void_p(writer))
    assert backend.tree[store]["data"] == b"daemon operation rows"
    assert original.restore()["state"] == "RESTORED"
    assert backend.tree == backend.original and backend.services == {}
