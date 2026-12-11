"""Bootstrap-owner provisioning glue for the pinned companion-receipt namespace.

This module turns the approved recipe intent for the Bootstrap-pinned
companion-receipt channel into ORIGINAL-owner objects that the trusted profile
can digest-pin BEFORE it freezes, and it holds the one non-config input the
publication needs: the original owner's own OS-measurement identity API.

Why it exists at all.  The receipt authority, channel and store lanes are
complete but disconnected: the daemon only trusts a verification key, actor,
installer image, store and witness identity pins that arrive through the
profile-pinned broker config CORE, and the store lane only operates against an
already-provisioned, already-pinned namespace.  The chronology problem is that
Bootstrap.apply_configuration freezes the trusted profile and broker config
bytes long before Bootstrap.install_companion creates the
CompanionServiceInstaller, so calling the installer-side helper inside
install_companion can never publish key or store pins into frozen config.  This
module (with the matching additions in
_windows_bootstrap_receipt_authority.py and
_windows_scm_config_materialization.py) closes that inside the ORIGINAL owner:

1. approve and pre-declare the finite receipt namespace in the plan recipe
   (resolve_receipt_intent runs at plan-parse intent time AND when the
   materialization configuration is prepared, before any effect);
2. create the sealed store parent, the store ledger, the witness parent and the
   witness file as ordinary ORIGINAL-owned static nodes of the original
   Bootstrap during the SAME apply pass that creates every other owned node --
   registered before their exclusive birth, LABEL- and READBACK-proven, sealed
   to the store lane's closed three-ACE descriptor model (born sealed: there is
   never a DEFAULT-DACL window), listed in the one-shot runtime-mutable class
   exactly like the OperationStore target, so the whole ancestor chain takes
   the namespace-protected (share READ|WRITE, no-DELETE) pin route and restore
   deletes exactly and only what this owner created -- no caller dict is ever
   injected into the runtime-child proof tables, and a foreign object is
   preserved with restore refusing, never adopted;
3. take every store/witness identity, descriptor and owner pin from this owner's
   actual create readbacks and validate the assembled completion through the
   store lane's own ReceiptStorePlan contract BEFORE the publication embeds it;
4. bind the SAME ephemeral install-session key to the companion before its first
   effect: the key is minted at compile time on the configuration object
   (provision_bootstrap_receipt_authority in the authority module) and handed to
   the freshly constructed CompanionServiceInstaller by
   bind_companion_receipt_authority in the exact gap between its construction
   and prepare()/apply();
5. never publish anything the trusted chain cannot pin: unless the broker config
   unit's closed CORE already covers the nested "receipt_channel" field
   (broker_core_publishes_receipt), a receipt-enabled plan is refused at parse
   time.  A profile that cannot pin the publication never half-materializes it.

Publication placement and the remaining broker-unit schema contract.  The
publication document (schema
comsol-mcp.windows-bootstrap-receipt-channel-publication/1, fields exactly
_windows_bootstrap_receipt_authority.CHANNEL_CORE_FIELDS) is embedded as the
nested "receipt_channel" field of the fifth (broker) config file.  cycle
analysis: the trusted profile pins the broker CORE digest; the broker core
projection covers every closed field except profile_document_sha256; the
publication contains no profile digest, no broker config digest and no broker
service pin, so the profile digest can cover the publication (through the core)
without any fixed point.  The companion INTENT digest also stays out of the
core: cross_validate_companion already binds it to the frozen config bytes, so
pinning it inside the core would be the hash cycle the receipt authority
docstring forbids.  Exact main-lane schema contract for
_windows_t037_privileged_broker.py (out of scope here): append
"receipt_channel" to CONFIG_CLOSED_FIELDS and to CONFIG_CORE_FIELDS (the
projection is derived, so the digest extension is automatic); in
load_broker_config / _verify_broker_config_document validate the nested value
with _windows_bootstrap_receipt_authority.validate_receipt_channel_document;
where that loader already re-binds document pins to profile facts, also bind
document["receipt_channel"]["primary_service_sid"] to the profile service SID
pin and the store/witness paths under the installed prefix.  The daemon lane
then reads the nested document from the same pinned-handle broker config read
and constructs build_daemon_receipt_stack with expected_receipt_core_sha256 =
receipt_channel_core_sha256(document["receipt_channel"]) -- self-consistent
only because the unmodified loader first proves config_core_sha256(document)
equals the profile-pinned identity.config_sha256, which is what makes the whole
nested document trusted.

Honest scope: every behavior here is SOFTWARE_ONLY wiring exercised against the
materialization lane's fake native fixtures.  No native Windows behavior is run
from this workspace; descriptor semantics, sharing behavior and the daemon's
bind stay exactly as the store/channel lanes state: NOT_RUN until a native lane
records acceptance.
"""
from __future__ import annotations

