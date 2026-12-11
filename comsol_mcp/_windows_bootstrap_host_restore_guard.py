"""W30 broker host-restore guard: global host effects must be ABSENT before the
original Bootstrap owner stops or removes the companion (SID1 broker) service.

The companion is the only identity whose profile-pinned WFP provider/sublayer/
filter keys and profile-pinned loopback exemption target can ever exist on this
install, and the pinned query-only service DACL gives the primary daemon no
start/config right over the companion: once the owner stops or deletes the
companion, no authorized route remains to reverse those GLOBAL host effects.
This guard is that last route's gate.  It proves, by the owner's own read on
the live host through the documented Firewallapi and Filter Platform APIs,
that none of the profile-pinned WFP provider/sublayer/filter objects and no
WFP provider/sublayer/filter object is present, and that the live loopback
exemption list is either free of the profile-pinned target or exactly equal to
the ORIGINAL OWNER's own baseline list captured at start with the companion
provably stopped (pid zero, pinned query-only DACL, no owner StartServiceW
yet): every effect the pinned identity can ever perform lands strictly after
that baseline, so an exact baseline readback is the honest restoration proof
and the NO_OP_PREEXISTING_TARGET install -- where a correct RESTORE
deliberately keeps the pre-existing entry -- is genuinely accepted instead of
deliberately blocked.  Absence of exactly the pinned WFP object set is the
complete WFP proof: the pins come from the
trusted profile document whose bytes the frozen broker-config chain (config
CORE digest pinned by the profile, profile digest pinned by the config) and
the running-safe original manifest pins of the profile and broker-config
documents (config.check_original, compare_external, compare_manifest_node)
re-prove their live bytes against the locally administrator approved recipe at
every witness; the FULL Bootstrap _compare() refuses while owned children are
still LIVE and is therefore never called on the stop path, so the witness
never trusts a
caller-supplied object, a daemon-writable journal, or a service-query exception
as absence: any read failure, malformed answer, or present pinned object
refuses the stop before any ControlService, and the refusal after the
admission close leaves the owner ambiguous exactly like every other
post-close failure.

What this guard does NOT claim (production BLOCKED, stated here so no caller
can mistake it for proof):
* WindowStation/Desktop attestation BEFORE the companion process exits.  The
  companion's private stations/desktops are process-scoped kernel objects with
  no documented enumeration surface from another process; their documented
  destruction point is the close of their last handle, which for the broker's
  own entries is proven by the retained-original-HANDLE termination witness
  that the lifecycle records BEFORE companion.remove (service deletion) ever
  runs: assert_broker_process_objects_released binds that witness.  A genuine
  PRE-exit attestation needs a broker-authored per-object close journal over an
  owner-authenticated channel, with native OpenWindowStationW/OpenDesktopW
  absence readbacks inside the broker session; no such lane exists in this
  tree, so this guard reports it as UNAVAILABLE instead of accepting any
  broker-provided list it could not check for completeness.
* What the post-CLOSE host-effect RPC window really rests on.  It is closed
  by the pinned consumer/broker contract, which this guard RE-PROVES at both
  witnesses instead of assuming: the broker pipe loop takes one effect slot
  around every mutation frame (open_effect before dispatch, close_effect
  after) and re-asks the fence before the durable claim, while the pinned
  consumer's open_effect latches its state check and slot-take under one lock
  (no CLOSE can slip between them), the drain waits for every held slot
  (an observer that cannot answer keeps the drain waiting and latches
  UNKNOWN rather than pretending quiet), and DRAINED/REFUSED/UNKNOWN latch
  one-way, so no effect can begin after the drained acknowledgment the
  lifecycle already waits on.  The cross-process trust line is stated, not
  hidden: the kernel proves WHO set the DRAINED event (the broker's own
  duplicated fence handle), while WHAT drained means is a property of the
  byte-pinned consumer/broker code re-read at both witnesses; nothing here is
  native acceptance and the native drain behavior remains NOT_RUN.

Native production mode (the original owner seal) constructs only the real
FirewallapiLoopbackApi and CtypesWindowsWfpMutationApi surfaces and derives the
pins ONLY from the install's resolved frozen config chain; a private software
test owner must instead hand an explicit probe (policy + model read APIs) and
the same verification code runs over it.  A mode with neither is BLOCKED, and
that is a refusal, never a pass.
"""
from __future__ import annotations

import re

from . import _windows_host_bootstrap as b

