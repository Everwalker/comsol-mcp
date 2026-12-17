"""C01: one adapter that turns a domain result into the control plane's outcome.

Why this module exists
----------------------
The G3 domain modules (W13-W16, ``runtime.*``, ``result.sample_path``) return
their operation's ``data`` mapping and the control plane owns the
``{"success": ...}`` envelope.  Before this module the managed backend wrapped
*any* mapping a domain function returned as ``success=True``, so a result that
carried ``status.ok=False``, ``status.execution_state_unknown=True`` or
``cleanup.cleanup_failed=True`` was still published as a success
(``docs/comsol_mcp_design_v1/G3_1_ROOT_CAUSES.md`` R-02).

This module is the single, declared adapter between the two vocabularies:

* :func:`classify` reads a **closed set of contract keys** at the top level of
  the domain mapping.  It never recurses into user data and never looks for a
  ``success``/``status`` key anywhere but where the contract puts it, because a
  user property (or a material property group) may legitimately be named
  ``success``.
* :class:`DomainOutcome` carries the resulting execution state, the
  verification axis (``verification_status``) *separately* from the execution
  axis, the observed dangerous signals with their provenance, and the dispatch
  stage the deciding evidence comes from.
* :class:`DispatchWitness` records whether an engine call that can mutate the
  model was actually issued during the callback (see "pre-write proof" below).

Precedence (the one rule every entry point shares)
-------------------------------------------------
``unknown`` beats a surface ``success``: an unresolved engine state, an
unverified cleanup, or an explicit unknown flag is never reported as success.
Then ``failed``/``partial`` follow the declared ``failed``/``applied`` lists and
the ``engine_error`` record.  ``verification_status`` is a *separate* axis: an
operation may execute (``partial``/``succeeded``) while its numerical
verification is ``FAILED`` or ``NOT_RUN``.

Pre-write proof (never by exception class name alone)
-----------------------------------------------------
A refusal may claim ``pre_dispatch`` only when **both** hold:

1. the raise site declared the explicit validation stage
   (``ExecutionContractError.stage == "validation"``, normally via
   ``PreWriteRefusal``), and
2. the :class:`DispatchWitness` observed no mutation-class engine method during
   that call - an engine *read* having happened is not a change dispatch.

Any other failure keeps the fail-closed ``EXECUTION_STATE_UNKNOWN``
classification, because a callback that raised after a mutation verb may have
changed the model.

Vocabulary provenance
---------------------
The status/verification tokens below are the tokens the published G3 modules
actually return at the top level of their ``data`` mapping (W13-W16
``_status()``, ``runtime.*``, ``result.sample_path``).  A token that is not in
this table is classified as ``unknown`` rather than as a success, and the raw
token is preserved in ``DomainOutcome.details`` so the gap is diagnosable.
"""
from __future__ import annotations

import contextlib
import contextvars
from dataclasses import dataclass, field, replace
from typing import Any, Iterator, Mapping, Sequence

# ---------------------------------------------------------------------------
# states
# ---------------------------------------------------------------------------

STATE_SUCCEEDED = "succeeded"
STATE_PARTIAL = "partial"
STATE_FAILED = "failed"
STATE_UNKNOWN = "unknown"

STATES = (STATE_SUCCEEDED, STATE_PARTIAL, STATE_FAILED, STATE_UNKNOWN)

VERIFICATION_PASSED = "PASSED"
VERIFICATION_FAILED = "FAILED"
VERIFICATION_NOT_RUN = "NOT_RUN"
VERIFICATION_NOT_APPLICABLE = "NOT_APPLICABLE"
VERIFICATION_UNKNOWN = "UNKNOWN"

#: Dispatch stages a decision can be based on.
STAGE_VALIDATION = "validation"
STAGE_POST_DISPATCH = "post_dispatch"

# ---------------------------------------------------------------------------
# declared contract keys and tokens
# ---------------------------------------------------------------------------

#: Top-level keys of a domain ``data`` mapping this adapter understands.  Every
#: other key is passed through untouched (it may be user data).
CONTRACT_KEYS = frozenset({
    "status", "engine_error", "cleanup", "success", "error", "applied", "failed",
    "applied_count", "failed_count", "not_executed", "not_executed_count",
    "execution_state_unknown", "engine_state_unknown",
    "partial_change", "verification_status", "execution_status", "verification",
    "invariant_results", "verdict", "checks", "readback_match", "refused", "refusal",
})

#: ``status`` tokens that mean "the engine state is unresolved".
UNKNOWN_STATUS_TOKENS = frozenset({
    "EXECUTION_STATE_UNKNOWN", "UNKNOWN", "ENGINE_STATE_UNKNOWN", "STATE_UNKNOWN",
})

#: ``status`` tokens that mean "the operation did not apply".  ``REFUSED`` is the
#: token the managed backend publishes for a proven pre-write refusal.
FAILED_STATUS_TOKENS = frozenset({"FAILED", "FAIL", "ERROR", "REFUSED", "REJECTED"})

#: ``status`` tokens that mean "part of the operation applied".
PARTIAL_STATUS_TOKENS = frozenset({"PARTIAL_FAILURE", "PARTIAL", "PARTIALLY_APPLIED"})

#: ``status`` tokens that mean "the operation applied / answered".
#: ``COMPLETED`` is the terminal token this repository already publishes for a
#: finished run (the control daemon's terminal-status set and the W21/W24
#: science case receipts), so the shared classifier must read it as an answered
#: operation instead of an unrecognised one.
SUCCEEDED_STATUS_TOKENS = frozenset({
    "APPLIED", "OK", "COMPLETE", "COMPLETED", "VERIFIED", "OBSERVED", "PASS", "PASSED",
    "SUCCEEDED", "READY", "AVAILABLE", "REFRESHED", "INCOMPLETE", "CLEARED", "SAMPLED",
    "CREATED", "LOADED", "SAVED", "CLONED", "CLOSED", "REGISTERED", "EXECUTED",
})

_VALIDATION_UNVERIFIED_STATUS_OPERATIONS = frozenset({
    "validate.preflight", "validate.structure", "validate.expressions",
    "validate.boundary_conditions", "validate.solution", "validate.conservation",
    "validate.convergence", "validate.report",
})

#: Verification tokens as the transaction/mesh/physics validators publish them.
_VERIFICATION_ALIASES: dict[str, str] = {
    "PASS": VERIFICATION_PASSED, "PASSED": VERIFICATION_PASSED, "VERIFIED": VERIFICATION_PASSED,
    "FAIL": VERIFICATION_FAILED, "FAILED": VERIFICATION_FAILED,
    "UNVERIFIED": VERIFICATION_NOT_RUN,
    "NOT_RUN": VERIFICATION_NOT_RUN, "NOT_EVALUATED": VERIFICATION_NOT_RUN,
    "INCOMPLETE": VERIFICATION_NOT_RUN, "UNKNOWN": VERIFICATION_UNKNOWN,
    "NOT_APPLICABLE": VERIFICATION_NOT_APPLICABLE,
}

#: Declared numbers of a status mapping (the W13-W16 ``_status()`` contract).
_STATUS_MAPPING_KEYS = frozenset({
    "ok", "status", "partial_change", "execution_state_unknown", "engine_error",
    "applied", "failed", "not_executed", "applied_count", "failed_count",
    "not_executed_count", "readback", "readback_match",
})

#: Keys whose presence declares that the operation carries a verification axis.
VERIFICATION_EVIDENCE_KEYS = ("verification_status", "verification", "invariant_results", "verdict", "checks")