import ntpath
import re
import struct

from . import _windows_host_bootstrap as b
from . import _windows_bootstrap_receipt_store as st
from . import _windows_t037_privileged_broker as pb
from ._windows_t037_native import canonical_security_descriptor_sha256

RECEIPT_RECIPE_SCHEMA = "comsol-mcp.windows-bootstrap-receipt-recipe/1"
# The single nested broker-config CORE field that carries the closed
# receipt-channel publication.  The broker config unit owns the closed field
# set; this lane refuses a receipt plan until that set (and the derived core
# projection) already covers the field, so nothing is ever written that the
# trust chain could not pin.
RECEIPT_BROKER_FIELD = "receipt_channel"
_PIPE = re.compile(r"\A\\\\.\\pipe\\[A-Za-z0-9._-]{1,200}\Z")
NT_NAME = re.compile(r"\A[^<>:\"/\\|?*\x00-\x1f<>]{1,255}\Z")
_SEALED_KINDS = ("store_parent", "store_file", "witness_parent", "witness_file")


def broker_core_publishes_receipt() -> bool:
    """True exactly when the broker config CORE can pin the nested publication."""
    closed, core = set(pb.CONFIG_CLOSED_FIELDS), set(pb.CONFIG_CORE_FIELDS)
    return (RECEIPT_BROKER_FIELD in closed and RECEIPT_BROKER_FIELD in core
            and closed - core == {"profile_document_sha256"})


def sealed_sddl(kind: str, *, daemon_service_sid: str, actor_user_sid: str) -> str:
    """The store lane's closed sealed model for one receipt namespace object."""
    if kind == "store_parent":
        return st.store_parent_sddl(daemon_service_sid=daemon_service_sid,
                                    actor_user_sid=actor_user_sid)
    if kind == "store_file":
        return st.store_file_sddl(daemon_service_sid=daemon_service_sid,
                                  actor_user_sid=actor_user_sid)
    if kind == "witness_parent":
        return st.witness_parent_sddl(daemon_service_sid=daemon_service_sid,
                                      actor_user_sid=actor_user_sid)
    if kind == "witness_file":
        return st.witness_file_sddl(daemon_service_sid=daemon_service_sid,
                                    actor_user_sid=actor_user_sid)
    b.fail("CONFIG_RECEIPT_MODEL", "unknown sealed receipt namespace kind")


def sealed_owners(kind: str, actor_user_sid: str) -> str:
    """The pinned owner per store-lane rule: actor owns the store, SYSTEM the witness."""
    return actor_user_sid.casefold() if kind in ("store_parent", "store_file") \
        else st.LOCAL_SYSTEM_SID


