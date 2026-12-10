"""Bootstrap-owned APPLY/RESTORE receipts for the companion (SID1 broker) service.

The genuine companion SCM acts belong to the original elevated Bootstrap owner
(CompanionServiceInstaller in _windows_host_bootstrap): CreateServiceW, the
SERVICE_SID_INFO 0->1 write, the pinned query-only service DACL
(READ_CONTROL|SERVICE_QUERY_CONFIG|SERVICE_QUERY_STATUS 0x20005 for the primary
service SID), the actual LookupAccountNameW binding and the full post-effect
comparison are performed and read back by that owner in one process, and the
one-shot restore deletes through the ORIGINAL retained CreateService handle and
confirms ERROR_SERVICE_DOES_NOT_EXIST absence. These receipts record exactly
that effect/readback order and nothing else: a receipt never records an
observation as an effect, never adopts a service by name, never widens a right
and never fabricates an APPLY the owner cannot bind to its own audited journal.

Why these receipts are in-process only (cross-process linkage is BLOCKED and
NOT wired to production call sites): the companion is created already
UNRESTRICTED, so the SID3 ControlDaemon query lane (_windows_scm_broker_sid) can
never mint a real 0->1 APPLY receipt -- its pinned 0x20005 grant cannot even open
the service with SERVICE_CHANGE_CONFIG, and the daemon's query-only SCM grant
carries no creation provenance, so the live SID1 state is an observation, never
an effect witness. The transfer mechanism itself now exists: this module carries
the signing-at-mint half (an install-session Ed25519 authority whose private key
lives only in the owning process) and _windows_bootstrap_receipt_channel carries
the authenticated mutual-peer channel, verification at read, one-shot ledger and
UNKNOWN-on-loss rules. What remains BLOCKED is the trust-pin source and the
production call sites: the daemon's verification key, the pinned Bootstrap actor
and installer-image digests, and the channel pipe name must arrive through the
broker config CORE / materialization (owned by another unit), and
_windows_host_bootstrap.py (owned by another unit) does not yet provision the
authority or open a transfer session. Until that integration lands,
external_receipt_authority() fails closed for every bare document and the
daemon-side gate in _windows_scm_broker_sid verify_bootstrap_companion_receipt
refuses everything; original-owner verification is performed only by the minting
installer instance itself.

Authority contract: each receipt object carries a private back-reference to the
exact CompanionServiceInstaller instance that minted it -- never a name, dict
or file. original-owner verification re-reads that owner's retained state
(state machine, effect journal, service handle) and the live service image,
tolerating only the QueryServiceStatusEx runtime counters Windows itself may
change. Receipts are one-shot per owner, are never replayed, are not
reconstructable from their serialized document, and any ambiguity fails closed
through the owning installer's UNKNOWN state machine.
"""
from __future__ import annotations

import re
import threading

from . import _windows_host_bootstrap as b
from ._windows_bootstrap_receipt_channel import (
    ReceiptSigningAuthority, new_receipt_signing_authority, transfer_sign_message)

APPLY_SCHEMA = "comsol-mcp.windows-bootstrap-companion-apply-receipt/1"
RESTORE_SCHEMA = "comsol-mcp.windows-bootstrap-companion-restore-receipt/1"
RECEIPT_SCOPE = "BOOTSTRAP_IN_PROCESS_ORIGINAL_OWNER"
# Stages are recorded only after the owning installer completed and read back
# that stage; the closed order below is also the enforced order in apply().
EFFECT_STAGES_APPLY = ("SERVICE_CREATED_READBACK", "SID_TYPE_SET_READBACK",
                       "SERVICE_DACL_PINNED_READBACK", "SERVICE_SID_LOOKUP",
                       "FULL_COMPARE", "PRIMARY_UNTOUCHED")
EFFECT_STAGES_RESTORE = ("PRE_DELETE_COMPARE", "PRIMARY_UNTOUCHED_PRE",
                         "APPLY_RECEIPT_VERIFIED", "DELETE_VIA_ORIGINAL_HANDLE",
                         "HANDLE_KNOWN_CLOSED", "NAME_ABSENT_READBACK",
                         "FILES_REPINNED", "PRIMARY_UNTOUCHED_POST")
