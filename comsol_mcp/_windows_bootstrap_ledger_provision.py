"""Original-owner creation and durable initialization of the broker claim ledger.

This is the closed W30 install-time chain that was previously an open broker-unit
contract: the SAME original Bootstrap owner that created the sealed ledger
directory also exclusively creates the broker claim journal's two approved child
objects, initializes the CURRENT pinned schema inside the audited claim object,
writes the provisioning binding, and only then may any broker start be attempted
(Bootstrap.start_installed_services refuses to start an unprovisioned broker).

Rules this module enforces, all fail-closed:

* One audited original creation per child: creation runs through
  Bootstrap.provision_runtime_child_retained -- the owner's own SDK CREATE_NEW
  under the sealed child security descriptor -- and the ORIGINAL HANDLE is kept
  open (share READ|WRITE|DELETE, holding READ/WRITE/DELETE).  The handle keeps
  the original object available for this owner's identity checks and restore,
  but does not itself prevent a permitted actor replacing the pathname.  The
  sealed DACL and identity rechecks are separate controls; a swap and swap-back
  between checks is not excluded by this handle's sharing mode.
* The schema is never re-derived here: the table DDL, anchor row, and every
  column/anchor check come from the unmodified broker unit's own
  BrokerEffectClaimJournal._open_db primitive (and its normal open path), pinned
  by that class's CLAIM_FILE / PROVISION_FILE / PROVISION_SCHEMA / ANCHOR_SCHEMA
  constants.  If the broker unit renames that seam, this module refuses with
  LEDGER_BROKER_INTERFACE_MISSING before any effect; the broker unit must then
  publish an explicit provisioning seam (reported required interface: a public
  provision-into-a-precreated-owned-object entry point on BrokerEffectClaimJournal).
* Exact identity, parent and security are re-proven before and after the SQLite
  open/writes: the pinned ledger-directory node (HANDLE identity, final path,
  raw SD canonical digest against the frozen broker config pin), the child's
  object identity and propagated child SD, and the directory inventory
  (no sidecar or unexpected child).
* No path-only adoption or deletion, no re-provisioning, and no replay: a
  pre-existing, foreign, swapped or half-proven object is refused; after any
  creation effect a failure leaves this owner UNKNOWN with the created objects
  retained for restore, and a completed owner can never provision twice.
* The completion proof is an independent unmodified BrokerEffectClaimJournal
  OPEN (provision_generation=None): the journal itself must accept the ledger,
  so a normal BrokerEffectClaimJournal open against a half-initialized ledger
  can never silently succeed later.

Software-only limits: all native semantics (CREATE_NEW, FileIdInfo, sharing)
remain NOT_RUN offline; the byte-storage path used for the journal view
(state_directory) defaults to the frozen broker config's own value, which is
what the running broker service will pass.  Those equal path strings do not by
themselves prove that every path open resolves to the original object.
"""
from __future__ import annotations

import ctypes as C
import json
import ntpath
import re
import threading
from typing import Any

from ._windows_host_bootstrap import Bootstrap, BootstrapError, DWORD, HANDLE, digest

_SHA = re.compile(r"[0-9a-f]{64}")


def _refuse_effect(original: Bootstrap, exc: BaseException, code: str, message: str):
    # A creation or write effect already happened under this owner: the only
    # safe terminal statement is UNKNOWN with every object retained; restore --
    # never a retry here -- is the sole teardown path.
    if not original.owner.uncertain:
        original.state, original.owner.uncertain = "UNKNOWN", True
    raise BootstrapError(code, message, owner=original) from exc


def _write_through_handle(backend: Any, handle: Any, payload: bytes) -> None:
    """Write payload through the retained original CREATE_NEW HANDLE only."""
    consumed = 0
    while consumed < len(payload):
        block = payload[consumed:]
        buffer = C.create_string_buffer(block, len(block))
        count = DWORD()
        backend.owner.call("WriteFile",
                           (handle.arg(), HANDLE(C.addressof(buffer)), len(block), C.byref(count), None),
                           outputs=(buffer, count), release_buffers_on_terminal=True)
        if not 0 < count.value <= len(block):
            raise BootstrapError("LEDGER_MARKER_WRITE_UNKNOWN",
                                 "broker ledger binding write count invalid after native write")
        consumed += count.value
    backend.owner.call("FlushFileBuffers", (handle.arg(),))