def sealed_raw_sds(*, daemon_service_sid: str, actor_user_sid: str) -> dict:
    """Raw protected SD bytes for the four sealed receipt objects.

    Same construction path the broker store/ledger descriptors already use here
    (_pack_principal_sd in the materialization lane): LocalSystem owner,
    Administrators group, protected, exact ordered ACEs from the store lane's
    own SDDL model.  The round-trip decode proves the bytes carry exactly the
    sealed rows before anything consumes them.
    """
    from . import _windows_scm_config_materialization as m
    out = {}
    for kind in _SEALED_KINDS:
        sddl = sealed_sddl(kind, daemon_service_sid=daemon_service_sid,
                           actor_user_sid=actor_user_sid)
        # The sealed-row parser casefolds SIDs; the SD packer demands the
        # canonical upper-case text, so normalize back before packing.
        rows = [(sid.upper(), mask, flags) for (_kind, flags, mask, sid)
                in st.expected_ace_rows(sddl)]
        raw = m._pack_principal_sd(rows)
        if st._normalized_ace_rows(b.decode_sd(raw)["aces"]) != st.expected_ace_rows(sddl):
            b.fail("CONFIG_RECEIPT_MODEL", "the sealed receipt descriptor template failed its own round-trip")
        out[kind] = raw
    return out


def check_sealed_sd(raw, *, kind, daemon_service_sid, actor_user_sid) -> None:
    """Verify one read-back SD against the store lane's closed sealed model.

    Exact ordered ACE rows (type, flags, mask, SID), the sealed owner rule, and
    SE_DACL_PROTECTED must all hold on the object as it actually reads back.
    """
    sd = b.decode_sd(raw)
    expected = st.expected_ace_rows(
        sealed_sddl(kind, daemon_service_sid=daemon_service_sid, actor_user_sid=actor_user_sid))
    if not sd["control"] & 0x1000 or not st.aces_match_expected(
            sd["aces"], expected, actor_user_sid=actor_user_sid):
        b.fail("CONFIG_RECEIPT_SECURITY",
               "the receipt namespace object does not read back the sealed store-lane DACL")
    if sd["owner"].casefold() != sealed_owners(kind, actor_user_sid):
        b.fail("CONFIG_RECEIPT_SECURITY",
               "the receipt namespace object is not owned per the store-lane pin")