EXTERNAL_PROOF_GAP = (
    "cross-process consumption of a Bootstrap companion effect receipt requires the install-"
    "session signed-transfer channel (_windows_bootstrap_receipt_channel) AND the trusted pin "
    "integration that supplies the daemon its verification key, pinned Bootstrap actor and "
    "installer-image digests and the channel pipe binding through the profile-pinned broker "
    "config CORE, plus provisioning and transfer call sites in _windows_host_bootstrap; none "
    "of those production call sites exist yet, so a bare document -- even byte-identical to a "
    "genuine receipt body -- is never authority; a receipt body digest alone detects tampering "
    "only")
_HEX64 = re.compile(r"\A[0-9a-f]{64}\Z")
_MINT = object()  # private token; receipt objects are mint-only, never caller-constructible


class CompanionReceipt:
    """One closed effect receipt bound to the minting installer instance."""

    __slots__ = ("_installer", "_body", "receipt_sha256", "_created_image", "_primary_image",
                 "_signature", "_transfer_lock", "_transfer_claimed")

    def __init__(self, token, installer, body, created_image, primary_image, signature=None):
        if token is not _MINT:
            b.fail("ORIGINAL_OWNER", "companion receipts are minted only by the original owner")
        if signature is not None and (type(signature) is not bytes or len(signature) != 64):
            b.fail("COMPANION_RECEIPT_MINT", "the transfer signature must be 64 raw bytes")
        self._installer, self._body = installer, body
        self.receipt_sha256 = b.digest(b.canonical(body))
        self._created_image, self._primary_image = created_image, primary_image
        self._signature = signature
        self._transfer_lock = threading.Lock()
        self._transfer_claimed = False

    def _claim_transfer_once(self):
        """Reserve this original receipt before any channel opening attempt.

        This owner-process fence prevents accidentally retrying through a fresh
        client after an unknown outcome. It is not a durable receiver-side
        anti-replay ledger or proof against a compromised owner process.
        """
        with self._transfer_lock:
            if self._transfer_claimed:
                return False
            self._transfer_claimed = True
            return True

    @property
    def signature(self):
        """The install-session Ed25519 seal, present only when an authority was provisioned.

        The signature is deliberately NOT part of the body or document(): the body digest
        stays exactly the minted value, and the channel binds document, digest and signature
        together in one envelope that the daemon verifies against its pinned verification key.
        """
        return self._signature

    @property
    def schema(self):
        return self._body["schema"]

    def document(self):
        """Tamper-evident serialized body for a future authenticated channel.

        The document is transport evidence only: external_receipt_authority()
        refuses it until cross-process original-owner proof exists.
        """
        return {**self._body, "receipt_sha256": self.receipt_sha256}


def _guard_installer(installer):
    if (type(installer) is not b.CompanionServiceInstaller
            or installer._seal not in {b._SEAL, b._TEST_SEAL}
            or installer.owner is not installer.backend.owner
            or installer.owner.api is not installer.backend):
        b.fail("ORIGINAL_OWNER", "companion receipts bind only the original installer owner")
    installer.owner.check()


def image_projection(image):
    row = dict(image)
    if type(row.get("raw_sd")) is bytes:
        from ._windows_t037_native import canonical_security_descriptor_sha256
        row["raw_sd"] = canonical_security_descriptor_sha256(row["raw_sd"])
    return row


def image_digest(image):
    return b.digest(b.canonical(image_projection(image)))


def _file_pins(installer):
    rows = []
    for path, (identity, size, sha256, sd_sha256) in installer.file_images.items():
        rows.append({"path": path, "identity": list(identity), "size": size,
                     "sha256": sha256, "security_sha256": sd_sha256})
    return sorted(rows, key=lambda row: b.ntpath.normcase(row["path"]))


def file_pins_digest(installer):
    return b.digest(b.canonical(_file_pins(installer)))


def _expected_stage(installer, journal, stages):
    index = stages.index(journal[-1]["stage"]) + 1 if journal else 0
    # APPLY_RECEIPT_VERIFIED can only be recorded by an owner whose APPLY was
    # sealed; a PARTIAL_KNOWN install still restores (the delete is real) but
    # skips exactly that one stage and can never mint a RESTORE receipt.
    if (index < len(stages) and stages[index] == "APPLY_RECEIPT_VERIFIED"
            and installer._apply_receipt is None):
        index += 1
    return stages[index] if index < len(stages) else None