HOST_RESTORE_SCHEMA = "comsol-mcp.windows-broker-host-restore-witness/1"
PROCESS_RELEASE_SCHEMA = "comsol-mcp.windows-broker-process-object-release-witness/1"
BASELINE_SCHEMA = "comsol-mcp.windows-loopback-original-owner-baseline/1"
# The only provenance this guard ever answers: the original owner's own read
# on the live host, never a bookkeeping row and never the absence of an error.
HOST_RESTORE_PROVENANCE = "ORIGINAL_OWNER_NATIVE_READBACK"
_HEX64 = re.compile(r"\A[0-9a-f]{64}\Z")


def _fail(code, message):
    b.fail(code, message)


def _effect_surfaces(bootstrap):
    """(policy, profile_sha, config_core, loopback_api, wfp_api) for this owner.

    The owner seal derives the pins from the frozen config chain and opens the
    real documented Firewallapi/Filter Platform surfaces; a private software
    test owner must instead hand the explicit probe, and the identical
    verification path then runs over it.  A mode with neither is BLOCKED.
    """
    if bootstrap._seal is b._SEAL:
        policy, profile_sha, config_core = _frozen_policy(bootstrap)
        from ._windows_loopback_exemption import FirewallapiLoopbackApi
        from ._windows_t037_wfp import CtypesWindowsWfpMutationApi
        try:
            loopback_api, wfp_api = FirewallapiLoopbackApi(), CtypesWindowsWfpMutationApi()
        except Exception as exc:
            _fail("HOST_RESTORE_NATIVE_API_UNAVAILABLE",
                  "the documented Firewallapi/Filter Platform surfaces cannot be opened by this owner "
                  + "process, so no live restoration proof exists and the stop stays refused (cause "
                  + type(exc).__name__ + ")")
        return policy, profile_sha, config_core, loopback_api, wfp_api
    probe = getattr(bootstrap, "host_restore_probe", None)
    if type(probe) is not dict or set(probe) != {"policy", "loopback_api", "wfp_api"}:
        _fail("HOST_RESTORE_PROBE_UNBOUND",
              "no native owner seal and no explicit software-test probe: the host-effect witness is "
              + "BLOCKED, and a missing witness is a refusal, never a pass")
    policy, profile_sha, config_core = _model_policy(bootstrap, probe)
    return policy, profile_sha, config_core, probe["loopback_api"], probe["wfp_api"]


def _frozen_policy(bootstrap):
    """Pin the WFP/loopback/broker identity out of the install's frozen config chain.

    The resolved four-document manifest is the materializer's frozen bytes
    bound to the approved plan's provisioning block.  check_original re-asserts
    the recipe/namespace/resolved facts, compare_external re-reads the pinned
    external targets, and compare_manifest_node re-reads the profile and
    broker-config documents through their ORIGINAL manifest handles and
    re-binds bytes plus final security against the resolved frozen bytes.  This
    is the running-safe subset of the static pass: the FULL Bootstrap
    _compare() refuses while owned children are LIVE (unproven live child
    chains must not be papered over), so it is never used here, and the live
    child chain is settled by the lifecycle's quiescence gate instead.  The
    broker config CORE digest must equal the digest the trusted profile pins
    for it, and the config's profile digest must equal the actual profile
    document bytes, so a policy read here is bound in both directions of the
    profile<->config pin chain.
    """
    from ._windows_t037 import parse_closed_profile_wrapper_document
    from ._windows_scm_config_materialization import BROKER_CONFIG_PATH, CONFIG_PATHS
    cfg = getattr(bootstrap, "_configuration", None)
    if cfg is None or getattr(cfg, "resolved", None) is None:
        _fail("HOST_RESTORE_PROFILE_UNBOUND",
              "this install carries no resolved frozen configuration chain, so no trusted profile pins "
              + "the WFP/loopback objects whose absence a broker stop would require")
    cfg.check_original(bootstrap)
    cfg.compare_external()
    profile_rel = CONFIG_PATHS[0]
    for relative in (profile_rel, BROKER_CONFIG_PATH):
        node = bootstrap.nodes.get(relative)
        if node is None or node.image is None or node.image.directory:
            _fail("HOST_RESTORE_PROFILE_NODE_UNBOUND",
                  relative + " is not a live owned install-tree node of this install, so its frozen "
                  + "bytes cannot be re-proven through the original manifest pin while the pair runs")
        cfg.compare_manifest_node(node)
    files = dict(cfg.resolved.files)
    profile_raw = files.get(profile_rel)
    config_raw = files.get(BROKER_CONFIG_PATH)
    if type(profile_raw) is not bytes or type(config_raw) is not bytes:
        _fail("HOST_RESTORE_PROFILE_UNBOUND", "the frozen profile or broker config document is not resolved")
    profile_sha = b.digest(profile_raw)
    from ._windows_t037_privileged_broker import CONFIG_SCHEMA, config_core_sha256, strict_json_loads
    try:
        document = strict_json_loads(config_raw.decode("utf-8"))
        wrapper = parse_closed_profile_wrapper_document(strict_json_loads(profile_raw.decode("utf-8")),
                                                        source_sha256=profile_sha)
        core = config_core_sha256(document)
    except Exception as exc:
        _fail("HOST_RESTORE_PROFILE_UNBOUND",
              "the frozen profile or broker config document does not parse as the closed chain: "
              + type(exc).__name__)
    if (document.get("schema") != CONFIG_SCHEMA
            or document.get("profile_document_sha256") != profile_sha
            or core != wrapper.host_resource_profile.windows_isolation.broker.config_sha256):
        _fail("HOST_RESTORE_PROFILE_CHAIN",
              "the frozen broker config core differs from the profile pin or the profile digest "
              "differ from the config pin")
    policy = wrapper.host_resource_profile.windows_isolation
    companion = bootstrap._companion
    if (policy is None or policy.broker is None or policy.broker.service_name != companion.intent.service_name
            or policy.broker.service_sid.casefold() != companion.service_sid.casefold()
            or policy.service_name != bootstrap.intent.service_name
            or policy.service_sid.casefold() != bootstrap.service_sid.casefold()):
        _fail("HOST_RESTORE_PROFILE_BINDING",
              "the trusted profile broker identity differs from the live-pinned companion/primary this "
              "owner installed")
    return policy, profile_sha, core