def resolve_receipt_intent(section, *, prefix, files, directories, broker_section,
                           broker_identity) -> dict:
    """Validate the closed recipe section and resolve the finite owned namespace.

    Runs at plan-parse intent time and again in the materialization
    configuration before any effect; the result must digest-seal identically or
    the configuration is refused.  Every name is author-pinned in the approved
    plan; nothing is discovered at apply time.
    """
    b._fields(section, {"schema", "store_directory_relative", "store_file_name",
                        "witness_directory_relative", "witness_file_name", "pipe_name"})
    if section["schema"] != RECEIPT_RECIPE_SCHEMA:
        b.fail("CONFIG_RECEIPT", "closed Bootstrap receipt recipe section required")
    if broker_section is None:
        b.fail("CONFIG_RECEIPT",
               "the receipt store authority exists only beside the pinned broker companion: "
               "the publication is carried in the broker config CORE")
    if not broker_core_publishes_receipt():
        b.fail("CONFIG_RECEIPT_PUBLISH_UNSUPPORTED",
               'the broker config unit does not yet pin the nested "receipt_channel" CORE field: '
               "extend CONFIG_CLOSED_FIELDS and CONFIG_CORE_FIELDS in _windows_t037_privileged_broker "
               "and validate the nested document in its loader before a receipt-enabled plan can exist")
    for key in ("store_directory_relative", "witness_directory_relative"):
        b._relative(section[key])
    for key in ("store_file_name", "witness_file_name"):
        value = section[key]
        # An all-dot leaf (".", "..", "...") is a clean NT name shape but it is
        # a directory self/parent reference: joining it onto the store directory
        # names an already-owned directory, so the sealed store file would never
        # be a distinct created object.  Only a name with a non-dot character is
        # a file this Bootstrap can create and later re-open by that exact path.
        if (not isinstance(value, str) or not NT_NAME.fullmatch(value)
                or ntpath.basename(value) != value or not value.strip(".")):
            b.fail("CONFIG_RECEIPT", "receipt file names must be clean single NT names")
    pipe = section["pipe_name"]
    if not isinstance(pipe, str) or not _PIPE.fullmatch(pipe):
        b.fail("CONFIG_RECEIPT", "the receipt channel pipe must be an explicit local named pipe")
    if broker_identity is not None and pipe == broker_identity.get("pipe_name"):
        b.fail("CONFIG_RECEIPT", "the receipt channel and broker channel must be distinct pipes")
    store_dir = b._relative(section["store_directory_relative"])
    witness_dir = b._relative(section["witness_directory_relative"])
    owned = {d.casefold() for d in directories}
    for relative in (store_dir, witness_dir):
        if relative.casefold() not in owned:
            b.fail("CONFIG_RECEIPT",
                   "both receipt namespace directories must be approved newly owned directories")
        if relative.split("/")[0] in {"profiles", "python312", "jdk11", "materials", "offline"}:
            b.fail("CONFIG_RECEIPT", "the receipt namespace cannot sit inside a reserved owned tree")
        if len(ntpath.join(prefix, *relative.split("/"))) > 240:
            b.fail("CONFIG_RECEIPT", "receipt namespace path exceeds the bounded native path")
    store_file = store_dir + "/" + section["store_file_name"]
    witness_file = witness_dir + "/" + section["witness_file_name"]
    from . import _windows_scm_config_materialization as m
    reserved = {p.casefold() for p in (*m.CONFIG_PATHS, m.BROKER_CONFIG_PATH, m.BROKER_STORE_RELATIVE)}
    if broker_section is not None:
        reserved.add(b._relative(broker_section["state_directory_relative"]).casefold())
    generated = {store_dir.casefold(), store_file.casefold(),
                 witness_dir.casefold(), witness_file.casefold()}
    if generated & reserved:
        b.fail("CONFIG_RECEIPT", "the receipt namespace collides with generated configuration paths")
    taken_files = {f.path.casefold() for f in files}
    taken_dirs = {d.casefold() for d in directories}
    for relative in (store_file, witness_file):
        if relative.casefold() in taken_files or relative.casefold() in taken_dirs:
            b.fail("CONFIG_RECEIPT", "the receipt ledger/witness names collide with the staged inventory")
    if store_file.casefold() == witness_file.casefold():
        b.fail("CONFIG_RECEIPT", "the receipt ledger and witness must be distinct objects")
    for outer, inner in ((store_dir, witness_dir), (witness_dir, store_dir)):
        if inner.casefold().startswith(outer.casefold() + "/"):
            b.fail("CONFIG_RECEIPT",
                   "neither receipt namespace may sit inside the other: the witness must stay "
                   "outside the reach of the store namespace principals")
    def absolute(relative):
        return ntpath.join(prefix, *relative.split("/"))
    return {"store_dir_relative": store_dir, "store_file_relative": store_file,
            "witness_dir_relative": witness_dir, "witness_file_relative": witness_file,
            "store_file_name": section["store_file_name"],
            "witness_file_name": section["witness_file_name"],
            "store_dir_path": absolute(store_dir), "store_path": absolute(store_file),
            "witness_dir_path": absolute(witness_dir), "witness_path": absolute(witness_file),
            "pipe_name": pipe}


