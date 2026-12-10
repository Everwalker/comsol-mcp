"""Wiring that turns genuine companion receipts into actual cross-process authority.

This module is the integration layer between the three pieces that already exist
and the call sites the Bootstrap/ControlDaemon lanes own:

* _windows_bootstrap_companion_receipts mints the genuine APPLY/RESTORE receipt
  objects only inside the original CompanionServiceInstaller owner, with the
  install-session Ed25519 seal when a signing authority was provisioned before
  any companion effect;
* _windows_bootstrap_receipt_channel moves one such owner-held receipt over an
  authenticated named pipe whose peer PID, full-precision birth, image path,
  content digest and token are measured by the OS on both sides, verifies the
  mint-time signature at read, and refuses replay/loss with UNKNOWN;
* _windows_bootstrap_receipt_store gives the SID3 daemon a durable append-only
  ledger (plus its separate witness) whose check/commit the sink uses as the
  anti-replay and APPLY/RESTORE-pairing authority across daemon restarts.

What this module adds, concretely:

Owner side (the original elevated Bootstrap process):
  1. provision_companion_receipt_authority(installer) mints the install-session
     signing authority and binds it to the owner BEFORE prepare()/apply(), so
     every minted receipt carries the seal; the returned public half is what the
     materialization lane pins.
  2. provision_companion_receipt_store(...) runs the store lane's
     provision_receipt_store with the exact owner-measured actor SID and the
     plan-pinned SID3 daemon SID, before any service start.
  3. build_receipt_channel_publication(...) produces the closed, CORE-pin-able
     receipt-channel document: the owner's MEASURED pid/birth/image/content+
     descriptor pins, its measured TokenUser, the verification key, the primary
     plan digest, and the full provisioning completion (store AND witness pins).
  4. CompanionReceiptAuthoritySession is the one owner-process transfer lane: it
     reads only the installer's own minted receipt objects, opens one
     authenticated channel session per phase, and enforces the exact order —
     first the exact APPLY, then the exact RESTORE that chains to it, while the
     primary ControlDaemon is STILL RUNNING. After any unproven outcome the
     session fences itself: no replay, no retry; reconciliation is against the
     daemon audit and the durable ledger, never a second send.

Daemon side (the SID3 ControlDaemon process):
  build_daemon_receipt_stack(...) refuses unless the closed receipt-channel
  document's CORE digest equals the digest the daemon's trusted context pinned
  (expected_receipt_core_sha256), then constructs the TrustedChannelAuthority,
  the ReceiptStorePlan (via ReceiptStorePlan.from_provisioning with
  intent_sha256=None), the CompanionReceiptLedger against the store seam, and a
  BootstrapReceiptSink(require_durable_ledger=True). Without that pinned digest,
  without the sealed store objects, or with an unproven restricted token, nothing
  is constructed and the daemon stays fail closed.

Required lifecycle order the Bootstrap lane MUST follow (this module refuses any
transfer that violates it as far as the OS-measured facts allow):

  static install -> provision authority (before companion prepare/apply)
  -> seal receipt-store parent -> provision_companion_receipt_store
  -> publish the publication document into the pinned config chain
  -> start primary+companion -> session.transfer_apply()   (daemon live)
  -> quiesce/freeze both, stop ONLY the companion -> installer.restore()
     (deletes via the original handle and mints the genuine RESTORE first)
  -> session.transfer_restore()  (STILL while the primary service runs; the
     client re-proves SCM running PID == transport peer PID == pinned SID3 image,
     so a transfer after the primary is stopped is refused, never queued)
  -> only then stop the primary service and continue Bootstrap.restore().

No hash cycle: the companion intent digest covers the frozen broker-config bytes
(cross_validate_companion binds the plan to them), so the intent digest may not
be pinned inside any config CORE that the receipt document participates in.
build_daemon_receipt_stack therefore pins expected_plan_sha256 (the primary
Bootstrap plan digest, computed independently of the config) and passes
expected_intent_sha256=None. The exact install session is still bound: the
signature domain covers (receipt_sha256, intent_sha256, primary_plan_sha256),
the leaf validator re-binds every broker/primary pin of the document, the sink
re-checks envelope/document agreement, and the durable ledger pairs RESTORE
against the APPLY it accepted for that same intent.

Trust-pin provenance (closed set, CHANNEL_CORE_FIELDS below): every field is
either measured by the original owner process itself (pid, raw 100ns creation
FILETIME, QueryFullProcessImageNameW path, content/descriptor digests,
TokenUser), minted by it (verification key), taken from the approved plan
(expected_plan_sha256), or produced by the same-owner store provisioning pass
(identity, path and sealed-descriptor pins for store and witness). Nothing in
the set is ever supplied by the transfer itself. The daemon's trust that these
pinned values are the ones the original owner measured rides exactly the same
chain the verification key already rides: the original owner writes them under
the private config DACL and the trusted profile digest-pins the CORE that
contains them.

Integration still owned by the main lane (NOT provided here, fail closed until
it lands): (a) the publication is now actually published: the ORIGINAL
Bootstrap compile embeds it as the nested "receipt_channel" field of the broker
config CORE (_windows_scm_config_materialization._compile_receipt_namespace),
and the broker unit's closed loader accepts and validates that nested
document; what remains is handing the daemon the document bytes plus the
pinned digest as expected_receipt_core_sha256 through the pinned-handle config
read machinery; (b) the lifecycle unit must split
stop_installed_services so the companion can be stopped while the primary keeps
running, and call session.transfer_restore() inside that window; (c) the
owner-side durable PREPARE/COMMIT journal (receipt-store integration contract 3)
is not implemented here, so a Bootstrap crash between the accepted APPLY and
the accepted RESTORE is reconciled from the daemon's durable ledger and audit,
never by replaying from memory.

Owner-side chronology integration (provided by this module plus the new
_windows_bootstrap_receipt_provision.py glue, inside the materialization lane):
the ORIGINAL Bootstrap process mints the install-session key at compile time
(provision_bootstrap_receipt_authority, retained on the configuration object),
provisions the receipt store/witness namespace as ordinary ORIGINAL-owned static
nodes during apply BEFORE the five config bytes are frozen, embeds the closed
publication as the nested "receipt_channel" field of the broker config document
(whose core digest the trusted profile already pins, cycle-free because the
publication covers neither the profile digest nor any broker/primary service
pin), and bind_companion_receipt_authority hands that SAME ephemeral key to the
CompanionServiceInstaller before its first effect, only after independently
re-deriving the pinned publication, its CORE digest and the verification key
from the frozen broker config bytes.  The broker config unit already accepts
the nested "receipt_channel" CORE field and closed-validates it in
load_broker_config.  Remaining main-lane call
sites: call
bind_companion_receipt_authority inside install_companion right after the
installer construction (the companion_binding from cross_validate_companion
carries receipt_channel_core_sha256, None when absent, so the lifecycle knows
when to bind); hand the daemon the nested document plus the pinned digest; and
split stop_installed_services for the RESTORE transfer window as above.

Honest state: everything here is SOFTWARE_ONLY wiring validated against fake
native/identity fixtures. No native Windows behavior has been run from this
workspace; the original fail-closed gates (external_receipt_authority,
verify_bootstrap_companion_receipt, bootstrap_receipt_linkage_status) stay
exactly in force until these call sites land and a native lane records actual
acceptance.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping

from ._execution_contract import ExecutionContractError
from . import _windows_bootstrap_companion_receipts as rcpts
from . import _windows_bootstrap_receipt_channel as ch
from . import _windows_bootstrap_receipt_store as st

PUBLICATION_SCHEMA = "comsol-mcp.windows-bootstrap-receipt-channel-publication/1"

# The exact provisioning completion keys of _windows_bootstrap_receipt_store,
# re-emitted verbatim inside the publication document so the daemon rebuilds
# ReceiptStorePlan.from_provisioning from pinned values and nothing else.
STORE_COMPLETION_FIELDS = (
    "store_path", "parent_path", "file_name", "expected_file_id",
    "expected_parent_file_id", "volume_serial", "expected_owner_sid",
    "file_sddl", "parent_sddl", "expected_file_sd_sha256",
    "expected_parent_sd_sha256", "witness_parent_path", "witness_file_name",
    "witness_path", "witness_volume_serial", "expected_witness_parent_file_id",
    "expected_witness_file_id", "witness_parent_sddl", "witness_file_sddl",
    "expected_witness_parent_sd_sha256", "expected_witness_sd_sha256",
    "witness_owner_sid", "primary_service_sid", "actor_user_sid")

# The closed CORE-pin-able receipt-channel document. Deliberately absent: the
# companion intent digest (cycle rule, see module docstring) and every broker or
# primary service pin, which the daemon already holds from its trusted profile
# and re-binds against the receipt document through the unmodified leaf validator.
CHANNEL_CORE_FIELDS = (
    "schema", "pipe_name", "verification_key_hex", "expected_plan_sha256",
    "installer_pid", "installer_birth_filetime_hex", "installer_image_path",
    "installer_image_sha256", "installer_image_security_sha256") + STORE_COMPLETION_FIELDS

# Already-trusted broker identity the daemon lane passes in (profile / broker
# binding); the receipt document never carries these, so it cannot contradict them.
TRUSTED_IDENTITY_FIELDS = frozenset(
    {"primary_service_name", "primary_service_sid", "broker_service_name",
     "broker_service_sid", "broker_binary_path", "broker_binary_sha256",
     "broker_service_security_sha256"})

_SHA = re.compile(r"\A[0-9a-f]{64}\Z")
_FILETIME_HEX = re.compile(r"\A[0-9a-f]{16}\Z")


class ReceiptAuthorityError(ExecutionContractError):
    """Closed wiring refusal; like the channel, nothing here authorizes retry."""

    def __init__(self, code: str, message: str):
        super().__init__(code, message, safe_retry=False, stage="execution")


def _fail(code: str, message: str) -> None:
    raise ReceiptAuthorityError(code, message)


def _require_sha(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        _fail("RECEIPT_AUTHORITY_DOCUMENT_INVALID", what + " must be a lowercase SHA-256 digest")
    return value


def validate_receipt_channel_document(document: Any) -> dict:
    """Validate the closed receipt-channel publication document (no trust decision).

    Shape and closed field set only; the digest pin is checked by
    build_daemon_receipt_stack against the daemon's trusted value, and the deep
    sealed-model checks belong to ReceiptStorePlan and TrustedChannelAuthority.
    A field outside the closed set (for example any attempt to pin a companion
    intent digest into the CORE) is refused here -- that is the hash-cycle fence.
    """
    if not isinstance(document, dict):
        _fail("RECEIPT_AUTHORITY_DOCUMENT_INVALID", "the receipt-channel document must be an object")
    if set(document) != set(CHANNEL_CORE_FIELDS):
        _fail("RECEIPT_AUTHORITY_DOCUMENT_FIELDS",
              "the receipt-channel document fields differ from the closed CORE set; the companion "
              "intent digest in particular is never pinned here because the intent already covers "
              "the frozen broker-config bytes")
    if document["schema"] != PUBLICATION_SCHEMA:
        _fail("RECEIPT_AUTHORITY_DOCUMENT_SCHEMA", "a closed receipt-channel publication schema is required")
    for field in ("pipe_name", "installer_image_path", "store_path", "parent_path", "file_name",
                  "witness_parent_path", "witness_file_name", "witness_path",
                  "file_sddl", "parent_sddl", "witness_parent_sddl", "witness_file_sddl"):
        if not isinstance(document[field], str) or not document[field]:
            _fail("RECEIPT_AUTHORITY_DOCUMENT_INVALID", field + " is required")
    if not document["pipe_name"].startswith("\\\\.\\pipe\\"):
        _fail("RECEIPT_AUTHORITY_DOCUMENT_INVALID", "the receipt-channel pipe must be a local named pipe")
    for field in ("verification_key_hex", "expected_plan_sha256",
                  "installer_image_sha256", "installer_image_security_sha256",
                  "expected_file_sd_sha256", "expected_parent_sd_sha256",
                  "expected_witness_parent_sd_sha256", "expected_witness_sd_sha256"):
        _require_sha(document[field], field)
    if type(document["installer_pid"]) is not int or not 0 < document["installer_pid"] <= 0xFFFFFFFF:
        _fail("RECEIPT_AUTHORITY_DOCUMENT_INVALID", "installer_pid must be a positive DWORD")
    if not isinstance(document["installer_birth_filetime_hex"], str) or not _FILETIME_HEX.fullmatch(
            document["installer_birth_filetime_hex"]):
        _fail("RECEIPT_AUTHORITY_DOCUMENT_INVALID",
              "installer_birth_filetime_hex must be a raw 100ns creation FILETIME in 16 lowercase hex digits")
    for field in ("expected_file_id", "expected_parent_file_id", "volume_serial",
                  "witness_volume_serial", "expected_witness_parent_file_id",
                  "expected_witness_file_id"):
        if type(document[field]) is not int or document[field] < 0:
            _fail("RECEIPT_AUTHORITY_DOCUMENT_INVALID", field + " must be a non-negative integer")
    return dict(document)


def receipt_channel_core_sha256(document: Mapping[str, Any]) -> str:
    """The digest the profile/config chain must pin for one publication."""
    validated = validate_receipt_channel_document(document)
    return ch.canonical_sha256({field: validated[field] for field in CHANNEL_CORE_FIELDS})


# ---------------------------------------------------------------------------
# Owner side
# ---------------------------------------------------------------------------


def provision_companion_receipt_authority(installer: Any) -> dict:
    """Mint and bind the install-session signing authority BEFORE any effect.

    The private half lives only on the owner instance (installer._receipt_signing,
    owned by the companion-receipts module); only the public verification material
    is returned for the materialization lane to pin. One-shot and pre-apply by the
    companion-receipts rules; a post-effect call stays a refusal.
    """
    rcpts._guard_installer(installer)
    authority = rcpts.mint_receipt_signing_authority()
    rcpts.provision_receipt_signing_authority(installer, authority)
    return {"schema": PUBLICATION_SCHEMA,
            "verification_key_hex": authority.public_key.hex(),
            "verification_key_sha256": authority.public_key_sha256}


def provision_bootstrap_receipt_authority(configuration: Any) -> dict:
    """Mint the install-session signing authority under the ORIGINAL Bootstrap owner.

    This is the chronology-correct mint for the config-pinned trust chain: the
    Bootstrap's apply_configuration pass freezes the trusted profile and broker
    config BEFORE Bootstrap.install_companion constructs any
    CompanionServiceInstaller, so the key that the publication pins cannot be
    minted through an installer instance. The private half is retained only on
    this original's materialization configuration object
    (configuration._receipt_authority) from before compile() freezes the config
    bytes until bind_companion_receipt_authority moves the SAME object onto the
    companion installer before its first effect. It never leaves the process and
    is one-shot: a second mint through the same original is refused, and the
    installer-side rule (one binding, strictly pre-effect) is unchanged.
    """
    existing = getattr(configuration, "_receipt_authority", None)
    if existing is not None:
        _fail("RECEIPT_AUTHORITY_SIGNING_EXISTS",
              "one install-session signing authority per original Bootstrap; it is minted before "
              "the configuration compiles and never replaced")
    authority = rcpts.mint_receipt_signing_authority()
    configuration._receipt_authority = authority
    return {"schema": PUBLICATION_SCHEMA,
            "verification_key_hex": authority.public_key.hex(),
            "verification_key_sha256": authority.public_key_sha256}


def _owner_channel_pin(identity_api: Any) -> dict:
    """Measure the current (owning Bootstrap) process: pid, birth, image, TokenUser.

    These are the values the sink later re-derives from the transport peer; they
    must be authored into the pinned CORE by the original owner itself, never
    copied from a peer claim.
    """
    if identity_api is None:
        _fail("RECEIPT_AUTHORITY_OWNER_IDENTITY_UNKNOWN", "the owner identity_api is required")
    try:
        pid = identity_api.current_process_id()
        row = identity_api.process_identity(pid)
    except BaseException as exc:
        raise ReceiptAuthorityError(
            "RECEIPT_AUTHORITY_OWNER_IDENTITY_UNKNOWN",
            "the owning Bootstrap process identity could not be measured") from exc
    if type(pid) is not int or not 0 < pid < 2**32:
        _fail("RECEIPT_AUTHORITY_OWNER_IDENTITY_UNKNOWN", "the owner PID measurement is not a real PID")
    birth_hex = ch._proven_birth(row)
    image = row.get("image_path")
    if not isinstance(image, str) or not image:
        _fail("RECEIPT_AUTHORITY_OWNER_IDENTITY_UNKNOWN", "the owner image path was not measured")
    actor = ch._require_sid(row.get("token_user_sid"), "owner TokenUser")
    return {"pid": pid, "birth_filetime_hex": birth_hex, "image_path": image,
            "actor_user_sid": actor}


def provision_companion_receipt_store(*, native: Any, identity_api: Any, installer: Any,
                                      store_parent_path: str, store_file_name: str,
                                      witness_parent_path: str, witness_file_name: str) -> dict:
    """Run the store lane's one-pass provisioning with owner-derived SIDs.

    The daemon SID3 pin is the approved plan's primary_service_sid (the same pin
    the companion lifecycle re-proves live at install); the actor SID is this
    process's measured TokenUser. The sealed parent directory must already exist
    under the store lane's parent-DACL model, and this must run while no daemon
    holds the store pins (before the primary service starts). One pass only:
    provision_receipt_store never adopts or repairs an existing object.
    """
    rcpts._guard_installer(installer)
    if getattr(installer, "_receipt_signing", None) is None:
        _fail("RECEIPT_AUTHORITY_SIGNING_MISSING",
              "provision_companion_receipt_authority must bind the install-session key before "
              "the receipt store exists, because the CORE that pins the store also pins the key")
    if installer.state not in {"NEW", "PREPARED", "APPLYING", "PARTIAL_KNOWN", "INSTALLED_STOPPED"}:
        _fail("RECEIPT_AUTHORITY_PROVISION_STATE",
              "the receipt store is provisioned by the original owner between static install and "
              "the first service start, never during or after the transfer/restore window")
    pin = _owner_channel_pin(identity_api)
    return st.provision_receipt_store(
        native=native, parent_path=store_parent_path, file_name=store_file_name,
        witness_parent_path=witness_parent_path, witness_file_name=witness_file_name,
        daemon_service_sid=installer.intent.primary_service_sid,
        actor_user_sid=pin["actor_user_sid"])


def build_receipt_channel_publication(*, installer: Any, identity_api: Any,
                                      store_completion: Mapping[str, Any],
                                      pipe_name: str) -> dict:
    """The CORE-pin-able publication built only from this owner's own measurements.

    Requires the bound signing authority and the store provisioning completion
    produced for this same owner (its actor SID must be this process's measured
    TokenUser and its daemon SID must be the plan-pinned SID3). The installer
    image content/descriptor digests are read through the identity API so the
    sink's later re-read of the same pins matches what was pinned, not a guess.
    """
    rcpts._guard_installer(installer)
    signing = getattr(installer, "_receipt_signing", None)
    if type(signing) is not rcpts.ReceiptSigningAuthority:
        _fail("RECEIPT_AUTHORITY_SIGNING_MISSING",
              "the publication pins the install-session verification key; the authority must be "
              "provisioned on this owner first")
    if not isinstance(store_completion, Mapping) or store_completion.get("schema") != st.PROVISION_SCHEMA:
        _fail("RECEIPT_AUTHORITY_PROVISION_RECORD",
              "the publication embeds the exact store/witness provisioning completion pins")
    pin = _owner_channel_pin(identity_api)
    if store_completion["primary_service_sid"] != installer.intent.primary_service_sid.casefold():
        _fail("RECEIPT_AUTHORITY_PROVISION_RECORD",
              "the provisioned store daemon SID differs from the approved plan's pinned SID3")
    if store_completion["actor_user_sid"] != pin["actor_user_sid"]:
        _fail("RECEIPT_AUTHORITY_PROVISION_RECORD",
              "the provisioned store actor differs from this owner's measured TokenUser")
    try:
        image_sha = identity_api.file_sha256(pin["image_path"])
        image_sd = identity_api.file_security_sha256(pin["image_path"])
    except BaseException as exc:
        raise ReceiptAuthorityError(
            "RECEIPT_AUTHORITY_IMAGE_UNKNOWN",
            "the owner executable content/descriptor pins could not be measured") from exc
    document = {"schema": PUBLICATION_SCHEMA, "pipe_name": pipe_name,
                "verification_key_hex": signing.public_key.hex(),
                "expected_plan_sha256": installer.plan.sha256,
                "installer_pid": pin["pid"],
                "installer_birth_filetime_hex": pin["birth_filetime_hex"],
                "installer_image_path": pin["image_path"],
                "installer_image_sha256": image_sha,
                "installer_image_security_sha256": image_sd}
    for field in STORE_COMPLETION_FIELDS:
        document[field] = store_completion[field]
    return validate_receipt_channel_document(document)


def build_bootstrap_receipt_channel_publication(*, configuration: Any, identity_api: Any,
                                                store_completion: Mapping[str, Any],
                                                pipe_name: str, plan_sha256: str,
                                                primary_service_sid: str) -> dict:
    """The CORE-pin-able publication built by the ORIGINAL Bootstrap at compile time.

    Same closed document as build_receipt_channel_publication, but authored from
    the Bootstrap's own facts, because the companion installer does not exist
    yet when the five config bytes freeze: the key is the compile-time ephemeral
    retained on the configuration, the plan digest is this Bootstrap's approved
    plan bytes (exactly the primary_plan_sha256 every companion receipt later
    signs), the SID3 pin is the ORIGINAL measured LookupAccountNameW result of
    this installation, and the store/witness pins are the completion this owner
    just read back from its own created objects. The owner pid/birth/image/
    TokenUser are measured by identity_api in this process, the same values the
    channel client re-derives at transfer and the sink re-derives from the
    transport peer.
    """
    signing = getattr(configuration, "_receipt_authority", None)
    if type(signing) is not rcpts.ReceiptSigningAuthority:
        _fail("RECEIPT_AUTHORITY_SIGNING_MISSING",
              "provision_bootstrap_receipt_authority must mint the install-session key on this "
              "configuration before the publication can pin its verification key")
    if not isinstance(store_completion, Mapping) or store_completion.get("schema") != st.PROVISION_SCHEMA:
        _fail("RECEIPT_AUTHORITY_PROVISION_RECORD",
              "the publication embeds the exact store/witness provisioning completion pins")
    if not isinstance(plan_sha256, str) or not _SHA.fullmatch(plan_sha256):
        _fail("RECEIPT_AUTHORITY_DOCUMENT_INVALID",
              "plan_sha256 must be the approved original Bootstrap plan digest")
    daemon = ch._require_sid(primary_service_sid, "primary_service_sid")
    if store_completion["primary_service_sid"] != daemon:
        _fail("RECEIPT_AUTHORITY_PROVISION_RECORD",
              "the provisioned store daemon SID differs from this original's measured service SID")
    pin = _owner_channel_pin(identity_api)
    if store_completion["actor_user_sid"] != pin["actor_user_sid"]:
        _fail("RECEIPT_AUTHORITY_PROVISION_RECORD",
              "the provisioned store actor differs from this owner's measured TokenUser")
    try:
        image_sha = identity_api.file_sha256(pin["image_path"])
        image_sd = identity_api.file_security_sha256(pin["image_path"])
    except BaseException as exc:
        raise ReceiptAuthorityError(
            "RECEIPT_AUTHORITY_IMAGE_UNKNOWN",
            "the owner executable content/descriptor pins could not be measured") from exc
    document = {"schema": PUBLICATION_SCHEMA, "pipe_name": pipe_name,
                "verification_key_hex": signing.public_key.hex(),
                "expected_plan_sha256": plan_sha256,
                "installer_pid": pin["pid"],
                "installer_birth_filetime_hex": pin["birth_filetime_hex"],
                "installer_image_path": pin["image_path"],
                "installer_image_sha256": image_sha,
                "installer_image_security_sha256": image_sd}
    for field in STORE_COMPLETION_FIELDS:
        document[field] = store_completion[field]
    return validate_receipt_channel_document(document)


def bind_companion_receipt_authority(bootstrap: Any, installer: Any) -> dict:
    """Hand the SAME ephemeral key to the companion before its first effect.

    Main-lane call site: inside Bootstrap.install_companion, directly after the
    CompanionServiceInstaller construction and before prepare()/apply()
    (_windows_host_bootstrap is owned by the main lane; the binding report from
    cross_validate_companion carries receipt_channel_core_sha256, None when the
    plan published no receipt channel, so the lifecycle can decide explicitly).
    The companion-receipts lane keeps its own rule that the authority binds once
    and strictly pre-effect. A receipt-less original has no pinned publication,
    so binding refuses here and that install stays on the honest unsealed/
    BLOCKED receipt path; nothing is silently half-sealed.

    Independently rechecked before anything binds: the retained publication is
    re-validated against its own closed contract and its CORE digest recomputed
    against the digest this original compiled; the authority's public half must
    be exactly the verification key that CORE carries; the installer's plan
    digest and SID3 must be the ones the publication measured; and the FROZEN
    broker config bytes this original wrote must still parse closed, hash to the
    profile-pinned broker config core, and carry byte-equal the retained
    publication. A configuration whose compile-time state was swapped in memory
    after the freeze therefore cannot hand over a key the daemon's later pin
    check would refuse.
    """
    rcpts._guard_installer(installer)
    if (getattr(installer, "plan", None) is not getattr(bootstrap, "intent", None)
            or getattr(installer, "backend", None) is not getattr(bootstrap, "backend", None)):
        _fail("RECEIPT_AUTHORITY_OWNER_BIND",
              "the installer must be this original Bootstrap's own companion under its approved "
              "plan bytes and same audited backend owner")
    configuration = getattr(bootstrap, "_configuration", None)
    authority = None if configuration is None else getattr(configuration, "_receipt_authority", None)
    if type(authority) is not rcpts.ReceiptSigningAuthority:
        _fail("RECEIPT_AUTHORITY_UNPINNED",
              "this original's compile never minted and pinned an install-session verification "
              "key; the companion has no sealed-receipt trust chain and must stay on the "
              "fail-closed BLOCKED path")
    publication = getattr(configuration, "_receipt_publication", None)
    pinned_core = getattr(configuration, "_receipt_core", None)
    if publication is None or pinned_core is None:
        _fail("RECEIPT_AUTHORITY_UNPINNED",
              "this original's compile published no receipt-channel document; the minted key has "
              "no pinned CORE to ride and the install must stay on the fail-closed BLOCKED path")
    validated = validate_receipt_channel_document(publication)
    if receipt_channel_core_sha256(validated) != pinned_core:
        _fail("RECEIPT_AUTHORITY_CORE_MISMATCH",
              "recomputing the receipt-channel CORE from the retained publication does not "
              "reproduce the digest this original compiled")
    if authority.public_key.hex() != validated["verification_key_hex"]:
        _fail("RECEIPT_AUTHORITY_KEY_MISMATCH",
              "the retained signing key is not the verification key the pinned CORE carries")
    if (str(getattr(installer.intent, "primary_service_sid", "")).casefold()
            != validated["primary_service_sid"]
            or getattr(installer.plan, "sha256", None) != validated["expected_plan_sha256"]):
        _fail("RECEIPT_AUTHORITY_COMPANION_BIND",
              "the installer's approved plan digest or pinned SID3 differs from the publication "
              "this original measured")
    # The publication is only trusted because it rode this original's FROZEN
    # broker config bytes: re-parse those bytes and re-derive both digests from
    # them instead of trusting any retained in-memory copy alone.
    from . import _windows_scm_config_materialization as materialization
    from . import _windows_t037_privileged_broker as broker
    resolved = getattr(configuration, "resolved", None)
    frozen = {} if resolved is None else dict(resolved.files)
    raw = frozen.get(materialization.BROKER_CONFIG_PATH)
    pinned_broker_core = getattr(configuration, "_broker_core", None)
    if raw is None or pinned_broker_core is None:
        _fail("RECEIPT_AUTHORITY_CONFIG_UNBOUND",
              "the receipt-channel publication must be carried inside this original's frozen "
              "broker config bytes before its key can bind a companion")
    try:
        document = materialization._broker_document(raw)
    except (ValueError, RuntimeError) as exc:  # BootstrapError is a RuntimeError
        raise ReceiptAuthorityError(
            "RECEIPT_AUTHORITY_FROZEN_BROKER_CONFIG",
            "the frozen broker config bytes no longer parse as the closed broker document") from exc
    try:
        broker_core = broker.config_core_sha256(document)
    except ExecutionContractError as exc:
        raise ReceiptAuthorityError(
            "RECEIPT_AUTHORITY_FROZEN_BROKER_CONFIG",
            "the frozen broker config bytes fail the closed broker document contract") from exc
    if broker_core != pinned_broker_core:
        _fail("RECEIPT_AUTHORITY_BROKER_CORE_MISMATCH",
              "the frozen broker config core differs from the digest the compile bound")
    if document.get("receipt_channel") != validated:
        _fail("RECEIPT_AUTHORITY_PUBLICATION_DRIFT",
              "the publication inside the frozen broker config bytes differs from the retained "
              "publication this original measured and minted")
    rcpts.provision_receipt_signing_authority(installer, authority)
    return {"schema": "comsol-mcp.windows-bootstrap-receipt-authority-binding/1",
            "verification_key_sha256": authority.public_key_sha256,
            "receipt_channel_core_sha256": receipt_channel_core_sha256(validated)}


class CompanionReceiptAuthoritySession:
    """The owner process's one transfer lane: exact APPLY, then exact RESTORE.

    Every receipt travels as the installer's own minted object (never a dict,
    file or daemon-side copy): the channel client constructor refuses anything
    else. One session binds to one installer for the whole install session; the
    first unproven outcome fences the session forever -- no replay, no retry,
    only reconciliation against the daemon's durable audit. RESTORE is refused
    unless the exact APPLY was accepted through this session first, and both
    transfers require the primary ControlDaemon to be RUNNING: the client
    re-proves live SCM running PID == transport peer PID == the pinned SID3
    service image before any receipt byte commits, so the all-stopped-then-
    transfer sequence simply cannot happen.
    """

    APPLY_STATES = frozenset({"INSTALLED_STOPPED", "SERVICES_RUNNING", "SERVICES_STOPPED"})

    def __init__(self, *, installer: Any, identity_api: Any,
                 transport_factory: Callable[[], Any]) -> None:
        rcpts._guard_installer(installer)
        if identity_api is None or not callable(transport_factory):
            _fail("RECEIPT_AUTHORITY_TRANSPORT_REQUIRED",
                  "the session requires the identity API and a transport factory for the pinned "
                  "receipt pipe; without them no authenticated session can exist")
        signing = getattr(installer, "_receipt_signing", None)
        if type(signing) is not rcpts.ReceiptSigningAuthority:
            _fail("RECEIPT_AUTHORITY_SIGNING_MISSING",
                  "the session can only transfer receipts sealed by a provisioned install-session "
                  "signing authority")
        if getattr(installer, "_receipt_transfer_session", None) is not None:
            _fail("RECEIPT_AUTHORITY_SESSION_EXISTS",
                  "one authority transfer session per original owner; a second in-process session "
                  "would evade the owner-side pairing fence")
        installer._receipt_transfer_session = self
        self.installer = installer
        self._identity = identity_api
        self._transport_factory = transport_factory
        self._signing = signing
        self._apply_record: dict | None = None
        self._restore_record: dict | None = None
        self._fence: str | None = None

    def _begin(self, phase: str) -> Any:
        if self._fence is not None:
            _fail(self._fence,
                  "this authority session already carries an unproven transfer outcome; the "
                  "outcome stays UNKNOWN and is reconciled against the daemon audit, never by "
                  "replaying a receipt through a new session here")
        apply_receipt = self.installer._apply_receipt
        if apply_receipt is None:
            _fail("RECEIPT_AUTHORITY_APPLY_UNMINTED",
                  "the owner has not minted its APPLY receipt; nothing may be transferred")
        if phase == "APPLY":
            if self._apply_record is not None:
                _fail("RECEIPT_AUTHORITY_APPLY_DONE",
                      "the exact APPLY was already accepted through this session; a second "
                      "presentation is a replay and stays refused")
            if self.installer.state not in self.APPLY_STATES:
                _fail("RECEIPT_AUTHORITY_APPLY_STATE",
                      "the APPLY transfer runs after apply() completed and before the companion "
                      "RESTORE window")
            return apply_receipt
        if self._apply_record is None:
            _fail("RECEIPT_AUTHORITY_APPLY_UNACCEPTED",
                  "the RESTORE may only follow the exact APPLY this session transferred and had "
                  "accepted while the primary service is running")
        restore_receipt = self.installer._restore_receipt
        if (restore_receipt is None or not self.installer.restore_started
                or self.installer.state != "RESTORED"):
            _fail("RECEIPT_AUTHORITY_RESTORE_STATE",
                  "the RESTORE transfer requires this owner's completed restore() (companion "
                  "stopped/deleted and genuine RESTORE minted) while the primary is still running")
        if self._restore_record is not None:
            _fail("RECEIPT_AUTHORITY_RESTORE_DONE",
                  "the exact RESTORE was already accepted through this session; no replay exists")
        if (restore_receipt._body.get("source_apply_receipt_sha256")
                != self._apply_record["receipt_sha256"]):
            _fail("RECEIPT_AUTHORITY_PAIR_MISMATCH",
                  "the RESTORE receipt does not chain to the APPLY this session accepted")
        return restore_receipt

    def _run(self, phase: str) -> dict:
        receipt = self._begin(phase)
        client = ch.BootstrapReceiptTransferClient(
            installer=self.installer, receipt=receipt, signing=self._signing,
            transport_factory=self._transport_factory, identity_api=self._identity)
        try:
            client.open()
            record = client.transfer()
        except BaseException as exc:
            self._fence = getattr(exc, "code", None) or "RECEIPT_AUTHORITY_TRANSFER_UNKNOWN"
            try:
                client.close()
            except BaseException:
                pass
            raise
        try:
            client.close()
        except BaseException as exc:
            # The daemon commit is durable and the record is returned, but the
            # channel close is unproven: the session is fenced and nothing else
            # may use it.
            self._fence = "RECEIPT_AUTHORITY_CLOSE_UNKNOWN"
            raise ReceiptAuthorityError(
                "RECEIPT_AUTHORITY_CLOSE_UNKNOWN",
                "the accepted transfer is durable but the channel close is unproven; the pipe "
                "handle state is not re-openable and this session is fenced") from exc
        if phase == "APPLY":
            self._apply_record = record
        else:
            self._restore_record = record
        return record

    def transfer_apply(self) -> dict:
        """Transfer this owner's exact signed APPLY over the authenticated pipe."""
        return self._run("APPLY")

    def transfer_restore(self) -> dict:
        """Transfer the paired genuine RESTORE while the primary service still runs."""
        return self._run("RESTORE")

    def state(self) -> dict:
        def phase(record: "dict | None") -> str:
            if record is not None:
                return "ACCEPTED"
            return "UNKNOWN" if self._fence is not None else "NOT_SENT"
        return {"apply": phase(self._apply_record), "restore": phase(self._restore_record),
                "fence": self._fence}

    def completed_pair(self) -> dict:
        """The durable APPLY/RESTORE pair this owner transferred, or a refusal."""
        if self._apply_record is None or self._restore_record is None:
            _fail("RECEIPT_AUTHORITY_PAIR_INCOMPLETE",
                  "the completed APPLY/RESTORE pair is not proven through this session; the "
                  "durable daemon ledger remains the reconciliation authority")
        return {"schema": "comsol-mcp.windows-bootstrap-receipt-authority-pair/1",
                "apply_record": dict(self._apply_record),
                "restore_record": dict(self._restore_record),
                "pair_sha256": ch.canonical_sha256(
                    {"apply_receipt_sha256": self._apply_record["receipt_sha256"],
                     "restore_receipt_sha256": self._restore_record["receipt_sha256"]})}