def _scratch_provisioning_journal(journal_cls: Any, *, state_directory: str, pin: str,
                                  profile_sha256: str, generation: int, api: Any,
                                  allowed: tuple, forbidden: tuple) -> Any:
    """A BrokerEffectClaimJournal whose fields _open_db needs are set exactly as the
    broker unit's own constructor would set them, except that no creation by path is
    performed: the audited owner already created the object.  Only the broker unit's
    own primitives run afterwards."""
    journal = object.__new__(journal_cls)
    journal.state_directory = state_directory
    journal.pin = pin
    journal.profile_sha256 = profile_sha256
    journal.provision_generation = generation
    journal.allowed_writer_sids = tuple(str(item) for item in allowed)
    journal.forbidden_writer_sids = tuple(str(item) for item in forbidden)
    journal._identity_api = api
    journal._lock = threading.Lock()
    journal._pinned_file = None
    journal._pinned_marker_sha256 = None
    journal._pinned_handle = None
    journal._marker_handle = None
    journal._marker_identity = None
    journal._marker_descriptor_pin = None
    journal._fenced = False
    journal._close_unknown = False
    journal._provision_incomplete = None
    journal._provisioning_abandoned = False
    return journal


def provision_broker_claim_ledger(original: Bootstrap, *, identity_api: Any = None,
                                  state_directory: str | None = None,
                                  provision_generation: int = 1) -> dict:
    """Create and durably initialize the broker claim ledger as the original owner.

    identity_api is what an independent BrokerEffectClaimJournal open will use to
    re-pin the objects; on Windows the default is the same CtypesBrokerIdentityApi
    the running broker service uses.  state_directory overrides only the byte-storage
    view used for that journal verification open (a software-model fixture may keep
    object bytes under a mirrored path); the frozen broker config string is the
    default and is what the service itself will later open.
    """
    from . import _windows_t037_privileged_broker as broker
    from ._windows_t037_native import canonical_security_descriptor_sha256
    from ._windows_scm_config_materialization import BROKER_CONFIG_PATH, _Configuration

    journal_cls = broker.BrokerEffectClaimJournal
    for constant in ("CLAIM_FILE", "PROVISION_FILE", "PROVISION_SCHEMA", "ANCHOR_SCHEMA"):
        if not isinstance(getattr(journal_cls, constant, None), str):
            raise BootstrapError("LEDGER_BROKER_INTERFACE_MISSING",
                                 f"the broker journal class no longer pins its {constant}")
    open_db = getattr(journal_cls, "_open_db", None)
    if callable(open_db) is False:
        raise BootstrapError("LEDGER_BROKER_INTERFACE_MISSING",
                             "the broker journal no longer exposes its _open_db schema primitive; "
                             "the broker unit must publish an explicit provision-into-owned-object seam")
    if type(original) is not Bootstrap:
        raise BootstrapError("LEDGER_PROVISION_ORIGIN", "the original in-process Bootstrap owner is required")
    cfg = original._configuration
    if type(cfg) is not _Configuration:
        raise BootstrapError("LEDGER_PROVISION_ORIGIN", "original materialized configuration required")
    cfg.check_original(original)
    original._guard({"RUNTIME_READ_PINNED_START_BLOCKED", "COMPANION_INSTALLED_START_BLOCKED"})
    if original.restore_started or not (original.apply_started and original.handoff_started):
        raise BootstrapError("LEDGER_PROVISION_STATE",
                             "the broker ledger is provisioned by the original owner only between the "
                             "static handoff and the first service start")
    if cfg.broker is None:
        raise BootstrapError("LEDGER_BROKER_UNMATERIALIZED", "this Bootstrap materialized no broker profile")
    if original._ledger_provision is not None:
        raise BootstrapError("LEDGER_NO_REPEAT", "one broker-ledger provisioning per original owner")
    relative = cfg.broker["state_relative"]
    if any(key[0] == relative for key in original._runtime_child_proofs):
        raise BootstrapError("LEDGER_PARTIAL",
                             "a half-proven ledger child is never re-created or completed by a second "
                             "provisioning; restore is its only teardown")
    if type(provision_generation) is not int or provision_generation < 1:
        raise BootstrapError("LEDGER_PROVISION_UNBOUND", "provision_generation must be a positive integer")
    files = {} if cfg.resolved is None else dict(cfg.resolved.files)
    broker_raw = files.get(BROKER_CONFIG_PATH)
    profile_sha256 = cfg.broker_profile_sha256
    if (broker_raw is None or not isinstance(profile_sha256, str)
            or not _SHA.fullmatch(profile_sha256)):
        raise BootstrapError("LEDGER_PROVISION_UNBOUND",
                             "the frozen broker config and the materialized host-profile digest must "
                             "exist before ledger provisioning")
    document = broker.strict_json_loads(broker_raw.decode("utf-8"))
    state_pin = document["state_directory_security_descriptor_sha256"]
    if (document["state_directory"] != cfg.broker["state_path"]
            or not isinstance(state_pin, str) or not _SHA.fullmatch(state_pin)):
        raise BootstrapError("LEDGER_PROVISION_UNBOUND",
                             "the frozen broker config does not pin this ledger directory")
    journal_view = cfg.broker["state_path"] if state_directory is None else state_directory
    if type(journal_view) is not str or not journal_view:
        raise BootstrapError("LEDGER_PROVISION_UNBOUND", "the ledger byte-storage path must be a string")
    api = broker.CtypesBrokerIdentityApi() if identity_api is None else identity_api
    # Mirrors service_main_for's pinned writer policy for this same materialized
    # pair: LocalSystem plus the broker identity SID may write the ledger, the
    # main ControlDaemon service SID may not.
    allowed = (broker.LOCAL_SYSTEM_SID, cfg.broker["identity_sid"])
    forbidden = (cfg.service_sid,)
    state_node = original.nodes.get(relative)
    if state_node is None or state_node.image is None or not state_node.image.directory:
        raise BootstrapError("LEDGER_STATE_MISSING", "the ledger directory is not an original owned node")

    def prove_parent(expected_children):
        original._compare_node(state_node)
        if canonical_security_descriptor_sha256(state_node.image.raw_sd) != state_pin:
            raise BootstrapError("LEDGER_STATE_PIN",
                                 "the live ledger directory descriptor differs from the broker config pin")
        names = original.backend.names(state_node.path)
        if names != expected_children:
            raise BootstrapError("LEDGER_CHILD_INVENTORY",
                                 "the ledger directory does not hold exactly the audited children")

    def create_child(name):
        try:
            receipt = original.provision_runtime_child_retained(relative, name)
        except BootstrapError as exc:
            if exc.code == "SDK_KNOWN_FAILURE":
                # CREATE_NEW failed deterministically: nothing was written here and
                # a pre-existing object at the approved name is never adopted.
                raise
            raise
        handle = original._runtime_child_handles[(relative, name)]
        child_path = receipt["child_path"]
        image = original.backend.image(handle, child_path, False)
        cfg.check_runtime_child(relative, name, image)
        return handle, child_path, image

    claim_name = journal_cls.CLAIM_FILE
    marker_name = journal_cls.PROVISION_FILE

    prove_parent(set())
    claim_handle, claim_path, claim_image = create_child(claim_name)
    if claim_image.size != 0 or claim_image.sha256 != digest(b""):
        _refuse_effect(original, BootstrapError("internal", "non-empty"), "LEDGER_CHILD_DRIFT",
                       "the audited claim creation returned a non-empty object")
    prove_parent({claim_name})

    scratch = _scratch_provisioning_journal(journal_cls, state_directory=journal_view, pin=state_pin,
                                            profile_sha256=profile_sha256, generation=provision_generation,
                                            api=api, allowed=allowed, forbidden=forbidden)
    try:
        database = open_db(scratch, None)
        database.close()
    except BaseException as exc:
        _refuse_effect(original, exc, "LEDGER_SCHEMA_INIT_FAILED",
                       "the pinned broker schema could not be initialized inside the audited claim "
                       "object; the created ledger child stays retained and this owner restores UNKNOWN")

    prove_parent({claim_name})
    claim_after = original.backend.image(claim_handle, claim_path, False)
    cfg.check_runtime_child(relative, claim_name, claim_after)
    if claim_after.identity != claim_image.identity or claim_after.raw_sd != claim_image.raw_sd:
        _refuse_effect(original, BootstrapError("internal", "drift"), "LEDGER_SCHEMA_IDENTITY_DRIFT",
                       "the claim object identity or security changed across schema initialization")
    if claim_after.size == 0 or claim_after.sha256 == claim_image.sha256:
        _refuse_effect(original, BootstrapError("internal", "uninitialized"), "LEDGER_SCHEMA_UNINITIALIZED",
                       "the claim object was unchanged by the broker schema initialization")

    marker_handle, marker_path, marker_image = create_child(marker_name)
    binding = {"schema": journal_cls.PROVISION_SCHEMA, "profile_sha256": profile_sha256,
               "claim_file": claim_name, "provision_generation": provision_generation,
               "volume_serial": int(claim_after.identity[0]), "file_id": int(claim_after.identity[1])}
    payload = (json.dumps(binding, sort_keys=True) + "\n").encode("utf-8")
    if broker.strict_json_loads(payload.decode("utf-8")) != binding:
        _refuse_effect(original, BootstrapError("internal", "binding"), "LEDGER_MARKER_UNBOUND",
                       "the provisioning binding does not round-trip through the broker's own reader")
    try:
        _write_through_handle(original.backend, marker_handle, payload)
    except BaseException as exc:
        _refuse_effect(original, exc, "LEDGER_MARKER_WRITE_UNKNOWN",
                       "the provisioning binding write is not proven through the retained HANDLE")
    marker_after = original.backend.image(marker_handle, marker_path, False)
    cfg.check_runtime_child(relative, marker_name, marker_after)
    readback = original.backend.read(marker_handle, marker_after.size)
    if (marker_after.identity != marker_image.identity or marker_after.raw_sd != marker_image.raw_sd
            or marker_after.size != len(payload) or marker_after.sha256 != digest(payload)
            or readback != payload):
        _refuse_effect(original, BootstrapError("internal", "marker"), "LEDGER_MARKER_READBACK",
                       "the provisioning binding read back through the retained HANDLE is not exact")

    prove_parent({claim_name, marker_name})
    final_claim = original.backend.image(claim_handle, claim_path, False)
    cfg.check_runtime_child(relative, claim_name, final_claim)
    if (final_claim.identity != claim_after.identity or final_claim.raw_sd != claim_after.raw_sd
            or final_claim.sha256 != claim_after.sha256):
        _refuse_effect(original, BootstrapError("internal", "drift"), "LEDGER_SCHEMA_IDENTITY_DRIFT",
                       "the claim object changed during the binding write window")

    try:
        verify = journal_cls(state_directory=journal_view,
                             state_directory_security_descriptor_sha256=state_pin,
                             identity_api=api, profile_sha256=profile_sha256,
                             allowed_writer_sids=allowed, forbidden_writer_sids=forbidden)
    except BaseException as exc:
        _refuse_effect(original, exc, "LEDGER_VERIFY_OPEN_FAILED",
                       "an unmodified BrokerEffectClaimJournal open refused the freshly initialized ledger")
    try:
        verify.close()
    except BaseException as exc:
        _refuse_effect(original, exc, "LEDGER_VERIFY_CLOSE_UNKNOWN",
                       "the verification journal close is not proven; this owner stays UNKNOWN")

    original._ledger_provision = {
        "state_relative": relative,
        "provision_generation": provision_generation,
        "profile_sha256": profile_sha256,
        "state_pin_sha256": state_pin,
        "claim": {"name": claim_name, "identity": final_claim.identity, "size": final_claim.size,
                  "sha256": final_claim.sha256, "raw_sd_sha256": digest(final_claim.raw_sd)},
        "marker": {"name": marker_name, "identity": marker_after.identity,
                   "sha256": marker_after.sha256, "raw_sd_sha256": digest(marker_after.raw_sd)},
    }
    return {"state": original.state, "state_relative": relative, "ledger_objects": 2,
            "provision_generation": provision_generation, "identity_proven": True,
            "schema_owner": "BrokerEffectClaimJournal",
            "claim_sha256": final_claim.sha256, "marker_sha256": marker_after.sha256,
            "native": "SOFTWARE_ONLY"}


def ensure_broker_claim_ledger_provisioned(original: Bootstrap) -> Any:
    """Bootstrap.start_installed_services gate: no broker start without the ledger.

    A completed provisioning is returned as-is; a missing one runs the original
    owner's chain with the production defaults (the frozen broker config's state
    directory and the native CtypesBrokerIdentityApi); a partial one fails closed
    inside provision_broker_claim_ledger.  Nothing here ever recreates or deletes
    ledger objects.
    """
    cfg = original._configuration
    if cfg is None or getattr(cfg, "broker", None) is None:
        return None
    if original._ledger_provision is not None:
        return original._ledger_provision
    return provision_broker_claim_ledger(original)