def record_effect(installer, stage, readback_sha256):
    """Append one completed-and-read-back stage to the owner's effect journal."""
    _guard_installer(installer)
    if stage in EFFECT_STAGES_APPLY:
        journal, stages = installer._effect_journal, EFFECT_STAGES_APPLY
    elif stage in EFFECT_STAGES_RESTORE:
        journal, stages = installer._restore_journal, EFFECT_STAGES_RESTORE
    else:
        b.fail("COMPANION_RECEIPT_STAGE", "effect stage must follow the closed readback order")
    if (_expected_stage(installer, journal, stages) != stage
            or type(readback_sha256) is not str or not _HEX64.fullmatch(readback_sha256)):
        b.fail("COMPANION_RECEIPT_STAGE", "effect stage must follow the closed readback order")
    journal.append({"stage": stage, "readback_sha256": readback_sha256})


def _journal_matches(journal, stages):
    return (len(journal) == len(stages)
            and all(row["stage"] == stage and _HEX64.fullmatch(row["readback_sha256"])
                    for row, stage in zip(journal, stages)))


def mint_receipt_signing_authority():
    """One fresh install-session Ed25519 authority for the companion receipt channel.

    The private half must live only inside the owning Bootstrap process from
    provisioning through the APPLY and RESTORE transfers; the public half is what
    the daemon's TrustedChannelAuthority pins.  This function is the mint-side
    half of required proof (2); the daemon-side pin source is still blocked on
    the config/materialization integration (see the module docstring).
    """
    return new_receipt_signing_authority()


def provision_receipt_signing_authority(installer, authority):
    """Bind one signing authority to the owner before any effect; one-shot, never replaced."""
    _guard_installer(installer)
    if (type(authority) is not ReceiptSigningAuthority
            or installer.state not in {"NEW", "PREPARED"}
            or getattr(installer, "_receipt_signing", None) is not None):
        b.fail("COMPANION_RECEIPT_AUTHORITY",
               "the receipt signing authority binds once, before any companion effect")
    installer._receipt_signing = authority
    return True


def _sign_mint(installer, body):
    authority = getattr(installer, "_receipt_signing", None)
    if authority is None:
        return None
    return authority.sign(transfer_sign_message(
        receipt_sha256=b.digest(b.canonical(body)), intent_sha256=installer.intent.sha256,
        primary_plan_sha256=installer.plan.sha256))


def _validate_created_state(installer):
    intent, plan, image = installer.intent, installer.plan, installer.service_image
    if (not installer.apply_started or installer.service is None or installer.restore_started
            or type(image) is not dict or image.get("sid_type") != b.COMPANION_SID_TYPE
            or image.get("account") != b.COMPANION_ACCOUNT or image.get("state") != 1
            or image.get("pid") != 0 or image.get("dependents") != ()
            or type(image.get("raw_sd")) is not bytes
            or installer.service_sid != intent.service_sid
            or type(installer.primary_image) is not dict
            or installer.primary_image.get("sid_type") != b.COMPANION_PRIMARY_SID_TYPE
            or installer.primary_image.get("display") != plan.service_name):
        b.fail("COMPANION_RECEIPT_STATE", "companion apply effect state is not receipt-eligible")
    from ._windows_t037_native import canonical_security_descriptor_sha256
    if canonical_security_descriptor_sha256(image["raw_sd"]) != intent.service_security_sha256:
        b.fail("COMPANION_RECEIPT_STATE", "live companion DACL differs from the plan pin")
    for path, (_identity, size, sha256, sd_sha256) in installer.file_images.items():
        if path == intent.binary_path and (size, sha256, sd_sha256) != (
                intent.binary_size, intent.binary_sha256, intent.binary_security_sha256):
            b.fail("COMPANION_RECEIPT_STATE", "companion binary pin differs from the plan pin")
        if path == intent.config_path and (size, sha256) != (intent.config_size, intent.config_sha256):
            b.fail("COMPANION_RECEIPT_STATE", "companion config pin differs from the plan pin")