def _model_policy(bootstrap, probe):
    """SOFTWARE_ONLY policy stand-in bound to the live-pinned service identities."""
    policy = probe.get("policy")
    companion = bootstrap._companion
    if (policy is None or getattr(policy, "broker", None) is None
            or policy.broker.service_name != companion.intent.service_name
            or str(policy.broker.service_sid).casefold() != companion.service_sid.casefold()
            or policy.service_name != bootstrap.intent.service_name
            or str(policy.service_sid).casefold() != bootstrap.service_sid.casefold()):
        _fail("HOST_RESTORE_MODEL_BINDING",
              "the software-test policy must name exactly the live-pinned companion/primary identities")
    return policy, "SOFTWARE_ONLY_MODEL", "SOFTWARE_ONLY_MODEL"


def _bind_pinned_effect_gate_code(bootstrap):
    """Re-prove, live, the bytes that carry the effect-slot contract.

    Post-CLOSE refusal of new host effects is a property of two byte-pinned
    objects: the companion broker binary/config (its pipe loop takes an effect
    slot around every mutation frame and re-asks the fence before claiming)
    and the pinned barrier consumer source (its linearizable open_effect /
    close_effect, its drain that waits for every held slot, and its one-way
    DRAINED/REFUSED/UNKNOWN latch author the drained acknowledgment the
    lifecycle already waits on).  Neither is assumed: the companion's own
    original file pins and the consumer node's manifest pin are re-read at
    every witness.  A modelled fixture with no pinned admission declaration
    has no such gate code to bind and stays confined to the TEST_SEAL model.
    """
    bootstrap._companion._pinned_files()
    cfg = getattr(bootstrap, "_configuration", None)
    broker = getattr(cfg, "broker", None)
    block = broker.get("admission") if type(broker) is dict else None
    if type(block) is not dict:
        if bootstrap._seal is b._SEAL:
            _fail("HOST_RESTORE_EFFECT_GATE_UNPINNED",
                  "the frozen broker profile declares no pinned barrier consumer source, so no pinned "
                  + "code is proven to refuse host effects after the close and the stop stays refused")
        return
    relative = block.get("barrier_source_relpath")
    node = bootstrap.nodes.get(relative) if type(relative) is str else None
    if node is None or node.image is None or node.image.directory:
        _fail("HOST_RESTORE_EFFECT_GATE_UNPINNED",
              str(relative) + " is not an owned install-tree node of this install, so the barrier "
              + "consumer carrying the effect-slot contract is not pinned code")
    bootstrap._compare_node(node)
    if (node.image.sha256 != block.get("barrier_source_sha256")
            or relative in bootstrap.runtime_mutable):
        _fail("HOST_RESTORE_EFFECT_GATE_DRIFT",
              "the pinned barrier consumer bytes changed or its object class changed, so the "
              "effect-slot gate proven at start is no longer the code actually in place")