# ---------------------------------------------------------------------------
# Daemon side
# ---------------------------------------------------------------------------


class CompanionReceiptDaemonStack:
    """The constructed daemon lane: authority, pinned plan, durable ledger, sink."""

    def __init__(self, *, authority: Any, store_plan: Any, ledger: Any, sink: Any,
                 receipt_channel_core_sha256: str) -> None:
        self.authority = authority
        self.store_plan = store_plan
        self.ledger = ledger
        self.sink = sink
        self.receipt_channel_core_sha256 = receipt_channel_core_sha256

    def pipe_sddl(self) -> str:
        """The only accepted receipt-pipe DACL for the daemon's pipe creation."""
        return ch.build_pipe_sddl(self.authority)

    def serve_next(self, transport: Any) -> dict:
        """Serve one authenticated HELLO+TRANSFER session on a fresh pipe connection."""
        return self.sink.serve_session(transport)

    def close(self) -> None:
        self.ledger.close()


def build_daemon_receipt_stack(*, receipt_channel_document: Mapping[str, Any],
                               expected_receipt_core_sha256: str,
                               trusted_broker_identity: Mapping[str, Any],
                               identity_api: Any, store_native: Any) -> CompanionReceiptDaemonStack:
    """Construct the daemon's authority/ledger/sink from pinned values only.

    expected_receipt_core_sha256 must come from the daemon's trusted context --
    the profile-pinned digest of the exact publication the original owner
    built. Without that pin, or without the sealed store objects and a proven
    restricted SID3 token, nothing is constructed and the daemon stays fail
    closed. The broker/primary service pins come from the trusted profile lane;
    the receipt document is re-bound against them at transfer time by the
    unmodified leaf validator, and the companion intent stays unpinned (None)
    per the cycle rule while still being bound by signature, envelope/document
    agreement and the ledger's APPLY chaining.
    """
    document = validate_receipt_channel_document(receipt_channel_document)
    document_core = ch.canonical_sha256({field: document[field] for field in CHANNEL_CORE_FIELDS})
    if (not isinstance(expected_receipt_core_sha256, str)
            or not _SHA.fullmatch(expected_receipt_core_sha256)
            or expected_receipt_core_sha256 != document_core):
        _fail("RECEIPT_AUTHORITY_CORE_PIN_MISMATCH",
              "the receipt-channel document differs from the CORE digest pinned by this daemon's "
              "trusted profile chain; a self-supplied document is never authority")
    if not isinstance(trusted_broker_identity, Mapping) or set(trusted_broker_identity) != TRUSTED_IDENTITY_FIELDS:
        _fail("RECEIPT_AUTHORITY_TRUSTED_IDENTITY_INVALID",
              "the daemon must supply its already-trusted broker/primary identity pins from the "
              "profile chain, with the closed field set")
    for field in ("primary_service_name", "primary_service_sid", "broker_service_name",
                  "broker_service_sid", "broker_binary_path"):
        if not isinstance(trusted_broker_identity[field], str) or not trusted_broker_identity[field]:
            _fail("RECEIPT_AUTHORITY_TRUSTED_IDENTITY_INVALID", field + " is required")
    for field in ("broker_binary_sha256", "broker_service_security_sha256"):
        _require_sha(trusted_broker_identity[field], field)
    completion = {"schema": st.PROVISION_SCHEMA,
                  **{field: document[field] for field in STORE_COMPLETION_FIELDS}}
    if completion["primary_service_sid"] != trusted_broker_identity["primary_service_sid"].casefold():
        _fail("RECEIPT_AUTHORITY_IDENTITY_CROSS_BIND",
              "the pinned store daemon SID differs from the profile-pinned SID3 service identity")
    if completion["expected_owner_sid"] != completion["actor_user_sid"]:
        _fail("RECEIPT_AUTHORITY_IDENTITY_CROSS_BIND",
              "the pinned store owner differs from the pinned Bootstrap actor")
    store_plan = st.ReceiptStorePlan.from_provisioning(
        completion, primary_plan_sha256=document["expected_plan_sha256"], intent_sha256=None)
    authority = ch.TrustedChannelAuthority(
        pipe_name=document["pipe_name"],
        actor_user_sid=document["actor_user_sid"],
        installer_image_path=document["installer_image_path"],
        installer_image_sha256=document["installer_image_sha256"],
        installer_image_security_sha256=document["installer_image_security_sha256"],
        installer_pid=document["installer_pid"],
        installer_birth_filetime_hex=document["installer_birth_filetime_hex"],
        verification_key_hex=document["verification_key_hex"],
        primary_service_name=trusted_broker_identity["primary_service_name"],
        primary_service_sid=trusted_broker_identity["primary_service_sid"],
        broker_service_name=trusted_broker_identity["broker_service_name"],
        broker_service_sid=trusted_broker_identity["broker_service_sid"],
        broker_binary_path=trusted_broker_identity["broker_binary_path"],
        broker_binary_sha256=trusted_broker_identity["broker_binary_sha256"],
        broker_service_security_sha256=trusted_broker_identity["broker_service_security_sha256"],
        # Cycle rule: never pin the companion intent digest here; the intent
        # covers the frozen broker-config bytes. Intent binding comes from the
        # signature domain, the envelope/document agreement and APPLY chaining.
        expected_intent_sha256=None,
        expected_plan_sha256=document["expected_plan_sha256"])
    ledger = st.CompanionReceiptLedger(native=store_native, identity_api=identity_api,
                                       authority=authority, plan=store_plan)
    sink = ch.BootstrapReceiptSink(authority=authority, identity_api=identity_api,
                                   ledger=ledger, require_durable_ledger=True)
    return CompanionReceiptDaemonStack(authority=authority, store_plan=store_plan,
                                       ledger=ledger, sink=sink,
                                       receipt_channel_core_sha256=document_core)