def mint_apply_receipt(installer):
    """Seal the completed APPLY only from this owner's own verified state.

    Called by CompanionServiceInstaller.apply() exactly once, after the last
    readback and before the INSTALLED_STOPPED transition; any failure there
    leaves the owner UNKNOWN rather than a receipt without effect proof.
    """
    _guard_installer(installer)
    if (installer.state != "APPLYING" or installer._apply_receipt is not None
            or not _journal_matches(installer._effect_journal, EFFECT_STAGES_APPLY)):
        b.fail("COMPANION_RECEIPT_MINT", "apply receipt requires the completed owner journal")
    _validate_created_state(installer)
    intent, plan = installer.intent, installer.plan
    journal = [dict(row) for row in installer._effect_journal]
    created_projection = image_projection(installer.service_image)
    primary_projection = image_projection(installer.primary_image)
    created_sha = b.digest(b.canonical(created_projection))
    primary_sha = b.digest(b.canonical(primary_projection))
    if (journal[4]["readback_sha256"] != created_sha
            or journal[5]["readback_sha256"] != primary_sha
            or journal[3]["readback_sha256"] != b.digest(b.canonical(installer.service_sid))):
        b.fail("COMPANION_RECEIPT_MINT", "effect journal readbacks differ from the owned readbacks")
    body = {"schema": APPLY_SCHEMA,
            "receipt_scope": RECEIPT_SCOPE,
            "host_change_receipt_equivalent": False,
            "intent_sha256": intent.sha256, "primary_plan_sha256": plan.sha256,
            "service_name": intent.service_name, "display_name": intent.display_name,
            "primary_service_name": intent.primary_service_name,
            "service_sid": installer.service_sid, "primary_service_sid": intent.primary_service_sid,
            "created_sid_type": b.COMPANION_SID_TYPE,
            "created_image": created_projection, "created_resource_sha256": created_sha,
            "created_service_security_sha256": intent.service_security_sha256,
            "primary_image": primary_projection, "primary_subject_sha256": primary_sha,
            "file_pins": _file_pins(installer),
            "effect_journal": journal,
            "service_was_started_by_owner": False,
            "native_start": "NOT_RUN"}
    receipt = CompanionReceipt(_MINT, installer, body,
                               dict(installer.service_image), dict(installer.primary_image),
                               _sign_mint(installer, body))
    installer._apply_receipt = receipt
    return receipt


def mint_restore_receipt(installer):
    """Seal the one-shot RESTORE only when it reverses this owner's proven APPLY."""
    _guard_installer(installer)
    apply_receipt = installer._apply_receipt
    if (installer.state != "RESTORING" or not installer.restore_started
            or installer._restore_receipt is not None or apply_receipt is None
            or installer._restore_pinned_image is None
            or not _journal_matches(installer._restore_journal, EFFECT_STAGES_RESTORE)):
        b.fail("COMPANION_RECEIPT_MINT", "restore receipt requires this owner's proven apply receipt")
    pinned = installer._restore_pinned_image
    if (type(pinned) is not dict or type(pinned.get("raw_sd")) is not bytes
            or pinned.get("state") != 1 or pinned.get("pid") != 0):
        b.fail("COMPANION_RECEIPT_MINT", "destroyed companion image is not receipt-eligible")
    from ._windows_t037_native import canonical_security_descriptor_sha256
    journal = [dict(row) for row in installer._restore_journal]
    destroyed_projection = image_projection(pinned)
    destroyed_sha = b.digest(b.canonical(destroyed_projection))
    primary_projection = image_projection(installer.primary_image)
    primary_sha = b.digest(b.canonical(primary_projection))
    if (journal[0]["readback_sha256"] != destroyed_sha
            or journal[2]["readback_sha256"] != apply_receipt.receipt_sha256
            or journal[5]["readback_sha256"] != b.digest(b.canonical(installer.intent.service_name))
            or journal[6]["readback_sha256"] != file_pins_digest(installer)
            or journal[7]["readback_sha256"] != primary_sha
            or canonical_security_descriptor_sha256(pinned["raw_sd"])
            != installer.intent.service_security_sha256):
        b.fail("COMPANION_RECEIPT_MINT", "restore journal differs from the owned readbacks")
    body = {"schema": RESTORE_SCHEMA,
            "receipt_scope": RECEIPT_SCOPE,
            "host_change_receipt_equivalent": False,
            "source_apply_receipt_sha256": apply_receipt.receipt_sha256,
            "intent_sha256": installer.intent.sha256,
            "primary_plan_sha256": installer.plan.sha256,
            "service_name": installer.intent.service_name,
            "service_sid": installer.service_sid,
            "destroyed_image": destroyed_projection,
            "destroyed_resource_sha256": destroyed_sha,
            "destroyed_service_security_sha256": installer.intent.service_security_sha256,
            "delete_route": "ORIGINAL_CREATE_SERVICE_HANDLE",
            "name_absence": "ERROR_SERVICE_DOES_NOT_EXIST_CONFIRMED_ABSENT",
            "primary_image_after": primary_projection,
            "primary_subject_after_sha256": primary_sha,
            "effect_journal": journal,
            "service_was_started_by_owner": installer._liveness is not None,
            "native_start": "NOT_RUN"}
    receipt = CompanionReceipt(_MINT, installer, body, dict(pinned), dict(installer.primary_image),
                               _sign_mint(installer, body))
    installer._restore_receipt = receipt
    return receipt