def _as_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _string(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _count(value: Any) -> int | None:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return len(value)
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    return None


def _max_count(*values: int | None) -> int | None:
    counts = [value for value in values if value is not None]
    return max(counts) if counts else None


def _count_aliases(data: Mapping[str, Any], name: str) -> int | None:
    """Read a count and its ``*_count`` alias without losing either value."""
    return _max_count(_count(data.get(name)), _count(data.get(f"{name}_count")))


def _error_record(value: Any) -> dict[str, Any] | None:
    """Copy the declared ``code``/``message``/``safe_retry`` fields of an error."""
    if not isinstance(value, Mapping):
        return None
    record: dict[str, Any] = {}
    for key in ("code", "message", "safe_retry", "details"):
        if key in value:
            record[key] = value[key]
    return record or None


# ---------------------------------------------------------------------------
# dispatch witness
# ---------------------------------------------------------------------------

#: Engine methods that mutate the model.  The list is the verb vocabulary the
#: published G2/G3 modules actually call through a worker handle (``_call`` /
#: ``call_probe``); a name that starts with one of these prefixes, or that is
#: listed verbatim, is treated as a mutation.  Anything else is a read, which
#: is exactly what "an engine read is not a change dispatch" requires: the
#: witness is only ever used to *deny* a pre-dispatch claim.
MUTATION_METHOD_PREFIXES = (
    "set", "create", "remove", "rename", "move", "add", "delete", "import",
    "clear", "build", "finalize", "run", "solve", "save", "load", "generate",
    "insert", "edit", "update", "append", "replace", "reset", "attach",
    "detach", "enable", "disable", "split", "copy", "merge", "apply", "commit",
)

#: Selection methods that mutate selection state
SELECTION_MUTATION_METHODS = frozenset({
    "all", "named", "inherit",
})

#: Overloaded methods that are getters with 0 args, setters with 1+ args
OVERLOADED_SETTER_METHODS = frozenset({
    "label", "active", "lengthUnit", "comments", "name", "tag", "model",
})

#: Pure accessor / query methods that never mutate the model
KNOWN_READ_METHODS = frozenset({
    "tags", "uniquetag", "getComsolVersion", "getFilePath",
    "getType", "getString", "getDouble", "getInt", "getBoolean",
    "getStringArray", "getDoubleArray", "getIntArray",
    "getReal", "getImag", "getComplex", "getCoordinates", "getCoordinatesShape",
    "getValue", "getData", "getEntryKeys", "getEntryKeyIndex", "getEntryTypes",
    "index", "ndims", "size", "hasField", "isInheriting", "isActive", "hasProduct",
    "param", "variable", "component", "modelNode", "physics", "material", "study", "sol",
    "mesh", "result", "numerical", "plot", "export", "field", "prop", "dataset",
    "feature", "selection", "measure", "cminpack", "batch", "func", "probe",
    "table", "node", "get", "problems", "getNData", "getTableData",
    "getColumnHeaders", "getRowHeaders", "getNRows", "getFilledReal",
    "getFilledImag", "getImagData", "getPVals",
    "getLastComputationTime", "getLastComputationDate", "getLastComputationVersion",
    "isComplex", "isAxisymmetric", "isPlotGroup", "getSDim", "getSolutioninfo",
    # Bounded current-mesh evidence reads the documented MeshSequence block
    # overloads; these are getters, so a validation failure after them does
    # not imply that the model was mutated.
    "getNumVertex", "getNumElem", "getTypes", "getVertex", "getElem", "getElemEntity",
    "getOuterSolnum", "getMaxInner", "getLevelNames", "getSolnum", "getSolnums",
    "properties", "getPNames", "getPvals", "getUnits", "getUnit", "getPNamesOuter", "getPUnitsOuter",
    "getSolverSequence",
})


def is_mutation_call(method: str, args: Sequence[Any] = (), command: str = "call", receiver: Any = None) -> bool:
    """True when invoking an engine command/method can change the model.

    Distinguishes pure accessors from setters/mutations using method name,
    signature/arguments, receiver context, and command type. Unknown methods,
    trusted code execution, and unclassifiable calls default to True (fail-closed).
    """
    # D2 uses private typed commands rather than widening the generic call
    # allowlist.  Keep their dispatch classification local to the exact
    # command and signature: malformed/private lookalikes remain conservative.
    # ModelUtil progress-sink control is a client-side logging setting, not a
    # model mutation.  Its own lifecycle producer turns an uncertain setter
    # or stop/readback into UNKNOWN; it must not masquerade as a model write in
    # the domain dispatch witness.
    if command == "progress_log":
        return not (method == "showProgress" and receiver == "modelutil"
                    and len(args) == 1 and (args[0] is None or type(args[0]) is str))
    if command == "g2_nodegroup_ungroup":
        return True
    if command == "g2_nodegroup_read":
        try:
            call_args = tuple(args)
        except TypeError:
            return True
        if type(method) is not str:
            return True
        zero_arg_reads = {
            "tags", "size", "feature", "getAfter", "getContainer",
            "resolveModelPath",
        }
        if method == "nodeGroup":
            return not (
                len(call_args) == 0
                or (len(call_args) == 1 and type(call_args[0]) is str and bool(call_args[0]))
            )
        if method == "get":
            return not (len(call_args) == 1 and type(call_args[0]) is int and call_args[0] >= 0)
        if method in zero_arg_reads:
            return len(call_args) != 0
        return True
    if command == "g2_entity_identity":
        try:
            call_args = tuple(args)
        except TypeError:
            return True
        return not (
            method == "entity_identity"
            and len(call_args) == 3
            and type(call_args[0]) is str and bool(call_args[0])
            and type(call_args[1]) is str and bool(call_args[1])
            and type(call_args[2]) is int and call_args[2] >= 0
        )
    if not isinstance(method, str) or not method:
        return False
    if command in ("code_execute", "trusted_code", "execute_java_code"):
        return True
    if command == "code_compile":
        return False
    if command == "modelutil":
        if method in ("create", "load", "remove", "clear"):
            return True
        if method in ("tags", "uniquetag", "getComsolVersion", "disconnect"):
            return False
        return True

    # The R26 Physics identity probe uses only the deprecated no-argument
    # Physics.identifier() getter. The Worker enforces the exact Physics
    # receiver. Any overload (including identifier(String)) remains a write.
    if method == "identifier":
        return command != "call" or len(args) != 0

    # Only the confirmed overloads are reads; unknown signatures stay closed.
    if method in {"getFileResourceInventory", "varnames", "isEmpty"}:
        return command != "call" or len(args) != 0
    if method == "getAllowedPropertyValues":
        return command != "call" or not (len(args) == 1 and type(args[0]) is str)
    # Model.view() is a pure collection accessor.  Keep the classification
    # narrow: named/overloaded calls and every other command remain fail-closed.
    if method == "view":
        return command != "call" or len(args) != 0

    # Check explicit mutation prefixes first
    if method.startswith(MUTATION_METHOD_PREFIXES):
        return True

    # Selection direct mutations
    if method in SELECTION_MUTATION_METHODS:
        return True

    # Overloaded getter/setter methods (0 args = read, 1+ args = write)
    if method in OVERLOADED_SETTER_METHODS:
        return len(args) > 0

    # FunctionFeature metadata accessors.  Treat only the verified getter
    # signatures as reads; other arities and argument types remain fail-closed.
    if method == "functionNames":
        return len(args) != 0
    if method == "hasProperty":
        return not (len(args) == 1 and isinstance(args[0], str))
    if method in {"getValueType", "evaluateComplex", "evaluateUnit"}:
        return not (len(args) == 1 and isinstance(args[0], str))
    # PropFeature's typed matrix accessors are queries only for the documented
    # property-name signature; do not classify other overloads as reads.
    if method in {"getDoubleMatrix", "getStringMatrix"}:
        return not (len(args) == 1 and isinstance(args[0], str))

    # Special handling for geom:
    # selection.geom(dim, entities) or selection.geom(dim) sets selection geometry.
    # component.geom("geom1") or model.geom() navigates geometry.
    if method == "geom":
        if len(args) >= 2:
            return True
        if len(args) == 1 and isinstance(args[0], int):
            return True
        return False

    # Known pure accessors and container navigators
    if method in KNOWN_READ_METHODS:
        return False

    # Fail-closed: any unclassified or unknown method must be treated as a potential mutation
    return True


def is_mutation_method(method: str) -> bool:
    """Backwards-compatible check: True when ``method`` can mutate the model."""
    return is_mutation_call(method, args=())


@dataclass
class DispatchWitness:
    """Records the engine calls issued during one management callback.

    ``record`` is called by the worker handle layer for every method dispatched,
    recording command, receiver, method, and arguments.
    """

    methods: list[str] = field(default_factory=list)
    first_mutation: str | None = None
    dispatches: list[dict[str, Any]] = field(default_factory=list)
    unknown_worker_replies: int = 0
    active_worker_requests: set[str] = field(default_factory=set)
    _first_worker_unknown: BaseException | None = field(default=None, repr=False, compare=False)
    _parent_witness: DispatchWitness | None = field(default=None, repr=False, compare=False)
    _scope_marker: object | None = field(default=None, repr=False, compare=False)

    def record(self, method: str, *args: Any, command: str = "call", receiver: Any = None) -> None:
        if not isinstance(method, str) or not method:
            return
        self.methods.append(method)
        is_mut = is_mutation_call(method, args=args, command=command, receiver=receiver)
        self.dispatches.append({
            "command": command,
            "method": method,
            "args_count": len(args),
            "receiver": str(receiver) if receiver else None,
            "is_mutation": is_mut,
        })
        if self.first_mutation is None and is_mut:
            self.first_mutation = method

    @property
    def mutation_issued(self) -> bool:
        return self.first_mutation is not None

    @property
    def call_count(self) -> int:
        return len(self.methods)

    def as_dict(self) -> dict[str, Any]:
        result = {
            "engine_calls": self.call_count,
            "mutation_method": self.first_mutation,
            "mutation_issued": self.mutation_issued,
            "methods": sorted(set(self.methods)),
            "dispatches": self.dispatches,
        }
        if self.unknown_worker_replies:
            result["unknown_worker_replies"] = self.unknown_worker_replies
        if self.active_worker_requests:
            result["active_worker_requests"] = sorted(self.active_worker_requests)
        return result


_WITNESS: contextvars.ContextVar[DispatchWitness | None] = contextvars.ContextVar(
    "comsol_mcp_dispatch_witness", default=None
)
_WITNESS_SCOPE_MARKER = object()


@contextlib.contextmanager
def witness_scope() -> Iterator[DispatchWitness]:
    """Install a fresh witness for the enclosed callback; nested scopes stack."""
    parent = _WITNESS.get()
    witness = DispatchWitness(
        unknown_worker_replies=parent.unknown_worker_replies if parent else 0,
        active_worker_requests=set(parent.active_worker_requests) if parent else set(),
        _first_worker_unknown=parent._first_worker_unknown if parent else None,
        _parent_witness=parent,
        _scope_marker=_WITNESS_SCOPE_MARKER,
    )
    token = _WITNESS.set(witness)
    try:
        yield witness
    finally:
        _WITNESS.reset(token)


def record_engine_method(method: str, *args: Any, command: str = "call", receiver: Any = None) -> None:
    """Feed one dispatched engine method into every enclosing active witness."""
    witness = _WITNESS.get()
    while witness is not None:
        witness.record(method, *args, command=command, receiver=receiver)
        witness = witness._parent_witness


def current_witness() -> DispatchWitness | None:
    return _WITNESS.get()


def _trusted_dispatch_witness(candidate: DispatchWitness | None) -> DispatchWitness | None:
    """Accept only a witness created by ``witness_scope`` as live provenance."""
    if isinstance(candidate, DispatchWitness) and candidate._scope_marker is _WITNESS_SCOPE_MARKER:
        return candidate
    return None


def _trusted_witness_has_evidence(witness: DispatchWitness | None) -> bool:
    return bool(
        witness is not None
        and (witness.dispatches or witness.unknown_worker_replies
             or witness.active_worker_requests or witness._first_worker_unknown is not None)
    )


# ---------------------------------------------------------------------------
# the outcome
# ---------------------------------------------------------------------------


def _unknown_failure(cause: Mapping[str, Any] | None, *, retain_cause_code: bool = False) -> dict[str, Any]:
    """Keep an unresolved state canonical while retaining its original cause.

    ``retain_cause_code`` is set only when the cause is an item the operation
    itself reported in its ``failed`` list.  Such a record names the concrete
    engine failure that left the state unresolved, so the caller keeps seeing
    that error class; the unresolved state is still published separately by
    ``state``/``execution_state_unknown``, and ``safe_retry`` stays False.  An
    error/refusal/engine_error cause keeps the canonical UNKNOWN code.
    """
    if cause is not None and cause.get("code") == "EXECUTION_STATE_UNKNOWN":
        return {**cause, "safe_retry": False}
    if retain_cause_code and isinstance(cause.get("code"), str) and cause["code"]:
        return {**cause, "safe_retry": False, "details": {"cause": dict(cause)}}
    failure: dict[str, Any] = {
        "code": "EXECUTION_STATE_UNKNOWN",
        "message": "the operation left an unresolved engine state",
        "safe_retry": False,
    }
    if cause is not None:
        failure["details"] = {"cause": dict(cause)}
    return failure


@dataclass(frozen=True, slots=True)
class DomainOutcome:
    """The unified result of one domain operation."""

    operation: str
    state: str
    verification_status: str
    failure: dict[str, Any] | None = None
    engine_error: dict[str, Any] | None = None
    cleanup_failed: bool = False
    execution_state_unknown: bool = False
    verification: dict[str, Any] | None = None
    applied_count: int | None = None
    failed_count: int | None = None
    not_executed_count: int | None = None
    status_token: str | None = None
    execution_status: str | None = None
    dispatch_stage: str = STAGE_POST_DISPATCH
    witness: dict[str, Any] | None = None
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def success(self) -> bool:
        return self.state == STATE_SUCCEEDED

    @property
    def unknown(self) -> bool:
        return self.state == STATE_UNKNOWN

    @property
    def dirty(self) -> bool:
        """True when a mutation may have happened (the model must not be trusted)."""
        return self.state in {STATE_PARTIAL, STATE_UNKNOWN} or bool(self.applied_count)

    def error_envelope(self) -> dict[str, Any] | None:
        """The ``error`` object an MCP caller sees for a non-success outcome."""
        if self.success:
            return None
        if self.state == STATE_UNKNOWN:
            # ``classify`` already normalized the unresolved-state failure, so
            # republish that record instead of re-canonicalizing it and losing
            # the concrete error class the operation reported.
            if self.failure is not None:
                return dict(self.failure)
            return _unknown_failure(self.engine_error)
        if self.failure is not None:
            return dict(self.failure)
        if self.engine_error is not None:
            return {
                "code": self.engine_error.get("code") or "ENGINE_CALL_FAILED",
                "message": self.engine_error.get("message") or "the engine refused the operation",
                "safe_retry": bool(self.engine_error.get("safe_retry")),
            }
        return {
            "code": "OPERATION_FAILED",
            "message": "the operation did not apply",
            "safe_retry": False,
        }

    def envelope_fields(self) -> dict[str, Any]:
        """Fields a callback envelope must carry so every later layer agrees."""
        return {
            "success": self.success,
            "domain_state": self.state,
            "verification_status": self.verification_status,
            "execution_state_unknown": self.unknown,
            "partial_change": self.state == STATE_PARTIAL or bool(self.applied_count),
            "cleanup_failed": self.cleanup_failed,
            "dispatch_stage": self.dispatch_stage,
        }

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "operation": self.operation,
            "state": self.state,
            "verification_status": self.verification_status,
            "cleanup_failed": self.cleanup_failed,
            "execution_state_unknown": self.unknown,
            "dispatch_stage": self.dispatch_stage,
        }
        for name in ("applied_count", "failed_count", "not_executed_count", "status_token", "execution_status"):
            value = getattr(self, name)
            if value is not None:
                payload[name] = value
        for name in ("failure", "engine_error", "verification", "witness"):
            value = getattr(self, name)
            if value is not None:
                payload[name] = value
        if self.details:
            payload["details"] = dict(self.details)
        return payload