def _read_loopback(policy, loopback_api):
    """This owner's own validated, canonicalized read of the live list."""
    from ._windows_loopback_exemption import config_sha, target_entry, validate_entries
    try:
        entries = sorted(validate_entries(loopback_api.read()), key=lambda row: row["sid_hex"])
    except Exception as exc:
        _fail("HOST_RESTORE_LOOPBACK_READ_FAILED",
              "the live loopback exemption list could not be read and validated by this owner; a read "
              "failure is never treated as absence (cause " + str(getattr(exc, "code", type(exc).__name__)) + ")")
    target = target_entry(policy)
    present = any(entry["sid_hex"] == target["sid_hex"] for entry in entries)
    return entries, config_sha(entries), present


def capture_host_baseline(bootstrap):
    """Record the original owner's own loopback baseline before either service runs.

    This is the only point at which the pinned broker provably writes nothing:
    the stopped witness immediately above has just read the companion stopped
    with pid zero through the live SCM, the pinned service DACL gives the
    primary daemon no start right, and this owner has issued no StartServiceW.
    Every host effect the pinned identity can ever perform on this install
    therefore lands strictly AFTER this baseline, which makes an exact
    baseline readback the honest restoration proof at stop -- including the
    NO_OP_PREEXISTING_TARGET shape, where a correct RESTORE deliberately
    PRESERVES the pre-existing target and pure absence would be wrong.
    """
    policy, _profile_sha, _core, loopback_api, _wfp_api = _effect_surfaces(bootstrap)
    entries, entries_sha, target_present = _read_loopback(policy, loopback_api)
    baseline = {"schema": BASELINE_SCHEMA, "proven_by": HOST_RESTORE_PROVENANCE,
                "plan_sha256": bootstrap.intent.sha256,
                "companion_plan_sha256": bootstrap._companion.intent.sha256,
                "entries": entries, "entries_sha256": entries_sha,
                "target_present": target_present}
    bootstrap._lifecycle["loopback_baseline"] = baseline
    return baseline


def _loopback_restored(policy, loopback_api, baseline):
    """Absence, or exact equality with the owner's own pre-broker baseline.

    Target absent: whatever ADD/restore sequence ran, no pinned exemption
    remains to strand. Target present: accepted ONLY when the whole live set
    still equals the original owner's baseline captured while the companion
    was provably stopped -- the NO_OP_PREEXISTING case where a correct
    RESTORE keeps the entry. Any other presence (effect never restored,
    baseline lost, or a net third-party delta over the baseline while the
    pinned target stands) refuses: the owner never guesses which.
    """
    entries, entries_sha, present = _read_loopback(policy, loopback_api)
    if not present:
        return {"state": "TARGET_ABSENT", "live_sha256": entries_sha,
                "baseline_sha256": None if baseline is None else baseline["entries_sha256"]}
    if (type(baseline) is not dict or baseline.get("schema") != BASELINE_SCHEMA
            or baseline.get("target_present") is not True
            or baseline.get("entries_sha256") != entries_sha):
        _fail("HOST_RESTORE_LOOPBACK_UNRESTORED",
              "the pinned loopback target is present and the live list does not match this owner's "
              "original baseline captured while the companion was provably stopped: an apply was "
              "never reversed, the baseline witness is lost, or the set drifted while the broker "
              "ran, and no stop may strand that state")
    return {"state": "NO_OP_PREEXISTING_MATCHES_OWNER_BASELINE", "live_sha256": entries_sha,
            "baseline_sha256": baseline["entries_sha256"]}


def _wfp_absence(policy, wfp_api):
    from ._windows_host_change import _validated_wfp_snapshot
    from ._windows_t037_wfp import guid_key
    try:
        snapshot = wfp_api.observe_snapshot()
    except Exception as exc:
        _fail("HOST_RESTORE_WFP_READ_FAILED",
              "the live WFP snapshot could not be read by this owner; a read failure is never treated "
              + "as absence (cause " + str(getattr(exc, "code", type(exc).__name__)) + ")")
    try:
        rows = _validated_wfp_snapshot(snapshot)
    except Exception as exc:
        _fail("HOST_RESTORE_WFP_READ_FAILED",
              "the live WFP snapshot is not the complete bounded read-only enumeration with a "
              "self-binding digest (cause " + str(getattr(exc, "code", type(exc).__name__)) + ")")
    wanted_providers = {guid_key(policy.wfp_provider_key)}
    wanted_sublayers = {guid_key(policy.wfp_sublayer_key)}
    wanted_filters = {guid_key(key) for key in policy.wfp_filter_keys}
    present = []
    if any(guid_key(row.get("provider_key", "")) in wanted_providers
           for row in rows["providers"] if row.get("provider_key") is not None):
        present.append("provider")
    if any(guid_key(row.get("sublayer_key", "")) in wanted_sublayers
           for row in rows["sublayers"] if row.get("sublayer_key") is not None):
        present.append("sublayer")
    if any("filter_key" not in row or guid_key(row["filter_key"]) in wanted_filters
           for row in rows["filters"]):
        present.append("filter")
    if present:
        _fail("HOST_RESTORE_WFP_PINNED_PRESENT",
              "profile-pinned WFP " + "/".join(present) + " object(s) are still present in the live "
              "store, so the broker's global host effect is not restored and stopping its companion "
              "would strand it (a keyless filter row is refused as unprovable, never counted absent)")
    return rows["snapshot_sha256"]