def verify_apply_receipt(installer, receipt):
    """Original-owner verification: the minting instance plus the live readback.

    Only this owner's own receipt object verifies; a byte-identical document or
    another installer instance is refused without adoption. The live service is
    re-read through the retained original CreateService handle and must match
    the minted image beyond the drift projections the owner itself uses
    (runtime status counters only, bounded by the recorded liveness).
    """
    _guard_installer(installer)
    if (type(receipt) is not CompanionReceipt or receipt._installer is not installer
            or installer._apply_receipt is not receipt
            or receipt.schema != APPLY_SCHEMA
            or installer.state not in {"INSTALLED_STOPPED", "SERVICES_RUNNING", "SERVICES_STOPPED",
                                       "RESTORING"}
            or installer.service is None or installer.service.closed):
        b.fail("COMPANION_RECEIPT_FOREIGN_OWNER",
               "the apply receipt must be this owner's own minted object for a live companion")
    fresh = installer.backend.service_image(installer.service)
    drift = (b.service_image_pinned_drift(fresh, receipt._created_image)
             if installer._liveness is None
             else b.liveness_drift(fresh, receipt._created_image, installer._liveness))
    if drift:
        b.fail("COMPANION_RECEIPT_DRIFT",
               "live companion differs beyond the bounded owner drift: " + ",".join(drift))
    return True


def verify_restore_receipt(installer, receipt):
    """Original-owner verification of the completed one-shot RESTORE."""
    _guard_installer(installer)
    if (type(receipt) is not CompanionReceipt or receipt._installer is not installer
            or installer._restore_receipt is not receipt
            or receipt.schema != RESTORE_SCHEMA
            or installer.state != "RESTORED"
            or installer._apply_receipt is None
            or receipt._body["source_apply_receipt_sha256"]
            != installer._apply_receipt.receipt_sha256
            or b.digest(b.canonical(receipt._body)) != receipt.receipt_sha256
            or installer.service is None or not installer.service.closed):
        b.fail("COMPANION_RECEIPT_FOREIGN_OWNER",
               "the restore receipt must be this owner's own completed RESTORE seal")
    if not installer.backend.service_absent(installer.manager, installer.intent.service_name):
        b.fail("COMPANION_RECEIPT_DRIFT", "the destroyed companion service name is observable again")
    if image_digest(receipt._created_image) != receipt._body["destroyed_resource_sha256"]:
        b.fail("COMPANION_RECEIPT_DRIFT", "destroyed image differs from the sealed digest")
    return True


def external_receipt_authority(document=None):
    """Fail-closed gate for any cross-process consumption of these receipts.

    Every document is refused -- including one byte-identical to a genuine
    receipt body -- until an original-owner authority proof exists. This is the
    honest BLOCKED state of the IPC/receipt linkage, not a validator waiting
    for input: callers must not substitute observation or daemon-writable
    bookkeeping for the owner-side effect proof.
    """
    b.fail("COMPANION_RECEIPT_EXTERNAL_UNPROVEN", EXTERNAL_PROOF_GAP)