# ---------------------------------------------------------------------------
# classification
# ---------------------------------------------------------------------------


def _classify_status(
    status: Any, details: dict[str, Any], *, validation_executed: bool = False,
) -> tuple[str | None, dict[str, Any]]:
    """Interpret the declared ``status`` key; returns (state hint, extra signals)."""
    signals: dict[str, Any] = {}
    if status is None:
        details["status_unexpected_type"] = "NoneType"
        return STATE_UNKNOWN, signals
    if isinstance(status, str):
        token = status.strip().upper()
        details["status_token"] = status
        signals["status_token"] = token
        if token in UNKNOWN_STATUS_TOKENS:
            return STATE_UNKNOWN, signals
        if token in FAILED_STATUS_TOKENS:
            return STATE_FAILED, signals
        if token in PARTIAL_STATUS_TOKENS:
            return STATE_PARTIAL, signals
        if token in SUCCEEDED_STATUS_TOKENS or (validation_executed and token == "UNVERIFIED"):
            return STATE_SUCCEEDED, signals
        # An unrecognised token is never a success: report it and stay unknown.
        details["unrecognised_status_token"] = status
        return STATE_UNKNOWN, signals
    if isinstance(status, Mapping):
        unexpected = set(status) - _STATUS_MAPPING_KEYS
        if unexpected:
            details["status_unexpected_keys"] = sorted(str(key) for key in unexpected)
        ok = _as_bool(status.get("ok"))
        if ok is False:
            signals["status_ok_false"] = True
        token = status.get("status")
        if isinstance(token, str):
            inner, inner_signals = _classify_status(token, details)
            signals.update(inner_signals)
            signals["status_token"] = inner_signals.get("status_token", token.upper())
            if inner is not None:
                signals["status_state"] = inner
        elif "status" in status:
            details["status_unexpected_type"] = type(token).__name__
            signals["status_state"] = STATE_UNKNOWN
        for name in ("execution_state_unknown", "partial_change"):
            value = _as_bool(status.get(name))
            if value is not None:
                signals[f"status_{name}"] = value
        if isinstance(status.get("engine_error"), Mapping):
            signals["status_engine_error"] = dict(status["engine_error"])  # type: ignore[arg-type]
        applied = _count_aliases(status, "applied")
        failed = _count_aliases(status, "failed")
        not_executed = _count_aliases(status, "not_executed")
        for name, value in (("applied", applied), ("failed", failed), ("not_executed", not_executed)):
            if value is not None:
                signals[f"status_{name}_count"] = value
        if _as_bool(status.get("readback_match")) is False:
            signals["status_readback_match"] = False
        # A status mapping is a wrapper around its status token.  Preserve the
        # token's state hint so the caller applies the same precedence as it
        # does for a plain string status.
        return signals.get("status_state"), signals
    details["status_unexpected_type"] = type(status).__name__
    return STATE_UNKNOWN, signals