def prove_broker_host_effects_restored(bootstrap):
    """Fail-closed native-absence witness required before any broker stop effect.

    The owner seal derives pins from the frozen config chain and reads the live
    host through the real documented APIs; a private test owner must supply the
    explicit probe, and the identical verification path then runs over it.
    """
    if bootstrap._lifecycle.get("phase") != "RUNNING":
        _fail("HOST_RESTORE_NOT_RUNNING", "the host-effect witness describes only the running owned pair")
    policy, profile_sha, config_core, loopback_api, wfp_api = _effect_surfaces(bootstrap)
    loopback = _loopback_restored(policy, loopback_api,
                                  bootstrap._lifecycle.get("loopback_baseline"))
    wfp_sha = _wfp_absence(policy, wfp_api)
    _bind_pinned_effect_gate_code(bootstrap)
    return {"schema": HOST_RESTORE_SCHEMA, "proven_by": HOST_RESTORE_PROVENANCE,
            "plan_sha256": bootstrap.intent.sha256,
            "companion_plan_sha256": bootstrap._companion.intent.sha256,
            "profile_sha256": profile_sha, "broker_config_core_sha256": config_core,
            "companion_service_name": bootstrap._companion.intent.service_name,
            "companion_service_sid": bootstrap._companion.service_sid,
            "loopback_state": loopback["state"],
            "loopback_entries_sha256": loopback["live_sha256"],
            "loopback_baseline_sha256": loopback["baseline_sha256"],
            "wfp_snapshot_sha256": wfp_sha, "wfp_pinned_resources_absent": True,
            "loopback_no_op_semantics": ("NO_OP_PREEXISTING_TARGET passes ONLY on exact equality with "
                                         "this owner's baseline captured with the companion provably "
                                         "stopped; WFP keeps universal pinned-absence because its "
                                         "create route cannot run against a pre-existing pinned key"),
            "effect_rpc_window": ("CLOSED_AT_DRAINED_ACK_BY_PINNED_EFFECT_GATE_REPROVED_AT_BOTH_"
                                  "WITNESSES; WHO_SET_DRAINED_IS_KERNEL_PROVEN_DRAINED_MEANING_IS_"
                                  "PINNED_CODE; NATIVE_DRAIN_NOT_RUN")}


def assert_broker_process_objects_released(bootstrap):
    """Bind the documented last-reference destruction of process-scoped broker
    objects (private window stations/desktops, its Job references, launched
    children) to the retained-original-HANDLE termination witness BEFORE the
    companion's SCM object is removed.  No caller list of desktop names is ever
    trusted: the proof is the kernel-proven exit of the only process that held
    those handles, plus the owner-fence child quiescence proven pre-stop."""
    exit_row = (bootstrap._lifecycle.get("exit") or {}).get("companion")
    record = bootstrap._lifecycle.get("companion")
    if (type(exit_row) is not dict or type(record) is not dict
            or exit_row.get("pid") != record.get("pid")
            or exit_row.get("birth") != record.get("birth")
            or type(exit_row.get("exit_code")) is not int
            or exit_row.get("handle_closed") is not True):
        _fail("HOST_RESTORE_BROKER_EXIT_UNPROVEN",
              "the companion's private stations/desktops and Job references are only proven destroyed "
              "by termination read on the ORIGINAL retained process HANDLE; without that witness the "
              "companion service object is never removed")
    return {"schema": PROCESS_RELEASE_SCHEMA, "proven_by": HOST_RESTORE_PROVENANCE,
            "companion_exit": dict(exit_row),
            "process_scoped_objects": "LAST_REFERENCE_DESTRUCTION_ON_PROVEN_PROCESS_EXIT",
            "pre_exit_per_object_attestation": "UNAVAILABLE_BROKER_LANE_NOT_WIRED"}