def build_store_completion(*, daemon_service_sid, actor_user_sid, receipts, nodes) -> dict:
    """The PROVISION_SCHEMA completion, built ONLY from this owner's own readbacks.

    Every identity, descriptor digest and owner pin is read from the image the
    original Bootstrap recorded when it created (and then sealed) the object
    through its own audited HANDLE.  The store lane's own ReceiptStorePlan
    re-validates the completion before anything publishes it; the daemon later
    still re-proves every pin against the live object, so an incorrect pin here
    refuses the daemon bind rather than tricking it.
    """
    daemon = str(daemon_service_sid).casefold()
    actor = str(actor_user_sid).casefold()
    sd_node = nodes[receipts["store_dir_relative"]]
    sf_node = nodes[receipts["store_file_relative"]]
    wd_node = nodes[receipts["witness_dir_relative"]]
    wf_node = nodes[receipts["witness_file_relative"]]
    serial = int(sf_node.image.identity[0])
    if {int(n.image.identity[0]) for n in (sd_node, sf_node, wd_node, wf_node)} != {serial}:
        b.fail("CONFIG_RECEIPT_NAMESPACE", "the receipt store and witness namespace is not one volume")
    return {
        "schema": st.PROVISION_SCHEMA,
        "store_path": sf_node.path, "parent_path": sd_node.path,
        "file_name": receipts["store_file_name"],
        "expected_file_id": int(sf_node.image.identity[1]),
        "expected_parent_file_id": int(sd_node.image.identity[1]),
        "volume_serial": serial,
        "expected_owner_sid": b.decode_sd(sf_node.image.raw_sd)["owner"].casefold(),
        "file_sddl": sealed_sddl("store_file", daemon_service_sid=daemon, actor_user_sid=actor),
        "parent_sddl": sealed_sddl("store_parent", daemon_service_sid=daemon, actor_user_sid=actor),
        "expected_file_sd_sha256": canonical_security_descriptor_sha256(sf_node.image.raw_sd),
        "expected_parent_sd_sha256": canonical_security_descriptor_sha256(sd_node.image.raw_sd),
        "witness_parent_path": wd_node.path, "witness_file_name": receipts["witness_file_name"],
        "witness_path": wf_node.path,
        "witness_volume_serial": int(wf_node.image.identity[0]),
        "expected_witness_parent_file_id": int(wd_node.image.identity[1]),
        "expected_witness_file_id": int(wf_node.image.identity[1]),
        "witness_parent_sddl": sealed_sddl("witness_parent", daemon_service_sid=daemon,
                                           actor_user_sid=actor),
        "witness_file_sddl": sealed_sddl("witness_file", daemon_service_sid=daemon,
                                         actor_user_sid=actor),
        "expected_witness_parent_sd_sha256": canonical_security_descriptor_sha256(wd_node.image.raw_sd),
        "expected_witness_sd_sha256": canonical_security_descriptor_sha256(wf_node.image.raw_sd),
        "witness_owner_sid": st.LOCAL_SYSTEM_SID,
        "primary_service_sid": daemon,
        "actor_user_sid": actor,
    }


def attach_receipt_identity_api(bootstrap, api) -> None:
    """Attach the ORIGINAL owner's OS-measurement identity API to its configuration.

    The publication pins this process's pid, full-precision creation FILETIME,
    image path and image content/descriptor digests, and the store lane pins
    this process's TokenUser as the store actor.  Those values must be measured,
    never assumed: the original Bootstrap's backend reports the SDK facts it
    audited, not live self-identity.  The main lane supplies the SAME native
    identity provider the receipt channel uses (the daemon's identity API
    running in the owner process measuring itself) by calling this after
    Bootstrap.prepare() and before Bootstrap.apply(); compile refuses
    CONFIG_RECEIPT_IDENTITY_REQUIRED until it is attached, and the attach point
    itself is one-shot.
    """
    if type(bootstrap) is not b.Bootstrap:
        b.fail("CONFIG_ORIGIN", "exact original Bootstrap required for the receipt identity API")
    configuration = getattr(bootstrap, "_configuration", None)
    if configuration is None or getattr(configuration, "receipts", None) is None:
        b.fail("CONFIG_RECEIPT_NOT_PLANNED",
               "this original materializes no receipt namespace; there is no publication to measure into")
    if bootstrap.apply_started or configuration._receipt_api_seal is not None:
        b.fail("CONFIG_RECEIPT_IDENTITY_LATE",
               "the receipt identity API attaches after prepare and before apply only; a post-effect "
               "or replacement measurement is never published")
    for name in ("current_process_id", "process_identity", "file_sha256", "file_security_sha256"):
        if not callable(getattr(api, name, None)):
            b.fail("CONFIG_RECEIPT_IDENTITY_REQUIRED",
                   "the receipt identity API must provide " + name)
    if (configuration.receipt_identity_api is not None
            and configuration.receipt_identity_api is not api):
        b.fail("CONFIG_RECEIPT_IDENTITY_ONE_SHOT",
               "one receipt identity API per original configuration; a second measurement source "
               "would fork the pinned owner identity")
    configuration.receipt_identity_api = api