def _classify_verification(data: Mapping[str, Any], details: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """Read the verification axis; never infer it from the execution axis."""
    declared = [key for key in VERIFICATION_EVIDENCE_KEYS if key in data]
    status_block = data.get("status")
    readback_mismatch = (
        data.get("readback_match") is False
        or (isinstance(status_block, Mapping) and status_block.get("readback_match") is False)
    )
    if not declared and not readback_mismatch:
        return VERIFICATION_NOT_APPLICABLE, None
    evidence: dict[str, Any] = {"declared_by": declared}
    raw_status = data.get("verification_status")
    candidate = _string(raw_status)
    verification = data.get("verification")
    if candidate is None and isinstance(verification, Mapping):
        candidate = _string(verification.get("status"))
    invariants = data.get("invariant_results")
    if candidate is None and isinstance(invariants, Mapping):
        candidate = _string(invariants.get("status"))
        if isinstance(invariants.get("checks"), Sequence):
            evidence["invariant_checks"] = len(invariants["checks"])  # type: ignore[arg-type]
    verdict = _string(data.get("verdict"))
    checks = data.get("checks")
    if candidate is None and verdict is not None:
        candidate = verdict
        evidence["verdict"] = verdict
        if isinstance(checks, Sequence):
            evidence["checks_total"] = len(checks)  # type: ignore[arg-type]
            evidence["checks_failed"] = sum(
                1 for row in checks
                if isinstance(row, Mapping) and str(row.get("status", "")).upper() in {"FAIL", "FAILED"}
            )
    if isinstance(verification, Mapping):
        evidence["verification"] = {key: verification.get(key) for key in ("status", "reason", "scope") if key in verification}
    if readback_mismatch:
        # The engine's own readback contradicted the request: that is a failed
        # verification whatever else the operation declared.
        evidence["readback_match"] = False
        evidence["declared_status"] = candidate
        evidence["reason"] = "the engine readback did not confirm the requested values"
        return VERIFICATION_FAILED, evidence
    if candidate is None:
        # The operation carries verification evidence but published no verdict:
        # that is NOT_RUN, never a pass.
        evidence["reason"] = "the operation declared a verification axis but published no verdict"
        return VERIFICATION_NOT_RUN, evidence
    mapped = _VERIFICATION_ALIASES.get(candidate.strip().upper())
    if mapped is None:
        details["unrecognised_verification_token"] = candidate
        evidence["raw_status"] = candidate
        return VERIFICATION_UNKNOWN, evidence
    evidence["raw_status"] = candidate
    return mapped, evidence


def classify(operation: str, data: Mapping[str, Any] | None, *,
             dispatch_stage: str = STAGE_POST_DISPATCH,
             witness: DispatchWitness | Mapping[str, Any] | None = None,
             engine_changed: bool | None = None,
             _trusted_witness: DispatchWitness | None = None) -> DomainOutcome:
    """Classify one domain ``data`` mapping into a :class:`DomainOutcome`.

    Only :data:`CONTRACT_KEYS` are read, and only at the top level of ``data``.
    """
    if data is None:
        return DomainOutcome(
            operation=operation, state=STATE_UNKNOWN,
            verification_status=VERIFICATION_NOT_RUN if operation else VERIFICATION_NOT_APPLICABLE,
            execution_state_unknown=True,
            dispatch_stage=dispatch_stage,
            witness=_witness_dict(witness),
            details={"reason": "the operation returned no data mapping"},
        )
    if not isinstance(data, Mapping):
        return DomainOutcome(
            operation=operation, state=STATE_UNKNOWN,
            verification_status=VERIFICATION_NOT_APPLICABLE,
            execution_state_unknown=True,
            dispatch_stage=dispatch_stage,
            witness=_witness_dict(witness),
            details={"reason": f"the operation returned {type(data).__name__}, not a mapping"},
        )

    details: dict[str, Any] = {}
    signals: dict[str, Any] = {}
    trusted_witness = _trusted_dispatch_witness(_trusted_witness) or _trusted_dispatch_witness(current_witness())
    direct_witness = data.get("witness")
    explicit_witness = _witness_dict(witness)
    witness_candidates: list[Any] = []
    if "witness" in data:
        witness_candidates.append(direct_witness)
    if witness is not None:
        witness_candidates.append(witness)
    if _trusted_witness_has_evidence(trusted_witness):
        witness_candidates.append(trusted_witness)
    witness_uncertainty = _witness_integrity_issues(witness_candidates, trusted_witness)
    witness_payload = _merge_witness_provenance(
        _witness_dict(direct_witness), explicit_witness,
        _witness_dict(trusted_witness) if _trusted_witness_has_evidence(trusted_witness) else None,
    )
    witness_mutation = _witness_mutation_state(witness_payload)

    execution_status = _execution_status(data)
    status_state, status_signals = (
        _classify_status(
            data["status"], details,
            validation_executed=(
                operation in _VALIDATION_UNVERIFIED_STATUS_OPERATIONS and execution_status == "PASS"
            ),
        ) if "status" in data else (None, {})
    )
    signals.update(status_signals)

    for name in ("execution_state_unknown", "engine_state_unknown", "cleanup_failed", "partial_change"):
        value = _as_bool(data.get(name))
        if value is not None:
            signals[name] = value
    cleanup = data.get("cleanup")
    if isinstance(cleanup, Mapping):
        failed = _as_bool(cleanup.get("cleanup_failed"))
        if failed is not None:
            signals["cleanup_failed"] = failed
            signals["cleanup_created"] = _as_bool(cleanup.get("created"))
            signals["cleanup_verified_removed"] = _as_bool(cleanup.get("verified_removed"))
        if failed and isinstance(cleanup.get("error"), Mapping):
            signals["cleanup_error"] = dict(cleanup["error"])  # type: ignore[arg-type]

    engine_error = _error_record(data.get("engine_error")) or _error_record(signals.get("status_engine_error"))
    applied_count = _max_count(_count_aliases(data, "applied"), signals.get("status_applied_count"))
    failed_count = _max_count(_count_aliases(data, "failed"), signals.get("status_failed_count"))
    not_executed_count = _max_count(
        _count_aliases(data, "not_executed"), signals.get("status_not_executed_count")
    )

    declared_success = _as_bool(data.get("success"))
    success_record = _error_record(data.get("refusal")) or _error_record(data.get("error"))
    declared_refusal = _as_bool(data.get("refused")) is True
    verification_status, verification = _classify_verification(data, details)

    unknown_signal = bool(
        signals.get("execution_state_unknown")
        or signals.get("engine_state_unknown")
        or signals.get("cleanup_failed")
        or signals.get("status_execution_state_unknown")
        or status_state == STATE_UNKNOWN
        or witness_uncertainty
    )
    if witness_uncertainty:
        details["witness_uncertainty"] = witness_uncertainty
    mutation_evidence = (
        bool(applied_count)
        or status_state == STATE_PARTIAL
        or bool(signals.get("partial_change"))
        or bool(signals.get("status_partial_change"))
    )
    # A callback can publish a refusal after the worker has already dispatched a
    # mutation-class method.  The witness is the authoritative provenance for
    # that fact; applied/partial counters are only a separate, domain-level hint.
    # A missing/null witness contributes no mutation evidence, but it also
    # cannot satisfy the separate witness proof required for a clean refusal.
    # A true mutation witness is the authoritative contradiction when present.
    if witness_mutation is True:
        mutation_evidence = True
        signals["witness_mutation_issued"] = True
    elif witness_mutation is False:
        signals["witness_mutation_issued"] = False
    elif witness_payload is not None:
        signals["witness_mutation_issued"] = None
    if engine_changed is True:
        mutation_evidence = True

    # A clean refusal needs both proofs: an explicit validation stage and an
    # existing witness that explicitly says no mutation was dispatched.  A
    # mutation witness, a post-dispatch stage, a missing/null witness, or any
    # other mutation evidence leaves the pre-dispatch claim unproven and must
    # poison the state for reconciliation.  Do not let the refusal's own error
    # code mask that UNKNOWN outcome, and preserve the observed stage below.
    refusal_proven = (
        declared_refusal
        and dispatch_stage == STAGE_VALIDATION
        and witness_mutation is False
        and not unknown_signal
        and not mutation_evidence
    )
    refusal_contradiction = declared_refusal and not refusal_proven
    if refusal_contradiction:
        signals["refusal_proof_contradiction"] = True
        unknown_signal = True
        details["unproven_pre_dispatch"] = True
        details["refusal_proof"] = {
            "dispatch_stage": dispatch_stage,
            "witness_mutation_issued": witness_mutation,
        }
        if success_record is not None:
            details["contradictory_refusal"] = dict(success_record)

    # -- precedence 1: an unresolved engine state or an unverified cleanup -----
    if refusal_proven:
        # A refusal the dispatcher could prove happened before its first engine
        # mutation is a clean failure: no unknown state, nothing to reconcile.
        state = STATE_FAILED
    elif unknown_signal or status_state == STATE_UNKNOWN:
        state = STATE_UNKNOWN
    # -- precedence 2: explicit failure records -------------------------------
    elif status_state == STATE_PARTIAL:
        # An explicit partial status remains partial even if the operation also
        # reports an engine error or failed items.
        state = STATE_PARTIAL
    elif engine_error is not None or failed_count or status_state == STATE_FAILED:
        state = STATE_PARTIAL if (applied_count or mutation_evidence) else STATE_FAILED
    elif signals.get("status_ok_false"):
        # ``status.ok == false`` is a failure declaration even when the module
        # published no ``failed`` entry; it must not be masked by a surface
        # ``success: true``.
        state = STATE_PARTIAL if mutation_evidence else STATE_FAILED
    elif success_record is not None and declared_success is False:
        state = STATE_PARTIAL if mutation_evidence else STATE_FAILED
    elif declared_success is False:
        state = STATE_PARTIAL if mutation_evidence else STATE_FAILED
    elif failed_count:
        state = STATE_PARTIAL if applied_count else STATE_FAILED
    else:
        state = STATE_SUCCEEDED

    # A ``partial_change`` flag alone is not a failure: a property write that
    # applied (and therefore changed the model) legitimately reports it
    # together with ``success: true``.

    # Execution and verification are two axes.  A run that executed but did not
    # verify its numbers is not a clean success, but the execution status stays
    # reported as it is (never folded into the failure).
    if state == STATE_SUCCEEDED and verification_status == VERIFICATION_FAILED:
        state = STATE_PARTIAL
    # A refusal whose proof was contradicted is an UNKNOWN reconciliation case,
    # even though the refusal block carries an otherwise usable error code.
    failure = None if refusal_contradiction else success_record
    reported_failure = None
    if state != STATE_SUCCEEDED and failure is None:
        declared_failure = _first_failed_record(data.get("failed"))
        reported_failure = declared_failure
        if declared_failure is not None:
            failure = declared_failure
        elif engine_error is not None:
            failure = {
                "code": engine_error.get("code") or "ENGINE_CALL_FAILED",
                "message": engine_error.get("message") or "the engine refused the operation",
                "safe_retry": bool(engine_error.get("safe_retry")),
            }
        elif signals.get("cleanup_error"):
            failure = {
                "code": (signals["cleanup_error"].get("code") or "EXECUTION_STATE_UNKNOWN"),
                "message": (signals["cleanup_error"].get("message")
                            or "the operation could not verify its cleanup"),
                "safe_retry": False,
            }
        elif state == STATE_UNKNOWN:
            failure = {
                "code": "EXECUTION_STATE_UNKNOWN",
                "message": "the operation left an unresolved engine state",
                "safe_retry": False,
            }
        elif details.get("unrecognised_status_token"):
            failure = {
                "code": "UNKNOWN_DOMAIN_STATUS",
                "message": f"the operation reported the unrecognised status "
                           f"{details['unrecognised_status_token']!r}",
                "safe_retry": False,
            }
        else:
            failure = {
                "code": "OPERATION_FAILED",
                "message": "the operation reported a failed domain status",
                "safe_retry": False,
            }

    if state == STATE_UNKNOWN:
        cause = success_record if refusal_contradiction and success_record is not None else failure
        failure = _unknown_failure(cause, retain_cause_code=cause is not None and cause is reported_failure)

    return DomainOutcome(
        operation=operation,
        state=state,
        verification_status=verification_status,
        failure=failure,
        engine_error=engine_error,
        cleanup_failed=bool(signals.get("cleanup_failed")),
        # The state is the canonical serialized unknown signal.  This keeps
        # status-token UNKNOWN outcomes consistent with envelope_fields().
        execution_state_unknown=bool(
            state == STATE_UNKNOWN
            or signals.get("execution_state_unknown")
            or signals.get("engine_state_unknown")
            or signals.get("status_execution_state_unknown")
            or signals.get("refusal_proof_contradiction")
        ),
        verification=verification,
        applied_count=applied_count,
        failed_count=failed_count,
        not_executed_count=not_executed_count,
        status_token=details.get("status_token"),
        execution_status=execution_status,
        dispatch_stage=dispatch_stage,
        witness=witness_payload,
        details=details,
    )


def _execution_status(data: Mapping[str, Any]) -> str | None:
    """The declared execution status, independent of the verification axis.

    Declared positions only: ``execution_status`` or ``execution.status``.  A
    caller's own nested data is never searched for it.
    """
    value = data.get("execution_status")
    if value is None:
        execution = data.get("execution")
        if isinstance(execution, Mapping):
            value = execution.get("status")
    text = _string(value)
    return text.upper() if text else None


def _first_failed_record(value: Any) -> dict[str, Any] | None:
    """The first declared failure of a domain ``failed`` list, if it carries one.

    The W13-W16 modules publish ``failed`` as a list of records whose ``error``
    object holds the engine/contract code.  Only that declared position is read;
    nothing else in the list is interpreted (a caller's own payload may live
    there).
    """
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return None
    for item in value:
        if not isinstance(item, Mapping):
            continue
        record = _error_record(item.get("error"))
        if record is not None:
            return record
    return None


def _witness_dict(witness: DispatchWitness | Mapping[str, Any] | None) -> dict[str, Any] | None:
    if witness is None:
        return None
    if isinstance(witness, DispatchWitness):
        return witness.as_dict()
    if isinstance(witness, Mapping):
        return dict(witness)
    return None


def _witness_mutation_state(witness: Mapping[str, Any] | None) -> bool | None:
    """Return the explicit mutation bit from existing witness provenance.

    ``False`` is proof only when it is explicitly published.  A missing or
    null bit is unknown; it cannot satisfy the pre-dispatch proof and must not
    be inferred from a method list or from the absence of a witness.
    """
    if not isinstance(witness, Mapping):
        return None
    value = witness.get("mutation_issued")
    return value if isinstance(value, bool) else None


def _witness_method_may_mutate(method: Any) -> bool:
    if not isinstance(method, str) or not method:
        return False
    try:
        return is_mutation_call(method, args=(), command="call")
    except Exception:
        return True


_WITNESS_COMMANDS = frozenset({
    "call", "code_execute", "code_compile", "g2_entity_identity",
    "g2_nodegroup_read", "g2_nodegroup_ungroup", "g2_remove_if_same_entity",
    "modelutil", "progress_log",
})


def _witness_row_mutation_semantics(row: Mapping[str, Any]) -> bool | None:
    """Recheck a published dispatch row using the producer's retained fields."""
    command = row.get("command")
    method = row.get("method")
    args_count = row.get("args_count")
    receiver = row.get("receiver")
    if (not isinstance(command, str) or not command
            or not isinstance(method, str) or not method
            or type(args_count) is not int or args_count < 0 or args_count > 128
            or (receiver is not None and not isinstance(receiver, str))):
        return None
    if command not in _WITNESS_COMMANDS:
        return None
    # The witness retains argument count, not argument values. Do not use its
    # read bit to guess signatures whose safety depends on those values.
    if command == "call" and method == "geom" and args_count == 1:
        return None
    if command == "code_execute":
        return True if receiver == "trusted_java" and args_count == 3 else None
    if command == "code_compile":
        return False if method == "compile" and receiver == "trusted_java" and args_count == 2 else None
    if command == "progress_log":
        return None
    if command == "modelutil":
        expected_args = {"create": 1, "load": 2, "remove": 1}
        return True if receiver == "modelutil" and expected_args.get(method) == args_count else None
    if command == "g2_nodegroup_ungroup":
        return True if method == "ungroup" and args_count == 1 else None
    if command == "g2_nodegroup_read":
        if not isinstance(receiver, str) or not receiver:
            return None
        if method in {"tags", "size", "feature", "getAfter", "getContainer", "resolveModelPath"}:
            return args_count != 0
        if method == "nodeGroup":
            return False if args_count == 0 else None if args_count == 1 else True
        if method == "get":
            return None if args_count == 1 else True
        return None
    if command == "g2_remove_if_same_entity":
        return (True if method == "remove_if_same_entity" and args_count == 4
                and receiver == "private-worker" else None)
    if command == "g2_entity_identity":
        if (method == "entity_identity" and args_count == 3
                and receiver == "private-worker"):
            return None
        return True
    try:
        return is_mutation_call(
            method, args=(None,) * args_count, command=command, receiver=receiver,
        )
    except Exception:
        return None


_WITNESS_MISSING = object()


def _witness_integrity_issues(
    candidates: Sequence[Any], trusted_witness: DispatchWitness | None = None,
) -> list[str]:
    """Return conservative witness issues without trusting one candidate over another.

    The actual DispatchWitness producer always publishes the dispatch count,
    mutation method, method list, and dispatch rows. It omits worker-reply and
    active-request fields only when they are clean (zero and empty). Compact
    false claims cannot prove a clean failure.
    """
    issues: set[str] = set()
    trusted_witness = _trusted_dispatch_witness(trusted_witness)
    trusted_rows = (
        [dict(row) for row in trusted_witness.dispatches
         if isinstance(row, Mapping)
         and set(row) == {"command", "method", "args_count", "receiver", "is_mutation"}
         and row.get("command") in _WITNESS_COMMANDS
         and isinstance(row.get("method"), str) and bool(row.get("method"))
         and type(row.get("args_count")) is int and 0 <= row["args_count"] <= 128
         and (row.get("receiver") is None or isinstance(row.get("receiver"), str))
         and type(row.get("is_mutation")) is bool
         and (row.get("command") != "g2_remove_if_same_entity"
              or _witness_row_mutation_semantics(row) is True)]
        if trusted_witness is not None else []
    )
    for raw in candidates:
        witness = _witness_dict(raw)
        if witness is None:
            issues.add("malformed_witness")
            continue

        # Every candidate gets its own matching budget: nested layers often
        # repeat the same active witness, while duplicate rows within one
        # candidate must still exceed the actual dispatch count to be trusted.
        remaining_trusted_rows = list(trusted_rows)
        row_semantics_by_id: dict[int, bool | None] = {}

        def row_semantics(row: Mapping[str, Any]) -> bool | None:
            for index, trusted_row in enumerate(remaining_trusted_rows):
                if dict(row) == trusted_row:
                    remaining_trusted_rows.pop(index)
                    return trusted_row["is_mutation"]
            return _witness_row_mutation_semantics(row)

        if "unknown_worker_replies" in witness:
            replies = witness["unknown_worker_replies"]
            if type(replies) is not int or replies < 0 or replies > 0:
                issues.add("unknown_worker_replies")
        if "active_worker_requests" in witness:
            requests = witness["active_worker_requests"]
            if (not isinstance(requests, list)
                    or any(not isinstance(item, str) or not item for item in requests)
                    or bool(requests)):
                issues.add("active_worker_requests")

        if ("mutation_issued" in witness
                and type(witness["mutation_issued"]) is not bool):
            issues.add("dispatch_witness")

        calls_present = "engine_calls" in witness
        methods_present = "methods" in witness
        dispatches_present = "dispatches" in witness
        calls = witness.get("engine_calls")
        methods = witness.get("methods")
        dispatches = witness.get("dispatches")
        if calls_present and (type(calls) is not int or calls < 0):
            issues.add("dispatch_witness")
        if methods_present and (
            not isinstance(methods, list)
            or any(not isinstance(method, str) or not method for method in methods)
        ):
            issues.add("dispatch_witness")
        if dispatches_present and not isinstance(dispatches, list):
            issues.add("dispatch_witness")

        positive_methods: set[str] = set()
        row_methods: list[str] = []
        rows_valid = isinstance(dispatches, list)
        if isinstance(dispatches, list):
            for row in dispatches:
                if not isinstance(row, Mapping):
                    rows_valid = False
                    issues.add("dispatch_witness")
                    continue
                method = row.get("method")
                mutation = row.get("is_mutation")
                if not isinstance(method, str) or not method or type(mutation) is not bool:
                    rows_valid = False
                    issues.add("dispatch_witness")
                    continue
                row_methods.append(method)
                command = row.get("command")
                if command is not None and (
                    not isinstance(command, str) or command not in _WITNESS_COMMANDS
                ):
                    issues.add("dispatch_witness")
                semantics = row_semantics(row)
                row_semantics_by_id[id(row)] = semantics
                method_may_mutate = _witness_method_may_mutate(method)
                if (mutation is True and method_may_mutate
                        and (command is None or semantics is True)):
                    # Keep the established R36 rule: a positive, method-backed
                    # mutation row is enough to classify a failed operation PARTIAL.
                    positive_methods.add(method)
                elif semantics is None or semantics is not mutation:
                    issues.add("dispatch_witness")

        if "mutation_issued" not in witness and not positive_methods:
            issues.add("dispatch_witness")

        mutation_method = witness.get("mutation_method")
        if mutation_method is not None:
            if not isinstance(mutation_method, str) or not mutation_method:
                issues.add("dispatch_witness")
            elif witness.get("mutation_issued") is False and mutation_method not in positive_methods:
                issues.add("dispatch_witness")

        claim_false = witness.get("mutation_issued") is False
        if claim_false and not positive_methods:
            required_clean_fields = {"engine_calls", "mutation_method", "methods", "dispatches"}
            if not required_clean_fields.issubset(witness):
                issues.add("dispatch_witness")
            if (calls_present and type(calls) is int and isinstance(dispatches, list)
                    and calls != len(dispatches)):
                issues.add("dispatch_witness")
            if (methods_present and isinstance(methods, list) and isinstance(dispatches, list)
                    and set(methods) != set(row_methods)):
                issues.add("dispatch_witness")
        if ((calls_present or methods_present or dispatches_present)
                and "mutation_issued" not in witness and not positive_methods):
            issues.add("dispatch_witness")
        activity = (
            (type(calls) is int and calls > 0)
            or (isinstance(methods, list) and bool(methods))
            or (isinstance(dispatches, list) and bool(dispatches))
        )
        if activity and witness.get("mutation_issued") is not True:
            if "mutation_issued" not in witness and not positive_methods:
                issues.add("dispatch_witness")
            if claim_false:
                positive_only_rows = (
                    isinstance(dispatches, list) and bool(dispatches)
                    and rows_valid
                    and all(
                        isinstance(row, Mapping) and row.get("method") in positive_methods
                        for row in dispatches
                    )
                )
                if not calls_present or not dispatches_present:
                    issues.add("dispatch_witness")
                if not methods_present and not positive_only_rows:
                    issues.add("dispatch_witness")
                if isinstance(dispatches, list) and calls_present and type(calls) is int:
                    if calls != len(dispatches):
                        issues.add("dispatch_witness")
                if isinstance(dispatches, list) and methods_present and isinstance(methods, list):
                    if set(methods) != set(row_methods):
                        issues.add("dispatch_witness")
                if isinstance(methods, list):
                    for method in methods:
                        if method in positive_methods or not _witness_method_may_mutate(method):
                            continue
                        matching_rows = [
                            row for row in dispatches
                            if isinstance(row, Mapping) and row.get("method") == method
                        ] if isinstance(dispatches, list) else []
                        if not matching_rows or any(
                            row.get("is_mutation") is not False
                            or row_semantics_by_id.get(id(row), _witness_row_mutation_semantics(row)) is not False
                            for row in matching_rows
                        ):
                            issues.add("dispatch_witness")

    return sorted(issues)


def _merge_witness_provenance(*containers: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Carry an already-published witness into envelope classification.

    The inner domain record is preferred for descriptive fields, while the
    mutation bit is monotone: an inner/outer ``True`` cannot be cleared by an
    outer ``False``.  An explicit ``null`` keeps a false record from becoming
    a fabricated clean proof. Mutation dispatch rows also escalate the bit;
    malformed rows cannot prove the absence of mutation. This only merges
    existing records; it never creates a dispatch or a synthetic clean witness.
    """
    candidates: list[Mapping[str, Any]] = [
        value for value in containers
        if isinstance(value, Mapping)
    ]
    if not candidates:
        return None
    merged: dict[str, Any] = {}
    states: list[bool | None] = []
    has_explicit_state = False
    reply_values: list[Any] = []
    request_values: list[Any] = []
    dispatch_groups: list[list[Any]] = []
    methods_values: list[Any] = []
    call_values: list[Any] = []
    malformed_dispatches: Any = _WITNESS_MISSING
    for candidate in candidates:
        if "unknown_worker_replies" in candidate:
            reply_values.append(candidate["unknown_worker_replies"])
        if "active_worker_requests" in candidate:
            request_values.append(candidate["active_worker_requests"])
        if "engine_calls" in candidate:
            call_values.append(candidate["engine_calls"])
        if "methods" in candidate:
            methods_values.append(candidate["methods"])
        if "dispatches" in candidate:
            dispatches = candidate.get("dispatches")
            if not isinstance(dispatches, list):
                if malformed_dispatches is _WITNESS_MISSING:
                    malformed_dispatches = dispatches
                states.append(None)
            else:
                dispatch_groups.append(dispatches)
                for row in dispatches:
                    if (not isinstance(row, Mapping)
                            or type(row.get("is_mutation")) is not bool
                            or not isinstance(row.get("method"), str)
                            or not row.get("method")):
                        states.append(None)
                    elif row["is_mutation"]:
                        states.append(
                            True if _witness_method_may_mutate(row.get("method")) else None
                        )
        for key, value in candidate.items():
            if key in {
                "mutation_issued", "unknown_worker_replies", "active_worker_requests",
                "dispatches", "methods", "engine_calls",
            }:
                if key == "mutation_issued":
                    has_explicit_state = True
                    if isinstance(value, bool):
                        states.append(value)
                    else:
                        states.append(None)
                continue
            if key not in merged:
                merged[key] = value

    if reply_values:
        valid_replies = [value for value in reply_values if type(value) is int and value >= 0]
        invalid_replies = next(
            (value for value in reply_values if type(value) is not int or value < 0),
            _WITNESS_MISSING,
        )
        if invalid_replies is not _WITNESS_MISSING:
            merged["unknown_worker_replies"] = invalid_replies
        elif valid_replies:
            merged["unknown_worker_replies"] = max(valid_replies)
    if request_values:
        missing = object()
        valid_requests = [
            item for value in request_values
            if isinstance(value, list)
            for item in value
            if isinstance(item, str) and item
        ]
        malformed_requests = next(
            (value for value in request_values
             if (not isinstance(value, list)
                 or any(not isinstance(item, str) or not item for item in value))),
            missing,
        )
        if valid_requests:
            merged["active_worker_requests"] = sorted(set(valid_requests))
        elif malformed_requests is not missing:
            merged["active_worker_requests"] = malformed_requests
        else:
            merged["active_worker_requests"] = []
    if call_values:
        valid_calls = [value for value in call_values if type(value) is int and value >= 0]
        if valid_calls:
            merged["engine_calls"] = max(valid_calls)
        else:
            merged["engine_calls"] = call_values[0]
    if methods_values:
        missing = object()
        valid_methods = [value for value in methods_values if isinstance(value, list)]
        invalid_methods = next(
            (value for value in methods_values if not isinstance(value, list)), missing
        )
        if invalid_methods is not missing and not valid_methods:
            merged["methods"] = invalid_methods
        else:
            merged["methods"] = list(dict.fromkeys(
                method for value in valid_methods for method in value
                if isinstance(method, str) and method
            ))
    if malformed_dispatches is not _WITNESS_MISSING:
        merged["dispatches"] = malformed_dispatches
    elif dispatch_groups:
        # Nested scopes commonly publish overlapping rows. Keep the maximum
        # multiplicity of each exact row, rather than concatenating copies.
        # Preserve the largest reported call count above; never synthesize a
        # count from a merged group that none of the source witnesses reported.
        # A remaining rows/count disagreement is therefore left visible for
        # the integrity check to escalate to UNKNOWN.
        merged_dispatches: list[Any] = []
        for group in dispatch_groups:
            prefix: list[Any] = []
            for row in group:
                prefix.append(row)
                group_occurrences = sum(1 for previous in prefix if previous == row)
                merged_occurrences = sum(1 for previous in merged_dispatches if previous == row)
                if group_occurrences > merged_occurrences:
                    merged_dispatches.append(row)
        merged["dispatches"] = merged_dispatches
    if states:
        # A true witness is monotone and cannot be masked by an outer false.
        # Conversely, an explicit null keeps a false witness from becoming a
        # fabricated clean proof.
        if any(value is True for value in states):
            merged["mutation_issued"] = True
        elif any(value is None for value in states):
            merged["mutation_issued"] = None
        else:
            merged["mutation_issued"] = False
    elif has_explicit_state:
        merged["mutation_issued"] = None
    return merged


def _envelope_witness_candidates(
    envelope: Mapping[str, Any], detail: Mapping[str, Any],
) -> list[Mapping[str, Any] | None]:
    """Find each declared witness record without re-dispatching."""
    candidates: list[Mapping[str, Any] | None] = []
    for container in (detail, envelope):
        if not isinstance(container, Mapping):
            continue
        direct = container.get("witness")
        candidates.append(direct if isinstance(direct, Mapping) else None)
        domain_outcome = container.get("domain_outcome")
        if isinstance(domain_outcome, Mapping):
            nested = domain_outcome.get("witness")
            candidates.append(nested if isinstance(nested, Mapping) else None)
        error = container.get("error")
        if isinstance(error, Mapping):
            error_details = error.get("details")
            if isinstance(error_details, Mapping):
                nested = error_details.get("witness")
                candidates.append(nested if isinstance(nested, Mapping) else None)
    return candidates


def _envelope_witness_records(
    envelope: Mapping[str, Any], detail: Mapping[str, Any],
) -> list[Any]:
    """Return every declared witness value, including malformed candidates."""
    records: list[Any] = []
    for container in (detail, envelope):
        if not isinstance(container, Mapping):
            continue
        if "witness" in container:
            records.append(container["witness"])
        domain_outcome = container.get("domain_outcome")
        if isinstance(domain_outcome, Mapping) and "witness" in domain_outcome:
            records.append(domain_outcome["witness"])
        error = container.get("error")
        error_details = error.get("details") if isinstance(error, Mapping) else None
        if isinstance(error_details, Mapping) and "witness" in error_details:
            records.append(error_details["witness"])
    return records


def _envelope_witness(envelope: Mapping[str, Any], detail: Mapping[str, Any]) -> dict[str, Any] | None:
    """Merge witness provenance in the published envelope."""
    return _merge_witness_provenance(*_envelope_witness_candidates(envelope, detail))


# ---------------------------------------------------------------------------
# envelope / final-state helpers shared by every entry point
# ---------------------------------------------------------------------------


def domain_envelope(operation: str, data: Mapping[str, Any], *,
                    dispatch_stage: str = STAGE_POST_DISPATCH,
                    witness: DispatchWitness | Mapping[str, Any] | None = None,
                    engine_changed: bool | None = None) -> dict[str, Any]:
    """Wrap a domain ``data`` mapping in the shared callback envelope."""
    outcome = classify(operation, data, dispatch_stage=dispatch_stage, witness=witness,
                       engine_changed=engine_changed)
    envelope: dict[str, Any] = {"data": dict(data), **outcome.envelope_fields()}
    if operation in _VALIDATION_UNVERIFIED_STATUS_OPERATIONS:
        envelope["operation"] = operation
    envelope["error"] = outcome.error_envelope()
    envelope["domain_outcome"] = outcome.as_dict()
    return envelope


def _merge_contract_envelopes(envelope: Mapping[str, Any], detail: Mapping[str, Any]) -> dict[str, Any]:
    """Merge outer envelope and inner detail without discarding danger signals (F05)."""
    merged: dict[str, Any] = {key: detail[key] for key in CONTRACT_KEYS if key in detail}
    for key in CONTRACT_KEYS:
        if key in envelope and key not in merged:
            merged[key] = envelope[key]

    # F05: Danger signals must only escalate; outer False/None cannot overwrite inner True
    for flag in ("execution_state_unknown", "engine_state_unknown", "cleanup_failed", "partial_change"):
        d_val = _as_bool(detail.get(flag))
        e_val = _as_bool(envelope.get(flag))
        if d_val is True or e_val is True:
            merged[flag] = True
        elif d_val is False or e_val is False:
            if merged.get(flag) is not True:
                merged[flag] = False

    # A status block may report a change even when another status wins.
    for status in (detail.get("status"), envelope.get("status")):
        if isinstance(status, Mapping) and (
            status.get("partial_change") is True or _count_aliases(status, "applied")
        ):
            merged["partial_change"] = True

    # Cleanup mapping merging
    d_clean = detail.get("cleanup")
    e_clean = envelope.get("cleanup")
    clean_dict: dict[str, Any] = {}
    if isinstance(d_clean, Mapping):
        clean_dict.update(d_clean)
    if isinstance(e_clean, Mapping):
        clean_dict.update(e_clean)
    if clean_dict:
        if (isinstance(d_clean, Mapping) and d_clean.get("cleanup_failed") is True) or \
           (isinstance(e_clean, Mapping) and e_clean.get("cleanup_failed") is True) or \
           merged.get("cleanup_failed") is True:
            clean_dict["cleanup_failed"] = True
            merged["cleanup_failed"] = True
        merged["cleanup"] = clean_dict

    # Status merging: UNKNOWN > PARTIAL > FAILED > SUCCEEDED
    def _status_rank(st_val: Any, *, present: bool) -> int:
        if not present:
            return 0
        state = classify("", {"status": st_val}).state
        return {STATE_UNKNOWN: 4, STATE_PARTIAL: 3, STATE_FAILED: 2, STATE_SUCCEEDED: 1}[state]

    d_rank = _status_rank(detail.get("status"), present="status" in detail)
    e_rank = _status_rank(envelope.get("status"), present="status" in envelope)
    if d_rank > e_rank and d_rank >= 2:
        merged["status"] = detail["status"]
    elif e_rank > d_rank and e_rank >= 2:
        merged["status"] = envelope["status"]
    elif "status" in envelope:
        merged["status"] = envelope["status"]
    elif "status" in detail:
        merged["status"] = detail["status"]

    # Success / ok: False wins over True
    d_succ = _as_bool(detail.get("success"))
    e_succ = _as_bool(envelope.get("success"))
    if d_succ is False or e_succ is False:
        merged["success"] = False
    elif d_succ is True and e_succ is True:
        merged["success"] = True
    elif d_succ is not None:
        merged["success"] = d_succ
    elif e_succ is not None:
        merged["success"] = e_succ

    # Counts: merge both aliases at each level, including both status blocks.
    # A zero in one spelling must not erase nonzero evidence in the other.
    count_sources = [detail, envelope]
    count_sources.extend(
        status for status in (detail.get("status"), envelope.get("status"))
        if isinstance(status, Mapping)
    )
    for name in ("applied", "failed", "not_executed"):
        count = _max_count(*(_count_aliases(source, name) for source in count_sources))
        if count is not None:
            merged[name] = count
            merged[f"{name}_count"] = count

    # Errors: prefer a valid inner record, but do not let an inner null or
    # malformed placeholder hide a valid outer cause.
    for err_key in ("error", "engine_error", "failure", "refusal"):
        if _error_record(detail.get(err_key)) is not None:
            merged[err_key] = detail[err_key]
        elif _error_record(envelope.get(err_key)) is not None:
            merged[err_key] = envelope[err_key]
        elif err_key in detail:
            merged[err_key] = detail[err_key]
        elif err_key in envelope:
            merged[err_key] = envelope[err_key]

    return merged


def classify_envelope(
    envelope: Mapping[str, Any], *, engine_changed: bool | None = None,
    _trusted_witness: DispatchWitness | None = None,
) -> DomainOutcome:
    """Classify a callback envelope (or a domain mapping) with the shared rule.

    The envelope form is what the managed backend, the G2 property callbacks and
    the legacy/fallback callbacks return; it carries the same contract keys plus
    ``domain_state`` when the G3 domain adapter already classified the call.
    """
    has_data = "data" in envelope
    raw_detail = envelope.get("data")
    invalid_data = has_data and not isinstance(raw_detail, Mapping)
    detail: Mapping[str, Any] = raw_detail if isinstance(raw_detail, Mapping) else {}
    trusted_witness = _trusted_dispatch_witness(_trusted_witness) or _trusted_dispatch_witness(current_witness())
    declared_state = _string(envelope.get("domain_state"))
    merged = _merge_contract_envelopes(envelope, detail)
    witness_uncertainty = _witness_integrity_issues(
        [*_envelope_witness_records(envelope, detail),
         *([trusted_witness] if _trusted_witness_has_evidence(trusted_witness) else [])],
        trusted_witness,
    )
    if invalid_data:
        # Missing data retains the legacy empty-detail behavior; explicit
        # malformed data cannot be promoted to a successful empty mapping.
        merged["execution_state_unknown"] = True
    if witness_uncertainty:
        # Preserve every candidate's unresolved evidence when the contract
        # envelope is flattened for the common classifier.
        merged["execution_state_unknown"] = True
    witness = _envelope_witness(envelope, detail)
    dispatch_stage = (
        _string(envelope.get("dispatch_stage"))
        or _string(detail.get("dispatch_stage"))
        or STAGE_POST_DISPATCH
    )
    outcome = classify(
        str(envelope.get("operation") or detail.get("operation") or ""), merged,
        dispatch_stage=dispatch_stage,
        witness=witness,
        engine_changed=engine_changed,
        _trusted_witness=trusted_witness,
    )
    if witness_uncertainty:
        details = dict(outcome.details)
        details["witness_uncertainty"] = witness_uncertainty
        outcome = replace(outcome, details=details)
    if invalid_data:
        details = dict(outcome.details)
        details["reason"] = f"the envelope data value was {type(raw_detail).__name__}, not a mapping"
        return replace(
            outcome,
            state=STATE_UNKNOWN,
            failure=_unknown_failure(outcome.failure or outcome.engine_error),
            execution_state_unknown=True,
            details=details,
        )
    if declared_state not in STATES or declared_state == outcome.state:
        return outcome
    # The domain adapter's own classification always wins: it saw the raw data
    # mapping and the mutation witness. Only escalate (never soften) a state.
    order = {STATE_SUCCEEDED: 0, STATE_FAILED: 1, STATE_PARTIAL: 2, STATE_UNKNOWN: 3}
    if order[declared_state] <= order[outcome.state]:
        return outcome
    failure = outcome.failure
    if declared_state == STATE_UNKNOWN:
        failure = _unknown_failure(failure or outcome.engine_error)
    return replace(outcome, state=declared_state, failure=failure,
                   execution_state_unknown=outcome.execution_state_unknown or declared_state == STATE_UNKNOWN)


def final_state(
    envelope: Mapping[str, Any], *, engine_changed: bool | None = None,
    _trusted_witness: DispatchWitness | None = None,
) -> tuple[str, bool]:
    """The one final judgement every entry point uses: ``(outcome, changed)``.

    A non-``failed`` outcome of a write-ticketed operation means the model must
    be treated as changed: a ticket is only taken for a non-inspect effect, so
    "succeeded", "partial" and "unknown" all invalidate the previous revision.
    A clean failure changes nothing unless the engine fingerprint moved.
    """
    outcome = classify_envelope(
        envelope, engine_changed=engine_changed, _trusted_witness=_trusted_witness,
    )
    changed = (
        outcome.state != STATE_FAILED
        or bool(outcome.applied_count)
        or bool(engine_changed)
    )
    return outcome.state, changed


__all__ = [
    "CONTRACT_KEYS",
    "DomainOutcome",
    "DispatchWitness",
    "FAILED_STATUS_TOKENS",
    "MUTATION_METHOD_PREFIXES",
    "PARTIAL_STATUS_TOKENS",
    "STAGE_POST_DISPATCH",
    "STAGE_VALIDATION",
    "STATES",
    "STATE_FAILED",
    "STATE_PARTIAL",
    "STATE_SUCCEEDED",
    "STATE_UNKNOWN",
    "SUCCEEDED_STATUS_TOKENS",
    "UNKNOWN_STATUS_TOKENS",
    "VERIFICATION_EVIDENCE_KEYS",
    "VERIFICATION_FAILED",
    "VERIFICATION_NOT_APPLICABLE",
    "VERIFICATION_NOT_RUN",
    "VERIFICATION_PASSED",
    "VERIFICATION_UNKNOWN",
    "classify",
    "classify_envelope",
    "current_witness",
    "domain_envelope",
    "final_state",
    "is_mutation_method",
    "record_engine_method",
    "witness_scope",
]
