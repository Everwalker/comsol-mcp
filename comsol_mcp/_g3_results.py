"""``result.sample_path``: the minimal result-sampling adapter (W16 acceptance
infrastructure).

Why this module exists
----------------------
The W16 acceptance chains of ``docs/comsol_mcp_design_v1/NEXT_GOAL_MAC_G3.md``
(§8, T018/T019 chains A and B) drive a public MCP action named
``result.sample_path``: ``tools/phase4_run_mcp.py`` samples the temperature
along a line through the solved block and compares it with a pre-registered
analytic reference.  The action sits in the ``result`` domain behind the G4
implementation gate.  §8 authorises exactly this much and no more:

    "使用现有求值/导出能力提供这些测试所需的最小结果。若需要一个最小采样或结果
     绑定适配器，记录为 W16 验收基础设施；不顺势展开整个 W17 结果系统或 W18
     绘图平台。"

This module is therefore *not* the W17 results system: it is one line-sampling
adapter built on one documented ephemeral COMSOL feature, and it refuses
everything it did not verify offline.  It records the operations it wanted but
could not use in ``ALLOWLIST_ADDITIONS`` / ``UNVERIFIED_PATHS`` and in the
returned data.

API provenance (COMSOL 6.4.0.293, installed under ``/Applications/COMSOL64``)
-----------------------------------------------------------------------------
Every engine call below is verified against one of two local sources:

* ``javap -cp apiplugins/com.comsol.api_1.0.0.jar <class>`` of the installed
  public API jar:
  ``Model.result() -> Results``; ``Results.numerical() -> NumericalFeatureList``
  (``create(String,String)``), ``Results.dataset() -> DatasetFeatureList``,
  ``Results.tags()/remove(String)``; ``NumericalFeature.getData() ->
  double[][][]``, ``getReal() -> double[][]``, ``isComplex()``,
  ``setInterpolationCoordinates(double[][])``; ``PropFeature.set(String,String)``,
  ``set(String,double[][])``, ``setIndex(String,String,int)``,
  ``getString/getStringArray/getDoubleArray/getType``; ``Model.sol(String) ->
  SolverSequence`` with ``getPVals() -> double[]`` and ``study() -> String``;
  ``Study.feature()``; ``StudyFeature.type()``/``PropFeature.getType()``.
* The local COMSOL 6.4 documentation corpus
  (``COMSOL-6.4-KB/kb.py``):
  * results API page **Interp** (``comsol_api_results.52.082.html``, sha256
    ``156412ab29631518953b57d6948b88a0181bf5312984b1a0f9e840a6ad848421``):
    ``model.result().numerical().create(<ftag>,"Interp")`` +
    ``set(property,<value>)`` + ``getData()`` + ``getCoordinates()`` +
    ``run()`` + ``isComplex()``; ``getData()`` "returns the real part of the
    result, recomputing the feature if necessary ... ordered
    ``result[expression][solnum][coordinates]``"; property table: ``coord``
    ("the columns of the coord property are the coordinates for the evaluation
    points"; rows = space dimension means global coordinates), ``data``,
    ``expr``, ``unit``, ``solnum``, ``t`` ("the times to use, available when
    the underlying solution is transient").
  * results API page **Solution** (``comsol_api_results.52.156.html``, Table
    7-146 "Valid Property/Value Pairs for Solution Datasets"): a Solution
    dataset publishes ``solution`` ("The solution this dataset refers to",
    default "First compatible solution") plus ``comp`` and ``geom``; ``geom`` is
    "only applicable for components with more than one geometry", so the adapter
    falls back to the single component/geometry of the model when the readback
    is empty.  A dataset that publishes no ``solution`` property is refused
    unless ``spec.solution`` names one explicitly.
  * Programming Reference / Application Programming Guide (pages 275-281, 547,
    876, 1032): ``setIndex("expr", ...)`` / ``setIndex("unit", ...)``,
    ``model.sol(<tag>).getPVals()``, ``model.study(<tag>).feature(<ftag>)
    .getString("tunit")``, and the SolutionInfo route for stored output times.
  * The canonical stored-time route is ``SolutionInfo``
    (``model.sol(<tag>).getSolutioninfo()`` -> ``getLevelNames()/getSolnum()/
    getVals()/getOuterSolnum()``, documented in
    ``comsol_api_solver.51.10.html``).  The G3.3 §4 (F04) fix publishes the four
    accessors this module actually calls (``getSolutioninfo``,
    ``getOuterSolnum``, ``getMaxInner``, ``getLevelNames`` - see
    ``ALLOWLIST_ADDITIONS_PUBLISHED``) and ``dataset.solution_indices`` reads the
    outer/inner axes from them instead of inventing an index; the remaining
    SolutionInfo accessors and the EvaluationGroup route stay reported in
    ``ALLOWLIST_ADDITIONS``.  ``result.sample_path`` keeps using the verified
    substitutes it *can* call - the numerical feature's own transient ``t``
    property, ``SolverSequence.getPVals()`` and the associated study step's
    type/``tlist``/``tunit`` - and reports which one it used in
    ``solution_axis.source``.  Nothing is ever invented: an axis that cannot be
    read is reported as unavailable and the ``t`` column is omitted.

Result contract (drives ``tools/phase4_run_mcp.py`` ``_check_chain_a`` /
``_check_chain_b``)
------------------------------------------------------------------------------------
``data["samples"]`` is a list of row objects; ``data["time_values"]`` is the
stored time list for a time-dependent dataset.

* steady dataset -> one row per path point: ``x``, ``y``, ``z``, ``solnum``,
  then one key per requested expression;
* time-dependent dataset -> one row per (stored solution) x (path point), with
  ``time`` and ``t`` carrying the solution time and ``time_values`` carrying the
  same list once.

The sample table publishes **one** time key, ``time``: the former ``t`` alias was
removed because ``t`` and the temperature expression ``T`` differ only in case,
so any case-insensitive reader (``_sample_series()`` in the driver resolves row
keys that way) would resolve whichever key came first in the JSON object - i.e.
the meaning of the table depended on field order.  Instead of ordering keys, the
payload now carries ``columns``/``roles``: an unambiguous, order-independent
column contract that names each key's role.  The coordinate columns are the
requested path points (in the model length unit, echoed in ``data["units"]``);
the engine's own ``getCoordinates()`` readback is attempted and reported in
``coordinate_readback`` (``VERIFIED``/``MISMATCH``/``UNAVAILABLE``), and a
mismatch is a failed *verification* (``verification_status = FAILED``) rather
than a difference to ignore.  No unit conversion happens anywhere in this
module.

Expression names that would collide *exactly* with a column this adapter owns
(``x``/``y``/``z``/``solnum``/``time``/``t``) are refused with
``INVALID_REQUEST`` before the first engine call, as are two expressions that
differ only in case, and an expression whose name differs only in case from a
*published* column (e.g. ``Time`` or ``X``).  The rule compares against the
published columns only: chain B samples the expression ``"T"`` on a transient
dataset, and ``"t"`` is not ``"time"``, so that call stays legal and the table
stays unambiguous under any key order.

Mutation discipline (§4): the ephemeral ``Interp`` node is created, read and
removed in this module; a failure after the create reports
``status.execution_state_unknown`` / ``cleanup.cleanup_failed`` and never claims
that nothing happened.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
from functools import wraps
from typing import Any, Mapping, Sequence
import uuid

from ._execution_contract import PreWriteRefusal
from ._g2_contract import ExecutionContractError, NodePath
from ._g2_engine import (
    _active_unknown_dispatch_attempt,
    _call,
    _retain_unknown_dispatch_owner,
    _worker_failure_code,
    _worker_failure_unknown,
    result_unknown_dispatch_scope,
)
from ._g2_public_api import _result_unit_evaluator
from ._artifact_store import ArtifactStore, trusted_project_root
from ._result_budget import (
    ResultBudgetRefused,
    guarded_getdata,
    plan_result_budget,
)
from ._g3_common import (
    allowlist_rejected,
    bound_model,
    call_probe as _common_call_probe,
    describe_engine_failure,
    error_code_of,
    geometry_length_unit,
    geometry_sdim,
    node_not_found,
    optional_property_available,
    operation_arguments,
    reject_unknown_keys,
    require_entity_id_array,
    require_bool,
    require_int,
    require_mapping,
    require_number,
    require_string,
    require_string_array,
    resolve_path,
    tag_list,
)
from ._probe_manage import (
    _completion as _probe_completion,
    _read_property as _probe_read_property,
    _unwrap_property_value as _probe_unwrap_property_value,
    _write_properties as _probe_write_properties,
)

# ---------------------------------------------------------------------------
# vocabulary, limits and provenance
# ---------------------------------------------------------------------------

# These are limits on the numeric scalar payload admitted by the client-side
# result adapter.  They are deliberately not presented as COMSOL/Worker peak
# memory limits: JSON, Python object overhead, transport buffers, and the
# engine's internal cache are outside this estimate and remain unmeasured.
RESULT_NUMERIC_PAYLOAD_MAX_ELEMENTS = 1_000_000
RESULT_NUMERIC_PAYLOAD_MAX_BYTES = 64 * 1024 * 1024
W21_FIELD_READBACK_MAX_NUMERIC_SCALARS = 65_536
W21_FIELD_READBACK_MAX_JSON_BYTES = 8 * 1024 * 1024

OPERATION_ID = "result.sample_path"

#: ``model.result().numerical().create(<ftag>,"Interp")`` - the type string is
#: documented on the Interp page of the results API (see the module docstring).
NUMERICAL_FEATURE_TYPE = "Interp"

#: ``spec`` keys this adapter accepts.  Compared with the published
#: ``common.schema.json#/$defs/EvaluationSpec`` (``additionalProperties: false``)
#: the extras are exactly the flat ``dataset`` the W16 driver sends and the
#: per-solution selection keys that ``_refuse_unsupported_options`` refuses with
#: ``API_UNSUPPORTED`` instead of ignoring them.
ACCEPTED_SPEC_KEYS: tuple[str, ...] = (
    "expressions", "dataset", "solution", "units", "aggregate", "complex_mode",
    "selection", "storage", "coordinate_frame", "weight_expression",
    "inner", "outer", "time", "frequency", "parameters",
)

#: Accepted but not implemented: refused explicitly (§ "never approximate").
REFUSED_SPEC_KEYS: tuple[str, ...] = ("inner", "outer", "time", "frequency", "parameters")

#: ``storage="auto"`` keeps samples inline up to this element count and publishes a
#: project-scoped artifact above it.  The delivered adapter hardcoded 1000 here; it
#: is named now because the boundary is part of the answer the caller gets back.
AUTO_ARTIFACT_ELEMENT_LIMIT = 1000

#: ``spec.solution`` as an object is the published ``SolutionSpec``.
ACCEPTED_SOLUTION_SPEC_KEYS: tuple[str, ...] = (
    "dataset", "solution", "inner", "outer", "time", "frequency", "parameters",
)

#: Path kinds this adapter implements.  ``path_definition.kind`` is refused for
#: anything else rather than silently reinterpreted.
PATH_KINDS = ("line",)

MIN_SAMPLE_POINTS = 2
MAX_SAMPLE_POINTS = 10_000
MAX_EXPRESSIONS = 32
COORDINATE_COLUMNS = ("x", "y", "z")
SOLUTION_INDEX_COLUMN = "solnum"
TIME_COLUMN = "time"
TIME_COLUMN_ALIAS = "t"

EPHEMERAL_TAG_STEM = "cmssp"
MAX_EPHEMERAL_TAG_ATTEMPTS = 1000

#: Study steps that produce a time-dependent solution.  Source: the verified
#: COMSOL 6.4 study-step table restated in ``_g3_w16.STUDY_STEP_TYPE_SOURCES``
#: (``comsol_api_solver.51.81`` "Transient" = Time Dependent,
#: ``comsol_api_solver.51.82`` "TimeDiscrete"); repeated here so this adapter
#: does not import another workstream module for two names.
TIME_DEPENDENT_STUDY_STEPS = frozenset({"Transient", "TimeDiscrete"})

#: Encoding of a ``double[][]`` argument on the worker wire.  The worker reads
#: ``java_signature`` (``_g2_contract`` TypedValue contract) to select the
#: ``set(String,double[][])`` overload; the nested list alone would be ambiguous
#: between the ``double[][]``/``int[][]``/``String[][]`` overloads.
DOUBLE_MATRIX_SIGNATURE = "double[][]"
DOUBLE_MATRIX_KIND = "float64"

#: Worker allow-list entries this adapter would use if the Java worker published
#: them.  They are *not* used (the implementations below never call them); they
#: are reported so the gap is actionable.  See ``ALLOWLIST_ADDITIONS``.
ALLOWLIST_ADDITIONS: tuple[str, ...] = (
    # SolutionInfo (comsol_api_solver.51.10): the canonical stored output-time /
    # level-name route; needs the accessor plus its methods.
    # getLevels is now implemented in the Worker allow-list; its original
    # R10 SolutionInfo provenance is retained as implemented getter metadata.
    "getVals",
    # EvaluationGroup (Application Programming Guide p.280): the documented
    # "looplevelinput first/last + getReal()" route for output times.
    "evaluationGroup",
    "looplevelinput",
)

#: SolutionInfo route entries that were *published* by the G3.3 §4 (F04) fix and
#: are now actually called by ``read_solution_binding``.  They are listed here
#: (and kept out of ``ALLOWLIST_ADDITIONS``) because the Java worker allow-list
#: and this adapter have to agree: a name reported as "missing" while the code
#: dispatches it is exactly the silent-hole class the allow-list test forbids.
#: javap -cp apiplugins/com.comsol.api_1.0.0.jar (COMSOL 6.4.0.293):
#:   SolverSequence.getSolutioninfo() -> SolutionInfo
#:   SolutionInfo.getOuterSolnum() -> int[]
#:   SolutionInfo.getMaxInner(int[]) -> int
#:   SolutionInfo.getLevelNames() -> String[]
ALLOWLIST_ADDITIONS_PUBLISHED: tuple[str, ...] = (
    # COMSOL 6.3/6.4 SolverSequence.getNU(String) supplies the stored numeric
    # solution count; it does not establish outer/inner tuple identity.
    "getNU",
    # COMSOL 6.4 Study.getSolverSequences(String) is used only by the private
    # initial-stage admission context to bind one solver sequence to its
    # registered study target.
    "getSolverSequences",
    "getSolutioninfo",
    "getOuterSolnum",
    "getMaxInner",
    "getLevelNames",
)

#: Solver-sequence introspection that the worker *does* publish but that this
#: adapter deliberately does not call (it would only corroborate what the study
#: step type already decides).  Recorded so the capability gap is not confused
#: with the additions above.
ALLOWLIST_AVAILABLE_UNUSED: tuple[str, ...] = (
    "getSequenceType",
    "getPNames",
    "getParamVals",
    "getParamNames",
    "isAttached",
)

#: Paths deliberately not implemented by this adapter (W16 infrastructure only,
#: per §8).  Recorded in the result so the boundary is explicit.
UNVERIFIED_PATHS: tuple[dict[str, str], ...] = (
    {"path": "spec.selection / spec.aggregate / spec.weight_expression",
     "reason": "outside the minimal sampler; refused with API_UNSUPPORTED instead of approximated"},
    {"path": "spec.solution.inner / .outer / .time / .frequency / .parameters",
     "reason": "per-solution selection is not implemented; every stored solution is returned and "
               "indexed by the 'solnum' column"},
    {"path": "spec.complex_mode other than 'real'",
     "reason": "NumericalFeature.getData() returns the real part (documented); no silent complex reshuffle"},
    {"path": "path_definition kinds other than 'line'",
     "reason": "only the line kind the W16 chains need is implemented"},
    {"path": "coordinate readback via getCoordinates()",
     "reason": "documented but not on the worker allow-list; the row coordinates are the requested path points"},
)

SUPPORTED_DATASET_TYPES: frozenset[str] = frozenset({
    "Solution", "CutPoint3D", "CutPoint2D", "CutPoint1D",
    "CutLine3D", "CutLine2D", "CutLine1D", "CutPlane",
    "Join", "Revolution2D", "Revolution1D", "Mirror3D", "Mirror2D",
    "Grid3D", "Grid2D", "Grid1D", "Edge3D", "Surface", "Volume",
    "Parametric", "Receiver", "Average", "Integral",
})

SUPPORTED_NUMERICAL_TYPES: frozenset[str] = frozenset({
    "EvalGlobal", "EvalPoint", "Eval", "Global",
    "IntVolume", "IntSurface", "IntLine", "IntPoint",
    "AvVolume", "AvSurface", "AvLine", "AvPoint",
    "MaxVolume", "MaxSurface", "MaxLine", "MaxPoint",
    "MinVolume", "MinSurface", "MinLine", "MinPoint",
    "Interp",
})
_API_ONLY_NUMERICAL_TYPES: frozenset[str] = frozenset({"Eval", "Global", "Interp"})

COMPLEX_MODES: frozenset[str] = frozenset({"preserve", "real", "imag", "abs", "phase"})
AGGREGATE_MODES: frozenset[str] = frozenset({"none", "global", "integral", "average", "minimum", "maximum", "std", "rms"})


# ---------------------------------------------------------------------------
# argument validation (all of it happens before the first engine call)
# ---------------------------------------------------------------------------


def _finite(value: Any, label: str) -> float:
    number = require_number(value, label)
    return float(number)


def _point(value: Any, label: str) -> list[float]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, Mapping)):
        raise ExecutionContractError("INVALID_REQUEST", f"{label} must be an array of numbers")
    items = list(value)
    if not items:
        raise ExecutionContractError("INVALID_REQUEST", f"{label} must not be empty")
    if len(items) > len(COORDINATE_COLUMNS):
        raise ExecutionContractError(
            "INVALID_REQUEST", f"{label} has {len(items)} coordinates; at most x/y/z are supported"
        )
    return [_finite(item, f"{label}[{index}]") for index, item in enumerate(items)]


def _refuse_unsupported_options(spec: Mapping[str, Any]) -> None:
    """Refuse the EvaluationSpec options this minimal sampler does not honour."""
    aggregate = spec.get("aggregate")
    if aggregate is not None and aggregate != "none":
        raise ExecutionContractError(
            "API_UNSUPPORTED",
            f"spec.aggregate={aggregate!r} is not implemented by this minimal sampling adapter "
            f"(it returns raw point samples; see UNVERIFIED_PATHS)",
        )
    complex_mode = spec.get("complex_mode")
    if complex_mode is not None and complex_mode != "real":
        raise ExecutionContractError(
            "API_UNSUPPORTED",
            f"spec.complex_mode={complex_mode!r} is not implemented; NumericalFeature.getData() returns "
            f"the real part (documented) and this adapter never silently reshapes complex data",
        )
    storage = spec.get("storage")
    if storage is not None and storage not in {"inline", "auto"}:
        raise ExecutionContractError(
            "API_UNSUPPORTED", f"spec.storage={storage!r} is not implemented by this adapter (samples are inline)"
        )
    for name in REFUSED_SPEC_KEYS + ("selection", "weight_expression", "coordinate_frame"):
        if spec.get(name) is not None:
            raise ExecutionContractError(
                "API_UNSUPPORTED",
                f"spec.{name} is not implemented by this minimal sampling adapter; "
                f"the adapter always reads every stored solution of the dataset",
            )


def _validate_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the operation body; refusal happens before any engine call.

    The accepted shape is exactly what the W16 driver sends
    (``spec.expressions``/``spec.dataset``/``spec.solution`` plus
    ``path_definition``); ``spec.solution`` may also be the published
    ``common.schema.json#/$defs/SolutionSpec`` object, whose unimplemented
    per-solution fields (``inner``/``outer``/``time``/``frequency``/
    ``parameters``) are refused with ``API_UNSUPPORTED`` rather than ignored.
    ``ACCEPTED_SPEC_KEYS`` records the resulting vocabulary against the schema.
    """
    args = operation_arguments(arguments, ("spec", "path_definition"), ("spec", "path_definition"))
    spec = require_mapping(args["spec"], "spec")
    reject_unknown_keys(spec, ACCEPTED_SPEC_KEYS, "spec")
    expressions = require_string_array(spec.get("expressions"), "spec.expressions")
    if len(expressions) > MAX_EXPRESSIONS:
        raise ExecutionContractError(
            "INVALID_REQUEST", f"spec.expressions accepts at most {MAX_EXPRESSIONS} expressions"
        )
    _check_row_key_collisions(expressions)
    _refuse_unsupported_options(spec)

    dataset = spec.get("dataset")
    solution = spec.get("solution")
    if solution is not None and isinstance(solution, Mapping):
        solution_spec = require_mapping(solution, "spec.solution")
        reject_unknown_keys(solution_spec, ACCEPTED_SOLUTION_SPEC_KEYS, "spec.solution")
        if dataset is None:
            dataset = solution_spec.get("dataset")
        solution = solution_spec.get("solution")
        _refuse_unsupported_options({key: value for key, value in solution_spec.items() if key != "dataset"})
    dataset_tag = require_string(dataset, "spec.dataset") if dataset is not None else None
    if dataset_tag is None:
        raise ExecutionContractError(
            "INVALID_REQUEST",
            "spec.dataset is required: this adapter binds the ephemeral Interp feature to a named dataset "
            "(EvaluationSpec.SolutionSpec requires 'dataset')",
        )
    solution_tag = require_string(solution, "spec.solution") if solution is not None else None

    units = spec.get("units")
    expression_units: list[str] | None = None
    if units is not None:
        expression_units = require_string_array(units, "spec.units")
        if len(expression_units) != len(expressions):
            raise ExecutionContractError(
                "INVALID_REQUEST",
                f"spec.units has {len(expression_units)} entries for {len(expressions)} expressions",
            )

    path = require_mapping(args["path_definition"], "path_definition")
    reject_unknown_keys(path, ("kind", "start", "end", "samples"), "path_definition")
    kind = require_string(path.get("kind"), "path_definition.kind")
    if kind not in PATH_KINDS:
        raise ExecutionContractError(
            "INVALID_REQUEST",
            f"path_definition.kind {kind!r} is not supported; this adapter implements {list(PATH_KINDS)}",
        )
    start = _point(path.get("start"), "path_definition.start")
    end = _point(path.get("end"), "path_definition.end")
    if len(start) != len(end):
        raise ExecutionContractError(
            "INVALID_REQUEST",
            f"path_definition.start has {len(start)} coordinates but end has {len(end)}",
        )
    samples = require_int(path.get("samples"), "path_definition.samples",
                          minimum=MIN_SAMPLE_POINTS, maximum=MAX_SAMPLE_POINTS)
    if start == end:
        raise ExecutionContractError(
            "INVALID_REQUEST", "path_definition.start and end are identical; the line is degenerate"
        )
    return {
        "expressions": expressions,
        "expression_units": expression_units,
        "dataset": dataset_tag,
        "solution": solution_tag,
        "kind": kind,
        "start": start,
        "end": end,
        "samples": samples,
    }


def _path_points(request: Mapping[str, Any]) -> list[list[float]]:
    """Evenly spaced points from ``start`` to ``end`` (both endpoints included)."""
    start, end, count = request["start"], request["end"], int(request["samples"])
    points: list[list[float]] = []
    for index in range(count):
        fraction = index / (count - 1)
        points.append([value + (end[axis] - value) * fraction for axis, value in enumerate(start)])
    return points


def _check_row_key_collisions(expressions: Sequence[str]) -> None:
    """Refuse expression names that would collide with a column this adapter owns.

    Two rules, both **order-independent**:

    * an expression whose *exact* name is one of the keys this adapter writes
      with a different value (``x``/``y``/``z``/``solnum``/``time``/``t``) is
      refused - that would be one JSON key with two meanings;
    * an expression whose name differs only in case from a *published* column
      (``x``, ``y``, ``z``, ``solnum``, ``time``) is refused as well, because any
      case-insensitive reader (the phase-4 driver's ``_sample_series`` resolves
      row keys that way) would then pick whichever of the two keys comes first
      in the JSON object - i.e. the meaning of the table would depend on field
      order.  The comparison is deliberately against the *published* columns
      only: the W16 chain-B call samples the expression ``T`` on a transient
      dataset, and ``"t" != "time"`` case-insensitively, so ``T`` stays legal.

    The time axis is published once, as ``time`` (see :data:`TIME_COLUMN`); the
    former ``t`` alias was removed precisely because it made the table
    order-dependent: ``t`` and the expression ``T`` differ only in case.
    """
    published = {*COORDINATE_COLUMNS, SOLUTION_INDEX_COLUMN, TIME_COLUMN}
    reserved = {*published, TIME_COLUMN_ALIAS}
    seen: dict[str, str] = {}
    for expression in expressions:
        key = expression.strip()
        if key in reserved:
            raise ExecutionContractError(
                "INVALID_REQUEST",
                f"expression name {expression!r} collides with a column this adapter publishes "
                f"({sorted(reserved)}); rename it or request it through a dedicated evaluation action",
            )
        folded = key.lower()
        if folded in {column.lower() for column in published}:
            raise ExecutionContractError(
                "INVALID_REQUEST",
                f"expression name {expression!r} differs only in case from the published column "
                f"{folded!r}; a case-insensitive reader of the sample table would resolve whichever "
                f"key comes first, so the table's meaning would depend on JSON field order",
            )
        if folded in seen:
            raise ExecutionContractError(
                "INVALID_REQUEST",
                f"expressions {seen[folded]!r} and {expression!r} differ only in case; the sample table "
                f"cannot publish both (the driver resolves row keys case-insensitively)",
            )
        seen[folded] = expression


# ---------------------------------------------------------------------------
# engine helpers
# ---------------------------------------------------------------------------


def call_probe(node: Any, method: str, *args: Any,
               include_engine_failure_details: bool = False) -> dict[str, Any]:
    """Keep the shared optional-probe contract while fencing result attempts."""
    if _active_unknown_dispatch_attempt() is None:
        try:
            return {"ok": True, "value": getattr(node, method)(*args), "error": None}
        except Exception as exc:
            if _worker_failure_unknown(exc) or error_code_of(exc) == "EXECUTION_STATE_UNKNOWN":
                raise
            if include_engine_failure_details:
                error = describe_engine_failure(exc, method)
            else:
                error = {
                    "code": error_code_of(exc),
                    "message": f"COMSOL {method} probe failed: {type(exc).__name__}",
                    "allowlist_entry_required": method if allowlist_rejected(exc) else None,
                    "execution_state_unknown": False,
                }
            return {"ok": False, "value": None, "error": error, "execution_state_unknown": False}
    try:
        return {"ok": True, "value": _call(node, method, *args), "error": None}
    except Exception as exc:
        if _worker_failure_unknown(exc):
            raise
        if include_engine_failure_details:
            error = describe_engine_failure(exc, method)
        else:
            error = {
                "code": error_code_of(exc),
                "message": f"COMSOL {method} probe failed: {type(exc).__name__}",
                "allowlist_entry_required": method if allowlist_rejected(exc) else None,
            }
        return {"ok": False, "value": None, "error": error}


class _FencedNativeMethod:
    """Route a legacy helper's direct Java method invocation through _call."""

    __slots__ = ("receiver", "method")

    def __init__(self, receiver: Any, method: str) -> None:
        self.receiver = receiver
        self.method = method

    def __call__(self, *args: Any) -> Any:
        method = self.method
        if type(method) is not str:
            raise ExecutionContractError("API_UNSUPPORTED", "result helper method must be a string")
        # Exact methods used by the fenced result helpers. A few optional
        # probes remain here so the Worker can report its own refusal.
        if method not in {
            "component", "dataset", "get", "getData", "getImagData",
            "getLevelNames", "getOuterSolnum", "getPNames", "getPvals",
            "getSolnum", "getSolnums", "getString", "getType", "getUnits",
            "geom", "hasProperty", "modelNode", "properties", "result", "sol", "tags",
        }:
            raise ExecutionContractError(
                "API_UNSUPPORTED",
                "selected result helper method is unsupported",
            )
        value = _call(self.receiver, method, *args)
        from ._java_worker import RemoteJava

        if isinstance(value, RemoteJava):
            _retain_unknown_dispatch_owner(self.receiver, value, args)
            return _FencedNativeReceiver(value)
        return value


class _FencedNativeReceiver:
    """Proxy receivers used by legacy readers that invoke Java methods directly."""

    __slots__ = ("receiver",)

    def __init__(self, receiver: Any) -> None:
        self.receiver = receiver

    def __getattr__(self, name: str) -> Any:
        value = getattr(self.receiver, name)
        if callable(value):
            return _FencedNativeMethod(self.receiver, name)
        from ._java_worker import RemoteJava

        if isinstance(value, RemoteJava):
            _retain_unknown_dispatch_owner(self.receiver, value)
            return _FencedNativeReceiver(value)
        # Scalars, arrays, maps, and ordinary data objects keep their existing
        # value semantics. Only an actual SDK receiver can carry the call fence.
        return value


def _fence_native_receiver(receiver: Any) -> Any:
    if _active_unknown_dispatch_attempt() is None:
        return receiver
    return _FencedNativeReceiver(receiver)


def _record(node: Any, method: str, *args: Any, errors: list[dict[str, Any]]) -> Any:
    """Call an optional accessor and *record* a refusal instead of hiding it."""
    result = call_probe(node, method, *args)
    if result["ok"]:
        return result["value"]
    detail = result.get("error") or {}
    entry = {
        "method": method,
        "code": detail.get("code"),
        "message": detail.get("message"),
        "allowlist_entry_required": detail.get("allowlist_entry_required"),
    }
    if entry not in errors:
        errors.append(entry)
    return None


def _optional_property_or_record(node: Any, property_name: str, errors: list[dict[str, Any]],
                                 *, tag: str | None = None) -> bool:
    method = "hasProperty"
    try:
        if not callable(getattr(node, method, None)):
            method = "properties"
        return optional_property_available(node, property_name)
    except Exception as exc:  # noqa: BLE001 - report determinate property-read failures
        if _worker_failure_unknown(exc) or error_code_of(exc) == "EXECUTION_STATE_UNKNOWN":
            raise
        entry = {
            "method": method,
            "property": property_name,
            "code": _worker_failure_code(exc) or error_code_of(exc),
            "message": str(exc)[:600],
            "allowlist_entry_required": method if allowlist_rejected(exc) else None,
        }
        if tag is not None:
            entry["tag"] = tag
        if entry not in errors:
            errors.append(entry)
        return False


def _string_or_none(node: Any, property_name: str, errors: list[dict[str, Any]],
                    *, tag: str | None = None) -> str | None:
    if not _optional_property_or_record(node, property_name, errors, tag=tag):
        return None
    value = _record(node, "getString", property_name, errors=errors)
    return value if isinstance(value, str) and value else None


def _node_type(node: Any, errors: list[dict[str, Any]] | None = None) -> str | None:
    val = _record(node, "getType", errors=errors if errors is not None else [])
    return str(val) if isinstance(val, str) and val else None


def _prop_value(node: Any, property_name: str) -> Any:
    for method in ("getString", "getDouble", "getInt", "getBoolean", "getStringArray", "getDoubleArray"):
        probe = call_probe(node, method, property_name)
        if probe["ok"] and probe["value"] is not None:
            return probe["value"]
    return None




def _call_recorded(node: Any, method: str, *args: Any, errors: list[dict[str, Any]]) -> Any:
    """``_call`` for a step whose failure must carry its allow-list status."""
    try:
        return _call(node, method, *args)
    except ExecutionContractError as exc:
        entry = {
            "method": method,
            "code": exc.code,
            "message": str(exc),
            "allowlist_entry_required": method if allowlist_rejected(exc) else None,
        }
        if entry not in errors:
            errors.append(entry)
        raise


def _solver_sequence_parameter_observation(
    solution: Any,
    solution_info: Any,
    *,
    study_tag: str | None,
    solution_tag: str,
    stationary_count_only: bool = False,
) -> dict[str, Any]:
    """Capture the SolverSequence's typed complex parameter axis separately.

    COMSOL's direct SolverSequence getters are a supplemental raw observation;
    they do not replace SolutionInfo's outer/inner tuple mapping and must never
    turn ``parameters_complete`` into true.  ``getSize()`` is documented as
    ``[degrees_of_freedom, solnums]``.  Each ``getPVals(solnum)`` and
    ``getPValsImag(solnum)`` call uses the documented one-based solution number.
    """
    errors: list[dict[str, Any]] = []

    def read(node: Any, method: str, *args: Any) -> Any:
        return _record(node, method, *args, errors=errors)

    type_value = read(solution, "getType")
    sequence_type = read(solution, "getSequenceType")
    attached = read(solution, "isAttached")
    observed_study = read(solution, "study")
    raw_size = read(solution, "getSize")
    raw_size_multi = read(solution, "getSizeMulti")
    raw_numeric_count = read(solution, "getNU", "Sol") if stationary_count_only and type_value in {"Stationary", None} else None
    raw_names = read(solution, "getPNames")
    stationary_count_candidate = stationary_count_only and (type_value == "Stationary" or type_value is None)
    names = list(raw_names) if isinstance(raw_names, (list, tuple)) else None
    size = list(raw_size) if isinstance(raw_size, (list, tuple)) else None
    size_multi = list(raw_size_multi) if isinstance(raw_size_multi, (list, tuple)) else None
    solnum_count: int | None = None
    size_valid = (
        size is not None and len(size) == 2
        and all(type(item) is int and item >= 0 for item in size)
    )
    if not size_valid and raw_size is not None:
        errors.append({"method": "getSize", "code": "SOLVER_SEQUENCE_SIZE_SHAPE_INVALID",
                       "message": "getSize() must return exactly two nonnegative integers"})
    if (size_multi is None or len(size_multi) != 2
            or any(type(item) is not int or item < 0 for item in size_multi)):
        if raw_size_multi is not None:
            errors.append({"method": "getSizeMulti", "code": "SOLVER_SEQUENCE_SIZE_MULTI_SHAPE_INVALID",
                           "message": "getSizeMulti() must return exactly two nonnegative integers"})
        size_multi = None
    if size_valid:
        solnum_count = size[1]
        if not 1 <= solnum_count <= 4096:
            errors.append({"method": "getSize", "code": "SOLVER_SEQUENCE_SOLNUM_COUNT_UNSUPPORTED",
                           "message": "documented getSize()[1] solution count must be in 1..4096"})
            solnum_count = None
    if not stationary_count_candidate and names is not None and any(
            not isinstance(name, str) or (not name and index != len(names) - 1)
            for index, name in enumerate(names)):
        errors.append({"method": "getPNames", "code": "SOLVER_SEQUENCE_PARAMETER_NAMES_INVALID",
                       "message": "parameter names must be strings with at most one trailing empty placeholder"})
        names = None
    elif not stationary_count_candidate and names is None and raw_names is not None:
        errors.append({"method": "getPNames", "code": "SOLVER_SEQUENCE_PARAMETER_NAMES_SHAPE_INVALID",
                       "message": "getPNames() must return a string array"})

    values_by_solnum: list[dict[str, Any]] = []
    if not stationary_count_candidate and solnum_count is not None:
        for solnum in range(1, solnum_count + 1):
            real = read(solution, "getPVals", solnum)
            imag = read(solution, "getPValsImag", solnum)
            real_values = list(real) if isinstance(real, (list, tuple)) else None
            imag_values = list(imag) if isinstance(imag, (list, tuple)) else None
            values_by_solnum.append({
                "solnum": solnum,
                "real_getter": {"method": "SolverSequence.getPVals(int)", "arguments": [solnum],
                                "raw": real_values},
                "imag_getter": {"method": "SolverSequence.getPValsImag(int)", "arguments": [solnum],
                                "raw": imag_values},
            })

    units_by_name: dict[str, Any] = {}
    unit_observations: list[dict[str, Any]] = []
    if not stationary_count_candidate and names is not None and solution_info is not None:
        for name in names:
            if name == "":
                continue  # COMSOL's trailing placeholder is not a parameter name.
            unit = read(solution_info, "getUnit", name)
            units_by_name[name] = unit if isinstance(unit, str) and unit else None
            unit_observations.append({"name": name, "method": "SolutionInfo.getUnit(String)",
                                      "arguments": [name], "value": units_by_name[name]})
    elif not stationary_count_candidate:
        units_by_name = {name: None for name in (names or [])}

    count_scope_errors: list[dict[str, Any]] = []
    level_names = _record(solution_info, "getLevelNames", errors=count_scope_errors) \
        if solution_info is not None else None
    levels = _record(solution_info, "getLevels", errors=count_scope_errors) \
        if solution_info is not None else None
    outer_solnums = _record(solution_info, "getOuterSolnum", errors=count_scope_errors) \
        if solution_info is not None else None
    count_scope = {
        "getLevelNames": list(level_names) if isinstance(level_names, (list, tuple)) else level_names,
        "getLevels": levels,
        "getOuterSolnum": list(outer_solnums) if isinstance(outer_solnums, (list, tuple)) else outer_solnums,
        "getOuterSolnum_semantics": "empty means no outer parameter/values per official COMSOL 6.3/6.4 SolutionInfo API docs",
        "read_errors": count_scope_errors,
    }

    # A stationary solution with the R9-observed blank parameter-name marker
    # must be witnessed from its raw allocation/count metadata. Calling
    # getPVals/getPValsImag or getUnit would reinterpret that marker as a real
    # parameter and adds no count evidence. This opt-in branch is used only by
    # the bounded count observer below; the shared general-purpose observer
    # keeps its existing typed-parameter behavior.
    if stationary_count_candidate:
        # Repeat the count and identity getters before any numerical getData
        # call. This is a scoped stability check, not an atomic COMSOL CAS.
        second_size = read(solution, "getSize")
        second_size_multi = read(solution, "getSizeMulti")
        second_numeric_count = read(solution, "getNU", "Sol")
        second_type = read(solution, "getType")
        second_sequence_type = read(solution, "getSequenceType")
        second_attached = read(solution, "isAttached")
        second_study = read(solution, "study")
        second_names = read(solution, "getPNames")
        second_count_scope_errors: list[dict[str, Any]] = []
        second_level_names = _record(solution_info, "getLevelNames", errors=second_count_scope_errors) \
            if solution_info is not None else None
        second_levels = _record(solution_info, "getLevels", errors=second_count_scope_errors) \
            if solution_info is not None else None
        second_outer_solnums = _record(solution_info, "getOuterSolnum", errors=second_count_scope_errors) \
            if solution_info is not None else None
        raw_pnames = list(raw_names) if isinstance(raw_names, (list, tuple)) else raw_names
        second_count_scope = {
            "getLevelNames": list(second_level_names) if isinstance(second_level_names, (list, tuple)) else second_level_names,
            "getLevels": second_levels,
            "getOuterSolnum": list(second_outer_solnums) if isinstance(second_outer_solnums, (list, tuple)) else second_outer_solnums,
            "read_errors": second_count_scope_errors,
        }
        if (isinstance(raw_pnames, list) and raw_pnames
                and all(isinstance(name, str) and name for name in raw_pnames)):
            parameter_interpretation = (
                "real parameter names preserved as raw sequence metadata; no per-pair values or axes inferred"
            )
        elif (isinstance(raw_pnames, list) and raw_pnames
                and all(isinstance(name, str) and not name for name in raw_pnames)):
            parameter_interpretation = (
                "raw empty-string getPNames marker preserved exactly; not interpreted as a parameter name or unit"
            )
        else:
            parameter_interpretation = (
                "raw getPNames result preserved; parameter identity unavailable and no per-pair values inferred"
            )
        return {
            "status": ("OBSERVED_STATIONARY_COUNT_ONLY_INPUTS" if type_value == "Stationary"
                       else "UNVERIFIED_STATIONARY_TYPE_READ_ERROR"),
            "stationary_count_only_candidate": True,
            "source": "direct SolverSequence.getType/getSequenceType/isAttached/study/getSize/getSizeMulti/getPNames and SolutionInfo count-scope getters; raw R9 shape only",
            "solution_tag": solution_tag,
            "receiver": "model.sol(<dataset-bound solution tag>)",
            "sequence_type": sequence_type if isinstance(sequence_type, str) else None,
            "solution_type": type_value if isinstance(type_value, str) else None,
            "attached": attached if isinstance(attached, bool) else None,
            "study": observed_study if isinstance(observed_study, str) else study_tag,
            "solution_identity_matches_dataset_study": (
                observed_study == study_tag if isinstance(observed_study, str) and study_tag else None),
            "get_size": size if size is not None else raw_size,
            "get_size_raw": raw_size,
            "get_size_semantics": "[degrees_of_freedom, solution_number_count] per official COMSOL 6.3/6.4 SolverSequence API docs",
            "get_size_multi": size_multi if size_multi is not None else raw_size_multi,
            "get_nu_sol": raw_numeric_count,
            "count_recheck": {
                "get_size": list(second_size) if isinstance(second_size, (list, tuple)) else second_size,
                "get_size_multi": list(second_size_multi) if isinstance(second_size_multi, (list, tuple)) else second_size_multi,
                "get_nu_sol": second_numeric_count,
                "solution_type": second_type if isinstance(second_type, str) else None,
                "sequence_type": second_sequence_type if isinstance(second_sequence_type, str) else None,
                "attached": second_attached if isinstance(second_attached, bool) else None,
                "study": second_study if isinstance(second_study, str) else second_study,
                "pnames": list(second_names) if isinstance(second_names, (list, tuple)) else second_names,
                "solution_info_count_scope": second_count_scope,
                "read_errors": errors,
            },
            "get_size_multi_getter": {
                "method": "SolverSequence.getSizeMulti()",
                "status": "CAPTURED" if size_multi is not None else "ERROR",
                "raw": size_multi if size_multi is not None else raw_size_multi,
                "semantics": "[local solution count in multisolution, total solution number count] per official COMSOL 6.3/6.4 SolverSequence API docs",
            },
            "solution_info_count_scope": count_scope,
            "solution_number_count": size[1] if size is not None and len(size) == 2 else None,
            "pnames": raw_pnames,
            "parameter_rows": [],
            "parameter_units_complete": False,
            "parameters_complete": False,
            "interpretation": parameter_interpretation,
            "read_errors": errors,
        }

    rows: list[dict[str, Any]] = []
    rows_shape_valid = names is not None and bool(names)
    if rows_shape_valid:
        for entry in values_by_solnum:
            real = entry["real_getter"]["raw"]
            imag = entry["imag_getter"]["raw"]
            if (real is None or imag is None or len(real) != len(names)
                    or len(imag) != len(names)):
                rows_shape_valid = False
                errors.append({"method": "getPVals/getPValsImag", "code": "SOLVER_SEQUENCE_PARAMETER_SHAPE_MISMATCH",
                               "message": f"solution number {entry['solnum']} values do not match getPNames() length"})
                continue
            for index, name in enumerate(names):
                rows.append({"solnum": entry["solnum"], "parameter_index": index,
                             "name": name, "real": real[index], "imag": imag[index],
                             "unit": units_by_name.get(name)})
    units_complete = bool(names) and all(units_by_name.get(name) for name in names)
    if errors:
        status = "UNVERIFIED_WITH_READ_ERRORS"
    elif not names:
        status = "NO_PARAMETER_NAMES_REPORTED"
    elif not rows_shape_valid:
        status = "UNVERIFIED_SHAPE_MISMATCH"
    elif not units_complete:
        status = "OBSERVED_VALUES_UNITS_UNAVAILABLE"
    else:
        status = "OBSERVED_TYPED_COMPLEX_PARAMETER_VALUES"
    return {
        "status": status,
        "source": "direct SolverSequence.getPNames/getSize/getPVals(int)/getPValsImag(int); supplemental to SolutionInfo",
        "solution_tag": solution_tag,
        "receiver": "model.sol(<dataset-bound solution tag>)",
        "sequence_type": sequence_type if isinstance(sequence_type, str) else None,
        "solution_type": type_value if isinstance(type_value, str) else None,
        "attached": attached if isinstance(attached, bool) else None,
        "study": observed_study if isinstance(observed_study, str) else study_tag,
        "solution_identity_matches_dataset_study": (
            observed_study == study_tag if isinstance(observed_study, str) and study_tag else None),
        "get_size": size,
        "get_size_semantics": "[degrees_of_freedom, solution_number_count] per COMSOL 6.4 documentation",
        "get_size_multi": size_multi,
        "get_size_multi_getter": {
            "method": "SolverSequence.getSizeMulti()",
            "status": "CAPTURED" if size_multi is not None else "ERROR",
            "raw": size_multi if size_multi is not None else raw_size_multi,
            "semantics": "[local solution count in multisolution, total solution number count] per official COMSOL 6.3/6.4 SolverSequence API docs",
        },
        "solution_info_count_scope": count_scope,
        "solution_number_count": solnum_count,
        "pnames": names,
        "solution_values": values_by_solnum,
        "unit_observations": unit_observations,
        "parameter_rows": rows,
        "parameter_units_complete": units_complete,
        "parameters_complete": False,
        "interpretation": "raw sequence-level complex values only; no outer/inner tuple mapping or complete parameter combinations inferred",
        "read_errors": errors,
    }


def _unique_tag(existing: Sequence[str]) -> str:
    taken = {str(item) for item in existing}
    for index in range(1, MAX_EPHEMERAL_TAG_ATTEMPTS):
        candidate = f"{EPHEMERAL_TAG_STEM}{index}"
        if candidate not in taken:
            return candidate
    raise ExecutionContractError(
        "EXECUTION_STATE_UNKNOWN",
        f"no free ephemeral tag ({EPHEMERAL_TAG_STEM}1..{EPHEMERAL_TAG_STEM}{MAX_EPHEMERAL_TAG_ATTEMPTS - 1}) "
        f"is available in the results tree",
    )


def _axis_values(value: Any, count: int) -> list[float] | None:
    """Return ``count`` finite numbers, or ``None`` when the read is unusable."""
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, Mapping)):
        return None
    items = list(value)
    if len(items) != count:
        return None
    numbers: list[float] = []
    for item in items:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        number = float(item)
        if not math.isfinite(number):
            return None
        numbers.append(number)
    return numbers


def _normalise_samples(raw: Any, expressions: Sequence[str], point_count: int) -> tuple[list[list[list[float]]], int]:
    """Validate ``getData()`` -> ``[expression][solnum][coordinates]``.

    The documented return type is a three-dimensional matrix
    (``comsol_api_results.52.082.html``).  A two-dimensional ``[expression]
    [coordinates]`` readback (single stored solution) is accepted as
    ``solnum == 1`` instead of being misparsed as a missing dimension.
    """
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, Mapping)):
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            f"the Interp feature returned {type(raw).__name__} instead of the documented "
            f"result[expression][solnum][coordinates] matrix",
        )
    series = list(raw)
    if len(series) != len(expressions):
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            f"the Interp feature returned {len(series)} expression series for {len(expressions)} requested "
            f"expressions",
        )
    rows: list[list[list[float]]] = []
    solution_count: int | None = None
    for expression_index, expression in enumerate(expressions):
        block = series[expression_index]
        if not isinstance(block, Sequence) or isinstance(block, (str, bytes, Mapping)):
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                f"the Interp feature returned a non-matrix block for expression {expression!r}",
            )
        block_items = list(block)
        # rank-2 readback: [coordinates] for a single stored solution.
        if block_items and all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in block_items):
            block_items = [block_items]
        if not block_items:
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                f"the Interp feature returned no samples for expression {expression!r}",
            )
        if solution_count is None:
            solution_count = len(block_items)
        elif solution_count != len(block_items):
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                f"expression {expression!r} returned {len(block_items)} stored solutions while the first "
                f"expression returned {solution_count}",
            )
        per_solution: list[list[float]] = []
        for solnum_index, solution_block in enumerate(block_items):
            if not isinstance(solution_block, Sequence) or isinstance(solution_block, (str, bytes, Mapping)):
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN",
                    f"expression {expression!r} solution {solnum_index + 1} is not a coordinate vector",
                )
            values = list(solution_block)
            if len(values) != point_count:
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN",
                    f"expression {expression!r} solution {solnum_index + 1} returned {len(values)} "
                    f"coordinates for {point_count} requested path points",
                )
            numbers: list[float] = []
            for point_index, value in enumerate(values):
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ExecutionContractError(
                        "EXECUTION_STATE_UNKNOWN",
                        f"expression {expression!r} solution {solnum_index + 1} point {point_index} is not "
                        f"a number ({type(value).__name__})",
                    )
                number = float(value)
                if not math.isfinite(number):
                    raise ExecutionContractError(
                        "EXECUTION_STATE_UNKNOWN",
                        f"expression {expression!r} solution {solnum_index + 1} point {point_index} is not "
                        f"finite ({number!r}); the path may leave the geometry",
                    )
                numbers.append(number)
            per_solution.append(numbers)
        rows.append(per_solution)
    if solution_count is None:
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "the Interp feature returned no stored solutions")
    return rows, solution_count


# ---------------------------------------------------------------------------
# context resolution
# ---------------------------------------------------------------------------


def _normalise_coordinate_readback(raw: Any, points: Sequence[Sequence[float]], dimension: int,
                                   errors: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare the engine's coordinate readback with the requested path points.

    The documented ``getCoordinates()`` readback is the same
    ``[space_dimension][points]`` matrix as the ``coord`` property.  A refusal
    (the Worker does not publish the method yet - see ``ALLOWLIST_ADDITIONS``) is
    reported as ``UNAVAILABLE`` with the recorded reason; a readback that does
    not match the requested points is a **failed verification**, not a
    difference to ignore, because it would mean the samples belong to different
    coordinates than the caller asked for.
    """
    result: dict[str, Any] = {
        "attempted": True,
        "status": "UNAVAILABLE",
        "method": "result.numerical(<tag>).getCoordinates()",
        "coordinates": None,
        "max_deviation": None,
        "allowlist_entry_required": "getCoordinates",
        "reason": None,
    }
    if raw is None:
        recorded = [row for row in errors if row.get("method") == "getCoordinates"]
        result["reason"] = (
            recorded[-1].get("message") if recorded
            else "the numerical feature did not publish getCoordinates()"
        )
        result["error_code"] = recorded[-1].get("code") if recorded else None
        return result
    try:
        matrix = _coordinate_matrix(raw, dimension, len(points))
    except ExecutionContractError as exc:
        result.update(status="MISMATCH", reason=str(exc), error_code=exc.code)
        return result
    deviation = 0.0
    for row_index, row in enumerate(matrix):
        for point_index, value in enumerate(row):
            deviation = max(deviation, abs(value - float(points[point_index][row_index])))
    result["coordinates"] = matrix
    result["max_deviation"] = deviation
    tolerance = 1e-12 * max(1.0, max(abs(value) for row in matrix for value in row) if matrix else 1.0)
    if deviation > tolerance:
        result.update(status="MISMATCH", allowlist_entry_required=None,
                      reason=(f"the engine readback differs from the requested path points by up to "
                              f"{deviation!r}; the samples would not belong to the requested coordinates"))
    else:
        result.update(status="VERIFIED", allowlist_entry_required=None, reason=None)
    return result


def _coordinate_matrix(raw: Any, dimension: int, point_count: int) -> list[list[float]]:
    """Validate the ``getCoordinates()`` readback as ``[dimension][points]``."""
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, Mapping)):
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            f"getCoordinates() returned {type(raw).__name__} instead of the documented matrix",
        )
    rows = list(raw)
    if len(rows) != dimension:
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            f"getCoordinates() returned {len(rows)} coordinate rows for a {dimension}D dataset",
        )
    matrix: list[list[float]] = []
    for row in rows:
        if not isinstance(row, Sequence) or isinstance(row, (str, bytes, Mapping)):
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN", "getCoordinates() returned a non-vector coordinate row"
            )
        values = list(row)
        if len(values) != point_count:
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                f"getCoordinates() returned {len(values)} coordinates for {point_count} path points",
            )
        numbers: list[float] = []
        for value in values:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN", f"getCoordinates() returned a non-finite coordinate ({value!r})"
                )
            numbers.append(float(value))
        matrix.append(numbers)
    return matrix


def _require_dataset(results: Any, dataset_tag: str) -> Any:
    container = call_probe(results, "dataset")
    if not container["ok"]:
        raise ExecutionContractError(
            "API_UNSUPPORTED", "this results tree does not expose model.result().dataset()"
        )
    dataset_list = container["value"]
    tags = tag_list(dataset_list)
    if dataset_tag not in tags:
        raise node_not_found(
            f"solution dataset {dataset_tag!r} does not exist (available: {sorted(tags)})"
        )
    return _call(dataset_list, "get", dataset_tag)


_DERIVED_DATASET_TYPES = frozenset({
    "CutPoint1D", "CutPoint2D", "CutPoint3D",
    "CutLine1D", "CutLine2D", "CutLine3D", "CutPlane", "Join",
})


def _resolve_dataset_binding(
    model: Any,
    dataset_tag: str,
    *,
    requested_solution: str | None = None,
) -> dict[str, Any] | None:
    """Read the shared dataset graph before using solution/geometry metadata."""
    try:
        from ._dataset_binding import resolve_dataset_binding
        binding = resolve_dataset_binding(
            _fence_native_receiver(model), dataset_tag, requested_solution=requested_solution
        )
    except Exception as exc:
        if (_worker_failure_unknown(exc)
                or (getattr(exc, "code", None) == "ENGINE_UNRESPONSIVE"
                    and not getattr(exc, "safe_retry", False))):
            if getattr(exc, "code", None) == "EXECUTION_STATE_UNKNOWN":
                raise
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN", "dataset binding Worker read has unresolved state",
                stage="post_dispatch", details={"cause_code": getattr(exc, "code", None)},
            ) from exc
        # Every dataset type requires a resolved binding. A derived dataset's
        # ``data`` property may name an upstream dataset, not a solution;
        # neither that string nor requested solution membership proves binding.
        return {
            "dataset": dataset_tag,
            "dataset_type": None,
            "binding_complete": False,
            "read_errors": [{"code": "DATASET_BINDING_UNAVAILABLE", "message": f"{type(exc).__name__}: {exc}"}],
            "error": {"code": "DATASET_BINDING_UNAVAILABLE", "message": f"{type(exc).__name__}: {exc}"},
        }
    if not isinstance(binding, Mapping):
        return {
            "dataset": dataset_tag,
            "dataset_type": None,
            "binding_complete": False,
            "read_errors": [{"code": "DATASET_BINDING_UNAVAILABLE", "message": "dataset resolver returned a non-mapping result"}],
            "error": {"code": "DATASET_BINDING_UNAVAILABLE", "message": "dataset resolver returned a non-mapping result"},
        }
    return dict(binding)


def _coordinate_context(
    model: Any,
    dataset_node: Any,
    errors: list[dict[str, Any]],
    *,
    dataset_binding: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve the dataset's geometry, its length unit and its space dimension."""
    context: dict[str, Any] = {"component": None, "geometry": None, "length_unit": None,
                               "space_dimension": None, "source": None}
    binding_type = dataset_binding.get("dataset_type") if isinstance(dataset_binding, Mapping) else None
    if binding_type is None:
        try:
            binding_type = _call(dataset_node, "getType")
        except Exception as exc:
            if _worker_failure_unknown(exc):
                raise
            binding_type = None
    if isinstance(dataset_binding, Mapping) and dataset_binding.get("binding_complete") is not True:
        # The resolver is authoritative for every dataset type.  Falling back
        # to a direct ``comp``/``geom`` read after it reports a failed Solution
        # binding can evaluate the wrong component or geometry while claiming
        # success.  Derived datasets were already protected here; the same
        # fail-closed rule applies to base Solution datasets and resolver
        # failures with an unknown type.
        detail = dataset_binding.get("error") or (
            dataset_binding.get("read_errors")
            or [{"code": "DATASET_BINDING_INCOMPLETE", "message": "dataset binding is incomplete"}]
        )[0]
        detail_message = detail.get("message", detail) if isinstance(detail, Mapping) else str(detail)
        binding_errors = dataset_binding.get("read_errors") or []
        if (
            isinstance(detail, Mapping) and detail.get("code") == "SOLUTION_NOT_FOUND"
        ) or any(
            isinstance(item, Mapping) and item.get("code") == "SOLUTION_NOT_FOUND"
            for item in binding_errors
        ):
            missing = next(
                (item for item in binding_errors if isinstance(item, Mapping) and item.get("code") == "SOLUTION_NOT_FOUND"),
                detail if isinstance(detail, Mapping) else None,
            )
            raise node_not_found(
                missing.get("message", detail_message) if isinstance(missing, Mapping) else detail_message,
                details={"dataset_binding": dict(dataset_binding), "read_errors": list(errors)},
            )
        raise PreWriteRefusal(
            "DATASET_BINDING_INCOMPLETE",
            f"dataset binding is incomplete for type {binding_type!r}: {detail_message}",
            details={"dataset_binding": dict(dataset_binding), "read_errors": list(errors)},
        )
    component = None
    geometry = None
    if isinstance(dataset_binding, Mapping) and dataset_binding.get("binding_complete") is True:
        component = dataset_binding.get("component")
        geometry = dataset_binding.get("geometry")
        if not component or not geometry:
            raise PreWriteRefusal(
                "DATASET_BINDING_INCOMPLETE",
                "complete dataset binding did not publish component and geometry",
                details={"dataset_binding": dict(dataset_binding)},
            )
    elif dataset_binding is None:
        # Callers that do not have a resolver witness cannot safely infer the
        # spatial owner from direct properties.  Keep this explicit so a
        # future adapter cannot accidentally reintroduce the old fallback.
        raise PreWriteRefusal(
            "DATASET_BINDING_UNAVAILABLE",
            "dataset binding resolver did not return a read-only binding witness",
        )
    if component and geometry:
        binding_sources = dataset_binding.get("sources", {}) if isinstance(dataset_binding, Mapping) else {}
        if (
            isinstance(binding_sources, Mapping)
            and isinstance(binding_sources.get("component"), str)
            and "dataset.comp" in binding_sources.get("component", "")
            and isinstance(binding_sources.get("geometry"), str)
            and "dataset.geom" in binding_sources.get("geometry", "")
        ):
            context_source = "dataset.comp/dataset.geom"
        elif (
            isinstance(binding_sources, Mapping)
            and isinstance(binding_sources.get("component"), str)
            and "unique" in binding_sources.get("component", "")
            and isinstance(binding_sources.get("geometry"), str)
            and "unique" in binding_sources.get("geometry", "")
        ):
            context_source = "single component/geometry of the model"
        else:
            context_source = "resolved dataset binding graph"
        context.update(
            component=component,
            geometry=geometry,
            source=context_source,
        )
    else:
        # A dataset that does not publish comp/geom still belongs to a component:
        # use it only when the model has exactly one component and one geometry.
        components = _record(model, "component", errors=errors)
        try:
            component_tags = tag_list(components) if components is not None else []
        except ExecutionContractError as exc:
            if _worker_failure_unknown(exc):
                raise
            component_tags = []
        if len(component_tags) == 1:
            comp_node = _call(model, "component", component_tags[0])
            geometries = _record(comp_node, "geom", errors=errors)
            try:
                geometry_tags = tag_list(geometries) if geometries is not None else []
            except ExecutionContractError as exc:
                if _worker_failure_unknown(exc):
                    raise
                geometry_tags = []
            if len(geometry_tags) == 1:
                context.update(component=component_tags[0], geometry=geometry_tags[0],
                               source="single component/geometry of the model")
    if context["component"] and context["geometry"]:
        geometry_node = _call(_call(model, "component", context["component"]), "geom", context["geometry"])
        length_unit_probe = call_probe(geometry_node, "lengthUnit")
        context["length_unit"] = (
            str(length_unit_probe["value"])
            if length_unit_probe["ok"] and length_unit_probe["value"] is not None else None
        )
        space_dimension_probe = call_probe(geometry_node, "getSDim")
        space_dimension = space_dimension_probe["value"]
        context["space_dimension"] = (
            int(space_dimension)
            if space_dimension_probe["ok"] and isinstance(space_dimension, int)
            and not isinstance(space_dimension, bool) else None
        )
        # COMSOL 6.4 exposes the geometry truth through GeomSequence's
        # isAxisymmetric().  Coordinate names and arbitrary boolean
        # properties are not equivalent metadata: treating a failed read as
        # ``False`` would silently omit the 2*pi*r measure factor.  Refuse the
        # evaluation until the real accessor is available and returns a bool.
        if not callable(getattr(geometry_node, "isAxisymmetric", None)):
            raise ExecutionContractError(
                "AXISYMMETRY_STATUS_UNAVAILABLE",
                "geometry.isAxisymmetric() is required to determine the spatial measure",
            )
        try:
            is_axi = _call(geometry_node, "isAxisymmetric")
        except Exception as exc:
            raise ExecutionContractError(
                "AXISYMMETRY_STATUS_UNAVAILABLE",
                f"geometry.isAxisymmetric() failed: {type(exc).__name__}: {str(exc)[:500]}",
            ) from exc
        if not isinstance(is_axi, bool):
            raise ExecutionContractError(
                "AXISYMMETRY_STATUS_UNAVAILABLE",
                "geometry.isAxisymmetric() did not return a boolean",
            )
        context["axisymmetric"] = is_axi
    if isinstance(dataset_binding, Mapping):
        context["dataset_binding"] = dict(dataset_binding)
    return context


def _check_point_dimension(request: Mapping[str, Any], context: Mapping[str, Any]) -> None:
    """A global-coordinate ``coord`` matrix must have one row per space dimension.

    The documented rule (Interp page): rows == space dimension means global
    coordinates; fewer rows means the values are *parameter values on a face or
    edge*.  Silently accepting a shorter vector would therefore change the
    meaning of the sampling, so a mismatch is refused.
    """
    space_dimension = context.get("space_dimension")
    if space_dimension is None:
        return
    if len(request["start"]) != space_dimension:
        raise PreWriteRefusal(
            "INVALID_REQUEST",
            f"path_definition.start has {len(request['start'])} coordinates but the dataset's geometry "
            f"({context.get('component')}/{context.get('geometry')}) is {space_dimension}D; the Interp coord "
            f"property only means global coordinates when its row count equals the space dimension",
        )


def _refuse_roi_dimension_outside_geometry(
    entity_dim: Any, context: Mapping[str, Any], *, aggregate: str, selection: Any,
) -> None:
    """Refuse an aggregate ROI entity dimension the dataset geometry cannot contain.

    COMSOL 6.4 Programming Reference "About Geometric Entities" (doc 6530, chunk
    20325, sha256 33c3b03ae559ebe8872e7e8d3a8d3382e92bab6394f8dbdabec3fa00bc0b6815)
    Table 6-1 names the entity dimensions a geometry of a given space dimension
    contains: a 2D geometry has 2D domains and 1D boundaries, never a 3D domain.
    GeomSequence.getSDim() is the accessor that publishes that space dimension
    (API page "General Information", doc 4180, chunk 16893, sha256
    4e4254475462011806041e4ed9403c62c922607c30f8c67ab72b1300e7c374b6) and this
    module already reads it through _coordinate_context.

    Asking for a missing entity dimension is not a request the engine answers
    harmlessly. A dispatched result().numerical().create(<tag>,"IntVolume") attempt
    against a 2D dataset made the engine raise InvalidPropertyValueException
    "Invalid dataset type" while setting the feature properties, the Worker reply
    stayed unresolved, and the public metric.evaluate ended EXECUTION_STATE_UNKNOWN
    with the model dirty and the job row without finished_at. A request whose ROI
    dimension the resolved geometry
    provably cannot contain is therefore refused here: the geometry metadata has
    already been read and no numerical feature has been created and no selection
    written yet.

    Low-dimensional ROIs stay supported. An edge/boundary/domain selection below
    the geometry dimension is exactly what IntLine/IntSurface exist for, and a 3D
    geometry keeps its 3D ROI, so only a dimension above the geometry own dimension
    is rejected. aggregate="global" has no spatial ROI and a non-integer entity
    dimension stays owned by the MeasureSpec typed refusal. When the geometry read
    published no usable space dimension this gate claims nothing: the request keeps
    the behaviour it had before.
    """
    if aggregate == "global":
        return
    if isinstance(entity_dim, bool) or not isinstance(entity_dim, int):
        return
    space_dimension = context.get("space_dimension")
    if (isinstance(space_dimension, bool) or not isinstance(space_dimension, int)
            or space_dimension < 0):
        return
    if entity_dim <= space_dimension:
        # Includes the documented negative global marker; MeasureSpec owns it.
        return
    raise PreWriteRefusal(
        "INVALID_SELECTION",
        f"selection entity_dimension {entity_dim} cannot exist in the dataset's "
        f"{space_dimension}D geometry ({context.get('component')}/{context.get('geometry')}); "
        "an aggregate ROI dimension must be an entity dimension that geometry contains",
        details={
            "mutation_issued": False,
            "entity_dimension": entity_dim,
            "geometry_space_dimension": space_dimension,
            "component": context.get("component"),
            "geometry": context.get("geometry"),
            "aggregate": aggregate,
            "selection_kind": selection.get("kind") if isinstance(selection, Mapping) else None,
            "metadata_source": "GeomSequence.getSDim() read by _coordinate_context",
        },
    )

# ---------------------------------------------------------------------------
# the solution axis (time steps)
# ---------------------------------------------------------------------------


def _require_solution(model: Any, solution_tag: str, errors: list[dict[str, Any]]) -> None:
    """Resolve ``spec.solution`` before anything is written (identity only)."""
    solutions = _record(model, "sol", errors=errors)
    try:
        tags = tag_list(solutions) if solutions is not None else []
    except ExecutionContractError as exc:
        if _worker_failure_unknown(exc):
            raise
        tags = []
    if solution_tag not in tags:
        raise node_not_found(
            f"solution {solution_tag!r} does not exist (available: {sorted(tags)}); the ephemeral Interp "
            f"feature is not created for an unknown solution",
        )


def _study_steps(model: Any, study_tag: str, errors: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str | None]:
    """Read the associated study's steps (tag, type, declared times and unit)."""
    studies = _record(model, "study", errors=errors)
    try:
        study_tags = tag_list(studies) if studies is not None else []
    except ExecutionContractError as exc:
        if _worker_failure_unknown(exc):
            raise
        study_tags = []
    if study_tag not in study_tags:
        return [], "the associated study does not exist in this model"
    study_node = _call(model, "study", study_tag)
    features = _record(study_node, "feature", errors=errors)
    if features is None:
        return [], "the study does not expose feature()"
    steps: list[dict[str, Any]] = []
    for step_tag in tag_list(features):
        step = _call(features, "get", step_tag)
        step_type = _record(step, "getType", errors=errors)
        # The declared output times are optional for this adapter (the stored
        # values are preferred) and a ``tlist`` written as a range expression is
        # legitimately not a double array, so its refusal is reported with the
        # step instead of being mixed into the caller's hard failures.
        declared_probe: list[dict[str, Any]] = []
        declared_available = _optional_property_or_record(step, "tlist", declared_probe, tag=step_tag)
        errors.extend(entry for entry in declared_probe if entry not in errors)
        declared = (_record(step, "getDoubleArray", "tlist", errors=declared_probe)
                    if declared_available else None)
        steps.append({
            "tag": step_tag,
            "type": str(step_type) if isinstance(step_type, str) else None,
            "declared_output_times": list(declared) if isinstance(declared, Sequence)
            and not isinstance(declared, (str, bytes)) else None,
            "declared_output_times_error": declared_probe[0] if declared_probe else None,
            "declared_time_unit": _string_or_none(step, "tunit", errors),
        })
    return steps, None


def _resolve_solution_axis(model: Any, feature: Any, request: Mapping[str, Any], solution_count: int,
                           errors: list[dict[str, Any]]) -> dict[str, Any]:
    """Resolve the per-stored-solution time axis without inventing values.

    Sources, in the order the adapter trusts them:

    1. the associated study step's type (``SolverSequence.study()`` ->
       ``Study.feature().getType()``) decides whether the dataset is
       time-dependent at all;
    2. the stored values themselves - the Interp feature's documented ``t``
       ("the times to use, available when the underlying solution is
       transient") or ``SolverSequence.getPVals()``;
    3. as a clearly labelled fallback the transient step's declared output
       ``tlist`` (COMSOL stores the output times by interpolation from the
       solver's time steps unless configured otherwise).

    An axis that cannot be read is reported as unavailable; the ``t`` column is
    then omitted rather than filled with a guess.
    """
    axis: dict[str, Any] = {
        "time_dependent": None,
        "status": "unavailable",
        "source": None,
        "values": None,
        "unit": None,
        "stored_solutions": solution_count,
        "solution": request.get("solution"),
        "study": None,
        "study_steps": [],
        "feature_times": None,
        "solver_values": None,
        "conflicts": [],
        "reason": None,
    }
    solution_tag = request.get("solution")
    if solution_tag is None:
        axis["reason"] = ("spec.solution was not provided and the dataset publishes no 'solution' property; "
                         "the stored solution axis cannot be attributed")
        return axis

    solutions = _record(model, "sol", errors=errors)
    try:
        solution_tags = tag_list(solutions) if solutions is not None else []
    except ExecutionContractError as exc:
        if _worker_failure_unknown(exc):
            raise
        solution_tags = []
    if solution_tag not in solution_tags:
        raise node_not_found(
            f"solution {solution_tag!r} does not exist (available: {sorted(solution_tags)})"
        )
    solution_node = _call(model, "sol", solution_tag)

    feature_times = _axis_values(
        _record(feature, "getDoubleArray", "t", errors=errors)
        if _optional_property_or_record(feature, "t", errors) else None,
        solution_count,
    )
    solver_values = _axis_values(_record(solution_node, "getPVals", errors=errors), solution_count)
    axis["feature_times"] = feature_times
    axis["solver_values"] = solver_values

    study_tag = _record(solution_node, "study", errors=errors)
    steps: list[dict[str, Any]] = []
    study_error: str | None = None
    if isinstance(study_tag, str) and study_tag:
        axis["study"] = study_tag
        steps, study_error = _study_steps(model, study_tag, errors)
        axis["study_steps"] = [{"tag": step["tag"], "type": step["type"]} for step in steps]
    else:
        study_error = "model.sol(<tag>).study() did not report an associated study"

    decided: bool | None = None
    if len(steps) == 1 and steps[0]["type"] is not None:
        decided = steps[0]["type"] in TIME_DEPENDENT_STUDY_STEPS
        if steps[0]["declared_time_unit"]:
            axis["unit"] = steps[0]["declared_time_unit"]
    elif len(steps) > 1:
        study_error = (f"the associated study {study_tag!r} has {len(steps)} steps; this adapter cannot "
                       f"attribute the dataset's solution to a single step")
    elif not steps:
        study_error = study_error or f"the associated study {study_tag!r} reports no steps"

    if decided is False:
        axis.update(time_dependent=False, status="not_time_dependent",
                    reason=None if steps else study_error)
        if feature_times is not None:
            axis["conflicts"].append(
                "the numerical feature published a 't' readback although the associated study step is not "
                "time-dependent; the readback was not used as a time axis"
            )
        return axis

    if decided is None and feature_times is not None:
        # The feature's own transient-only property answered directly.
        axis.update(time_dependent=True, status="verified", source="numerical_feature.t", values=feature_times)
        if steps and steps[0]["declared_time_unit"]:
            axis["unit"] = steps[0]["declared_time_unit"]
        return axis

    if decided is True:
        if feature_times is not None:
            axis.update(time_dependent=True, status="verified", source="numerical_feature.t", values=feature_times)
            return axis
        if solver_values is not None:
            axis.update(time_dependent=True, status="verified", source="solver_sequence.getPVals",
                        values=solver_values)
            return axis
        declared = steps[0]["declared_output_times"] if steps else None
        declared_values = _axis_values(declared, solution_count)
        if declared_values is not None:
            axis.update(time_dependent=True, status="declared", source="study_step.tlist",
                        values=declared_values,
                        reason="the stored time values could not be read; the transient step's declared "
                               "output times are used as the axis (COMSOL stores the output times by "
                               "interpolation from the solver's time steps by default)")
            return axis
        axis.update(time_dependent=True, status="unavailable",
                    reason="the dataset is time-dependent but neither the feature's 't' readback, "
                           "getPVals() nor the step's tlist yielded one value per stored solution")
        return axis

    axis["reason"] = (study_error or "the stored solution axis could not be attributed") + \
        "; no time column is published rather than a guessed one"
    return axis


# ---------------------------------------------------------------------------
# the operation
# ---------------------------------------------------------------------------


def _remove_ephemeral(container: Any, tag: str, cleanup: dict[str, Any], errors: list[dict[str, Any]]) -> None:
    """Remove the ephemeral node and verify the removal (never leave it behind silently)."""
    attempt = _active_unknown_dispatch_attempt()
    if attempt is not None and attempt.first_unknown is not None:
        # Record the dispatch the fence prevented, exactly as ``_call`` records
        # it for any later SDK call, so the attempt still shows which cleanup
        # was withheld instead of leaving no trace of it.
        attempt.block(container, "remove", (tag,))
        cleanup["cleanup_status"] = "SKIPPED_AFTER_FIRST_UNKNOWN"
        cleanup["cleanup_skip_reason"] = "a structured UNKNOWN prevents further SDK dispatch"
        cleanup["cleanup_failed"] = True
        cleanup["error"] = {
            "code": "EXECUTION_STATE_UNKNOWN",
            "message": "ephemeral cleanup was not attempted after structured UNKNOWN",
        }
        return
    try:
        _call(container, "remove", tag)
    except Exception as exc:  # noqa: BLE001 - the cleanup result is the evidence
        cleanup["cleanup_failed"] = True
        cleanup["error"] = {
            "code": error_code_of(exc),
            "message": f"the ephemeral numerical node {tag!r} could not be removed ({type(exc).__name__})",
        }
        errors.append({"method": "remove", "code": cleanup["error"]["code"],
                       "message": cleanup["error"]["message"], "allowlist_entry_required": None})
        return
    try:
        remaining = tag_list(container)
    except Exception as exc:  # noqa: BLE001
        cleanup["removed"] = True
        cleanup["cleanup_failed"] = True
        cleanup["error"] = {
            "code": error_code_of(exc),
            "message": f"{tag!r} was removed but the numerical feature list could not be re-read",
        }
        return
    cleanup["removed"] = True
    cleanup["verified_removed"] = tag not in remaining
    if not cleanup["verified_removed"]:
        cleanup["cleanup_failed"] = True
        cleanup["error"] = {
            "code": "EXECUTION_STATE_UNKNOWN",
            "message": f"{tag!r} was removed but the numerical feature list still lists it",
        }


def _sample_with_feature(feature: Any, request: Mapping[str, Any], dataset_node: Any,
                         context: Mapping[str, Any], model: Any,
                         read_errors: list[dict[str, Any]]) -> dict[str, Any]:
    """Configure the ephemeral Interp feature, read it and build the sample table."""
    expressions = list(request["expressions"])
    points = _path_points(request)
    dimension = len(request["start"])
    dataset_tag = request["dataset"]

    _call(feature, "set", "data", dataset_tag)
    data_readback = _record(feature, "getString", "data", errors=read_errors)
    if isinstance(data_readback, str) and data_readback and data_readback != dataset_tag:
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            f"the ephemeral Interp feature reads back data={data_readback!r} instead of the requested "
            f"dataset {dataset_tag!r}",
        )
    feature_type = _record(feature, "getType", errors=read_errors)
    if isinstance(feature_type, str) and feature_type and feature_type != NUMERICAL_FEATURE_TYPE:
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            f"the created numerical feature reports type {feature_type!r} instead of {NUMERICAL_FEATURE_TYPE!r}",
        )
    for index, expression in enumerate(expressions):
        _call(feature, "setIndex", "expr", expression, index)
    expression_units = request.get("expression_units")
    if expression_units:
        for index, unit in enumerate(expression_units):
            _call(feature, "setIndex", "unit", unit, index)

    # coord: rows = space dimension, columns = evaluation points (Interp page).
    coordinate_rows = [[point[axis] for point in points] for axis in range(dimension)]
    coord_payload = {
        "kind": DOUBLE_MATRIX_KIND,
        "shape": [dimension, len(points)],
        "data": coordinate_rows,
        "java_signature": DOUBLE_MATRIX_SIGNATURE,
    }
    # COMSOL 6.4's verified Interp route is PropFeature.set("coord", double[][]).
    # Do one native mutation only: a failed setter must not be followed by a
    # second, unverified setter with a different API shape.
    _call(feature, "set", "coord", coord_payload)

    # ``run`` is the dispatch boundary for the requested sample.  If the
    # engine rejects it, getData() would either report stale data or trigger an
    # implicit recomputation, so propagate the failure and do not read it.
    _call(feature, "run")

    data_readback_error = None
    raw = _call_recorded(feature, "getData", errors=read_errors)
    try:
        series, solution_count = _normalise_samples(raw, expressions, len(points))
    except ExecutionContractError as exc:
        # getData completed; the failure is local validation of its payload,
        # not an unresolved Worker request.
        exc._result_read_completed = True
        data_readback_error = exc
        raise
    finally:
        if data_readback_error is not None:
            # make the readback state of the feature part of the failure record
            read_errors.append({"method": "getData", "code": data_readback_error.code,
                                "message": str(data_readback_error), "allowlist_entry_required": None})

    complex_readback = _record(feature, "isComplex", errors=read_errors)
    unit_readback = _record(feature, "getStringArray", "unit", errors=read_errors)
    expr_readback = _record(feature, "getStringArray", "expr", errors=read_errors)
    property_names = _record(feature, "properties", errors=read_errors)
    # C07a: read the coordinates back from the engine instead of only echoing the
    # requested points.  ``getCoordinates()`` is the documented readback; when the
    # Worker does not publish it the refusal is recorded (never guessed) and the
    # requested points stay the published coordinates, with the reason attached.
    coordinates_readback = _record(feature, "getCoordinates", errors=read_errors)
    coordinate_readback = _normalise_coordinate_readback(
        coordinates_readback, points, dimension, read_errors
    )

    axis = _resolve_solution_axis(model, feature, request, solution_count, read_errors)
    times: list[float] | None = axis["values"]
    time_dependent = axis["time_dependent"]

    declared_units = list(unit_readback) if isinstance(unit_readback, Sequence) \
        and not isinstance(unit_readback, (str, bytes)) else []
    expression_unit_map: dict[str, Any] = {}
    for index, expression in enumerate(expressions):
        value = declared_units[index] if index < len(declared_units) else None
        expression_unit_map[expression] = str(value) if isinstance(value, str) and value else None

    length_unit = context.get("length_unit")
    units: dict[str, Any] = {column: length_unit for column in COORDINATE_COLUMNS[:dimension]}
    units.update(expression_unit_map)
    units[SOLUTION_INDEX_COLUMN] = "one-based index"

    samples: list[dict[str, Any]] = []
    for solnum_index in range(solution_count):
        time_value = times[solnum_index] if times is not None else None
        for point_index, point in enumerate(points):
            row: dict[str, Any] = {}
            for axis_index, column in enumerate(COORDINATE_COLUMNS[:dimension]):
                row[column] = point[axis_index]
            row[SOLUTION_INDEX_COLUMN] = solnum_index + 1
            if time_value is not None:
                row[TIME_COLUMN] = time_value
            for expression_index, expression in enumerate(expressions):
                row[expression] = series[expression_index][solnum_index][point_index]
            samples.append(row)

    if times is not None:
        units[TIME_COLUMN] = axis["unit"]

    # The column contract: role, unit and (for expression columns) the
    # expression each key carries.  A reader resolves a column through this map
    # instead of folding case, because the requested expression ``T`` and the
    # time column ``time`` differ only in case for a case-insensitive scan.
    columns: list[dict[str, Any]] = []
    for column in COORDINATE_COLUMNS[:dimension]:
        columns.append({"name": column, "role": "coordinate", "unit": length_unit})
    columns.append({"name": SOLUTION_INDEX_COLUMN, "role": "solution_index", "unit": "one-based index"})
    if times is not None:
        columns.append({"name": TIME_COLUMN, "role": "time", "unit": axis["unit"]})
    for expression in expressions:
        columns.append({"name": expression, "role": "expression", "unit": expression_unit_map.get(expression)})
    roles: dict[str, Any] = {
        "coordinates": list(COORDINATE_COLUMNS[:dimension]),
        "solution_index": SOLUTION_INDEX_COLUMN,
        "time": TIME_COLUMN if times is not None else None,
        "expressions": {expression: expression for expression in expressions},
        "lookup": "row keys are exact: resolve a column through this map or through 'columns'",
    }
    case_only_pairs = sorted(
        (left, right) for left in roles["coordinates"] + [SOLUTION_INDEX_COLUMN, TIME_COLUMN]
        for right in expressions if left.lower() == right.lower()
    )
    if case_only_pairs:
        # Refused by _check_row_key_collisions; kept as an explicit invariant so
        # a future edit cannot publish a table whose meaning depends on key order.
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            f"the published row keys would be ambiguous under a case-insensitive lookup: {case_only_pairs}",
        )

    notes = [
        "coordinates are the requested path points, expressed in the model length unit "
        "(GeomSequence.lengthUnit()); this adapter never converts units",
        "the sample table index 'solnum' is the one-based stored-solution index of the dataset, matching "
        "COMSOL's one-based solution numbering",
    ]
    if times is not None:
        notes.append(
            f"rows are ordered by stored solution first and path point second; the time axis comes from "
            f"{axis['source']} ({axis['status']})"
        )
    else:
        notes.append(
            "no time column is published for this dataset: "
            + str(axis.get("reason") or "the dataset is not time-dependent")
        )

    return {
        "samples": samples,
        "sample_count": len(samples),
        "points": {
            "kind": request["kind"],
            "start": list(request["start"]),
            "end": list(request["end"]),
            "count": len(points),
            "dimension": dimension,
            "coordinate_unit": length_unit,
            "space_dimension": context.get("space_dimension"),
        },
        "expressions": expressions,
        "expression_units": expression_unit_map,
        "columns": columns,
        "roles": roles,
        "dataset": dataset_tag,
        "solution": request.get("solution"),
        "binding": {
            "dataset": dataset_tag,
            "solution": request.get("solution"),
            "component": context.get("component"),
            "geometry": context.get("geometry"),
            "length_unit": length_unit,
            "space_dimension": context.get("space_dimension"),
            "content_context": context.get("source"),
            "stored_solutions": solution_count,
            "time_axis": {
                "time_dependent": axis["time_dependent"],
                "status": axis["status"],
                "source": axis["source"],
                "unit": axis["unit"],
                "values": list(times) if times is not None else None,
            },
            "revision_required": False,
        },
        "unit_readback": {
            "expression_units": expression_unit_map,
            "coordinate_unit": length_unit,
            "time_unit": axis["unit"],
            "source": "model.result().numerical(<tag>).getStringArray(\"unit\") and GeomSequence.lengthUnit()",
        },
        "coordinate_readback": coordinate_readback,
        "units": units,
        "complex": bool(complex_readback) if isinstance(complex_readback, bool) else None,
        "complex_mode": "real",
        "time_values": list(times) if times is not None else None,
        "time_steps": len(times) if times is not None else None,
        "solution_axis": axis,
        "ephemeral_feature": {
            "tag": None,  # filled in by the caller
            "type_id": NUMERICAL_FEATURE_TYPE,
            "property_readback": {
                "data": data_readback,
                "expr": list(expr_readback) if isinstance(expr_readback, Sequence)
                and not isinstance(expr_readback, (str, bytes)) else None,
                "unit": declared_units or None,
                "observed_properties": list(property_names) if isinstance(property_names, Sequence)
                and not isinstance(property_names, (str, bytes)) else None,
            },
        },
        "coordinate_source": "the requested path_definition points (coord property); a getCoordinates() "
                             "readback needs the worker allow-list entry recorded in ALLOWLIST_ADDITIONS",
        "unverified_paths": [dict(item) for item in UNVERIFIED_PATHS],
        "notes": notes,
    }


def _readback_verification_status(readback_state: Any) -> str:
    """Map the coordinate readback to the published verification vocabulary.

    ``PASSED``/``FAILED``/``NOT_RUN`` are the same tokens the transaction and
    mesh validators use, so one consumer rule reads every operation's
    verification axis.  A readback that could not be attempted (the Worker does
    not publish ``getCoordinates()``) is ``NOT_RUN``: no claim is made either
    way, and it is never silently reported as a pass.
    """
    if not isinstance(readback_state, Mapping):
        return "NOT_RUN"
    status = readback_state.get("status")
    if status == "VERIFIED":
        return "PASSED"
    if status == "MISMATCH":
        return "FAILED"
    return "NOT_RUN"


def _status(payload: dict[str, Any] | None, cleanup: Mapping[str, Any],
            engine_error: Mapping[str, Any] | None, created: bool, solution_count: int | None,
            time_steps: int | None, readback_state: Mapping[str, Any] | None = None) -> dict[str, Any]:
    applied: list[str] = []
    failed: list[dict[str, Any]] = []
    not_executed: list[str] = []
    if created:
        applied.append("result.numerical.create(Interp)")
    else:
        not_executed.append("result.numerical.create(Interp)")
    if engine_error is not None:
        failed.append(dict(engine_error))
    unknown = bool(cleanup.get("cleanup_failed"))
    readback_status = (readback_state or {}).get("status")
    readback_match: bool | None = None
    if readback_status == "VERIFIED":
        readback_match = True
        applied.append("result.numerical.getCoordinates(verified)")
    elif readback_status == "MISMATCH":
        # The engine's own coordinates disagree with the requested path points:
        # the samples would belong to a different geometry path, so the
        # readback verification is recorded as failed rather than ignored.
        readback_match = False
        failed.append({
            "code": "VERIFICATION_FAILED",
            "message": str((readback_state or {}).get("reason")
                           or "the coordinate readback did not confirm the requested path points"),
        })
    if payload is not None:
        applied.extend(["result.numerical.set(coord)", "result.numerical.getData",
                        "result.numerical.remove"])
    elif created:
        not_executed.append("result.numerical.getData")
    if cleanup.get("verified_removed"):
        applied.append("result.numerical.remove(verified)")
    elif cleanup.get("created"):
        failed.append({"code": cleanup.get("error", {}).get("code") if isinstance(cleanup.get("error"), Mapping)
                       else "EXECUTION_STATE_UNKNOWN",
                       "message": "the ephemeral numerical node was not verifiably removed"})
        unknown = True

    if unknown:
        status = "EXECUTION_STATE_UNKNOWN"
    elif failed:
        status = "PARTIAL_FAILURE" if payload is not None else "FAILED"
    elif payload is None:
        status = "FAILED"
        unknown = True
    else:
        status = "APPLIED"
    return {
        "ok": status == "APPLIED",
        "status": status,
        "partial_change": bool(created) or unknown or readback_match is False,
        "execution_state_unknown": unknown,
        "applied": applied,
        "failed": failed,
        "not_executed": not_executed,
        "readback_match": readback_match,
        "readback": {
            "readable": payload is not None,
            "sample_count": payload.get("sample_count") if payload else 0,
            "stored_solutions": solution_count,
            "time_steps": time_steps,
        },
        "engine_error": dict(engine_error) if engine_error is not None else None,
    }


def sample_path(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Sample a line through a solved dataset; see the module docstring.

    Returns the operation's ``data`` dictionary (the control plane owns the
    ``{"success": ...}`` envelope).  Input and identity problems raise
    ``ExecutionContractError`` before the first engine call; a failure *after*
    the ephemeral node was created returns data carrying
    ``status.execution_state_unknown`` / ``cleanup.cleanup_failed`` instead of
    pretending nothing happened.
    """
    request = _validate_arguments(arguments)
    read_errors: list[dict[str, Any]] = []
    model = bound_model(worker, model_tag)
    results = _call(model, "result")
    dataset_node = _require_dataset(results, request["dataset"])

    dataset_binding = _resolve_dataset_binding(
        model,
        str(request["dataset"]),
        requested_solution=request.get("solution") if isinstance(request.get("solution"), str) else None,
    )
    dataset_solution = (
        dataset_binding.get("solution")
        if isinstance(dataset_binding, Mapping) and dataset_binding.get("solution")
        else _string_or_none(dataset_node, "solution", read_errors)
    )
    if request["solution"] and dataset_solution and request["solution"] != dataset_solution:
        raise PreWriteRefusal(
            "INVALID_REQUEST",
            f"spec.solution {request['solution']!r} does not match dataset {request['dataset']!r}'s "
            f"solution {dataset_solution!r}",
            details={"dataset_binding": dataset_binding},
        )
    if request["solution"] is None and dataset_solution:
        request["solution"] = dataset_solution
    solution_tag = request.get("solution")
    if solution_tag is None:
        if read_errors:
            raise PreWriteRefusal(
                "DATASET_REFERENCE_UNREADABLE",
                f"the dataset {request['dataset']!r} solution property could not be read",
                details={"dataset_binding": dataset_binding, "read_errors": read_errors},
            )
        raise PreWriteRefusal(
            "INVALID_REQUEST",
            f"the dataset {request['dataset']!r} does not publish a 'solution' property and spec.solution "
            f"was not provided; the stored solution axis cannot be resolved",
            details={"dataset_binding": dataset_binding, "read_errors": read_errors},
        )
    context = _coordinate_context(model, dataset_node, read_errors, dataset_binding=dataset_binding)
    _check_point_dimension(request, context)
    _require_solution(model, solution_tag, read_errors)

    numerical_list = _call(results, "numerical")
    ephemeral_tag = _unique_tag(tag_list(numerical_list))
    cleanup: dict[str, Any] = {
        "tag": ephemeral_tag,
        "type_id": NUMERICAL_FEATURE_TYPE,
        "created": False,
        "removed": False,
        "verified_removed": False,
        "cleanup_failed": False,
        "error": None,
    }
    payload: dict[str, Any] | None = None
    engine_error: dict[str, Any] | None = None
    unresolved_worker = False
    solution_count: int | None = None
    time_steps: int | None = None

    try:
        _call(numerical_list, "create", ephemeral_tag, NUMERICAL_FEATURE_TYPE)
        cleanup["created"] = True
        feature = _call(numerical_list, "get", ephemeral_tag)
        payload = _sample_with_feature(feature, request, dataset_node, context, model, read_errors)
        payload["ephemeral_feature"]["tag"] = ephemeral_tag
        solution_count = int(payload.get("solution_axis", {}).get("stored_solutions") or 0) or None
        time_steps = payload.get("time_steps")
    except Exception as exc:
        if _worker_failure_unknown(exc) and not getattr(exc, "_result_read_completed", False):
            unresolved_worker = True
            raise
        if not isinstance(exc, ExecutionContractError):
            raise
        engine_error = {"code": exc.code, "message": str(exc), "safe_retry": exc.safe_retry}
        if not cleanup["created"]:
            # The create call failed: reconcile whether a node appeared anyway.
            try:
                if ephemeral_tag in tag_list(numerical_list):
                    cleanup["created"] = True
                    cleanup["reconciled"] = True
            except ExecutionContractError:
                cleanup["reconciled"] = None
    finally:
        if cleanup["created"] and not unresolved_worker:
            _remove_ephemeral(numerical_list, ephemeral_tag, cleanup, read_errors)

    readback_state = (payload or {}).get("coordinate_readback")
    status = _status(payload, cleanup, engine_error, cleanup["created"], solution_count, time_steps,
                     readback_state if isinstance(readback_state, Mapping) else None)
    data: dict[str, Any] = {
        "cleanup": cleanup,
        "status": status,
        # The verification axis is separate from the execution axis: the samples
        # may have been read correctly while the coordinate readback did not
        # confirm them (or could not be attempted at all).
        "verification_status": _readback_verification_status(readback_state),
        "verification": {
            "axis": "coordinate_readback",
            "status": _readback_verification_status(readback_state),
            "detail": readback_state if isinstance(readback_state, Mapping) else None,
        },
        "engine_error": engine_error,
        "read_errors": read_errors,
        "allowlist_entry_required": sorted({
            str(item["allowlist_entry_required"]) for item in read_errors
            if item.get("allowlist_entry_required")
        }),
        "allowlist_additions": list(ALLOWLIST_ADDITIONS),
        "allowlist_available_unused": list(ALLOWLIST_AVAILABLE_UNUSED),
        "unverified_paths": [dict(item) for item in UNVERIFIED_PATHS],
        "solution": solution_tag,
        "dataset": request["dataset"],
    }
    if payload is not None:
        merged = dict(payload)
        merged.pop("unverified_paths", None)
        data = {**merged, **data, "notes": payload.get("notes") or []}
    else:
        data.update({
            "samples": [],
            "sample_count": 0,
            "expressions": request["expressions"],
            "points": {
                "kind": request["kind"],
                "start": list(request["start"]),
                "end": list(request["end"]),
                "count": int(request["samples"]),
                "dimension": len(request["start"]),
                "coordinate_unit": context.get("length_unit"),
                "space_dimension": context.get("space_dimension"),
            },
            "time_values": None,
            "solution_axis": None,
            "notes": [
                "no sample table was produced; see status.engine_error and cleanup for what happened and "
                "whether an ephemeral node was left behind",
            ],
        })
    return data


# ---------------------------------------------------------------------------
# W17 Dataset operations
# ---------------------------------------------------------------------------

def _dataset_tag(path: Any) -> str:
    """Extract a dataset tag from a path argument (NodePath dict, string, or tag)."""
    if isinstance(path, str):
        if not path:
            raise ExecutionContractError("INVALID_NODE_PATH", "dataset path cannot be empty")
        return path
    if isinstance(path, Mapping):
        if "tag" in path and isinstance(path["tag"], str):
            return path["tag"]
        if "segments" in path and isinstance(path["segments"], Sequence) and path["segments"]:
            for seg in reversed(path["segments"]):
                if isinstance(seg, Mapping) and "tag" in seg:
                    coll = seg.get("collection")
                    if coll is not None and coll != "dataset":
                        continue
                    return str(seg["tag"])
    raise ExecutionContractError("INVALID_NODE_PATH", f"cannot resolve dataset tag from {path!r}")


def _dataset_container(model: Any) -> Any:
    results_node = _call(model, "result")
    return _call(results_node, "dataset")


def _dataset_node_type(node: Any, *, tag: str | None = None) -> str:
    """Read a dataset type before deciding which reference edges it owns.

    Dataset graph validation is a pre-write proof.  A failed type read leaves
    the edge schema unknown, so silently treating the node as a leaf would let
    an unreadable ``data``/``data2`` reference bypass cycle and existence
    checks.
    """
    try:
        value = _call(node, "getType")
    except Exception as exc:
        if _worker_failure_unknown(exc):
            raise
        raise PreWriteRefusal(
            "DATASET_TYPE_UNREADABLE",
            f"dataset {tag or '<unknown>'!r} type could not be read before reference validation",
            details={"tag": tag, "cause_code": error_code_of(exc), "cause_message": str(exc)[:500]},
        ) from exc
    if not isinstance(value, str) or not value.strip():
        raise PreWriteRefusal(
            "DATASET_TYPE_UNREADABLE",
            f"dataset {tag or '<unknown>'!r} returned no usable type before reference validation",
            details={"tag": tag, "value_type": type(value).__name__},
        )
    return value.strip()


def _dataset_property_inventory(node: Any) -> set[str] | None:
    """Return the native property names, or ``None`` when that inventory failed.

    An inventory that names no property is evidence that the property is
    absent. An unavailable inventory requires a separate existence check.
    """
    try:
        raw = _call(node, "properties")
    except Exception as exc:
        if _worker_failure_unknown(exc):
            raise
        return None
    if (not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, Mapping))
            or not all(isinstance(item, str) and item for item in raw)):
        return None
    return set(raw)


def _dataset_reference_value(node: Any, property_name: str, *, required: bool = False,
                             required_edge: bool = False,
                             node_type: str | None = None,
                             property_inventory: set[str] | None = None,
                             tag: str | None = None) -> str | None:
    """Read one dataset reference with an explicit absent-vs-unreadable boundary.

    ``properties()`` or ``hasProperty()`` saying a name is absent is a clean
    optional-property result. Failed existence checks refuse validation rather
    than dispatching a blind getter.
    """
    try:
        available = (property_name in property_inventory if property_inventory is not None
                     else optional_property_available(node, property_name))
    except Exception as exc:
        if _worker_failure_unknown(exc):
            raise
        raise PreWriteRefusal(
            "DATASET_REFERENCE_UNREADABLE",
            f"dataset reference {property_name!r} on {tag or '<unknown>'!r} "
            "could not be checked for existence",
            details={"tag": tag, "type_id": node_type, "property": property_name,
                     "cause_code": error_code_of(exc), "cause_message": str(exc)[:500]},
        ) from exc
    if not available:
        if required_edge:
            raise PreWriteRefusal(
                "DATASET_REFERENCE_MISSING",
                f"required dataset edge {property_name!r} is absent from {tag or '<unknown>'!r} native properties",
                details={"tag": tag, "type_id": node_type, "property": property_name},
            )
        return None
    try:
        value = _call(node, "getString", property_name)
    except Exception as exc:
        if _worker_failure_unknown(exc):
            raise
        if required or required_edge:
            raise PreWriteRefusal(
                "DATASET_REFERENCE_UNREADABLE",
                f"required dataset reference {property_name!r} on {tag or '<unknown>'!r} "
                "could not be read",
                details={
                    "tag": tag,
                    "type_id": node_type,
                    "property": property_name,
                    "cause_code": error_code_of(exc),
                    "cause_message": str(exc)[:500],
                },
            ) from exc
        return None
    if value is None or (isinstance(value, str) and not value.strip()):
        if required or required_edge:
            raise PreWriteRefusal(
                "DATASET_REFERENCE_MISSING",
                f"required dataset reference {property_name!r} on {tag or '<unknown>'!r} is empty",
                details={"tag": tag, "type_id": node_type, "property": property_name},
            )
        return None
    if not isinstance(value, str):
        if required or required_edge:
            raise PreWriteRefusal(
                "DATASET_REFERENCE_UNREADABLE",
                f"dataset reference {property_name!r} on {tag or '<unknown>'!r} is not a string",
                details={"tag": tag, "type_id": node_type, "property": property_name,
                         "value_type": type(value).__name__},
            )
        return None
    return value.strip()


def _dataset_edge_properties(type_id: str | None, *, property_inventory: set[str] | None = None,
                              tag: str | None = None) -> tuple[str, ...]:
    """Return only the dataset-reference properties for a native dataset type."""
    if type_id == "Join":
        return ("data", "data2")
    if type_id in SUPPORTED_DATASET_TYPES - {"Solution"}:
        return ("data",)
    # Solution.data is a solver-sequence alias, not a dataset graph edge.
    if type_id == "Solution":
        return ()
    # A plugin/unknown native dataset cannot be treated as a leaf merely
    # because this adapter lacks its schema.  Refuse the graph proof until a
    # release-specific type/property contract is supplied.
    raise PreWriteRefusal(
        "DATASET_GRAPH_UNVERIFIED",
        f"dataset {tag or '<unknown>'!r} has unsupported type {type_id!r}; "
        "its data/data2 edge semantics are not verified",
        details={"tag": tag, "type_id": type_id,
                 "property_inventory": sorted(property_inventory or set())},
    )


def _validate_dataset_graph(model: Any, *, candidate_tag: str,
                            candidate_properties: Mapping[str, Any],
                            existing_node: Any | None = None,
                            candidate_type: str | None = None) -> None:
    """Validate dataset references before the first create/set mutation.

    ``data`` and Join's ``data2`` are directed upstream edges.  A candidate
    update is evaluated together with the engine's current dataset tags, so a
    missing reference or a cycle is rejected before COMSOL sees a setter.
    """
    container = _dataset_container(model)
    tags = tag_list(container)
    tag_set = set(tags)
    edges: dict[str, list[str]] = {}
    property_inventories: dict[str, set[str] | None] = {}
    node_types: dict[str, str] = {}
    for tag in tags:
        node = _call(container, "get", tag)
        node_type = _dataset_node_type(node, tag=tag)
        node_types[tag] = node_type
        property_inventory = _dataset_property_inventory(node)
        property_inventories[tag] = property_inventory
        refs: list[str] = []
        for prop in _dataset_edge_properties(node_type, property_inventory=property_inventory, tag=tag):
            value = _dataset_reference_value(
                node,
                prop,
                required=True,
                required_edge=True,
                node_type=node_type,
                property_inventory=property_inventory,
                tag=tag,
            )
            if value is not None:
                refs.append(value)
        edges[tag] = refs
    if candidate_type is None and existing_node is not None:
        candidate_type = node_types.get(candidate_tag) or _dataset_node_type(existing_node, tag=candidate_tag)
    candidate_edge_properties = _dataset_edge_properties(candidate_type, tag=candidate_tag)
    candidate_refs: list[str] = []
    for prop in candidate_edge_properties:
        if prop in candidate_properties:
            raw = candidate_properties.get(prop)
            if isinstance(raw, str) and raw.strip():
                candidate_refs.append(raw.strip())
            continue
        if existing_node is not None:
            value = _dataset_reference_value(
                existing_node,
                prop,
                required=True,
                required_edge=True,
                node_type=candidate_type,
                property_inventory=property_inventories.get(candidate_tag),
                tag=candidate_tag,
            )
            if value is not None:
                candidate_refs.append(value)
    for ref in candidate_refs:
        # All derived dataset types must reference an actual dataset tag (or
        # the candidate itself, which is rejected by the cycle walk below).
        if ref not in tag_set and ref != candidate_tag:
            raise node_not_found(f"dataset reference {ref!r} does not exist; existing datasets: {tags}")
    edges[candidate_tag] = candidate_refs

    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(tag: str, chain: list[str]) -> None:
        if tag in visiting:
            start = chain.index(tag) if tag in chain else 0
            cycle = chain[start:] + [tag]
            raise PreWriteRefusal(
                "DATASET_CYCLE_DETECTED",
                f"dataset reference cycle detected: {' -> '.join(cycle)}",
                details={"cycle": cycle},
            )
        if tag in visited:
            return
        visiting.add(tag)
        for ref in edges.get(tag, []):
            if ref in edges:
                visit(ref, chain + [ref])
        visiting.remove(tag)
        visited.add(tag)

    for tag in edges:
        visit(tag, [tag])


def _validate_dataset_component_refs(model: Any, properties: Mapping[str, Any],
                                     *, existing_node: Any | None = None) -> None:
    """Reject a missing component/geometry binding before a dataset mutation."""
    component = properties.get("comp")
    geometry = properties.get("geom")
    existing_inventory = _dataset_property_inventory(existing_node) if existing_node is not None else None
    existing_type = _dataset_node_type(existing_node) if existing_node is not None else None
    if component is None and existing_node is not None:
        component = _dataset_reference_value(
            existing_node, "comp", required=True, node_type=existing_type,
            property_inventory=existing_inventory,
        )
    if geometry is None and existing_node is not None:
        geometry = _dataset_reference_value(
            existing_node, "geom", required=True, node_type=existing_type,
            property_inventory=existing_inventory,
        )
    if component is None:
        return
    if not isinstance(component, str) or not component.strip():
        raise PreWriteRefusal("INVALID_REQUEST", "dataset comp must be a non-empty component tag")
    component_tag = component.strip()
    # Read the native component tag list before resolving the requested node.
    # Calling model.component(missing_tag) first makes a pure validation error
    # look like an unknown engine state in the managed worker.
    component_container = _call(model, "component")
    component_tags = tag_list(component_container)
    if component_tag not in component_tags:
        raise node_not_found(
            f"component {component_tag!r} does not exist; existing components: {component_tags}",
            details={"component": component_tag, "existing_components": component_tags},
        )
    component_node = _call(model, "component", component_tag)
    if geometry is not None:
        if not isinstance(geometry, str) or not geometry.strip():
            raise PreWriteRefusal("INVALID_REQUEST", "dataset geom must be a non-empty geometry tag")
        geometry_tag = geometry.strip()
        geometry_container = _call(component_node, "geom")
        geometry_tags = tag_list(geometry_container)
        if geometry_tag not in geometry_tags:
            raise node_not_found(
                f"geometry {geometry_tag!r} does not exist in component {component_tag!r}; "
                f"existing geometries: {geometry_tags}",
                details={"component": component_tag, "geometry": geometry_tag,
                         "existing_geometries": geometry_tags},
            )
        _call(component_node, "geom", geometry_tag)


# The W17 catalogue declares dataset edit addresses as NodePath.  Keep the
# resolver local to this module so a path ending in geometry/physics/feature is
# never reduced to its last tag by accident.  Bare strings remain accepted by
# ``_dataset_tag`` for the older result-evaluation helpers, but CRUD calls use
# this typed resolver exclusively.
_DATASET_PROPERTY_NAMES = frozenset({
    "solution", "data", "comp", "geom", "pointx", "pointy", "pointz",
    "x", "y", "z", "coord", "coords", "coordinates", "point", "expr",
    "unit", "t", "tmin", "tmax", "numelem", "resolution", "method", "data2",
    "solutions", "solutions2", "genmethod", "genpnpoint", "genpnvec", "planetype",
    "quickplane", "quickx", "quicky", "quickz", "bounded", "pddir", "pdpoint",
    "bndsnap", "snapping", "linevar", "normal", "tangent", "spacevars",
    "selection", "genpoints", "genparaactive", "genparadist", "axis", "r", "phi", "plane",
    "gridx", "gridy", "gridz", "filename", "localzphys", "localzrel", "locdef", "pointvar",
    "regulargridx", "regulargridy", "regulargridz",
    "posx", "posy", "posz", "xmin", "xmax", "ymin", "ymax", "zmin", "zmax",
    "dataset", "join", "par1", "par2", "parameter", "filter", "frame",
})

# Dataset property names are not interchangeable across native dataset types.
# In COMSOL 6.4 a CutPlane inherits its component/geometry binding through the
# upstream ``data`` dataset; ``comp`` and ``geom`` are not CutPlane setters.
# Keep this narrow type guard beside the general property allow-list so a
# caller cannot partially create a plane and discover the invalid fields only
# after the native setters have already run.
_DATASET_TYPE_FORBIDDEN_PROPERTIES: dict[str, frozenset[str]] = {
    "CutPlane": frozenset({"comp", "geom"}),
}


def _validate_dataset_type_properties(type_id: str, properties: Mapping[str, Any]) -> None:
    forbidden = sorted(set(properties) & _DATASET_TYPE_FORBIDDEN_PROPERTIES.get(type_id, frozenset()))
    if forbidden:
        raise PreWriteRefusal(
            "INVALID_REQUEST",
            f"dataset type {type_id!r} does not expose native properties {forbidden}; "
            "bind the dataset through its upstream data reference",
            details={"type_id": type_id, "unsupported_properties": forbidden},
        )


def _dataset_path_target(worker: Any, model_tag: str, path: Any) -> tuple[dict[str, Any], str, Any, Any]:
    """Resolve exactly ``model.result().dataset(<tag>)`` through NodePath."""
    if not isinstance(path, Mapping):
        raise PreWriteRefusal("INVALID_NODE_PATH", "dataset CRUD requires a NodePath object")
    parsed = NodePath.from_wire(path, allow_empty=False)
    if not parsed.segments or parsed.segments[0].accessor != "result":
        raise PreWriteRefusal("INVALID_NODE_PATH", "dataset path must begin with the result accessor")
    if any(segment.accessor is not None for segment in parsed.segments[1:]):
        raise PreWriteRefusal("INVALID_NODE_PATH", "dataset path has an unsupported accessor after result")
    final = parsed.segments[-1]
    if final.collection != "dataset" or final.tag is None:
        raise PreWriteRefusal("INVALID_NODE_PATH", "dataset path must end with collection='dataset' and a tag")
    canonical = parsed.as_dict()
    _canonical_from_engine, node = resolve_path(worker, model_tag, canonical, label="path")
    model = bound_model(worker, model_tag)
    container = _dataset_container(model)
    tags = tag_list(container)
    tag = str(final.tag)
    if tag not in tags:
        raise node_not_found(f"dataset {tag!r} does not exist; existing datasets: {tags}")
    # Resolve through the owning collection as a second identity/readback
    # check.  It also keeps fake and remote engines on the same path.
    actual = _call(container, "get", tag)
    if node is None:
        node = actual
    return canonical, tag, container, actual


def _dataset_create_path(path: Any) -> tuple[dict[str, Any], str]:
    """Validate a typed path for a not-yet-created dataset."""
    if not isinstance(path, Mapping):
        raise PreWriteRefusal("INVALID_NODE_PATH", "dataset create path must be a NodePath object")
    parsed = NodePath.from_wire(path, allow_empty=False)
    if not parsed.segments or parsed.segments[0].accessor != "result":
        raise PreWriteRefusal("INVALID_NODE_PATH", "dataset path must begin with the result accessor")
    if any(segment.accessor is not None for segment in parsed.segments[1:]):
        raise PreWriteRefusal("INVALID_NODE_PATH", "dataset path has an unsupported accessor after result")
    final = parsed.segments[-1]
    if final.collection != "dataset" or final.tag is None:
        raise PreWriteRefusal("INVALID_NODE_PATH", "dataset create path must end in dataset:<tag>")
    return parsed.as_dict(), str(final.tag)


def _normalise_result_definition(definition: Any, *, allowed: frozenset[str] = _DATASET_PROPERTY_NAMES) -> list[tuple[str, Any]]:
    raw = require_mapping(definition, "definition")
    if "properties" in raw:
        if set(raw) != {"properties"}:
            raise ExecutionContractError("INVALID_REQUEST", "definition.properties cannot be mixed with direct fields")
        # Importing property_definition would permit a PropertySet row form;
        # preserve that contract here as well without sending raw TypedValue
        # wrappers to COMSOL.
        from ._g3_common import property_definition
        raw = property_definition(raw["properties"], "definition.properties")
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise PreWriteRefusal(
            "INVALID_REQUEST",
            f"definition has unsupported properties: {unknown}",
            details={"unsupported_properties": unknown},
        )
    return [(str(name), _probe_unwrap_property_value(value, f"definition.{name}")) for name, value in raw.items()]


def _result_readback(node: Any, properties: Sequence[tuple[str, Any]]) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    readable = True
    match = True
    for name, requested in properties:
        row = _probe_read_property(node, name, requested)
        rows.append({"property": name, **row})
        readable = readable and bool(row.get("readable"))
        match = match and bool(row.get("match"))
    return {"readable": readable, "match": match, "properties": rows, "type_id": _node_type(node, [])}


def _result_path(collection: str, tag: str) -> dict[str, Any]:
    return {"segments": [{"accessor": "result"}, {"collection": collection, "tag": tag}]}


def dataset_list(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """List all datasets in the model, along with their solutions, components and geometries."""
    model = bound_model(worker, model_tag)
    container = _dataset_container(model)
    tags = tag_list(container)
    fltr = arguments.get("filter")
    filter_dict = require_mapping(fltr, "filter") if fltr is not None else {}
    type_filter = filter_dict.get("type_id") or filter_dict.get("type")

    items: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for tag in tags:
        dset = _call(container, "get", tag)
        type_id = _node_type(dset, errors)
        sol = (_string_or_none(dset, "solution", errors, tag=tag)
               or _string_or_none(dset, "data", errors, tag=tag))
        comp = _string_or_none(dset, "comp", errors, tag=tag)
        geom = _string_or_none(dset, "geom", errors, tag=tag)

        if type_filter and type_id != type_filter:
            continue

        items.append({
            "tag": tag,
            "type_id": type_id,
            "solution": sol,
            "component": comp,
            "geometry": geom,
            "path": {"segments": [{"accessor": "result"}, {"collection": "dataset", "tag": tag}]},
        })

    return {
        "datasets": items,
        "count": len(items),
        "tags": [item["tag"] for item in items],
        "read_errors": errors,
    }


def dataset_create(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Create a dataset node (e.g. Solution, CutPoint3D, CutLine3D, CutPlane, Join)."""
    tag = require_string(arguments.get("tag"), "tag")
    type_id = require_string(arguments.get("type_id"), "type_id")
    if type_id not in SUPPORTED_DATASET_TYPES:
        raise ExecutionContractError("API_UNSUPPORTED", f"dataset type {type_id!r} is not supported")
    properties = _normalise_result_definition(arguments.get("definition", {}))

    model = bound_model(worker, model_tag)
    container = _dataset_container(model)
    tags = tag_list(container)

    if tag in tags:
        raise ExecutionContractError("TAG_CONFLICT", f"dataset {tag!r} already exists")

    candidate_definition = {name: value for name, value in properties}
    _validate_dataset_type_properties(type_id, candidate_definition)
    _validate_dataset_graph(model, candidate_tag=tag, candidate_properties=candidate_definition,
                            candidate_type=type_id)
    _validate_dataset_component_refs(model, candidate_definition)

    applied: list[Any] = []
    failed: list[Any] = []
    not_executed: list[Any] = []
    try:
        dset = _call(container, "create", tag, type_id)
    except Exception as exc:
        failed.append({"step": "create", "error": {"code": getattr(exc, "code", "ENGINE_CALL_FAILED"), "message": str(exc)}})
        not_executed.extend({"step": "property", "property": name} for name, _ in properties)
        return {
            "tag": tag, "type_id": type_id, "path": _result_path("dataset", tag), "created": False,
            **_probe_completion(applied=applied, failed=failed, not_executed=not_executed,
                                readback={"readable": False, "match": False}, execution_state_unknown=True),
        }
    applied.append({"step": "create", "method": "result.dataset.create", "requested": {"tag": tag, "type_id": type_id}})
    updated_tags = tag_list(container)
    if tag not in updated_tags or dset is None:
        failed.append({"step": "create", "error": {"code": "EXECUTION_STATE_UNKNOWN", "message": "post-create dataset tag/node readback did not confirm the node"}})
        not_executed.extend({"step": "property", "property": name} for name, _ in properties)
        return {
            "tag": tag, "type_id": type_id, "path": _result_path("dataset", tag), "created": True,
            **_probe_completion(applied=applied, failed=failed, not_executed=not_executed,
                                readback={"readable": False, "match": False, "tags": updated_tags}, execution_state_unknown=True),
        }
    prop_applied, prop_failed, prop_not_executed, prop_unknown = _probe_write_properties(dset, properties)
    applied.extend(prop_applied)
    failed.extend(prop_failed)
    not_executed.extend(prop_not_executed)
    readback = _result_readback(dset, properties)
    readback["tags"] = updated_tags
    type_readback = readback.get("type_id")
    if type_readback is not None and type_readback != type_id:
        failed.append({"step": "create", "error": {"code": "TYPE_CONFLICT", "message": f"created dataset type readback is {type_readback!r}, requested {type_id!r}"}})
    result = {
        "tag": tag, "type_id": type_id, "path": _result_path("dataset", tag), "created": True,
        "definition": {name: value for name, value in properties},
        **_probe_completion(applied=applied, failed=failed, not_executed=not_executed,
                            readback=readback, execution_state_unknown=prop_unknown),
    }
    return result


_DATASET_INSPECT_PROPERTY_LIMIT = 50


def _dataset_inspect_property(node: Any, name: str) -> dict[str, Any]:
    """Read one published dataset property without hiding getter failures."""
    errors: list[dict[str, Any]] = []
    first_success: str | None = None
    value: Any = None
    # COMSOL property types vary by dataset.  Try the documented scalar/string
    # accessors in order, but retain every failed getter when no accessor can
    # produce a value.  A successful getter returning null is still a readable
    # property and must not be reported as a silent omission.
    for method in ("getString", "getDouble", "getInt", "getBoolean", "getStringArray", "getDoubleArray"):
        probe = call_probe(node, method, name)
        if probe["ok"]:
            if first_success is None:
                first_success = method
            if probe["value"] is not None:
                return {"property": name, "readable": True, "method": method,
                        "value": probe["value"], "errors": errors}
            continue
        detail = probe.get("error") or {
            "code": "ENGINE_READ_FAILED", "message": f"{method} getter failed"
        }
        errors.append({"property": name, "method": method, **dict(detail)})
    if first_success is not None:
        return {"property": name, "readable": True, "method": first_success,
                "value": value, "errors": errors}
    return {"property": name, "readable": False, "method": None,
            "value": None, "errors": errors}


def _dataset_inspect_inventory(node: Any) -> tuple[list[str], bool, dict[str, Any] | None]:
    """Read a bounded native property inventory and retain its read error."""
    probe = call_probe(node, "properties")
    if not probe["ok"]:
        detail = probe.get("error") or {
            "code": "ENGINE_READ_FAILED", "message": "properties() read failed"
        }
        return [], False, {"method": "properties", **dict(detail)}
    raw = probe.get("value")
    if not isinstance(raw, (list, tuple)) or not all(isinstance(item, str) for item in raw):
        return [], False, {
            "method": "properties",
            "code": "PROPERTY_INVENTORY_MALFORMED",
            "message": "properties() did not return an array of strings",
        }
    return [str(item) for item in raw], True, None


def dataset_inspect(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Inspect a dataset with graph binding and explicit read completeness."""
    path = arguments.get("path")
    canonical, tag, _container, dset = _dataset_path_target(worker, model_tag, path)
    errors: list[dict[str, Any]] = []
    type_id = _node_type(dset, errors)

    # The graph resolver is the authority for a dataset's solution.  In
    # particular, a derived dataset's ``data`` property is an upstream dataset
    # reference, not the solution tag itself.
    model = bound_model(worker, model_tag)
    binding = _resolve_dataset_binding(model, str(tag))
    binding = dict(binding) if isinstance(binding, Mapping) else {
        "dataset": str(tag), "binding_complete": False,
        "read_errors": [{"code": "DATASET_BINDING_UNAVAILABLE",
                          "message": "dataset binding resolver returned no mapping"}],
        "error": {"code": "DATASET_BINDING_UNAVAILABLE",
                   "message": "dataset binding resolver returned no mapping"},
    }
    binding_errors = binding.get("read_errors")
    if isinstance(binding_errors, Sequence) and not isinstance(binding_errors, (str, bytes, Mapping)):
        for item in binding_errors:
            if isinstance(item, Mapping) and dict(item) not in errors:
                errors.append(dict(item))
    if isinstance(binding.get("error"), Mapping) and dict(binding["error"]) not in errors:
        errors.append(dict(binding["error"]))

    inventory_names, inventory_readable, inventory_error = _dataset_inspect_inventory(dset)
    if inventory_error is not None:
        errors.append(dict(inventory_error))
    inventory_total = len(inventory_names)
    inventory_truncated = inventory_readable and inventory_total > _DATASET_INSPECT_PROPERTY_LIMIT
    if inventory_truncated:
        errors.append({
            "code": "PROPERTY_INVENTORY_TRUNCATED",
            "message": f"dataset property inventory exceeds the {_DATASET_INSPECT_PROPERTY_LIMIT}-property inspect limit",
            "limit": _DATASET_INSPECT_PROPERTY_LIMIT,
            "count": inventory_total,
        })

    # If properties() is unavailable, the graph resolver still gives us the
    # properties it could read.  Use those as a bounded fallback, but retain
    # inventory_complete=false so the response cannot look exhaustive.
    binding_properties = binding.get("properties")
    fallback_names = [str(name) for name in binding_properties] if isinstance(binding_properties, Mapping) else []
    names_to_read = (
        inventory_names[:_DATASET_INSPECT_PROPERTY_LIMIT]
        if inventory_readable
        else fallback_names[:_DATASET_INSPECT_PROPERTY_LIMIT]
    )
    property_rows: list[dict[str, Any]] = []
    props: dict[str, Any] = {}
    for name in names_to_read:
        row = _dataset_inspect_property(dset, name)
        property_rows.append(row)
        if row.get("readable"):
            props[name] = row.get("value")
        else:
            row_errors = row.get("errors")
            if isinstance(row_errors, Sequence) and not isinstance(row_errors, (str, bytes, Mapping)):
                for item in row_errors:
                    if isinstance(item, Mapping):
                        detail = dict(item)
                        if detail not in errors:
                            errors.append(detail)
            elif not row_errors:
                errors.append({"property": name, "code": "ENGINE_READ_FAILED",
                               "message": f"property {name!r} could not be read"})

    property_values_complete = all(bool(row.get("readable")) for row in property_rows)
    inventory_complete = inventory_readable and not inventory_truncated
    properties_complete = inventory_complete and property_values_complete
    binding_complete = binding.get("binding_complete") is True
    incomplete = bool(errors) or not binding_complete or not inventory_complete or not properties_complete
    upstream_edges = [
        dict(edge) for edge in (binding.get("dataset_edges") or [])
        if isinstance(edge, Mapping) and edge.get("from") == tag
    ]
    upstream_reference = upstream_edges[0].get("to") if len(upstream_edges) == 1 else None
    # A partial graph is useful evidence, but it is not an authoritative
    # solution binding.  Do not publish the resolver's provisional solution
    # when the complete chain was not proven.
    solution = (
        binding.get("solution")
        if binding_complete and isinstance(binding.get("solution"), str)
        else None
    )
    component = (
        binding.get("component")
        if binding_complete and isinstance(binding.get("component"), str)
        else None
    )
    geometry = (
        binding.get("geometry")
        if binding_complete and isinstance(binding.get("geometry"), str)
        else None
    )
    core_readable = isinstance(type_id, str) and bool(type_id)
    status_token = "APPLIED" if core_readable else "UNKNOWN"
    status = {
        # Inspection can remain usable while its metadata is explicitly
        # incomplete (for example, an unsolved dataset or a bounded property
        # inventory).  Only an unreadable target/type is an execution-level
        # unknown.
        "ok": core_readable,
        "status": status_token,
        "execution_state_unknown": not core_readable,
    }
    property_inventory = {
        "names": inventory_names,
        "count": inventory_total,
        "readable": inventory_readable,
        "complete": inventory_complete,
        "truncated": inventory_truncated,
        "truncated_reason": "property_limit" if inventory_truncated else None,
        "limit": _DATASET_INSPECT_PROPERTY_LIMIT,
        "read_names": names_to_read,
    }
    readback = {
        "readable": core_readable,
        "match": None,
        "properties": property_rows,
        "inventory_complete": inventory_complete,
        "binding_complete": binding_complete,
    }
    return {
        "path": canonical,
        "tag": tag,
        "type_id": type_id,
        "solution": solution,
        "component": component,
        "geometry": geometry,
        "upstream_reference": upstream_reference,
        "upstream_references": upstream_edges,
        "dataset_binding": binding,
        "binding_complete": binding_complete,
        "properties": props,
        "property_readback": property_rows,
        "property_inventory": property_inventory,
        "property_values_complete": property_values_complete,
        "properties_complete": properties_complete,
        "inventory_complete": inventory_complete,
        "complete": not incomplete,
        "inspection_complete": not incomplete,
        "truncated": inventory_truncated,
        "truncated_reason": "property_limit" if inventory_truncated else None,
        "incomplete": incomplete,
        "read_errors": errors,
        "errors": errors,
        "status": status,
        "readback": readback,
    }


def dataset_update(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Update dataset properties and bound solution."""
    path = arguments.get("path")
    properties = _normalise_result_definition(arguments.get("definition", {}))
    canonical, tag, _container, dset = _dataset_path_target(worker, model_tag, path)
    model = bound_model(worker, model_tag)
    candidate_definition = {name: value for name, value in properties}
    _validate_dataset_type_properties(_node_type(dset, []), candidate_definition)
    _validate_dataset_graph(model, candidate_tag=tag, candidate_properties=candidate_definition,
                            existing_node=dset, candidate_type=_node_type(dset, []))
    _validate_dataset_component_refs(model, candidate_definition, existing_node=dset)
    applied, failed, not_executed, execution_unknown = _probe_write_properties(dset, properties)
    readback = _result_readback(dset, properties)
    return {
        "path": canonical, "tag": tag, "updated": True,
        **_probe_completion(applied=applied, failed=failed, not_executed=not_executed,
                            readback=readback, execution_state_unknown=execution_unknown),
    }


def dataset_remove(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Remove a dataset node and verify removal."""
    path = arguments.get("path")
    canonical, tag, container, _dset = _dataset_path_target(worker, model_tag, path)
    try:
        _call(container, "remove", tag)
    except Exception as exc:
        return {"path": canonical, "tag": tag, "removed": False,
                **_probe_completion(applied=[], failed=[{"step": "remove", "error": {"code": getattr(exc, "code", "ENGINE_CALL_FAILED"), "message": str(exc)}}], not_executed=[], readback={"readable": False, "match": False}, execution_state_unknown=True)}
    remaining_tags = tag_list(container)
    verified = tag not in remaining_tags
    if not verified:
        return {"path": canonical, "tag": tag, "removed": True,
                **_probe_completion(applied=[{"step": "remove", "tag": tag}], failed=[{"step": "remove", "error": {"code": "EXECUTION_STATE_UNKNOWN", "message": "post-remove tag readback still contains the dataset"}}], not_executed=[], readback={"readable": False, "tags": remaining_tags, "match": False}, execution_state_unknown=True)}
    return {"path": canonical, "tag": tag, "removed": True, "verified_removed": True,
            "remaining_datasets": remaining_tags,
            **_probe_completion(applied=[{"step": "remove", "tag": tag}], failed=[], not_executed=[], readback={"readable": True, "tags": remaining_tags, "match": True})}


def dataset_solution_indices(worker: Any, model_tag: str, arguments: Mapping[str, Any], *,
                            _w21_initial_stage_context: Any = None) -> dict[str, Any]:
    """List available inner/outer solution indices, time steps and parameter combinations."""
    path = arguments.get("path")
    # Solution-axis inspection belongs to the existing numeric adapter.  Keep
    # its historical tag/path acceptance here; typed CRUD validation is scoped
    # to dataset create/inspect/update/remove above.
    tag = _dataset_tag(path)
    model = bound_model(worker, model_tag)
    container = _dataset_container(model)
    tags = tag_list(container)
    if tag not in tags:
        raise node_not_found(f"dataset {tag!r} does not exist; existing datasets: {tags}")

    dset = _call(container, "get", tag)
    dataset_binding = _resolve_dataset_binding(model, str(tag))
    initial_stage_context = (
        isinstance(_w21_initial_stage_context, Mapping)
        and _w21_initial_stage_context.get("purpose") == "initial_stage_output"
    )

    def initial_dataset_metadata(solution: Any = None) -> dict[str, Any]:
        type_probe = call_probe(dset, "getType")
        frame_probe = call_probe(dset, "getString", "frametype")
        if any(isinstance(probe.get("error"), Mapping)
               and probe["error"].get("execution_state_unknown") is True
               for probe in (type_probe, frame_probe)):
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN",
                                         "initial Solution dataset identity read is unresolved",
                                         stage="post_dispatch")
        dataset_type = type_probe.get("value") if type_probe.get("ok") else None
        frame = frame_probe.get("value") if frame_probe.get("ok") else None
        geometry_tag = dataset_binding.get("geometry") if isinstance(dataset_binding, Mapping) else None
        geometry_probe = call_probe(_call(model, "geom", geometry_tag), "getSDim") \
            if isinstance(geometry_tag, str) and geometry_tag else {"ok": False, "value": None, "error": None}
        if isinstance(geometry_probe.get("error"), Mapping) \
                and geometry_probe["error"].get("execution_state_unknown") is True:
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN",
                                         "initial geometry dimension read is unresolved",
                                         stage="post_dispatch")
        spatial_dimension = geometry_probe.get("value") if geometry_probe.get("ok") else None
        valid = (
            isinstance(dataset_binding, Mapping)
            and dataset_binding.get("binding_complete") is True
            and dataset_binding.get("dataset_type") == "Solution"
            and dataset_type == "Solution"
            and isinstance(dataset_binding.get("component"), str)
            and bool(dataset_binding.get("component"))
            and isinstance(dataset_binding.get("geometry"), str)
            and bool(dataset_binding.get("geometry"))
            and isinstance(solution, str) and bool(solution)
            and frame in {"mesh", "material", "spatial", "geometry"}
            and type(spatial_dimension) is int and 0 <= spatial_dimension <= 3
        )
        return {
            "status": "VERIFIED" if valid else "UNVERIFIED",
            "dataset": tag, "dataset_type": dataset_type,
            "solution": solution,
            "component": dataset_binding.get("component") if isinstance(dataset_binding, Mapping) else None,
            "geometry": dataset_binding.get("geometry") if isinstance(dataset_binding, Mapping) else None,
            "binding_complete": dataset_binding.get("binding_complete") is True
                if isinstance(dataset_binding, Mapping) else False,
            "frametype": frame if isinstance(frame, str) else None,
            "spatial_dimension": spatial_dimension if type(spatial_dimension) is int else None,
            "spatial_dimension_source": "GeometrySequence.getSDim()" if geometry_probe.get("ok") else None,
            "frametype_source": "Solution dataset getString('frametype')" if frame_probe.get("ok") else None,
            "frametype_error": None if frame_probe.get("ok") else frame_probe.get("error"),
            "dataset_type_source": "dataset.getType()" if type_probe.get("ok") else None,
        }

    if not isinstance(dataset_binding, Mapping) or dataset_binding.get("binding_complete") is not True:
        from copy import deepcopy

        binding_errors = list(dataset_binding.get("read_errors") or []) if isinstance(dataset_binding, Mapping) else []
        binding_error = dataset_binding.get("error") if isinstance(dataset_binding, Mapping) else None
        if isinstance(binding_error, Mapping) and binding_error not in binding_errors:
            binding_errors.insert(0, dict(binding_error))
        error_record = deepcopy(dict(binding_error)) if isinstance(binding_error, Mapping) else {
            "code": "DATASET_BINDING_INCOMPLETE",
            "message": "dataset binding is incomplete; solution axes were not guessed from dataset properties",
        }
        error_code = (
            "INCOMPATIBLE_DATASET_BINDING"
            if error_record.get("code") == "INCOMPATIBLE_DATASET_BINDING"
            else "DATASET_BINDING_INCOMPLETE"
        )
        raise PreWriteRefusal(
            error_code,
            str(error_record.get("message") or "dataset binding is incomplete; solution count is unavailable"),
            details={
                "dataset": tag,
                "solution": dataset_binding.get("solution") if isinstance(dataset_binding, Mapping) else None,
                "binding_complete": False,
                "solution_count": None,
                "solution_count_status": "UNAVAILABLE",
                "dataset_binding": deepcopy(dict(dataset_binding)) if isinstance(dataset_binding, Mapping) else None,
                "binding_error": error_record,
                "read_errors": deepcopy(binding_errors),
                "mutation_issued": False,
            },
        )
    solution_tag = (
        dataset_binding.get("solution")
        if isinstance(dataset_binding, Mapping) and dataset_binding.get("solution")
        else None
    )

    sol_list = _call(model, "sol")
    all_sols = tag_list(sol_list)

    if not solution_tag and len(all_sols) == 1:
        solution_tag = all_sols[0]

    if not solution_tag or solution_tag not in all_sols:
        from copy import deepcopy

        binding_error = {
            "code": "DATASET_SOLUTION_UNAVAILABLE",
            "message": (
                "dataset binding does not resolve to a solution currently present in model.sol().tags()"
            ),
            "bound_solution": solution_tag,
            "available_solutions": list(all_sols),
        }
        binding_read_errors = list(dataset_binding.get("read_errors") or [])
        original_binding_error = dataset_binding.get("error")
        if isinstance(original_binding_error, Mapping) and original_binding_error not in binding_read_errors:
            binding_read_errors.insert(0, dict(original_binding_error))
        raise PreWriteRefusal(
            "DATASET_SOLUTION_UNAVAILABLE",
            binding_error["message"],
            details={
                "dataset": tag,
                "solution": solution_tag,
                "binding_complete": False,
                "solution_count": None,
                "solution_count_status": "UNAVAILABLE",
                "dataset_binding": deepcopy(dict(dataset_binding)),
                "binding_error": binding_error,
                "read_errors": deepcopy(binding_read_errors),
                "available_solutions": list(all_sols),
                "mutation_issued": False,
            },
        )

    sol_node = _call(sol_list, "get", solution_tag) if hasattr(sol_list, "get") else _call(model, "sol", solution_tag)

    # A SolverSequence can exist without a stored solution.  In that state
    # SolutionInfo.getSolnums([]) raises in COMSOL 6.4, so prove emptiness
    # before attempting any solution metadata.  Older local doubles without
    # isEmpty retain the existing SolutionInfo route.
    if callable(getattr(sol_node, "isEmpty", None)):
        empty_probe = call_probe(sol_node, "isEmpty", include_engine_failure_details=True)
        empty_error = empty_probe.get("error")
        if isinstance(empty_error, Mapping) and empty_error.get("execution_state_unknown") is True:
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "SolverSequence.isEmpty() is unresolved",
                                         stage="post_dispatch")
        empty_value = empty_probe.get("value")
        if not empty_probe.get("ok") or type(empty_value) is not bool or empty_value:
            empty_confirmed = empty_probe.get("ok") and empty_value is True
            errors = [] if empty_confirmed else [
                {"method": "isEmpty", **(dict(empty_error) if isinstance(empty_error, Mapping) else {
                    "code": "ENGINE_CALL_FAILED", "message": "isEmpty() did not return a boolean"})}
            ]
            result = {
                "dataset": tag, "solution": solution_tag, "study": None,
                "binding_complete": False, "binding_source": "SolverSequence.isEmpty()",
                "axis_metadata_complete": False, "pair_mapping_complete": False,
                "axis_metadata_source": "not read: solution is empty" if empty_confirmed else "not read: solution state unavailable",
                "time_values": [], "time_axis_source": "not read",
                "inner_indices": [], "outer_indices": [], "level_names": [],
                "parameters": {}, "parameters_complete": False, "parameters_source": "not read",
                "solution_count": 0 if empty_confirmed else None, "solnum_pairs": [],
                "unsolved": True if empty_confirmed else None,
                "solution_empty": True if empty_confirmed else None,
                "read_errors": errors, "dataset_binding": dict(dataset_binding),
            }
            if initial_stage_context:
                result["w21_initial_stage_dataset"] = initial_dataset_metadata(solution_tag)
            return result

    # §4: every metadata read below is either used or *reported*.  A failed read
    # is never converted into a value: the earlier revision fabricated
    # ``outer_indices = [1]`` and reported ``binding_complete = True`` while its
    # two SolutionInfo calls were refused by the worker allow-list and the
    # exception was swallowed, so the response claimed metadata it had never
    # read.
    read_errors: list[dict[str, Any]] = []

    def _read(node: Any, method: str, *args: Any) -> Any:
        try:
            return _call_recorded(node, method, *args, errors=read_errors)
        except ExecutionContractError as exc:
            if _worker_failure_unknown(exc):
                raise
            return None

    pvals = _read(sol_node, "getPVals")

    # ``SolverSequence.study()`` is a *method*, not a string property: reading it
    # with ``getString("study")`` always failed, so every dataset was classified
    # as steady and a solved transient solution published no time axis at all.
    # Verified live (isolated probe, then this op): ``model.sol("sol1").study()``
    # is ``"std1"``, whose step type is ``Transient``.
    study_tag = _record(sol_node, "study", errors=read_errors)
    study_tag = study_tag if isinstance(study_tag, str) and study_tag else None
    steps, study_error = _study_steps(model, study_tag, read_errors) if study_tag else ([], None)
    is_transient = any(step.get("type") in TIME_DEPENDENT_STUDY_STEPS for step in steps)

    time_values: list[float] = []
    if is_transient and pvals:
        time_values = [float(v) for v in pvals]
    if time_values:
        time_axis_source = "stored output times from SolverSequence.getPVals()"
    elif is_transient:
        time_axis_source = "unavailable: transient solution but getPVals() returned no values"
    elif study_tag:
        time_axis_source = "steady: no time axis"
    else:
        time_axis_source = ("unavailable: SolverSequence.study() did not name an associated study, so "
                            "getPVals() is not published as a time axis"
                            + (f" ({study_error})" if study_error else ""))

    sol_info = _read(sol_node, "getSolutioninfo")
    solver_sequence_observation = _solver_sequence_parameter_observation(
        sol_node, sol_info, study_tag=study_tag, solution_tag=str(solution_tag))
    read_errors.extend({**entry, "scope": "supplemental SolverSequence parameter observation"}
                       for entry in solver_sequence_observation["read_errors"])
    outer_indices: list[int] = []
    inner_indices: list[int] = []
    level_names: list[str] = []
    typed_binding: dict[str, Any] | None = None
    typed_mapping_available = bool(sol_info is not None and callable(getattr(sol_info, "getSolnum", None)))
    numeric_count_observation: dict[str, Any] | None = None
    stationary_count_witness_verified = False
    stationary_empty_outer_skip = False

    def _empty_outer_stationary_count_witness(
        *, _solution_node: Any | None = None, _solution_info: Any | None = None,
    ) -> bool:
        nonlocal numeric_count_observation, stationary_count_witness_verified
        nonlocal stationary_empty_outer_skip
        if numeric_count_observation is None:
            numeric_count_observation = _single_stored_solution_count_observation(
                model, dataset_binding, solution_tag,
                _solution_node=(
                    _solution_node if _solution_node is not None else sol_node
                ),
                _solution_info=(
                    _solution_info if _solution_info is not None else sol_info
                ),
            )
        count_observation = numeric_count_observation.get("observation")
        # Safety skip only: directly observed Stationary type makes this
        # optional empty-array diagnostic unnecessary, regardless of parameters
        # or count. Count publication remains gated by the stronger witness.
        stationary_empty_outer_skip = _stationary_solution_type_directly_observed(count_observation)
        stationary_count_witness_verified = (
            numeric_count_observation.get("status") in {
                "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT",
                "VERIFIED_ATTACHED_STATIONARY_NUMERIC_COUNT",
            }
            and numeric_count_observation.get("witness_kind") in {
                "attached_stationary_count_only_singleton",
                "attached_stationary_count_only",
            }
            and type(numeric_count_observation.get("numeric_solution_count")) is int
            and 1 <= numeric_count_observation["numeric_solution_count"] <= 4096
            and numeric_count_observation.get("solution_axes_pair_mapping_complete") is False
        )
        return (stationary_count_witness_verified or stationary_empty_outer_skip
                or (_time_only_empty_outer_observed(solver_sequence_observation, dataset_binding)
                    and _time_only_empty_outer_observed(count_observation, dataset_binding)))

    if typed_mapping_available:
        # SolutionInfo.getMaxInner is not a mapping: different outer levels can
        # contain different inner counts.  Resolve every pair through the
        # public getSolnum(outer, strict) route and retain its actual solnum.
        try:
            from ._solution_binding import SolutionBinding
            typed_binding = SolutionBinding.resolve_solution_info(
                sol_info,
                _empty_outer_singleton_witness=_empty_outer_stationary_count_witness,
            )
            outer_indices = list(typed_binding.get("outer_indices", []))
            inner_indices = list(typed_binding.get("inner_indices", []))
            level_names = list(typed_binding.get("level_names", []))
            read_errors.extend(list(typed_binding.get("read_errors", [])))
        except ExecutionContractError as exc:
            if _worker_failure_unknown(exc):
                raise
            read_errors.append({"method": "SolutionInfo", "code": exc.code, "message": str(exc)})
    elif sol_info is not None:
        # Legacy workers expose only getOuterSolnum/getMaxInner.  Keep this
        # compatibility response for inspection, but mark it explicitly as a
        # legacy shape and never use it as a complete four-axis binding.
        outers = _read(sol_info, "getOuterSolnum")
        if outers:
            outer_indices = [int(x) for x in outers]
        levels = _read(sol_info, "getLevelNames")
        if levels:
            level_names = [str(x) for x in levels]
        if outer_indices:
            max_inner = _read(sol_info, "getMaxInner", outer_indices)
            if max_inner is not None:
                inner_indices = list(range(1, int(max_inner) + 1))

    axis_metadata_complete = bool(outer_indices and inner_indices)
    pair_mapping_complete = bool(typed_binding and typed_binding.get("pair_mapping_complete"))
    if not axis_metadata_complete:
        read_errors.append({
            "method": "SolutionInfo",
            "code": "SOLUTION_AXIS_METADATA_UNAVAILABLE",
            "message": "outer/inner solution axes could not be read from the engine; "
                       "no default index is invented and operations that select a "
                       "solution axis stay refused",
            "allowlist_entry_required": None,
        })

    parameters: dict[str, Any] = {}
    parameters_complete = pair_mapping_complete
    if typed_binding:
        # Preserve pair identity in a nested response while providing a small
        # name-oriented summary for clients that only need parameter columns.
        parameters_by_pair: dict[str, Any] = {}
        for pair in typed_binding.get("solnum_pairs", []):
            key = f"{pair['outer']}:{pair['inner']}"
            pair_key = (int(pair["outer"]), int(pair["inner"]))
            if key in parameters_by_pair:
                pair_mapping_complete = parameters_complete = False
                read_errors.append({"method": "getSolnum", "code": "SOLUTION_METADATA_ERROR",
                                    "message": f"duplicate outer/inner solution pair {key}"})
            names = typed_binding.get("parameter_names_by_pair", {}).get(pair_key)
            values = typed_binding.get("parameter_values_by_pair", {}).get(pair_key)
            units = typed_binding.get("parameter_units_by_pair", {}).get(pair_key)
            if (names is None or values is None or units is None
                    or not (len(set(names)) == len(names) == len(values) == len(units))
                    or any(not name.strip() for name in names)
                    or any(type(value) not in (int, float) or not math.isfinite(value) for value in values)):
                parameters_complete = False
            row = {"names": list(names or []), "values": list(values or []),
                   "units": list(units or []), "solnum": pair["solnum"]}
            parameters_by_pair[key] = row
            for name, value in zip(row["names"], row["values"]):
                parameters.setdefault(str(name), []).append(value)
        parameters["by_pair"] = parameters_by_pair
    else:
        pnames = _read(sol_node, "getParamNames")
        param_vals = _read(sol_node, "getParamVals")
        if pnames and param_vals:
            for n, v in zip(pnames, param_vals):
                parameters[str(n)] = list(v) if isinstance(v, (list, tuple)) else v

    solution_count = (len(typed_binding.get("solnum_pairs", [])) if typed_binding
                      else (len(pvals) if pvals else len(inner_indices)))
    solution_count_source = (
        "SolutionInfo.getSolnum(outer, strict)" if typed_binding
        else "SolverSequence.getPVals()/legacy inner indices"
    )
    if stationary_count_witness_verified:
        solution_count = int(numeric_count_observation["numeric_solution_count"])
        solution_count_source = "verified attached stationary numeric count; outer/inner tuple mapping unavailable"
    elif (stationary_empty_outer_skip
          or (typed_binding is not None and not typed_binding.get("outer_indices")
              and not typed_binding.get("solnum_pairs"))):
        solution_count = None
        solution_count_source = "unavailable: empty outer axis without a verified numeric count or tuple mapping"

    result = {
        "dataset": tag,
        "solution": solution_tag,
        "study": study_tag,
        # A legacy SolutionInfo can expose an outer/inner shape without a
        # proof that each pair maps to an actual stored solution number.  Keep
        # the compatibility axes for diagnostics, but never call that shape a
        # complete binding.  The typed route must prove both the axes and the
        # pair mapping as well.
        "binding_complete": bool(
            solution_tag
            and axis_metadata_complete
            and pair_mapping_complete
        ),
        "binding_source": (
            "dataset property 'solution'/'data' resolved against model.sol().tags(); "
            + ("SolutionInfo.getSolnum(outer, strict)" if typed_mapping_available else "legacy getOuterSolnum()/getMaxInner")
        ),
        "axis_metadata_complete": axis_metadata_complete,
        "pair_mapping_complete": pair_mapping_complete,
        "axis_metadata_source": (
            "SolutionInfo.getSolnum(outer, strict) + getPNames/getPvals/getUnits"
            if typed_mapping_available else
            "legacy SolverSequence.getSolutioninfo() + SolutionInfo.getOuterSolnum()/getMaxInner()/getLevelNames()"
        ),
        "time_values": time_values,
        "time_axis_source": time_axis_source,
        "inner_indices": inner_indices,
        "outer_indices": outer_indices,
        "level_names": level_names,
        "parameters": parameters,
        "parameters_complete": parameters_complete,
        "parameters_source": (
            "SolutionInfo.getPNames(int[][])/getPvals(int[][])/getUnits(int[][])"
            if typed_mapping_available else "SolverSequence.getParamNames()/getParamVals() (index-paired)"
        ),
        "solver_sequence_parameter_observation": solver_sequence_observation,
        "solution_count": solution_count,
        "solution_count_source": solution_count_source,
        "numeric_count_observation": numeric_count_observation,
        "solnum_pairs": list(typed_binding.get("solnum_pairs", [])) if typed_binding else [],
        "read_errors": read_errors,
        "dataset_binding": dict(dataset_binding) if isinstance(dataset_binding, Mapping) else None,
    }
    if initial_stage_context:
        result["w21_initial_stage_dataset"] = initial_dataset_metadata(solution_tag)
        selected_tuple = _w21_initial_stage_context.get("selected_tuple")
        if isinstance(selected_tuple, Mapping):
            geometry_tag = dataset_binding.get("geometry") if isinstance(dataset_binding, Mapping) else None
            expected_solution = dataset_binding.get("solution") if isinstance(dataset_binding, Mapping) else None
            pairs = typed_binding.get("solnum_pairs", []) if isinstance(typed_binding, Mapping) else []
            exact_pair = [row for row in pairs if isinstance(row, Mapping)
                          and row.get("outer") == selected_tuple.get("outer")
                          and row.get("inner") == selected_tuple.get("inner")
                          and row.get("solnum") == selected_tuple.get("solnum")]
            association: dict[str, Any] = {
                "status": "UNVERIFIED", "source": "SolutionInfo.getISol(outer,inner) + SolverSequence.getMesh(geometry,iMulti)",
                "dataset": tag, "solution": expected_solution,
                "selected_tuple": dict(selected_tuple), "geometry": geometry_tag,
                "mesh_tag": None,
            }
            if (selected_tuple.get("dataset") == tag
                    and selected_tuple.get("solution") == expected_solution
                    and len(exact_pair) == 1 and isinstance(geometry_tag, str) and geometry_tag):
                index_probe = call_probe(sol_info, "getISol", int(selected_tuple["outer"]),
                                         int(selected_tuple["inner"]),
                                         include_engine_failure_details=True)
                index_error = index_probe.get("error")
                if isinstance(index_error, Mapping) and index_error.get("execution_state_unknown") is True:
                    raise ExecutionContractError("EXECUTION_STATE_UNKNOWN",
                                                 "SolutionInfo.getISol outcome is unresolved",
                                                 stage="post_dispatch")
                raw_indices = index_probe.get("value") if index_probe.get("ok") else None
                if (isinstance(raw_indices, (list, tuple)) and len(raw_indices) == 2
                        and all(type(item) is int and item >= 0 for item in raw_indices)):
                    mesh_probe = call_probe(sol_node, "getMesh", geometry_tag, raw_indices[0],
                                            include_engine_failure_details=True)
                    mesh_error = mesh_probe.get("error")
                    if isinstance(mesh_error, Mapping) and mesh_error.get("execution_state_unknown") is True:
                        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN",
                                                     "SolverSequence.getMesh outcome is unresolved",
                                                     stage="post_dispatch")
                    mesh_tag = mesh_probe.get("value") if mesh_probe.get("ok") else None
                    if isinstance(mesh_tag, str) and mesh_tag:
                        association.update({
                            "status": "VERIFIED", "solution_object_index_zero_based": raw_indices[0],
                            "solution_index_within_object_zero_based": raw_indices[1],
                            "mesh_tag": mesh_tag, "index_basis": "zero_based as returned by COMSOL public API",
                            "topology": "UNVERIFIED", "dof_equivalence": "UNVERIFIED",
                        })
                    else:
                        association["error"] = mesh_error
                else:
                    association["error"] = index_error
            result["w21_initial_stage_mesh_association"] = association
    return result


# ---------------------------------------------------------------------------
# Complex Math and Evaluation Transformations
# ---------------------------------------------------------------------------

def _transform_complex_value(real_val: float, imag_val: float, mode: str) -> Any:
    r = float(real_val)
    i = float(imag_val)
    if mode == "preserve":
        return {"real": r, "imag": i}
    if mode == "real":
        return r
    if mode == "imag":
        return i
    if mode == "abs":
        return math.hypot(r, i)
    if mode == "phase":
        if r == 0.0 and i == 0.0:
            return 0.0
        return math.atan2(i, r)
    raise ExecutionContractError("API_UNSUPPORTED", f"unsupported complex_mode {mode!r}")


def _transform_complex_data(real_data: Any, imag_data: Any, mode: str, is_complex: bool | None = None) -> Any:
    """Use the shared strict complex transformer for all result operations."""
    from ._complex_transform import transform_complex_data
    return transform_complex_data(real_data, imag_data, mode, is_complex=is_complex)


def _effective_engine_expressions(
    expressions: Sequence[str],
    mode: str,
    *,
    before_statistics: bool,
) -> list[str]:
    """Bind one consistent field expression to every aggregate feature.

    The result payload still names the caller's expressions.  These are the
    engine expressions used to obtain the requested comparison field when the
    transform is explicitly before statistics.
    """
    if not before_statistics:
        return [str(expression) for expression in expressions]
    from ._complex_transform import effective_engine_expression
    return [effective_engine_expression(str(expression), mode) for expression in expressions]


def _feature_complex_status(
    feature: Any,
    *,
    outer: int | None = None,
    use_outer_getters: bool = False,
) -> bool:
    """Read the complex flag before admitting any numeric getter.

    Spatial aggregate NumericalFeatures expose an outer-aware overload.  A
    no-argument ``isComplex()``/``getReal()`` read is scoped to the first outer
    solution on COMSOL 6.4, even after ``outersolnum`` is selected, so aggregate
    callers must opt into the verified overload explicitly.
    """
    try:
        if use_outer_getters and outer is not None:
            status = _call(feature, "isComplex", int(outer))
        else:
            status = _call(feature, "isComplex")
    except Exception as exc:
        _raise_numerical_getter_failure(exc, method="isComplex")
    if not isinstance(status, bool):
        raise ExecutionContractError("COMPLEX_STATUS_UNAVAILABLE", "NumericalFeature.isComplex() did not return a boolean")
    return status


def _raise_preserved_unknown_native_failure(exc: BaseException) -> None:
    """Propagate a structured UNKNOWN cause instead of flattening it to an API error."""
    if not _worker_failure_unknown(exc):
        return
    current = exc
    seen: set[int] = set()
    while id(current) not in seen:
        seen.add(id(current))
        cause = current.__cause__
        if cause is None or id(cause) in seen or not _worker_failure_unknown(cause):
            break
        current = cause
    raise current


_NUMERICAL_GETTER_FAILURE_ATTR = "_g3_numerical_getter_failure"
_NUMERICAL_GETTER_METHODS = frozenset({"isComplex", "getData", "getReal", "getImagData", "getImag"})
_LOCAL_NUMERICAL_REFUSAL_CODES = frozenset({
    "POINT_IDENTITY_UNVERIFIED", "NATIVE_RESULT_BINDING_UNVERIFIED",
    "NATIVE_RESULT_BINDING_DRIFT", "NATIVE_RESULT_BINDING_MISMATCH",
    "SOLUTION_COUNT_DRIFT", "SOLUTION_IDENTITY_DRIFT", "FIELD_ARRAY_SHAPE_MISMATCH",
    "INVALID_RESULT", "INVALID_JSON_RESULT",
    "COMPLEX_STATUS_UNAVAILABLE", "COMPLEX_DATA_ERROR",
})


def _exception_chain_has_code(exc: BaseException, wanted: str) -> bool:
    """Match a structured code only in the explicit cause chain."""
    if _worker_failure_code(exc) == wanted:
        return True
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ExecutionContractError) and current.code == wanted:
            return True
        current = current.__cause__
    return False


def _numerical_getter_failure_code(exc: BaseException) -> str:
    """Prefer the Worker's concrete code over a local _call wrapper code."""
    worker_code = _worker_failure_code(exc)
    if worker_code:
        return worker_code
    seen: set[int] = set()
    codes: list[str] = []
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        code = getattr(current, "code", None)
        if type(code) is str and code:
            codes.append(code)
        current = current.__cause__
    for code in reversed(codes):
        if code != "ENGINE_CALL_FAILED":
            return code
    return codes[0] if codes else "ENGINE_CALL_FAILED"


def _is_supported_getter_method_rejection(exc: BaseException) -> bool:
    """Permit a fallback only for an explicit, determinate METHOD_REJECTED."""
    return not _worker_failure_unknown(exc) and _exception_chain_has_code(exc, "METHOD_REJECTED")


def _failure_has_explicit_determinate_evidence(exc: BaseException) -> bool:
    """Require a known refusal code or affirmative structured failure evidence."""
    if _worker_failure_unknown(exc):
        return False
    if any(_exception_chain_has_code(exc, code) for code in (
        "METHOD_REJECTED", "SOLUTION_NOT_AVAILABLE",
    )):
        return True
    from ._java_worker import JavaWorkerError

    def _mapping_declares_determinate(value: Mapping[str, Any]) -> bool:
        if (value.get("execution_state_unknown") is False
                or value.get("engine_state_unknown") is False):
            return True
        for name in ("failure", "details"):
            nested = value.get(name)
            if isinstance(nested, Mapping) and _mapping_declares_determinate(nested):
                return True
        return False

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ExecutionContractError):
            if (current.code == "API_UNSUPPORTED"
                    or current.details.get("execution_state_unknown") is False
                    or current.details.get("engine_state_unknown") is False):
                return True
        for name in ("reply", "failure"):
            record = getattr(current, name, None)
            if isinstance(record, Mapping) and _mapping_declares_determinate(record):
                return True
        if not isinstance(current, JavaWorkerError):
            failure = getattr(current, "failure", None)
            reply = getattr(current, "reply", None)
            if (isinstance(failure, Mapping)
                    and isinstance(failure.get("code"), str) and failure.get("code")):
                return True
            if (isinstance(reply, Mapping) and reply.get("ok") is False
                    and isinstance(reply.get("code"), str) and reply.get("code")):
                return True
        # Some explicitly structured exceptions expose their determinate bit
        # directly. Do not trust JavaWorkerError's derived False property:
        # its reply/failure mapping must explicitly carry the false bit above.
        if (not isinstance(getattr(current, "reply", None), Mapping)
                and not isinstance(getattr(current, "failure", None), Mapping)
                and getattr(current, "execution_state_unknown", None) is False):
            return True
        current = current.__cause__
    return False


def _mark_numerical_getter_failure(
    exc: BaseException,
    *,
    method: str,
    determinate: bool,
) -> None:
    """Attach private phase evidence without changing the exception contract."""
    try:
        setattr(exc, _NUMERICAL_GETTER_FAILURE_ATTR, {
            "phase": "numerical_getter",
            "method": method,
            "failure_code": _numerical_getter_failure_code(exc),
            "exception_code": getattr(exc, "code", None),
            "determinate": determinate,
        })
    except (AttributeError, TypeError):
        pass
    if (determinate and isinstance(exc, ExecutionContractError)
            and exc.stage is None):
        # The numerical feature has already run before this accessor is read.
        exc.stage = "post_dispatch"


def _raise_numerical_getter_failure(exc: BaseException, *, method: str) -> None:
    """Preserve UNKNOWN and the original exception while recording getter phase."""
    _raise_preserved_unknown_native_failure(exc)
    attempt = _active_unknown_dispatch_attempt()
    if attempt is not None and attempt.first_unknown is not None:
        raise attempt.first_unknown
    _mark_numerical_getter_failure(
        exc,
        method=method,
        determinate=_failure_has_explicit_determinate_evidence(exc),
    )
    raise exc


def _is_determinate_numerical_getter_failure(exc: BaseException) -> bool:
    """Require an explicit determinate signal bound to this getter phase."""
    if _worker_failure_unknown(exc):
        return False
    marker = getattr(exc, _NUMERICAL_GETTER_FAILURE_ATTR, None)
    return (
        isinstance(marker, Mapping)
        and marker.get("phase") == "numerical_getter"
        and marker.get("method") in _NUMERICAL_GETTER_METHODS
        and marker.get("failure_code") == _numerical_getter_failure_code(exc)
        and marker.get("exception_code") == getattr(exc, "code", None)
        and marker.get("determinate") is True
        and _failure_has_explicit_determinate_evidence(exc)
    )


def _exception_originates_here(exc: BaseException) -> bool:
    """Distinguish local result validation from a same-code engine failure."""
    traceback = exc.__traceback__
    while traceback is not None and traceback.tb_next is not None:
        traceback = traceback.tb_next
    return (
        traceback is not None
        and traceback.tb_frame.f_globals.get("__name__") == __name__
    )


def _is_known_direct_numerical_refusal(exc: BaseException) -> bool:
    """Accept a tagged getter failure or a locally raised result-contract refusal."""
    if _worker_failure_unknown(exc):
        return False
    marker = getattr(exc, _NUMERICAL_GETTER_FAILURE_ATTR, None)
    if marker is not None:
        return _is_determinate_numerical_getter_failure(exc)
    return (
        isinstance(exc, ExecutionContractError)
        and exc.code in _LOCAL_NUMERICAL_REFUSAL_CODES
        and exc.__cause__ is None
        and _exception_originates_here(exc)
    )


def _feature_coordinates_shape(feature: Any) -> dict[str, Any]:
    """Read the shape-only Eval witness without transferring coordinate values."""
    try:
        witness = _call(feature, "getCoordinatesShape")
    except Exception as exc:
        raise ExecutionContractError(
            "RAW_POINT_SHAPE_UNAVAILABLE",
            "Eval numerical feature did not provide the verified getCoordinatesShape() witness",
        ) from exc
    if not isinstance(witness, Mapping):
        raise ExecutionContractError(
            "RAW_POINT_SHAPE_UNAVAILABLE",
            "getCoordinatesShape() returned a non-mapping shape witness",
        )
    point_count = witness.get("point_count")
    if isinstance(point_count, bool) or not isinstance(point_count, int) or point_count <= 0:
        raise ExecutionContractError(
            "RAW_POINT_SHAPE_UNAVAILABLE",
            "getCoordinatesShape() did not return a positive integer point_count",
        )
    shape = witness.get("shape")
    if not isinstance(shape, Sequence) or isinstance(shape, (str, bytes)) or len(shape) != 2:
        raise ExecutionContractError(
            "RAW_POINT_SHAPE_UNAVAILABLE",
            "getCoordinatesShape() did not return a [dimension, point_count] shape",
        )
    if (
        isinstance(shape[0], bool)
        or not isinstance(shape[0], int)
        or shape[0] <= 0
        or isinstance(shape[1], bool)
        or not isinstance(shape[1], int)
        or shape[1] != point_count
    ):
        raise ExecutionContractError(
            "RAW_POINT_SHAPE_UNAVAILABLE",
            "getCoordinatesShape() returned an inconsistent dimension/point_count pair",
        )
    return dict(witness)


def _feature_components(
    feature: Any,
    *,
    budget_decision: Mapping[str, Any] | None = None,
    outer: int | None = None,
    use_outer_getters: bool = False,
    pre_getdata_check: Any | None = None,
    native_payload_guard: Any | None = None,
    feature_kind: str | None = None,
    num_expressions: int | None = None,
    expressions: Sequence[str] | None = None,
    expression_units: Sequence[str] | None = None,
    expression_payload_guard: Any | None = None,
    complex_status_guard: Any | None = None,
    real_payload_guard: Any | None = None,
) -> tuple[Any, Any, bool, str]:
    """Read a numerical feature with an explicit documented data layout.

    Any specified non-API-only numerical feature kind uses getReal/getImag;
    Eval, Global, Interp, and an unspecified kind retain the earlier
    raw-getter behavior.
    When ``budget_decision`` is present, raw array getters remain guarded by
    the C13 pre-getData admission. A refusal is not an API miss and cannot
    fall through to another getter. After ``isComplex()`` and before the first
    numeric getter, compare the same count and native binding evidence without
    replacing its baseline. Repeat those checks before each secondary getter.
    """
    standard_kind = feature_kind is not None and feature_kind not in _API_ONLY_NUMERICAL_TYPES
    _require_supported_evalpoint_expression_count(feature_kind, num_expressions)
    if standard_kind and (type(num_expressions) is not int or num_expressions < 1):
        raise ExecutionContractError(
            "FIELD_ARRAY_SHAPE_MISMATCH",
            "a standard numerical getter requires a verified positive expression count",
        )
    if standard_kind and budget_decision is not None:
        raise ExecutionContractError(
            "RESULT_BUDGET_REFUSED",
            "the raw getData budget does not admit a standard numerical getReal/getImag read",
        )
    if feature_kind == "EvalPoint" and type(num_expressions) is int and num_expressions > 1:
        raise ExecutionContractError(
            "POINT_IDENTITY_UNVERIFIED",
            "multi-expression EvalPoint output cannot combine separate reads without an ordered point-identity witness",
            details={
                "point_identity_witness": "UNAVAILABLE",
                "cross_read_path": "multi_expression_evalpoint",
                "publish_allowed": False,
            },
            stage="post_dispatch",
        )
    status = _feature_complex_status(
        feature,
        outer=outer,
        use_outer_getters=use_outer_getters,
    )
    def _run_guard(callback: Any, *args: Any) -> None:
        if not callable(callback):
            return
        try:
            callback(*args)
        except Exception as exc:
            _raise_preserved_unknown_native_failure(exc)
            raise

    if status:
        _run_guard(complex_status_guard)

    # isComplex() is a native read between admission and the numeric getter.
    # Recheck the count and compare the existing binding baseline here without
    # replacing it, so drift cannot reach the primary getter.
    _run_guard(pre_getdata_check)
    _run_guard(native_payload_guard, feature, "before_primary_payload_read", outer)
    if feature_kind == "EvalPoint" and status:
        raise ExecutionContractError(
            "POINT_IDENTITY_UNVERIFIED",
            "complex EvalPoint real/imaginary reads cannot be paired without an ordered point-identity witness",
            details={
                "point_identity_witness": "UNAVAILABLE",
                "cross_read_path": "complex_real_imag",
                "publish_allowed": False,
            },
            stage="post_dispatch",
        )

    def _check_before_secondary_numeric_getter() -> None:
        # Keep guard calls outside each getter's fallback try/except: a guard
        # refusal is authoritative and must never become an API-miss fallback.
        _run_guard(pre_getdata_check)
        _run_guard(native_payload_guard, feature, "before_secondary_payload_read", outer)

    def _read_raw(method: str) -> Any:
        if budget_decision is None:
            return _call(feature, method)
        _retain_unknown_dispatch_owner(feature, budget_decision)
        try:
            value = guarded_getdata(_fence_native_receiver(feature), budget_decision, method=method)
        except ResultBudgetRefused:
            raise
        # Keep the decision auditable without pretending that this records a
        # process or engine peak.  The planner's byte estimate remains only a
        # numeric scalar payload estimate.
        if isinstance(budget_decision, dict):
            if method == "getData":
                budget_decision["getdata_called"] = True
            elif method == "getImagData":
                budget_decision["imag_getdata_called"] = True
        return value

    legacy_outer_getters = (
        feature_kind is None and use_outer_getters and outer is not None
        and budget_decision is None
    )
    real: Any
    layout: str
    if standard_kind or legacy_outer_getters:
        try:
            if use_outer_getters and outer is not None:
                # COMSOL 6.4 documents this overload for a selected outer
                # solution. Interpreting non-EvalPoint rows as expressions is
                # an adapter assumption; the docs do not establish that mapping.
                real = _call(feature, "getReal", False, int(outer))
            else:
                # Interpreting non-EvalPoint rows as expressions is an adapter
                # assumption; the docs do not establish that row mapping.
                real = _call(feature, "getReal")
            layout = "point,solnum" if feature_kind == "EvalPoint" else "expression,solnum"
        except Exception as exc:
            _raise_numerical_getter_failure(exc, method="getReal")
    else:
        try:
            real = _read_raw("getData")
            layout = "expression,solnum,point"
        except ResultBudgetRefused:
            raise
        except Exception as exc:
            _raise_preserved_unknown_native_failure(exc)
            attempt = _active_unknown_dispatch_attempt()
            if attempt is not None and attempt.first_unknown is not None:
                raise attempt.first_unknown
            if not _is_supported_getter_method_rejection(exc):
                _raise_numerical_getter_failure(exc, method="getData")
            _check_before_secondary_numeric_getter()
            try:
                real = _call(feature, "getReal")
                layout = "expression,solnum"
            except Exception as fallback_exc:
                _raise_numerical_getter_failure(fallback_exc, method="getReal")
    _run_guard(real_payload_guard, real, layout)
    imag = None
    if status:
        _check_before_secondary_numeric_getter()
        try:
            if (standard_kind or legacy_outer_getters) and use_outer_getters and outer is not None:
                # The documented outer-aware imaginary getter defaults to
                # columnwise=false, matching getReal(false, outer).
                imag = _call(feature, "getImag", int(outer))
            elif standard_kind:
                imag = _call(feature, "getImag")
            else:
                imag = _read_raw("getImagData")
        except ResultBudgetRefused:
            raise
        except Exception as exc:
            _raise_preserved_unknown_native_failure(exc)
            attempt = _active_unknown_dispatch_attempt()
            if attempt is not None and attempt.first_unknown is not None:
                raise attempt.first_unknown
            if standard_kind or legacy_outer_getters:
                _raise_numerical_getter_failure(exc, method="getImag")
            if not _is_supported_getter_method_rejection(exc):
                _raise_numerical_getter_failure(exc, method="getImagData")
            _check_before_secondary_numeric_getter()
            try:
                imag = _call(feature, "getImag")
            except Exception as fallback_exc:
                _raise_numerical_getter_failure(fallback_exc, method="getImag")
    if standard_kind:
        if feature_kind == "EvalPoint":
            real, imag, _point_count = _normalise_evalpoint_components(
                real, imag, num_expressions=num_expressions,
            )
            layout = "expression,solnum,point"
        else:
            real_solution_count = _validate_standard_expression_rows(
                real, num_expressions=num_expressions, label=f"{feature_kind}.getReal()",
            )
            if imag is not None:
                imag_solution_count = _validate_standard_expression_rows(
                    imag, num_expressions=num_expressions, label=f"{feature_kind}.getImag()",
                )
                if imag_solution_count != real_solution_count:
                    raise ExecutionContractError(
                        "COMPLEX_DATA_ERROR",
                        f"{feature_kind}.getImag() solution columns differ from getReal()",
                    )
    return real, imag, status, layout


def _read_evalpoint_expressions_independently(
    feature: Any,
    *,
    budget_decision: Mapping[str, Any] | None,
    expressions: Sequence[str] | None,
    expression_units: Sequence[str] | None,
    outer: int | None,
    use_outer_getters: bool,
    pre_getdata_check: Any | None,
    native_payload_guard: Any | None,
    expression_payload_guard: Any | None,
) -> tuple[Any, Any, bool, str]:
    """Refuse independent point reads without an ordered point-identity witness."""
    raise ExecutionContractError(
        "POINT_IDENTITY_UNVERIFIED",
        "independent EvalPoint reads cannot be combined without an ordered point-identity witness",
        details={
            "point_identity_witness": "UNAVAILABLE",
            "cross_read_path": "multi_expression_evalpoint",
            "publish_allowed": False,
        },
        stage="post_dispatch",
    )

def _budget_refusal(
    *,
    operation: str,
    feature_kind: str,
    expression_count: int,
    inner_count: int,
    max_elements: int,
    max_bytes: int,
    reason_code: str,
    reason: str,
    point_count: int = 1,
    point_count_verified: bool = False,
    point_count_source: str | None = None,
    solution_axes_verified: bool = True,
    solution_axes_source: str | None = "validated-SolutionBinding",
) -> dict[str, Any]:
    """Build an auditable refusal when a metadata witness cannot be read."""
    return {
        "status": "BLOCKED",
        "allowed": False,
        "verification": "UNVERIFIED",
        "reason_code": reason_code,
        "reason": reason,
        "operation": operation,
        "feature_kind": feature_kind,
        "raw_getter": "getData",
        "raw_layout": "expression,solnum,vertex",
        "pre_getdata": True,
        "getdata_called": False,
        "publish_allowed": False,
        "budget_scope": "numeric_payload_only",
        "limits": {
            "max_elements": max_elements,
            "max_bytes": max_bytes,
            "max_numeric_payload_bytes": max_bytes,
        },
        "requested": {
            "expression_count": expression_count,
            "point_count": point_count,
            "outer_count": 1,
            "inner_count": inner_count,
            "complex_components": None,
            "scalar_bytes": 8,
            "max_elements": max_elements,
            "max_bytes": max_bytes,
            "raw_point_upper_bound": None,
            "raw_upper_bound_verified": False,
            "raw_upper_bound_source": None,
        },
        "computed": None,
        "metadata_sources": {
            "expression": "validated-request-expressions",
            "point_count": point_count_source,
            "solution_axes": solution_axes_source if solution_axes_verified else None,
            "raw_point_upper_bound": None,
        },
        "data_vector_count": {
            "value": None,
            "used_for_point_bound": False,
            "interpretation": "observation only; never treated as coordinate count",
        },
    }


def _has_bounded_count_only_witness(observation: Mapping[str, Any] | None) -> bool:
    """Validate a numeric allocation witness without asserting tuple axes."""
    return bool(
        isinstance(observation, Mapping)
        and observation.get("status") in {
            "VERIFIED_SINGLE_STORED_NUMERIC_COUNT",
            "VERIFIED_SINGLE_ATTACHED_PARAMETRIC_NUMERIC_COUNT",
            "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT",
            "VERIFIED_ATTACHED_STATIONARY_NUMERIC_COUNT",
        }
        and type(observation.get("numeric_solution_count")) is int
        and 1 <= observation.get("numeric_solution_count") <= 4096
        and observation.get("solution_axes_pair_mapping_complete") is False
    )


def _count_only_identity_snapshot(
    dataset_binding: Mapping[str, Any] | None,
    count_observation: Mapping[str, Any] | None,
    *,
    requested_roi_selection: Any = None,
) -> dict[str, Any]:
    """Capture the dataset and solver identity that supports a count-only read."""
    _raise_dataset_binding_unknown(dataset_binding)
    from copy import deepcopy

    binding = dataset_binding if isinstance(dataset_binding, Mapping) else {}
    observation = count_observation if isinstance(count_observation, Mapping) else {}
    sources = binding.get("sources")
    provenance = binding.get("provenance")
    dataset_chain_types = (
        provenance.get("dataset_chain_types") if isinstance(provenance, Mapping) else None
    )
    solver_observation = observation.get("observation")
    membership = observation.get("attached_study_membership")
    return {
        "dataset_binding": {
            "dataset": binding.get("dataset"),
            "dataset_type": binding.get("dataset_type"),
            "solution": binding.get("solution"),
            "binding_complete": deepcopy(binding.get("binding_complete")),
            "component": deepcopy(binding.get("component")),
            "geometry": deepcopy(binding.get("geometry")),
            "dataset_chain": deepcopy(binding.get("dataset_chain")),
            "dataset_chain_types": deepcopy(dataset_chain_types),
            "dataset_edges": deepcopy(binding.get("dataset_edges")),
            "sources": deepcopy(dict(sources)) if isinstance(sources, Mapping) else None,
        },
        "count_status": observation.get("status"),
        "witness_kind": observation.get("witness_kind"),
        "numeric_solution_count": observation.get("numeric_solution_count"),
        "solution_axes_pair_mapping_complete": observation.get("solution_axes_pair_mapping_complete"),
        "requested_roi_selection": deepcopy(requested_roi_selection),
        "solver_observation": deepcopy({
            name: solver_observation.get(name)
            for name in (
                "solution_type", "sequence_type", "attached", "study",
                "solution_identity_matches_dataset_study", "get_size", "get_size_multi",
                "get_nu_sol", "pnames", "parameter_rows",
                "solution_info_count_scope", "count_recheck",
            )
        }) if isinstance(solver_observation, Mapping) else None,
        "study_membership": deepcopy({
            name: membership.get(name)
            for name in (
                "status", "study", "study_tags_before", "study_tags_after",
                "solution_study_after", "tags_complete", "tags_stable",
                "study_identity_stable", "actual_member", "read_errors",
            )
        }) if isinstance(membership, Mapping) else None,
    }


def _result_binding_error_unknown(value: Any) -> bool:
    """Recognize structured UNKNOWN even when a boolean flag is absent or false."""
    from ._domain_outcome import UNKNOWN_STATUS_TOKENS

    if isinstance(value, Mapping):
        if any(value.get(name) is True for name in (
            "execution_state_unknown", "engine_state_unknown", "outcome_unknown",
            "timeout", "unobserved", "serialization_failed",
        )):
            return True
        for name in ("code", "status"):
            token = value.get(name)
            if isinstance(token, str) and token.strip().upper() in (
                UNKNOWN_STATUS_TOKENS | {"WORKER_UNRESPONSIVE", "RPC_TIMEOUT",
                                         "OUTCOME_UNKNOWN", "SERIALIZATION_FAILED"}
            ):
                return True
        return any(_result_binding_error_unknown(child) for child in value.values())
    if isinstance(value, (list, tuple)):
        return any(_result_binding_error_unknown(child) for child in value)
    return False


def _raise_solution_binding_unknown(solution_binding: Any) -> None:
    """Keep structured SolutionInfo UNKNOWN from becoming an identity mismatch."""
    if not isinstance(solution_binding, Mapping):
        return
    read_errors = solution_binding.get("read_errors")
    read_errors = read_errors if isinstance(read_errors, (list, tuple)) else []
    candidates = [solution_binding.get("error"), *read_errors,
                  {"status": solution_binding.get("status")}]
    unknown_error = next((
        error for error in candidates
        if isinstance(error, Mapping) and _result_binding_error_unknown(error)
    ), None)
    if unknown_error is None:
        return
    error = ExecutionContractError(
        "EXECUTION_STATE_UNKNOWN",
        "SolutionInfo binding contains an unresolved Worker read",
        stage="post_dispatch",
        details={
            "solution_binding": _result_identity_json_projection(solution_binding),
            "worker_error": _result_identity_json_projection(unknown_error),
            "execution_state_unknown": True,
        },
    )
    attempt = _active_unknown_dispatch_attempt()
    if attempt is not None:
        attempt.latch(error, solution_binding, "solution_binding", ())
    raise error


def _result_binding_identity_snapshot(
    dataset_binding: Any,
    solution_binding: Any,
    solution_tag: Any,
) -> dict[str, Any]:
    """Capture the complete upstream dataset chain and selected solution identity."""
    _raise_dataset_binding_unknown(dataset_binding)
    _raise_solution_binding_unknown(solution_binding)
    from copy import deepcopy

    binding = dataset_binding if isinstance(dataset_binding, Mapping) else {}
    provenance = binding.get("provenance")
    solution = solution_binding if isinstance(solution_binding, Mapping) else {}
    dataset_identity = {
        name: deepcopy(binding.get(name))
        for name in (
            "dataset", "dataset_type", "solution", "binding_complete",
            "component", "geometry", "dataset_chain", "dataset_edges", "sources",
        )
    }
    dataset_identity["dataset_chain_types"] = deepcopy(
        provenance.get("dataset_chain_types") if isinstance(provenance, Mapping) else None
    )
    selected_solution = {
        "tag": deepcopy(solution_tag),
        **{
            name: deepcopy(solution.get(name))
            for name in (
                "outer_indices", "inner_indices", "inner_indices_by_outer",
                "solnum_pairs", "solnum_by_pair", "parameter_names",
                "parameter_names_by_pair", "parameter_values_by_pair",
                "parameter_units_by_pair", "level_names", "axis_metadata_complete",
                "pair_mapping_complete", "read_errors",
            )
        },
    }
    return {"dataset_binding": dataset_identity, "selected_solution": selected_solution}


def _result_identity_json_key(value: Any) -> dict[str, Any]:
    """Encode a non-string identity-map key without flattening its type."""
    if type(value) is tuple:
        return {"type": "tuple", "items": [_result_identity_json_key(item) for item in value]}
    if value is None:
        return {"type": "none"}
    if type(value) is bool:
        return {"type": "bool", "value": value}
    if type(value) is int:
        return {"type": "int", "value": value}
    if type(value) is float and math.isfinite(value):
        return {"type": "float", "value": value}
    if type(value) is str:
        return {"type": "str", "value": value}
    raise TypeError(f"unsupported result identity mapping key type: {type(value).__name__}")


def _result_identity_json_projection(value: Any) -> Any:
    """Project only exception evidence to JSON, retaining tuple-key identity."""
    if isinstance(value, Mapping):
        if all(type(key) is str for key in value):
            return {key: _result_identity_json_projection(item) for key, item in value.items()}
        return {
            "$g3_mapping_entries_v1": [
                {
                    "key": _result_identity_json_key(key),
                    "value": _result_identity_json_projection(item),
                }
                for key, item in value.items()
            ]
        }
    if isinstance(value, tuple):
        return [_result_identity_json_projection(item) for item in value]
    if isinstance(value, list):
        return [_result_identity_json_projection(item) for item in value]
    if type(value) is float and not math.isfinite(value):
        return {"$g3_float_v1": "nan" if math.isnan(value) else ("inf" if value > 0 else "-inf")}
    return value


_RESULT_BINDING_DRIFT_SEAL = object()
_RESULT_BINDING_DRIFT_PROOF_SEAL = object()


class _ResultBindingDrift(ExecutionContractError):
    """A drift observed by the local result-binding verifier itself."""

    def __init__(self, message: str, *, details: Mapping[str, Any], seal: object) -> None:
        if seal is not _RESULT_BINDING_DRIFT_SEAL:
            raise TypeError("result-binding drift exceptions are module-private")
        super().__init__(
            "NATIVE_RESULT_BINDING_DRIFT", message, details=details,
            stage="post_dispatch",
        )
        self._result_binding_drift_seal = seal
        self._result_binding_drift_proof: _ResultBindingDriftProof | None = None


class _ResultBindingDriftProof:
    """One-use local cleanup evidence bound to its exact drift exception."""

    __slots__ = ("seal", "exception", "operation", "attempt", "witness", "receipts", "consumed")

    def __init__(self, *, exception: _ResultBindingDrift, operation: str,
                 attempt: Any, witness: Any,
                 receipts: tuple[tuple[dict[str, Any], tuple[Any, ...]], ...],
                 seal: object) -> None:
        if seal is not _RESULT_BINDING_DRIFT_PROOF_SEAL:
            raise TypeError("result-binding drift proofs are module-private")
        self.seal = seal
        self.exception = exception
        self.operation = operation
        self.attempt = attempt
        self.witness = witness
        self.receipts = receipts
        self.consumed = False


def _result_binding_drift_receipts(
    operation: str,
    cleanup_records: Sequence[Any],
    *,
    cleanup_failed: Any,
) -> tuple[tuple[dict[str, Any], tuple[Any, ...]], ...] | None:
    if cleanup_failed is not False or operation not in {"result.evaluate", "result.at_points"}:
        return None
    created: list[dict[str, Any]] = []
    for record in cleanup_records:
        if not isinstance(record, dict) or type(record.get("created")) is not bool:
            return None
        if record["created"] is True:
            if (record.get("removed") is not True
                    or record.get("verified_removed") is not True
                    or record.get("cleanup_failed") is not False):
                return None
            created.append(record)
    if not created:
        return None
    if operation == "result.at_points" and (
        len(created) != 1 or created[0].get("type_id") != "Interp"
    ):
        return None
    return tuple((record, (
        record.get("tag"), record.get("type_id"), record.get("created"),
        record.get("removed"), record.get("verified_removed"),
        record.get("cleanup_failed"),
    )) for record in created)


def _bind_result_binding_drift_proof(
    exc: BaseException,
    *,
    operation: str,
    cleanup_records: Sequence[Any],
    cleanup_failed: Any,
    attempt: Any,
) -> bool:
    """Bind the exact local drift only after first-UNKNOWN and cleanup checks."""
    if (type(exc) is not _ResultBindingDrift
            or getattr(exc, "_result_binding_drift_seal", None) is not _RESULT_BINDING_DRIFT_SEAL
            or getattr(exc, "_result_binding_drift_proof", None) is not None
            or attempt is None
            or getattr(attempt, "first_unknown", None) is not None):
        return False
    receipts = _result_binding_drift_receipts(
        operation, cleanup_records, cleanup_failed=cleanup_failed,
    )
    if receipts is None:
        return False
    from ._domain_outcome import current_witness

    exc._result_binding_drift_proof = _ResultBindingDriftProof(
        exception=exc, operation=operation, attempt=attempt, witness=current_witness(),
        receipts=receipts, seal=_RESULT_BINDING_DRIFT_PROOF_SEAL,
    )
    return True


def _consume_result_binding_drift_proof(exc: BaseException, *, operation: str, witness: Any) -> bool:
    """Consume a valid proof once; ordinary same-code exceptions never qualify."""
    if (type(exc) is not _ResultBindingDrift
            or getattr(exc, "_result_binding_drift_seal", None) is not _RESULT_BINDING_DRIFT_SEAL
            or exc.code != "NATIVE_RESULT_BINDING_DRIFT"
            or exc.stage != "post_dispatch"):
        return False
    proof = getattr(exc, "_result_binding_drift_proof", None)
    if (type(proof) is not _ResultBindingDriftProof
            or proof.seal is not _RESULT_BINDING_DRIFT_PROOF_SEAL
            or proof.exception is not exc
            or proof.operation != operation
            or witness is None or proof.witness is not witness
            or proof.consumed
            or getattr(proof.attempt, "first_unknown", None) is not None):
        return False
    current = _result_binding_drift_receipts(
        operation, [record for record, _snapshot in proof.receipts],
        cleanup_failed=False,
    )
    if current != proof.receipts:
        return False
    proof.consumed = True
    return True


def _require_result_binding_identity(
    current: Mapping[str, Any],
    expected: Mapping[str, Any],
    *,
    stage: str,
) -> None:
    """Refuse publication when the resolved source identity has drifted."""
    if current == expected:
        return
    details = {
        "stage": stage,
        "before": _result_identity_json_projection(expected),
        "after": _result_identity_json_projection(current),
        "native_read_completed": stage in {
            "after_native_read", "after_axisymmetric_measure_restore", "before_publish",
        },
        "publish_allowed": False,
    }
    if stage == "before_feature_create":
        raise PreWriteRefusal(
            "NATIVE_RESULT_BINDING_DRIFT",
            "upstream dataset chain or selected solution identity changed before creating the result feature",
            details={**details, "mutation_issued": False},
        )
    raise _ResultBindingDrift(
        "upstream dataset chain or selected solution identity changed around the native result read",
        details=details,
        seal=_RESULT_BINDING_DRIFT_SEAL,
    )


def _make_result_budget_guard(
    *,
    operation: str,
    feature_kind: str,
    expressions: Sequence[str],
    binding: Mapping[str, Any] | None,
    single_solution_count_observation: Mapping[str, Any] | None = None,
    count_only_pre_getdata_check: Any | None = None,
    point_count: int | None = None,
    max_elements: int = RESULT_NUMERIC_PAYLOAD_MAX_ELEMENTS,
    max_bytes: int = RESULT_NUMERIC_PAYLOAD_MAX_BYTES,
    include_coordinate_scalars: bool = False,
    records: list[dict[str, Any]] | None = None,
) -> Any:
    """Create a per-outer raw-array admission callback.

    Each outer read is planned independently, while the remaining limits are
    reduced after every successful read.  This keeps a later outer from
    exceeding a whole-request limit even though COMSOL's inner ``solnum`` axis
    is scoped to the selected outer.
    """
    consumed_elements = 0
    consumed_bytes = 0
    is_interp = feature_kind.strip().lower() in {"interp", "interpolation"}

    def _append(decision: dict[str, Any]) -> dict[str, Any]:
        if records is not None:
            records.append(decision)
        return decision

    def _guard(feature: Any, outer: int | None) -> Mapping[str, Any]:
        nonlocal consumed_elements, consumed_bytes

        outer_indices = list(binding.get("outer_indices") or []) if isinstance(binding, Mapping) else []
        inner_by_outer = binding.get("inner_indices_by_outer") if isinstance(binding, Mapping) else None
        binding_verified = bool(
            isinstance(binding, Mapping)
            and binding.get("pair_mapping_complete") is True
            and outer_indices
            and isinstance(inner_by_outer, Mapping)
        )
        inner_values: list[Any] = []
        if binding_verified and outer is not None:
            try:
                inner_values = list(inner_by_outer.get(int(outer), []))
            except (TypeError, ValueError):
                inner_values = []
            if not inner_values:
                binding_verified = False

        # A direct detached Stored/Eigenfrequency sequence or the exact
        # single-level attached Parametric/frequency sequence can prove a
        # singleton numeric allocation bound without proving any outer/inner
        # tuple mapping. This exception is count-only: no axis selectors or
        # FieldArray coordinates are synthesized from it.
        count_only_witness = _has_bounded_count_only_witness(single_solution_count_observation)
        if count_only_witness and callable(count_only_pre_getdata_check):
            count_only_pre_getdata_check()
        if not binding_verified and count_only_witness:
            planned_solution_count = single_solution_count_observation["numeric_solution_count"]
            solution_count_source = str(single_solution_count_observation.get("source"))
        elif binding_verified:
            planned_solution_count = len(inner_values)
            solution_count_source = "validated-SolutionBinding.outer/inner-pairs"
        else:
            decision = _budget_refusal(
                operation=operation,
                feature_kind=feature_kind,
                expression_count=len(expressions),
                inner_count=1,
                max_elements=max_elements,
                max_bytes=max_bytes,
                reason_code="SOLUTION_AXES_UNVERIFIED",
                reason="outer/inner counts must come from a complete SolutionBinding before getData",
                point_count=point_count or 1,
                point_count_verified=point_count is not None,
                point_count_source="validated-Interp-request-coordinates" if is_interp else None,
                solution_axes_verified=False,
                solution_axes_source=None,
            )
            raise ResultBudgetRefused(_append(decision))

        complex_components = 2 if _feature_complex_status(feature) else 1
        # isComplex() is itself a native read after the first count witness.
        # Recheck immediately before continuing toward getData, because the
        # complex-status getter can observe or trigger solver identity drift.
        if count_only_witness and callable(count_only_pre_getdata_check):
            count_only_pre_getdata_check()
        raw_point_count: int | None = None
        raw_point_source: str | None = None
        raw_bound_verified = False
        shape_witness: dict[str, Any] | None = None
        if is_interp:
            if isinstance(point_count, bool) or not isinstance(point_count, int) or point_count <= 0:
                decision = _budget_refusal(
                    operation=operation,
                    feature_kind=feature_kind,
                    expression_count=len(expressions),
                    inner_count=planned_solution_count,
                    max_elements=max_elements,
                    max_bytes=max_bytes,
                    reason_code="POINT_COUNT_UNVERIFIED",
                    reason="Interp point count must be a positive validated request count",
                    point_count=point_count or 1,
                    point_count_source=None,
                )
                raise ResultBudgetRefused(_append(decision))
            raw_point_source = "validated-Interp-request-coordinates"
        else:
            try:
                shape_witness = _feature_coordinates_shape(feature)
                raw_point_count = int(shape_witness["point_count"])
                raw_point_source = "native NumericalFeature.getCoordinatesShape()"
                raw_bound_verified = True
            except ExecutionContractError as exc:
                decision = _budget_refusal(
                    operation=operation,
                    feature_kind=feature_kind,
                    expression_count=len(expressions),
                    inner_count=planned_solution_count,
                    max_elements=max_elements,
                    max_bytes=max_bytes,
                    reason_code="RAW_POINT_SHAPE_UNAVAILABLE",
                    reason=str(exc),
                    point_count=1,
                    point_count_source=None,
                )
                raise ResultBudgetRefused(_append(decision)) from exc

        remaining_elements = max(1, max_elements - consumed_elements)
        remaining_bytes = max(1, max_bytes - consumed_bytes)
        decision = plan_result_budget(
            expression_count=len(expressions),
            point_count=raw_point_count if raw_point_count is not None else point_count,
            outer_count=1,
            inner_count=planned_solution_count,
            max_elements=remaining_elements,
            max_bytes=remaining_bytes,
            operation=operation,
            feature_kind=feature_kind,
            raw_getter="getData",
            raw_layout="expression,solnum,vertex",
            expression_count_verified=True,
            point_count_verified=True,
            solution_axes_verified=binding_verified,
            expression_source="validated-request-expressions",
            point_count_source=raw_point_source,
            # The planner's solution-axis witness is used as a numeric
            # allocation bound here. The separate fields below preserve
            # whether an outer/inner tuple mapping actually exists.
            solution_axes_source=solution_count_source if binding_verified else None,
            solution_count_bound_verified=count_only_witness,
            solution_count_source=solution_count_source if count_only_witness else None,
            raw_point_upper_bound=raw_point_count,
            raw_upper_bound_verified=raw_bound_verified,
            raw_upper_bound_source=raw_point_source if raw_bound_verified else None,
            complex_components=complex_components,
        )
        decision = _append(decision)
        decision["solution_axes_verification_scope"] = (
            (("numeric_count_only"
              if single_solution_count_observation["numeric_solution_count"] > 1
              else "numeric_singleton_count_only")
             if count_only_witness else "outer_inner_tuple_mapping")
        )
        decision["solution_axes_pair_mapping_complete"] = bool(binding_verified)
        decision["solution_count_observation"] = (
            dict(single_solution_count_observation) if count_only_witness else None
        )
        if shape_witness is not None:
            decision["raw_point_shape_witness"] = shape_witness
        if decision.get("status") != "PASS" or decision.get("allowed") is not True:
            raise ResultBudgetRefused(decision)
        computed = decision.get("computed") or {}
        if include_coordinate_scalars:
            # W21's strict field response contains both field samples and the
            # actual native coordinates. The shape-only Worker witness is
            # available before getData(), so include coordinate numbers in the
            # same hard cap before either large getter is called.
            coordinate_scalars = int(shape_witness["shape"][0]) * int(shape_witness["shape"][1])
            combined_elements = int(computed.get("elements", 0)) + coordinate_scalars
            combined_bytes = int(computed.get("bytes", 0)) + coordinate_scalars * 8
            if combined_elements > max_elements or combined_bytes > max_bytes:
                decision.update({
                    "status": "BLOCKED",
                    "allowed": False,
                    "publish_allowed": False,
                    "reason_code": "FIELD_READBACK_LIMIT_EXCEEDED",
                    "reason": "field values plus native coordinates exceed the strict W21 readback limit",
                    "computed": {
                        **dict(computed),
                        "coordinate_scalars": coordinate_scalars,
                        "combined_numeric_scalars": combined_elements,
                        "combined_numeric_bytes": combined_bytes,
                    },
                    "limits": {
                        "max_elements": max_elements,
                        "max_bytes": max_bytes,
                        "scope": "field_values_real_imag_plus_native_coordinates",
                    },
                })
                raise ResultBudgetRefused(decision)
            computed = {
                **dict(computed),
                "coordinate_scalars": coordinate_scalars,
                "combined_numeric_scalars": combined_elements,
                "combined_numeric_bytes": combined_bytes,
            }
            decision["computed"] = computed
        consumed_elements += int(computed.get("elements", 0))
        consumed_bytes += int(computed.get("bytes", 0))
        decision["request_progress"] = {
            "consumed_numeric_payload_elements": consumed_elements,
            "consumed_numeric_payload_bytes": consumed_bytes,
            "max_elements": max_elements,
            "max_bytes": max_bytes,
        }
        return decision

    return _guard


def _require_supported_evalpoint_expression_count(feature_kind: str | None, num_expressions: int | None) -> None:
    if feature_kind != "EvalPoint":
        return
    if type(num_expressions) is not int or num_expressions < 1:
        raise ExecutionContractError(
            "FIELD_ARRAY_SHAPE_MISMATCH",
            "EvalPoint requires a verified positive expression count",
        )


def _validate_standard_expression_rows(data: Any, *, num_expressions: int, label: str) -> int:
    """Validate the adapter-assumed expression rows and solution columns."""
    if type(num_expressions) is not int or num_expressions < 1:
        raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", f"{label} has no positive expression count")
    if not isinstance(data, Sequence) or isinstance(data, (str, bytes)):
        raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", f"{label} is not a row matrix")
    rows = list(data)
    if len(rows) != num_expressions:
        raise ExecutionContractError(
            "FIELD_ARRAY_SHAPE_MISMATCH",
            f"{label} returned {len(rows)} expression rows, expected {num_expressions}",
        )
    solution_count: int | None = None
    for expression_index, row in enumerate(rows):
        if not isinstance(row, Sequence) or isinstance(row, (str, bytes)) or not row:
            raise ExecutionContractError(
                "FIELD_ARRAY_SHAPE_MISMATCH",
                f"{label} expression row {expression_index} has no solution columns",
            )
        if solution_count is None:
            solution_count = len(row)
        elif len(row) != solution_count:
            raise ExecutionContractError(
                "FIELD_ARRAY_SHAPE_MISMATCH",
                f"{label} expression rows have inconsistent solution-column counts",
            )
    assert solution_count is not None
    return solution_count


def _normalise_evalpoint_components(
    real: Any,
    imag: Any,
    *,
    num_expressions: int,
) -> tuple[Any, Any, int]:
    """Convert one-expression EvalPoint ``[point][solution]`` data to adapter axes.

    COMSOL 6.4 documents one row per point and all solution-number values in
    each row. It does not document the expression/point row order for multiple
    expressions, so those reads are refused before this normalizer is reached.
    """
    _require_supported_evalpoint_expression_count("EvalPoint", num_expressions)
    if num_expressions != 1:
        raise ExecutionContractError(
            "API_UNSUPPORTED",
            "EvalPoint rows must be normalized from one independently bound expression at a time",
        )

    def _matrix(payload: Any, label: str, error_code: str) -> list[list[Any]]:
        if not isinstance(payload, Sequence) or isinstance(payload, (str, bytes)):
            raise ExecutionContractError(
                error_code,
                f"EvalPoint {label} data must be a two-dimensional point-row matrix",
            )
        matrix: list[list[Any]] = []
        solution_count: int | None = None
        for index, row in enumerate(payload):
            if not isinstance(row, Sequence) or isinstance(row, (str, bytes)):
                raise ExecutionContractError(
                    error_code,
                    f"EvalPoint {label} point row {index} is not a solution-column sequence",
                )
            values = list(row)
            if not values:
                raise ExecutionContractError(
                    error_code,
                    f"EvalPoint {label} point row {index} has no solution columns",
                )
            if solution_count is None:
                solution_count = len(values)
            elif len(values) != solution_count:
                raise ExecutionContractError(
                    error_code,
                    f"EvalPoint {label} point rows have inconsistent solution columns",
                )
            matrix.append(values)
        if not matrix:
            raise ExecutionContractError(error_code, f"EvalPoint {label} returned no point rows")
        return matrix

    columns = _matrix(real, "real", "FIELD_ARRAY_SHAPE_MISMATCH")
    solution_count = len(columns[0])
    point_count = len(columns)
    real_out = [[
        [columns[point_index][solution_index] for point_index in range(point_count)]
        for solution_index in range(solution_count)
    ]]

    imag_out = None
    if imag is not None:
        imag_columns = _matrix(imag, "imaginary", "COMPLEX_DATA_ERROR")
        if len(imag_columns) != point_count:
            raise ExecutionContractError("COMPLEX_DATA_ERROR", "EvalPoint imaginary point-row count differs from real data")
        if any(len(row) != solution_count for row in imag_columns):
            raise ExecutionContractError("COMPLEX_DATA_ERROR", "EvalPoint imaginary solution columns differ from real data")
        imag_out = [[
            [imag_columns[point_index][solution_index] for point_index in range(point_count)]
            for solution_index in range(solution_count)
        ]]
    return real_out, imag_out, point_count


def _point_reduce(data: Any, operation: str) -> Any:
    """Reduce the final point axis while retaining a singleton point axis."""
    if isinstance(data, Mapping):
        if set(data) >= {"real", "imag"}:
            # A mapping at this level is one already-reduced complex scalar.
            # Lists of such mappings are handled by the leaf branch below.
            return {"real": float(data["real"]), "imag": float(data["imag"])}
        raise ExecutionContractError("COMPLEX_DATA_ERROR", "complex point value lacks real/imag components")
    if isinstance(data, Sequence) and not isinstance(data, (str, bytes)):
        values = list(data)
        if not values:
            raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "point axis is empty")
        # A leaf here is the point axis.  Higher axes contain nested lists.
        if all(
            (isinstance(item, Mapping) and set(item) >= {"real", "imag"})
            or (not isinstance(item, (Sequence, Mapping)) and not isinstance(item, (str, bytes)))
            for item in values
        ):
            if any(isinstance(item, Mapping) for item in values):
                if not all(isinstance(item, Mapping) and set(item) >= {"real", "imag"} for item in values):
                    raise ExecutionContractError("COMPLEX_DATA_ERROR", "point axis mixes real and complex values")
                if operation in {"minimum", "maximum"}:
                    raise ExecutionContractError(
                        "COMPLEX_ORDER_UNDEFINED",
                        "complex point extrema require complex_mode=real or abs",
                    )
                real_values = [float(item["real"]) for item in values]
                imag_values = [float(item["imag"]) for item in values]
                if operation == "sum":
                    reduced = {"real": sum(real_values), "imag": sum(imag_values)}
                elif operation == "count":
                    reduced = {"real": float(len(values)), "imag": 0.0}
                else:
                    raise ExecutionContractError("API_UNSUPPORTED", f"unsupported complex point reduction {operation!r}")
                return [reduced]
            if any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in values):
                raise ExecutionContractError("INVALID_RESULT", "point values must be finite real numbers")
            numbers = [float(item) for item in values]
            if not all(math.isfinite(item) for item in numbers):
                raise ExecutionContractError("INVALID_RESULT", "point values must be finite")
            if operation == "sum":
                reduced = sum(numbers)
            elif operation == "minimum":
                reduced = min(numbers)
            elif operation == "maximum":
                reduced = max(numbers)
            elif operation == "count":
                reduced = float(len(numbers))
            else:
                raise ExecutionContractError("API_UNSUPPORTED", f"unsupported point reduction {operation!r}")
            return [reduced]
        return [_point_reduce(item, operation) for item in values]
    if isinstance(data, (int, float)) and not isinstance(data, bool):
        return [float(data)]
    raise ExecutionContractError("INVALID_RESULT", f"cannot reduce point data of type {type(data).__name__}")


def _strict_singleton_value(value: Any, *, label: str) -> Any:
    """Unwrap a result cell only when every remaining axis is singleton."""
    if isinstance(value, Mapping):
        if not {"real", "imag"}.issubset(set(value)):
            raise ExecutionContractError("COMPLEX_DATA_ERROR", f"{label} complex value lacks real/imag components")
        real = float(value["real"])
        imag = float(value["imag"])
        if not math.isfinite(real) or not math.isfinite(imag):
            raise ExecutionContractError("INVALID_RESULT", f"{label} is not finite")
        return {"real": real, "imag": imag}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        values = list(value)
        if len(values) != 1:
            raise ExecutionContractError(
                "FIELD_ARRAY_SHAPE_MISMATCH",
                f"{label} has a non-singleton axis of length {len(values)}",
            )
        return _strict_singleton_value(values[0], label=label)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExecutionContractError("INVALID_RESULT", f"{label} is not numeric")
    number = float(value)
    if not math.isfinite(number):
        raise ExecutionContractError("INVALID_RESULT", f"{label} is not finite")
    return number


def _numeric_literal(value: Any, *, unit: Any = None) -> str:
    """Format a finite scalar for an engine expression, retaining its unit."""
    if isinstance(value, Mapping):
        raise ExecutionContractError("COMPLEX_DATA_ERROR", "a complex value needs the complex center expression")
    number = float(value)
    if not math.isfinite(number):
        raise ExecutionContractError("INVALID_RESULT", "a centered mean is not finite")
    literal = format(number, ".17g")
    if unit not in (None, "", "1", "dimensionless"):
        literal = f"({literal}[{unit}])"
    return literal


def _centered_square_expression(
    expression: str,
    mean_value: Any,
    *,
    unit: Any = None,
    scalar_center_is_differential: bool = False,
) -> str:
    """Construct ``|f-mean|^2`` with an explicitly typed scalar center."""
    if isinstance(mean_value, Mapping):
        if not {"real", "imag"} <= set(mean_value):
            raise ExecutionContractError("COMPLEX_DATA_ERROR", "complex mean lacks real/imag components")
        real_literal = _numeric_literal(mean_value["real"], unit=unit)
        imag_literal = _numeric_literal(mean_value["imag"], unit=unit)
        if unit not in (None, "", "1", "dimensionless"):
            zero_literal = _numeric_literal(0.0, unit=unit)
            imag_literal = f"({imag_literal}-{zero_literal})"
        centered = (
            f"(real(({expression}))-{real_literal})"
            f"+i*(imag(({expression}))-{imag_literal})"
        )
    else:
        scalar_literal = _numeric_literal(mean_value, unit=unit)
        if (scalar_center_is_differential
                and unit not in (None, "", "1", "dimensionless")):
            zero_literal = _numeric_literal(0.0, unit=unit)
            scalar_literal = f"({scalar_literal}-{zero_literal})"
        centered = f"(({expression})-{scalar_literal})"
    return f"abs(({centered}))^2"


def _single_expression_cells(data: Any, *, num_expressions: int, label: str) -> list[Any]:
    """Read one scalar cell per expression from a selected numerical result."""
    rows = list(data) if isinstance(data, Sequence) and not isinstance(data, (str, bytes)) else [data]
    if len(rows) != num_expressions:
        raise ExecutionContractError(
            "FIELD_ARRAY_SHAPE_MISMATCH",
            f"{label} returned {len(rows)} expression rows, expected {num_expressions}",
        )
    return [
        _strict_singleton_value(row, label=f"{label}[expression={index}]")
        for index, row in enumerate(rows)
    ]


def _selected_inner_expression_cells(
    data: Any,
    *,
    inner_labels: Sequence[Any],
    inner: int,
    num_expressions: int,
    label: str,
) -> list[Any]:
    """Select one real inner solution from an outer-aware aggregate read.

    COMSOL's ``getReal(false, outer)`` still returns the complete inner axis;
    setting ``solnum`` on the feature does not guarantee that the getter
    shrinks it.  The only safe scalarisation is therefore to locate the
    requested actual inner label in the verified ``SolutionInfo`` axis and
    select that column explicitly.
    """
    labels = [int(value) for value in inner_labels]
    try:
        position = labels.index(int(inner))
    except (ValueError, TypeError) as exc:
        raise ExecutionContractError(
            "SOLUTION_AXIS_METADATA_UNAVAILABLE",
            f"inner solution {inner!r} is not present in the verified outer axis {labels!r}",
        ) from exc
    rows = list(data) if isinstance(data, Sequence) and not isinstance(data, (str, bytes)) else [data]
    if len(rows) != num_expressions:
        raise ExecutionContractError(
            "FIELD_ARRAY_SHAPE_MISMATCH",
            f"{label} returned {len(rows)} expression rows, expected {num_expressions}",
        )
    selected: list[Any] = []
    for expression_index, row in enumerate(rows):
        if isinstance(row, Sequence) and not isinstance(row, (str, bytes)):
            values = list(row)
            if len(values) != len(labels):
                raise ExecutionContractError(
                    "FIELD_ARRAY_SHAPE_MISMATCH",
                    f"{label}[expression={expression_index}] inner axis has length {len(values)}, expected {len(labels)}",
                )
            selected.append(_strict_singleton_value(
                values[position],
                label=f"{label}[expression={expression_index},inner={inner}]",
            ))
        elif len(labels) == 1:
            selected.append(_strict_singleton_value(
                row,
                label=f"{label}[expression={expression_index},inner={inner}]",
            ))
        else:
            raise ExecutionContractError(
                "FIELD_ARRAY_SHAPE_MISMATCH",
                f"{label}[expression={expression_index}] has no explicit inner axis",
            )
    return selected


_UNIT_READBACK_OBSERVATION_SCHEMA = "comsol-mcp.expression-unit-readback-observation/1"
_UNIT_READBACK_OBSERVATION_MAX_ITEMS = 64
_UNIT_READBACK_OBSERVATION_MAX_TEXT = 192
_UNIT_READBACK_OBSERVATION_SAFE_ERROR_CODES = frozenset({"API_UNSUPPORTED", "ENGINE_CALL_FAILED"})


def _unit_observation_type(value: Any) -> str:
    """Return a bounded type label without formatting an arbitrary value."""
    try:
        cls = type(value)
        module = type.__getattribute__(cls, "__module__")
        name = type.__getattribute__(cls, "__name__")
    except Exception:
        return "unknown"
    if type(module) is not str or type(name) is not str:
        return "unknown"
    label = f"{module}.{name}"
    return label[:96]


def _unit_observation_text(value: Any) -> dict[str, Any]:
    """Keep only short, printable native/request strings; never call repr/str."""
    if type(value) is not str:
        return {"kind": "unexpected_type", "type": _unit_observation_type(value)}
    if len(value) > _UNIT_READBACK_OBSERVATION_MAX_TEXT:
        return {"kind": "string", "value_status": "omitted_too_long", "length": len(value)}
    if any(not character.isprintable() for character in value):
        return {"kind": "string", "value_status": "omitted_non_printable", "length": len(value)}
    return {"kind": "string", "value": value}


def _unit_observation_value(value: Any) -> dict[str, Any]:
    if value is None:
        return {"kind": "null"}
    if type(value) is str:
        return _unit_observation_text(value)
    return {"kind": "unexpected_type", "type": _unit_observation_type(value)}


def _unit_observation_failure(exc: BaseException) -> dict[str, Any]:
    """Record exception class and a constrained code only; omit message/trace."""
    result: dict[str, Any] = {"type": _unit_observation_type(exc), "code": None}
    try:
        details = BaseException.__getattribute__(exc, "__dict__")
    except Exception:
        details = None
    if type(details) is dict:
        code = details.get("code")
        if type(code) is str and code in _UNIT_READBACK_OBSERVATION_SAFE_ERROR_CODES:
            result["code"] = code
    return result


def _unit_observation_request(
    value: Any, *, present: bool
) -> tuple[dict[str, Any], Sequence[Any] | None]:
    if not present:
        return {"kind": "absent"}, None
    if value is None:
        return {"kind": "null"}, None
    if type(value) is str:
        text = _unit_observation_text(value)
        return {"kind": "scalar_string", **{key: item for key, item in text.items() if key != "kind"}}, None
    if type(value) not in (list, tuple):
        return {"kind": "unexpected_type", "type": _unit_observation_type(value)}, None
    count = len(value)
    bounded = list(value[:_UNIT_READBACK_OBSERVATION_MAX_ITEMS])
    return ({
        "kind": "sequence",
        "count": count,
        "items": [_unit_observation_value(item) for item in bounded],
        "items_truncated": count > len(bounded),
    }, value)


def _build_unit_readback_observation(
    *,
    getter_attempts: list[dict[str, Any]],
    chosen_method: str | None,
    raw: Any,
    raw_returned: bool,
    raw_values: list[Any] | None,
    raw_shape: str,
    expressions: Sequence[str],
    feature_expressions: Sequence[str],
    requested_units: Any,
    requested_units_present: bool,
    setter_called: bool,
) -> dict[str, Any]:
    request_info, request_values = _unit_observation_request(
        requested_units, present=requested_units_present
    )
    raw_count = len(raw_values) if raw_values is not None else None
    sampled_raw = raw_values[:_UNIT_READBACK_OBSERVATION_MAX_ITEMS] if raw_values is not None else []
    request_count = len(request_values) if request_values is not None else 0
    row_count = max(len(expressions), len(feature_expressions), request_count)
    row_limit = min(row_count, _UNIT_READBACK_OBSERVATION_MAX_ITEMS)
    duplicate_counts: dict[str, int] = {}
    rows: list[dict[str, Any]] = []
    for index in range(row_limit):
        requested_expression = expressions[index] if index < len(expressions) else None
        feature_expression = feature_expressions[index] if index < len(feature_expressions) else None
        occurrence = None
        duplicate_name = False
        if type(requested_expression) is str:
            occurrence = duplicate_counts.get(requested_expression, 0) + 1
            duplicate_counts[requested_expression] = occurrence
            duplicate_name = occurrence > 1
        if raw_values is None:
            raw_index = None
        elif raw_count == 1 and len(feature_expressions) > 1:
            raw_index = 0
        elif raw_count == len(feature_expressions) and index < raw_count:
            raw_index = index
        else:
            raw_index = None
        row: dict[str, Any] = {
            "index": index,
            "requested_expression": _unit_observation_text(requested_expression)
                if requested_expression is not None else {"kind": "not_present"},
            "feature_expression": _unit_observation_text(feature_expression)
                if feature_expression is not None else {"kind": "not_present"},
            "requested_expression_occurrence": occurrence,
            "duplicate_requested_expression_name": duplicate_name,
            "requested_unit": (
                _unit_observation_value(request_values[index])
                if request_values is not None and index < len(request_values)
                else {"kind": "not_present"}
            ),
            "native_property_value_index": raw_index,
        }
        if raw_index is not None and raw_index < len(sampled_raw):
            row["native_property_value"] = _unit_observation_value(sampled_raw[raw_index])
        elif raw_index is not None:
            row["native_property_value"] = {"kind": "omitted_by_observation_bound"}
        else:
            row["native_property_value"] = {"kind": "unmapped"}
        rows.append(row)

    getter_return_status = (
        "RETURNED" if raw_returned else "FAILED_OR_UNAVAILABLE"
    )
    if not raw_returned:
        property_status = "UNVERIFIED_GETTER_FAILED"
    elif raw is None:
        property_status = "OBSERVED_NATIVE_PROPERTY_NULL"
    elif raw_shape == "unexpected_type":
        property_status = "UNVERIFIED_UNEXPECTED_RETURN_TYPE"
    else:
        property_status = "OBSERVED_NATIVE_PROPERTY_VALUE"
    raw_items = [_unit_observation_value(item) for item in sampled_raw]
    unknown_raw_items = any(item.get("kind") in {"null", "unexpected_type"}
                            or (item.get("kind") == "string" and item.get("value") == "")
                            for item in raw_items)
    if not raw_returned:
        mapping_status = "UNVERIFIED_GETTER_FAILED"
    elif row_count > _UNIT_READBACK_OBSERVATION_MAX_ITEMS or len(sampled_raw) < len(raw_values or []):
        mapping_status = "UNVERIFIED_OBSERVATION_TRUNCATED"
    elif len(expressions) != len(feature_expressions):
        mapping_status = "UNVERIFIED_REQUEST_FEATURE_EXPRESSION_SHAPE"
    elif raw_shape == "null":
        mapping_status = "UNVERIFIED_RAW_NULL"
    elif raw_shape == "unexpected_type":
        mapping_status = "UNVERIFIED_RAW_TYPE"
    elif raw_count == len(feature_expressions):
        mapping_status = (
            "UNVERIFIED_POSITIONAL_SHAPE_HAS_NULL_EMPTY_OR_UNEXPECTED_ITEMS"
            if unknown_raw_items else "OBSERVED_POSITIONAL_SHAPE_MATCH"
        )
    elif raw_count == 1 and len(feature_expressions) > 1:
        mapping_status = (
            "UNVERIFIED_LEGACY_SINGLETON_BROADCAST_ITEM"
            if unknown_raw_items else "OBSERVED_LEGACY_SINGLETON_BROADCAST"
        )
    else:
        mapping_status = "UNVERIFIED_LENGTH_MISMATCH"

    raw_record: dict[str, Any] = {"shape": raw_shape, "count": raw_count, "items": raw_items}
    if raw_shape == "unexpected_type" and raw_returned:
        raw_record["type"] = _unit_observation_type(raw)
    if raw_shape == "string" and raw_returned:
        raw_record["scalar"] = _unit_observation_value(raw)
    return {
        "schema": _UNIT_READBACK_OBSERVATION_SCHEMA,
        "property_observation_status": property_status,
        "getter_return_status": getter_return_status,
        "scope": "actual native numerical-feature unit property read after native numeric readback and before Python complex transformation/statistics",
        "effective_expression_scope": "rows describe the original request and the effective expressions set on this feature at the same positions; positional shape is descriptive, not a claim of COMSOL unit semantics",
        "requested_spec_units": request_info,
        "python_setter_call_shape": (
            "_call(feature, 'set', 'unit', spec['units']) with the original supplied Python value; result_evaluate does not validate or normalize spec.units"
            if setter_called else "not_called_by_existing_result_evaluate_path"
        ),
        "multi_expression_eval_setter_semantics": (
            "UNVERIFIED" if len(expressions) > 1 and setter_called else "NOT_ESTABLISHED"
        ),
        "getter_attempts": getter_attempts,
        "chosen_getter": chosen_method,
        "raw_property": raw_record,
        "mapping_status": mapping_status,
        "expression_rows": rows,
        "rows_truncated": row_count > row_limit,
        "native_unit_conversion": "UNVERIFIED",
        "physical_dimensionality": "UNVERIFIED",
        "phase_output_unit_semantics": "UNVERIFIED; this read is not a claim that phase is calculated in radians",
    }


def _feature_units_and_observation(
    feature: Any,
    expressions: Sequence[str],
    *,
    feature_expressions: Sequence[str] | None = None,
    requested_units: Any = None,
    requested_units_present: bool = False,
    setter_called: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read the existing unit property once and retain bounded raw evidence."""
    getter_attempts: list[dict[str, Any]] = []
    raw: Any = None
    raw_returned = False
    chosen_method: str | None = None
    try:
        raw = _call(feature, "getStringArray", "unit")
        raw_returned = True
        chosen_method = "getStringArray"
        getter_attempts.append({"method": chosen_method, "outcome": "returned"})
    except Exception as exc:
        getter_attempts.append({"method": "getStringArray", "outcome": "failed",
                                "failure": _unit_observation_failure(exc)})
        try:
            raw = _call(feature, "getString", "unit")
            raw_returned = True
            chosen_method = "getString"
            getter_attempts.append({"method": chosen_method, "outcome": "returned"})
        except Exception as fallback_exc:
            getter_attempts.append({"method": "getString", "outcome": "failed",
                                    "failure": _unit_observation_failure(fallback_exc)})
            observation = _build_unit_readback_observation(
                getter_attempts=getter_attempts, chosen_method=None, raw=None,
                raw_returned=False, raw_values=None, raw_shape="unavailable",
                expressions=expressions,
                feature_expressions=feature_expressions if feature_expressions is not None else expressions,
                requested_units=requested_units,
                requested_units_present=requested_units_present,
                setter_called=setter_called,
            )
            return {}, observation

    if isinstance(raw, str):
        raw_shape = "string"
        raw_values = [raw]
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, str)):
        raw_shape = "sequence"
        raw_values = list(raw)
    else:
        raw_shape = "null" if raw is None else "unexpected_type"
        observation = _build_unit_readback_observation(
            getter_attempts=getter_attempts, chosen_method=chosen_method, raw=raw,
            raw_returned=raw_returned, raw_values=None, raw_shape=raw_shape,
            expressions=expressions,
            feature_expressions=feature_expressions if feature_expressions is not None else expressions,
            requested_units=requested_units,
            requested_units_present=requested_units_present,
            setter_called=setter_called,
        )
        return {}, observation

    if len(raw_values) == 1 and len(expressions) > 1:
        values = raw_values * len(expressions)
    else:
        values = raw_values
    if len(values) != len(expressions):
        legacy_map = {str(expression): None for expression in expressions}
    else:
        legacy_map = {
            str(expression): (None if value is None or value == "" else str(value))
            for expression, value in zip(expressions, values)
        }
    feature_expression_list = feature_expressions if feature_expressions is not None else expressions
    observation = _build_unit_readback_observation(
        getter_attempts=getter_attempts, chosen_method=chosen_method, raw=raw,
        raw_returned=raw_returned, raw_values=raw_values, raw_shape=raw_shape,
        expressions=expressions, feature_expressions=feature_expression_list,
        requested_units=requested_units,
        requested_units_present=requested_units_present,
        setter_called=setter_called,
    )
    return legacy_map, observation


def _feature_units(feature: Any, expressions: Sequence[str]) -> dict[str, Any]:
    """Read expression units when the numerical feature publishes them."""
    raw: Any = None
    try:
        raw = _call(feature, "getStringArray", "unit")
    except Exception:
        try:
            raw = _call(feature, "getString", "unit")
        except Exception:
            return {}
    if isinstance(raw, str):
        values = [raw]
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, str)):
        values = list(raw)
    else:
        return {}
    if len(values) == 1 and len(expressions) > 1:
        values = values * len(expressions)
    if len(values) != len(expressions):
        return {str(expression): None for expression in expressions}
    return {
        str(expression): (None if value is None or value == "" else str(value))
        for expression, value in zip(expressions, values)
    }


def _global_parameter_context_unit_readback(model: Any, expression: str) -> dict[str, Any]:
    """Report that no global-context unit probe is used by this adapter.

    The fixed private conversion path uses actual numerical-feature unit
    readbacks plus ParamBase.evaluate(String,String); evaluateUnit is not part
    of that typed capability and is not dispatched here.
    """
    return {
        "status": "UNAVAILABLE",
        "unit": None,
        "expression": expression,
        # Keep the established evidence schema consumed by the strict metric
        # validator. status=UNAVAILABLE and unavailable_reason state that this
        # diagnostic getter was not invoked by the fixed typed conversion path.
        "source": "Model.param().evaluateUnit(expression)",
        "scope": "global_parameter_context",
        "unavailable_reason": "evaluateUnit_is_not_in_the_fixed_typed_read_chain",
    }


_STRICT_WEIGHT_INTEGRATION_ORDER = 4


def _verify_weight_minimum_integration_order(feature: Any) -> int:
    try:
        properties = {str(item) for item in _call(feature, "properties")}
    except Exception as exc:
        raise ExecutionContractError("WEIGHT_SAMPLING_UNAVAILABLE", "native minimum property inventory is unavailable") from exc
    if "intorder" not in properties:
        raise ExecutionContractError("WEIGHT_SAMPLING_UNAVAILABLE", "native minimum feature does not expose intorder")
    _call(feature, "set", "intorder", _STRICT_WEIGHT_INTEGRATION_ORDER)
    try:
        observed = _call(feature, "getInt", "intorder")
    except Exception as exc:
        raise ExecutionContractError("WEIGHT_SAMPLING_UNAVAILABLE", "native minimum integration order could not be read back") from exc
    if isinstance(observed, bool) or not isinstance(observed, int) or observed != _STRICT_WEIGHT_INTEGRATION_ORDER:
        raise ExecutionContractError("WEIGHT_SAMPLING_MISMATCH", "native minimum integration order differs from the declared rule")
    return observed


def _verify_weight_integral_rule(feature: Any, *, role: str) -> dict[str, Any]:
    try:
        properties = {str(item) for item in _call(feature, "properties")}
    except Exception as exc:
        raise ExecutionContractError("WEIGHT_SAMPLING_UNAVAILABLE", f"native {role} integral property inventory is unavailable") from exc
    required = {"method", "intorderactive", "intorder"}
    if not required <= properties:
        raise ExecutionContractError("WEIGHT_SAMPLING_UNAVAILABLE", f"native {role} integral does not expose the required integration-rule properties")
    _call(feature, "set", "method", "integration")
    _call(feature, "set", "intorderactive", "on")
    _call(feature, "set", "intorder", _STRICT_WEIGHT_INTEGRATION_ORDER)
    try:
        method = _call(feature, "getString", "method")
        active = _call(feature, "getString", "intorderactive")
        order = _call(feature, "getInt", "intorder")
    except Exception as exc:
        raise ExecutionContractError("WEIGHT_SAMPLING_UNAVAILABLE", f"native {role} integral rule could not be read back") from exc
    if (method != "integration" or active != "on" or isinstance(order, bool)
            or not isinstance(order, int) or order != _STRICT_WEIGHT_INTEGRATION_ORDER):
        raise ExecutionContractError("WEIGHT_SAMPLING_MISMATCH", f"native {role} integral rule did not retain the declared integration method and order")
    return {
        "source": "native_numerical_feature_property_set_and_readback",
        "method": method,
        "intorderactive": active,
        "intorder": order,
    }


def _solution_tuple_scalar_values(
    values: Any,
    binding: Mapping[str, Any],
    *,
    label: str,
) -> dict[tuple[int, int, int], float]:
    """Bind a canonical single-expression FieldArray payload to SolutionInfo tuples."""
    outer_labels = list(binding.get("outer_indices") or [])
    inner_by_outer = binding.get("inner_indices_by_outer") or {}
    pairs = binding.get("solnum_pairs") or []
    expression_rows = list(values) if isinstance(values, Sequence) and not isinstance(values, (str, bytes)) else [values]
    if len(expression_rows) != 1 or not outer_labels or not pairs:
        raise ExecutionContractError("SOLUTION_AXIS_METADATA_UNAVAILABLE", f"{label} has no exact single-expression solution binding")
    outer_rows = list(expression_rows[0]) if isinstance(expression_rows[0], Sequence) and not isinstance(expression_rows[0], (str, bytes)) else [expression_rows[0]]
    if len(outer_rows) != len(outer_labels):
        raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", f"{label} outer axis differs from SolutionInfo")
    output: dict[tuple[int, int, int], float] = {}
    for pair in pairs:
        if not isinstance(pair, Mapping):
            raise ExecutionContractError("SOLUTION_AXIS_METADATA_UNAVAILABLE", f"{label} solution tuple is malformed")
        outer, inner, solnum = pair.get("outer"), pair.get("inner"), pair.get("solnum")
        if any(isinstance(value, bool) or not isinstance(value, int) or value < 1 for value in (outer, inner, solnum)):
            raise ExecutionContractError("SOLUTION_AXIS_METADATA_UNAVAILABLE", f"{label} solution tuple is malformed")
        key = (outer, inner, solnum)
        if key in output or outer not in outer_labels:
            raise ExecutionContractError("SOLUTION_AXIS_METADATA_UNAVAILABLE", f"{label} solution tuples are duplicated or unbound")
        outer_position = outer_labels.index(outer)
        inner_labels = list(inner_by_outer.get(outer, []))
        if inner not in inner_labels:
            raise ExecutionContractError("SOLUTION_AXIS_METADATA_UNAVAILABLE", f"{label} inner tuple is not in the exact outer axis")
        inner_rows = list(outer_rows[outer_position]) if isinstance(outer_rows[outer_position], Sequence) and not isinstance(outer_rows[outer_position], (str, bytes)) else [outer_rows[outer_position]]
        if len(inner_rows) != len(inner_labels):
            raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", f"{label} inner axis differs from SolutionInfo")
        cell = inner_rows[inner_labels.index(inner)]
        point_values = list(cell) if isinstance(cell, Sequence) and not isinstance(cell, (str, bytes)) else [cell]
        if len(point_values) != 1:
            raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", f"{label} must contain exactly one scalar per solution tuple")
        value = point_values[0]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise ExecutionContractError("INVALID_RESULT", f"{label} contains a non-finite or non-real tuple value")
        output[key] = float(value)
    if len(output) != len(pairs):
        raise ExecutionContractError("SOLUTION_AXIS_METADATA_UNAVAILABLE", f"{label} does not cover every SolutionInfo tuple")
    return output


def _field_array_context(
    binding: Mapping[str, Any],
    expressions: Sequence[str],
    *,
    expression_units: Mapping[str, Any] | None = None,
    length_unit: Any = None,
    point_count: int = 1,
    point_coordinates: Any = None,
    point_coordinate_source: str | None = None,
    native_default_unit_expressions: Sequence[str] = (),
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Build JSON-safe FieldArray coordinates, units, and source metadata.

    SolutionInfo's parameter metadata belongs to each ``(outer, inner)``
    pair.  It therefore cannot be represented by inventing a fifth numeric
    axis.  The canonical four axes remain rectangular while the pair records
    are published in ``coords.parameters`` and ``metadata.solution_pairs``.
    """
    expressions_list = [str(item) for item in expressions]
    outer_indices = [int(item) for item in (binding.get("outer_indices") or [])]
    inner_indices = [int(item) for item in (binding.get("inner_indices") or [])]
    names_by_pair = binding.get("parameter_names_by_pair") or {}
    values_by_pair = binding.get("parameter_values_by_pair") or {}
    units_by_pair = binding.get("parameter_units_by_pair") or {}
    pair_records: list[dict[str, Any]] = []
    time_values: list[Any] = []
    frequency_values: list[Any] = []
    has_time_parameter = False
    has_frequency_parameter = False
    time_unit: Any = None
    frequency_unit: Any = None
    for pair in binding.get("solnum_pairs") or []:
        outer = int(pair["outer"])
        inner = int(pair["inner"])
        key = (outer, inner)
        names = [str(name) for name in (names_by_pair.get(key) or [])]
        values = list(values_by_pair.get(key) or [])
        raw_units = list(units_by_pair.get(key) or [])
        parameter_values: dict[str, Any] = {}
        parameter_units: dict[str, Any] = {}
        pair_time_value: Any = None
        pair_frequency_value: Any = None
        for index, name in enumerate(names):
            if not name.strip():
                continue
            parameter_values[name] = values[index] if index < len(values) else None
            unit = raw_units[index] if index < len(raw_units) else None
            parameter_units[name] = None if unit in (None, "") else str(unit)
            lower = name.lower()
            if name == "t" or lower == "time":
                has_time_parameter = True
                pair_time_value = parameter_values[name]
                if time_unit is None:
                    time_unit = parameter_units[name]
            if name == "f" or lower in {"freq", "frequency"}:
                has_frequency_parameter = True
                pair_frequency_value = parameter_values[name]
                if frequency_unit is None:
                    frequency_unit = parameter_units[name]
        # Keep these derived coordinate lists in the same order as
        # solnum_pairs. A pair without a time/frequency parameter still
        # occupies a solution position and must not shift later values.
        time_values.append(pair_time_value)
        frequency_values.append(pair_frequency_value)
        pair_records.append({
            "outer": outer,
            "inner": inner,
            "solnum": int(pair.get("solnum", inner)),
            "parameters": parameter_values,
            "parameter_units": parameter_units,
        })

    coords: dict[str, Any] = {
        "expression": expressions_list,
        "outer": outer_indices,
        "inner": inner_indices,
        "point": list(range(1, int(point_count) + 1)),
        # These are metadata coordinate columns over the pair records, not
        # additional data axes.  Keeping them explicit prevents callers from
        # mistaking a parameter sweep for a globally enumerated solnum axis.
        "parameters": [record["parameters"] for record in pair_records],
        "params": [record["parameters"] for record in pair_records],
    }
    if has_time_parameter:
        coords["time"] = time_values
    if has_frequency_parameter:
        coords["frequency"] = frequency_values
    if point_coordinates is not None:
        # FieldArray coordinates use one record per point, with the spatial
        # components inside that record.  The COMSOL setter/readback API uses
        # the opposite ``[dimension][point]`` matrix, so callers must transpose
        # that engine-facing representation before publishing it here.
        coords["spatial"] = point_coordinates

    native_default_unit_names = {str(name) for name in native_default_unit_expressions}
    expression_unit_map = {
        str(name): (None if value is None or (value == "" and str(name) not in native_default_unit_names) else str(value))
        for name, value in (expression_units or {}).items()
    }
    units: dict[str, Any] = {
        "expression": expression_unit_map,
        "outer": "index",
        "inner": "index",
        "point": length_unit,
        "parameters": {
            name: unit
            for record in pair_records
            for name, unit in record["parameter_units"].items()
            if unit is not None
        },
    }
    if has_time_parameter:
        units["time"] = time_unit
    if has_frequency_parameter:
        units["frequency"] = frequency_unit
    metadata = {
        "binding_source": binding.get("binding_source"),
        "pair_mapping_complete": bool(binding.get("pair_mapping_complete")),
        "solution_pairs": pair_records,
        "parameter_names": list(binding.get("parameter_names") or []),
        "expression_units": expression_unit_map,
        "unit_readback_status": "VERIFIED" if expression_unit_map and all(value not in (None, "") for value in expression_unit_map.values()) else "UNVERIFIED",
        "point_coordinate_source": point_coordinate_source or (
            "request" if point_coordinates is not None else "numerical-feature"
        ),
    }
    if has_time_parameter:
        metadata["time_unit"] = time_unit
    if has_frequency_parameter:
        metadata["frequency_unit"] = frequency_unit
    return coords, units, metadata


def validate_native_default_unit_requests(expressions: Any, requested_units: Any) -> None:
    """Validate native-default requests independently of expression names.

    A literal empty unit asks the same numerical feature for its native
    default. COMSOL resolves the task expression; it is not a dimensionless
    declaration. The actual expression/unit property arrays are still read
    back before and after evaluation, and a returned empty unit remains
    unverified unit metadata. Recipe-specific expression rules belong to the
    recipe, not this common evaluation path.
    """
    if (not isinstance(requested_units, Sequence)
            or isinstance(requested_units, (str, bytes, Mapping))
            or not any(unit == "" for unit in requested_units)):
        return
    expression_list = require_string_array(expressions, "spec.expressions")
    if len(requested_units) != len(expression_list):
        raise ExecutionContractError("INVALID_REQUEST", "spec.units must have exactly one unit per expression")
    if any(not isinstance(unit, str) or (unit != "" and not unit.strip()) for unit in requested_units):
        raise ExecutionContractError(
            "INVALID_REQUEST",
            "spec.units must contain exact empty strings or nonempty unit strings",
        )


def _require_result_axes(binding: Mapping[str, Any], solution_spec: Mapping[str, Any]) -> None:
    """One rectangular field needs the same ordered inner labels for every outer."""
    inner = binding["inner_indices"]
    if (len(set(inner)) != len(inner)
            or any(binding["inner_indices_by_outer"].get(outer) != inner for outer in binding["outer_indices"])):
        raise PreWriteRefusal(
            "SOLUTION_AXIS_METADATA_UNAVAILABLE",
            "the native solution pairs do not share one ordered, unique inner axis",
            details={"mutation_issued": False},
        )
    # FieldArray also supports positional offsets. A numeric SolutionSpec
    # names an actual solution label, even for a non-contiguous axis.
    for axis in ("outer", "inner"):
        requested = solution_spec.get(axis)
        if requested is None or isinstance(requested, str):
            continue
        labels = set(binding[f"{axis}_indices"])
        for label in (requested if isinstance(requested, Sequence) else [requested]):
            if type(label) is int and label not in labels:
                raise PreWriteRefusal(
                    "INVALID_REQUEST", f"{axis} index {label} out of range for the bound solution axis",
                    details={"mutation_issued": False},
                )


def _select_result_field(field: Any, selectors: Mapping[str, Any]) -> Any:
    """Slice pair metadata in exactly the order of the selected numeric axes."""
    selected = field.select(**selectors)
    pairs = selected.metadata.get("solution_pairs")
    if pairs is not None:
        positions = {(pair["outer"], pair["inner"]): i for i, pair in enumerate(pairs)}
        indices = [positions[outer, inner] for outer in selected.coords["outer"]
                   for inner in selected.coords["inner"]]
        selected.metadata["solution_pairs"] = [pairs[i] for i in indices]
        for name in ("parameters", "params", "time", "frequency"):
            if name in selected.coords:
                selected.coords[name] = [selected.coords[name][i] for i in indices]
    return selected


def _field_array_with_values(
    template: Any,
    values: Any,
    *,
    is_complex: bool | None,
    selectors: Mapping[str, Any] | None = None,
) -> Any:
    """Rebuild a typed field from final values, then apply solution selectors.

    ``result.evaluate`` keeps the raw FieldArray as an axis/metadata template,
    while aggregate branches replace its values with mean, variance, or RMS
    data.  Reusing ``template.select`` would select the stale raw values and
    overwrite those statistics.  This helper makes the ordering explicit and
    keeps the four axes and their metadata attached to the final calculation.
    """
    from ._solution_binding import FieldArray

    result = FieldArray(
        values,
        axes=template.axes,
        coords=template.coords,
        units=template.units,
        metadata=template.metadata,
        is_complex=is_complex,
    )
    if selectors:
        result = _select_result_field(result, selectors)
    return result


def _field_array_is_complex(
    engine_is_complex: bool | None,
    complex_mode: str,
    aggregate: str = "none",
) -> bool:
    """Describe the published FieldArray value type, separate from raw status."""
    if engine_is_complex is not True or complex_mode != "preserve":
        return False
    # Population standard deviation and RMS are real by definition after the
    # modulus-square integration, even when the source field is complex.
    return aggregate not in {"std", "rms"}


def _legacy_aggregate_public_values(
    values: Any,
    *,
    feature_kind: str,
    aggregate: str,
    layout: str,
    entity_dimension: int,
) -> Any:
    """Retain the public singleton point axis for scalar spatial aggregates."""
    if (aggregate not in {"integral", "average", "minimum", "maximum", "std", "rms"}
            or feature_kind in _API_ONLY_NUMERICAL_TYPES or feature_kind == "EvalPoint"
            or entity_dimension < 1 or layout != "expression,solnum"):
        return values
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes, Mapping)):
        raise ExecutionContractError(
            "FIELD_ARRAY_SHAPE_MISMATCH",
            "scalar spatial aggregate has no expression axis for legacy result shaping",
        )
    output: list[list[list[Any]]] = []
    for expression_index, expression_row in enumerate(values):
        if not isinstance(expression_row, Sequence) or isinstance(expression_row, (str, bytes, Mapping)):
            raise ExecutionContractError(
                "FIELD_ARRAY_SHAPE_MISMATCH",
                f"scalar spatial aggregate expression {expression_index} has no solution axis",
            )
        point_rows: list[list[Any]] = []
        for solution_value in expression_row:
            if isinstance(solution_value, Sequence) and not isinstance(solution_value, (str, bytes, Mapping)):
                if len(solution_value) != 1:
                    raise ExecutionContractError(
                        "FIELD_ARRAY_SHAPE_MISMATCH",
                        "scalar spatial aggregate has an unexpected multi-value point axis",
                    )
                point_rows.append(list(solution_value))
            else:
                point_rows.append([solution_value])
        output.append(point_rows)
    return output


def _axisymmetric_measure_readback(feature: Any, *, role: str) -> dict[str, Any]:
    """Enable COMSOL's native axisymmetric measure and verify its readback.

    A geometry ``isAxisymmetric()`` flag alone does not prove that a numerical
    feature is integrating the revolved measure.  The operation is therefore
    refused when the native property cannot be set and read back as ``on``.
    """
    try:
        properties = {str(item) for item in _call(feature, "properties")}
    except Exception as exc:
        raise ExecutionContractError(
            "AXISYMMETRY_READBACK_UNAVAILABLE",
            f"{role} numerical feature properties could not be read",
        ) from exc
    property_name = next(
        (name for name in ("intvolume", "intsurface") if name in properties),
        None,
    )
    if property_name is None:
        raise ExecutionContractError(
            "AXISYMMETRY_READBACK_UNAVAILABLE",
            f"{role} numerical feature exposes neither intvolume nor intsurface",
        )
    try:
        _call(feature, "set", property_name, "on")
    except Exception as exc:
        raise ExecutionContractError(
            "AXISYMMETRY_READBACK_UNAVAILABLE",
            f"{role} could not enable native {property_name}=on",
        ) from exc
    try:
        readback = _call(feature, "getString", property_name)
    except Exception as exc:
        raise ExecutionContractError(
            "AXISYMMETRY_READBACK_UNAVAILABLE",
            f"{role} native {property_name} readback is unavailable",
        ) from exc
    enabled = (
        readback is True
        or str(readback).strip().lower() in {"on", "true", "1"}
    )
    if not enabled:
        raise ExecutionContractError(
            "AXISYMMETRY_READBACK_MISMATCH",
            f"{role} native {property_name} readback is {readback!r}, expected 'on'",
        )
    return {
        "role": role,
        "native_property": property_name,
        "requested_value": "on",
        "readback_value": readback,
        "readback_verified": True,
        "manual_radial_weighting": False,
        "source": "NumericalFeature.set + getString",
    }


def _length_scale_to_geometry(input_unit: str, geometry_unit: Any) -> float:
    """Convert an input coordinate magnitude into COMSOL geometry units."""
    factors = {
        "m": 1.0,
        "cm": 1.0e-2,
        "mm": 1.0e-3,
        "um": 1.0e-6,
        "µm": 1.0e-6,
        "nm": 1.0e-9,
    }
    source = str(input_unit).strip()
    target = str(geometry_unit or "").strip()
    if source not in factors:
        raise ExecutionContractError("API_UNSUPPORTED", f"coordinate_unit {input_unit!r} not supported")
    if target not in factors:
        raise ExecutionContractError(
            "AXIS_METADATA_UNAVAILABLE",
            f"geometry length unit {geometry_unit!r} is unavailable or unsupported",
        )
    return factors[source] / factors[target]


def _feature_point_count(data: Any, layout: str) -> int:
    """Read the point axis length from a documented numerical result layout."""
    if not layout.endswith("point"):
        return 1
    rows = list(data) if isinstance(data, Sequence) and not isinstance(data, (str, bytes)) else [data]
    if not rows:
        raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "numerical feature returned no expression rows")
    row = rows[0]
    if layout.startswith("expression,outer"):
        outer_rows = list(row) if isinstance(row, Sequence) and not isinstance(row, (str, bytes)) else [row]
        if not outer_rows:
            raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "numerical feature returned no outer rows")
        inner_rows = list(outer_rows[0]) if isinstance(outer_rows[0], Sequence) and not isinstance(outer_rows[0], (str, bytes)) else [outer_rows[0]]
        if not inner_rows:
            raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "numerical feature returned no inner rows")
        point_values = inner_rows[0]
    else:
        inner_rows = list(row) if isinstance(row, Sequence) and not isinstance(row, (str, bytes)) else [row]
        if not inner_rows:
            raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "numerical feature returned no solution rows")
        point_values = inner_rows[0]
    if not isinstance(point_values, Sequence) or isinstance(point_values, (str, bytes)):
        return 1
    return len(point_values)


def _result_solution_context(
    model: Any,
    solution_tag: Any,
    *,
    solution_node: Any | None = None,
    solution_info: Any | None = None,
) -> tuple[Any | None, Any | None]:
    """Resolve one solution node and reuse its single SolutionInfo handle."""
    from ._java_worker import RemoteJava

    remote_native = isinstance(model, RemoteJava) or isinstance(solution_node, RemoteJava)
    if not isinstance(solution_tag, str) or not solution_tag:
        return None, None
    try:
        if solution_node is None:
            sol_list = _call(model, "sol")
            if solution_tag not in tag_list(sol_list):
                raise ExecutionContractError("NODE_NOT_FOUND", f"solution {solution_tag!r} is not present in model.sol()")
            solution_node = _call(sol_list, "get", solution_tag)
        if solution_info is None:
            solution_info = _call(solution_node, "getSolutioninfo")
    except ExecutionContractError as exc:
        _raise_preserved_unknown_native_failure(exc)
        if exc.code in {"API_UNSUPPORTED", "NODE_NOT_FOUND"}:
            # These are optional absences only for concrete legacy adapters.
            # A RemoteJava proxy routes arbitrary attribute names dynamically,
            # so a failed Worker read must remain visible to the caller.
            if not remote_native:
                return None, None
        raise
    return solution_node, solution_info


def _result_solution_binding(
    model: Any,
    solution_tag: Any,
    *,
    _skip_empty_outer_tuple_diagnostic: bool = False,
    _empty_outer_singleton_witness: Any = None,
    _solution_node: Any | None = None,
    _solution_info: Any | None = None,
) -> dict[str, Any] | None:
    """Return a typed SolutionInfo binding using one caller-reusable handle."""
    if not isinstance(solution_tag, str) or not solution_tag:
        return None
    from ._solution_binding import SolutionBinding

    solution_node, info = _result_solution_context(
        model, solution_tag, solution_node=_solution_node, solution_info=_solution_info,
    )
    if solution_node is None or info is None:
        return None
    # Preserve the legacy adapter contract: a concrete fake without the
    # per-outer mapping method has no typed pair mapping.  Do not let the
    # SolutionBinding helper dispatch unrelated level/outer diagnostics first.
    # RemoteJava remains on its dynamic, strict Worker route.
    if _python_method_is_declared(info, "getSolnum") is False:
        return None
    dispatch_info = _fence_native_receiver(info)
    empty_outer_witness = _empty_outer_singleton_witness
    if callable(empty_outer_witness):
        callback = empty_outer_witness
        try:
            import inspect
            callback_parameters = inspect.signature(callback).parameters
        except (TypeError, ValueError):
            callback_parameters = {}
        if {"_solution_node", "_solution_info"} <= set(callback_parameters):
            def empty_outer_witness() -> Any:
                return callback(_solution_node=solution_node, _solution_info=info)

    from ._ephemeral_result_ticket import current_scope
    scope = current_scope()
    if scope is None:
        binding = SolutionBinding.resolve_solution_info(
            dispatch_info,
            _skip_empty_outer_tuple_diagnostic=_skip_empty_outer_tuple_diagnostic,
            _empty_outer_singleton_witness=empty_outer_witness,
        )
        _raise_solution_binding_unknown(binding)
        return binding
    with scope.supplemental_solution_info(info) as handled:
        # Witness getters are required-phase count/identity RPCs, not
        # supplemental SolutionInfo probes.
        binding = SolutionBinding.resolve_solution_info(
            dispatch_info,
            _skip_empty_outer_tuple_diagnostic=_skip_empty_outer_tuple_diagnostic,
        )
        handled.append(binding)
        _raise_solution_binding_unknown(binding)
        return binding


def _multi_source_join_details(dataset_binding: Any) -> dict[str, Any] | None:
    """Return verified Join edge names when both source references were read."""
    if not isinstance(dataset_binding, Mapping):
        return None
    dataset_tag = dataset_binding.get("dataset")
    provenance = dataset_binding.get("provenance")
    chain_types = provenance.get("dataset_chain_types") if isinstance(provenance, Mapping) else None
    join_tags = {
        row.get("tag") for row in chain_types
        if isinstance(row, Mapping) and row.get("type") == "Join"
        and isinstance(row.get("tag"), str) and row.get("tag")
    } if isinstance(chain_types, Sequence) and not isinstance(chain_types, (str, bytes)) else set()
    if dataset_binding.get("dataset_type") == "Join" and isinstance(dataset_tag, str) and dataset_tag:
        join_tags.add(dataset_tag)

    edges = dataset_binding.get("dataset_edges")
    source_properties_by_join: dict[str, list[str]] = {}
    if isinstance(edges, Sequence) and not isinstance(edges, (str, bytes)):
        for join_tag in join_tags:
            properties = {
                edge.get("property") for edge in edges
                if isinstance(edge, Mapping)
                and edge.get("from") == join_tag
                and edge.get("property") in {"data", "data2"}
                and isinstance(edge.get("to"), str) and edge.get("to")
            }
            if properties == {"data", "data2"}:
                source_properties_by_join[join_tag] = sorted(properties)
    if not source_properties_by_join:
        return None
    return {
        "dataset": dataset_tag,
        "dataset_type": dataset_binding.get("dataset_type"),
        "join_tags": sorted(source_properties_by_join),
        "source_properties_by_join": source_properties_by_join,
    }


def _refuse_unmapped_multi_source_join(
    dataset_binding: Any,
    *,
    pair_mapping_complete: bool,
) -> None:
    """Refuse result reads through a multi-source Join without exact axes."""
    if pair_mapping_complete:
        return
    join_details = _multi_source_join_details(dataset_binding)
    if join_details is None:
        return
    raise PreWriteRefusal(
        "SOLUTION_AXIS_METADATA_UNAVAILABLE",
        "a multi-source Join requires verified solution-axis metadata before result evaluation",
        details={
            **join_details,
            "mutation_issued": False,
            "getdata_called": False,
            "publish_allowed": False,
        },
    )


def _raise_dataset_binding_unknown(dataset_binding: Any) -> None:
    """Keep structured Worker UNKNOWN fail-closed if it is returned as data."""
    if not isinstance(dataset_binding, Mapping):
        return
    read_errors = dataset_binding.get("read_errors")
    read_errors = read_errors if isinstance(read_errors, (list, tuple)) else []
    candidates = [dataset_binding.get("error"), *read_errors,
                  {"status": dataset_binding.get("status")}]
    unknown_error = next((
        error for error in candidates
        if isinstance(error, Mapping) and _result_binding_error_unknown(error)
    ), None)
    if unknown_error is None:
        return
    error = ExecutionContractError(
        "EXECUTION_STATE_UNKNOWN",
        "dataset binding contains an unresolved Worker read",
        stage="post_dispatch",
        details={
            "dataset_binding": _result_identity_json_projection(dataset_binding),
            "worker_error": _result_identity_json_projection(unknown_error),
            "execution_state_unknown": True,
        },
    )
    attempt = _active_unknown_dispatch_attempt()
    if attempt is not None:
        attempt.latch(error, dataset_binding, "dataset_binding", ())
    raise error


def _refuse_incompatible_multi_source_join_solutions(
    dataset_binding: Any,
    join_details: Mapping[str, Any] | None,
) -> None:
    """Report unavailable axes only for a Join proven to have distinct sources."""
    if (join_details is None or not isinstance(dataset_binding, Mapping)
            or dataset_binding.get("binding_complete") is not False):
        return
    read_errors = dataset_binding.get("read_errors")
    read_errors = read_errors if isinstance(read_errors, (list, tuple)) else []
    candidates = [dataset_binding.get("error"), *read_errors]
    join_paths = {f"dataset:{tag}" for tag in join_details.get("join_tags", [])
                  if isinstance(tag, str)}
    incompatible_solutions = any(
        isinstance(error, Mapping)
        and error.get("code") == "INCOMPATIBLE_DATASET_BINDING"
        and isinstance(error.get("path"), str)
        and error["path"] in join_paths
        and isinstance(error.get("message"), str)
        and "references incompatible solutions" in error["message"]
        for error in candidates
    )
    if not incompatible_solutions:
        return
    raise PreWriteRefusal(
        "SOLUTION_AXIS_METADATA_UNAVAILABLE",
        "a multi-source Join with incompatible source solutions has no verified solution-axis mapping",
        details={
            **dict(join_details),
            "incompatible_dataset_binding": dict(dataset_binding),
            "mutation_issued": False,
            "getdata_called": False,
            "publish_allowed": False,
        },
    )


_STATIONARY_SINGLE_SOURCE_DERIVED_TYPES = frozenset({
    "CutPoint1D", "CutPoint2D", "CutPoint3D",
    "CutLine1D", "CutLine2D", "CutLine3D", "CutPlane",
})


def _stationary_solution_type_directly_observed(observation: Any) -> bool:
    """Return whether a direct SolverSequence read identified Stationary."""
    return isinstance(observation, Mapping) and observation.get("solution_type") == "Stationary"


def _time_only_empty_outer_observed(observation: Any, binding: Any) -> bool:
    """Skip the rejected getSolnums([]) probe only. This proves no count or tuple."""
    if not isinstance(observation, Mapping) or not isinstance(binding, Mapping):
        return False
    scope = observation.get("solution_info_count_scope")
    count = observation.get("solution_number_count")
    return (
        binding.get("binding_complete") is True and binding.get("dataset_type") == "Solution"
        and observation.get("solution_tag") == binding.get("solution")
        and observation.get("solution_identity_matches_dataset_study") is True
        and observation.get("solution_type") == "Time"
        and observation.get("sequence_type") == "SolverSequence" and observation.get("attached") is True
        and observation.get("status") == "OBSERVED_TYPED_COMPLEX_PARAMETER_VALUES"
        and observation.get("read_errors") == [] and observation.get("pnames") == ["t"]
        and type(count) is int and count > 0 and observation.get("get_size_multi") == [1, count]
        and isinstance(scope, Mapping) and scope.get("read_errors") == []
        and type(scope.get("getLevels")) is int and scope["getLevels"] == 1
        and scope.get("getLevelNames") == ["t"] and scope.get("getOuterSolnum") == []
    )


def _stationary_empty_outer_has_no_proven_parameters(observation: Any) -> bool:
    """Classify a directly read Stationary sequence with no proven parameters."""
    if not isinstance(observation, Mapping) or observation.get("solution_type") != "Stationary":
        return False
    scope = observation.get("solution_info_count_scope")
    if isinstance(scope, Mapping):
        levels = scope.get("getLevels")
        level_names = scope.get("getLevelNames")
        if type(levels) is int and levels > 0:
            return False
        if isinstance(level_names, (list, tuple)) and any(
                isinstance(name, str) and name for name in level_names):
            return False
    names = observation.get("pnames")
    if isinstance(names, (list, tuple)) and any(
            isinstance(name, str) and name for name in names):
        return False
    return True


def _single_stored_solution_count_observation(
    model: Any,
    dataset_binding: Mapping[str, Any] | None,
    solution_tag: Any,
    *,
    _solution_node: Any | None = None,
    _solution_info: Any | None = None,
    _study_collection: Any | None = None,
) -> dict[str, Any]:
    """Prove a bounded numeric allocation without inventing solution axes.

    The existing detached Stored/Eigenfrequency case remains count-only.  The
    one additional supported case is the exact attached frequency sequence:
    Parametric/SolverSequence, one ``freq`` level, no outer-solution axis,
    ``getSize()[1] == 1`` and ``getSizeMulti() == [1, 1]``.  Neither case
    repairs SolutionInfo tuple metadata or enables outer/inner selectors or a
    FieldArray. An attached stationary sequence can prove a bounded numeric
    count only when its independent native count getters and exact dataset to
    solution to study binding agree; that witness still supplies no tuple axes.
    A supported single-source derived dataset may use the same count-only
    witness when its resolver provenance proves a complete chain ending at a
    native Solution dataset.
    """
    base: dict[str, Any] = {
        "status": "UNVERIFIED",
        "numeric_solution_count": None,
        "solution_axes_pair_mapping_complete": False,
        "dataset": dataset_binding.get("dataset") if isinstance(dataset_binding, Mapping) else None,
        "solution": solution_tag if isinstance(solution_tag, str) else None,
        "source": None,
        "observation": None,
        "reasons": [],
    }
    sources = dataset_binding.get("sources") if isinstance(dataset_binding, Mapping) else None
    dataset_tag = dataset_binding.get("dataset") if isinstance(dataset_binding, Mapping) else None
    direct_solution_source = (
        isinstance(dataset_binding, Mapping)
        and dataset_binding.get("dataset_type") == "Solution"
        and isinstance(sources, Mapping)
        and sources.get("solution") == "dataset.solution -> model.sol().tags()"
    )
    derived_source = False
    if (isinstance(dataset_binding, Mapping)
            and dataset_binding.get("dataset_type") in _STATIONARY_SINGLE_SOURCE_DERIVED_TYPES
            and isinstance(sources, Mapping)
            and isinstance(sources.get("solution"), str)
            and sources["solution"].startswith("upstream dataset reference(s): ")):
        chain = dataset_binding.get("dataset_chain")
        edges = dataset_binding.get("dataset_edges")
        provenance = dataset_binding.get("provenance")
        dataset_tags = provenance.get("dataset_tags") if isinstance(provenance, Mapping) else None
        solution_tags = provenance.get("solution_tags") if isinstance(provenance, Mapping) else None
        chain_types = provenance.get("dataset_chain_types") if isinstance(provenance, Mapping) else None
        valid_chain_types = (
            isinstance(chain_types, (list, tuple))
            and len(chain_types) == len(chain)
            and all(isinstance(row, Mapping) and row.get("tag") == tag
                    for row, tag in zip(chain_types, chain))
            and chain_types[0].get("type") == "Solution"
            and all(row.get("type") in _STATIONARY_SINGLE_SOURCE_DERIVED_TYPES
                    for row in chain_types[1:])
            and chain_types[-1].get("type") == dataset_binding.get("dataset_type")
        ) if isinstance(chain, (list, tuple)) and chain else False
        expected_edges = ([(chain[index], chain[index - 1]) for index in range(1, len(chain))]
                          if isinstance(chain, (list, tuple)) else [])
        observed_edges = (
            [(edge.get("from"), edge.get("to")) for edge in edges
             if isinstance(edge, Mapping) and edge.get("property") == "data"]
            if isinstance(edges, (list, tuple)) else []
        )
        derived_source = (
            isinstance(chain, (list, tuple))
            and len(chain) >= 2
            and all(isinstance(tag, str) and bool(tag) for tag in chain)
            and len(set(chain)) == len(chain)
            and chain[-1] == dataset_tag
            and isinstance(dataset_tags, (list, tuple))
            and all(tag in dataset_tags for tag in chain)
            and valid_chain_types
            and isinstance(edges, (list, tuple))
            and len(edges) == len(expected_edges)
            and len(observed_edges) == len(expected_edges)
            and set(observed_edges) == set(expected_edges)
            and isinstance(solution_tags, (list, tuple))
            and solution_tag in solution_tags
        )
    source = (
        isinstance(dataset_binding, Mapping)
        and dataset_binding.get("binding_complete") is True
        and dataset_tag is not None
        and dataset_binding.get("solution") == solution_tag
        and (direct_solution_source or derived_source)
        and isinstance(solution_tag, str)
        and bool(solution_tag)
    )
    if not source:
        base["reasons"].append("dataset binding is not a complete direct Solution or supported single-source derived chain terminating at Solution")
        return base

    node, info = _result_solution_context(
        model, solution_tag, solution_node=_solution_node, solution_info=_solution_info,
    )
    if node is None or info is None:
        base["reasons"].append("dataset-bound solution or SolutionInfo is unavailable")
        return base
    identity_errors: list[dict[str, Any]] = []
    study_tag = _record(node, "study", errors=identity_errors)
    observation = _solver_sequence_parameter_observation(
        node,
        info,
        study_tag=study_tag if isinstance(study_tag, str) and study_tag else None,
        solution_tag=solution_tag,
        stationary_count_only=True,
    )
    base["observation"] = observation
    if derived_source and observation.get("stationary_count_only_candidate") is not True:
        base["reasons"].append("derived dataset count-only binding is limited to a verified stationary sequence")
        return base
    if observation.get("stationary_count_only_candidate") is True:
        reasons: list[str] = []
        if identity_errors:
            reasons.append("dataset-bound stationary identity getter failed")
        if observation.get("read_errors"):
            reasons.append("direct stationary allocation/count getter failed")
        if observation.get("solution_type") != "Stationary":
            reasons.append("direct SolverSequence.getType() did not read back Stationary")
        if observation.get("sequence_type") != "SolverSequence":
            reasons.append("direct SolverSequence.getSequenceType() did not read back SolverSequence")
        if observation.get("attached") is not True:
            reasons.append("stationary SolverSequence is not verified attached")
        if (not isinstance(study_tag, str) or not study_tag
                or observation.get("study") != study_tag
                or observation.get("solution_identity_matches_dataset_study") is not True):
            reasons.append("stationary SolverSequence.study() identity differs from the direct dataset-bound read")

        size = observation.get("get_size")
        if (not isinstance(size, (list, tuple)) or len(size) != 2
                or any(type(value) is not int for value in size)
                or size[0] <= 0 or not 1 <= size[1] <= 4096):
            reasons.append("direct getSize() did not prove positive DOF and a bounded 1..4096 solution-number count")
        numeric_count = size[1] if isinstance(size, (list, tuple)) and len(size) == 2 and type(size[1]) is int else None
        size_multi = observation.get("get_size_multi")
        if (not isinstance(size_multi, (list, tuple)) or len(size_multi) != 2
                or any(type(value) is not int for value in size_multi)
                or size_multi[0] != 1 or size_multi[1] != numeric_count):
            reasons.append("direct getSizeMulti() did not agree with one local multisolution and the getSize solnum count")
        nu_sol = observation.get("get_nu_sol")
        if type(nu_sol) is not int or nu_sol != numeric_count:
            reasons.append("direct getNU('Sol') did not agree with the getSize solnum count")
        pnames = observation.get("pnames")
        if (not isinstance(pnames, (list, tuple)) or len(pnames) != 1
                or type(pnames[0]) is not str or pnames[0] != ""):
            reasons.append("raw getPNames() did not read back exactly the R9 empty-string marker")
        count_scope = observation.get("solution_info_count_scope")
        if not isinstance(count_scope, Mapping):
            count_scope = {}
        level_names = count_scope.get("getLevelNames")
        levels = count_scope.get("getLevels")
        outer_solnums = count_scope.get("getOuterSolnum")
        if count_scope.get("read_errors"):
            reasons.append("SolutionInfo count-scope getter failed")
        if (not isinstance(level_names, (list, tuple)) or list(level_names) != []):
            reasons.append("SolutionInfo.getLevelNames() did not read back an empty level-name list")
        if type(levels) is not int or levels != 0:
            reasons.append("SolutionInfo.getLevels() did not read back exact integer zero")
        if (not isinstance(outer_solnums, (list, tuple)) or list(outer_solnums) != []):
            reasons.append("SolutionInfo.getOuterSolnum() did not read back an empty outer axis")

        recheck = observation.get("count_recheck")
        if not isinstance(recheck, Mapping) or recheck.get("read_errors"):
            reasons.append("stationary count/identity recheck before getData failed")
        else:
            if (recheck.get("get_size") != size
                    or recheck.get("get_size_multi") != size_multi
                    or type(recheck.get("get_nu_sol")) is not int
                    or recheck.get("get_nu_sol") != nu_sol):
                reasons.append("stationary numeric count changed between its pre-getData getter observations")
            if (recheck.get("solution_type") != observation.get("solution_type")
                    or recheck.get("sequence_type") != observation.get("sequence_type")
                    or recheck.get("attached") != observation.get("attached")
                    or recheck.get("study") != observation.get("study")
                    or recheck.get("pnames") != pnames):
                reasons.append("stationary identity changed between its pre-getData getter observations")
            recheck_scope = recheck.get("solution_info_count_scope")
            if (not isinstance(recheck_scope, Mapping)
                    or recheck_scope.get("read_errors")
                    or recheck_scope.get("getLevelNames") != level_names
                    or recheck_scope.get("getLevels") != levels
                    or recheck_scope.get("getOuterSolnum") != outer_solnums):
                reasons.append("SolutionInfo count scope changed between its pre-getData observations")

        membership_errors: list[dict[str, Any]] = []
        membership_tags: list[Any] = []
        final_study = None
        if isinstance(study_tag, str) and study_tag and isinstance(observation.get("study"), str) and observation["study"]:
            for _ in range(2):
                collection = (_study_collection if _study_collection is not None
                              else _record(model, "study", errors=membership_errors))
                membership_tags.append(_record(collection, "tags", errors=membership_errors)
                                       if collection is not None else None)
            final_study = _record(node, "study", errors=membership_errors)
        tag_rows_valid = all(
            isinstance(tags, (list, tuple))
            and all(type(tag) is str and bool(tag) for tag in tags)
            and len(set(tags)) == len(tags)
            for tags in membership_tags
        )
        stable_tags = tag_rows_valid and len(membership_tags) == 2 and list(membership_tags[0]) == list(membership_tags[1])
        actual_member = stable_tags and observation.get("study") in membership_tags[0]
        stable_study = final_study == study_tag == observation.get("study")
        base["attached_study_membership"] = {
            "source": "same model.study().tags() twice plus final dataset-bound SolverSequence.study()",
            "study": observation.get("study"),
            "study_tags_before": membership_tags[0] if membership_tags else None,
            "study_tags_after": membership_tags[1] if len(membership_tags) > 1 else None,
            "solution_study_after": final_study,
            "tags_complete": tag_rows_valid and not membership_errors,
            "tags_stable": stable_tags,
            "study_identity_stable": stable_study,
            "actual_member": bool(actual_member),
            "read_errors": membership_errors,
            "status": "VERIFIED" if actual_member and stable_study and not membership_errors else "UNVERIFIED",
        }
        if membership_errors or not actual_member or not stable_study:
            reasons.append("actual stationary study membership/identity was not stable and verified")
        if reasons:
            base["reasons"] = reasons
            return base

        witness_count = int(numeric_count)
        base.update({
            "status": ("VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT" if witness_count == 1
                       else "VERIFIED_ATTACHED_STATIONARY_NUMERIC_COUNT"),
            "witness_kind": ("attached_stationary_count_only_singleton" if witness_count == 1
                             else "attached_stationary_count_only"),
            "numeric_solution_count": witness_count,
            "source": (("dataset.solution→model.sol().tags()" if direct_solution_source else
                        "complete supported derived data chain→upstream Solution.dataset.solution→model.sol().tags()")
                       + " binding plus attached Stationary/SolverSequence identity, "
                       f"positive getSize()[0], getSize()[1]={witness_count}, getSizeMulti()==[1,{witness_count}], "
                       f"getNU('Sol')={witness_count}, exact raw getPNames()==[''], SolutionInfo levels=0/level names=[]/outer=[] "
                       "and stable same-model Study membership; numeric count only, no outer/inner tuple mapping"),
            "axes_scope": "numeric_count_only_outer_inner_unverified",
            "reasons": [],
        })
        return base

    reasons: list[str] = []
    size = observation.get("get_size")
    size_multi = observation.get("get_size_multi")
    solution_info_scope = observation.get("solution_info_count_scope")
    if not isinstance(solution_info_scope, Mapping):
        solution_info_scope = {}
    level_names = solution_info_scope.get("getLevelNames")
    levels = solution_info_scope.get("getLevels")
    outer_solnums = solution_info_scope.get("getOuterSolnum")
    info_errors = solution_info_scope.get("read_errors")
    if not isinstance(info_errors, list):
        info_errors = [{"method": "SolutionInfo", "code": "COUNT_SCOPE_UNAVAILABLE"}]
    names = observation.get("pnames")
    values = observation.get("solution_values")
    rows = observation.get("parameter_rows")
    if identity_errors:
        reasons.append("direct SolverSequence identity getter failed")
    if observation.get("solution_identity_matches_dataset_study") is not True:
        reasons.append("direct SolverSequence.study() identity was not stable across both reads")
    if (
        not isinstance(size, list)
        or len(size) != 2
        or any(type(item) is not int or item < 0 for item in size)
        or size[0] <= 0
        or size[1] != 1
    ):
        reasons.append("documented getSize()[1] did not prove exactly one solution number")
    if observation.get("status") != "OBSERVED_TYPED_COMPLEX_PARAMETER_VALUES":
        reasons.append("typed real/imaginary parameter values and units are not fully observed")
    if (
        not isinstance(values, list)
        or len(values) != 1
        or values[0].get("solnum") != 1
        or values[0].get("real_getter", {}).get("raw") is None
        or values[0].get("imag_getter", {}).get("raw") is None
        or not isinstance(rows, list)
        or len(rows) != 1
        or rows[0].get("name") not in {"lambda", "freq"}
        or not isinstance(rows[0].get("unit"), str)
        or not rows[0]["unit"]
    ):
        reasons.append("one typed complex sequence row with a native unit was not read back")
    else:
        for component in (rows[0].get("real"), rows[0].get("imag")):
            if (isinstance(component, bool) or not isinstance(component, (int, float))
                    or not math.isfinite(float(component))):
                reasons.append("typed sequence row contains a non-finite or non-numeric value")
                break
    singleton_size_multi_consistent = (
        isinstance(size_multi, (list, tuple))
        and len(size_multi) == 2
        and all(type(value) is int for value in size_multi)
        and list(size_multi) == [1, 1]
    )
    stored_eigenvalue_type = observation.get("solution_type") in ("Eigenfrequency", "Eigenvalue")
    if stored_eigenvalue_type and not singleton_size_multi_consistent:
        reasons.append("direct getSizeMulti() did not agree with one local multisolution and the singleton getSize count")
    stored_eigenvalue = (
        stored_eigenvalue_type
        and observation.get("sequence_type") == "Stored"
        and observation.get("attached") is False
        and singleton_size_multi_consistent
        and names == ["lambda"]
        and isinstance(observation.get("study"), str)
        and bool(observation["study"])
        and len(rows or []) == 1
        and (rows or [{}])[0].get("name") == "lambda"
    )
    attached_parametric_frequency = (
        observation.get("solution_type") == "Parametric"
        and observation.get("sequence_type") == "SolverSequence"
        and observation.get("attached") is True
        and names == ["freq"]
        and isinstance(observation.get("study"), str)
        and bool(observation["study"])
        and len(rows or []) == 1
        and (rows or [{}])[0].get("name") == "freq"
        and (rows or [{}])[0].get("unit") in ("Hz", "GHz")
        and singleton_size_multi_consistent
        and not info_errors
        and type(levels) is int and levels == 1
        and isinstance(level_names, (list, tuple))
        and list(level_names) == ["freq"]
        and isinstance(outer_solnums, (list, tuple))
        and list(outer_solnums) == []
    )
    if (stored_eigenvalue or attached_parametric_frequency) and not reasons:
        # Repeat the type-specific singleton getters before accepting this
        # count-only witness. This checks allocation, typed value/unit, and
        # solution identity without interpreting SolutionInfo as tuple axes.
        singleton_recheck = _solver_sequence_parameter_observation(
            node,
            info,
            study_tag=study_tag if isinstance(study_tag, str) and study_tag else None,
            solution_tag=solution_tag,
        )
        recheck_fields = (
            "status", "solution_type", "sequence_type", "attached", "study",
            "solution_identity_matches_dataset_study", "get_size", "get_size_multi",
            "pnames", "parameter_rows", "solution_info_count_scope",
        )
        observation["count_recheck"] = {
            **{name: singleton_recheck.get(name) for name in recheck_fields},
            "read_errors": list(singleton_recheck.get("read_errors") or []),
        }
        if (singleton_recheck.get("status") != "OBSERVED_TYPED_COMPLEX_PARAMETER_VALUES"
                or singleton_recheck.get("read_errors")):
            reasons.append("typed singleton count/identity recheck before feature creation failed")
        elif any(singleton_recheck.get(name) != observation.get(name) for name in recheck_fields):
            reasons.append("typed singleton allocation, identity, parameter value, or unit changed between observations")

    if attached_parametric_frequency:
        # Attached frequency allocation requires actual same-model Study
        # membership, not merely two equal nonempty solution.study() strings.
        membership_errors: list[dict[str, Any]] = []
        membership_tags = []
        for _ in range(2):
            collection = (_study_collection if _study_collection is not None
                          else _record(model, "study", errors=membership_errors))
            membership_tags.append(_record(collection, "tags", errors=membership_errors))
        final_study = _record(node, "study", errors=membership_errors)
        tag_rows_valid = all(
            isinstance(tags, (list, tuple))
            and all(isinstance(tag, str) and bool(tag) for tag in tags)
            and len(set(tags)) == len(tags)
            for tags in membership_tags
        )
        stable_tags = tag_rows_valid and list(membership_tags[0]) == list(membership_tags[1])
        actual_member = stable_tags and observation.get("study") in membership_tags[0]
        stable_study = final_study == study_tag == observation.get("study")
        base["attached_study_membership"] = {
            "source": "same model.study().tags() twice plus final dataset-bound SolverSequence.study()",
            "study": observation.get("study"), "study_tags_before": membership_tags[0],
            "study_tags_after": membership_tags[1], "solution_study_after": final_study,
            "tags_complete": tag_rows_valid and not membership_errors,
            "tags_stable": stable_tags, "study_identity_stable": stable_study,
            "actual_member": bool(actual_member), "read_errors": membership_errors,
            "status": "VERIFIED" if actual_member and stable_study and not membership_errors else "UNVERIFIED",
        }
        if membership_errors or not actual_member or not stable_study:
            reasons.append("attached frequency study membership/getter identity is missing, unstable or unverified")
    if reasons:
        base["reasons"] = reasons
        return base
    if not stored_eigenvalue and not attached_parametric_frequency:
        base["reasons"] = [
            "sequence is neither the exact detached Stored/Eigenfrequency-or-Eigenvalue lambda singleton nor the exact "
            "attached Parametric/SolverSequence frequency singleton with one level, no outer axis, and getSizeMulti [1,1]"
        ]
        return base
    if attached_parametric_frequency and (
        not isinstance(size_multi, list) or len(size_multi) != 2
        or any(type(item) is not int or item < 0 for item in size_multi)
    ):
        base["reasons"] = ["attached frequency sequence multisolution size is malformed"]
        return base
    witness_kind = (
        "attached_parametric_frequency_singleton"
        if attached_parametric_frequency else "stored_eigenfrequency_singleton"
    )
    base.update({
        "status": ("VERIFIED_SINGLE_ATTACHED_PARAMETRIC_NUMERIC_COUNT"
                   if attached_parametric_frequency else "VERIFIED_SINGLE_STORED_NUMERIC_COUNT"),
        "witness_kind": witness_kind,
        "numeric_solution_count": 1,
        "source": ("exact dataset.solution→model.sol().tags() binding plus direct Stored/Eigenfrequency-or-Eigenvalue "
                   "getSize()[1]=1 and typed lambda singleton" if stored_eigenvalue else
                   "exact dataset.solution→model.sol().tags() binding plus attached Parametric/SolverSequence "
                   "actual stable model.study().tags() membership and solution.study() identity, one freq level, empty getOuterSolnum(), getSize()[1]=1, "
                   "getSizeMulti()==[1,1], and typed finite freq singleton with exact native Hz or GHz display label (raw value/unit unchanged)"),
        "reasons": [],
    })
    return base


def _merge_outer_feature_data(
    rows: Sequence[tuple[Any, Any, str]],
    binding: Mapping[str, Any],
    *,
    num_expressions: int,
    layout: str,
) -> tuple[Any, Any]:
    """Combine one explicitly selected numerical result per outer level.

    The engine solnum axis is scoped to the outer selected through
    ``outersolnum``.  This routine therefore indexes rows by their position in
    each outer's inner list, never by a global solnum dictionary.
    """
    outer_labels = list(binding.get("outer_indices") or [])
    inner_by_outer = binding.get("inner_indices_by_outer") or {}
    if len(rows) != len(outer_labels):
        raise ExecutionContractError("SOLUTION_AXIS_ERROR", "one numerical read is required for every outer level")
    real_out: list[list[list[list[Any]]]] = [[] for _ in range(num_expressions)]
    imag_out: list[list[list[list[Any]]]] | None = None
    if any(item[1] is not None for item in rows):
        imag_out = [[] for _ in range(num_expressions)]
    for outer_index, (real, imag, row_layout) in enumerate(rows):
        if row_layout != layout:
            raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "feature layout changed between outer reads")
        raw = list(real) if isinstance(real, Sequence) and not isinstance(real, (str, bytes)) else [real]
        if len(raw) != num_expressions:
            raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", f"expected {num_expressions} expression rows, got {len(raw)}")
        raw_imag = None
        if imag is not None:
            raw_imag = list(imag) if isinstance(imag, Sequence) and not isinstance(imag, (str, bytes)) else [imag]
            if len(raw_imag) != num_expressions:
                raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "imaginary expression count differs from real data")
        outer = int(outer_labels[outer_index])
        inner_values = list(inner_by_outer.get(outer, []))
        if not inner_values:
            raise ExecutionContractError("SOLUTION_AXIS_METADATA_UNAVAILABLE", f"outer {outer} has no inner metadata")
        for expr_index in range(num_expressions):
            expr_rows = list(raw[expr_index]) if isinstance(raw[expr_index], Sequence) and not isinstance(raw[expr_index], (str, bytes)) else [raw[expr_index]]
            if len(expr_rows) != len(inner_values):
                raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", f"outer {outer} expression {expr_index} has {len(expr_rows)} inner rows, expected {len(inner_values)}")
            points = [list(value) if row_layout.endswith("point") and isinstance(value, Sequence) and not isinstance(value, (str, bytes)) else [value] for value in expr_rows]
            real_out[expr_index].append(points)
            if imag_out is not None:
                if raw_imag is None:
                    raise ExecutionContractError("COMPLEX_DATA_ERROR", "imaginary data missing for one outer level")
                imag_rows = list(raw_imag[expr_index]) if isinstance(raw_imag[expr_index], Sequence) and not isinstance(raw_imag[expr_index], (str, bytes)) else [raw_imag[expr_index]]
                if len(imag_rows) != len(inner_values):
                    raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "imaginary inner rows differ from real rows")
                imag_out[expr_index].append([
                    list(value) if row_layout.endswith("point") and isinstance(value, Sequence) and not isinstance(value, (str, bytes)) else [value]
                    for value in imag_rows
                ])
    return real_out, imag_out


def _nested_divide(value: Any, denominator: Any) -> Any:
    """Elementwise division with explicit scalar/array broadcasting."""
    if isinstance(value, Mapping):
        return {key: _nested_divide(item, denominator) for key, item in value.items()}
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(denominator, (int, float)) and not isinstance(denominator, bool):
            return float(value) / float(denominator)
        raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "scalar numerator cannot be divided by an array denominator")
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        if isinstance(denominator, Sequence) and not isinstance(denominator, (str, bytes)):
            if len(denominator) == 1 and len(value) != 1:
                # A measure feature is intentionally evaluated with one
                # expression (the weight/constant 1); broadcast that explicit
                # expression axis across every requested field expression.
                return [_nested_divide(item, denominator[0]) for item in value]
            if len(value) != len(denominator):
                raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "numerator and denominator axes differ")
            return [_nested_divide(v, d) for v, d in zip(value, denominator)]
        return [_nested_divide(v, denominator) for v in value]
    raise ExecutionContractError("INVALID_RESULT", f"cannot divide value of type {type(value).__name__}")


class _ResultUnitConversionLeaf:
    __slots__ = ("numerator", "denominator", "expression_index", "component")

    def __init__(self, numerator: float, denominator: float, expression_index: int,
                 component: str | None) -> None:
        self.numerator = numerator
        self.denominator = denominator
        self.expression_index = expression_index
        self.component = component


def _plan_result_unit_conversion(
    numerator: Any,
    denominator: Any,
    *,
    expression_count: int,
    max_cells: int,
    operation: str,
) -> tuple[Any, int]:
    """Validate/budget an aggregate conversion tree before any ParamBase call."""
    from collections.abc import Sequence as AbstractSequence

    if operation not in {"quotient", "std", "rms"} or expression_count < 1:
        raise ExecutionContractError("INVALID_REQUEST", "result-unit conversion plan is malformed")

    def sequence(value: Any) -> bool:
        return isinstance(value, AbstractSequence) and not isinstance(value, (str, bytes, Mapping))

    def number(value: Any, label: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ExecutionContractError("INVALID_RESULT", f"{label} is not a real scalar")
        result = float(value)
        if not math.isfinite(result):
            raise ExecutionContractError("INVALID_RESULT", f"{label} is not finite")
        return result

    leaves = 0

    def walk(left: Any, right: Any, expression_index: int | None,
             depth: int, component: str | None = None) -> Any:
        nonlocal leaves
        if isinstance(left, Mapping):
            if set(left) != {"real", "imag"} or isinstance(right, Mapping):
                raise ExecutionContractError("COMPLEX_DATA_ERROR", "result-unit conversion requires a real/imag component map")
            return {
                "real": walk(left["real"], right, expression_index, depth, "real"),
                "imag": walk(left["imag"], right, expression_index, depth, "imag"),
            }
        if isinstance(right, Mapping):
            raise ExecutionContractError("COMPLEX_DATA_ERROR", "native denominator/measure must be real")

        if depth == 0:
            if sequence(left):
                if len(left) != expression_count:
                    raise ExecutionContractError(
                        "FIELD_ARRAY_SHAPE_MISMATCH",
                        f"unit conversion has {len(left)} expression rows, expected {expression_count}",
                    )
                if sequence(right):
                    if len(right) != 1:
                        raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "unit conversion denominator must have one expression row")
                    denominator_row = right[0]
                else:
                    denominator_row = right
                return [walk(item, denominator_row, index, 1, component)
                        for index, item in enumerate(left)]
            if expression_count != 1:
                raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "unit conversion lacks the requested expression axis")
            if sequence(right):
                if len(right) != 1:
                    raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "unit conversion denominator must have one expression row")
                right = right[0]
            expression_index = 0
            depth = 1

        if sequence(left):
            if sequence(right):
                if len(right) == 1 and len(left) != 1:
                    return [walk(item, right[0], expression_index, depth + 1, component) for item in left]
                if len(left) != len(right):
                    raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "unit conversion numerator and denominator axes differ")
                return [walk(item, other, expression_index, depth + 1, component)
                        for item, other in zip(left, right)]
            return [walk(item, right, expression_index, depth + 1, component) for item in left]

        if sequence(right):
            raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "unit conversion denominator has an extra axis")
        if expression_index is None:
            raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "unit conversion expression index is missing")
        n_value = number(left, "native numerator/variance")
        d_value = number(right, "native denominator/measure")
        if d_value == 0.0 or (operation in {"std", "rms"} and n_value < 0.0):
            raise ExecutionContractError("INVALID_RESULT", "native denominator/variance is invalid for unit conversion")
        leaves += 1
        if leaves > max_cells:
            raise ExecutionContractError(
                "RESULT_BUDGET_EXCEEDED",
                f"unit conversion requires {leaves} scalar cells, exceeding the pre-dispatch limit {max_cells}",
                details={"conversion_cells": leaves, "max_cells": max_cells, "sdk_dispatches": 0},
            )
        return _ResultUnitConversionLeaf(n_value, d_value, expression_index, component)

    plan = walk(numerator, denominator, None, 0)
    if leaves == 0:
        raise ExecutionContractError("INVALID_RESULT", "unit conversion contains no scalar cells")
    return plan, leaves


def _apply_result_unit_conversion_plan(plan: Any, convert: Any) -> Any:
    if isinstance(plan, _ResultUnitConversionLeaf):
        return convert(plan)
    if isinstance(plan, Mapping):
        return {key: _apply_result_unit_conversion_plan(value, convert) for key, value in plan.items()}
    if isinstance(plan, list):
        return [_apply_result_unit_conversion_plan(value, convert) for value in plan]
    raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "unit conversion plan contains an unknown node")


def _nested_magnitude_squared(value: Any) -> Any:
    if isinstance(value, Mapping):
        if "real" not in value or "imag" not in value:
            raise ExecutionContractError("COMPLEX_DATA_ERROR", "preserved complex value lacks real/imag components")
        return float(value["real"]) ** 2 + float(value["imag"]) ** 2
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) ** 2
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [_nested_magnitude_squared(item) for item in value]
    raise ExecutionContractError("INVALID_RESULT", f"cannot compute magnitude of {type(value).__name__}")


def _nested_subtract(a: Any, b: Any) -> Any:
    if isinstance(a, Mapping):
        if isinstance(b, Mapping):
            return {key: _nested_subtract(a[key], b[key]) for key in ("real", "imag")}
        return {"real": _nested_subtract(a["real"], b), "imag": a["imag"]}
    if isinstance(a, (int, float)) and not isinstance(a, bool):
        if isinstance(b, (int, float)) and not isinstance(b, bool):
            return float(a) - float(b)
        raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "mean and field values have different types")
    if isinstance(a, Sequence) and not isinstance(a, (str, bytes)):
        if isinstance(b, Sequence) and not isinstance(b, (str, bytes)):
            if len(a) != len(b):
                raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "mean and field axes differ")
            return [_nested_subtract(x, y) for x, y in zip(a, b)]
        return [_nested_subtract(x, b) for x in a]
    raise ExecutionContractError("INVALID_RESULT", "cannot subtract non-numeric result")


def _nested_binary(a: Any, b: Any, operation: Any) -> Any:
    if isinstance(a, Mapping) or isinstance(b, Mapping):
        return operation(a, b)
    if isinstance(a, (int, float)) and not isinstance(a, bool):
        if isinstance(b, (int, float)) and not isinstance(b, bool):
            return operation(float(a), float(b))
        raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "numeric axes have different types")
    if isinstance(a, Sequence) and not isinstance(a, (str, bytes)):
        if isinstance(b, Sequence) and not isinstance(b, (str, bytes)):
            if len(a) != len(b):
                raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "numeric axes have different lengths")
            return [_nested_binary(x, y, operation) for x, y in zip(a, b)]
        return [_nested_binary(x, b, operation) for x in a]
    raise ExecutionContractError("INVALID_RESULT", "non-numeric array value")


def _nested_sqrt(value: Any) -> Any:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if not math.isfinite(number) or number < -1e-12:
            raise ExecutionContractError("INVALID_RESULT", f"square-root argument is invalid: {number!r}")
        return math.sqrt(0.0 if number < 0.0 else number)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [_nested_sqrt(item) for item in value]
    raise ExecutionContractError("INVALID_RESULT", "square-root argument is not numeric")


def _nested_positive(value: Any) -> bool:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return math.isfinite(float(value)) and float(value) > 0.0
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return bool(value) and all(_nested_positive(item) for item in value)
    return False


def _run_bound_feature(
    feature: Any,
    binding: Mapping[str, Any] | None,
    *,
    num_expressions: int,
    feature_kind: str | None = None,
    point_feature: bool = False,
    budget_guard: Any | None = None,
    pre_getdata_check: Any | None = None,
    solution_binding_guard: Any | None = None,
    native_payload_guard: Any | None = None,
    outer_getters: bool = False,
    strict_field_reader: Any | None = None,
    expressions: Sequence[str] | None = None,
    expression_units: Sequence[str] | None = None,
    expression_payload_guard: Any | None = None,
) -> tuple[Any, Any, bool, str]:
    """Run a feature once per typed outer and return explicit layout data."""
    def _check_solution_binding(stage: str) -> None:
        if callable(solution_binding_guard):
            solution_binding_guard(stage)

    def _check_before_getdata() -> None:
        if callable(pre_getdata_check):
            pre_getdata_check()
        _check_solution_binding("before_getdata")

    _require_supported_evalpoint_expression_count(feature_kind, num_expressions)
    if feature_kind == "EvalPoint" and num_expressions > 1:
        raise ExecutionContractError(
            "POINT_IDENTITY_UNVERIFIED",
            "multi-expression EvalPoint output cannot combine separate reads without an ordered point-identity witness",
            details={
                "point_identity_witness": "UNAVAILABLE",
                "cross_read_path": "multi_expression_evalpoint",
                "publish_allowed": False,
            },
            stage="post_dispatch",
        )
    # A CutPoint dataset has entity dimension zero, but a global aggregate
    # still creates EvalGlobal and returns expression/solution rows rather
    # than an EvalPoint point axis. Keep the legacy helper default for callers
    # that do not provide a feature kind.
    point_feature = point_feature and feature_kind in {None, "EvalPoint"}
    if feature_kind == "EvalPoint" and isinstance(binding, Mapping):
        outer_indices = binding.get("outer_indices")
        outer_count = binding.get("outer_count")
        has_outer_indices = (
            isinstance(outer_indices, Sequence)
            and not isinstance(outer_indices, (str, bytes))
        )
        multiple_outer_reads = (
            (len(outer_indices) > 1
             or (not outer_indices and type(outer_count) is int and outer_count > 1))
            if has_outer_indices else type(outer_count) is int and outer_count > 1
        )
        if multiple_outer_reads:
            raise ExecutionContractError(
                "POINT_IDENTITY_UNVERIFIED",
                "multi-outer EvalPoint reads cannot be combined without an ordered point-identity witness",
                details={
                    "point_identity_witness": "UNAVAILABLE",
                    "cross_read_path": "multiple_outer_evalpoint_reads",
                    "publish_allowed": False,
                },
                stage="post_dispatch",
            )
    if binding and len(binding.get("outer_indices", [])) > 1:
        if strict_field_reader is not None:
            raise ExecutionContractError(
                "SOLUTION_AXIS_METADATA_UNAVAILABLE",
                "strict W21 field readback is limited to one exact outer/inner tuple",
            )
        rows: list[tuple[Any, Any, str]] = []
        statuses: list[bool] = []
        for outer in binding["outer_indices"]:
            try:
                _call(feature, "set", "outersolnum", int(outer))
            except Exception as exc:
                raise ExecutionContractError("SOLUTION_SELECTION_FAILED", f"could not select outer solution {outer}") from exc
            _check_solution_binding("before_run")
            _call(feature, "run")
            _check_solution_binding("after_run")
            budget_decision = budget_guard(feature, int(outer)) if budget_guard is not None else None
            if native_payload_guard is not None:
                native_payload_guard(feature, "before_payload_read", int(outer))
            real, imag, status, layout = _feature_components(
                feature,
                budget_decision=budget_decision,
                outer=int(outer),
                use_outer_getters=outer_getters,
                pre_getdata_check=_check_before_getdata,
                native_payload_guard=native_payload_guard,
                feature_kind=feature_kind,
                num_expressions=num_expressions,
                expressions=expressions,
                expression_units=expression_units,
                expression_payload_guard=expression_payload_guard,
            )
            _check_solution_binding("after_native_read")
            if native_payload_guard is not None:
                native_payload_guard(feature, "after_payload_read", int(outer))
            if point_feature:
                if layout != "expression,solnum,point":
                    raise ExecutionContractError(
                        "FIELD_ARRAY_SHAPE_MISMATCH",
                        f"{feature_kind or 'numerical feature'} did not return a normalized point layout",
                    )
            rows.append((real, imag, layout))
            statuses.append(status)
        layout = rows[0][2]
        real, imag = _merge_outer_feature_data(rows, binding, num_expressions=num_expressions, layout=layout)
        if len(set(statuses)) != 1:
            raise ExecutionContractError("COMPLEX_STATUS_UNAVAILABLE", "complex status changed between outer solutions")
        return real, imag, bool(statuses[0]), "expression,outer,inner,point"
    if binding and binding.get("outer_indices"):
        outer = int(binding["outer_indices"][0])
        if outer != 1:
            try:
                _call(feature, "set", "outersolnum", outer)
            except Exception as exc:
                raise ExecutionContractError("SOLUTION_SELECTION_FAILED", f"could not select outer solution {outer}") from exc
    _check_solution_binding("before_run")
    _call(feature, "run")
    _check_solution_binding("after_run")
    outer_label = None
    if binding and binding.get("outer_indices"):
        outer_label = int(binding["outer_indices"][0])
    if strict_field_reader is not None:
        if native_payload_guard is not None:
            native_payload_guard(feature, "before_payload_read", outer_label)
        if feature_kind == "EvalPoint" and _feature_complex_status(
            feature, outer=outer_label, use_outer_getters=outer_getters,
        ):
            raise ExecutionContractError(
                "POINT_IDENTITY_UNVERIFIED",
                "complex EvalPoint strict field reads cannot be paired without an ordered point-identity witness",
                details={
                    "point_identity_witness": "UNAVAILABLE",
                    "cross_read_path": "complex_real_imag",
                    "publish_allowed": False,
                },
                stage="post_dispatch",
            )
        _check_before_getdata()
        payload = strict_field_reader(feature, outer_label, budget_guard)
        _check_solution_binding("after_native_read")
        if native_payload_guard is not None:
            native_payload_guard(feature, "after_payload_read", outer_label)
        return payload
    budget_decision = budget_guard(feature, outer_label) if budget_guard is not None else None
    if native_payload_guard is not None:
        native_payload_guard(feature, "before_payload_read", outer_label)
    real, imag, status, layout = _feature_components(
        feature,
        budget_decision=budget_decision,
        outer=outer_label,
        use_outer_getters=outer_getters,
        pre_getdata_check=_check_before_getdata,
        native_payload_guard=native_payload_guard,
        feature_kind=feature_kind,
        num_expressions=num_expressions,
        expressions=expressions,
        expression_units=expression_units,
        expression_payload_guard=expression_payload_guard,
    )
    _check_solution_binding("after_native_read")
    if native_payload_guard is not None:
        native_payload_guard(feature, "after_payload_read", outer_label)
    if point_feature:
        if layout != "expression,solnum,point":
            raise ExecutionContractError(
                "FIELD_ARRAY_SHAPE_MISMATCH",
                f"{feature_kind or 'numerical feature'} did not return a normalized point layout",
            )
    return real, imag, status, layout



def _count_elements(val: Any) -> int:
    if val is None:
        return 0
    if isinstance(val, (int, float, str, bool)):
        return 1
    if isinstance(val, Mapping):
        return sum(_count_elements(v) for v in val.values())
    if isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
        return sum(_count_elements(item) for item in val)
    return 0


def _count_numeric_scalars(val: Any) -> int:
    """Count only numeric payload leaves (including real/imag components)."""
    if isinstance(val, bool):
        return 0
    if isinstance(val, (int, float)):
        return 1
    if isinstance(val, Mapping):
        return sum(_count_numeric_scalars(item) for item in val.values())
    if isinstance(val, Sequence) and not isinstance(val, (str, bytes, bytearray)):
        return sum(_count_numeric_scalars(item) for item in val)
    return 0


def _strict_worker_field_payload_scalar_count(payload: Mapping[str, Any]) -> int:
    """Count native numeric leaves actually returned by the Worker.

    The strict `preserve` normalization may encode a known-real sample as
    `{real: x, imag: 0}`. That zero is a Python representation detail; it was
    not transmitted by the Worker and must not be compared with its raw
    payload count. The normalized response is counted independently by
    `_enforce_w21_field_response_limits`.
    """
    return sum(_count_numeric_scalars(payload.get(name))
               for name in ("real", "imag", "coordinates"))


def _validate_strict_worker_field_payload_count(payload: Mapping[str, Any], reported: int) -> int:
    actual = _strict_worker_field_payload_scalar_count(payload)
    if actual != reported:
        raise ExecutionContractError(
            "FIELD_READBACK_COUNT_MISMATCH",
            "Worker-reported numeric scalar count differs from its raw real/imag/coordinate arrays",
            details={"reported_numeric_scalar_count": reported,
                     "raw_payload_numeric_scalar_count": actual},
        )
    return actual


def _enforce_w21_field_response_limits(response: dict[str, Any]) -> tuple[int, int]:
    """Apply the fixed W21 numeric and serialized-response limits."""
    evidence = response.get("strict_field_readback")
    if not isinstance(evidence, dict):
        raise ExecutionContractError("FIELD_READBACK_INCOMPLETE", "strict field evidence is missing")
    field = evidence.get("field_array")
    coordinates = evidence.get("coordinates")
    if not isinstance(field, Mapping) or not isinstance(coordinates, Mapping):
        raise ExecutionContractError("FIELD_READBACK_INCOMPLETE", "field or coordinate payload is missing")
    scalar_count = (
        _count_numeric_scalars(field.get("values"))
        + _count_numeric_scalars(coordinates.get("values"))
    )
    if scalar_count > W21_FIELD_READBACK_MAX_NUMERIC_SCALARS:
        raise ExecutionContractError(
            "FIELD_READBACK_LIMIT_EXCEEDED",
            "strict W21 field values plus coordinates exceed the hard scalar limit",
            details={"numeric_scalar_count": scalar_count,
                     "max_numeric_scalars": W21_FIELD_READBACK_MAX_NUMERIC_SCALARS},
        )
    evidence["numeric_scalar_count_including_real_imag_and_coordinates"] = scalar_count
    evidence["json_response_bytes"] = 0
    response_bytes = 0
    try:
        # The evidence reports its own serialized size. Iterate to the tiny
        # fixed point where that decimal field is included in the byte count.
        for _ in range(4):
            response_bytes = len(json.dumps(response, allow_nan=False, separators=(",", ":")).encode("utf-8"))
            if evidence["json_response_bytes"] == response_bytes:
                break
            evidence["json_response_bytes"] = response_bytes
    except (TypeError, ValueError) as exc:
        raise ExecutionContractError(
            "FIELD_READBACK_INVALID_NUMERIC",
            "strict W21 field readback is not finite JSON data",
        ) from exc
    if response_bytes > W21_FIELD_READBACK_MAX_JSON_BYTES:
        raise ExecutionContractError(
            "FIELD_READBACK_LIMIT_EXCEEDED",
            "strict W21 field response exceeds the hard JSON byte limit",
            details={"json_response_bytes": response_bytes,
                     "max_json_response_bytes": W21_FIELD_READBACK_MAX_JSON_BYTES},
        )
    evidence["json_response_bytes"] = response_bytes
    return scalar_count, response_bytes


def _strict_worker_readback_failure(exc: BaseException) -> ExecutionContractError:
    """Preserve structured Worker failures without exposing raw field arrays."""
    worker_code = _worker_failure_code(exc)
    if not worker_code:
        return ExecutionContractError(
            "FIELD_READBACK_UNAVAILABLE",
            "Worker could not return the bounded strict field/coordinate payload",
        )

    allowed_detail_keys = {
        "numeric_scalar_count", "max_numeric_scalars", "json_payload_bytes",
        "max_json_payload_bytes", "dimension", "point_count", "shape",
    }
    details: dict[str, Any] = {"source": "structured_worker_failure"}
    seen: set[int] = set()
    cause: BaseException | None = exc
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        failure = getattr(cause, "failure", None)
        if isinstance(failure, Mapping):
            for key in allowed_detail_keys:
                value = failure.get(key)
                if key == "shape":
                    if (isinstance(value, (list, tuple)) and len(value) <= 4
                            and all(type(item) is int and 0 <= item <= W21_FIELD_READBACK_MAX_NUMERIC_SCALARS
                                    for item in value)):
                        details[key] = list(value)
                elif type(value) is int and 0 <= value <= max(
                    W21_FIELD_READBACK_MAX_NUMERIC_SCALARS,
                    W21_FIELD_READBACK_MAX_JSON_BYTES,
                ):
                    details[key] = value
            break
        cause = cause.__cause__
    return ExecutionContractError(
        worker_code,
        "Worker rejected the bounded strict field/coordinate readback",
        details=details,
    )


def _call_strict_worker_field_readback(target_feature: Any) -> Any:
    """Invoke the private Worker adapter and retain structured rejection codes."""
    try:
        return _call(target_feature, "getStrictFieldReadback")
    except Exception as exc:
        raise _strict_worker_readback_failure(exc) from exc


def _set_strict_eval_selectors(feature: Any, dataset: str, outer: int, solnum: int) -> dict[str, Any]:
    """Select one exact Eval dataset/tuple and verify both selector modes."""
    dataset_readback = _call(feature, "getString", "data")
    if dataset_readback != dataset:
        raise ExecutionContractError(
            "DATASET_SELECTION_MISMATCH",
            "strict W21 Eval dataset readback differs from the requested exact dataset",
        )
    _call(feature, "set", "outerinput", "manual")
    _call(feature, "set", "outersolnum", outer)
    _call(feature, "set", "innerinput", "manual")
    _call(feature, "set", "solnum", solnum)
    observed = {
        "dataset": dataset_readback,
        "outerinput": _call(feature, "getString", "outerinput"),
        "outersolnum": _call(feature, "getInt", "outersolnum"),
        "innerinput": _call(feature, "getString", "innerinput"),
        "solnum": _call(feature, "getInt", "solnum"),
    }
    expected = {
        "dataset": dataset,
        "outerinput": "manual",
        "outersolnum": outer,
        "innerinput": "manual",
        "solnum": solnum,
    }
    if (any(type(observed.get(name)) is not str
            for name in ("dataset", "outerinput", "innerinput"))
            or any(type(observed.get(name)) is not int
                   for name in ("outersolnum", "solnum"))
            or observed != expected):
        raise ExecutionContractError(
            "SOLUTION_SELECTION_MISMATCH",
            "strict W21 transient Eval selector readback differs from the exact requested tuple",
        )
    return observed


def _count_only_selector_unknown_error(
    exc: BaseException,
    *,
    phase: str,
) -> ExecutionContractError | None:
    """Promote a structured unknown Worker reply to the public result code."""
    if not (_worker_failure_unknown(exc)
            or error_code_of(exc) == "EXECUTION_STATE_UNKNOWN"):
        return None
    details = dict(getattr(exc, "details", {})) if isinstance(
        getattr(exc, "details", None), Mapping
    ) else {}
    details.update({
        "selector_phase": phase,
        "worker_failure_code": _worker_failure_code(exc),
        "cause_code": error_code_of(exc),
        "cause_type": type(exc).__name__,
        "cause_message": str(exc)[:500],
    })
    return ExecutionContractError(
        "EXECUTION_STATE_UNKNOWN",
        f"count-only inner selector {phase} left the Worker execution state unknown",
        details=details,
        stage="post_dispatch",
    )


def _set_strict_count_only_inner_selector(feature: Any, solnum: int) -> dict[str, Any]:
    """Select one count-only inner solution and verify the active selector."""
    if type(solnum) is not int or solnum < 1:
        raise ExecutionContractError(
            "SOLUTION_SELECTION_FAILED",
            "count-only inner solution selector must be a positive integer",
        )
    try:
        _call(feature, "set", "innerinput", "manual")
        _call(feature, "set", "solrepresentation", "solnum")
        _call(feature, "set", "solnum", solnum)
    except Exception as exc:
        unknown = _count_only_selector_unknown_error(exc, phase="set")
        if unknown is not None:
            raise unknown from exc
        raise ExecutionContractError(
            "SOLUTION_SELECTION_FAILED",
            "could not configure the count-only inner solution selector",
        ) from exc
    try:
        observed = {
            "innerinput": _call(feature, "getString", "innerinput"),
            "solrepresentation": _call(feature, "getString", "solrepresentation"),
            "solnum": _call(feature, "getInt", "solnum"),
        }
    except Exception as exc:
        unknown = _count_only_selector_unknown_error(exc, phase="readback")
        if unknown is not None:
            raise unknown from exc
        raise ExecutionContractError(
            "SOLUTION_SELECTION_READBACK_FAILED",
            "could not read back the count-only inner solution selector",
        ) from exc
    expected = {
        "innerinput": "manual",
        "solrepresentation": "solnum",
        "solnum": solnum,
    }
    if (any(type(observed.get(name)) is not str
            for name in ("innerinput", "solrepresentation"))
            or type(observed.get("solnum")) is not int
            or observed != expected):
        raise ExecutionContractError(
            "SOLUTION_SELECTION_MISMATCH",
            "count-only inner solution selector readback differs from the request",
        )
    return observed


def _preview_values(val: Any, max_points: int = 4) -> Any:
    if isinstance(val, (list, tuple)):
        if len(val) <= max_points:
            return [_preview_values(x, max_points) for x in val]
        return [_preview_values(x, max_points) for x in val[:max_points]] + [f"... ({len(val) - max_points} more)"]
    return val


def _field_array_summary(fa: Any, max_preview_points: int = 4) -> dict[str, Any]:
    from copy import deepcopy
    if not hasattr(fa, "shape") or not hasattr(fa, "axes"):
        if isinstance(fa, Mapping):
            summary = {k: v for k, v in fa.items() if k not in ("values", "data")}
            summary["preview"] = _preview_values(fa.get("values"), max_points=max_preview_points)
            summary["storage"] = "artifact"
            return summary
        return {}
    return {
        "axes": list(fa.axes),
        "shape": list(fa.shape),
        "coords": {
            k: (v[:max_preview_points] if isinstance(v, list) and len(v) > max_preview_points else v)
            for k, v in fa.coords.items()
        },
        "units": deepcopy(fa.units),
        "metadata": deepcopy(fa.metadata),
        "is_complex": fa.is_complex,
        "preview": _preview_values(fa.values, max_points=max_preview_points),
        "storage": "artifact",
    }


def _export_to_artifact(
    data: Any,
    dataset_tag: str,
    *,
    eval_context: Mapping[str, Any] | None = None,
    project_root: Path | None = None,
    allow_overwrite: bool = False,
) -> dict[str, Any]:
    """Publish a large result payload as a project-scoped artifact.

    The destination root is an explicit trusted backend/Worker context.  A dataset
    label is retained as metadata, while the generated filename is opaque so a
    label can never introduce path separators.  The store refuses failed/unknown
    outcomes and publishes a completed, hashed temporary file atomically.
    """
    store = ArtifactStore(project_root=project_root)
    file_name = f"result_{uuid.uuid4().hex}.json"
    export = store.export_field_data(
        f"g2_artifacts/results/{file_name}",
        {"values": data, **(dict(eval_context or {}))},
        "json",
        allow_overwrite=allow_overwrite,
    )
    return {
        "artifact_ref": export["file_path"],
        "sha256": export["sha256"],
        "byte_size": export["byte_size"],
        "total_elements": _count_elements(data),
        "storage": "artifact",
        "chunk_info": export["chunk_info"],
    }


def verify_artifact_chunks(
    file_path: str,
    chunk_size: int = 1024 * 64,
    expected_sha256: str | None = None,
) -> tuple[bool, str]:
    """Verify a file by streaming it in chunks, without ever holding the whole file.

    The delivered version read the file twice with ``read_bytes`` and then joined a
    list of all chunks in memory -- exactly the shape NEXT_GOAL refuses to call
    chunked.  It now folds chunks into a rolling digest with a buffer of one chunk,
    and it compares against a *pinned* digest when the caller supplies one; the
    ``expected_sha256`` argument is the difference between a real verification and
    hashing a file twice and noticing the two hashes agree.
    """
    p = Path(file_path)
    if not p.is_file():
        return False, f"file not found: {file_path}"
    size = p.stat().st_size

    digest = hashlib.sha256()
    total = 0
    with p.open("rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
            total += len(block)
    actual_hash = digest.hexdigest()

    if total != size:
        return False, actual_hash
    if expected_sha256 is not None:
        return (actual_hash == str(expected_sha256).lower()), actual_hash
    return True, actual_hash


# ---------------------------------------------------------------------------
# W17 Result Evaluation (result.evaluate & result.at_points)
# ---------------------------------------------------------------------------

def _confirmed_component_free_global_dataset(model: Any, dataset_node: Any) -> bool:
    """Prove the narrow component-free Solution-dataset case from live reads.

    Empty optional values are accepted only after the published property
    inventory, both targeted getters, the model component list, and the model
    geometry-sequence list have all been read successfully. Any unavailable,
    malformed, nonempty, or ambiguous inventory keeps the normal refusal.
    """
    def read(node: Any, method: str, *args: Any) -> tuple[bool, Any]:
        attempt = _active_unknown_dispatch_attempt()
        if attempt is not None and attempt.first_unknown is not None:
            raise attempt.block(node, method, args)
        if type(method) is not str:
            return False, None
        if method not in {"properties", "getString", "modelNode", "tags", "geom"}:
            return False, None
        probe = _common_call_probe(node, method, *args, include_engine_failure_details=True)
        error = probe.get("error")
        unknown = (
            probe.get("execution_state_unknown") is True
            or (isinstance(error, Mapping) and (
                error.get("execution_state_unknown") is True
                or error.get("engine_state_unknown") is True
                or error.get("code") == "EXECUTION_STATE_UNKNOWN"
            ))
        )
        if unknown:
            cause_code = error.get("code") if isinstance(error, Mapping) else None
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                f"component-free global proof read {method} has unresolved Worker state",
                stage="post_dispatch", details={"cause_code": cause_code},
            )
        return probe.get("ok") is True, probe.get("value")

    ok, property_names = read(dataset_node, "properties")
    if not ok:
        return False
    if (not isinstance(property_names, (list, tuple))
            or not all(isinstance(name, str) for name in property_names)
            or len(set(property_names)) != len(property_names)
            or not {"comp", "geom"}.issubset(property_names)):
        return False

    for name in ("comp", "geom"):
        ok, value = read(dataset_node, "getString", name)
        if not ok:
            return False
        if value is not None and (not isinstance(value, str) or value.strip()):
            return False

    ok, model_nodes = read(model, "modelNode")
    if not ok:
        return False
    ok, component_tags = read(model_nodes, "tags")
    if not ok:
        return False
    if (not isinstance(component_tags, (list, tuple))
            or not all(isinstance(tag, str) for tag in component_tags)
            or len(set(component_tags)) != len(component_tags)
            or component_tags):
        return False

    ok, model_geometries = read(model, "geom")
    if not ok:
        return False
    ok, geometry_tags = read(model_geometries, "tags")
    if not ok:
        return False
    if (not isinstance(geometry_tags, (list, tuple))
            or not all(isinstance(tag, str) for tag in geometry_tags)
            or len(set(geometry_tags)) != len(geometry_tags)
            or geometry_tags):
        return False
    return True


STATIONARY_COUNT_ONLY_WITNESS_STATUS = "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT"
STATIONARY_COUNT_ONLY_WITNESS_KIND = "attached_stationary_count_only_singleton"
COUNT_ONLY_AXES_SCOPE = "numeric_count_only_outer_inner_unverified"


def _strict_attached_stationary_singleton(witness: Any) -> bool:
    """True only for the exact attached Stationary singleton count witness.

    COMSOL 6.4.0.293 publishes an empty ``SolutionInfo`` outer axis for an
    attached Stationary sequence, so no native ``(outer, inner, solnum)``
    tuple exists for it (live probes 2026-12-08).  A strict metric read may
    bind to that shape only when every direct getter witness agrees:
    Stationary/SolverSequence identity, attached state, dataset-bound Study
    membership, and a numeric count of exactly one.  Every other shape keeps
    the existing exact-tuple refusal; this helper never synthesizes an axis.
    """
    if (not isinstance(witness, Mapping)
            or witness.get("status") != STATIONARY_COUNT_ONLY_WITNESS_STATUS
            or witness.get("witness_kind") != STATIONARY_COUNT_ONLY_WITNESS_KIND
            or witness.get("solution_axes_pair_mapping_complete") is not False
            or type(witness.get("numeric_solution_count")) is not int
            or witness["numeric_solution_count"] != 1):
        return False
    membership = witness.get("attached_study_membership")
    if not isinstance(membership, Mapping) or membership.get("status") != "VERIFIED":
        return False
    observation = witness.get("observation")
    return (isinstance(observation, Mapping)
            and observation.get("solution_type") == "Stationary"
            and observation.get("sequence_type") == "SolverSequence"
            and observation.get("attached") is True
            and observation.get("solution_identity_matches_dataset_study") is True)


def _result_evaluate_body(
    worker: Any,
    model_tag: str,
    arguments: Mapping[str, Any],
    *,
    strict_metric_evidence: bool = False,
    strict_field_readback: bool = False,
    strict_count_only_metric_evidence: bool = False,
    _w21_initial_output_context: Any = None,
) -> dict[str, Any]:
    """Global, point, line, surface, and volume evaluation with complex modes and statistics."""
    spec = require_mapping(arguments.get("spec", {}), "spec")
    expressions = require_string_array(spec.get("expressions"), "spec.expressions")
    if not expressions:
        raise ExecutionContractError("INVALID_REQUEST", "spec.expressions must contain at least one expression")

    solution_spec = require_mapping(spec.get("solution", {}), "spec.solution")
    dataset_tag = solution_spec.get("dataset")
    if not dataset_tag:
        raise ExecutionContractError("INVALID_REQUEST", "spec.solution.dataset is required")

    aggregate = spec.get("aggregate", "none")
    if aggregate not in AGGREGATE_MODES:
        raise ExecutionContractError("API_UNSUPPORTED", f"aggregate mode {aggregate!r} is not supported; valid: {sorted(AGGREGATE_MODES)}")

    weight_expression = spec.get("weight_expression")
    if weight_expression is not None and not isinstance(weight_expression, str):
        raise ExecutionContractError(
            "INVALID_REQUEST", "spec.weight_expression must be a COMSOL expression string"
        )
    if isinstance(weight_expression, str) and not weight_expression.strip():
        raise ExecutionContractError("INVALID_REQUEST", "spec.weight_expression must not be empty")
    if weight_expression is not None and aggregate not in {"integral", "average", "std", "rms"}:
        raise PreWriteRefusal(
            "API_UNSUPPORTED",
            "spec.weight_expression is supported only with aggregate='integral', 'average', 'std', or 'rms'; "
            f"got aggregate={aggregate!r}",
            details={"mutation_issued": False},
        )

    complex_mode = spec.get("complex_mode", "preserve")
    if complex_mode not in COMPLEX_MODES:
        raise ExecutionContractError("API_UNSUPPORTED", f"complex_mode {complex_mode!r} is not supported; valid: {sorted(COMPLEX_MODES)}")

    requested_transform_order = spec.get("complex_transform_order")
    if requested_transform_order is None:
        # A non-aggregated field is transformed after the engine read.  Every
        # aggregate, including a weighted aggregate, defaults to the native
        # scalar comparison field so mean/variance/RMS never mix arg(f) with
        # f or abs(f) with abs(mean(f)).
        requested_transform_order = (
            "before"
            if aggregate != "none" or spec.get("weight_expression") is not None
            else "after"
        )
    if requested_transform_order not in {"before", "after"}:
        raise ExecutionContractError(
            "API_UNSUPPORTED",
            f"complex_transform_order {requested_transform_order!r} is not supported; valid: ['before', 'after']",
        )
    if aggregate in {"minimum", "maximum"} and complex_mode == "preserve":
        raise ExecutionContractError(
            "COMPLEX_ORDER_UNDEFINED",
            "complex extrema require complex_mode=real, imag, abs, or phase so the comparison quantity is explicit",
        )
    if (
        requested_transform_order == "after"
        and complex_mode != "preserve"
        and aggregate in {"minimum", "maximum", "std", "rms"}
    ):
        raise ExecutionContractError(
            "API_UNSUPPORTED",
            f"complex_transform_order='after' is undefined for aggregate={aggregate!r} and complex_mode={complex_mode!r}; "
            "use the default before-statistics order",
        )
    transform_before_statistics = requested_transform_order == "before"
    effective_expressions = _effective_engine_expressions(
        expressions,
        complex_mode,
        before_statistics=transform_before_statistics,
    )

    # Outer/inner are real axis selectors.  Time/frequency/parameter matching
    # stays an explicit refusal until the corresponding SolutionInfo metadata
    # is available; silently ignoring one of these fields would evaluate a
    # different solution than the request names.
    for name in ("time", "frequency", "parameters"):
        if solution_spec.get(name) is not None or spec.get(name) is not None:
            raise ExecutionContractError(
                "API_UNSUPPORTED",
                f"spec.solution.{name} matching is unavailable for this operation; request refused",
            )

    # §3: the denominator is M = ∫w dμ read from the engine.  A caller-supplied
    # constant is refused outright: it is exactly the "hardcode the denominator"
    # route the measure requirement exists to prevent.
    if spec.get("denominator_measure") is not None:
        raise ExecutionContractError(
            "API_UNSUPPORTED",
            "spec.denominator_measure is not accepted; the denominator M = ∫w dμ is read from the "
            "engine over the same dataset/selection/solution axes as the numerator",
        )

    storage = spec.get("storage", "auto")
    if strict_field_readback:
        if strict_metric_evidence:
            raise ExecutionContractError("INVALID_REQUEST", "strict field readback and strict metric evidence are separate internal modes")
        if aggregate != "none" or spec.get("complex_mode", "preserve") != "preserve":
            raise ExecutionContractError("INVALID_REQUEST", "strict W21 field readback requires aggregate='none' and complex_mode='preserve'")
        for selector in ("outer", "inner"):
            value = solution_spec.get(selector)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ExecutionContractError("INVALID_REQUEST", f"strict W21 field readback requires one positive integer {selector} selector")
        selection = spec.get("selection")
        if not isinstance(selection, Mapping) or not all(
            name in selection for name in ("component", "geometry", "entity_dimension", "kind")
        ):
            raise ExecutionContractError("INVALID_SELECTION", "strict W21 field readback requires a component-, geometry-, and dimension-bound selection")
        if storage not in ("auto", "inline"):
            raise ExecutionContractError("INVALID_REQUEST", "strict W21 field readback only supports bounded inline storage")
        # Force inline result handling; this path has its own immutable hard
        # limit and must never spill a partial/oversized read into an artifact.
        storage = "inline"

    model = bound_model(worker, model_tag)
    results = _call(model, "result")
    numerical_list = _call(results, "numerical")

    # Verify dataset exists
    dset_list = _call(results, "dataset")
    if dataset_tag not in tag_list(dset_list):
        raise node_not_found(f"dataset {dataset_tag!r} does not exist")

    dset_node = _call(dset_list, "get", dataset_tag)
    requested_solution = solution_spec.get("solution") if isinstance(solution_spec.get("solution"), str) else None
    dataset_binding = _resolve_dataset_binding(
        model,
        str(dataset_tag),
        requested_solution=requested_solution,
    )
    _raise_dataset_binding_unknown(dataset_binding)
    join_details = _multi_source_join_details(dataset_binding)
    if (isinstance(dataset_binding, Mapping)
            and dataset_binding.get("dataset_type") == "Join"
            and aggregate == "none"
            and (join_details is not None or dataset_binding.get("binding_complete") is True)):
        # Refuse this unsupported raw Join before optional SolutionInfo probes
        # can dispatch a getSolnums([]) request and latch an unrelated UNKNOWN.
        raise PreWriteRefusal(
            "API_UNSUPPORTED",
            "raw result.evaluate with aggregate='none' is unsupported for Join datasets; "
            "use result.at_points or a supported spatial aggregate",
            details={"dataset": dataset_tag, "dataset_type": "Join",
                     **(join_details or {}), "mutation_issued": False},
        )
    _refuse_incompatible_multi_source_join_solutions(dataset_binding, join_details)
    component_free_global = (
        aggregate == "global"
        and weight_expression is None
        and spec.get("selection") is None
        and spec.get("entity_dim") is None
        and isinstance(dataset_binding, Mapping)
        and dataset_binding.get("dataset") == dataset_tag
        and dataset_binding.get("dataset_type") == "Solution"
        and dataset_binding.get("binding_complete") is False
        and isinstance(dataset_binding.get("solution"), str)
        and bool(dataset_binding.get("solution"))
        and dataset_binding.get("component") is None
        and dataset_binding.get("geometry") is None
        and dataset_binding.get("read_errors") == []
        and isinstance(dataset_binding.get("error"), Mapping)
        and dataset_binding["error"].get("code") == "DATASET_BINDING_INCOMPLETE"
        and _confirmed_component_free_global_dataset(model, dset_node)
    )
    initial_dataset_evidence: dict[str, Any] | None = None
    if (isinstance(_w21_initial_output_context, Mapping)
            and _w21_initial_output_context.get("purpose") == "initial_stage_output"):
        type_probe = call_probe(dset_node, "getType", include_engine_failure_details=True)
        frame_probe = call_probe(dset_node, "getString", "frametype",
                                 include_engine_failure_details=True)
        if any(isinstance(probe.get("error"), Mapping)
               and probe["error"].get("execution_state_unknown") is True
               for probe in (type_probe, frame_probe)):
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN",
                                         "initial output Solution dataset frame read is unresolved",
                                         stage="post_dispatch")
        actual_type = type_probe.get("value") if type_probe.get("ok") else None
        actual_frame = frame_probe.get("value") if frame_probe.get("ok") else None
        expected_identity = _w21_initial_output_context.get("dataset_identity")
        expected_identity = expected_identity if isinstance(expected_identity, Mapping) else {}
        actual_component = dataset_binding.get("component") if isinstance(dataset_binding, Mapping) else None
        actual_geometry = dataset_binding.get("geometry") if isinstance(dataset_binding, Mapping) else None
        valid_frame = (
            actual_type == "Solution"
            and isinstance(dataset_binding, Mapping)
            and dataset_binding.get("binding_complete") is True
            and actual_component == expected_identity.get("component")
            and actual_geometry == expected_identity.get("geometry")
            and dataset_tag == expected_identity.get("dataset")
            and actual_frame in {"mesh", "material", "spatial", "geometry"}
        )
        initial_dataset_evidence = {
            "status": "VERIFIED" if valid_frame else "UNVERIFIED",
            "dataset": dataset_tag, "dataset_type": actual_type,
            "solution": dataset_binding.get("solution") if isinstance(dataset_binding, Mapping) else None,
            "component": actual_component, "geometry": actual_geometry,
            "frametype": actual_frame if isinstance(actual_frame, str) else None,
            "source": "Solution dataset getType() + getString('frametype') + native dataset binding",
            "binding_complete": dataset_binding.get("binding_complete") is True
                if isinstance(dataset_binding, Mapping) else False,
            "expected_identity": dict(expected_identity),
        }
    if (
        isinstance(dataset_binding, Mapping)
        and isinstance(dataset_binding.get("error"), Mapping)
        and dataset_binding["error"].get("code") == "SOLUTION_MISMATCH"
    ):
        raise PreWriteRefusal(
            "SOLUTION_MISMATCH",
            str(dataset_binding["error"].get("message", "requested solution does not match dataset")),
            details={"dataset_binding": dict(dataset_binding)},
        )
    if (not isinstance(dataset_binding, Mapping)
            or (dataset_binding.get("binding_complete") is not True and not component_free_global)):
        raise PreWriteRefusal(
            "DATASET_BINDING_INCOMPLETE",
            "result.evaluate requires a complete native dataset-to-solution binding",
            details={
                "dataset_binding": dict(dataset_binding) if isinstance(dataset_binding, Mapping) else None,
                "mutation_issued": False,
            },
        )
    # COMSOL 6.4 rejects raw Eval numerical features for Join datasets. The
    # verified multi-source case was refused above before SolutionInfo probes.
    dataset_type = dataset_binding.get("dataset_type") if isinstance(dataset_binding, Mapping) else None
    if dataset_type is None:
        try:
            dataset_type = _call(dset_node, "getType")
        except Exception:
            dataset_type = None
    solution_tag = (solution_spec.get("solution")
                    or (dataset_binding.get("solution") if isinstance(dataset_binding, Mapping) else None))
    if not solution_tag:
        reference_errors: list[dict[str, Any]] = []
        solution_tag = _string_or_none(dset_node, "solution", reference_errors, tag=str(dataset_tag))
        if reference_errors:
            raise PreWriteRefusal(
                "DATASET_REFERENCE_UNREADABLE",
                f"dataset {dataset_tag!r} solution property could not be read",
                details={"dataset_binding": dataset_binding, "read_errors": reference_errors},
            )
        if not solution_tag:
            raise PreWriteRefusal(
                "DATASET_BINDING_INCOMPLETE",
                f"dataset {dataset_tag!r} did not resolve to a solution",
                details={"dataset_binding": dataset_binding, "read_errors": reference_errors},
            )
    # The R9/T07 actual worker transcripts show COMSOL 6.4 publishing an empty
    # outer axis for the attached stationary sequence and rejecting the
    # redundant empty-outer getSolnums([]) diagnostic with FlException
    # Unknown_solution.  This operation's first-UNKNOWN dispatch fence would
    # latch that read-only rejection and report the whole evaluation as
    # EXECUTION_STATE_UNKNOWN before the bounded count-only gate ever runs.
    # A verified bounded count may skip that diagnostic after the live empty
    # outer axis is observed. A directly observed Stationary type also skips
    # it regardless of parameter names or count completeness. This safety skip
    # does not prove a tuple mapping or count; later gates still require the
    # corresponding stronger evidence. The observed time-only empty axis also
    # rejects this probe. Keep the fallback for other parameterized mappings.
    singleton_count_witness: dict[str, Any] | None = None

    def _empty_outer_singleton_witness(
        *, _solution_node: Any | None = None, _solution_info: Any | None = None,
    ) -> bool:
        nonlocal singleton_count_witness
        if singleton_count_witness is None:
            singleton_count_witness = _single_stored_solution_count_observation(
                model, dataset_binding, solution_tag,
                _solution_node=_solution_node, _solution_info=_solution_info,
            )
        witness = singleton_count_witness
        count_witness_verified = (
            witness.get("status") in {
                "VERIFIED_SINGLE_STORED_NUMERIC_COUNT",
                "VERIFIED_SINGLE_ATTACHED_PARAMETRIC_NUMERIC_COUNT",
                "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT",
                "VERIFIED_ATTACHED_STATIONARY_NUMERIC_COUNT",
            }
            and witness.get("witness_kind") in {
                "stored_eigenfrequency_singleton",
                "attached_parametric_frequency_singleton",
                "attached_stationary_count_only_singleton",
                "attached_stationary_count_only",
            }
            and type(witness.get("numeric_solution_count")) is int
            and 1 <= witness["numeric_solution_count"] <= 4096
            and witness.get("solution_axes_pair_mapping_complete") is False
        )
        stationary_type_observed = _stationary_solution_type_directly_observed(witness.get("observation"))
        return (count_witness_verified or stationary_type_observed
                or _time_only_empty_outer_observed(witness.get("observation"), dataset_binding))

    explicit_axes = solution_spec.get("outer") is not None or solution_spec.get("inner") is not None
    solution_binding = _result_solution_binding(
        model,
        solution_tag,
        # An observed empty outer axis cannot substantiate an explicit tuple.
        # Do not issue the known-failing empty diagnostic just to refuse it.
        _skip_empty_outer_tuple_diagnostic=explicit_axes,
        _empty_outer_singleton_witness=None if explicit_axes else _empty_outer_singleton_witness,
    )
    pair_mapping_complete = (
        isinstance(solution_binding, Mapping)
        and solution_binding.get("pair_mapping_complete") is True
    )
    result_binding_identity = _result_binding_identity_snapshot(
        dataset_binding, solution_binding, solution_tag,
    )
    _refuse_unmapped_multi_source_join(
        dataset_binding,
        pair_mapping_complete=pair_mapping_complete,
    )
    strict_selection_enabled = strict_metric_evidence or strict_field_readback
    # Opt-in only: a caller that understands count-scope strict evidence.  The
    # default strict contract is unchanged and still demands the exact tuple.
    strict_count_only = False
    if strict_selection_enabled:
        strict_selection = spec.get("selection")
        if strict_metric_evidence and aggregate in {"none", "global"}:
            raise ExecutionContractError(
                "API_UNSUPPORTED",
                "strict metric evaluation requires an explicit spatial aggregate; global/none has no declared ROI measure",
            )
        if (not isinstance(solution_binding, Mapping) or solution_binding.get("pair_mapping_complete") is not True
                or not solution_binding.get("solnum_pairs")):
            if (isinstance(solution_binding, Mapping) and any(
                isinstance(error, Mapping) and error.get("engine_read_failed") is True
                for error in solution_binding.get("read_errors", [])
            )):
                raise ExecutionContractError("ENGINE_CALL_FAILED", "SolutionInfo axis diagnostic failed")
            if (strict_metric_evidence and not strict_field_readback
                    and strict_count_only_metric_evidence and not explicit_axes
                    and weight_expression is None):
                # An attached Stationary sequence publishes no outer axis, so a
                # strict read is allowed only against the direct singleton
                # witness; the published evidence then carries no tuple claim.
                _empty_outer_singleton_witness()
                if not _strict_attached_stationary_singleton(singleton_count_witness):
                    raise PreWriteRefusal(
                        "SOLUTION_AXIS_METADATA_UNAVAILABLE",
                        "strict metric evaluation requires exact native (outer, inner, solnum) metadata or the "
                        "verified attached Stationary singleton numeric-count witness",
                        details={"count_observation_status": (singleton_count_witness.get("status")
                                                              if isinstance(singleton_count_witness, Mapping) else None),
                                 "count_observation_reasons": (singleton_count_witness.get("reasons")
                                                               if isinstance(singleton_count_witness, Mapping) else None),
                                 "mutation_issued": False},
                    )
                strict_count_only = True
            else:
                raise PreWriteRefusal(
                    "SOLUTION_AXIS_METADATA_UNAVAILABLE",
                    "strict metric evaluation requires exact native (outer, inner, solnum) metadata",
                )
        if (not isinstance(strict_selection, Mapping) or
                not all(name in strict_selection for name in ("component", "geometry", "entity_dimension", "kind"))):
            raise ExecutionContractError(
                "INVALID_SELECTION",
                "strict metric evaluation requires a component-, geometry-, and dimension-bound selection",
            )
    strict_pair: dict[str, Any] | None = None
    strict_selector_readback: dict[str, Any] | None = None
    if strict_field_readback:
        requested_outer = int(solution_spec["outer"])
        requested_inner = int(solution_spec["inner"])
        matching_pairs = [
            pair for pair in solution_binding.get("solnum_pairs", [])
            if isinstance(pair, Mapping)
            and pair.get("outer") == requested_outer
            and pair.get("inner") == requested_inner
        ]
        if len(matching_pairs) != 1:
            raise PreWriteRefusal(
                "SOLUTION_AXIS_METADATA_UNAVAILABLE",
                "strict W21 field readback must resolve exactly one requested outer/inner tuple",
            )
        strict_pair = dict(matching_pairs[0])
        if (isinstance(strict_pair.get("solnum"), bool)
                or not isinstance(strict_pair.get("solnum"), int)
                or strict_pair["solnum"] < 1):
            raise PreWriteRefusal(
                "SOLUTION_AXIS_METADATA_UNAVAILABLE",
                "strict W21 field readback has no valid Solnum for the requested tuple",
            )
        strict_binding = dict(solution_binding)
        strict_binding["outer_indices"] = [requested_outer]
        strict_binding["inner_indices"] = [requested_inner]
        strict_binding["inner_indices_by_outer"] = {requested_outer: [requested_inner]}
        strict_binding["solnum_pairs"] = [strict_pair]
        strict_binding["pair_mapping_complete"] = True
        strict_binding["outer_count"] = 1
        solution_binding = strict_binding
    if solution_spec.get("outer") is not None and not solution_binding:
        raise PreWriteRefusal(
            "SOLUTION_AXIS_METADATA_UNAVAILABLE",
            "outer selection requires SolutionInfo.getSolnum(outer, strict) metadata",
        )
    if not pair_mapping_complete and (
        solution_spec.get("outer") is not None or solution_spec.get("inner") is not None
    ):
        raise PreWriteRefusal(
            "SOLUTION_AXIS_METADATA_UNAVAILABLE",
            "outer/inner selection requires a complete real SolutionInfo pair mapping",
        )

    # Check spatial dimension & axisymmetry
    context = (
        {"component": None, "geometry": None, "length_unit": None,
         "space_dimension": 0, "axisymmetric": False}
        if component_free_global
        else _coordinate_context(model, dset_node, [], dataset_binding=dataset_binding)
    )
    if strict_selection_enabled:
        requested_selection = spec["selection"]
        if (context.get("component") != requested_selection.get("component")
                or context.get("geometry") != requested_selection.get("geometry")):
            raise PreWriteRefusal(
                "INVALID_SELECTION",
                "metric selection component/geometry must match the dataset's resolved native component/geometry",
            )
    is_axisymmetric = bool(context.get("axisymmetric", False))

    # Resolve MeasureSpec and feature type (F02, F03)
    try:
        from ._measure_spec import MeasureSpec
    except Exception:
        import sys
        from pathlib import Path
        repo_dir = str(Path(__file__).resolve().parent.parent) if "__file__" in globals() else "repository"
        if repo_dir not in sys.path:
            sys.path.insert(0, repo_dir)
        from comsol_mcp._measure_spec import MeasureSpec

    entity_dim = spec.get("entity_dim")
    if entity_dim is None:
        dset_type = dataset_type
        if dset_type is None:
            try:
                dset_type = _call(dset_node, "getType")
            except Exception:
                pass
        if dset_type in ("CutPoint1D", "CutPoint2D", "CutPoint3D"):
            entity_dim = 0
        elif dset_type in ("CutLine2D", "CutLine3D"):
            entity_dim = 1
        elif dset_type in ("CutPlane",):
            entity_dim = 2

    _refuse_roi_dimension_outside_geometry(
        entity_dim, context, aggregate=aggregate, selection=spec.get("selection")
    )
    ms = MeasureSpec(
        aggregate=aggregate,
        entity_dim=entity_dim,
        space_dim=int(context.get("space_dimension", 3)),
        is_axisymmetric=is_axisymmetric,
        selection=spec.get("selection"),
    )
    feat_type = ms.feature_type
    evalpoint_point_reads = feat_type == "EvalPoint"
    if evalpoint_point_reads:
        outer_indices = (
            solution_binding.get("outer_indices")
            if isinstance(solution_binding, Mapping) else None
        )
        outer_count = (
            solution_binding.get("outer_count")
            if isinstance(solution_binding, Mapping) else None
        )
        has_outer_indices = (
            isinstance(outer_indices, Sequence)
            and not isinstance(outer_indices, (str, bytes))
        )
        multiple_outer_reads = (
            (len(outer_indices) > 1
             or (not outer_indices and type(outer_count) is int and outer_count > 1))
            if has_outer_indices else type(outer_count) is int and outer_count > 1
        )
        cross_read_path: str | None = None
        if len(expressions) > 1:
            cross_read_path = "multi_expression_evalpoint"
        elif multiple_outer_reads:
            cross_read_path = "multiple_outer_evalpoint_reads"
        elif weight_expression is not None:
            cross_read_path = "weighted_numerator_denominator"
        elif aggregate == "average":
            cross_read_path = "point_sum_measure_denominator"
        elif aggregate == "std":
            cross_read_path = "centered_variance"
        elif aggregate == "rms":
            cross_read_path = "rms_square_integral"
        if cross_read_path is not None:
            raise PreWriteRefusal(
                "POINT_IDENTITY_UNVERIFIED",
                "EvalPoint results that combine independent point reads require an ordered point-identity witness",
                details={
                    "dataset": dataset_tag,
                    "dataset_type": dataset_type,
                    "numerical_feature": feat_type,
                    "cross_read_path": cross_read_path,
                    "point_identity_witness": "UNAVAILABLE",
                    "publish_allowed": False,
                    "mutation_issued": False,
                },
            )

    if pair_mapping_complete:
        _require_result_axes(solution_binding, solution_spec)

    # Native Int*/Av* already aggregate before their result is read. Only
    # Python point sums and mean normalization need retained components so
    # explicit after means T(complete aggregate), rather than sum(T(f)) or
    # T(numerator)/measure. Keep raw none/Eval and all before/preserve paths.
    defer_after_transform = (
        requested_transform_order == "after"
        and complex_mode != "preserve"
        and (
            (ms.entity_dim == 0 and (
                aggregate in ("integral", "average", "std", "rms") or bool(weight_expression)
            ))
            or (aggregate == "average" and (
                bool(weight_expression) or not feat_type.startswith("Av")
            ))
        )
    )

    # Raw Eval allocations and aggregates with incomplete tuple metadata can
    # use an accepted bounded numeric-count witness. Keep count-only evidence
    # separate from SolutionBinding; it never creates axes or a FieldArray.
    single_solution_count_observation: dict[str, Any] | None = None
    count_only_identity: dict[str, Any] | None = None
    count_only_measure = bool(
        not pair_mapping_complete
        and (aggregate != "none" or weight_expression)
    )
    count_only_raw_result = aggregate == "none" and not pair_mapping_complete
    if count_only_measure or count_only_raw_result:
        # HEAD parity: when no empty-outer witness probe ran (the getter was
        # missing, refused, or published non-empty labels), compute the
        # witness here exactly as the original count-only path did; an
        # uncached witness must never be mistaken for a failed one.
        if singleton_count_witness is None:
            singleton_count_witness = _single_stored_solution_count_observation(
                model, dataset_binding, solution_tag
            )
        single_solution_count_observation = singleton_count_witness
        attached_stationary_count = (
            isinstance(single_solution_count_observation, Mapping)
            and single_solution_count_observation.get("status") in {
                "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT",
                "VERIFIED_ATTACHED_STATIONARY_NUMERIC_COUNT",
            }
            and _has_bounded_count_only_witness(single_solution_count_observation)
        )
        nonstationary_singleton_count = (
            isinstance(single_solution_count_observation, Mapping)
            and single_solution_count_observation.get("numeric_solution_count") == 1
            and (
                (single_solution_count_observation.get("status") == "VERIFIED_SINGLE_STORED_NUMERIC_COUNT"
                 and single_solution_count_observation.get("witness_kind") == "stored_eigenfrequency_singleton")
                or (single_solution_count_observation.get("status") == "VERIFIED_SINGLE_ATTACHED_PARAMETRIC_NUMERIC_COUNT"
                    and single_solution_count_observation.get("witness_kind") == "attached_parametric_frequency_singleton")
            )
        )
        if (
            not _has_bounded_count_only_witness(single_solution_count_observation)
            or (count_only_measure and not (attached_stationary_count or nonstationary_singleton_count))
        ):
            raise PreWriteRefusal(
                "SOLUTION_AXES_UNVERIFIED",
                (
                    "an aggregate without complete SolutionBinding metadata requires an exact bounded "
                    "attached-Stationary count or supported Stored/Parametric singleton witness"
                    if count_only_measure
                    else "raw result evaluation requires complete SolutionBinding metadata or an exact bounded numeric-count witness"
                ),
                details={
                    "dataset": dataset_tag,
                    "solution": solution_tag,
                    "count_observation_status": single_solution_count_observation.get("status"),
                    "numeric_solution_count": single_solution_count_observation.get("numeric_solution_count"),
                    "required_count_scope": (
                        "bounded_attached_stationary_or_verified_singleton_numeric_count"
                        if count_only_measure else "bounded_numeric_count"
                    ),
                    "reasons": single_solution_count_observation.get("reasons"),
                    "mutation_issued": False,
                    "getdata_called": False,
                    "publish_allowed": False,
                },
            )
        if count_only_measure or count_only_raw_result:
            count_only_identity = _count_only_identity_snapshot(
                dataset_binding,
                single_solution_count_observation,
                requested_roi_selection=spec.get("selection"),
            )

    count_only_solution_count = (
        single_solution_count_observation.get("numeric_solution_count")
        if count_only_measure and isinstance(single_solution_count_observation, Mapping)
        else None
    )

    def verify_count_only_solution_binding(stage: str) -> None:
        # Count-only results retain their established checks at the native
        # payload boundary. The run-boundary identity checks below belong to
        # complete pair mappings and would otherwise move count-only drift
        # detection earlier than its existing before_getdata stage.
        attempt = _active_unknown_dispatch_attempt()
        if attempt is not None and attempt.first_unknown is not None:
            raise attempt.first_unknown
        if not pair_mapping_complete and (
            count_only_identity is None or stage in {"before_run", "after_run"}
        ):
            return
        current_binding = _resolve_dataset_binding(
            model,
            str(dataset_tag),
            requested_solution=solution_tag if isinstance(solution_tag, str) else None,
        )
        _raise_dataset_binding_unknown(current_binding)
        if pair_mapping_complete:
            current_dataset_identity = _result_binding_identity_snapshot(
                current_binding, None, solution_tag,
            )
            current_dataset_identity["selected_solution"] = result_binding_identity["selected_solution"]
            _require_result_binding_identity(
                current_dataset_identity, result_binding_identity, stage=stage,
            )
            current_solution_binding = _result_solution_binding(
                model,
                solution_tag,
                _skip_empty_outer_tuple_diagnostic=explicit_axes,
                _empty_outer_singleton_witness=(
                    None if explicit_axes else _empty_outer_singleton_witness
                ),
            )
            _raise_solution_binding_unknown(current_solution_binding)
            current_binding_identity = _result_binding_identity_snapshot(
                current_binding, current_solution_binding, solution_tag,
            )
            _require_result_binding_identity(
                current_binding_identity, result_binding_identity, stage=stage,
            )
        if count_only_identity is None:
            return
        current_count = _single_stored_solution_count_observation(
            model, current_binding, solution_tag
        )
        _raise_dataset_binding_unknown(current_count)
        current_identity = _count_only_identity_snapshot(
            current_binding,
            current_count,
            requested_roi_selection=spec.get("selection"),
        )
        if current_identity != count_only_identity:
            details = {
                "stage": stage,
                "before": count_only_identity,
                "after": current_identity,
                "native_read_completed": stage in {
                    "after_native_read", "after_axisymmetric_measure_restore", "before_publish",
                },
                "publish_allowed": False,
            }
            if stage == "before_feature_create":
                raise PreWriteRefusal(
                    "SOLUTION_COUNT_DRIFT",
                    "dataset-to-solution count, identity, study membership or requested ROI selection changed before creating the result feature",
                    details={**details, "mutation_issued": False},
                )
            raise ExecutionContractError(
                "SOLUTION_COUNT_DRIFT",
                "dataset-to-solution count, identity, study membership or requested ROI selection changed around the native result read",
                details=details,
                stage="post_dispatch",
            )

    count_only_point_axis_length: int | None = None

    def validate_count_only_components(
        real: Any,
        imag: Any,
        *,
        status: bool,
        layout: str,
        num_expressions: int,
        role: str,
        expected_solution_count: int | None = None,
    ) -> None:
        """Validate a count-only native row without assigning solution axes."""
        nonlocal count_only_point_axis_length
        if not count_only_measure:
            return
        solution_count = (
            count_only_solution_count
            if expected_solution_count is None else expected_solution_count
        )
        if (isinstance(solution_count, bool) or not isinstance(solution_count, int)
                or not 1 <= solution_count <= 4096):
            raise ExecutionContractError(
                "SOLUTION_AXES_UNVERIFIED",
                f"{role} has no accepted bounded numeric solution count",
            )
        if (not isinstance(real, Sequence) or isinstance(real, (str, bytes))
                or len(real) != num_expressions):
            raise ExecutionContractError(
                "FIELD_ARRAY_SHAPE_MISMATCH",
                f"{role} returned no exact expression axis for the count-only read",
            )
        if layout not in {"expression,solnum", "expression,solnum,point"}:
            raise ExecutionContractError(
                "FIELD_ARRAY_SHAPE_MISMATCH",
                f"{role} returned ambiguous count-only layout {layout!r}",
            )

        point_count: int | None = None
        for expression_index, expression_row in enumerate(real):
            if (not isinstance(expression_row, Sequence) or isinstance(expression_row, (str, bytes))
                    or len(expression_row) != solution_count):
                raise ExecutionContractError(
                    "FIELD_ARRAY_SHAPE_MISMATCH",
                    f"{role} expression {expression_index} has {len(expression_row) if isinstance(expression_row, Sequence) and not isinstance(expression_row, (str, bytes)) else 'no'} native solution rows; the bounded count is {solution_count}",
                )
            if layout == "expression,solnum,point":
                leaves = []
                for solution_position, point_row in enumerate(expression_row):
                    if (not isinstance(point_row, Sequence) or isinstance(point_row, (str, bytes))
                            or not point_row):
                        raise ExecutionContractError(
                            "FIELD_ARRAY_SHAPE_MISMATCH",
                            f"{role} expression {expression_index}, solution row {solution_position} has no explicit point axis",
                        )
                    if point_count is None:
                        point_count = len(point_row)
                    elif len(point_row) != point_count:
                        raise ExecutionContractError(
                            "FIELD_ARRAY_SHAPE_MISMATCH",
                            f"{role} expression rows have different point-axis lengths",
                        )
                    if ms.entity_dim != 0 and len(point_row) != 1:
                        raise ExecutionContractError(
                            "FIELD_ARRAY_SHAPE_MISMATCH",
                            f"{role} spatial aggregate must return one aggregate point, got {len(point_row)}",
                        )
                    leaves.extend(point_row)
            else:
                leaves = list(expression_row)
            for value in leaves:
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(float(value))):
                    raise ExecutionContractError(
                        "INVALID_RESULT",
                        f"{role} contains a non-finite, non-real, or boolean numeric value",
                    )

        if status:
            if imag is None:
                raise ExecutionContractError("COMPLEX_DATA_ERROR", f"{role} complex status has no imaginary component")
            validate_count_only_components(
                imag,
                None,
                status=False,
                layout=layout,
                num_expressions=num_expressions,
                role=f"{role} imaginary component",
                expected_solution_count=solution_count,
            )
        elif imag is not None:
            raise ExecutionContractError("COMPLEX_DATA_ERROR", f"{role} returned imaginary values with a real status")

        if ms.entity_dim == 0:
            if point_count is None:
                raise ExecutionContractError(
                    "FIELD_ARRAY_SHAPE_MISMATCH",
                    f"{role} did not retain its native discrete-point axis",
                )
            if count_only_point_axis_length is None:
                count_only_point_axis_length = point_count
            elif point_count != count_only_point_axis_length:
                raise ExecutionContractError(
                    "FIELD_ARRAY_SHAPE_MISMATCH",
                    f"{role} point-axis length changed across the same count-only selection",
                )

    def run_stationary_measure_feature(
        target_feature: Any,
        *,
        num_expressions: int,
        feature_kind: str,
        point_feature: bool,
        role: str,
        expected_expressions: Sequence[str],
        budget_guard: Any | None = None,
        outer_getters: bool = True,
        expected_solution_count: int | None = None,
    ) -> tuple[Any, Any, bool, str]:
        native_guard = None
        if native_binding_checks_enabled:
            try:
                _native_result_binding_snapshot(
                    target_feature, role=role, expected_expressions=expected_expressions,
                    stage="before_run", outer=None,
                )
            except Exception as exc:
                _raise_preserved_unknown_native_failure(exc)
                raise

            def native_guard(native_feature: Any, stage: str, outer: int | None) -> None:
                try:
                    _native_result_binding_snapshot(
                        native_feature, role=role, expected_expressions=expected_expressions,
                        stage=stage, outer=outer,
                    )
                except Exception as exc:
                    _raise_preserved_unknown_native_failure(exc)
                    raise

        raw = _run_bound_feature(
            target_feature,
            None,
            num_expressions=num_expressions,
            feature_kind=feature_kind,
            point_feature=point_feature,
            budget_guard=budget_guard,
            solution_binding_guard=verify_count_only_solution_binding,
            native_payload_guard=native_guard,
            outer_getters=outer_getters,
            expressions=expected_expressions,
            expression_payload_guard=_native_expression_payload_guard_for(
                role, expected_expressions,
            ),
        )
        validate_count_only_components(
            raw[0], raw[1], status=raw[2], layout=raw[3],
            num_expressions=num_expressions, role=role,
            expected_solution_count=expected_solution_count,
        )
        return raw

    def read_count_only_solution_pair(
        numerator_feature: Any,
        *,
        selected_solnum: int,
        numerator_role: str,
        numerator_expressions: Sequence[str],
        num_expressions: int,
        feature_kind: str,
    ) -> tuple[tuple[Any, Any, bool, str], Any, dict[str, Any]]:
        """Read one numerator and its denominator under the same verified solnum."""
        if meas_feat is None:
            raise ExecutionContractError(
                "ZERO_OR_INVALID_MEASURE",
                "a count-only per-solution aggregate requires its denominator feature",
            )
        expected_expressions = list(numerator_expressions)
        _call(numerator_feature, "set", "expr", expected_expressions)
        numerator_selector = _set_strict_count_only_inner_selector(
            numerator_feature, selected_solnum,
        )
        numerator_raw = run_stationary_measure_feature(
            numerator_feature,
            num_expressions=num_expressions,
            feature_kind=feature_kind,
            point_feature=ms.entity_dim == 0,
            role=numerator_role,
            expected_expressions=expected_expressions,
            expected_solution_count=1,
        )

        _call(meas_feat, "set", "expr", measure_expr)
        measure_selector = _set_strict_count_only_inner_selector(
            meas_feat, selected_solnum,
        )
        if measure_selector != numerator_selector:
            raise ExecutionContractError(
                "SOLUTION_SELECTION_MISMATCH",
                "count-only numerator and denominator selectors differ",
                details={
                    "numerator_selector": numerator_selector,
                    "denominator_selector": measure_selector,
                },
            )
        measure_real, measure_imag, measure_complex, _measure_layout = (
            run_stationary_measure_feature(
                meas_feat,
                num_expressions=1,
                feature_kind=ms.integral_feature_type,
                point_feature=ms.entity_dim == 0,
                role="denominator measure",
                expected_expressions=measure_expr,
                expected_solution_count=1,
            )
        )
        if measure_complex or measure_imag is not None:
            raise ExecutionContractError(
                "COMPLEX_DATA_ERROR",
                "selected count-only measure denominator is unexpectedly complex",
            )
        if ms.entity_dim == 0:
            measure_real = _point_reduce(measure_real, "sum")
        if (not isinstance(measure_real, Sequence)
                or isinstance(measure_real, (str, bytes))
                or len(measure_real) != 1
                or not isinstance(measure_real[0], Sequence)
                or isinstance(measure_real[0], (str, bytes))
                or len(measure_real[0]) != 1):
            raise ExecutionContractError(
                "FIELD_ARRAY_SHAPE_MISMATCH",
                "selected count-only measure does not have one expression and one solution row",
            )
        measure_value = _strict_singleton_value(
            measure_real[0][0],
            label=f"count-only measure[solnum={selected_solnum}]",
        )
        if not _nested_positive(measure_value):
            raise ExecutionContractError(
                "ZERO_OR_INVALID_MEASURE",
                f"selected count-only measure is not positive and finite for solnum {selected_solnum}",
            )
        return numerator_raw, measure_value, numerator_selector

    def collect_count_only_paired_rows(
        numerator_feature: Any,
        *,
        numerator_role: str,
        numerator_expressions: Sequence[str],
        num_expressions: int,
        feature_kind: str,
        transform_numerator: bool = True,
        require_real: bool = False,
    ) -> tuple[list[list[Any]], list[Any]]:
        """Collect bounded rows only after pairing each with its selected measure."""
        if (type(count_only_solution_count) is not int
                or not 1 <= count_only_solution_count <= 4096):
            raise ExecutionContractError(
                "SOLUTION_AXES_UNVERIFIED",
                f"{numerator_role} has no accepted bounded numeric solution count",
            )
        numerator_rows: list[list[Any]] = [[] for _ in range(num_expressions)]
        measure_rows: list[Any] = []
        for solution_position in range(count_only_solution_count):
            selected_raw, measure_value, _selector = read_count_only_solution_pair(
                numerator_feature,
                selected_solnum=solution_position + 1,
                numerator_role=numerator_role,
                numerator_expressions=numerator_expressions,
                num_expressions=num_expressions,
                feature_kind=feature_kind,
            )
            selected_real, selected_imag, selected_complex, _selected_layout = selected_raw
            if require_real and (selected_complex or selected_imag is not None):
                raise ExecutionContractError(
                    "COMPLEX_DATA_ERROR",
                    f"{numerator_role} returned complex data where real values are required",
                )
            if transform_numerator:
                if transform_before_statistics and complex_mode != "preserve":
                    if selected_complex:
                        raise ExecutionContractError(
                            "COMPLEX_DATA_ERROR",
                            f"a selected pre-statistics {numerator_role} still reported complex data",
                        )
                    selected_numerator = selected_real
                else:
                    selected_numerator = _transform_complex_data(
                        selected_real,
                        selected_imag,
                        "preserve" if defer_after_transform else complex_mode,
                        is_complex=selected_complex,
                    )
            else:
                selected_numerator = selected_real
            if ms.entity_dim == 0:
                selected_numerator = _point_reduce(selected_numerator, "sum")
            if (not isinstance(selected_numerator, Sequence)
                    or isinstance(selected_numerator, (str, bytes))
                    or len(selected_numerator) != num_expressions):
                raise ExecutionContractError(
                    "FIELD_ARRAY_SHAPE_MISMATCH",
                    f"selected count-only {numerator_role} has no exact expression axis",
                )
            for expression_index, expression_row in enumerate(selected_numerator):
                if (not isinstance(expression_row, Sequence)
                        or isinstance(expression_row, (str, bytes))
                        or len(expression_row) != 1):
                    raise ExecutionContractError(
                        "FIELD_ARRAY_SHAPE_MISMATCH",
                        f"selected count-only {numerator_role} expression {expression_index} does not have one solution row",
                    )
                numerator_rows[expression_index].append(expression_row[0])
            measure_rows.append(measure_value)
        return numerator_rows, measure_rows

    # Catch a dataset/solution identity or count change before creating a
    # transient feature; the read helper repeats the identity check at each
    # run and numeric payload boundary.
    verify_count_only_solution_binding("before_feature_create")

    ephemeral_tag = _unique_tag(tag_list(numerical_list))
    cleanup: dict[str, Any] = {
        "tag": ephemeral_tag,
        "type_id": feat_type,
        "created": False,
        "removed": False,
        "cleanup_failed": False,
        "error": None,
    }
    cleanup_records: list[dict[str, Any]] = [cleanup]
    _retain_unknown_dispatch_owner(cleanup_records, numerical_list)

    def _new_cleanup_record(tag: str, type_id: str) -> dict[str, Any]:
        record = {
            "tag": tag,
            "type_id": type_id,
            "created": False,
            "removed": False,
            "cleanup_failed": False,
            "error": None,
        }
        cleanup_records.append(record)
        _retain_unknown_dispatch_owner(cleanup_records, record)
        return record

    feature = None
    engine_error = None
    contract_error: ExecutionContractError | None = None
    transformed = None
    is_complex: bool | None = None
    field_array_payload: Any = None
    pending_field_selectors: dict[str, Any] = {}
    strict_native_coordinates: list[list[float]] | None = None
    strict_shape_witness: dict[str, Any] | None = None
    strict_worker_payload_info: dict[str, Any] | None = None
    raw_layout = "expression,solnum,point"
    expression_units: dict[str, Any] = {}
    expression_unit_observation: dict[str, Any] | None = None
    phase_after_transform_applied = False
    phase_after_point_sum_applied = False
    phase_after_measure_division_applied = False
    pre_transform_point_sum_applied = False
    pre_transform_measure_division_applied = False
    unit_setter_called = False
    result_budget_records: list[dict[str, Any]] = []
    result_budget_guard = None
    field_array_is_complex = False
    axisymmetric_measure_evidence: list[dict[str, Any]] = []
    strict_selection_evidence: list[dict[str, Any]] = []
    weight_validation_minima: list[dict[str, Any]] = []
    weight_integral_rule_readbacks: dict[str, dict[str, Any]] = {}
    weight_unit_evidence: dict[str, Any] | None = None
    unit_conversion_evidence: dict[str, Any] | None = None
    unit_conversion_stages: list[dict[str, Any]] = []
    unit_conversion_reader: Any = None
    stationary_native_binding_evidence: list[dict[str, Any]] = []
    stationary_native_feature_baselines: dict[Any, dict[str, Any]] = {}
    stationary_native_roi_identity: dict[str, Any] | None = None
    denominator_tuple_values: dict[tuple[int, int, int], float] | None = None
    # §3: reported in every outcome, including the failure path, so the response
    # never depends on how far the aggregate block got before an error.
    denominator_measure = None
    cross_section_measure = None
    denominator_source = None
    # §3/C05: measured by the empty-selection guard below; pre-initialized because the
    # response is built on the failure path too.
    selection_measure = None
    selection_measure_source = None
    selection_measure_error = None

    count_only_native_binding = bool(
        not pair_mapping_complete and (count_only_measure or count_only_raw_result)
    )
    # Every result.evaluate numeric route now verifies the actual feature
    # binding around payload reads. This evidence does not grant pair axes or
    # strict-metric status; those continue to use their existing independent
    # gates.
    native_binding_checks_enabled = True

    def _native_result_binding_snapshot(
        target_feature: Any,
        *,
        role: str,
        expected_expressions: Sequence[str],
        stage: str,
        outer: int | None,
        baseline_key: Any = None,
        units_request: Any = None,
        units_request_present: bool | None = None,
    ) -> dict[str, Any]:
        nonlocal stationary_native_roi_identity
        data_readback = _call(target_feature, "getString", "data")
        expression_readback = _call(target_feature, "getStringArray", "expr")
        if isinstance(expression_readback, str):
            actual_expressions = [expression_readback]
        elif (isinstance(expression_readback, Sequence)
              and not isinstance(expression_readback, (str, bytes, Mapping))
              and all(isinstance(value, str) for value in expression_readback)):
            actual_expressions = list(expression_readback)
        else:
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_UNVERIFIED",
                f"{role} native expr readback is not a string array",
                details={"stage": stage, "role": role, "publish_allowed": False},
            )
        if data_readback != dataset_tag or actual_expressions != list(expected_expressions):
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_MISMATCH",
                f"{role} actual data/expr readback differs from its verified role binding",
                details={
                    "stage": stage, "role": role, "dataset_readback": data_readback,
                    "dataset_expected": dataset_tag, "expr_readback": actual_expressions,
                    "expr_expected": list(expected_expressions), "publish_allowed": False,
                },
            )

        requested_selection = spec.get("selection")
        selection_map = requested_selection if isinstance(requested_selection, Mapping) else {}
        requested_component = selection_map.get("component")
        requested_geometry = selection_map.get("geometry")
        if (requested_component and context.get("component")
                and requested_component != context.get("component")):
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_MISMATCH",
                f"{role} selection component differs from the dataset's native component",
                details={"stage": stage, "role": role, "publish_allowed": False},
            )
        if (requested_geometry and context.get("geometry")
                and requested_geometry != context.get("geometry")):
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_MISMATCH",
                f"{role} selection geometry differs from the dataset's native geometry",
                details={"stage": stage, "role": role, "publish_allowed": False},
            )
        component_tag = selection_map.get("component") or context.get("component")
        geometry_tag = selection_map.get("geometry") or context.get("geometry")
        entity_dimension = ms.entity_dim
        selection_accessor = getattr(target_feature, "selection", None)
        legacy_selection_unavailable = (
            entity_dimension >= 0
            and feat_type in _API_ONLY_NUMERICAL_TYPES
            and requested_selection is None
            and not callable(selection_accessor)
        )
        if legacy_selection_unavailable:
            roi_identity = {
                "scope": "api_only_default_selection_unverified",
                "component": component_tag,
                "geometry": geometry_tag,
                "entity_dimension": entity_dimension,
                "kind": "unverified_default",
                "named": None,
                "entities": None,
                "is_inheriting": None,
            }
        elif entity_dimension < 0:
            roi_identity = {
                "scope": "global", "component": None, "geometry": None,
                "entity_dimension": entity_dimension, "kind": "global",
                "named": None, "entities": None, "is_inheriting": None,
            }
        else:
            selection_node = _call(target_feature, "selection")
            actual_geometry = _call(selection_node, "geom")
            actual_dimension = _call(selection_node, "dim")
            actual_named = _call(selection_node, "named")
            # 6.4 Selection getter contract (com.comsol.model.LocalSelection):
            # named() returns the referenced named-selection tag, and an empty
            # string means the selection is manual (it refers to no named
            # selection).  A live result.evaluate readback published exactly
            # an empty named() right after geom(tag, dim) + all(), and the
            # old is-not-None gate misread that documented manual
            # marker as a named reference.  Only a non-empty tag counts as a
            # named reference; any other non-string shape stays a mismatch
            # instead of silently passing.
            named_reference = None if actual_named == "" else actual_named
            actual_entities = require_entity_id_array(
                _call(selection_node, "entities"), "NumericalFeature.selection().entities()", allow_empty=True
            )
            inheriting = _call(selection_node, "isInheriting")
            if component_tag is None:
                component_tags = tag_list(_call(model, "component"))
                if len(component_tags) == 1:
                    component_tag = component_tags[0]
            if geometry_tag is None:
                geometry_tag = actual_geometry
            if (not isinstance(component_tag, str) or not component_tag
                    or not isinstance(geometry_tag, str) or not geometry_tag
                    or type(actual_dimension) is not int
                    or actual_dimension != entity_dimension
                    or actual_geometry != geometry_tag
                    or inheriting is not False
                    or not actual_entities):
                raise ExecutionContractError(
                    "NATIVE_RESULT_BINDING_UNVERIFIED",
                    f"{role} actual ROI context/membership readback is incomplete "
                    f"(component={component_tag!r}, geometry_expected={geometry_tag!r}, "
                    f"geometry_readback={actual_geometry!r}, dimension_expected={entity_dimension!r}, "
                    f"dimension_readback={actual_dimension!r}, entity_count={len(actual_entities)}, "
                    f"is_inheriting={inheriting!r})",
                    details={
                        "stage": stage, "role": role, "component": component_tag,
                        "geometry_expected": geometry_tag, "geometry_readback": actual_geometry,
                        "entity_dimension_expected": entity_dimension,
                        "entity_dimension_readback": actual_dimension,
                        "entity_count": len(actual_entities), "is_inheriting": inheriting,
                        "publish_allowed": False,
                    },
                )
            if selection_map:
                declared_dimension = selection_map.get(
                    "entity_dimension", selection_map.get("entity_dim", selection_map.get("dim"))
                )
                if declared_dimension is not None and declared_dimension != actual_dimension:
                    raise ExecutionContractError(
                        "NATIVE_RESULT_BINDING_MISMATCH",
                        f"{role} native ROI dimension differs from the requested selection",
                        details={"stage": stage, "role": role, "publish_allowed": False},
                    )
            selection_kind = selection_map.get("kind")
            selected_name = selection_map.get("named", selection_map.get("name", selection_map.get("tag")))
            selected_entities = selection_map.get("entities")
            all_selected = bool(selection_map.get("all", False)) or selection_kind == "all"
            if selection_kind is None:
                if selected_entities is not None:
                    selection_kind = "explicit"
                elif selected_name is not None:
                    selection_kind = "named"
                else:
                    all_selected = True
                    selection_kind = "all"
            elif selection_kind == "explicit" and selected_entities is None:
                raise ExecutionContractError("INVALID_SELECTION", "explicit selection has no entities")
            elif selection_kind == "named" and selected_name is None:
                selected_name = selection_map.get("tag")
            if isinstance(requested_selection, Sequence) and not isinstance(requested_selection, (str, bytes, Mapping)):
                selection_kind, selected_entities, selected_name, all_selected = "explicit", requested_selection, None, False
            elif requested_selection is None or requested_selection == "all":
                selection_kind, selected_entities, selected_name, all_selected = "all", None, None, True
            if selection_kind == "explicit":
                expected_entities = require_entity_id_array(
                    selected_entities, "spec.selection.entities", allow_empty=False
                )
                if named_reference is not None or actual_entities != expected_entities:
                    raise ExecutionContractError(
                        "NATIVE_RESULT_BINDING_MISMATCH",
                        f"{role} actual ROI membership differs from the explicit request",
                        details={
                            "stage": stage, "role": role, "expected_entities": expected_entities,
                            "actual_entities": actual_entities,
                            "named_readback": actual_named, "publish_allowed": False,
                        },
                    )
            elif selection_kind == "named":
                if named_reference != selected_name:
                    raise ExecutionContractError(
                        "NATIVE_RESULT_BINDING_MISMATCH",
                        f"{role} actual named ROI differs from the request",
                        details={"stage": stage, "role": role, "named_readback": actual_named,
                                 "named_expected": selected_name, "publish_allowed": False},
                    )
            elif selection_kind == "all":
                if named_reference is not None or all_selected is not True:
                    raise ExecutionContractError(
                        "NATIVE_RESULT_BINDING_MISMATCH",
                        f"{role} actual ROI is not the requested all-entity selection",
                        details={"stage": stage, "role": role, "named_readback": actual_named,
                                 "entity_count": len(actual_entities), "publish_allowed": False},
                    )
                # Prove the manual selection really covers the whole geometry
                # at this level instead of accepting any non-empty membership.
                # Selection.entities() is engine-managed membership for the
                # (geometry, dim) context verified above; the 6.4-documented
                # GeomSequence.getNEntities() publishes the entity count per
                # entity dimension of that same geometry (COMSOL 6.4
                # Programming Reference, Geometric Entity Counters: a vector
                # of length space_dim+1).  Equal distinct-cardinality means
                # the manual selection contains every entity of the bound
                # level; a missing or malformed counter stays an explicit
                # UNVERIFIED refusal rather than an inferred pass.
                space_dimension = context.get("space_dimension")
                try:
                    geometry_node = _call(
                        _call(model, "component", component_tag), "geom", actual_geometry)
                    entity_counts = _call(geometry_node, "getNEntities")
                except ExecutionContractError as exc:
                    if exc.code == "API_UNSUPPORTED":
                        raise ExecutionContractError(
                            "NATIVE_RESULT_BINDING_UNVERIFIED",
                            f"{role} geometry entity counters (getNEntities) are unavailable "
                            f"on this engine; all-entity coverage cannot be proven",
                            details={"stage": stage, "role": role,
                                     "component": component_tag, "geometry": actual_geometry,
                                     "publish_allowed": False},
                        ) from exc
                    raise
                if (isinstance(entity_counts, (str, bytes)) or not isinstance(entity_counts, Sequence)
                        or any(type(item) is not int for item in entity_counts)
                        or len(entity_counts) < entity_dimension + 1
                        or (type(space_dimension) is int
                            and len(entity_counts) != space_dimension + 1)):
                    raise ExecutionContractError(
                        "NATIVE_RESULT_BINDING_UNVERIFIED",
                        f"{role} getNEntities readback is not a per-entity-dimension integer vector",
                        details={"stage": stage, "role": role,
                                 "entity_counts": (list(entity_counts)[:8]
                                                   if isinstance(entity_counts, Sequence)
                                                   and not isinstance(entity_counts, (str, bytes))
                                                   else entity_counts),
                                 "publish_allowed": False},
                    )
                geometry_level_count = entity_counts[entity_dimension]
                if len(set(actual_entities)) != geometry_level_count:
                    raise ExecutionContractError(
                        "NATIVE_RESULT_BINDING_MISMATCH",
                        f"{role} actual ROI membership does not cover every entity of the bound geometry level",
                        details={"stage": stage, "role": role,
                                 "component": component_tag, "geometry": actual_geometry,
                                 "entity_dimension": entity_dimension,
                                 "entity_count": len(set(actual_entities)),
                                 "geometry_entity_count": geometry_level_count,
                                 "publish_allowed": False},
                    )
                # The published native_result_binding_evidence must carry the
                # same per-dimension geometry counters the coverage verdict
                # used, bound to the same component/geometry/dimension; the
                # actual entities readback alone cannot show full coverage.
                # The counters join the ROI identity so they participate in
                # the existing before/after payload-read snapshot comparison
                # and the cross-feature common-ROI equality check.
                all_coverage = {
                    "source": "model.component(<component>).geom(<geometry>).getNEntities()",
                    "component": component_tag,
                    "geometry": actual_geometry,
                    "entity_dimension": entity_dimension,
                    "geometry_entity_count": geometry_level_count,
                    "entity_counts_per_dimension": list(entity_counts),
                    "selected_distinct_entity_count": len(set(actual_entities)),
                }
            else:
                raise ExecutionContractError(
                    "API_UNSUPPORTED", f"native count-only binding does not support selection kind {selection_kind!r}"
                )
            roi_identity = {
                "scope": "spatial", "component": component_tag, "geometry": actual_geometry,
                "entity_dimension": actual_dimension, "kind": selection_kind,
                "named": actual_named, "entities": actual_entities,
                "is_inheriting": inheriting,
            }
            if selection_kind == "all":
                roi_identity["all_coverage"] = all_coverage
        requested_units = spec.get("units") if units_request_present is None else units_request
        requested_units_present = (
            "units" in spec if units_request_present is None else units_request_present
        )
        unit_map, unit_observation = _feature_units_and_observation(
            target_feature,
            list(expected_expressions),
            feature_expressions=actual_expressions,
            requested_units=requested_units,
            requested_units_present=requested_units_present,
            setter_called=target_feature is feature and unit_setter_called,
        )
        snapshot = {
            "data": data_readback,
            "expressions": actual_expressions,
            "roi": roi_identity,
            "units": unit_map,
            "unit_observation": unit_observation,
        }
        if stationary_native_roi_identity is None:
            stationary_native_roi_identity = dict(roi_identity)
        elif roi_identity != stationary_native_roi_identity:
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_MISMATCH",
                f"{role} actual ROI differs from the common native ROI used by this result attempt",
                details={"stage": stage, "role": role, "publish_allowed": False},
            )
        feature_key = id(target_feature) if baseline_key is None else baseline_key
        baseline = stationary_native_feature_baselines.get(feature_key)
        if stage == "before_payload_read":
            # A single native feature can legitimately change expr/units for
            # each centered-variance tuple. Bind each payload to the latest
            # actual pre-read snapshot, then compare its immediate readback.
            stationary_native_feature_baselines[feature_key] = dict(snapshot)
        elif stage in {"before_primary_payload_read", "before_secondary_payload_read"}:
            # A secondary numeric getter belongs to the same payload read.
            # Compare with the original pre-read baseline without replacing it;
            # otherwise drift after getData could bless a mixed real/imag pair.
            if baseline is None or snapshot != baseline:
                raise ExecutionContractError(
                    "NATIVE_RESULT_BINDING_DRIFT",
                    f"{role} actual data/expr/ROI/unit binding changed before a primary or secondary numeric read",
                    details={"stage": stage, "role": role, "publish_allowed": False},
                )
        elif stage == "after_payload_read":
            if baseline is None or snapshot != baseline:
                raise ExecutionContractError(
                    "NATIVE_RESULT_BINDING_DRIFT",
                    f"{role} actual data/expr/ROI/unit binding changed around the numeric read",
                    details={"stage": stage, "role": role, "publish_allowed": False},
                )
        stationary_native_binding_evidence.append({
            "role": role, "stage": stage, "outer": outer,
            "feature_tag": _call(target_feature, "tag"),
            "data": data_readback, "expressions": actual_expressions,
            "roi": dict(roi_identity), "unit_readback": unit_map,
            "unit_observation": unit_observation,
            "same_native_feature_pre_post": baseline is not None or stage == "before_payload_read",
            "status": (
                "PARTIAL_API_ONLY_SELECTION_UNVERIFIED"
                if roi_identity.get("scope") == "api_only_default_selection_unverified"
                else "VERIFIED_ACTUAL_NATIVE_BINDING"
            ),
        })
        return snapshot

    def _verify_native_feature_before_run(
        target_feature: Any, *, role: str, expected_expressions: Sequence[str]
    ) -> None:
        if native_binding_checks_enabled:
            try:
                _native_result_binding_snapshot(
                    target_feature, role=role, expected_expressions=expected_expressions,
                    stage="before_run", outer=None,
                )
            except Exception as exc:
                _raise_preserved_unknown_native_failure(exc)
                raise

    def _native_payload_guard_for(role: str, expected_expressions: Sequence[str]) -> Any | None:
        if not native_binding_checks_enabled:
            return None

        def _guard(target_feature: Any, stage: str, outer: int | None) -> None:
            try:
                _native_result_binding_snapshot(
                    target_feature, role=role, expected_expressions=expected_expressions,
                    stage=stage, outer=outer,
                )
            except Exception as exc:
                _raise_preserved_unknown_native_failure(exc)
                raise

        return _guard

    def _native_expression_payload_guard_for(
        role: str, expected_expressions: Sequence[str]
    ) -> Any | None:
        if not native_binding_checks_enabled:
            return None
        expected = list(expected_expressions)

        def _guard(
            target_feature: Any, expression_index: int, stage: str, outer: int | None
        ) -> dict[str, Any]:
            if (type(expression_index) is not int
                    or not 0 <= expression_index < len(expected)):
                raise ExecutionContractError(
                    "NATIVE_RESULT_BINDING_UNVERIFIED",
                    f"{role} EvalPoint expression index is outside the verified binding",
                )
            requested_units = spec.get("units")
            if (isinstance(requested_units, Sequence)
                    and not isinstance(requested_units, (str, bytes, Mapping))
                    and len(requested_units) == len(expected)):
                units_for_expression = [requested_units[expression_index]]
                units_present = "units" in spec
            else:
                units_for_expression = None
                units_present = False
            return _native_result_binding_snapshot(
                target_feature,
                role=role,
                expected_expressions=[expected[expression_index]],
                stage=stage,
                outer=outer,
                baseline_key=(id(target_feature), role, expression_index),
                units_request=units_for_expression,
                units_request_present=units_present,
            )

        return _guard

    def _result_resolve_selection_entities(requested: Mapping[str, Any]) -> dict[str, Any]:
        """Resolve strict ROI membership with result-scope fenced probes."""
        from ._g3_common import all_entities_of_dimension, validate_selection_spec

        resolved = validate_selection_spec(requested, allowed_kinds={"named", "explicit", "all"})
        kind = resolved["kind"]
        if kind == "explicit":
            entities = list(resolved["entities"])
            return {
                "kind": kind, "component": resolved.get("component"),
                "geometry": resolved.get("geometry"),
                "entity_dimension": resolved.get("entity_dimension"),
                "entities": entities, "entity_count": len(entities),
                "source": "caller_explicit",
            }

        component = resolved["component"]
        comp = _call(bound_model(worker, model_tag), "component", component)
        if kind == "all":
            entities = all_entities_of_dimension(
                comp, resolved["entity_dimension"], geometry=resolved["geometry"]
            )
            return {
                "kind": kind, "component": component, "geometry": resolved["geometry"],
                "entity_dimension": resolved["entity_dimension"],
                "entities": entities, "entity_count": len(entities),
                "source": "measure_tool_all",
            }

        geometry = resolved.get("geometry")
        if geometry:
            geom_node = _call(comp, "geom", geometry)
            node = _call(geom_node, "selection", resolved["tag"])
            objects_probe = call_probe(node, "objects")
            objects = ([str(item) for item in objects_probe["value"]]
                       if objects_probe["ok"] and objects_probe["value"] else [])
            if not objects:
                single_probe = call_probe(node, "object")
                if single_probe["ok"] and isinstance(single_probe["value"], str) and single_probe["value"]:
                    objects = [single_probe["value"]]
            entity_ids: set[int] = set()
            for object_tag in objects:
                entity_ids.update(require_entity_id_array(
                    _call(node, "entities", object_tag), "entities(object)", allow_empty=True
                ))
            dimension = resolved.get("entity_dimension")
            if dimension is None:
                dimension_probe = call_probe(node, "dim")
                if (dimension_probe["ok"] and isinstance(dimension_probe["value"], int)
                        and not isinstance(dimension_probe["value"], bool)):
                    dimension = int(dimension_probe["value"])
            return {
                "kind": kind, "component": component, "geometry": geometry,
                "selection_tag": resolved["tag"], "entity_dimension": dimension,
                "objects": objects, "entities": sorted(entity_ids),
                "entity_count": len(entity_ids), "source": "geom_named_selection",
            }

        node = _call(comp, "selection", resolved["tag"])
        dimension_probe = call_probe(node, "dim")
        dimension = (dimension_probe["value"] if dimension_probe["ok"]
                     and isinstance(dimension_probe["value"], int)
                     and not isinstance(dimension_probe["value"], bool)
                     else resolved.get("entity_dimension"))
        geometry_probe = call_probe(node, "geom")
        actual_geometry = (geometry_probe["value"] if geometry_probe["ok"]
                           and isinstance(geometry_probe["value"], str)
                           and geometry_probe["value"] else None)
        entities = require_entity_id_array(
            _call(node, "entities"), "entities()", allow_empty=True
        )
        return {
            "kind": kind, "component": component, "selection_tag": resolved["tag"],
            "entity_dimension": dimension, "entities": entities,
            "entity_count": None, "source": "component_named_selection",
            "geometry": actual_geometry,
        }

    def _apply_feature_selection(target_feature: Any, role: str) -> None:
        if not strict_selection_enabled:
            selection = ms.selection
            if ms.entity_dim < -1 or ms.entity_dim > ms.space_dim:
                raise ExecutionContractError(
                    "INVALID_SELECTION",
                    f"entity dimension {ms.entity_dim} is outside the model space dimension {ms.space_dim}",
                )
            if isinstance(selection, Mapping):
                declared_dim = selection.get(
                    "entity_dim", selection.get("entity_dimension", selection.get("dim"))
                )
                if declared_dim is not None and declared_dim != ms.entity_dim:
                    raise ExecutionContractError(
                        "INVALID_SELECTION",
                        f"selection dimension {declared_dim} does not match entity_dim {ms.entity_dim}",
                    )
                allowed = {
                    "kind", "component", "geometry", "tag", "entities", "all",
                    "named", "name", "entity_dim", "entity_dimension", "dim",
                }
                unknown = set(selection) - allowed
                if unknown:
                    raise ExecutionContractError(
                        "INVALID_SELECTION",
                        f"unsupported selection fields: {', '.join(sorted(unknown))}",
                    )
                kind = selection.get("kind")
                if kind in {"spatial", "objects", "inherited"}:
                    raise ExecutionContractError(
                        "API_UNSUPPORTED",
                        f"selection kind {kind!r} is not supported by numerical feature binding",
                    )
                if kind is not None and kind not in {"named", "explicit", "all"}:
                    raise ExecutionContractError("INVALID_SELECTION", f"unsupported selection kind {kind!r}")
                entities_value = selection.get("entities")
                if entities_value is not None:
                    if (isinstance(entities_value, (str, bytes))
                            or not isinstance(entities_value, Sequence) or not entities_value
                            or any(isinstance(value, bool) or not isinstance(value, int)
                                   or value < 1 for value in entities_value)):
                        raise ExecutionContractError(
                            "INVALID_SELECTION", "selection.entities must be a non-empty positive integer array"
                        )
                    entities = list(entities_value)
                else:
                    entities = None
                all_selected = bool(selection.get("all", False)) or kind == "all"
                named = selection.get("named", selection.get("name", selection.get("tag")))
                if kind == "explicit" and entities is None:
                    raise ExecutionContractError("INVALID_SELECTION", "selection kind 'explicit' requires entities")
                if kind == "named" and named is None:
                    raise ExecutionContractError("INVALID_SELECTION", "selection kind 'named' requires name or tag")
                if kind == "named" and entities is not None:
                    raise ExecutionContractError("INVALID_SELECTION", "selection kind 'named' cannot carry entities")
                if all_selected and (entities is not None or named is not None):
                    raise ExecutionContractError("INVALID_SELECTION", "selection.all cannot be combined with entities or named")
            elif selection is None or selection == "all":
                entities, all_selected, named = None, True, None
            elif isinstance(selection, Sequence) and not isinstance(selection, (str, bytes)):
                if (not selection or any(isinstance(value, bool) or not isinstance(value, int)
                                         or value < 1 for value in selection)):
                    raise ExecutionContractError(
                        "INVALID_SELECTION", "selection array must contain positive integer entity ids"
                    )
                entities, all_selected, named = list(selection), False, None
            else:
                raise ExecutionContractError("INVALID_SELECTION", "selection must be all, named, or explicit entity indices")
            try:
                target_selection = _call(target_feature, "selection")
            except ExecutionContractError as exc:
                if selection is None and exc.code == "API_UNSUPPORTED":
                    return
                raise ExecutionContractError(
                    "SELECTION_APPLY_FAILED", "numerical feature has no usable selection accessor"
                ) from exc
            try:
                if ms.entity_dim >= 0:
                    geometry = (selection.get("geometry") if isinstance(selection, Mapping) else None) or context.get("geometry")
                    if not geometry:
                        geometry = _call(target_selection, "geom")
                    if isinstance(geometry, str) and geometry and type(ms.entity_dim) is int:
                        _call(target_selection, "geom", geometry, ms.entity_dim)
                if named is not None:
                    _call(target_selection, "named", named)
                elif entities is not None:
                    _call(target_selection, "set", entities)
                elif all_selected:
                    _call(target_selection, "all")
            except ExecutionContractError:
                raise
            except Exception as exc:
                raise ExecutionContractError(
                    "SELECTION_APPLY_FAILED",
                    f"selection binding failed: {type(exc).__name__}: {str(exc)[:500]}",
                ) from exc
            return
        from ._g3_common import bind_strict_feature_selection
        requested = dict(spec["selection"])
        expected = _result_resolve_selection_entities(requested)
        record = bind_strict_feature_selection(worker, model_tag, target_feature, requested,
            stage="before_numeric_read", expected=expected, apply=True)
        normalized_entities = record["entities"]
        if strict_selection_evidence and strict_selection_evidence[0]["entities"] != normalized_entities:
            raise ExecutionContractError("SELECTION_READBACK_MISMATCH", "numerical features used different ROI membership")
        strict_selection_evidence.append({"role":role,"feature_tag":str(_call(target_feature,"tag")),
            "source":"actual_transient_numerical_feature",**{k:v for k,v in record.items() if k!="stage"}})

    try:
        feature = _call(numerical_list, "create", ephemeral_tag, feat_type)
        cleanup["created"] = True
        _retain_unknown_dispatch_owner(feature)

        _call(feature, "set", "data", dataset_tag)
        _call(feature, "set", "expr", effective_expressions)
        if spec.get("units"):
            _call(feature, "set", "unit", spec["units"])
            unit_setter_called = True
        _apply_feature_selection(feature, "primary")
        if strict_field_readback:
            assert strict_pair is not None
            requested_outer = int(strict_pair["outer"])
            requested_solnum = int(strict_pair["solnum"])
            strict_selector_readback = _set_strict_eval_selectors(
                feature, dataset_tag, requested_outer, requested_solnum
            )

        try:
            feat_props = list(_call(feature, "properties"))
            if "dataisaxisym" in feat_props:
                if _call(feature, "getString", "dataisaxisym") == "on":
                    is_axisymmetric = True
        except Exception:
            pass

        # Revolved geometric measures apply to positive-dimensional entities.
        # EvalPoint aggregates use an explicit counting measure instead.
        axisymmetric_measure_required = (
            is_axisymmetric and ms.entity_dim > 0
            and aggregate in ("integral", "average", "std", "rms")
        )
        if axisymmetric_measure_required:
            axisymmetric_measure_evidence.append(
                _axisymmetric_measure_readback(feature, role="aggregate")
            )

        # Raw aggregate=none Eval reads are the only result path here that can
        # expose the full [expression][solnum][vertex] payload.  Admit each
        # outer read only after the typed solution axes and the native
        # shape-only point witness have been verified.  Aggregate features and
        # EvalPoint remain on their scalar/counting paths.
        if aggregate == "none" and feat_type == "Eval":
            result_budget_guard = _make_result_budget_guard(
                operation="result.evaluate",
                feature_kind="Eval",
                expressions=expressions,
                binding=solution_binding,
                single_solution_count_observation=single_solution_count_observation,
                count_only_pre_getdata_check=lambda: verify_count_only_solution_binding("before_getdata"),
                max_elements=(W21_FIELD_READBACK_MAX_NUMERIC_SCALARS
                              if strict_field_readback else RESULT_NUMERIC_PAYLOAD_MAX_ELEMENTS),
                max_bytes=(W21_FIELD_READBACK_MAX_JSON_BYTES
                           if strict_field_readback else RESULT_NUMERIC_PAYLOAD_MAX_BYTES),
                include_coordinate_scalars=strict_field_readback,
                records=result_budget_records,
            )
            if strict_field_readback:
                shape_budget_guard = result_budget_guard

                def _strict_field_reader(target_feature: Any, outer: int | None, budget_guard: Any) -> tuple[Any, Any, bool, str]:
                    nonlocal strict_native_coordinates, strict_shape_witness, strict_worker_payload_info
                    assert shape_budget_guard is not None
                    decision = budget_guard(target_feature, outer)
                    witness = decision.get("raw_point_shape_witness")
                    if not isinstance(witness, Mapping):
                        raise ExecutionContractError(
                            "RAW_POINT_SHAPE_UNAVAILABLE",
                            "strict W21 field readback lost its pre-getData coordinate shape witness",
                        )
                    strict_shape_witness = dict(witness)
                    payload = _call_strict_worker_field_readback(target_feature)
                    if not isinstance(payload, Mapping):
                        raise ExecutionContractError("FIELD_READBACK_INVALID_SHAPE", "Worker strict field payload is not an object")
                    expected_complex = _call(target_feature, "isComplex")
                    payload_complex = payload.get("is_complex")
                    if not isinstance(expected_complex, bool) or payload_complex is not expected_complex:
                        raise ExecutionContractError("COMPLEX_STATUS_UNAVAILABLE", "Worker strict field complex status changed")
                    if payload.get("layout") != "expression,solnum,point":
                        raise ExecutionContractError("FIELD_READBACK_INVALID_SHAPE", "Worker strict field payload has an unsupported layout")
                    shape = payload.get("shape")
                    if (not isinstance(shape, Sequence) or isinstance(shape, (str, bytes)) or len(shape) != 3
                            or any(type(value) is not int or value < 1 for value in shape)):
                        raise ExecutionContractError("FIELD_READBACK_INVALID_SHAPE", "Worker strict field payload has an invalid data shape")
                    expected_dim, expected_points = witness["shape"]
                    if (shape != [len(expressions), 1, expected_points]
                            or shape[2] != expected_points
                            or len(payload.get("coordinates", [])) != expected_dim
                            or any(not isinstance(row, Sequence) or isinstance(row, (str, bytes))
                                   or len(row) != expected_points for row in payload.get("coordinates", []))):
                        raise ExecutionContractError(
                            "FIELD_READBACK_SHAPE_MISMATCH",
                            "Worker field/coordinate arrays do not match the exact tuple and preflight shape",
                        )
                    normalized_rows: list[list[float]] = []
                    for row in payload["coordinates"]:
                        normalized_row = []
                        for value in row:
                            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                                raise ExecutionContractError(
                                    "COORDINATE_READBACK_INVALID",
                                    "native coordinate matrix contains a non-finite or non-numeric value",
                                )
                            normalized_row.append(float(value))
                        normalized_rows.append(normalized_row)
                    strict_native_coordinates = normalized_rows
                    scalar_count = payload.get("numeric_scalar_count")
                    payload_bytes = payload.get("json_payload_bytes")
                    if (type(scalar_count) is not int or scalar_count < 0
                            or scalar_count > W21_FIELD_READBACK_MAX_NUMERIC_SCALARS
                            or type(payload_bytes) is not int or payload_bytes < 0
                            or payload_bytes > W21_FIELD_READBACK_MAX_JSON_BYTES):
                        raise ExecutionContractError("FIELD_READBACK_LIMIT_EXCEEDED", "Worker payload limit evidence is missing or over the hard cap")
                    _validate_strict_worker_field_payload_count(payload, scalar_count)
                    strict_worker_payload_info = {
                        "numeric_scalar_count_including_real_imag_and_coordinates": scalar_count,
                        "json_payload_bytes": payload_bytes,
                        "max_numeric_scalars": W21_FIELD_READBACK_MAX_NUMERIC_SCALARS,
                        "max_json_payload_bytes": W21_FIELD_READBACK_MAX_JSON_BYTES,
                        "enforced_in": "PersistentComsolWorker before response encoding",
                    }
                    return payload["real"], payload.get("imag"), payload_complex, "expression,solnum,point"

        primary_native_guard = None
        if native_binding_checks_enabled and not count_only_measure:
            try:
                _native_result_binding_snapshot(
                    feature, role="primary", expected_expressions=effective_expressions,
                    stage="before_run", outer=None,
                )
            except Exception as exc:
                _raise_preserved_unknown_native_failure(exc)
                raise

            def primary_native_guard(native_feature: Any, stage: str, outer: int | None) -> None:
                try:
                    _native_result_binding_snapshot(
                        native_feature, role="primary", expected_expressions=effective_expressions,
                        stage=stage, outer=outer,
                    )
                except Exception as exc:
                    _raise_preserved_unknown_native_failure(exc)
                    raise

        # A mapped feature is scoped to its real SolutionInfo tuple. Count-only
        # stationary aggregates deliberately pass no incomplete binding: the
        # bounded witness constrains native solution rows but creates no axes.
        if count_only_measure:
            raw_real, raw_imag, is_complex, raw_layout = run_stationary_measure_feature(
                feature,
                num_expressions=len(expressions),
                feature_kind=feat_type,
                point_feature=ms.entity_dim == 0,
                role="aggregate",
                expected_expressions=effective_expressions,
                budget_guard=result_budget_guard,
                outer_getters=feat_type not in _API_ONLY_NUMERICAL_TYPES,
            )
        else:
            # A numerical feature is scoped to one outer solution. The helper
            # selects each real outer label and preserves its documented local
            # inner axis; multi-expression EvalPoint reads bind one expression
            # at a time because COMSOL does not document mixed point/expression row order.
            raw_real, raw_imag, is_complex, raw_layout = _run_bound_feature(
                feature,
                solution_binding,
                num_expressions=len(expressions),
                feature_kind=feat_type,
                point_feature=ms.entity_dim == 0,
                budget_guard=result_budget_guard,
                solution_binding_guard=verify_count_only_solution_binding,
                native_payload_guard=primary_native_guard,
                outer_getters=feat_type not in _API_ONLY_NUMERICAL_TYPES,
                strict_field_reader=(_strict_field_reader if strict_field_readback else None),
                expressions=effective_expressions,
                expression_units=(
                    spec.get("units")
                    if isinstance(spec.get("units"), Sequence)
                    and not isinstance(spec.get("units"), (str, bytes, Mapping))
                    else None
                ),
                expression_payload_guard=_native_expression_payload_guard_for(
                    "primary", effective_expressions,
                ),
            )
        expression_units, expression_unit_observation = _feature_units_and_observation(
            feature,
            expressions,
            feature_expressions=effective_expressions,
            requested_units=spec.get("units"),
            requested_units_present="units" in spec,
            setter_called=unit_setter_called,
        )

        if strict_metric_evidence and weight_expression is not None:
            minimum_types = {
                0: "EvalPoint",
                1: "MinLine",
                2: "MinSurface",
                3: "MinVolume",
            }
            minimum_type = minimum_types.get(ms.entity_dim)
            if minimum_type is None:
                raise ExecutionContractError(
                    "API_UNSUPPORTED",
                    "strict weighted metric validation requires a 0D through 3D selection",
                )
            weight_tag = _unique_tag(tag_list(numerical_list))
            weight_cleanup = _new_cleanup_record(weight_tag, minimum_type)
            weight_feature = _call(numerical_list, "create", weight_tag, minimum_type)
            weight_cleanup["created"] = True
            _retain_unknown_dispatch_owner(weight_feature)
            _call(weight_feature, "set", "data", dataset_tag)
            _call(weight_feature, "set", "expr", [weight_expression])
            _apply_feature_selection(weight_feature, "weight_validation")

            if ms.entity_dim > 0:
                try:
                    properties = {str(item) for item in _call(weight_feature, "properties")}
                except Exception as exc:
                    raise ExecutionContractError(
                        "WEIGHT_SAMPLING_UNAVAILABLE",
                        "native minimum feature property inventory is unavailable",
                    ) from exc
                if not {"points", "intorder"} <= properties:
                    raise ExecutionContractError(
                        "WEIGHT_SAMPLING_UNAVAILABLE",
                        "native minimum feature does not expose points and integration-order properties",
                    )
                _call(weight_feature, "set", "points", "integration")
                try:
                    points_readback = _call(weight_feature, "getString", "points")
                except Exception as exc:
                    raise ExecutionContractError(
                        "WEIGHT_SAMPLING_UNAVAILABLE",
                        "native minimum feature sampling rule could not be read back",
                    ) from exc
                if points_readback != "integration":
                    raise ExecutionContractError(
                        "WEIGHT_SAMPLING_MISMATCH",
                        "native minimum feature did not retain points=integration",
                    )
                minimum_order_readback = _verify_weight_minimum_integration_order(weight_feature)
                sampling = {
                    "method": "native_minimum_at_integration_points",
                    "points_property_readback": points_readback,
                    "minimum_intorder_readback": minimum_order_readback,
                    "sampling_order": f"Gauss_integration_points_intorder_{minimum_order_readback}",
                    "scope": "sampled_integration_points_only",
                    "continuous_roi_nonnegativity": "NOT_PROVEN",
                    "integral_rule_configuration": None,
                    "actual_sample_coverage": "UNVERIFIED_NATIVE_GAUSS_POINT_IDENTITIES_NOT_EXPOSED",
                }
            else:
                sampling = {
                    "method": "native_EvalPoint_values_at_selected_point_entities",
                    "points_property_readback": None,
                    "minimum_intorder_readback": None,
                    "sampling_order": "all_selected_point_entities",
                    "scope": "selected_discrete_point_entities",
                    "continuous_roi_nonnegativity": "NOT_APPLICABLE_TO_DISCRETE_SELECTION",
                    "integral_rule_configuration": None,
                    "actual_sample_coverage": "UNVERIFIED_POINT_ROW_TO_ENTITY_IDENTITY_NOT_EXPOSED",
                }

            try:
                from ._solution_binding import SolutionBinding
            except Exception:
                from comsol_mcp._solution_binding import SolutionBinding
            pair_by_key = {
                (int(pair["outer"]), int(pair["inner"])): pair
                for pair in solution_binding.get("solnum_pairs", [])
                if isinstance(pair, Mapping)
                and all(isinstance(pair.get(axis), int) and not isinstance(pair.get(axis), bool)
                        for axis in ("outer", "inner", "solnum"))
            }
            expected_pair_keys = {
                (int(pair["outer"]), int(pair["inner"]))
                for pair in solution_binding.get("solnum_pairs", [])
                if isinstance(pair, Mapping)
            }
            if not pair_by_key or set(pair_by_key) != expected_pair_keys:
                raise ExecutionContractError(
                    "SOLUTION_AXIS_METADATA_UNAVAILABLE",
                    "strict weight minimum requires unique native SolutionInfo tuple bindings",
                )
            for outer, inner in sorted(pair_by_key):
                pair = pair_by_key[(outer, inner)]
                try:
                    _call(weight_feature, "set", "outersolnum", int(outer))
                    _call(weight_feature, "set", "solnum", int(pair["solnum"]))
                    _verify_native_feature_before_run(
                        weight_feature, role="weight_validation", expected_expressions=[weight_expression]
                    )
                except Exception as exc:
                    _raise_preserved_unknown_native_failure(exc)
                    if error_code_of(exc) == "EXECUTION_STATE_UNKNOWN":
                        raise
                    raise ExecutionContractError(
                        "WEIGHT_MINIMUM_READBACK_FAILED",
                        f"native weight minimum did not run for SolutionInfo tuple ({outer}, {inner})",
                    ) from exc
                verify_count_only_solution_binding("before_run")
                try:
                    _call(weight_feature, "run")
                except Exception as exc:
                    _raise_preserved_unknown_native_failure(exc)
                    if error_code_of(exc) == "EXECUTION_STATE_UNKNOWN":
                        raise
                    raise ExecutionContractError(
                        "WEIGHT_MINIMUM_READBACK_FAILED",
                        f"native weight minimum did not run for SolutionInfo tuple ({outer}, {inner})",
                    ) from exc
                verify_count_only_solution_binding("after_run")

                if ms.entity_dim == 0:
                    try:
                        minimum_guard = _native_payload_guard_for(
                            "weight_validation", [weight_expression]
                        )
                        if minimum_guard is not None:
                            minimum_guard(weight_feature, "before_payload_read", int(outer))
                        raw_weight, imag_weight, is_weight_complex, _weight_layout = _feature_components(
                            weight_feature,
                            outer=outer,
                            use_outer_getters=True,
                            pre_getdata_check=lambda: verify_count_only_solution_binding("before_getdata"),
                            native_payload_guard=minimum_guard,
                            feature_kind=minimum_type,
                            num_expressions=1,
                        )
                        if minimum_guard is not None:
                            minimum_guard(weight_feature, "after_payload_read", int(outer))
                        verify_count_only_solution_binding("after_native_read")
                        if is_weight_complex or imag_weight is not None:
                            raise ExecutionContractError(
                                "WEIGHT_MINIMUM_READBACK_FAILED",
                                "native EvalPoint weight samples are unexpectedly complex",
                            )
                        normalized_weight = raw_weight
                        point_count = len(normalized_weight[0][0])
                    except Exception as exc:
                        _raise_preserved_unknown_native_failure(exc)
                        if error_code_of(exc) == "EXECUTION_STATE_UNKNOWN":
                            raise
                        if isinstance(exc, ExecutionContractError):
                            raise
                        raise ExecutionContractError(
                            "WEIGHT_MINIMUM_READBACK_FAILED",
                            "native EvalPoint weight samples could not be read",
                        ) from exc
                    inner_labels = list((solution_binding.get("inner_indices_by_outer") or {}).get(outer, []))
                    if inner not in inner_labels or point_count != len(strict_selection_evidence[-1]["entities"]):
                        raise ExecutionContractError(
                            "FIELD_ARRAY_SHAPE_MISMATCH",
                            "native EvalPoint weights do not cover the exact selected points and solution tuple",
                        )
                    point_values = list(normalized_weight[0][inner_labels.index(inner)])
                    if not point_values:
                        raise ExecutionContractError("WEIGHT_MINIMUM_READBACK_FAILED", "native EvalPoint returned no selected point values")
                    checked_values = []
                    for value in point_values:
                        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                            raise ExecutionContractError("WEIGHT_MINIMUM_READBACK_FAILED", "native EvalPoint weight sample is non-finite or non-real")
                        checked_values.append(float(value))
                    minimum_value = min(checked_values)
                else:
                    try:
                        minimum_guard = _native_payload_guard_for(
                            "weight_validation", [weight_expression]
                        )
                        if minimum_guard is not None:
                            minimum_guard(weight_feature, "before_payload_read", int(outer))
                        raw_weight, imag_weight, is_weight_complex, _weight_layout = _feature_components(
                            weight_feature, outer=outer, use_outer_getters=True,
                            pre_getdata_check=lambda: verify_count_only_solution_binding("before_getdata"),
                            native_payload_guard=minimum_guard,
                            feature_kind=minimum_type,
                            num_expressions=1,
                        )
                        if minimum_guard is not None:
                            minimum_guard(weight_feature, "after_payload_read", int(outer))
                        verify_count_only_solution_binding("after_native_read")
                    except Exception as exc:
                        _raise_preserved_unknown_native_failure(exc)
                        if error_code_of(exc) == "EXECUTION_STATE_UNKNOWN":
                            raise
                        if isinstance(exc, ExecutionContractError):
                            raise
                        raise ExecutionContractError(
                            "WEIGHT_MINIMUM_READBACK_FAILED",
                            f"native weight minimum could not be read for SolutionInfo tuple ({outer}, {inner})",
                        ) from exc
                    if is_weight_complex or imag_weight is not None:
                        raise ExecutionContractError("WEIGHT_MINIMUM_READBACK_FAILED", "native weight minimum is unexpectedly complex")
                    inner_labels = list((solution_binding.get("inner_indices_by_outer") or {}).get(outer, []))
                    cells = _selected_inner_expression_cells(
                        raw_weight,
                        inner_labels=inner_labels,
                        inner=inner,
                        num_expressions=1,
                        label="native weight minimum",
                    )
                    minimum_value = cells[0]
                    if isinstance(minimum_value, bool) or not isinstance(minimum_value, (int, float)) or not math.isfinite(float(minimum_value)):
                        raise ExecutionContractError("WEIGHT_MINIMUM_READBACK_FAILED", "native weight minimum is non-finite or non-real")
                    minimum_value = float(minimum_value)

                if minimum_value < 0.0:
                    raise ExecutionContractError(
                        "NEGATIVE_WEIGHT_READBACK",
                        f"native sampled weight minimum is negative at SolutionInfo tuple ({outer}, {inner})",
                    )
                property_units = _feature_units(weight_feature, [weight_expression])
                unit_property_value = property_units.get(weight_expression)
                if weight_unit_evidence is None:
                    weight_unit_evidence = {
                        "status": "UNVERIFIED",
                        "roi_context_dimensionality": {
                            "status": "UNVERIFIED",
                            "expression": weight_expression,
                            "scope": "selected_numerical_feature_expression_over_dataset_and_selection",
                            "reason": "no unit evaluator binds the expression to the selected numerical-feature context",
                        },
                        "global_parameter_context_unit_readback": _global_parameter_context_unit_readback(
                            model, weight_expression,
                        ),
                        "feature_unit_property_readback": {
                            "value": unit_property_value,
                            "source": "NumericalFeature.getStringArray('unit')",
                            "interpretation": "configuration_readback_or_model_dependent_default",
                            "dimensionality_verified": False,
                        },
                    }
                weight_validation_minima.append({
                    "outer": outer,
                    "inner": inner,
                    "solnum": int(pair["solnum"]),
                    "minimum": float(minimum_value),
                    "global_parameter_context_unit_readback": dict(
                        weight_unit_evidence["global_parameter_context_unit_readback"]
                    ),
                })

        if transform_before_statistics and complex_mode != "preserve":
            if is_complex:
                raise ExecutionContractError(
                    "COMPLEX_DATA_ERROR",
                    "a pre-statistics real/imag/abs/phase expression still reported complex data",
                )
            transformed = raw_real
        else:
            transformed = _transform_complex_data(
                raw_real, raw_imag,
                "preserve" if defer_after_transform else complex_mode,
                is_complex=is_complex,
            )
            phase_after_transform_applied = (
                complex_mode == "phase" and requested_transform_order == "after"
                and not defer_after_transform
            )
        if ms.entity_dim == 0:
            point_operation = None
            if aggregate in ("integral", "average", "std", "rms") or weight_expression:
                point_operation = "sum"
            elif aggregate in ("minimum", "maximum"):
                point_operation = aggregate
            if point_operation is not None:
                transformed = _point_reduce(transformed, point_operation)
                if defer_after_transform and point_operation == "sum":
                    pre_transform_point_sum_applied = True
                if phase_after_transform_applied and point_operation == "sum":
                    phase_after_point_sum_applied = True
        if solution_binding and solution_binding.get("pair_mapping_complete") is True:
            from ._solution_binding import FieldArray
            point_axis_count = _feature_point_count(transformed, raw_layout)
            aggregate_point_axis = aggregate != "none" or bool(weight_expression)
            field_coords, field_units, field_metadata = _field_array_context(
                solution_binding,
                expressions,
                expression_units=expression_units,
                length_unit=("index" if aggregate_point_axis else context.get("length_unit")),
                point_count=point_axis_count,
                point_coordinate_source=("aggregate" if aggregate_point_axis else "numerical-feature"),
            )
            field_metadata.update({
                "requested_expressions": list(expressions),
                "evaluated_expressions": list(effective_expressions),
                "complex_transform_order": requested_transform_order,
            })
            if expression_unit_observation is not None:
                field_metadata["expression_unit_observation"] = expression_unit_observation
            field_array_is_complex = _field_array_is_complex(
                is_complex, complex_mode, aggregate
            )
            # Retained maps are an internal complex representation even for a
            # confirmed real native field. The native status and the final
            # published scalar type remain separate facts.
            internal_field_array_is_complex = defer_after_transform or field_array_is_complex
            if raw_layout.startswith("expression,outer"):
                field_array_payload = FieldArray(
                    transformed,
                    axes=("expression", "outer", "inner", "point"),
                    coords=field_coords,
                    units=field_units,
                    metadata=field_metadata,
                    is_complex=internal_field_array_is_complex,
                )
            else:
                # One-outer engine reads retain a scoped solnum axis.  Map it
                # with the selected outer label; never flatten duplicate inner
                # numbers from another outer into a global dictionary.
                from ._solution_binding import SolutionBinding
                selected_outer = (solution_binding.get("outer_indices") or [None])[0]
                field_array_payload = SolutionBinding.field_array_from_engine(
                    transformed,
                    solution_binding,
                    num_expressions=len(expressions),
                    layout=raw_layout,
                    selected_outer=selected_outer,
                    coords=field_coords,
                    units=field_units,
                    metadata=field_metadata,
                    is_complex=internal_field_array_is_complex,
                )

            if field_array_payload is not None:
                selectors: dict[str, Any] = {}
                if solution_spec.get("outer") is not None:
                    selectors["outer"] = solution_spec["outer"]
                if solution_spec.get("inner") is not None:
                    selectors["inner"] = solution_spec["inner"]
                # Keep the full pair grid through measure/statistics.  In
                # particular, centered variance must use the mean belonging
                # to each real (outer, inner) pair before a response slice is
                # applied.  The selectors are applied after all aggregates.
                pending_field_selectors = selectors
                transformed = field_array_payload.values

        # Denominator measure and statistical calculation (F02, F03)
        def _to_float(v: Any) -> float:
            if isinstance(v, Mapping):
                if set(v) >= {"real", "imag"} and float(v.get("imag", 0.0)) != 0.0:
                    raise ExecutionContractError("INVALID_RESULT", "a complex aggregate cannot be reduced to one real measure")
                v = v.get("real")
            if isinstance(v, (list, tuple)):
                if len(v) != 1:
                    raise ExecutionContractError(
                        "FIELD_ARRAY_SHAPE_MISMATCH",
                        "a multi-expression or multi-solution result requires per-axis handling; only a fully singleton measure may be scalarised",
                    )
                # This is a proof of a singleton expression/solution/point
                # result, not a first-element fallback.  Any non-singleton
                # axis remains an explicit shape error above.
                return _to_float(v[0])
            if v is None:
                raise ExecutionContractError("INVALID_RESULT", "numeric result is missing")
            try:
                number = float(v)
            except (TypeError, ValueError) as exc:
                raise ExecutionContractError("INVALID_RESULT", f"numeric result is not real: {v!r}") from exc
            if not math.isfinite(number):
                raise ExecutionContractError("INVALID_RESULT", f"numeric result is not finite: {number!r}")
            return number

        # ------------------------------------------------------------------
        # §3/C05: an explicitly pinned selection that matches no entity is refused.
        # COMSOL answers an out-of-range entity index with a healthy status and an empty
        # aggregate, so an integral over domain 99 of a two-interval geometry came back as
        # 0.0 with ``ok: true`` -- a vacuous success instead of a measure, and exactly the
        # class of silent fallback this contract refuses.  The measure of the pinned
        # selection is read from the engine and a zero measure fails the call; the
        # statistical aggregates below already read their own measure and refuse zero.
        selection_measure: Any = None
        selection_measure_source: str | None = None
        selection_measure_error: str | None = None
        selection = ms.selection
        _pinned_selection = selection not in (None, "all") and not (
            isinstance(selection, Mapping)
            and bool(selection.get("all"))
            and selection.get("kind") in (None, "all")
            and "entities" not in selection
        ) and not (
            isinstance(selection, Mapping)
            and selection.get("kind") == "all"
            and "entities" not in selection
        )
        if _pinned_selection and ms.entity_dim >= 0 and aggregate in ("integral", "maximum", "minimum"):
            guard_tag = f"{ephemeral_tag}_selmeasure"
            guard_feat = None
            guard_cleanup = _new_cleanup_record(guard_tag, ms.integral_feature_type)
            try:
                guard_feat = _call(numerical_list, "create", guard_tag, ms.integral_feature_type)
                guard_cleanup["created"] = True
                _retain_unknown_dispatch_owner(guard_feat)
                _call(guard_feat, "set", "data", dataset_tag)
                _call(guard_feat, "set", "expr", ["1"])
                _apply_feature_selection(guard_feat, "selection_guard")
                if axisymmetric_measure_required:
                    axisymmetric_measure_evidence.append(
                        _axisymmetric_measure_readback(
                            guard_feat, role="selection_guard"
                        )
                    )
                if ms.entity_dim == 0:
                    if count_only_measure:
                        guard_real, guard_imag, guard_status, guard_layout = run_stationary_measure_feature(
                            guard_feat,
                            num_expressions=1,
                            feature_kind=ms.integral_feature_type,
                            point_feature=True,
                            role="selection measure guard",
                            expected_expressions=["1"],
                            outer_getters=True,
                        )
                    else:
                        _verify_native_feature_before_run(
                            guard_feat, role="selection_guard", expected_expressions=["1"]
                        )
                        guard_real, guard_imag, guard_status, guard_layout = _run_bound_feature(
                            guard_feat,
                            solution_binding,
                            num_expressions=1,
                            feature_kind=ms.integral_feature_type,
                            point_feature=True,
                            solution_binding_guard=verify_count_only_solution_binding,
                            native_payload_guard=_native_payload_guard_for("selection_guard", ["1"]),
                            outer_getters=True,
                        )
                    if guard_status:
                        raise ExecutionContractError("COMPLEX_DATA_ERROR", "point counting measure returned complex data")
                    guard_field_array = None
                    if pair_mapping_complete and solution_binding:
                        from ._solution_binding import SolutionBinding
                        guard_field_array = SolutionBinding.field_array_from_engine(
                            _point_reduce(guard_real, "sum"),
                            solution_binding,
                            num_expressions=1,
                            layout=guard_layout,
                            selected_outer=(solution_binding.get("outer_indices") or [None])[0],
                            is_complex=False,
                        )
                        selection_measure = guard_field_array.values
                    else:
                        reduced_guard = _point_reduce(guard_real, "sum")
                        selection_measure = (
                            reduced_guard if count_only_measure
                            else _to_float(reduced_guard)
                        )
                else:
                    if count_only_measure:
                        guard_real, guard_imag, guard_status, guard_layout = run_stationary_measure_feature(
                            guard_feat,
                            num_expressions=1,
                            feature_kind=ms.integral_feature_type,
                            point_feature=False,
                            role="selection measure guard",
                            expected_expressions=["1"],
                            outer_getters=True,
                        )
                    else:
                        _verify_native_feature_before_run(
                            guard_feat, role="selection_guard", expected_expressions=["1"]
                        )
                        guard_real, guard_imag, guard_status, guard_layout = _run_bound_feature(
                            guard_feat,
                            solution_binding,
                            num_expressions=1,
                            feature_kind=ms.integral_feature_type,
                            solution_binding_guard=verify_count_only_solution_binding,
                            native_payload_guard=_native_payload_guard_for("selection_guard", ["1"]),
                            outer_getters=True,
                        )
                    if guard_status:
                        raise ExecutionContractError("COMPLEX_DATA_ERROR", "selection measure returned complex data")
                    guard_field_array = None
                    if pair_mapping_complete and solution_binding:
                        from ._solution_binding import SolutionBinding
                        guard_field_array = SolutionBinding.field_array_from_engine(
                            guard_real,
                            solution_binding,
                            num_expressions=1,
                            layout=guard_layout,
                            selected_outer=(solution_binding.get("outer_indices") or [None])[0],
                            is_complex=False,
                        )
                        selection_measure = guard_field_array.values
                    else:
                        selection_measure = (
                            guard_real if count_only_measure
                            else _to_float(guard_real)
                        )
                if guard_field_array is not None:
                    guard_selectors: dict[str, Any] = {}
                    if solution_spec.get("outer") is not None:
                        guard_selectors["outer"] = solution_spec["outer"]
                    if solution_spec.get("inner") is not None:
                        guard_selectors["inner"] = solution_spec["inner"]
                    if guard_selectors:
                        selection_measure = guard_field_array.select(**guard_selectors).values
                selection_measure_source = (
                    "EvalPoint samples of 1 reduced by adapter counting-measure sum"
                    if ms.entity_dim == 0
                    else (
                        "engine integral of 1 over the pinned selection "
                        f"({ms.integral_feature_type})"
                    )
                )
            except Exception as exc:
                selection_measure_error = f"{type(exc).__name__}: {exc}"
            finally:
                if guard_cleanup["created"] and not guard_cleanup["removed"]:
                    _remove_ephemeral(numerical_list, guard_tag, guard_cleanup, [])
            if (
                selection_measure is None
                or not _nested_positive(selection_measure)
            ):
                raise ExecutionContractError(
                    "SELECTION_MATCHED_NO_ENTITIES",
                    f"selection {selection!r} matches no entity of the dataset's geometry: the "
                    f"engine measure of that selection is {selection_measure!r} "
                    f"(read error {selection_measure_error!r}), so the aggregate would be a "
                    f"vacuous 0 rather than a measure",
                    details={
                        "selection": selection,
                        "aggregate": aggregate,
                        "entity_dim": ms.entity_dim,
                        "selection_measure": selection_measure,
                        "selection_measure_error": selection_measure_error,
                    },
                )

        if aggregate in ("average", "std", "rms") or weight_expression:
            meas_tag = f"{ephemeral_tag}_meas"
            meas_feat = None
            meas_cleanup = _new_cleanup_record(meas_tag, ms.integral_feature_type)
            m_raw = None
            m_imag = None
            m_status: bool | None = None
            m_layout = "expression,solnum,point"
            m_value: Any = None
            m_read_error: str | None = None
            # §3: the measure integrand is w for a weighted aggregate, 1 otherwise.
            measure_expr = [weight_expression] if weight_expression else ["1"]
            try:
                meas_feat = _call(numerical_list, "create", meas_tag, ms.integral_feature_type)
                meas_cleanup["created"] = True
                _retain_unknown_dispatch_owner(meas_feat)
                _call(meas_feat, "set", "data", dataset_tag)
                _call(meas_feat, "set", "expr", measure_expr)
                _apply_feature_selection(meas_feat, "denominator")
                if strict_metric_evidence and weight_expression is not None and ms.entity_dim > 0:
                    weight_integral_rule_readbacks["denominator"] = _verify_weight_integral_rule(
                        meas_feat, role="denominator",
                    )
                if axisymmetric_measure_required:
                    axisymmetric_measure_evidence.append(
                        _axisymmetric_measure_readback(
                            meas_feat, role="denominator_measure"
                        )
                    )
                if count_only_measure:
                    m_raw, m_imag, m_status, m_layout = run_stationary_measure_feature(
                        meas_feat,
                        num_expressions=1,
                        feature_kind=ms.integral_feature_type,
                        point_feature=ms.entity_dim == 0,
                        role="denominator measure",
                        expected_expressions=measure_expr,
                    )
                else:
                    _verify_native_feature_before_run(
                        meas_feat, role="denominator", expected_expressions=measure_expr
                    )
                    m_raw, m_imag, m_status, m_layout = _run_bound_feature(
                        meas_feat,
                        solution_binding,
                        num_expressions=1,
                        feature_kind=ms.integral_feature_type,
                        point_feature=ms.entity_dim == 0,
                        solution_binding_guard=verify_count_only_solution_binding,
                        native_payload_guard=_native_payload_guard_for("denominator", measure_expr),
                        outer_getters=True,
                    )
                if m_status:
                    raise ExecutionContractError("COMPLEX_DATA_ERROR", "measure denominator is unexpectedly complex")
                if pair_mapping_complete:
                    from ._solution_binding import SolutionBinding
                    m_field_array = SolutionBinding.field_array_from_engine(
                        m_raw,
                        solution_binding,
                        num_expressions=1,
                        layout=m_layout,
                        selected_outer=(solution_binding.get("outer_indices") or [None])[0],
                        is_complex=False,
                    )
                    m_value = m_field_array.values
                else:
                    m_value = m_raw
                if ms.entity_dim == 0:
                    m_value = _point_reduce(m_value, "sum")
            except Exception as exc:
                if (strict_metric_evidence and weight_expression is not None
                        and isinstance(exc, ExecutionContractError)):
                    raise
                if (count_only_measure
                        and isinstance(exc, ExecutionContractError)
                        and exc.code in {"SOLUTION_COUNT_DRIFT", "FIELD_ARRAY_SHAPE_MISMATCH"}):
                    raise
                m_raw = None
                m_value = None
                m_read_error = f"{type(exc).__name__}: {exc}"

            if axisymmetric_measure_required and meas_feat is not None:
                # Measure the meridional cross-section once, then restore the
                # native revolved measure even when the temporary run/read
                # fails.  A broad ``except: pass`` here used to leave
                # ``intvolume``/``intsurface`` off while the surrounding
                # aggregate continued with a stale denominator.
                try:
                    props = list(_call(meas_feat, "properties"))
                except Exception as exc:
                    _raise_preserved_unknown_native_failure(exc)
                    if error_code_of(exc) == "EXECUTION_STATE_UNKNOWN":
                        raise
                    raise ExecutionContractError(
                        "AXISYMMETRY_RESTORE_FAILED",
                        "axisymmetric measure property inventory could not be read before cross-section probing",
                    ) from exc
                native_property = next(
                    (name for name in ("intvolume", "intsurface") if name in props),
                    None,
                )
                if native_property is None:
                    raise ExecutionContractError(
                        "AXISYMMETRY_RESTORE_FAILED",
                        "axisymmetric measure feature exposes neither intvolume nor intsurface during restoration",
                    )
                # Treat the setter as a potentially dispatched mutation: if
                # it fails after entering the engine queue, the restoration
                # attempt still has to run before the error is returned.
                try:
                    _call(meas_feat, "set", native_property, "off")
                    if count_only_measure:
                        verify_count_only_solution_binding("before_native_read")
                    _verify_native_feature_before_run(
                        meas_feat, role="denominator_measure_cross_section",
                        expected_expressions=measure_expr,
                    )
                    verify_count_only_solution_binding("before_run")
                    _call(meas_feat, "run")
                    verify_count_only_solution_binding("after_run")
                    if count_only_measure:
                        cross_section_guard = _native_payload_guard_for(
                            "denominator_measure_cross_section", measure_expr
                        )
                        if cross_section_guard is not None:
                            cross_section_guard(meas_feat, "before_payload_read", None)
                        cs_real, cs_imag, cs_status, cs_layout = _feature_components(
                            meas_feat,
                            pre_getdata_check=lambda: verify_count_only_solution_binding("before_getdata"),
                            native_payload_guard=cross_section_guard,
                            feature_kind=ms.integral_feature_type,
                            num_expressions=1,
                        )
                        if cross_section_guard is not None:
                            cross_section_guard(meas_feat, "after_payload_read", None)
                        verify_count_only_solution_binding("after_native_read")
                        if cs_status:
                            raise ExecutionContractError(
                                "COMPLEX_DATA_ERROR",
                                "axisymmetric cross-section measure is unexpectedly complex",
                            )
                        validate_count_only_components(
                            cs_real, cs_imag, status=cs_status, layout=cs_layout,
                            num_expressions=1, role="denominator cross-section measure",
                        )
                        cross_section_measure = cs_real
                    else:
                        cross_section_guard = _native_payload_guard_for(
                            "denominator_measure_cross_section", measure_expr
                        )
                        if cross_section_guard is not None:
                            cross_section_guard(meas_feat, "before_payload_read", None)
                        cs_raw, cs_imag, cs_status, _cs_layout = _feature_components(
                            meas_feat,
                            pre_getdata_check=lambda: verify_count_only_solution_binding("before_getdata"),
                            native_payload_guard=cross_section_guard,
                            feature_kind=ms.integral_feature_type,
                            num_expressions=1,
                        )
                        if cross_section_guard is not None:
                            cross_section_guard(meas_feat, "after_payload_read", None)
                        verify_count_only_solution_binding("after_native_read")
                        if cs_status or cs_imag is not None:
                            raise ExecutionContractError(
                                "COMPLEX_DATA_ERROR",
                                "axisymmetric cross-section measure is unexpectedly complex",
                            )
                        cross_section_measure = _to_float(cs_raw)
                finally:
                    try:
                        axisymmetric_measure_evidence.append(
                            _axisymmetric_measure_readback(
                                meas_feat, role="denominator_measure_restore"
                            )
                        )
                        _verify_native_feature_before_run(
                            meas_feat, role="denominator_measure_restore",
                            expected_expressions=measure_expr,
                        )
                    except Exception as restore_exc:
                        _raise_preserved_unknown_native_failure(restore_exc)
                        if error_code_of(restore_exc) == "EXECUTION_STATE_UNKNOWN":
                            raise
                        raise ExecutionContractError(
                            "AXISYMMETRY_RESTORE_FAILED",
                            "axisymmetric native measure could not be restored and verified after cross-section probing",
                            details={
                                "native_property": native_property,
                                "cause_code": error_code_of(restore_exc),
                                "cause_message": str(restore_exc)[:500],
                            },
                        ) from restore_exc
                    restore_binding_error: ExecutionContractError | None = None
                    try:
                        verify_count_only_solution_binding("before_run")
                    except ExecutionContractError as binding_exc:
                        if binding_exc.code != "NATIVE_RESULT_BINDING_DRIFT":
                            raise
                        restore_binding_error = binding_exc
                        # Keep the existing restoration run even when the
                        # result binding drifted; its after-run check still
                        # refuses publication. UNKNOWN is never recovered
                        # through this path.
                    try:
                        _call(meas_feat, "run")
                    except Exception as restore_exc:
                        _raise_preserved_unknown_native_failure(restore_exc)
                        if error_code_of(restore_exc) == "EXECUTION_STATE_UNKNOWN":
                            raise
                        raise ExecutionContractError(
                            "AXISYMMETRY_RESTORE_FAILED",
                            "axisymmetric native measure could not be restored and verified after cross-section probing",
                            details={
                                "native_property": native_property,
                                "cause_code": error_code_of(restore_exc),
                                "cause_message": str(restore_exc)[:500],
                            },
                        ) from restore_exc
                    verify_count_only_solution_binding("after_run")
                    if restore_binding_error is not None:
                        raise restore_binding_error
                    if count_only_measure:
                        verify_count_only_solution_binding("after_axisymmetric_measure_restore")

            m_val = m_value
            if m_val is None or not _nested_positive(m_val):
                # §3: the denominator is M = ∫w dμ read from the engine.  A failed
                # read is reported and the operation fails; it is never replaced
                # by 1.0 or by a caller-supplied constant.
                raise ExecutionContractError(
                    "ZERO_OR_INVALID_MEASURE",
                    f"the spatial measure M = ∫w dμ could not be read from the engine "
                    f"(value {m_val!r}, read error {m_read_error!r}); a hardcoded or "
                    f"caller-supplied denominator is not accepted",
                )
            denominator_measure = m_val
            if strict_metric_evidence and weight_expression is not None:
                denominator_tuple_values = _solution_tuple_scalar_values(
                    m_value,
                    solution_binding,
                    label="weighted denominator",
                )
                if any(value <= 0.0 for value in denominator_tuple_values.values()):
                    raise ExecutionContractError(
                        "ZERO_OR_INVALID_MEASURE",
                        "weighted denominator must be strictly positive and finite for every exact selected solution tuple",
                    )
            if ms.entity_dim == 0:
                denominator_source = (
                    f"EvalPoint samples of w={weight_expression!r} reduced by adapter counting-measure sum"
                    if weight_expression
                    else "EvalPoint samples of 1 reduced by adapter counting-measure sum"
                )
            else:
                denominator_source = (
                    f"engine integral of w={weight_expression!r} over the selection"
                    if weight_expression
                    else "engine integral of 1 over the selection"
                )

            # §3: a weighted aggregate uses the numerator ∫w·f dμ over the *same*
            # dataset/selection/solution axes as the measure M = ∫w dμ.
            num_tag = f"{ephemeral_tag}_num"
            num_feat = None
            num_cleanup = _new_cleanup_record(num_tag, ms.integral_feature_type)
            num_layout = "expression,solnum,point"
            if weight_expression:
                try:
                    num_feat = _call(numerical_list, "create", num_tag, ms.integral_feature_type)
                    num_cleanup["created"] = True
                    _retain_unknown_dispatch_owner(num_feat)
                    _call(num_feat, "set", "data", dataset_tag)
                    _call(
                        num_feat,
                        "set",
                        "expr",
                        [f"({weight_expression})*({e})" for e in effective_expressions],
                    )
                    _apply_feature_selection(num_feat, "numerator")
                    if strict_metric_evidence and ms.entity_dim > 0:
                        weight_integral_rule_readbacks["numerator"] = _verify_weight_integral_rule(
                            num_feat, role="numerator",
                        )
                    if axisymmetric_measure_required:
                        axisymmetric_measure_evidence.append(
                            _axisymmetric_measure_readback(
                                num_feat, role="weighted_numerator"
                            )
                        )
                    if count_only_measure:
                        num_real, num_imag, num_status, num_layout = run_stationary_measure_feature(
                            num_feat,
                            num_expressions=len(expressions),
                            feature_kind=ms.integral_feature_type,
                            point_feature=ms.entity_dim == 0,
                            role="weighted numerator",
                            expected_expressions=[f"({weight_expression})*({e})" for e in effective_expressions],
                        )
                    else:
                        numerator_expressions = [
                            f"({weight_expression})*({e})" for e in effective_expressions
                        ]
                        _verify_native_feature_before_run(
                            num_feat, role="numerator", expected_expressions=numerator_expressions
                        )
                        num_real, num_imag, num_status, num_layout = _run_bound_feature(
                            num_feat,
                            solution_binding,
                            num_expressions=len(expressions),
                            feature_kind=ms.integral_feature_type,
                            point_feature=ms.entity_dim == 0,
                            solution_binding_guard=verify_count_only_solution_binding,
                            native_payload_guard=_native_payload_guard_for("numerator", numerator_expressions),
                            outer_getters=True,
                            expressions=numerator_expressions,
                            expression_payload_guard=_native_expression_payload_guard_for(
                                "numerator", numerator_expressions,
                            ),
                        )
                    if transform_before_statistics and complex_mode != "preserve":
                        if num_status:
                            raise ExecutionContractError(
                                "COMPLEX_DATA_ERROR",
                                "a weighted pre-statistics transform still reported complex data",
                            )
                        num_transformed = num_real
                    else:
                        num_transformed = _transform_complex_data(
                            num_real, num_imag,
                            "preserve" if defer_after_transform else complex_mode,
                            is_complex=num_status,
                        )
                    if ms.entity_dim == 0:
                        num_transformed = _point_reduce(num_transformed, "sum")
                        if defer_after_transform:
                            pre_transform_point_sum_applied = True
                        if phase_after_transform_applied:
                            phase_after_point_sum_applied = True
                    if pair_mapping_complete:
                        from ._solution_binding import SolutionBinding
                        transformed = SolutionBinding.field_array_from_engine(
                            num_transformed,
                            solution_binding,
                            num_expressions=len(expressions),
                            layout=num_layout,
                            selected_outer=(solution_binding.get("outer_indices") or [None])[0],
                            is_complex=True if defer_after_transform else num_status,
                        ).values
                    else:
                        transformed = num_transformed
                except Exception as exc:
                    if (isinstance(exc, ExecutionContractError)
                            and (strict_metric_evidence or count_only_measure)):
                        raise
                    raise ExecutionContractError(
                        "ENGINE_CALL_FAILED",
                        f"the weighted numerator ∫w·f dμ could not be evaluated: "
                        f"{type(exc).__name__}: {exc}",
                    )

            if strict_metric_evidence and weight_expression is not None:
                if ms.entity_dim > 0:
                    expected_integral_rule = {
                        "source": "native_numerical_feature_property_set_and_readback",
                        "method": "integration",
                        "intorderactive": "on",
                        "intorder": _STRICT_WEIGHT_INTEGRATION_ORDER,
                    }
                    if (set(weight_integral_rule_readbacks) != {"denominator", "numerator"}
                            or any(rule != expected_integral_rule for rule in weight_integral_rule_readbacks.values())):
                        raise ExecutionContractError(
                            "WEIGHT_SAMPLING_UNVERIFIED",
                            "native numerator and denominator integration configurations do not match the minimum's declared integration rule",
                        )
                    sampling["integral_rule_configuration"] = {
                        "status": "VERIFIED_MATCHING_METHOD_AND_ORDER_READBACKS",
                        "minimum_points": "integration",
                        "minimum_intorder": _STRICT_WEIGHT_INTEGRATION_ORDER,
                        "numerator": dict(weight_integral_rule_readbacks["numerator"]),
                        "denominator": dict(weight_integral_rule_readbacks["denominator"]),
                        "actual_gauss_point_set_identity": "UNVERIFIED_NATIVE_POINT_IDENTITIES_NOT_EXPOSED",
                    }
                else:
                    sampling["integral_rule_configuration"] = {
                        "status": "DISCRETE_POINT_SELECTION_READBACK",
                        "minimum_points": "all_selected_point_entities",
                        "numerator": "EvalPoint_selected_entities",
                        "denominator": "EvalPoint_selected_entities",
                        "actual_point_row_to_entity_identity": "UNVERIFIED_NOT_EXPOSED",
                    }

            def _divide_by_measure(value: Any) -> Any:
                nonlocal phase_after_measure_division_applied, pre_transform_measure_division_applied
                divided = _nested_divide(value, denominator_measure)
                if defer_after_transform:
                    pre_transform_measure_division_applied = True
                if phase_after_transform_applied:
                    phase_after_measure_division_applied = True
                return divided

            def _native_unit_vector(
                roles: set[str],
                *,
                expected_expressions: Sequence[str] | None,
                expression_changed: bool = False,
            ) -> tuple[list[str], list[dict[str, Any]]]:
                rows = [
                    row for row in stationary_native_binding_evidence
                    if row.get("role") in roles and row.get("stage") == "after_payload_read"
                ]
                if not rows:
                    raise ExecutionContractError(
                        "RESULT_UNIT_UNVERIFIED",
                        f"actual {sorted(roles)!r} unit readback is missing after the numeric payload read",
                    )
                vectors: list[list[str]] = []
                for row in rows:
                    actual_expressions = row.get("expressions")
                    unit_map = row.get("unit_readback")
                    if (row.get("data") != dataset_tag or not isinstance(actual_expressions, list)
                            or not isinstance(unit_map, Mapping)
                            or row.get("roi") != stationary_native_roi_identity):
                        raise ExecutionContractError(
                            "RESULT_UNIT_UNVERIFIED",
                            f"actual {sorted(roles)!r} unit readback is not bound to the current data/ROI",
                        )
                    if expected_expressions is not None and actual_expressions != list(expected_expressions):
                        raise ExecutionContractError(
                            "NATIVE_RESULT_BINDING_MISMATCH",
                            f"actual {sorted(roles)!r} expression readback differs from the unit conversion role",
                        )
                    if expression_changed:
                        if len(actual_expressions) != len(expressions):
                            raise ExecutionContractError(
                                "FIELD_ARRAY_SHAPE_MISMATCH",
                                "changed centered expression readback has an unexpected expression axis",
                            )
                        names = actual_expressions
                    else:
                        names = list(expected_expressions or ())
                    vector: list[str] = []
                    for name in names:
                        unit = unit_map.get(name)
                        if type(unit) is not str or not unit or unit != unit.strip():
                            raise ExecutionContractError(
                                "RESULT_UNIT_UNVERIFIED",
                                f"actual {sorted(roles)!r} unit readback is missing or empty for {name!r}",
                                details={"expression": name, "unit_readback": unit,
                                         "unit_readback_is_dimensionless": False},
                            )
                        vector.append(unit)
                    vectors.append(vector)
                if any(vector != vectors[0] for vector in vectors[1:]):
                    raise ExecutionContractError(
                        "RESULT_UNIT_UNVERIFIED",
                        f"actual {sorted(roles)!r} unit readback changed between bound payload cells",
                        details={"readback_vectors": vectors[:16], "rows_truncated": len(vectors) > 16},
                    )
                return vectors[0], rows

            def _convert_unit_tree(
                numerator_value: Any,
                denominator_value: Any,
                *,
                purpose: str,
                operation: str,
                numerator_roles: set[str],
                numerator_expressions: Sequence[str] | None,
                numerator_expression_changed: bool = False,
                denominator_roles: set[str],
                denominator_expressions: Sequence[str],
            ) -> Any:
                nonlocal unit_conversion_reader
                primary_roles = {"aggregate"} if count_only_measure else {"primary"}
                primary_units, primary_rows = _native_unit_vector(
                    primary_roles, expected_expressions=effective_expressions,
                )
                source_units, source_rows = _native_unit_vector(
                    numerator_roles,
                    expected_expressions=numerator_expressions,
                    expression_changed=numerator_expression_changed,
                )
                measure_units, measure_rows = _native_unit_vector(
                    denominator_roles, expected_expressions=denominator_expressions,
                )
                if len(source_units) != len(expressions) or len(primary_units) != len(expressions) or len(measure_units) != 1:
                    raise ExecutionContractError(
                        "FIELD_ARRAY_SHAPE_MISMATCH",
                        "actual numerator, primary, and denominator unit readbacks do not match their expression axes",
                    )
                requested_units = spec.get("units")
                if requested_units is not None:
                    for index, (requested_unit, observed_unit) in enumerate(zip(requested_units, primary_units)):
                        if requested_unit and requested_unit != observed_unit:
                            raise ExecutionContractError(
                                "RESULT_UNIT_UNVERIFIED",
                                f"requested output unit differs from the confirmed primary unit at expression {index}",
                                details={"requested_unit": requested_unit, "primary_unit_readback": observed_unit},
                            )

                max_cells = (W21_FIELD_READBACK_MAX_NUMERIC_SCALARS
                             if strict_field_readback else RESULT_NUMERIC_PAYLOAD_MAX_ELEMENTS)
                plan, cell_count = _plan_result_unit_conversion(
                    numerator_value,
                    denominator_value,
                    expression_count=len(expressions),
                    max_cells=max_cells,
                    operation=operation,
                )
                def _bounded_unit_rows(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
                    bounded: list[dict[str, Any]] = []
                    for row in rows[:16]:
                        roi = row.get("roi")
                        roi_summary: Any = None
                        if isinstance(roi, Mapping):
                            roi_summary = {key: roi.get(key) for key in (
                                "scope", "component", "geometry", "entity_dimension", "kind",
                                "named", "is_inheriting",
                            )}
                            entities = roi.get("entities")
                            if isinstance(entities, list):
                                roi_summary["entity_count"] = len(entities)
                                roi_summary["entities_sha256"] = hashlib.sha256(
                                    json.dumps(entities, separators=(",", ":")).encode("utf-8")
                                ).hexdigest()
                        unit_map = row.get("unit_readback")
                        bounded.append({
                            "role": row.get("role"), "stage": row.get("stage"),
                            "data": row.get("data"),
                            "expressions": list(row.get("expressions", ()))[:16],
                            "roi": roi_summary,
                            "unit_readback": dict(list(unit_map.items())[:16])
                                if isinstance(unit_map, Mapping) else None,
                        })
                    return {"readback_count": len(rows), "truncated": len(rows) > len(bounded),
                            "rows": bounded}

                role_readbacks = {
                    "primary": _bounded_unit_rows(primary_rows),
                    "numerator_or_variance": _bounded_unit_rows(source_rows),
                    "denominator": _bounded_unit_rows(measure_rows),
                }

                def record_conversion_stage(evidence: dict[str, Any]) -> None:
                    unit_conversion_stages.append({
                        "purpose": purpose,
                        "status": evidence["status"],
                        "operation": evidence["operation"],
                        "conversion_cells": evidence["conversion_cells"],
                        "sdk_dispatches": evidence["sdk_dispatches"],
                        "native_unit_readbacks": evidence["native_unit_readbacks"],
                        "sampled_evaluations": evidence["sampled_evaluations"],
                        "sampled_evaluations_truncated": evidence["sampled_evaluations_truncated"],
                    })
                    combined = dict(evidence)
                    combined["conversion_stages"] = [dict(row) for row in unit_conversion_stages]
                    combined["sdk_dispatches"] = sum(
                        int(row["sdk_dispatches"]) for row in unit_conversion_stages
                    )
                    combined["sdk_dispatch_count_scope"] = "total_across_conversion_stages"
                    nonlocal unit_conversion_evidence
                    unit_conversion_evidence = combined

                dimensionless_identity = (
                    all(unit == "1" for unit in primary_units + source_units + measure_units)
                )
                if dimensionless_identity:
                    if operation == "std":
                        converted = _nested_sqrt(_nested_divide(numerator_value, denominator_value))
                    elif operation == "rms":
                        converted = _nested_sqrt(_nested_divide(numerator_value, denominator_value))
                    else:
                        converted = _nested_divide(numerator_value, denominator_value)
                    record_conversion_stage({
                        "status": "IDENTITY_FROM_ACTUAL_DIMENSIONLESS_READBACKS",
                        "operation": operation,
                        "conversion_cells": cell_count,
                        "sdk_dispatches": 0,
                        "native_unit_readbacks": role_readbacks,
                        "sampled_evaluations": [],
                        "sampled_evaluations_truncated": False,
                        "scope": "actual same-data/ROI feature unit properties; literal unit 1 was read back for every role",
                    })
                    return converted

                if unit_conversion_reader is None:
                    unit_conversion_reader = _result_unit_evaluator(worker, model)
                sampled: list[dict[str, Any]] = []
                evaluation_count = 0

                def convert(leaf: _ResultUnitConversionLeaf) -> float:
                    nonlocal evaluation_count
                    index = leaf.expression_index
                    target_unit = primary_units[index]
                    if operation == "std":
                        result = unit_conversion_reader.standard_deviation(
                            leaf.numerator, leaf.denominator, source_units[index],
                            measure_units[0], target_unit,
                        )
                    elif operation == "rms":
                        result = unit_conversion_reader.root_mean_square(
                            leaf.numerator, leaf.denominator, source_units[index],
                            measure_units[0], target_unit,
                        )
                    else:
                        differential = leaf.component == "imag" or (
                            leaf.component is None and complex_mode == "imag"
                        )
                        absolute_magnitude = (
                            complex_mode == "abs" and is_complex is True and leaf.component is None
                        )
                        result = unit_conversion_reader.quotient(
                            leaf.numerator, leaf.denominator, source_units[index],
                            measure_units[0], target_unit,
                            differential=differential,
                            absolute_magnitude=absolute_magnitude,
                        )
                    evaluation_count += 2 if result.get("zero_expression") is not None else 1
                    if len(sampled) < 16:
                        sampled.append({
                            "expression_index": index,
                            "component": leaf.component,
                            **result,
                        })
                    return float(result["value"])

                converted = _apply_result_unit_conversion_plan(plan, convert)
                record_conversion_stage({
                    "status": "TYPED_PARAMBASE_EVALUATE_READBACKS_RETURNED",
                    "operation": operation,
                    "conversion_cells": cell_count,
                    "sdk_dispatches": evaluation_count,
                    "native_unit_readbacks": role_readbacks,
                    "sampled_evaluations": sampled,
                    "sampled_evaluations_truncated": cell_count > len(sampled),
                    "scope": "actual same-data/ROI feature unit properties plus private fixed typed ParamBase.evaluate(String,String) readback",
                })
                return converted

            # The aggregation feature used for the variance/square integrals: the
            # weighted numerator when a weight is given, the measure feature
            # otherwise.  The measure feature's ``expr`` is restored afterwards so
            # the reported measure stays M = ∫w dμ.
            aggregate_feature = num_feat if weight_expression else meas_feat

            if aggregate == "average":
                if weight_expression:
                    numerator_expressions = [
                        f"({weight_expression})*({expression})"
                        for expression in effective_expressions
                    ]
                    count_only_multi_solution_average = (
                        count_only_measure
                        and type(count_only_solution_count) is int
                        and count_only_solution_count > 1
                    )
                    if count_only_multi_solution_average:
                        # The count bounds the rows but does not identify their
                        # order. Read both sides under the same verified solnum.
                        numerator_before_division, measure_rows = collect_count_only_paired_rows(
                            num_feat,
                            numerator_role="weighted numerator",
                            numerator_expressions=numerator_expressions,
                            num_expressions=len(expressions),
                            feature_kind=ms.integral_feature_type,
                        )
                        denominator_measure = [measure_rows]
                        transformed = numerator_before_division
                    else:
                        numerator_before_division = transformed
                    transformed = _divide_by_measure(transformed)
                    if spec.get("units") is not None:
                        transformed = _convert_unit_tree(
                            numerator_before_division, denominator_measure,
                            purpose="weighted_mean_output",
                            operation="quotient",
                            numerator_roles={"weighted numerator"} if count_only_measure else {"numerator"},
                            numerator_expressions=numerator_expressions,
                            denominator_roles={"denominator measure"} if count_only_measure else {"denominator"},
                            denominator_expressions=measure_expr,
                        )
                    else:
                        unit_conversion_evidence = {
                            "status": "NOT_REQUESTED_WEIGHTED_RATIO_UNIT_NOT_NORMALIZED",
                            "operation": "quotient",
                            "conversion_cells": None,
                            "sdk_dispatches": 0,
                            "native_unit_readbacks": "preserved_in_native_result_binding_evidence",
                            "scope": "no spec.units target was requested; output unit is reported as unverified",
                        }
                elif (count_only_measure
                      and type(count_only_solution_count) is int
                      and count_only_solution_count > 1
                      and ms.entity_dim == 0
                      and not feat_type.startswith("Av")):
                    # EvalPoint averages have independent point-sum numerator
                    # and point-count denominator reads; pair both by solnum.
                    numerator_before_division, measure_rows = collect_count_only_paired_rows(
                        feature,
                        numerator_role="primary",
                        numerator_expressions=effective_expressions,
                        num_expressions=len(expressions),
                        feature_kind=feat_type,
                    )
                    denominator_measure = [measure_rows]
                    transformed = _divide_by_measure(numerator_before_division)
                elif feat_type.startswith("Av"):
                    # The Av* feature already returns the mean over the selection;
                    # dividing again would divide by the measure twice.  The rule
                    # is the feature type, not a value comparison: the earlier
                    # ``m_val != _to_float(raw_real)`` heuristic silently skipped
                    # the division whenever the mean happened to equal the
                    # measure (e.g. a constant field f ≡ V).
                    pass
                else:
                    transformed = _divide_by_measure(transformed)

            elif aggregate == "std":
                if aggregate_feature is None:
                    raise ExecutionContractError(
                        "ZERO_OR_INVALID_MEASURE",
                        "the centered variance integral needs the measure feature, which is "
                        "not available",
                    )
                mean_expressions = (
                    [f"({weight_expression})*({expression})" for expression in effective_expressions]
                    if weight_expression else list(effective_expressions)
                )
                count_only_multi_solution_std = (
                    count_only_measure
                    and type(count_only_solution_count) is int
                    and count_only_solution_count > 1
                )
                if count_only_multi_solution_std:
                    # An all-solutions result has no verified row-to-solnum
                    # mapping. Re-evaluate mean and measure independently under
                    # each explicitly read-back solnum selector, then use those
                    # paired values for both the center and variance.
                    mean_feature = (
                        feature
                        if feat_type.startswith("Av") and not weight_expression
                        else aggregate_feature
                    )
                    numerator_role = "weighted numerator" if weight_expression else "aggregate"
                    numerator_rows, measure_rows = collect_count_only_paired_rows(
                        mean_feature,
                        numerator_role=numerator_role,
                        numerator_expressions=mean_expressions,
                        num_expressions=len(expressions),
                        feature_kind=(feat_type if mean_feature is feature else ms.integral_feature_type),
                    )
                    numerator_before_division = numerator_rows
                    denominator_measure = [measure_rows]
                    mean_value = (
                        numerator_before_division
                        if feat_type.startswith("Av") and not weight_expression
                        else _divide_by_measure(numerator_before_division)
                    )
                else:
                    numerator_before_division = transformed
                    if feat_type.startswith("Av") and not weight_expression:
                        mean_value = transformed
                    else:
                        mean_value = _divide_by_measure(transformed)
                if weight_expression or not feat_type.startswith("Av"):
                    mean_value = _convert_unit_tree(
                        numerator_before_division, denominator_measure,
                        purpose="standard_deviation_center",
                        operation="quotient",
                        numerator_roles=(
                            ({"weighted numerator"} if count_only_measure else {"numerator"})
                            if weight_expression else ({"aggregate"} if count_only_measure else {"primary"})
                        ),
                        numerator_expressions=mean_expressions,
                        denominator_roles={"denominator measure"} if count_only_measure else {"denominator"},
                        denominator_expressions=measure_expr,
                    )

                def _mean_for_cell(
                    expression_index: int,
                    outer_position: int | None,
                    inner_position: int | None,
                    count_only_solution_position: int | None = None,
                ) -> Any:
                    if not pair_mapping_complete:
                        if count_only_solution_position is not None:
                            try:
                                expression_row = mean_value[expression_index]
                            except (IndexError, KeyError, TypeError) as exc:
                                raise ExecutionContractError(
                                    "FIELD_ARRAY_SHAPE_MISMATCH",
                                    f"count-only mean has no expression row {expression_index}",
                                ) from exc
                            if (not isinstance(expression_row, Sequence)
                                    or isinstance(expression_row, (str, bytes))
                                    or len(expression_row) != count_only_solution_count):
                                raise ExecutionContractError(
                                    "FIELD_ARRAY_SHAPE_MISMATCH",
                                    f"count-only mean expression {expression_index} does not match the bounded solution count",
                                )
                            return _strict_singleton_value(
                                expression_row[count_only_solution_position],
                                label=(f"mean[expression={expression_index},"
                                       f"count_only_position={count_only_solution_position}]"),
                            )
                        rows = list(mean_value) if isinstance(mean_value, Sequence) and not isinstance(mean_value, (str, bytes)) else [mean_value]
                        if len(rows) == len(expressions):
                            return _strict_singleton_value(
                                rows[expression_index],
                                label=f"mean[expression={expression_index}]",
                            )
                        if len(expressions) == 1:
                            return _strict_singleton_value(mean_value, label="mean")
                        raise ExecutionContractError(
                            "FIELD_ARRAY_SHAPE_MISMATCH",
                            "unbound multi-expression mean has no explicit expression axis",
                        )
                    if outer_position is None or inner_position is None:
                        raise ExecutionContractError("SOLUTION_AXIS_ERROR", "a bound mean needs outer and inner positions")
                    try:
                        cell = mean_value[expression_index][outer_position][inner_position]
                    except (IndexError, KeyError, TypeError) as exc:
                        raise ExecutionContractError(
                            "FIELD_ARRAY_SHAPE_MISMATCH",
                            f"mean has no cell for expression={expression_index}, outer={outer_position}, inner={inner_position}",
                        ) from exc
                    return _strict_singleton_value(
                        cell,
                        label=f"mean[expression={expression_index},outer={outer_position},inner={inner_position}]",
                    )

                def _centered_exprs(
                    outer_position: int | None,
                    inner_position: int | None,
                    count_only_solution_position: int | None = None,
                ) -> list[str]:
                    result: list[str] = []
                    for expression_index, expression in enumerate(effective_expressions):
                        mean_cell = _mean_for_cell(
                            expression_index, outer_position, inner_position,
                            count_only_solution_position,
                        )
                        # expression_units is indexed by the caller's original
                        # expression names; effective_expressions may add
                        # real()/abs()/phase wrappers. Keep the center literal
                        # in the matching actual native unit readback.
                        unit = expression_units.get(expressions[expression_index])
                        centered = _centered_square_expression(
                            expression,
                            mean_cell,
                            unit=unit,
                            scalar_center_is_differential=(complex_mode == "imag"),
                        )
                        if weight_expression:
                            centered = f"({weight_expression})*({centered})"
                        result.append(centered)
                    return result

                try:
                    if pair_mapping_complete:
                        outer_labels = list(solution_binding.get("outer_indices") or [])
                        inner_by_outer = solution_binding.get("inner_indices_by_outer") or {}
                        pair_by_key = {
                            (int(pair["outer"]), int(pair["inner"])): pair
                            for pair in solution_binding.get("solnum_pairs") or []
                        }
                        if not outer_labels or not pair_by_key:
                            raise ExecutionContractError(
                                "SOLUTION_AXIS_METADATA_UNAVAILABLE",
                                "centered variance requires complete outer/inner pair metadata",
                            )
                        centered_value = [
                            [
                                [[0.0] for _inner in inner_by_outer.get(int(outer), [])]
                                for outer in outer_labels
                            ]
                            for _expression in expressions
                        ]
                        for outer_position, outer in enumerate(outer_labels):
                            inner_labels = list(inner_by_outer.get(int(outer), []))
                            for inner_position, inner in enumerate(inner_labels):
                                pair = pair_by_key.get((int(outer), int(inner)))
                                if pair is None:
                                    raise ExecutionContractError(
                                        "SOLUTION_AXIS_METADATA_UNAVAILABLE",
                                        f"missing SolutionInfo pair ({outer}, {inner}) for centered variance",
                                    )
                                centered_expressions = _centered_exprs(outer_position, inner_position)
                                _require_supported_evalpoint_expression_count(
                                    ms.integral_feature_type, len(centered_expressions),
                                )
                                _call(aggregate_feature, "set", "expr", centered_expressions)
                                try:
                                    _call(aggregate_feature, "set", "outersolnum", int(pair["outer"]))
                                    _call(aggregate_feature, "set", "solnum", int(pair["solnum"]))
                                except Exception as exc:
                                    _raise_preserved_unknown_native_failure(exc)
                                    if error_code_of(exc) == "EXECUTION_STATE_UNKNOWN":
                                        raise
                                    raise ExecutionContractError(
                                        "SOLUTION_SELECTION_FAILED",
                                        f"could not select centered variance solution ({pair['outer']}, {pair['inner']})",
                                    ) from exc
                                _verify_native_feature_before_run(
                                    aggregate_feature, role="centered variance",
                                    expected_expressions=centered_expressions,
                                )
                                if not (
                                    ms.integral_feature_type == "EvalPoint"
                                    and len(centered_expressions) > 1
                                ):
                                    verify_count_only_solution_binding("before_run")
                                    _call(aggregate_feature, "run")
                                    verify_count_only_solution_binding("after_run")
                                centered_guard = _native_payload_guard_for(
                                    "centered variance", centered_expressions
                                )
                                if centered_guard is not None:
                                    centered_guard(aggregate_feature, "before_payload_read", int(pair["outer"]))
                                centered_real, centered_imag, centered_status, _centered_layout = _feature_components(
                                    aggregate_feature,
                                    outer=int(pair["outer"]),
                                    use_outer_getters=True,
                                    pre_getdata_check=lambda: verify_count_only_solution_binding("before_getdata"),
                                    native_payload_guard=centered_guard,
                                    feature_kind=ms.integral_feature_type,
                                    num_expressions=len(centered_expressions),
                                    expressions=centered_expressions,
                                    expression_payload_guard=_native_expression_payload_guard_for(
                                        "centered variance", centered_expressions,
                                    ),
                                )
                                if centered_guard is not None:
                                    centered_guard(aggregate_feature, "after_payload_read", int(pair["outer"]))
                                verify_count_only_solution_binding("after_native_read")
                                if centered_status:
                                    raise ExecutionContractError(
                                        "COMPLEX_DATA_ERROR",
                                        "centered variance integral returned complex data",
                                    )
                                if ms.entity_dim == 0:
                                    centered_real = _point_reduce(centered_real, "sum")
                                cells = _selected_inner_expression_cells(
                                    centered_real,
                                    inner_labels=inner_labels,
                                    inner=int(inner),
                                    num_expressions=len(expressions),
                                    label="centered variance",
                                )
                                for expression_index, cell in enumerate(cells):
                                    if isinstance(cell, Mapping):
                                        raise ExecutionContractError(
                                            "COMPLEX_DATA_ERROR",
                                            "centered variance cell must be real",
                                        )
                                    centered_value[expression_index][outer_position][inner_position] = [float(cell)]
                        sq_value = centered_value
                    elif count_only_measure and count_only_solution_count > 1:
                        # The count witness bounds the numerical solution rows,
                        # but does not establish public outer/inner axes. Read
                        # each row only to center its own variance and keep the
                        # count-only response axes unpublished.
                        centered_value = [
                            [[0.0] for _ in range(count_only_solution_count)]
                            for _expression in expressions
                        ]
                        for solution_position in range(count_only_solution_count):
                            centered_expressions = _centered_exprs(
                                None, None, solution_position
                            )
                            _call(aggregate_feature, "set", "expr", centered_expressions)
                            _set_strict_count_only_inner_selector(
                                aggregate_feature, solution_position + 1,
                            )
                            centered_real, centered_imag, centered_status, _centered_layout = (
                                run_stationary_measure_feature(
                                    aggregate_feature,
                                    num_expressions=len(expressions),
                                    feature_kind=ms.integral_feature_type,
                                    point_feature=ms.entity_dim == 0,
                                    role="centered variance",
                                    expected_expressions=centered_expressions,
                                    expected_solution_count=1,
                                )
                            )
                            if centered_status:
                                raise ExecutionContractError(
                                    "COMPLEX_DATA_ERROR",
                                    "centered variance integral returned complex data",
                                )
                            if ms.entity_dim == 0:
                                centered_real = _point_reduce(centered_real, "sum")
                            for expression_index in range(len(expressions)):
                                cell = _strict_singleton_value(
                                    centered_real[expression_index],
                                    label=(f"centered variance[expression={expression_index},"
                                           f"count_only_position={solution_position}]"),
                                )
                                if isinstance(cell, Mapping):
                                    raise ExecutionContractError(
                                        "COMPLEX_DATA_ERROR",
                                        "centered variance cell must be real",
                                    )
                                centered_value[expression_index][solution_position] = [float(cell)]
                        sq_value = centered_value
                    else:
                        centered_expressions = _centered_exprs(None, None)
                        _require_supported_evalpoint_expression_count(
                            ms.integral_feature_type, len(centered_expressions),
                        )
                        _call(aggregate_feature, "set", "expr", centered_expressions)
                        if count_only_measure:
                            verify_count_only_solution_binding("before_native_read")
                        _verify_native_feature_before_run(
                            aggregate_feature, role="centered variance",
                            expected_expressions=centered_expressions,
                        )
                        if not (
                            ms.integral_feature_type == "EvalPoint"
                            and len(centered_expressions) > 1
                        ):
                            verify_count_only_solution_binding("before_run")
                            _call(aggregate_feature, "run")
                            verify_count_only_solution_binding("after_run")
                        centered_guard = _native_payload_guard_for(
                            "centered variance", centered_expressions
                        )
                        if centered_guard is not None:
                            centered_guard(aggregate_feature, "before_payload_read", None)
                        centered_real, centered_imag, centered_status, _centered_layout = _feature_components(
                            aggregate_feature,
                            pre_getdata_check=(
                                (lambda: verify_count_only_solution_binding("before_getdata"))
                                if count_only_measure else None
                            ),
                            native_payload_guard=centered_guard,
                            feature_kind=ms.integral_feature_type,
                            num_expressions=len(centered_expressions),
                            expressions=centered_expressions,
                            expression_payload_guard=_native_expression_payload_guard_for(
                                "centered variance", centered_expressions,
                            ),
                        )
                        if centered_guard is not None:
                            centered_guard(aggregate_feature, "after_payload_read", None)
                        if count_only_measure:
                            verify_count_only_solution_binding("after_native_read")
                        if centered_status:
                            raise ExecutionContractError(
                                "COMPLEX_DATA_ERROR",
                                "centered variance integral returned complex data",
                            )
                        if count_only_measure:
                            validate_count_only_components(
                                centered_real,
                                centered_imag,
                                status=centered_status,
                                layout=_centered_layout,
                                num_expressions=len(expressions),
                                role="centered variance integral",
                            )
                        if ms.entity_dim == 0:
                            centered_real = _point_reduce(centered_real, "sum")
                        if count_only_measure:
                            # Keep verified count-only solution rows and the
                            # aggregate point axis aligned with measured M.
                            # Scalarizing would force a first-value guess or
                            # lose the expression/solution/point shape.
                            sq_value = centered_real
                        else:
                            cells = _single_expression_cells(
                                centered_real,
                                num_expressions=len(expressions),
                                label="centered variance",
                            )
                            sq_value = cells[0] if len(cells) == 1 else cells
                except Exception as exc:
                    _raise_preserved_unknown_native_failure(exc)
                    if error_code_of(exc) == "EXECUTION_STATE_UNKNOWN":
                        raise
                    if isinstance(exc, ExecutionContractError):
                        raise
                    raise ExecutionContractError(
                        "ENGINE_CALL_FAILED",
                        f"the centered variance integral ∫w|f-mean|² dμ could not be evaluated: "
                        f"{type(exc).__name__}: {exc}",
                    )
                second_moment = _divide_by_measure(sq_value)
                # The engine already integrated |f-mean|².  Do not subtract
                # |mean|² from E|f|² here: for large nearly constant fields
                # that cancellation creates a false non-zero std.
                transformed = _nested_sqrt(second_moment)
                transformed = _convert_unit_tree(
                    sq_value, denominator_measure,
                    purpose="standard_deviation_output",
                    operation="std",
                    numerator_roles={"centered variance"},
                    numerator_expressions=None,
                    numerator_expression_changed=True,
                    denominator_roles={"denominator measure"} if count_only_measure else {"denominator"},
                    denominator_expressions=measure_expr,
                )

            elif aggregate == "rms":
                if aggregate_feature is None:
                    raise ExecutionContractError(
                        "ZERO_OR_INVALID_MEASURE",
                        "the square integral ∫w|f|² dμ needs the measure feature, which is not available",
                    )
                if weight_expression:
                    sq_exprs = [f"({weight_expression})*abs(({e}))^2" for e in effective_expressions]
                else:
                    sq_exprs = [f"abs(({e}))^2" for e in effective_expressions]
                try:
                    count_only_multi_solution_rms = (
                        count_only_measure
                        and type(count_only_solution_count) is int
                        and count_only_solution_count > 1
                    )
                    if count_only_multi_solution_rms:
                        sq_value, measure_rows = collect_count_only_paired_rows(
                            aggregate_feature,
                            numerator_role="RMS square integral",
                            numerator_expressions=sq_exprs,
                            num_expressions=len(expressions),
                            feature_kind=ms.integral_feature_type,
                            transform_numerator=False,
                            require_real=True,
                        )
                        denominator_measure = [measure_rows]
                    else:
                        _call(aggregate_feature, "set", "expr", sq_exprs)
                        if count_only_measure:
                            sq_real, sq_imag, sq_status, sq_layout = run_stationary_measure_feature(
                                aggregate_feature,
                                num_expressions=len(expressions),
                                feature_kind=ms.integral_feature_type,
                                point_feature=ms.entity_dim == 0,
                                role="RMS square integral",
                                expected_expressions=sq_exprs,
                            )
                        else:
                            _verify_native_feature_before_run(
                                aggregate_feature, role="RMS square integral", expected_expressions=sq_exprs
                            )
                            sq_real, sq_imag, sq_status, sq_layout = _run_bound_feature(
                                aggregate_feature,
                                solution_binding,
                                num_expressions=len(expressions),
                                feature_kind=ms.integral_feature_type,
                                point_feature=ms.entity_dim == 0,
                                solution_binding_guard=verify_count_only_solution_binding,
                                native_payload_guard=_native_payload_guard_for("RMS square integral", sq_exprs),
                                outer_getters=True,
                                expressions=sq_exprs,
                                expression_payload_guard=_native_expression_payload_guard_for(
                                    "RMS square integral", sq_exprs,
                                ),
                            )
                        if sq_status:
                            raise ExecutionContractError("COMPLEX_DATA_ERROR", "|f|² second moment returned complex data")
                        if pair_mapping_complete:
                            from ._solution_binding import SolutionBinding
                            sq_value = SolutionBinding.field_array_from_engine(
                                sq_real,
                                solution_binding,
                                num_expressions=len(expressions),
                                layout=sq_layout,
                                selected_outer=(solution_binding.get("outer_indices") or [None])[0],
                                is_complex=False,
                            ).values
                        else:
                            sq_value = sq_real
                        if ms.entity_dim == 0:
                            sq_value = _point_reduce(sq_value, "sum")
                except Exception as exc:
                    if (isinstance(exc, ExecutionContractError)
                            and count_only_measure):
                        raise
                    raise ExecutionContractError(
                        "ENGINE_CALL_FAILED",
                        f"the square integral ∫w|f|² dμ could not be evaluated: "
                        f"{type(exc).__name__}: {exc}",
                    )
                transformed = _convert_unit_tree(
                    sq_value, denominator_measure,
                    purpose="root_mean_square_output",
                    operation="rms",
                    numerator_roles={"RMS square integral"},
                    numerator_expressions=sq_exprs,
                    numerator_expression_changed=True,
                    denominator_roles={"denominator measure"} if count_only_measure else {"denominator"},
                    denominator_expressions=measure_expr,
                )

            if meas_feat is not None:
                if meas_cleanup["created"] and not meas_cleanup["removed"]:
                    _remove_ephemeral(numerical_list, meas_tag, meas_cleanup, [])
            if num_feat is not None:
                if num_cleanup["created"] and not num_cleanup["removed"]:
                    _remove_ephemeral(numerical_list, num_tag, num_cleanup, [])

        if defer_after_transform:
            from ._complex_transform import transform_preserved_data
            transformed = transform_preserved_data(transformed, complex_mode)
            phase_after_transform_applied = complex_mode == "phase"

        # SolutionSpec index filtering (T021 / F04).  The aggregate/statistics
        # branches above replace ``transformed`` with the evaluated mean,
        # centered variance, or RMS.  Apply selectors to a FieldArray rebuilt
        # from that final value; selecting the pre-aggregate payload here would
        # silently put the original field back into a std/rms response.
        if field_array_payload is not None:
            field_array_payload = _field_array_with_values(
                field_array_payload,
                transformed,
                is_complex=field_array_is_complex,
                selectors=pending_field_selectors,
            )
            transformed = field_array_payload.values

        inner_spec = solution_spec.get("inner")
        if inner_spec is not None and field_array_payload is None:
            try:
                from ._solution_binding import SolutionBinding
            except Exception:
                from comsol_mcp._solution_binding import SolutionBinding

            transformed = SolutionBinding.slice_solution_axis(
                transformed, inner_spec, num_expressions=len(expressions)
            )

    except Exception as exc:
        if isinstance(exc, ExecutionContractError):
            contract_error = exc
        else:
            engine_error = str(exc)
        transformed = None
    finally:
        attempt = _active_unknown_dispatch_attempt()
        if attempt is not None and attempt.first_unknown is not None:
            for record in cleanup_records:
                if record["created"] and not record["removed"]:
                    # Record the removal the fence withheld, the same way a
                    # blocked later SDK call is recorded, so the attempt shows
                    # which cleanup was prevented instead of leaving no trace.
                    attempt.block(numerical_list, "remove", (record["tag"],))
                    record["cleanup_status"] = "SKIPPED_AFTER_FIRST_UNKNOWN"
                    record["cleanup_skip_reason"] = "a structured UNKNOWN prevents further SDK dispatch"
                    record["cleanup_failed"] = True
                    record["error"] = {
                        "code": "EXECUTION_STATE_UNKNOWN",
                        "message": "ephemeral cleanup was not attempted after structured UNKNOWN",
                    }
        else:
            for record in reversed(cleanup_records):
                if record["created"] and not record["removed"]:
                    _remove_ephemeral(numerical_list, record["tag"], record, [])
        cleanup["children"] = [record for record in cleanup_records if record is not cleanup]
        cleanup["cleanup_failed"] = any(record.get("cleanup_failed") for record in cleanup_records)
        if cleanup["cleanup_failed"] and cleanup.get("error") is None:
            failed = next((record for record in cleanup_records if record.get("cleanup_failed")), None)
            cleanup["error"] = failed.get("error") if failed else {"code": "EXECUTION_STATE_UNKNOWN", "message": "ephemeral cleanup failed"}

    if contract_error is not None:
        attempt = _active_unknown_dispatch_attempt()
        if attempt is not None and attempt.first_unknown is not None:
            raise attempt.first_unknown
        if cleanup["cleanup_failed"]:
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                "result evaluation failed and ephemeral cleanup could not be verified",
                details={
                    "operation_error": {
                        "code": contract_error.code,
                        "message": str(contract_error),
                        "safe_retry": getattr(contract_error, "safe_retry", False),
                    },
                    "cleanup": cleanup,
                    "publish_allowed": False,
                },
            ) from contract_error
        if isinstance(contract_error, _ResultBindingDrift):
            if _bind_result_binding_drift_proof(
                contract_error,
                operation="result.evaluate",
                cleanup_records=cleanup_records,
                cleanup_failed=cleanup["cleanup_failed"],
                attempt=attempt,
            ):
                raise contract_error
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                "result binding drift could not be certified after transient-feature cleanup",
                stage="post_dispatch",
                details={
                    "operation_error": contract_error.as_dict(),
                    "cleanup": cleanup,
                    "publish_allowed": False,
                },
            ) from contract_error
        raise contract_error

    # The feature property describes the native expression/configuration.  It
    # must remain available to native readback evidence even when Python has
    # replaced those values with a phase angle.
    output_expression_units = dict(expression_units)
    value_unit_derivation: dict[str, Any] | None = None
    if transformed is not None and phase_after_transform_applied:
        # The native denominator's unit is not established. A positive value,
        # including 1, cannot prove that division preserved radians.
        output_unit = None if phase_after_measure_division_applied else "rad"
        output_expression_units = {str(expression): output_unit for expression in expressions}
        value_unit_derivation = {
            "source": "PYTHON_MATH_ATAN2",
            "scope": "final_values; scalar phase follows the complete existing aggregate",
            "output_unit": output_unit,
            "status": ("UNVERIFIED_POST_PHASE_MEASURE_DIVISION"
                       if phase_after_measure_division_applied else "DERIVED_PYTHON_PHASE_RADIANS"),
            "complex_transform_order": "after",
            "scalar_intermediate": {
                "source": "PYTHON_MATH_ATAN2",
                "output_unit": "rad",
                "phase_convention": {"interval": "[-pi, pi]", "zero_magnitude_value": 0.0},
            },
            "preprocessing": {
                "point_sum_applied": pre_transform_point_sum_applied,
                "measure_division_applied": pre_transform_measure_division_applied,
                "denominator_source": denominator_source if pre_transform_measure_division_applied else None,
            },
            "postprocessing": {
                "point_sum_applied": phase_after_point_sum_applied,
                "measure_division_applied": phase_after_measure_division_applied,
                "denominator_source": denominator_source if phase_after_measure_division_applied else None,
            },
            "final_range_guarantee": (
                "[-pi, pi]" if not phase_after_point_sum_applied and not phase_after_measure_division_applied else None
            ),
            "native_unit_conversion": "UNVERIFIED",
            "physical_dimensionality": "UNVERIFIED",
        }
    elif (transformed is not None and aggregate == "average" and weight_expression is not None
          and spec.get("units") is None):
        # Without an explicit target, the weighted quotient can have a unit
        # different from the primary expression. Preserve the numeric result
        # while leaving that output-unit claim unverified.
        output_expression_units = {str(expression): None for expression in expressions}
    if field_array_payload is not None and transformed is not None:
        field_array_payload = _field_array_with_values(
            field_array_payload,
            transformed,
            is_complex=field_array_is_complex,
        )
        field_array_payload.units["expression"] = dict(output_expression_units)
        field_array_payload.metadata.update({
            "expression_units": dict(output_expression_units),
            "native_expression_units": dict(expression_units),
            "unit_readback_scope": "native_numerical_feature_property",
        })
        if value_unit_derivation is not None:
            field_array_payload.metadata["value_unit_derivation"] = dict(value_unit_derivation)

    public_values = (
        _legacy_aggregate_public_values(
            transformed,
            feature_kind=feat_type,
            aggregate=aggregate,
            layout=raw_layout,
            entity_dimension=ms.entity_dim,
        )
        if transformed is not None and field_array_payload is None else transformed
    )
    total_elements = _count_elements(public_values)
    artifact_meta = None
    if (
        engine_error is None
        and not cleanup["cleanup_failed"]
        and (storage == "artifact" or (storage == "auto" and total_elements > AUTO_ARTIFACT_ELEMENT_LIMIT))
    ):
        artifact_eval_context: dict[str, Any] = {
            "expressions": expressions,
            "dataset": dataset_tag,
            "solution": solution_tag,
            "complex_mode": complex_mode,
            "is_complex": is_complex,
            "complex_transform_order": requested_transform_order,
            "aggregate": aggregate,
            "evaluated_expressions": list(effective_expressions),
            "expression_units": dict(output_expression_units),
            "native_expression_units": dict(expression_units),
        }
        if value_unit_derivation is not None:
            artifact_eval_context["value_unit_derivation"] = dict(value_unit_derivation)
        if expression_unit_observation is not None:
            artifact_eval_context["expression_unit_observation"] = expression_unit_observation
        if field_array_payload is not None:
            artifact_eval_context["field_array"] = field_array_payload.to_dict()

        artifact_meta = _export_to_artifact(
            public_values,
            dataset_tag,
            project_root=trusted_project_root(worker),
            eval_context=artifact_eval_context,
        )
        artifact_meta["auto_artifact_element_limit"] = AUTO_ARTIFACT_ELEMENT_LIMIT
        artifact_meta["requested_storage"] = storage
        result_payload = {
            "artifact": artifact_meta,
            "storage": "artifact",
        }
    else:
        result_payload = {
            "values": public_values,
            "storage": "inline",
        }

    strict_metric_result = None
    if strict_metric_evidence and strict_count_only:
        # Count-only strict scope: the attached Stationary sequence publishes
        # no outer axis, so this evidence binds the aggregate to the verified
        # numeric singleton and never to an (outer, inner, solnum) tuple.  The
        # stored-solution axis below is a one-based count position.
        if (not isinstance(public_values, list) or len(public_values) != 1
                or not isinstance(public_values[0], list) or len(public_values[0]) != 1
                or not isinstance(public_values[0][0], list) or len(public_values[0][0]) != 1):
            raise ExecutionContractError(
                "FIELD_ARRAY_SHAPE_MISMATCH",
                "strict count-only metric result must publish exactly one aggregate value for one expression",
                stage="post_dispatch",
            )
        count_only_leaf = public_values[0][0][0]
        count_only_is_complex = isinstance(count_only_leaf, Mapping)
        if count_only_is_complex:
            if (set(count_only_leaf) != {"real", "imag"}
                    or any(isinstance(count_only_leaf.get(key), bool)
                           or not isinstance(count_only_leaf.get(key), (int, float))
                           or not math.isfinite(float(count_only_leaf[key]))
                           for key in ("real", "imag"))):
                raise ExecutionContractError(
                    "INVALID_RESULT",
                    "strict count-only metric complex value is malformed or non-finite",
                    stage="post_dispatch",
                )
        elif (isinstance(count_only_leaf, bool) or not isinstance(count_only_leaf, (int, float))
                or not math.isfinite(float(count_only_leaf))):
            raise ExecutionContractError(
                "INVALID_RESULT",
                "strict count-only metric value is not a finite real scalar",
                stage="post_dispatch",
            )
        if engine_error is not None or cleanup["cleanup_failed"]:
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                "strict metric evaluation did not complete with verified engine and cleanup status",
                stage="post_dispatch",
            )
        if not strict_selection_evidence:
            raise ExecutionContractError(
                "SELECTION_READBACK_UNAVAILABLE",
                "strict metric evaluation did not capture any transient-feature selection evidence",
                stage="post_dispatch",
            )
        from ._solution_binding import FieldArray as _CountOnlyFieldArray

        field_array_payload = _CountOnlyFieldArray(
            public_values,
            axes=("expression", "stored_solution", "point"),
            coords={"expression": list(expressions), "stored_solution": [1], "point": [0]},
            units={"expression": dict(output_expression_units)},
            metadata={
                "axes_scope": COUNT_ONLY_AXES_SCOPE,
                "stored_solution_axis": ("one-based stored-solution slot of the single attached Stationary "
                                         "solver sequence; not a SolutionInfo outer/inner axis"),
                "requested_expressions": list(expressions),
                "evaluated_expressions": list(effective_expressions),
                "complex_transform_order": requested_transform_order,
                "expression_units": dict(output_expression_units),
                "native_expression_units": dict(expression_units),
                "unit_readback_scope": "native_numerical_feature_property",
                "count_witness_status": singleton_count_witness.get("status"),
                "count_witness_kind": singleton_count_witness.get("witness_kind"),
                "numeric_solution_count": singleton_count_witness.get("numeric_solution_count"),
            },
            is_complex=count_only_is_complex,
        )
        if value_unit_derivation is not None:
            field_array_payload.metadata["value_unit_derivation"] = dict(value_unit_derivation)
        if expression_unit_observation is not None:
            field_array_payload.metadata["expression_unit_observation"] = expression_unit_observation
        count_only_membership = singleton_count_witness.get("attached_study_membership")
        count_only_observation = singleton_count_witness.get("observation")
        strict_metric_result = {
            "status": "VERIFIED",
            "selection_source": "actual_transient_numerical_feature_readback",
            "selection_features": strict_selection_evidence,
            "selection_membership_identical": all(
                record["entities"] == strict_selection_evidence[0]["entities"]
                for record in strict_selection_evidence
            ),
            "solution_axes_scope": COUNT_ONLY_AXES_SCOPE,
            "explicit_outer_inner": "NOT_REQUESTED_AND_NOT_CLAIMED",
            "stored_solution_slots": [{
                "stored_solution": 1,
                "source": ("attached Stationary numeric-count witness; a count position, "
                           "not an outer/inner tuple"),
            }],
            "count_witness": {
                "status": singleton_count_witness.get("status"),
                "witness_kind": singleton_count_witness.get("witness_kind"),
                "numeric_solution_count": singleton_count_witness.get("numeric_solution_count"),
                "solution_axes_pair_mapping_complete": False,
                "dataset": singleton_count_witness.get("dataset"),
                "solution": singleton_count_witness.get("solution"),
                "source": singleton_count_witness.get("source"),
                "attached_study_membership": ({
                    "status": count_only_membership.get("status"),
                    "study": count_only_membership.get("study"),
                    "solution_study_after": count_only_membership.get("solution_study_after"),
                    "source": count_only_membership.get("source"),
                } if isinstance(count_only_membership, Mapping) else None),
                "observation": ({
                    "solution_type": count_only_observation.get("solution_type"),
                    "sequence_type": count_only_observation.get("sequence_type"),
                    "attached": count_only_observation.get("attached"),
                    "study": count_only_observation.get("study"),
                } if isinstance(count_only_observation, Mapping) else None),
            },
            "expression_unit_readback": dict(expression_units),
            "requested_solution": dict(solution_spec),
            "dataset_binding": dict(dataset_binding) if isinstance(dataset_binding, Mapping) else None,
        }
    if strict_metric_evidence and not strict_count_only:
        if field_array_payload is None or solution_binding is None:
            raise ExecutionContractError(
                "SOLUTION_AXIS_METADATA_UNAVAILABLE",
                "strict metric evaluation could not bind its result to a canonical FieldArray",
                stage="post_dispatch",
            )
        if engine_error is not None or cleanup["cleanup_failed"]:
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                "strict metric evaluation did not complete with verified engine and cleanup status",
                stage="post_dispatch",
            )
        if not strict_selection_evidence:
            raise ExecutionContractError(
                "SELECTION_READBACK_UNAVAILABLE",
                "strict metric evaluation did not capture any transient-feature selection evidence",
                stage="post_dispatch",
            )
        coords = field_array_payload.coords
        selected_outer = coords.get("outer")
        selected_inner = coords.get("inner")
        if not isinstance(selected_outer, list) or not selected_outer or not isinstance(selected_inner, list) or not selected_inner:
            raise ExecutionContractError(
                "SOLUTION_AXIS_METADATA_UNAVAILABLE",
                "strict metric result has empty or unavailable selected outer/inner coordinates",
                stage="post_dispatch",
            )
        pair_by_axis = {
            (int(pair["outer"]), int(pair["inner"])): pair
            for pair in solution_binding.get("solnum_pairs", [])
            if isinstance(pair, Mapping) and isinstance(pair.get("outer"), int) and isinstance(pair.get("inner"), int)
        }
        selected_pairs = []
        for outer in selected_outer:
            for inner in selected_inner:
                pair = pair_by_axis.get((int(outer), int(inner)))
                if pair is None or isinstance(pair.get("solnum"), bool) or not isinstance(pair.get("solnum"), int):
                    raise ExecutionContractError(
                        "SOLUTION_AXIS_METADATA_UNAVAILABLE",
                        "strict metric result has no exact Solnum for a selected outer/inner tuple",
                        stage="post_dispatch",
                    )
                selected_pairs.append({"outer": int(outer), "inner": int(inner), "solnum": int(pair["solnum"])})
        strict_metric_result = {
            "status": "VERIFIED",
            "selection_source": "actual_transient_numerical_feature_readback",
            "selection_features": strict_selection_evidence,
            "selection_membership_identical": all(
                record["entities"] == strict_selection_evidence[0]["entities"]
                for record in strict_selection_evidence
            ),
            "selected_solution_pairs": selected_pairs,
            "solution_pair_source": "SolutionInfo_outer_inner_solnum_mapping",
            "expression_unit_readback": dict(expression_units),
            "requested_solution": dict(solution_spec),
            "dataset_binding": dict(dataset_binding) if isinstance(dataset_binding, Mapping) else None,
        }
        if weight_expression is not None:
            minima_by_key = {
                (row["outer"], row["inner"], row["solnum"]): row
                for row in weight_validation_minima
            }
            selected_weight_rows = []
            selected_denominator_rows = []
            for pair in selected_pairs:
                key = (pair["outer"], pair["inner"], pair["solnum"])
                minimum_row = minima_by_key.get(key)
                denominator_value = (denominator_tuple_values or {}).get(key)
                if (minimum_row is None or denominator_value is None
                        or not math.isfinite(float(denominator_value)) or float(denominator_value) <= 0.0):
                    raise ExecutionContractError(
                        "SOLUTION_AXIS_METADATA_UNAVAILABLE",
                        "weighted metric evidence does not cover every selected native solution tuple",
                        stage="post_dispatch",
                    )
                selected_weight_rows.append({
                    "outer": pair["outer"], "inner": pair["inner"], "solnum": pair["solnum"],
                    "minimum": minimum_row["minimum"],
                })
                selected_denominator_rows.append({
                    "outer": pair["outer"], "inner": pair["inner"], "solnum": pair["solnum"],
                    "value": float(denominator_value),
                })
            if weight_unit_evidence is None:
                weight_unit_evidence = {
                    "status": "UNVERIFIED",
                    "roi_context_dimensionality": {
                        "status": "UNVERIFIED",
                        "expression": weight_expression,
                        "scope": "selected_numerical_feature_expression_over_dataset_and_selection",
                        "reason": "no unit evaluator binds the expression to the selected numerical-feature context",
                    },
                    "global_parameter_context_unit_readback": {
                        "status": "UNAVAILABLE",
                        "unit": None,
                        "expression": weight_expression,
                        "source": "Model.param().evaluateUnit(expression)",
                        "scope": "global_parameter_context",
                        "unavailable_reason": "weight_expression_unit_was_not_evaluated",
                    },
                    "feature_unit_property_readback": {
                        "value": None,
                        "source": "NumericalFeature.getStringArray('unit')",
                        "interpretation": "configuration_readback_or_model_dependent_default",
                        "dimensionality_verified": False,
                    },
                }
            required_roles = {"primary", "weight_validation", "denominator", "numerator"}
            observed_roles = {row.get("role") for row in strict_selection_evidence if isinstance(row, Mapping)}
            if not required_roles <= observed_roles:
                raise ExecutionContractError(
                    "SELECTION_READBACK_UNAVAILABLE",
                    "weighted numerator, denominator, and minimum features must all read back the same ROI",
                    stage="post_dispatch",
                )
            roi_context_unit = weight_unit_evidence.get("roi_context_dimensionality")
            unit_verified = (
                isinstance(roi_context_unit, Mapping)
                and roi_context_unit.get("status") == "VERIFIED"
                and roi_context_unit.get("unit") == "1"
                and roi_context_unit.get("expression") == weight_expression
                and roi_context_unit.get("scope") == "selected_numerical_feature_expression_over_dataset_and_selection"
            )
            sampling_status = "VERIFIED" if selected_weight_rows and all(row["minimum"] >= 0.0 for row in selected_weight_rows) else "INVALID"
            denominator_status = "VERIFIED" if selected_denominator_rows and all(row["value"] > 0.0 for row in selected_denominator_rows) else "INVALID"
            sample_coverage_verified = sampling.get("actual_sample_coverage") == "VERIFIED_EXACT_NATIVE_POINT_SET_IDENTITY"
            weight_validation_status = (
                "VERIFIED" if unit_verified and sampling_status == "VERIFIED" and denominator_status == "VERIFIED" and sample_coverage_verified
                else "UNVERIFIED"
            )
            strict_metric_result["weight_validation"] = {
                "status": weight_validation_status,
                "expression": weight_expression,
                "unit_evidence": dict(weight_unit_evidence),
                "minimum": {
                    "status": sampling_status,
                    "source": (
                        "EvalPoint.getReal_native_samples"
                        if ms.entity_dim == 0
                        else f"{minimum_types[ms.entity_dim]}.getReal_native_minimum"
                    ),
                    "by_solution": selected_weight_rows,
                    "sampling": sampling,
                },
                "denominator": {
                    "status": denominator_status,
                    "source": "native_integral_of_weight_over_same_dataset_and_ROI",
                    "strictly_positive_finite": True,
                    "by_solution": selected_denominator_rows,
                },
                "selection_roles": sorted(required_roles),
                "same_dataset_solution_tuple_and_selection": True,
            }

    try:
        verify_count_only_solution_binding("before_publish")
    except _ResultBindingDrift as exc:
        attempt = _active_unknown_dispatch_attempt()
        if attempt is not None and attempt.first_unknown is not None:
            raise attempt.first_unknown
        if _bind_result_binding_drift_proof(
            exc,
            operation="result.evaluate",
            cleanup_records=cleanup_records,
            cleanup_failed=cleanup["cleanup_failed"],
            attempt=attempt,
        ):
            raise
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            "result binding drift could not be certified after transient-feature cleanup",
            stage="post_dispatch",
            details={
                "operation_error": exc.as_dict(),
                "cleanup": cleanup,
                "publish_allowed": False,
            },
        ) from exc
    response = {
        **result_payload,
        "expressions": expressions,
        "dataset": dataset_tag,
        "solution": solution_tag,
        "dataset_binding": dict(dataset_binding),
        "aggregate": aggregate,
        "complex_mode": complex_mode,
        "complex_transform_order": requested_transform_order,
        "evaluated_expressions": list(effective_expressions),
        "expression_units": dict(output_expression_units),
        "native_expression_units": dict(expression_units),
        "unit_conversion_evidence": unit_conversion_evidence,
        "is_complex": is_complex,
        "field_array": (
            _field_array_summary(field_array_payload)
            if result_payload.get("storage") == "artifact" and field_array_payload is not None
            else (field_array_payload.to_dict() if field_array_payload is not None else None)
        ),
        "solution_axes": {
            "outer": (
                list(solution_binding.get("outer_indices", []))
                if solution_binding and solution_binding.get("pair_mapping_complete") is True else []
            ),
            "inner": (
                list(solution_binding.get("inner_indices", []))
                if solution_binding and solution_binding.get("pair_mapping_complete") is True else []
            ),
            "pair_mapping_complete": bool(solution_binding and solution_binding.get("pair_mapping_complete") is True),
            "axis_metadata_status": (
                "VERIFIED" if solution_binding and solution_binding.get("pair_mapping_complete") is True else "UNVERIFIED"
            ),
            "numeric_count_observation": (
                dict(single_solution_count_observation)
                if single_solution_count_observation is not None else None
            ),
            "count_scope": (
                "numeric_count_only_outer_inner_unverified"
                if single_solution_count_observation is not None
                and single_solution_count_observation.get("status") in {
                    "VERIFIED_SINGLE_STORED_NUMERIC_COUNT",
                    "VERIFIED_SINGLE_ATTACHED_PARAMETRIC_NUMERIC_COUNT",
                    "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT",
                    "VERIFIED_ATTACHED_STATIONARY_NUMERIC_COUNT",
                }
                and not (solution_binding and solution_binding.get("pair_mapping_complete") is True)
                else ("outer_inner_tuple_mapping" if solution_binding and solution_binding.get("pair_mapping_complete") is True else "UNVERIFIED")
            ),
        },
        "axisymmetric": is_axisymmetric,
        "axisymmetric_measure_evidence": axisymmetric_measure_evidence,
        "axisymmetric_factor_applied": bool(axisymmetric_measure_evidence),
        "axisymmetric_applied_count": 1 if axisymmetric_measure_evidence else 0,
        "revolved_measure": denominator_measure if axisymmetric_measure_required else None,
        "cross_section_measure": cross_section_measure,
        "denominator_measure": denominator_measure if aggregate in ("average", "std", "rms") else None,
        "selection_measure": selection_measure,
        "selection_measure_source": selection_measure_source,
        "denominator_source": denominator_source,
        "total_elements": total_elements,
        "result_budget": (
            {
                "status": (
                    "PASS"
                    if result_budget_records and all(
                        record.get("status") == "PASS" and record.get("allowed") is True
                        for record in result_budget_records
                    ) and engine_error is None
                    else ("BLOCKED" if result_budget_records or engine_error is not None else "UNVERIFIED")
                ),
                "limits": {
                    "max_elements": RESULT_NUMERIC_PAYLOAD_MAX_ELEMENTS,
                    "max_bytes": RESULT_NUMERIC_PAYLOAD_MAX_BYTES,
                    "scope": "numeric_payload_only",
                    "engine_internal_cache": "UNMEASURED",
                },
                "records": result_budget_records,
                "publish_allowed": bool(
                    result_budget_records
                    and all(record.get("publish_allowed") is True for record in result_budget_records)
                    and engine_error is None
                    and not cleanup["cleanup_failed"]
                ),
            }
            if aggregate == "none" and feat_type == "Eval"
            else None
        ),
        "cleanup": cleanup,
        **({"strict_metric_evidence": strict_metric_result} if strict_metric_result is not None else {}),
        "status": {
            "ok": engine_error is None and not cleanup["cleanup_failed"],
            "engine_error": engine_error,
            "cleanup_failed": cleanup["cleanup_failed"],
            "execution_state_unknown": cleanup["cleanup_failed"],
        },
    }
    if stationary_native_binding_evidence:
        response["native_result_binding_evidence"] = {
            "status": "VERIFIED_ACTUAL_NATIVE_BINDING_READBACKS",
            "scope": "native numerical data/expr/ROI/unit observations before run and around payload reads",
            "readback_count": len(stationary_native_binding_evidence),
            "common_roi_identity": dict(stationary_native_roi_identity)
                if stationary_native_roi_identity is not None else None,
            "solution_axes_authority": "unchanged; binding readback does not establish outer/inner tuple axes",
            "readbacks": list(stationary_native_binding_evidence),
        }
    if expression_unit_observation is not None:
        response["expression_unit_observation"] = expression_unit_observation
    if value_unit_derivation is not None:
        response["value_unit_derivation"] = dict(value_unit_derivation)
    if strict_field_readback:
        if (field_array_payload is None or strict_pair is None
                or strict_selector_readback is None or strict_native_coordinates is None
                or strict_shape_witness is None or strict_worker_payload_info is None
                or not strict_selection_evidence):
            raise ExecutionContractError(
                "FIELD_READBACK_INCOMPLETE",
                "strict W21 field readback did not produce a complete field, selector, selection, and coordinate witness",
                stage="post_dispatch",
            )
        if engine_error is not None or cleanup["cleanup_failed"]:
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                "strict W21 field readback did not complete with verified engine and cleanup status",
                stage="post_dispatch",
            )
        field_payload = {
            "values": field_array_payload.values,
            "axes": list(field_array_payload.axes),
            "shape": list(field_array_payload.shape),
            "coords": field_array_payload.coords,
            "units": field_array_payload.units,
            "metadata": field_array_payload.metadata,
            "is_complex": field_array_payload.is_complex,
        }
        field_evidence = {
            "status": "VERIFIED",
            "scope": "selected_source_field_values_and_native_coordinate_payload_only",
            "solution_tuple": {
                "outer": int(strict_pair["outer"]),
                "inner": int(strict_pair["inner"]),
                "solnum": int(strict_pair["solnum"]),
                "source": "SolutionInfo.getSolnum(outer, strict)",
            },
            "selector_readback": dict(strict_selector_readback),
            "selection_readback": strict_selection_evidence[0],
            "expression_unit_readback": {
                "values": dict(expression_units),
                "source": "NumericalFeature.getStringArray('unit')",
                "interpretation": "configured or model-dependent output units; not intrinsic field-unit verification",
                "field_dimensionality": "UNVERIFIED",
            },
            "coordinates": {
                "values": strict_native_coordinates,
                "shape": list(strict_shape_witness["shape"]),
                "source": "PersistentComsolWorker.getStrictFieldReadback -> NumericalFeature.getCoordinates()",
                "coordinate_frame": (initial_dataset_evidence.get("frametype")
                                      if isinstance(initial_dataset_evidence, Mapping)
                                      and initial_dataset_evidence.get("status") == "VERIFIED"
                                      else "UNVERIFIED"),
                "coordinate_frame_status": ("VERIFIED" if isinstance(initial_dataset_evidence, Mapping)
                                             and initial_dataset_evidence.get("status") == "VERIFIED"
                                             else "UNVERIFIED"),
                "coordinate_frame_source": (initial_dataset_evidence.get("source")
                                             if isinstance(initial_dataset_evidence, Mapping) else None),
                "dataset_identity": dict(initial_dataset_evidence)
                    if isinstance(initial_dataset_evidence, Mapping) else None,
            },
            "field_array": field_payload,
            "worker_payload_limits": dict(strict_worker_payload_info),
            "limits": {
                "max_numeric_scalars_including_real_imag_and_coordinates": W21_FIELD_READBACK_MAX_NUMERIC_SCALARS,
                "max_json_response_bytes": W21_FIELD_READBACK_MAX_JSON_BYTES,
                "engine_internal_memory": "UNMEASURED",
            },
        }
        if initial_dataset_evidence is not None:
            field_evidence["initial_stage_dataset_identity"] = dict(initial_dataset_evidence)
        response["strict_field_readback"] = field_evidence
        response["values"] = None
        response["field_array"] = None
        if isinstance(response.get("result_budget"), Mapping):
            budget = dict(response["result_budget"])
            budget["limits"] = {
                "max_elements": W21_FIELD_READBACK_MAX_NUMERIC_SCALARS,
                "max_bytes": W21_FIELD_READBACK_MAX_JSON_BYTES,
                "scope": "field_values_real_imag_plus_native_coordinates_and_json_response",
                "engine_internal_cache": "UNMEASURED",
            }
            response["result_budget"] = budget
        _enforce_w21_field_response_limits(response)
    return response


def _mark_unknown_cleanup_skipped(attempt: Any) -> None:
    """Annotate retained transient cleanup owners without making SDK calls."""
    for owner in attempt.owners:
        if not isinstance(owner, list):
            continue
        for record in owner:
            if (not isinstance(record, dict)
                    or not {"tag", "type_id", "created", "removed"} <= set(record)
                    or not record.get("created") or record.get("removed")):
                continue
            record["cleanup_status"] = "SKIPPED_AFTER_FIRST_UNKNOWN"
            record["cleanup_skip_reason"] = "attempt fence blocked every later SDK dispatch"


@wraps(_result_evaluate_body)
def result_evaluate(
    worker: Any,
    model_tag: str,
    arguments: Mapping[str, Any],
    *,
    strict_metric_evidence: bool = False,
    strict_field_readback: bool = False,
    strict_count_only_metric_evidence: bool = False,
    _w21_initial_output_context: Any = None,
) -> dict[str, Any]:
    """Run result evaluation under one opt-in first-UNKNOWN dispatch fence."""
    with result_unknown_dispatch_scope(worker, model_tag, arguments) as attempt:
        try:
            return _result_evaluate_body(
                worker,
                model_tag,
                arguments,
                strict_metric_evidence=strict_metric_evidence,
                strict_field_readback=strict_field_readback,
                strict_count_only_metric_evidence=strict_count_only_metric_evidence,
                _w21_initial_output_context=_w21_initial_output_context,
            )
        finally:
            if attempt.first_unknown is not None:
                _mark_unknown_cleanup_skipped(attempt)



def _requested_interp_properties(
    feature: Any, expressions: Sequence[str], units: Sequence[str], *, stage: str,
    before: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Bind requested expression/unit policy to same-feature native properties.

    COMSOL 6.4 Interp doc4485/chunks17293-17294 defines getData as the
    interpolation result and unit as the unit used for its expression.
    Explicit units stay exact. An empty unit requests COMSOL's native default,
    whose actual unit may resolve during getData; a nonempty pre-read default
    must remain stable. This is property evidence, not a proof of conversion.
    No fallback, broadcast, scaling or relabeling is performed.
    """
    if stage not in {"before_numeric_read", "after_numeric_read"}:
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "Interp requested-unit stage is unsupported")
    requested_expressions = list(expressions)
    requested_units = list(units)
    if (len(requested_expressions) != len(requested_units)
            or any(not isinstance(value, str) for value in requested_expressions + requested_units)):
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "Interp requested expr/unit arrays are malformed")
    if stage == "after_numeric_read" and not isinstance(before, Mapping):
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "Interp post-read unit check lacks its same-feature pre-read snapshot")
    try:
        observed_expr = _call(feature, "getStringArray", "expr")
        observed_unit = _call(feature, "getStringArray", "unit")
    except Exception as exc:
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            f"Interp requested-unit {stage} native expr/unit getter failed: {exc}",
        ) from exc
    for name, observed in (("expr", observed_expr), ("unit", observed_unit)):
        if (not isinstance(observed, Sequence) or isinstance(observed, (str, bytes, Mapping))
                or any(not isinstance(value, str) for value in observed)):
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                f"Interp requested-unit {stage} {name} readback is not a string array",
            )
    actual_expressions, actual_units = list(observed_expr), list(observed_unit)
    if actual_expressions != requested_expressions:
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            f"Interp requested-unit {stage} expression readback differs from exact requested array: "
            f"observed={actual_expressions!r}, requested={requested_expressions!r}",
        )
    if len(actual_units) != len(requested_units):
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            f"Interp requested-unit {stage} unit readback shape differs from requested expressions: "
            f"observed={actual_units!r}, requested_count={len(requested_units)}",
        )
    prior_units = None
    if stage == "after_numeric_read":
        prior_expressions = before.get("expressions")
        prior_units = before.get("units")
        if (not isinstance(prior_expressions, list) or prior_expressions != requested_expressions
                or not isinstance(prior_units, list) or len(prior_units) != len(requested_units)
                or any(not isinstance(value, str) for value in prior_units)):
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN", "Interp requested-unit post-read baseline is malformed or not expression-bound",
            )
    for index, (expression, requested, actual) in enumerate(
            zip(requested_expressions, requested_units, actual_units)):
        if actual and not actual.strip():
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                f"Interp requested-unit {stage} returned a whitespace-only native unit at index {index}: "
                f"expression={expression!r}",
            )
        if requested:
            if actual != requested:
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN",
                    f"Interp requested-unit {stage} explicit unit differs at index {index}: "
                    f"expression={expression!r}, observed={actual!r}, requested={requested!r}",
                )
        elif stage == "after_numeric_read" and prior_units[index] and actual != prior_units[index]:
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                f"Interp requested-unit after_numeric_read changed from a nonempty pre-read native unit: "
                f"expression={expression!r}, before={prior_units[index]!r}, after={actual!r}",
            )
    return {"stage": stage, "expressions": actual_expressions, "units": actual_units,
            "source": "same actual Interp NumericalFeature.getStringArray(expr/unit)",
            "status": "VERIFIED_EXACT_NATIVE_ARRAYS",
            "unit_policy_status": "VERIFIED_EXPLICIT_EXACT_AND_NATIVE_DEFAULT_STABLE_OR_RESOLVED"}


def _validate_count_only_point_samples(data: Any, *, num_expressions: int,
        point_count: int, raw_layout: str, count_observation: Mapping[str, Any] | None) -> None:
    """Validate bounded native samples without introducing physical tuple axes."""
    verified_count = (count_observation.get("numeric_solution_count")
                      if isinstance(count_observation, Mapping) else None)
    allowed_count_status = (
        isinstance(count_observation, Mapping)
        and count_observation.get("status") in {
            "VERIFIED_SINGLE_STORED_NUMERIC_COUNT",
            "VERIFIED_SINGLE_ATTACHED_PARAMETRIC_NUMERIC_COUNT",
            "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT",
            "VERIFIED_ATTACHED_STATIONARY_NUMERIC_COUNT",
        }
        and type(verified_count) is int and 1 <= verified_count <= 4096
        and count_observation.get("solution_axes_pair_mapping_complete") is False
    )
    if (not isinstance(count_observation, Mapping)
            or not allowed_count_status):
        raise ExecutionContractError("SOLUTION_AXIS_METADATA_UNAVAILABLE", "unmapped samples require an independently verified bounded numeric count")
    if raw_layout not in {"expression,solnum,point", "expression,solnum"}:
        raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "unmapped native sample layout is unsupported")
    rows = lambda x: list(x) if isinstance(x, Sequence) and not isinstance(x, (str, bytes, Mapping)) else None
    expressions = rows(data)
    if expressions is None or len(expressions) != num_expressions:
        raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "unmapped expression count differs from request")
    for expression in expressions:
        samples = rows(expression)
        if samples is None or len(samples) != verified_count:
            raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "unmapped native sample count differs from the verified numeric allocation")
        for sample in samples:
            points = rows(sample) if raw_layout.endswith("point") else [sample]
            if points is None or len(points) != point_count:
                raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", "unmapped point count differs from request")
            for point in points:
                values = list(point.values()) if isinstance(point, Mapping) and set(point) == {"real", "imag"} else [point]
                if any(type(value) not in (int, float) or not math.isfinite(value) for value in values):
                    raise ExecutionContractError("COMPLEX_DATA_ERROR", "unmapped native sample is not finite numeric real/imag data")


def result_at_points(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Evaluate expressions at explicit spatial points with coordinate readback."""
    spec = require_mapping(arguments.get("spec", {}), "spec")
    points = arguments.get("points")
    if not isinstance(points, Sequence) or not points:
        raise ExecutionContractError("INVALID_REQUEST", "points must be a non-empty sequence")
    coordinate_unit = arguments.get("coordinate_unit") or "m"
    frame = arguments.get("frame") or "spatial"
    if frame != "spatial":
        # Frame support is a request contract decision.  Refuse it before
        # binding the model or reading dataset metadata, so the caller has a
        # validation-stage witness that no engine mutation/read was issued.
        raise PreWriteRefusal(
            "API_UNSUPPORTED",
            f"coordinate frame {frame!r} not supported; only 'spatial' supported",
            details={"frame": frame, "mutation_issued": False},
        )

    expressions = require_string_array(spec.get("expressions"), "spec.expressions")
    requested_units = None
    if spec.get("units") is not None:
        raw_units = spec["units"]
        if (not isinstance(raw_units, Sequence) or isinstance(raw_units, (str, bytes, Mapping))
                or not raw_units
                or any(not isinstance(unit, str) or (unit != "" and not unit.strip()) for unit in raw_units)):
            raise ExecutionContractError("INVALID_REQUEST", "spec.units must be a nonempty ordered array of unit strings")
        # Exact '' explicitly requests COMSOL's model-dependent native default.
        # It is not a dimensionless alias and never matches a nonempty request.
        # Units may repeat across distinct expressions; unlike entity tags they are not a set.
        requested_units = list(raw_units)
        if len(requested_units) != len(expressions):
            raise ExecutionContractError("INVALID_REQUEST", "spec.units must have exactly one unit per expression")
        validate_native_default_unit_requests(expressions, requested_units)
    solution_spec = require_mapping(spec.get("solution", {}), "spec.solution")
    dataset_tag = solution_spec.get("dataset")
    if not dataset_tag:
        raise ExecutionContractError("INVALID_REQUEST", "spec.solution.dataset is required")

    point_selection = spec.get("selection")
    if point_selection is not None:
        from ._g3_common import validate_selection_spec
        point_selection = validate_selection_spec(point_selection, allowed_kinds={"named", "explicit"})
        if not all(k in point_selection for k in ("component", "geometry", "entity_dimension")):
            raise PreWriteRefusal("INVALID_SELECTION", "point selection requires component/geometry/dimension")
        if spec.get("entity_dim") is not None and (type(spec["entity_dim"]) is not int or spec["entity_dim"] != point_selection["entity_dimension"]):
            raise PreWriteRefusal("INVALID_SELECTION", "point selection and entity_dim differ")
    complex_mode = spec.get("complex_mode", "real")
    if complex_mode not in COMPLEX_MODES:
        raise ExecutionContractError("API_UNSUPPORTED", f"complex_mode {complex_mode!r} is not supported")
    for name in ("time", "frequency", "parameters"):
        if solution_spec.get(name) is not None or spec.get(name) is not None:
            raise ExecutionContractError("API_UNSUPPORTED", f"spec.solution.{name} matching is unavailable for result.at_points")

    dim = len(points[0]) if isinstance(points[0], Sequence) else len(points[0].keys())
    point_count = len(points)
    coord_matrix: list[list[float]] = [[] for _ in range(dim)]
    for idx, pt in enumerate(points):
        pt_dim = len(pt) if isinstance(pt, Sequence) else len(pt.keys())
        if pt_dim != dim:
            raise ExecutionContractError(
                "COORDINATE_ERROR",
                f"Point index {idx} has dimension {pt_dim}, expected {dim}",
            )
        if isinstance(pt, Sequence):
            for d in range(dim):
                v = float(pt[d])
                if not math.isfinite(v):
                    raise ExecutionContractError("INVALID_REQUEST", f"point coordinate must be finite, got {v}")
                coord_matrix[d].append(v)
        elif isinstance(pt, Mapping):
            for d, k in enumerate(("x", "y", "z")[:dim]):
                v = float(pt[k])
                if not math.isfinite(v):
                    raise ExecutionContractError("INVALID_REQUEST", f"point coordinate must be finite, got {v}")
                coord_matrix[d].append(v)

    model = bound_model(worker, model_tag)
    results = _call(model, "result")
    numerical_list = _call(results, "numerical")
    dataset_list = _call(results, "dataset")
    if dataset_tag not in tag_list(dataset_list):
        raise node_not_found(f"dataset {dataset_tag!r} does not exist")
    dset_node = _call(dataset_list, "get", dataset_tag)
    errs: list[dict[str, Any]] = []
    requested_solution = solution_spec.get("solution") if isinstance(solution_spec.get("solution"), str) else None
    dataset_binding = _resolve_dataset_binding(
        model,
        str(dataset_tag),
        requested_solution=requested_solution,
    )
    _raise_dataset_binding_unknown(dataset_binding)
    join_details = _multi_source_join_details(dataset_binding)
    _refuse_incompatible_multi_source_join_solutions(dataset_binding, join_details)
    if (
        isinstance(dataset_binding, Mapping)
        and isinstance(dataset_binding.get("error"), Mapping)
        and dataset_binding["error"].get("code") == "SOLUTION_MISMATCH"
    ):
        raise PreWriteRefusal(
            "SOLUTION_MISMATCH",
            str(dataset_binding["error"].get("message", "requested solution does not match dataset")),
            details={"dataset_binding": dict(dataset_binding)},
        )
    ctx = _coordinate_context(model, dset_node, errs, dataset_binding=dataset_binding)
    sdim = ctx.get("space_dimension")
    if sdim is not None and dim != sdim:
        raise PreWriteRefusal(
            "DIMENSION_MISMATCH",
            f"Point space dimension {dim} does not match model space dimension {sdim}",
        )
    solution_tag = (
        solution_spec.get("solution")
        or (dataset_binding.get("solution") if isinstance(dataset_binding, Mapping) else None)
        or _string_or_none(dset_node, "solution", errs)
        or _string_or_none(dset_node, "data", errs)
    )
    # A sealed owned point ticket verifies the count outside the supplemental
    # resolver phase. Direct Stationary type is a separate safety signal for
    # skipping the optional empty-axis diagnostic; it never substitutes for
    # that count/ticket proof. Without a ticket, the count witness runs lazily
    # only after the outer getter returns no labels.
    from ._ephemeral_result_ticket import current_scope
    point_scope = current_scope()
    single_solution_count_observation: dict[str, Any] | None = None
    skip_empty_tuple_diagnostic = False
    if (point_scope is not None and point_scope.entered and point_scope.binding.intact()
            and point_scope.service.ledger.model_ownership.get(model_tag) == "mcp_owned"
            and solution_spec.get("outer") is None and solution_spec.get("inner") is None):
        single_solution_count_observation = _single_stored_solution_count_observation(
            model, dataset_binding, solution_tag)
        count_witness_verified = (
            single_solution_count_observation.get("status") in {
                "VERIFIED_SINGLE_ATTACHED_PARAMETRIC_NUMERIC_COUNT",
                "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT",
                "VERIFIED_ATTACHED_STATIONARY_NUMERIC_COUNT",
            }
            and single_solution_count_observation.get("witness_kind") in {
                "attached_parametric_frequency_singleton",
                "attached_stationary_count_only_singleton",
                "attached_stationary_count_only",
            }
            and type(single_solution_count_observation.get("numeric_solution_count")) is int
            and 1 <= single_solution_count_observation["numeric_solution_count"] <= 4096
            and single_solution_count_observation.get("solution_axes_pair_mapping_complete") is False
        )
        stationary_type_observed = _stationary_solution_type_directly_observed(
            single_solution_count_observation.get("observation"))
        skip_empty_tuple_diagnostic = (
            count_witness_verified or stationary_type_observed
            or _time_only_empty_outer_observed(single_solution_count_observation.get("observation"), dataset_binding)
        )
    explicit_axes = solution_spec.get("outer") is not None or solution_spec.get("inner") is not None

    def _empty_outer_count_witness(
        *, _solution_node: Any | None = None, _solution_info: Any | None = None,
    ) -> bool:
        nonlocal single_solution_count_observation
        if single_solution_count_observation is None:
            single_solution_count_observation = _single_stored_solution_count_observation(
                model, dataset_binding, solution_tag,
                _solution_node=_solution_node, _solution_info=_solution_info,
            )
        observation = single_solution_count_observation
        count_witness_verified = (
            observation.get("status") in {
                "VERIFIED_SINGLE_ATTACHED_PARAMETRIC_NUMERIC_COUNT",
                "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT",
                "VERIFIED_ATTACHED_STATIONARY_NUMERIC_COUNT",
            }
            and observation.get("witness_kind") in {
                "attached_parametric_frequency_singleton",
                "attached_stationary_count_only_singleton",
                "attached_stationary_count_only",
            }
            and type(observation.get("numeric_solution_count")) is int
            and 1 <= observation["numeric_solution_count"] <= 4096
            and observation.get("solution_axes_pair_mapping_complete") is False
        )
        stationary_type_observed = _stationary_solution_type_directly_observed(
            observation.get("observation"))
        return (count_witness_verified or stationary_type_observed
                or _time_only_empty_outer_observed(observation.get("observation"), dataset_binding))

    # For a user-owned model, first observe whether the outer axis is empty
    # without issuing the optional tuple diagnostic. The count/identity reads
    # run outside the ticket's supplemental phase; an unparameterized
    # Stationary axis invalidates the unchanged-revision ticket even when its
    # numeric count remains unverified. A Stationary type read suppresses the
    # retry below, but does not itself satisfy the count/ticket gate.
    user_owned_probe = (
        point_scope is not None and point_scope.entered and point_scope.binding.intact()
        and point_scope.service.ledger.model_ownership.get(model_tag) == "user_owned"
        and not explicit_axes
    )
    binding_options = {"_skip_empty_outer_tuple_diagnostic":
                       skip_empty_tuple_diagnostic or explicit_axes or user_owned_probe}
    if point_scope is None and not explicit_axes:
        binding_options["_empty_outer_singleton_witness"] = _empty_outer_count_witness
    solution_binding_options = dict(binding_options)
    solution_binding = _result_solution_binding(model, solution_tag, **binding_options)
    skipped_empty_axis = (isinstance(solution_binding, Mapping) and any(
        isinstance(error, Mapping) and error.get("method") == "getOuterSolnum"
        and isinstance(error.get("message"), str)
        and error["message"].startswith((
            "observed empty outer axis; optional tuple diagnostic skipped",
            "engine returned no outer labels; optional tuple diagnostic skipped",
        ))
        for error in solution_binding.get("read_errors", [])
    ))
    if user_owned_probe and skipped_empty_axis:
        _empty_outer_count_witness()
        stationary_observation = single_solution_count_observation.get("observation")
        stationary_type_observed = _stationary_solution_type_directly_observed(
            stationary_observation)
        pair_mapping_complete = (
            isinstance(solution_binding, Mapping)
            and solution_binding.get("pair_mapping_complete") is True
        )
        count_only_witness = _has_bounded_count_only_witness(
            single_solution_count_observation)
        # Refuse before creating/configuring Interp. Its run precedes the
        # budget callback, so invalidating this user-owned ticket alone cannot
        # safely stop an unbounded read when neither tuple mapping nor count
        # evidence exists. Apply this to parameterized and unparameterized
        # Stationary observations alike.
        if (stationary_type_observed and not pair_mapping_complete
                and not count_only_witness):
            point_scope.invalid = True
            raise PreWriteRefusal(
                "SOLUTION_AXES_UNVERIFIED",
                "user-owned Stationary result.at_points requires a complete SolutionBinding or a bounded count witness",
                details={
                    "dataset": dataset_tag,
                    "solution": solution_tag,
                    "count_observation_status": single_solution_count_observation.get("status"),
                    "numeric_solution_count": single_solution_count_observation.get("numeric_solution_count"),
                    "mutation_issued": False,
                },
            )
        if (_stationary_empty_outer_has_no_proven_parameters(
                stationary_observation)
                or (single_solution_count_observation.get("status")
                    == "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT")):
            point_scope.invalid = True
        elif stationary_type_observed or _time_only_empty_outer_observed(stationary_observation, dataset_binding):
            # Keep the existing count gate below. Time alone cannot pass it.
            pass
        else:
            # Preserve the original tuple diagnostic for every other case.
            solution_binding_options = {}
            solution_binding = _result_solution_binding(model, solution_tag)
    pair_mapping_complete = (isinstance(solution_binding, Mapping)
                             and solution_binding.get("pair_mapping_complete") is True)
    _refuse_unmapped_multi_source_join(
        dataset_binding,
        pair_mapping_complete=pair_mapping_complete,
    )
    if explicit_axes and not pair_mapping_complete:
        raise PreWriteRefusal("SOLUTION_AXIS_METADATA_UNAVAILABLE", "explicit outer/inner selection requires complete SolutionInfo mapping")
    if pair_mapping_complete:
        _require_result_axes(solution_binding, solution_spec)
    if not pair_mapping_complete and single_solution_count_observation is None:
        single_solution_count_observation = _single_stored_solution_count_observation(
            model, dataset_binding, solution_tag)
    count_only_witness = _has_bounded_count_only_witness(single_solution_count_observation)
    if not pair_mapping_complete and not count_only_witness:
        if user_owned_probe and point_scope is not None:
            point_scope.invalid = True
        raise PreWriteRefusal(
            "SOLUTION_AXES_UNVERIFIED",
            "result.at_points requires a complete SolutionBinding or bounded numeric-count witness before feature creation",
            details={
                "dataset": dataset_tag,
                "solution": solution_tag,
                "count_observation_status": (
                    single_solution_count_observation.get("status")
                    if isinstance(single_solution_count_observation, Mapping) else None
                ),
                "numeric_solution_count": (
                    single_solution_count_observation.get("numeric_solution_count")
                    if isinstance(single_solution_count_observation, Mapping) else None
                ),
                "mutation_issued": False,
                "getdata_called": False,
            },
        )

    count_only_identity = None
    if (isinstance(dataset_binding, Mapping)
            and dataset_binding.get("binding_complete") is True
            and _has_bounded_count_only_witness(single_solution_count_observation)):
        count_only_identity = _count_only_identity_snapshot(
            dataset_binding, single_solution_count_observation,
        )
    result_binding_identity = _result_binding_identity_snapshot(
        dataset_binding, solution_binding, solution_tag,
    )

    def verify_count_only_solution_binding(stage: str) -> None:
        # Keep incomplete-map reads on their original count-only check stages;
        # complete mappings additionally receive the stronger binding check.
        if not pair_mapping_complete and (
            count_only_identity is None or stage in {"before_run", "after_run"}
        ):
            return
        current_binding = _resolve_dataset_binding(
            model, str(dataset_tag), requested_solution=solution_tag if isinstance(solution_tag, str) else None,
        )
        _raise_dataset_binding_unknown(current_binding)
        if pair_mapping_complete:
            current_dataset_identity = _result_binding_identity_snapshot(
                current_binding, None, solution_tag,
            )
            current_dataset_identity["selected_solution"] = result_binding_identity["selected_solution"]
            _require_result_binding_identity(
                current_dataset_identity, result_binding_identity, stage=stage,
            )
            current_solution_binding = _result_solution_binding(
                model, solution_tag, **solution_binding_options,
            )
            _raise_solution_binding_unknown(current_solution_binding)
            current_binding_identity = _result_binding_identity_snapshot(
                current_binding, current_solution_binding, solution_tag,
            )
            _require_result_binding_identity(
                current_binding_identity, result_binding_identity, stage=stage,
            )
        if count_only_identity is None:
            return
        current_count = _single_stored_solution_count_observation(model, current_binding, solution_tag)
        _raise_dataset_binding_unknown(current_count)
        current_identity = _count_only_identity_snapshot(current_binding, current_count)
        if (not isinstance(current_binding, Mapping)
                or current_binding.get("binding_complete") is not True
                or current_identity != count_only_identity):
            raise ExecutionContractError(
                "SOLUTION_COUNT_DRIFT",
                "dataset-to-solution count or identity changed or became unverified around the result read",
                details={
                    "stage": stage,
                    "before": count_only_identity,
                    "after": current_identity,
                    "native_read_completed": stage in {"after_native_read", "before_publish"},
                    "publish_allowed": False,
                },
                stage="post_dispatch",
            )

    if pair_mapping_complete:
        verify_count_only_solution_binding("before_feature_create")

    point_selection_expected = None
    if point_selection is not None:
        if ctx.get("component") != point_selection["component"] or ctx.get("geometry") != point_selection["geometry"]:
            raise PreWriteRefusal("SELECTION_DATASET_MISMATCH", "point selection component/geometry differs from dataset")
        from ._g3_common import resolve_selection_entities
        point_selection_expected = resolve_selection_entities(worker, model_tag, point_selection, _component_final_entity=True)
    point_selection_evidence = {}
    point_selection_node = None
    original_numerical_tags = tag_list(numerical_list)
    from ._ephemeral_result_ticket import current_scope
    ephemeral_scope = current_scope()
    if ephemeral_scope is not None:
        ephemeral_scope.original_container(numerical_list, original_numerical_tags)
    ephemeral_tag = _unique_tag(original_numerical_tags)
    cleanup: dict[str, Any] = {
        "tag": ephemeral_tag,
        "type_id": "Interp",
        "created": False,
        "removed": False,
        "cleanup_failed": False,
        "error": None,
    }

    feature = None
    engine_error = None
    contract_error: ExecutionContractError | None = None
    transformed = None
    expression_units: dict[str, str | None] = {}
    requested_unit_evidence: dict[str, Any] | None = None
    field_array_payload: Any = None
    is_complex: bool | None = None
    field_array_is_complex = False
    readback_status = "UNAVAILABLE"
    readback_coords = None
    data_readback: Any = None
    data_readback_status = "UNVERIFIED"
    result_budget_records: list[dict[str, Any]] = []
    result_budget_guard = _make_result_budget_guard(
        operation="result.at_points",
        feature_kind="Interp",
        expressions=expressions,
        binding=solution_binding,
        single_solution_count_observation=single_solution_count_observation,
        count_only_pre_getdata_check=lambda: verify_count_only_solution_binding("before_getdata"),
        point_count=point_count,
        records=result_budget_records,
    )

    try:
        scale = _length_scale_to_geometry(coordinate_unit, ctx.get("length_unit"))
        scaled_coord_matrix = [[x * scale for x in row] for row in coord_matrix]

        feature = _call(numerical_list, "create", ephemeral_tag, "Interp")
        cleanup["created"] = True
        if ephemeral_scope is not None:
            ephemeral_scope.created(feature, ephemeral_tag)

        _call(feature, "set", "data", dataset_tag)
        # A successful setter call is not proof that the native feature now
        # targets this dataset.  Read the property back before requesting any
        # values; an ignored setter or wrong feature property would otherwise
        # publish values from an unrelated dataset while echoing the request.
        try:
            data_readback = _call(feature, "getString", "data")
        except Exception as exc:
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                "Interp data property could not be read back after set('data')",
            ) from exc
        if not isinstance(data_readback, str) or data_readback != dataset_tag:
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                f"Interp data readback {data_readback!r} does not match dataset {dataset_tag!r}",
            )
        data_readback_status = "VERIFIED"
        if point_selection is not None:
            from ._g3_common import bind_strict_feature_selection
            point_selection_node = _call(feature, "selection")
            point_selection_evidence["before"] = bind_strict_feature_selection(worker, model_tag, feature, point_selection,
                stage="before_numeric_read", expected=point_selection_expected, apply=True, selection_node=point_selection_node)
        _call(feature, "set", "expr", expressions)
        if requested_units is not None:
            for index, unit in enumerate(requested_units):
                _call(feature, "setIndex", "unit", unit, index)
        _call(feature, "setInterpolationCoordinates", scaled_coord_matrix)
        if requested_units is not None:
            before_units = _requested_interp_properties(feature, expressions, requested_units, stage="before_numeric_read")
        raw_real, raw_imag, is_complex, raw_layout = _run_bound_feature(
            feature,
            solution_binding if pair_mapping_complete else None,
            num_expressions=len(expressions),
            feature_kind="Interp",
            budget_guard=result_budget_guard,
            solution_binding_guard=verify_count_only_solution_binding,
        )
        if requested_units is not None:
            after_units = _requested_interp_properties(
                feature, expressions, requested_units, stage="after_numeric_read", before=before_units,
            )
            native_default_unit_resolution = {
                expression: {
                    "before_unit": before_unit,
                    "after_unit": after_unit,
                    "status": ("VERIFIED_ACTUAL_UNIT_READBACK" if after_unit
                               else "UNVERIFIED_NATIVE_DEFAULT_UNIT_READBACK"),
                }
                for expression, requested, before_unit, after_unit in zip(
                    expressions, requested_units, before_units["units"], after_units["units"],
                ) if requested == ""
            }
            requested_unit_evidence = {
                "status": (
                    "VERIFIED_REQUESTED_UNITS_BEFORE_AND_AFTER_NUMERIC_READ"
                    if before_units["units"] == list(requested_units)
                    and after_units["units"] == list(requested_units)
                    else "VERIFIED_REQUESTED_UNIT_POLICY_BEFORE_AND_AFTER_NUMERIC_READ"
                ),
                "unit_policy_status": "VERIFIED_EXPLICIT_EXACT_AND_NATIVE_DEFAULT_STABLE_OR_RESOLVED",
                "requested_expressions": list(expressions), "requested_units": list(requested_units),
                "native_default_unit_expressions": [expr for expr, unit in zip(expressions, requested_units) if unit == ""],
                "native_default_unit_resolution": native_default_unit_resolution,
                "setter": "actual Interp NumericalFeature.setIndex(unit,requested,index)",
                "before": before_units, "after": after_units,
                "same_feature_instance_before_and_after": True,
                "no_external_scaling_or_relabeling": True,
            }
            expression_units = dict(zip(after_units["expressions"], after_units["units"]))
        else:
            expression_units = _feature_units(feature, expressions)
        if point_selection is not None:
            point_selection_evidence["after"] = bind_strict_feature_selection(worker, model_tag, feature, point_selection,
                stage="after_numeric_read", expected=point_selection_expected, selection_node=point_selection_node)
            if point_selection_evidence["before"]["native_selection_readback"] != point_selection_evidence["after"]["native_selection_readback"]:
                raise ExecutionContractError("SELECTION_READBACK_MISMATCH", "point selection changed during numeric read")
        transformed = _transform_complex_data(raw_real, raw_imag, complex_mode, is_complex=is_complex)
        if not pair_mapping_complete:
            _validate_count_only_point_samples(transformed, num_expressions=len(expressions),
                point_count=point_count, raw_layout=raw_layout,
                count_observation=single_solution_count_observation)
        if pair_mapping_complete:
            from ._solution_binding import FieldArray, SolutionBinding
            field_array_is_complex = _field_array_is_complex(
                is_complex, complex_mode, "none"
            )
            # ``setInterpolationCoordinates`` and ``getCoordinates`` use
            # COMSOL's dimension-major matrix.  FieldArray publishes the
            # user-facing point coordinate records as ``[point][dimension]``.
            field_point_coordinates = [
                [scaled_coord_matrix[dimension][point] for dimension in range(dim)]
                for point in range(point_count)
            ]
            # NumericalFeature.getData/getImagData expose a point axis, while
            # getReal/getImag are aggregate ``[expression][solnum]`` reads.
            # The latter cannot carry one value per requested interpolation
            # point.  Do not attach all requested coordinates to a singleton
            # aggregate result: that would manufacture a FieldArray shape and
            # was the source of the public export coordinate-count failure.
            if raw_layout.endswith("point"):
                field_point_count = _feature_point_count(transformed, raw_layout)
                if field_point_count != point_count:
                    raise ExecutionContractError(
                        "FIELD_ARRAY_SHAPE_MISMATCH",
                        f"interpolation returned {field_point_count} points, expected {point_count}",
                    )
                field_point_coordinates_for_result = field_point_coordinates
            else:
                if point_count != 1:
                    raise ExecutionContractError(
                        "FIELD_ARRAY_SHAPE_MISMATCH",
                        "NumericalFeature.getReal/getImag returned aggregate [expression,solnum] data; "
                        "per-point FieldArray output requires getData/getImagData",
                    )
                field_point_count = 1
                field_point_coordinates_for_result = field_point_coordinates[:1]
            field_coords, field_units, field_metadata = _field_array_context(
                solution_binding,
                expressions,
                expression_units=expression_units,
                length_unit=ctx.get("length_unit"),
                point_count=field_point_count,
                point_coordinates=field_point_coordinates_for_result,
                point_coordinate_source="request",
                native_default_unit_expressions=(
                    [expr for expr, unit in zip(expressions, requested_units) if unit == ""]
                    if requested_units is not None else []
                ),
            )
            if requested_units is not None and "" in requested_units:
                field_metadata["native_default_unit_expressions"] = [
                    expr for expr, unit in zip(expressions, requested_units) if unit == ""
                ]
                field_metadata["native_default_unit_semantics"] = "native default or undefined; not dimensionless evidence"
            if raw_layout.startswith("expression,outer"):
                field_array_payload = FieldArray(
                    transformed,
                    axes=("expression", "outer", "inner", "point"),
                    coords=field_coords,
                    units=field_units,
                    metadata=field_metadata,
                    is_complex=field_array_is_complex,
                )
            else:
                field_array_payload = SolutionBinding.field_array_from_engine(
                    transformed,
                    solution_binding,
                    num_expressions=len(expressions),
                    layout=raw_layout,
                    selected_outer=(solution_binding.get("outer_indices") or [None])[0],
                    coords=field_coords,
                    units=field_units,
                    metadata=field_metadata,
                    is_complex=field_array_is_complex,
                )
            selectors: dict[str, Any] = {}
            if solution_spec.get("outer") is not None:
                selectors["outer"] = solution_spec["outer"]
            if solution_spec.get("inner") is not None:
                selectors["inner"] = solution_spec["inner"]
            if selectors:
                field_array_payload = _select_result_field(field_array_payload, selectors)
            transformed = field_array_payload.values

        try:
            readback_coords = _call(feature, "getCoordinates")
            if readback_coords is not None:
                if isinstance(readback_coords, Sequence) and len(readback_coords) == len(scaled_coord_matrix):
                    match = True
                    for r_row, s_row in zip(readback_coords, scaled_coord_matrix):
                        if not isinstance(r_row, Sequence) or len(r_row) != len(s_row):
                            match = False
                            break
                        if any(not math.isclose(float(r), float(s), rel_tol=1e-4, abs_tol=1e-5) for r, s in zip(r_row, s_row)):
                            match = False
                            break
                    readback_status = "VERIFIED" if match else "MISMATCH"
                else:
                    readback_status = "MISMATCH"
        except Exception:
            readback_status = "UNAVAILABLE"


    except Exception as exc:
        if isinstance(exc, ExecutionContractError):
            contract_error = exc
        else:
            engine_error = str(exc)
            transformed = None
    finally:
        attempt = _active_unknown_dispatch_attempt()
        if cleanup["created"] and attempt is not None and attempt.first_unknown is not None:
            attempt.block(numerical_list, "remove", (ephemeral_tag,))
            cleanup["cleanup_status"] = "SKIPPED_AFTER_FIRST_UNKNOWN"
            cleanup["cleanup_skip_reason"] = "a structured UNKNOWN prevents further SDK dispatch"
            cleanup["cleanup_failed"] = True
            cleanup["error"] = {
                "code": "EXECUTION_STATE_UNKNOWN",
                "message": "ephemeral cleanup was not attempted after structured UNKNOWN",
            }
        elif cleanup["created"]:
            _remove_ephemeral(numerical_list, ephemeral_tag, cleanup, [])

    attempt = _active_unknown_dispatch_attempt()
    if attempt is not None and attempt.first_unknown is not None:
        raise attempt.first_unknown
    if contract_error is not None:
        if isinstance(contract_error, _ResultBindingDrift):
            if cleanup["cleanup_failed"]:
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN",
                    "result.at_points binding drift could not be resolved because Interp cleanup was not verified",
                    stage="post_dispatch",
                    details={
                        "operation_error": contract_error.as_dict(),
                        "cleanup": cleanup,
                        "publish_allowed": False,
                    },
                ) from contract_error
            if _bind_result_binding_drift_proof(
                contract_error,
                operation="result.at_points",
                cleanup_records=[cleanup],
                cleanup_failed=cleanup["cleanup_failed"],
                attempt=attempt,
            ):
                raise contract_error
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                "result.at_points binding drift could not be certified after Interp cleanup",
                stage="post_dispatch",
                details={
                    "operation_error": contract_error.as_dict(),
                    "cleanup": cleanup,
                    "publish_allowed": False,
                },
            ) from contract_error
        raise contract_error

    try:
        verify_count_only_solution_binding("before_publish")
    except _ResultBindingDrift as exc:
        attempt = _active_unknown_dispatch_attempt()
        if attempt is not None and attempt.first_unknown is not None:
            raise attempt.first_unknown
        if cleanup["cleanup_failed"] or not _bind_result_binding_drift_proof(
            exc,
            operation="result.at_points",
            cleanup_records=[cleanup],
            cleanup_failed=cleanup["cleanup_failed"],
            attempt=attempt,
        ):
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                "result.at_points binding drift could not be certified after Interp cleanup",
                stage="post_dispatch",
                details={
                    "operation_error": exc.as_dict(),
                    "cleanup": cleanup,
                    "publish_allowed": False,
                },
            ) from exc
        raise
    unit_source = "NumericalFeature.getStringArray('unit') after result.at_points evaluation"
    output_units = dict(expression_units)
    if complex_mode == "phase" and transformed is not None:
        # The Interp property describes the input to atan2, not its output.
        output_units = {expression: "rad" for expression in expressions}
        unit_source = "PYTHON_MATH_ATAN2"
        if field_array_payload is not None:
            field_array_payload.units["expression"] = dict(output_units)
            field_array_payload.metadata.update({
                "expression_units": dict(output_units),
                "native_expression_units": dict(expression_units),
                "unit_readback_scope": "native_numerical_feature_property",
                "expression_unit_source": unit_source,
            })
    return {
        "values": transformed,
        "points": points,
        "point_count": point_count,
        "expressions": expressions,
        # Publish the resolver's read-back witness alongside the requested
        # dataset tag.  Consumers must be able to distinguish a native
        # dataset binding from an echoed request, especially for derived
        # datasets such as Join.
        "dataset": dataset_tag,
        "solution": solution_tag,
        "binding_source": (
            "resolve_dataset_binding(model, dataset_tag)"
            if isinstance(dataset_binding, Mapping) else None
        ),
        "dataset_binding": (
            dict(dataset_binding) if isinstance(dataset_binding, Mapping) else None
        ),
        "solution_axes": {
            "pair_mapping_complete": bool(
                isinstance(solution_binding, Mapping)
                and solution_binding.get("pair_mapping_complete") is True
            ),
            "outer": list(solution_binding.get("outer_indices", [])) if pair_mapping_complete else [],
            "inner": list(solution_binding.get("inner_indices", [])) if pair_mapping_complete else [],
            "parameters_complete": bool(pair_mapping_complete and solution_binding.get("parameters_complete") is True),
            "axis_metadata_complete": bool(pair_mapping_complete and solution_binding.get("axis_metadata_complete") is True),
            "numeric_count_observation": (
                dict(single_solution_count_observation)
                if single_solution_count_observation is not None else None
            ),
            "interpretation": (
            "numeric sample count may be bounded by direct stored or attached Stationary count getters, "
            "or the documented single-level attached frequency witness; outer/inner tuple mapping remains unavailable"
            if single_solution_count_observation is not None
                and single_solution_count_observation.get("status") in {
                    "VERIFIED_SINGLE_STORED_NUMERIC_COUNT",
                    "VERIFIED_SINGLE_ATTACHED_PARAMETRIC_NUMERIC_COUNT",
                    "VERIFIED_SINGLE_ATTACHED_STATIONARY_NUMERIC_COUNT",
                    "VERIFIED_ATTACHED_STATIONARY_NUMERIC_COUNT",
                }
                else "only a complete SolutionBinding establishes outer/inner tuples"
            ),
        },
        "feature_readback": {
            "data": data_readback,
            "data_status": data_readback_status,
            "source": "NumericalFeature.getString('data') after set('data')",
            "selection_application": point_selection_evidence,
            **({"requested_unit_application": requested_unit_evidence} if requested_units is not None else {}),
        },
        "coordinate_unit": coordinate_unit,
        "frame": frame,
        "expression_units": output_units,
        "native_expression_units": dict(expression_units),
        "expression_unit_source": unit_source,
        "coordinate_readback": {
            "status": readback_status,
            "coordinates": readback_coords,
            "unit": ctx.get("length_unit"),
        },
        "complex_mode": complex_mode,
        "is_complex": is_complex,
        "field_array": field_array_payload.to_dict() if field_array_payload is not None else None,
        "result_budget": {
            "status": (
                "PASS"
                if result_budget_records and all(
                    record.get("status") == "PASS" and record.get("allowed") is True
                    for record in result_budget_records
                ) and engine_error is None
                else ("BLOCKED" if result_budget_records or engine_error is not None else "UNVERIFIED")
            ),
            "limits": {
                "max_elements": RESULT_NUMERIC_PAYLOAD_MAX_ELEMENTS,
                "max_bytes": RESULT_NUMERIC_PAYLOAD_MAX_BYTES,
                "scope": "numeric_payload_only",
                "engine_internal_cache": "UNMEASURED",
            },
            "records": result_budget_records,
            "publish_allowed": bool(
                result_budget_records
                and all(record.get("publish_allowed") is True for record in result_budget_records)
                and engine_error is None
                and not cleanup["cleanup_failed"]
            ),
        },
        "cleanup": cleanup,
        "status": {
            "ok": engine_error is None and not cleanup["cleanup_failed"] and readback_status != "MISMATCH",
            "engine_error": engine_error,
            "cleanup_failed": cleanup["cleanup_failed"],
            "verification_status": "PASSED" if readback_status == "VERIFIED" else ("FAILED" if readback_status == "MISMATCH" else "UNVERIFIED"),
        },
        "verification_status": "PASSED" if readback_status == "VERIFIED" else ("FAILED" if readback_status == "MISMATCH" else "UNVERIFIED"),
    }


# Retain the original built-in identity; generic callbacks and caller mappings
# cannot create a read-ticket scope or certify the returned cleanup dictionary.
_ORIGINAL_RESULT_AT_POINTS = result_at_points

def result_at_points(worker, model_tag, arguments):
    from ._ephemeral_result_ticket import current_scope
    scope = current_scope()
    if scope is not None:
        scope.enter_builtin(worker, model_tag, arguments, _BUILTIN_RESULT_AT_POINTS)
    with result_unknown_dispatch_scope(worker, model_tag, arguments):
        data = _ORIGINAL_RESULT_AT_POINTS(worker, model_tag, arguments)
    if scope is not None:
        scope.finish_builtin(data)
    return data

_BUILTIN_RESULT_AT_POINTS = result_at_points

# ---------------------------------------------------------------------------
# W17 Probe / Derived Values & Table Management
# ---------------------------------------------------------------------------

def _result_feature_target(worker: Any, model_tag: str, path: Any, collection: str) -> tuple[dict[str, Any], str, Any, Any]:
    """Resolve a typed ``result.<collection>(tag)`` path and its owner list."""
    if not isinstance(path, Mapping):
        raise PreWriteRefusal("INVALID_NODE_PATH", f"{collection} CRUD requires a NodePath object")
    parsed = NodePath.from_wire(path, allow_empty=False)
    if not parsed.segments or parsed.segments[0].accessor != "result":
        raise PreWriteRefusal("INVALID_NODE_PATH", f"{collection} path must begin with the result accessor")
    if any(segment.accessor is not None for segment in parsed.segments[1:]):
        raise PreWriteRefusal("INVALID_NODE_PATH", f"{collection} path has an unsupported accessor after result")
    final = parsed.segments[-1]
    if final.collection != collection or final.tag is None:
        raise PreWriteRefusal("INVALID_NODE_PATH", f"path must end with collection={collection!r} and a tag")
    canonical = parsed.as_dict()
    _canonical_from_engine, node = resolve_path(worker, model_tag, canonical, label="path")
    model = bound_model(worker, model_tag)
    owner = _call(_call(model, "result"), collection)
    tags = tag_list(owner)
    tag = str(final.tag)
    if tag not in tags:
        raise node_not_found(f"{collection} feature {tag!r} does not exist; existing: {tags}")
    actual = _call(owner, "get", tag)
    return canonical, tag, owner, actual if actual is not None else node


def _result_feature_create_path(path: Any, collection: str) -> tuple[dict[str, Any], str]:
    if not isinstance(path, Mapping):
        raise PreWriteRefusal("INVALID_NODE_PATH", f"{collection} create path must be a NodePath object")
    parsed = NodePath.from_wire(path, allow_empty=False)
    if not parsed.segments or parsed.segments[0].accessor != "result":
        raise PreWriteRefusal("INVALID_NODE_PATH", f"{collection} path must begin with the result accessor")
    if any(segment.accessor is not None for segment in parsed.segments[1:]):
        raise PreWriteRefusal("INVALID_NODE_PATH", f"{collection} path has an unsupported accessor after result")
    final = parsed.segments[-1]
    if final.collection != collection or final.tag is None:
        raise PreWriteRefusal("INVALID_NODE_PATH", f"create path must end in {collection}:<tag>")
    return parsed.as_dict(), str(final.tag)


def _validate_result_feature_path(path: Any, collection: str) -> tuple[dict[str, Any], str]:
    """Validate a typed result path without touching the engine."""
    if not isinstance(path, Mapping):
        raise PreWriteRefusal("INVALID_NODE_PATH", f"{collection} path must be a NodePath object")
    parsed = NodePath.from_wire(path, allow_empty=False)
    if not parsed.segments or parsed.segments[0].accessor != "result":
        raise PreWriteRefusal("INVALID_NODE_PATH", f"{collection} path must begin with the result accessor")
    if any(segment.accessor is not None for segment in parsed.segments[1:]):
        raise PreWriteRefusal("INVALID_NODE_PATH", f"{collection} path has an unsupported accessor after result")
    final = parsed.segments[-1]
    if final.collection != collection or final.tag is None:
        raise PreWriteRefusal("INVALID_NODE_PATH", f"path must end with collection={collection!r} and a tag")
    return parsed.as_dict(), str(final.tag)


_NUMERICAL_PROPERTY_NAMES = frozenset({
    "expr", "data", "unit", "descr", "table", "solnum", "t", "method", "selection",
    "window", "frame", "dataset", "coord", "edim", "exprs",
})


def _normalise_feature_definition(definition: Any, *, allowed: frozenset[str]) -> list[tuple[str, Any]]:
    raw = require_mapping(definition, "definition")
    if "properties" in raw:
        if set(raw) != {"properties"}:
            raise ExecutionContractError("INVALID_REQUEST", "definition.properties cannot be mixed with direct fields")
        from ._g3_common import property_definition
        raw = property_definition(raw["properties"], "definition.properties")
    unknown = sorted(set(raw) - allowed - {"tag", "type_id"})
    if unknown:
        raise ExecutionContractError("INVALID_REQUEST", f"definition has unsupported properties: {unknown}")
    return [(str(name), _probe_unwrap_property_value(value, f"definition.{name}"))
            for name, value in raw.items() if name not in {"tag", "type_id"}]


def _table_matrix(value: Any, label: str) -> list[list[Any]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, Mapping)):
        raise ExecutionContractError("INVALID_REQUEST", f"{label} must be a rectangular array")
    rows = list(value)
    if not rows:
        return []
    converted: list[list[Any]] = []
    for r_index, row in enumerate(rows):
        if not isinstance(row, Sequence) or isinstance(row, (str, bytes, Mapping)):
            raise ExecutionContractError("INVALID_REQUEST", f"{label}[{r_index}] must be an array")
        vals = [_probe_unwrap_property_value(item, f"{label}[{r_index}][{c_index}]") for c_index, item in enumerate(row)]
        for c_index, item in enumerate(vals):
            if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(float(item)):
                raise ExecutionContractError("INVALID_REQUEST", f"{label}[{r_index}][{c_index}] must be finite numeric data")
        converted.append(vals)
    widths = {len(row) for row in converted}
    if len(widths) > 1:
        raise ExecutionContractError("INVALID_REQUEST", f"{label} must be rectangular")
    return converted


_TABLE_TARGET_UNSET = object()


def _table_matrix_shape(value: Any) -> tuple[int, tuple[int, ...]] | None:
    """Return a table matrix shape without treating malformed data as empty.

    ``getImag()`` is a separate native read.  A complex table whose imaginary
    matrix has a different shape must stay unreadable; turning a short matrix
    into a row-by-row best effort would expose the real component as if it were
    the complete table.
    """
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, Mapping)):
        return None
    rows = list(value)
    widths: list[int] = []
    for row in rows:
        if not isinstance(row, Sequence) or isinstance(row, (str, bytes, Mapping)):
            return None
        widths.append(len(row))
    return len(rows), tuple(widths)


def _table_matrix_matches(actual: Any, expected: Any) -> bool:
    """Compare native table matrices without accepting shape-only readback."""
    if not isinstance(actual, Sequence) or isinstance(actual, (str, bytes, Mapping)):
        return False
    if not isinstance(expected, Sequence) or isinstance(expected, (str, bytes, Mapping)):
        return False
    actual_rows = list(actual)
    expected_rows = list(expected)
    if len(actual_rows) != len(expected_rows):
        return False
    for actual_row, expected_row in zip(actual_rows, expected_rows):
        if not isinstance(actual_row, Sequence) or isinstance(actual_row, (str, bytes, Mapping)):
            return False
        if not isinstance(expected_row, Sequence) or isinstance(expected_row, (str, bytes, Mapping)):
            return False
        actual_values = list(actual_row)
        expected_values = list(expected_row)
        if len(actual_values) != len(expected_values):
            return False
        for actual_value, expected_value in zip(actual_values, expected_values):
            # Native complex table accessors may be exposed as {real, imag}
            # rows.  The real and imaginary matrices are compared separately.
            if isinstance(actual_value, Mapping) and "real" in actual_value:
                actual_value = actual_value.get("real")
            if isinstance(expected_value, Mapping) and "real" in expected_value:
                expected_value = expected_value.get("real")
            if isinstance(actual_value, bool) or isinstance(expected_value, bool):
                # ``bool`` is an ``int`` subclass in Python; it is not valid
                # numeric table data and must never compare equal to 0/1.
                return False
            if isinstance(actual_value, (int, float)) and isinstance(expected_value, (int, float)):
                # A table setter performs no arithmetic.  Native doubles must
                # round-trip exactly; a tolerance would accept an ignored
                # setter for small nonzero values (for example 0 vs 1e-13).
                if actual_value != expected_value:
                    return False
            elif actual_value != expected_value:
                return False
    return True


def _table_readback(node: Any, *, expected_data: Any = _TABLE_TARGET_UNSET,
                    expected_imaginary: Any = _TABLE_TARGET_UNSET,
                    expected_headers: Any = _TABLE_TARGET_UNSET,
                    expected_tag: Any = _TABLE_TARGET_UNSET,
                    expected_type: Any = _TABLE_TARGET_UNSET) -> dict[str, Any]:
    """Read a table and compare only fields for which a target was supplied.

    A plain inspection has no expected target and therefore publishes
    ``match=None``.  ``True`` is reserved for a real post-write comparison;
    this prevents a readable table query from being mistaken for proof of a
    prior setter.
    """
    headers_probe = call_probe(node, "getColumnHeaders")
    headers = list(headers_probe["value"]) if headers_probe["ok"] and isinstance(headers_probe["value"], (list, tuple)) else None
    real_probe = call_probe(node, "getReal")
    data_error = real_probe.get("error") if not real_probe["ok"] else None
    if real_probe["ok"]:
        real = real_probe["value"]
    else:
        data_probe = call_probe(node, "getTableData", True)
        if not data_probe["ok"]:
            data_probe = call_probe(node, "getTableData")
        real = data_probe["value"] if data_probe["ok"] else None
        data_error = data_probe.get("error") if not data_probe["ok"] else None
    imag_probe = call_probe(node, "getImag")
    imag = imag_probe["value"] if imag_probe["ok"] else None
    complex_probe = call_probe(node, "isComplex")
    is_complex = complex_probe["value"] if complex_probe["ok"] and isinstance(complex_probe["value"], bool) else None
    tag_probe = None
    actual_tag = None
    if expected_tag is not _TABLE_TARGET_UNSET:
        tag_probe = call_probe(node, "tag")
        if tag_probe["ok"] and isinstance(tag_probe["value"], str) and tag_probe["value"]:
            actual_tag = tag_probe["value"]
    type_probe = None
    actual_type = None
    if expected_type is not _TABLE_TARGET_UNSET:
        type_probe = call_probe(node, "getType")
        if type_probe["ok"] and isinstance(type_probe["value"], str) and type_probe["value"]:
            actual_type = type_probe["value"]

    # A true native complex flag makes getImag() mandatory.  A failed or
    # malformed imaginary read is not a readable real-only table.  Conversely,
    # a native false flag is sufficient proof that no imaginary component is
    # part of the table, even when the optional getImag() method is absent.
    real_shape = _table_matrix_shape(real)
    imag_shape = _table_matrix_shape(imag) if imag_probe["ok"] else None
    imaginary_shape_error: dict[str, Any] | None = None
    if is_complex is True and (not imag_probe["ok"] or imag is None):
        imaginary_shape_error = imag_probe.get("error") or {
            "code": "TABLE_IMAGINARY_UNREADABLE",
            "message": "isComplex() reported a complex table but getImag() returned no data",
        }
    elif is_complex is not False and imag_probe["ok"] and imag is not None and real_shape != imag_shape:
        imaginary_shape_error = {
            "code": "TABLE_IMAGINARY_SHAPE_MISMATCH",
            "message": f"real table shape {real_shape!r} differs from imaginary table shape {imag_shape!r}",
        }
    elif is_complex is None and (not imag_probe["ok"] or imag is None):
        # Without either a complex flag or an imaginary getter, the caller
        # cannot establish that a real-only table is what the engine returned.
        imaginary_shape_error = imag_probe.get("error") or {
            "code": "TABLE_COMPLEX_STATUS_UNREADABLE",
            "message": "table complex status and imaginary data could not be read",
        }
    if real is None:
        rows: Any = None
    elif (
        imag is not None
        and isinstance(real, (list, tuple))
        and isinstance(imag, (list, tuple))
        and _table_matrix_shape(real) is not None
        and _table_matrix_shape(imag) is not None
    ):
        rows = []
        for r_index, row in enumerate(real):
            irow = imag[r_index] if r_index < len(imag) else []
            rows.append([
                {"real": value, "imag": irow[c_index]}
                if c_index < len(irow) else value
                for c_index, value in enumerate(row)
            ])
    else:
        rows = real

    targets: dict[str, bool] = {}
    if expected_data is not _TABLE_TARGET_UNSET:
        targets["data"] = real is not None and _table_matrix_matches(real, expected_data)
    if expected_imaginary is not _TABLE_TARGET_UNSET:
        targets["imaginary"] = imag is not None and _table_matrix_matches(imag, expected_imaginary)
    if expected_headers is not _TABLE_TARGET_UNSET:
        targets["headers"] = headers is not None and headers == list(expected_headers)
    if expected_tag is not _TABLE_TARGET_UNSET:
        targets["tag"] = actual_tag is not None and actual_tag == expected_tag
    if expected_type is not _TABLE_TARGET_UNSET:
        targets["type_id"] = actual_type is not None and actual_type == expected_type
    if targets:
        # A target-scoped verification only requires the fields it is proving.
        # In particular, an empty create must be able to prove tag/type even
        # when the native empty table has no data rows or optional complex
        # accessors yet.
        target_readable = True
        if expected_data is not _TABLE_TARGET_UNSET:
            target_readable = target_readable and real is not None
        if expected_imaginary is not _TABLE_TARGET_UNSET:
            target_readable = target_readable and imag is not None
        if expected_headers is not _TABLE_TARGET_UNSET:
            target_readable = target_readable and headers_probe["ok"]
        strict_complex_read = (
            expected_data is not _TABLE_TARGET_UNSET
            or expected_imaginary is not _TABLE_TARGET_UNSET
        )
    else:
        # Unscoped get/list inspection still needs a complete native table
        # readback; otherwise a failed getter would look like a real-only
        # table with ``match=None``.
        target_readable = headers_probe["ok"] and real is not None
        strict_complex_read = True
    if imaginary_shape_error is not None and strict_complex_read:
        target_readable = False
    if expected_tag is not _TABLE_TARGET_UNSET:
        target_readable = target_readable and tag_probe is not None and tag_probe["ok"]
    if expected_type is not _TABLE_TARGET_UNSET:
        target_readable = target_readable and type_probe is not None and type_probe["ok"]
    match: bool | None = None if not targets else (target_readable and all(targets.values()))
    return {
        "readable": target_readable,
        "match": match,
        "headers": headers,
        "data": rows,
        "imaginary": imag,
        "tag": actual_tag,
        "type_id": actual_type,
        "header_readback": headers_probe.get("error"),
        "data_readback": data_error,
        "imaginary_readback": imaginary_shape_error or (imag_probe.get("error") if not imag_probe["ok"] else None),
        "complex": is_complex,
        "complex_readback": complex_probe.get("error") if not complex_probe["ok"] else None,
        "tag_readback": tag_probe.get("error") if tag_probe is not None and not tag_probe["ok"] else None,
        "type_readback": type_probe.get("error") if type_probe is not None and not type_probe["ok"] else None,
        "match_details": targets or None,
    }


def _table_definition_targets(node: Any, definition: Mapping[str, Any], *,
                              expected_tag: Any = _TABLE_TARGET_UNSET,
                              expected_type: Any = _TABLE_TARGET_UNSET) -> dict[str, Any]:
    """Read back every field requested by one table mutation in one proof.

    Per-setter readbacks stop the mutation sequence at the first immediate
    failure.  This final readback is still necessary because a later setter
    (for example, a header setter) can alter an earlier data value.
    """
    expected_data = (
        _table_matrix(definition["data"], "definition.data")
        if "data" in definition else _TABLE_TARGET_UNSET
    )
    expected_imaginary = (
        _table_matrix(definition["imaginary"], "definition.imaginary")
        if "imaginary" in definition else _TABLE_TARGET_UNSET
    )
    expected_headers = list(definition["headers"]) if "headers" in definition else _TABLE_TARGET_UNSET
    readback = _table_readback(
        node,
        expected_data=expected_data,
        expected_imaginary=expected_imaginary,
        expected_headers=expected_headers,
        expected_tag=expected_tag,
        expected_type=expected_type,
    )
    details = dict(readback.get("match_details") or {})
    if "imaginary" in definition:
        # A requested imaginary matrix is valid only when the native feature
        # explicitly confirms that it is complex.  Matching numbers alone are
        # not proof that COMSOL retained the complex table state.
        complex_state = readback.get("complex")
        if complex_state is not True:
            details["complex"] = False if complex_state is False else None
            if complex_state is None:
                readback["readable"] = False
                readback["match"] = None
            else:
                readback["match"] = False
            readback["match_details"] = details
    elif "data" in definition:
        # A real-only setter must prove that a prior complex value was cleared.
        # If the native flag remains true, compare a zero imaginary matrix; a
        # false flag itself is the native proof of real-only storage.  When the
        # flag is unavailable, an exact all-zero imaginary read is an equally
        # explicit proof; an absent/failed imaginary read remains unknown.
        complex_state = readback.get("complex")
        if complex_state is None:
            expected_real = _table_matrix(definition["data"], "definition.data")
            zero_imaginary = [[0.0 for _ in row] for row in expected_real]
            zero_match = readback.get("imaginary") is not None and _table_matrix_matches(
                readback.get("imaginary"), zero_imaginary
            )
            details["real_only_zero_imaginary"] = zero_match
            if not zero_match:
                readback["readable"] = False
                readback["match"] = None
            else:
                details["real_only_complex_status"] = None
        elif complex_state is True:
            expected_real = _table_matrix(definition["data"], "definition.data")
            zero_imaginary = [[0.0 for _ in row] for row in expected_real]
            zero_match = readback.get("imaginary") is not None and _table_matrix_matches(
                readback.get("imaginary"), zero_imaginary
            )
            details["real_only_zero_imaginary"] = zero_match
            if not zero_match:
                readback["match"] = False
        else:
            details["real_only_complex_status"] = True
        readback["match_details"] = details
    return readback


def _table_final_write_check(readback: Mapping[str, Any], failed: list[Any], *,
                             unknown: bool) -> bool:
    """Append a truthful final mismatch/unreadability failure, if needed."""
    if readback.get("match") is True:
        return unknown
    readable = bool(readback.get("readable"))
    failed.append({
        "step": "final_readback",
        "error": {
            "code": "READBACK_MISMATCH" if readable else "EXECUTION_STATE_UNKNOWN",
            "message": "final table readback did not confirm every requested value and identity field",
        },
        "readback": dict(readback),
    })
    return bool(unknown or not readable)


def _table_write(node: Any, definition: Mapping[str, Any]) -> tuple[list[Any], list[Any], list[Any], bool]:
    """Apply table data/header mutations once each, stopping on first error."""
    applied: list[Any] = []
    failed: list[Any] = []
    not_executed: list[Any] = []
    unknown = False
    if "imaginary" in definition and "data" not in definition:
        raise ExecutionContractError("INVALID_REQUEST", "definition.imaginary requires definition.data")
    if "data" in definition:
        data = _table_matrix(definition["data"], "definition.data")
        imag = _table_matrix(definition["imaginary"], "definition.imaginary") if "imaginary" in definition else None
        try:
            if imag is None:
                _call(node, "setTableData", data)
            else:
                if len(imag) != len(data) or any(len(a) != len(b) for a, b in zip(imag, data)):
                    raise ExecutionContractError("INVALID_REQUEST", "definition.imaginary shape differs from data")
                _call(node, "setTableData", data, imag)
        except Exception as exc:
            failed.append({"step": "data", "error": {"code": getattr(exc, "code", "ENGINE_CALL_FAILED"), "message": str(exc)}})
            if "headers" in definition:
                not_executed.append({"step": "headers"})
            return applied, failed, not_executed, True
        readback = _table_readback(
            node,
            expected_data=data,
            expected_imaginary=imag if imag is not None else _TABLE_TARGET_UNSET,
        )
        # The COMSOL 6.4 TableBaseFeature exposes isComplex().  A complex
        # setter must prove that flag and a real-only rewrite must prove that
        # the flag is false or that every native imaginary cell is zero.
        if imag is not None and readback.get("complex") is not True:
            if readback.get("complex") is None:
                readback["readable"] = False
                readback["match"] = None
            else:
                readback["match"] = False
                details = dict(readback.get("match_details") or {})
                details["complex"] = False
                readback["match_details"] = details
        # A real-only rewrite of a previously complex table must not leave a
        # stale imaginary matrix behind.  Verify zero imaginary values when
        # the native getter is available.  If isComplex() is unavailable, an
        # exact zero imaginary read can still prove a real-only result; an
        # absent or nonzero imaginary read remains UNKNOWN/mismatched.
        if imag is None:
            if readback.get("complex") is None:
                zero_imaginary = [[0.0 for _ in row] for row in data]
                zero_match = readback.get("imaginary") is not None and _table_matrix_matches(
                    readback.get("imaginary"), zero_imaginary
                )
                details = dict(readback.get("match_details") or {})
                details["real_only_zero_imaginary"] = zero_match
                readback["match_details"] = details
                if not zero_match:
                    readback["readable"] = False
                    readback["match"] = None
            elif readback.get("complex") is True:
                zero_imaginary = [[0.0 for _ in row] for row in data]
                readback = _table_readback(
                    node,
                    expected_data=data,
                    expected_imaginary=zero_imaginary,
                )
            else:
                details = dict(readback.get("match_details") or {})
                details["real_only_complex_status"] = True
                readback["match_details"] = details
        applied.append({"step": "data", "requested_rows": len(data), "readback": readback})
        if not readback.get("readable") or readback.get("match") is not True:
            code = "EXECUTION_STATE_UNKNOWN" if not readback.get("readable") else "READBACK_MISMATCH"
            failed.append({
                "step": "data",
                "error": {"code": code, "message": "table data readback did not confirm the requested real/imaginary values"},
            })
            if "headers" in definition:
                not_executed.append({"step": "headers"})
            unknown = not readback.get("readable")
            return applied, failed, not_executed, unknown
    if "headers" in definition:
        headers = definition["headers"]
        if not isinstance(headers, Sequence) or isinstance(headers, (str, bytes, Mapping)) or not all(isinstance(v, str) and v for v in headers):
            raise ExecutionContractError("INVALID_REQUEST", "definition.headers must be a non-empty array of strings")
        try:
            _call(node, "setColumnHeaders", list(headers))
        except Exception as exc:
            failed.append({"step": "headers", "error": {"code": getattr(exc, "code", "ENGINE_CALL_FAILED"), "message": str(exc)}})
            unknown = True
            return applied, failed, not_executed, unknown
        readback = _table_readback(node, expected_headers=list(headers))
        applied.append({"step": "headers", "requested": list(headers), "readback": readback})
        if not readback.get("readable") or readback.get("match") is not True:
            code = "EXECUTION_STATE_UNKNOWN" if not readback.get("readable") else "READBACK_MISMATCH"
            failed.append({
                "step": "headers",
                "error": {"code": code, "message": "table header readback did not confirm the requested headers"},
            })
            unknown = not readback.get("readable")
    return applied, failed, not_executed, unknown

def _validate_direct_numerical_components(
    data: Any,
    *,
    layout: str,
    num_expressions: int,
    label: str,
) -> tuple[int, ...]:
    """Validate a direct numerical getter's documented rectangular numeric axes."""
    dimensions = {
        "expression,solnum": 2,
        "expression,solnum,point": 3,
    }
    rank = dimensions.get(layout)
    if rank is None:
        raise ExecutionContractError(
            "FIELD_ARRAY_SHAPE_MISMATCH",
            f"{label} returned unsupported numerical layout {layout!r}",
        )

    def visit(value: Any, depth: int, path: str) -> tuple[int, ...]:
        if depth == rank:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ExecutionContractError("INVALID_RESULT", f"{label} {path} is not a real numeric cell")
            try:
                finite = math.isfinite(float(value))
            except (TypeError, ValueError, OverflowError):
                finite = False
            if not finite:
                raise ExecutionContractError("INVALID_JSON_RESULT", f"{label} {path} is not finite JSON")
            return ()
        if (not isinstance(value, Sequence)
                or isinstance(value, (str, bytes, Mapping)) or not value):
            raise ExecutionContractError(
                "FIELD_ARRAY_SHAPE_MISMATCH",
                f"{label} {path} is not a non-empty numeric axis",
            )
        items = list(value)
        if depth == 0 and len(items) != num_expressions:
            raise ExecutionContractError(
                "FIELD_ARRAY_SHAPE_MISMATCH",
                f"{label} returned {len(items)} expression rows, expected {num_expressions}",
            )
        child_shapes = [visit(item, depth + 1, f"{path}[{index}]")
                        for index, item in enumerate(items)]
        expected_child = child_shapes[0]
        if any(shape != expected_child for shape in child_shapes[1:]):
            raise ExecutionContractError(
                "FIELD_ARRAY_SHAPE_MISMATCH",
                f"{label} returned ragged numeric axes",
            )
        return (len(items), *expected_child)

    if type(num_expressions) is not int or num_expressions < 1:
        raise ExecutionContractError("FIELD_ARRAY_SHAPE_MISMATCH", f"{label} has no positive expression count")
    return visit(data, 0, "data")


def _direct_binding_properties(node: Any, stage: str) -> dict[str, Any]:
    """Read each published property through its declared native value type."""
    from copy import deepcopy

    names = _call(node, "properties")
    if (not isinstance(names, Sequence) or isinstance(names, (str, bytes, Mapping))
            or any(type(name) is not str or not name for name in names)
            or len(set(names)) != len(names)):
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_UNVERIFIED", f"property inventory is unreadable at {stage}",
            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )
    methods = {
        "Boolean": ("getBoolean", 0, bool),
        "BooleanArray": ("getBooleanArray", 1, bool),
        "BooleanMatrix": ("getBooleanMatrix", 2, bool),
        "String": ("getString", 0, str),
        "StringArray": ("getStringArray", 1, str),
        "StringMatrix": ("getStringMatrix", 2, str),
        "Int": ("getInt", 0, int),
        "IntArray": ("getIntArray", 1, int),
        "IntMatrix": ("getIntMatrix", 2, int),
        "Double": ("getDouble", 0, float),
        "DoubleArray": ("getDoubleArray", 1, float),
        "DoubleMatrix": ("getDoubleMatrix", 2, float),
        # COMSOL documents StringArray as the unevaluated representation.
        "DoubleRowMatrix": ("getStringArray", 1, str),
    }

    declared_value_type = _python_method_is_declared(node, "getValueType")
    fixture_props: Mapping[str, Any] | None = None
    if declared_value_type is False:
        # The lightweight fixture adapter predates getValueType(). Its
        # concrete ``props`` mapping is a safe positive-control readback; do
        # not ask a dynamic proxy whether an arbitrary getter is callable.
        from inspect import getattr_static
        try:
            candidate = getattr_static(node, "props")
        except AttributeError:
            candidate = None
        if isinstance(candidate, Mapping):
            fixture_props = candidate
        else:
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_UNVERIFIED",
                f"property value types are unavailable at {stage}",
                details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
            )

    def fixture_type(name: str, value: Any) -> str:
        if name == "data" and value is None:
            # COMSOL's unset String data property reads back as an empty tag.
            return "String"
        if type(value) is bool:
            return "Boolean"
        if type(value) is str:
            return "String"
        if type(value) is int:
            return "Int"
        if type(value) is float:
            return "Double"
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            if not value:
                return "StringArray" if name in {"expr", "unit"} else "FixtureEmptyArray"
            if all(type(item) is str for item in value):
                return "StringArray"
            if all(type(item) is bool for item in value):
                return "BooleanArray"
            if all(type(item) is int for item in value):
                return "IntArray"
            if all(type(item) in (int, float) for item in value):
                return "DoubleArray"
            if all(isinstance(item, Sequence) and not isinstance(item, (str, bytes))
                   for item in value):
                if value and all(all(type(cell) is str for cell in row) for row in value):
                    return "StringMatrix"
                if value and all(all(type(cell) is bool for cell in row) for row in value):
                    return "BooleanMatrix"
                if value and all(all(type(cell) is int for cell in row) for row in value):
                    return "IntMatrix"
                if value and all(all(type(cell) in (int, float) for cell in row) for row in value):
                    return "DoubleMatrix"
        if value is None:
            return "FixtureNull"
        return f"Fixture:{type(value).__name__}"

    def valid(value: Any, rank: int, scalar: type) -> bool:
        if rank:
            return (isinstance(value, Sequence) and not isinstance(value, (str, bytes, Mapping))
                    and all(valid(item, rank - 1, scalar) for item in value))
        if scalar is float:
            return type(value) in (int, float) and math.isfinite(value)
        return type(value) is scalar

    values: dict[str, Any] = {}
    for name in sorted(names):
        if fixture_props is not None:
            if name not in fixture_props:
                raise ExecutionContractError(
                    "NATIVE_RESULT_BINDING_UNVERIFIED",
                    f"property {name!r} is absent from the fixture readback at {stage}",
                    details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
                )
            raw_value = fixture_props[name]
            value_type = fixture_type(name, raw_value)
            if name == "data":
                # Read the feature's actual data property when it has a
                # non-empty tag. Lightweight fixtures use None for unset.
                value = ("" if raw_value is None or raw_value == ""
                         else _call(node, "getString", name))
            elif name in {"expr", "unit"} and value_type == "StringArray":
                value = _call(node, "getStringArray", name)
            else:
                value = raw_value
            values[name] = {"type": value_type, "value": deepcopy(value)}
            continue
        value_type = _call(node, "getValueType", name)
        spec = methods.get(value_type) if type(value_type) is str else None
        if spec is None:
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_UNVERIFIED", f"property {name!r} has no supported native type at {stage}",
                details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
            )
        method, rank, scalar = spec
        value = _call(node, method, name)
        if not valid(value, rank, scalar):
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_UNVERIFIED", f"property {name!r} has malformed native readback at {stage}",
                details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
            )
        values[name] = {"type": value_type, "value": deepcopy(value)}
    return values


def _direct_numerical_dataset_tag(properties: Mapping[str, Any], stage: str) -> str | None:
    """Return data only when the property inventory exposes a non-empty string."""
    entry = properties.get("data")
    if entry is None:
        return None
    if not isinstance(entry, Mapping) or entry.get("type") != "String":
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_UNVERIFIED",
            f"numerical data property has no verified string value at {stage}",
            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )
    value = entry.get("value")
    if type(value) is not str:
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_UNVERIFIED",
            f"numerical data property is not a readable string at {stage}",
            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )
    if not value:
        return None
    if value != value.strip():
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_UNVERIFIED",
            f"numerical data property is not a normalized tag at {stage}",
            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )
    return value


def _python_method_is_declared(receiver: Any, method: str) -> bool | None:
    """Inspect concrete fake adapters without trusting RemoteJava.__getattr__."""
    from inspect import getattr_static
    from ._java_worker import RemoteJava

    if isinstance(receiver, RemoteJava):
        return None
    try:
        declared = getattr_static(receiver, method)
    except AttributeError:
        return False
    return callable(declared)


def _python_method_accepts_positional(receiver: Any, method: str, count: int) -> bool:
    """Inspect concrete adapter signatures without probing a possibly absent overload."""
    from inspect import (
        getattr_static, isfunction, ismethod, ismethoddescriptor, signature,
    )

    try:
        declared = getattr_static(receiver, method)
    except AttributeError:
        return False
    if isinstance(declared, property):
        return False
    leading_arguments = 0
    try:
        instance_namespace = getattr_static(receiver, "__dict__")
    except AttributeError:
        instance_namespace = None
    is_instance_attribute = (
        isinstance(instance_namespace, Mapping)
        and instance_namespace.get(method) is declared
    )
    if is_instance_attribute:
        pass
    elif isinstance(declared, staticmethod):
        declared = declared.__func__
    elif isinstance(declared, classmethod):
        declared = declared.__func__
        leading_arguments = 1
    elif isfunction(declared) or ismethoddescriptor(declared):
        leading_arguments = 1
    elif not ismethod(declared) and not callable(declared):
        return False
    try:
        signature(declared).bind(*([object()] * (leading_arguments + count)))
    except (TypeError, ValueError):
        return False
    return True


def _direct_numerical_node_snapshot(
    node: Any, feature_type: str, stage: str,
    expected: Mapping[str, Any] | None = None,
    *, model: Any | None = None, results: Any | None = None,
    feature_tag: str | None = None,
) -> dict[str, Any]:
    """Recheck node-local result identity when no dataset collection is exposed."""
    def refuse(code: str, message: str) -> None:
        raise ExecutionContractError(
            code, message, details={"stage": stage, "publish_allowed": False},
            stage="post_dispatch",
        )

    def string_array(value: Any, name: str) -> list[str]:
        if type(value) is str:
            return [value]
        if (isinstance(value, Sequence) and not isinstance(value, (str, bytes, Mapping))
                and all(type(item) is str for item in value)):
            return list(value)
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"{name} is not readable at {stage}")
        raise AssertionError("unreachable")

    if model is None:
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"model handle is unavailable for Results verification at {stage}")
    if results is None:
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"captured Results handle is unavailable at {stage}")
    try:
        current_results = _call(model, "result")
    except Exception as exc:
        _raise_preserved_unknown_native_failure(exc)
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_UNVERIFIED",
            f"current model.result() is unreadable at {stage}",
            details={"stage": stage, "publish_allowed": False},
            stage="post_dispatch",
        ) from exc
    _require_direct_entity_reference(
        results, current_results, stage, kind="Results",
    )
    if _result_dataset_collection_exposed(results) is not None:
        refuse(
            "NATIVE_RESULT_BINDING_DRIFT" if expected is not None else "NATIVE_RESULT_BINDING_UNVERIFIED",
            f"Results.dataset() became available during node-only evaluation at {stage}",
        )

    actual_type = _call(node, "getType")
    if actual_type != feature_type:
        refuse("NATIVE_RESULT_BINDING_DRIFT", f"numerical feature type changed at {stage}")
    expressions = string_array(_call(node, "getStringArray", "expr"), "expressions")
    units = string_array(_call(node, "getStringArray", "unit"), "units")
    if not expressions or any(not value for value in expressions):
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"numerical expressions are empty at {stage}")
    if len(units) not in (0, len(expressions)):
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"numerical units do not align at {stage}")

    property_capability = _python_method_is_declared(node, "properties")
    properties = (
        None if property_capability is False
        else _direct_binding_properties(node, stage)
    )
    dataset_tag = (
        _direct_numerical_dataset_tag(properties, stage)
        if isinstance(properties, Mapping) else None
    )
    snapshot = {
        "type": actual_type,
        "dataset": dataset_tag,
        "expressions": expressions,
        "units": units,
        "properties": properties,
    }
    if results is not None and type(feature_tag) is str and feature_tag:
        declared = _python_method_is_declared(results, "numerical")
        if declared is None or (
            declared and _python_method_accepts_positional(results, "numerical", 1)
        ):
            _direct_numerical_feature_witness(
                node, feature_tag, {"results": results}, stage,
            )
        else:
            _direct_numerical_feature_collection_witness(
                node, feature_tag, results, stage,
            )
    if expected is not None and snapshot != expected:
        refuse("NATIVE_RESULT_BINDING_DRIFT", f"numerical node binding changed at {stage}")
    return snapshot


def _direct_binding_selection(node: Any, stage: str, *, optional: bool) -> dict[str, Any]:
    """Observe ROI membership when the receiver type exposes a selection API."""
    declared = _python_method_is_declared(node, "selection")
    if declared is False:
        if optional:
            return {"scope": "none"}
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_UNVERIFIED", f"selection is unavailable at {stage}",
            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )
    selection = _call(node, "selection")
    if selection is None:
        if optional:
            return {"scope": "none"}
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_UNVERIFIED", f"selection is absent at {stage}",
            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )
    geometry = _call(selection, "geom")
    dimension = _call(selection, "dim")
    dimensions = _call(selection, "dimension")
    named = _call(selection, "named")
    entities = require_entity_id_array(
        _call(selection, "entities"), "Result.selection().entities()", allow_empty=True,
    )
    inheriting = _call(selection, "isInheriting")
    if (type(geometry) is not str or not geometry
            or type(dimension) is not int or dimension < 0
            or not isinstance(dimensions, (list, tuple)) or not dimensions
            or any(type(value) is not int or not 0 <= value <= 3 for value in dimensions)
            or len(set(dimensions)) != len(dimensions) or max(dimensions) != dimension
            or (named is not None and type(named) is not str)
            or type(inheriting) is not bool):
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_UNVERIFIED", f"selection readback is incomplete at {stage}",
            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )
    checked_dimensions = set(dimensions)
    if inheriting:
        checked_dimensions.update(range(dimension + 1))
    entities_by_dimension = {
        dim: require_entity_id_array(
            _call(selection, "entities", dim), f"Result.selection().entities({dim})", allow_empty=True,
        )
        for dim in sorted(checked_dimensions)
    }
    if entities_by_dimension[dimension] != list(entities):
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_UNVERIFIED", f"selection dimension readbacks disagree at {stage}",
            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )
    return {"geometry": geometry, "dimension": dimension, "dimensions": list(dimensions),
            "named": named, "entities": list(entities), "entities_by_dimension": entities_by_dimension,
            "is_inheriting": inheriting}


def _direct_solution_metadata(
    solution: Any, solution_tag: str, binding: Mapping[str, Any], stage: str,
    *, expected: Mapping[str, Any] | None, solution_info: Any,
) -> dict[str, Any]:
    """Verify solution ownership and complete real/imaginary parameter identity.

    The fixed Worker exposes SolutionInfo.getSolverSequence and
    SolverSequence.getPValsImag. The solver witness is admitted only after
    getISol, parameter names, and real rows reconcile with the SolutionInfo
    mapping.
    """
    def refuse(message: str) -> None:
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_DRIFT" if expected is not None else "NATIVE_RESULT_BINDING_UNVERIFIED",
            message, details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )

    if binding.get("read_errors") != []:
        refuse(f"solution parameter metadata is incomplete at {stage}")
    info = solution_info
    if info is None:
        refuse(f"SolutionInfo is unavailable at {stage}")
    levels = _call(info, "getLevels")
    level_names = _call(info, "getLevelNames")
    if (type(levels) is not int or levels < 0
            or not isinstance(level_names, (list, tuple)) or len(level_names) != levels
            or any(type(name) is not str or not name for name in level_names)
            or list(level_names) != binding.get("level_names")):
        refuse(f"solution levels are incomplete or inconsistent at {stage}")
    labels = binding.get("outer_indices")
    pairs = binding.get("solnum_pairs")
    if (not isinstance(labels, (list, tuple)) or len(labels) != 1
            or type(labels[0]) is not int or not isinstance(pairs, (list, tuple))):
        refuse(f"solution owner mapping is incomplete at {stage}")
    owner = _call(info, "getSolverSequence", labels[0])
    if type(owner) is not str or not owner or owner != solution_tag:
        refuse(f"solution owner differs from the dataset binding at {stage}")

    solver_names = _call(solution, "getPNames")
    if (not isinstance(solver_names, (list, tuple))
            or any(type(name) is not str or not name for name in solver_names)
            or len(set(solver_names)) != len(solver_names)):
        refuse(f"solver parameter names are incomplete at {stage}")
    names_by_pair = binding.get("parameter_names_by_pair")
    values_by_pair = binding.get("parameter_values_by_pair")
    units_by_pair = binding.get("parameter_units_by_pair")
    if any(not isinstance(value, Mapping) for value in (names_by_pair, values_by_pair, units_by_pair)):
        refuse(f"solution parameter rows are incomplete at {stage}")
    pair_keys = {(row["outer"], row["inner"]) for row in pairs}
    if any(set(value) != pair_keys for value in (names_by_pair, values_by_pair, units_by_pair)):
        refuse(f"solution parameter rows do not cover every pair at {stage}")

    # SolutionBinding supports legacy single-row normalization. A direct CRUD
    # identity witness needs the actual documented two-dimensional readback,
    # including an explicit empty row for a solution with no parameters.
    pair_arguments = [[row["outer"], row["inner"]] for row in pairs]
    raw_rows: dict[str, Any] = {}
    for method in ("getPNames", "getPvals", "getUnits"):
        rows = _call(info, method, pair_arguments)
        if (not isinstance(rows, (list, tuple)) or len(rows) != len(pairs)
                or any(not isinstance(row, (list, tuple)) for row in rows)):
            refuse(f"{method} returned incomplete parameter rows at {stage}")
        raw_rows[method] = rows

    observations: list[dict[str, Any]] = []
    for index, row in enumerate(pairs):
        key = (row["outer"], row["inner"])
        names, real, units = names_by_pair[key], values_by_pair[key], units_by_pair[key]
        if (not isinstance(names, (list, tuple)) or list(names) != list(solver_names)
                or not isinstance(real, (list, tuple)) or len(real) != len(names)
                or not isinstance(units, (list, tuple)) or len(units) != len(names)
                or any(type(unit) is not str and unit is not None for unit in units)
                or any(type(value) not in (int, float) or not math.isfinite(value) for value in real)):
            refuse(f"solution parameter rows are malformed at {stage}")
        raw_units = [None if value is None or value == "" else value for value in raw_rows["getUnits"][index]]
        if (any(type(value) not in (int, float) or not math.isfinite(value)
                for value in raw_rows["getPvals"][index])
                or list(raw_rows["getPNames"][index]) != list(names)
                or list(raw_rows["getPvals"][index]) != list(real)
                or raw_units != list(units)):
            refuse(f"solution parameter rows changed during readback at {stage}")
        local_index = _call(info, "getISol", row["outer"], row["inner"])
        if (not isinstance(local_index, (list, tuple)) or len(local_index) != 2
                or any(type(value) is not int for value in local_index)
                or not 0 <= local_index[1] < len(pairs)
                or list(local_index) != [0, row["solnum"] - 1]):
            refuse(f"solution index mapping does not match the solver at {stage}")
        imaginary: list[Any] = []
        if names:
            solver_real = _call(solution, "getPVals", row["solnum"])
            solver_imag = _call(solution, "getPValsImag", row["solnum"])
            if (not isinstance(solver_real, (list, tuple))
                    or any(type(value) not in (int, float) or not math.isfinite(value) for value in solver_real)
                    or list(solver_real) != list(real)
                    or not isinstance(solver_imag, (list, tuple)) or len(solver_imag) != len(names)
                    or any(type(value) not in (int, float) or not math.isfinite(value) for value in solver_imag)):
                refuse(f"solver parameter values do not match SolutionInfo at {stage}")
            imaginary = list(solver_imag)
        observations.append({"outer": row["outer"], "inner": row["inner"],
                             "solnum": row["solnum"], "local_index": list(local_index), "names": list(names),
                             "real": list(real), "imaginary": imaginary, "units": list(units)})
    return {"owner": owner, "levels": levels, "level_names": list(level_names),
            "parameters": observations}


def _direct_selected_solution_count(
    solution_binding: Mapping[str, Any], properties: Mapping[str, Any],
    size: Sequence[int], size_multi: Sequence[int], count: int, stage: str,
    *, expected: Mapping[str, Any] | None,
) -> int:
    """Admit only a complete, unambiguous single-outer solution mapping."""
    def refuse(message: str) -> None:
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_DRIFT" if expected is not None else "NATIVE_RESULT_BINDING_UNVERIFIED",
            message, details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )

    labels = solution_binding.get("outer_indices")
    by_outer = solution_binding.get("inner_indices_by_outer")
    pairs = solution_binding.get("solnum_pairs")
    by_pair = solution_binding.get("solnum_by_pair")
    if (not isinstance(labels, (list, tuple)) or len(labels) != 1
            or type(labels[0]) is not int or labels[0] < 1
            or not isinstance(by_outer, Mapping)
            or not isinstance(pairs, (list, tuple))
            or not isinstance(by_pair, Mapping)
            or len(size_multi) != 2 or list(size_multi) != [1, count]
            or size[0] < 1 or size[1] != count or len(pairs) != count):
        refuse(f"solution count or mapping cannot be reconciled at {stage}")
    outer = labels[0]
    inner = by_outer.get(outer, by_outer.get(str(outer)))
    if (set(by_outer) not in ({outer}, {str(outer)})
            or not isinstance(inner, (list, tuple)) or len(inner) != count
            or any(type(v) is not int or v < 1 for v in inner)
            or len(set(inner)) != count):
        refuse(f"solution indices are incomplete or duplicated at {stage}")
    observed: dict[tuple[int, int], int] = {}
    for row in pairs:
        if not isinstance(row, Mapping):
            refuse(f"solution mapping contains a malformed pair at {stage}")
        row_outer, row_inner, solnum = row.get("outer"), row.get("inner"), row.get("solnum")
        if (type(row_outer) is not int or row_outer != outer or type(row_inner) is not int or row_inner not in inner
                or type(solnum) is not int or solnum < 1 or (row_outer, row_inner) in observed):
            refuse(f"solution mapping contains invalid or repeated indices at {stage}")
        observed[(row_outer, row_inner)] = solnum
    if (set(observed) != {(outer, value) for value in inner}
            or len(set(observed.values())) != count
            or dict(by_pair) != observed):
        refuse(f"solution mapping is incomplete or inconsistent at {stage}")
    available = set(observed.values())

    def prop(name: str) -> Any:
        record = properties.get(name)
        return record.get("value") if isinstance(record, Mapping) else None

    representation = prop("solrepresentation")
    level_modes = prop("looplevelinput")
    if representation == "solutioninfo":
        level_names = solution_binding.get("level_names")
        if (not isinstance(level_modes, (list, tuple))
                or not isinstance(level_names, (list, tuple))
                or len(level_modes) != len(level_names)
                or any(value != "all" for value in level_modes)):
            refuse(f"solution-info level selection is not verifiable at {stage}")
        # In solutioninfo representation, innerinput/solnum are inactive.
        return count
    if representation not in (None, "solnum"):
        refuse(f"solution representation is not verifiable at {stage}")
    if representation is None and any(prop(name) is not None for name in (
        "looplevelinput", "looplevel", "looplevelindices",
    )):
        refuse(f"active solution representation is not verifiable at {stage}")

    outer_mode = prop("outerinput")
    if outer_mode not in (None, "all", "first", "last", "manual"):
        refuse(f"outer solution selector is not verifiable at {stage}")
    if outer_mode is None and prop("outersolnumindices") is not None:
        refuse(f"outer index selector mode is not verifiable at {stage}")
    outer_value = prop("outersolnum")
    if outer_mode == "manual" or (outer_mode is None and outer_value is not None):
        selected_outer = [outer_value] if type(outer_value) is int else outer_value
        if not isinstance(selected_outer, (list, tuple)) or list(selected_outer) != [outer]:
            refuse(f"outer solution selection is not verifiable at {stage}")

    mode = prop("innerinput")
    if mode is None and prop("solnumindices") is not None:
        refuse(f"inner index selector mode is not verifiable at {stage}")
    if mode in ("first", "last"):
        return 1
    if mode not in (None, "all", "manual"):
        refuse(f"inner solution selector is not verifiable at {stage}")
    raw_selected = prop("solnum")
    if mode == "all" or (mode is None and raw_selected is None):
        return count
    selected = [raw_selected] if type(raw_selected) is int else raw_selected
    if (not isinstance(selected, (list, tuple)) or not selected
            or any(type(value) is not int or value not in available for value in selected)
            or len(set(selected)) != len(selected)):
        refuse(f"selected solution numbers are invalid at {stage}")
    if mode is None and set(selected) != available:
        refuse(f"selected solution mode is not verifiable at {stage}")
    return len(selected)


def _check_resolved_direct_source_drift(
    binding: Any, expected: Mapping[str, Any], stage: str,
) -> None:
    """Compare a complete resolved chain before consulting its new solver."""
    source = expected.get("source")
    previous = source.get("dataset_binding") if isinstance(source, Mapping) else None
    if (not isinstance(binding, Mapping) or binding.get("binding_complete") is not True
            or not isinstance(previous, Mapping)):
        return
    provenance = binding.get("provenance")
    chain_types = provenance.get("dataset_chain_types") if isinstance(provenance, Mapping) else None
    if (any(binding.get(name) != previous.get(name) for name in (
            "dataset", "dataset_type", "solution", "component", "geometry", "dataset_chain", "dataset_edges",
            "sources"))
            or chain_types != previous.get("dataset_chain_types")
            or binding.get("properties") != source.get("dataset_properties")):
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_DRIFT", f"numerical source binding changed at {stage}",
            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )


def _require_direct_entity_reference(original: Any, current: Any, stage: str, *, kind: str) -> None:
    """Require the same engine entity, including when its tag is reused."""
    from ._java_worker import RemoteJava

    if isinstance(original, RemoteJava) or isinstance(current, RemoteJava):
        if (not isinstance(original, RemoteJava) or not isinstance(current, RemoteJava)
                or original._worker is not current._worker):
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_UNVERIFIED", f"{kind} identity cannot be compared at {stage}",
                details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
            )
        try:
            same = _call(original._worker, "entity_identity", original, current)
        except Exception as exc:
            _raise_preserved_unknown_native_failure(exc)
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_UNVERIFIED", f"{kind} identity is unavailable at {stage}",
                details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
            ) from None
        if type(same) is not bool:
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_UNVERIFIED", f"{kind} identity readback is malformed at {stage}",
                details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
            )
    else:
        same = original is current
    if not same:
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_DRIFT",
            f"numerical {kind} object changed at {stage}",
            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )


def _require_direct_solution_reference(original: Any, current: Any, stage: str) -> None:
    _require_direct_entity_reference(original, current, stage, kind="solution")


def _result_dataset_collection_exposed(results: Any) -> Any | None:
    """Resolve the dataset collection, returning None only for a missing accessor."""
    from inspect import getattr_static
    from ._java_worker import RemoteJava

    try:
        getattr_static(results, "dataset")
        accessor_declared = True
    except AttributeError:
        accessor_declared = False

    try:
        dataset_collection = _call(results, "dataset")
    except Exception as exc:
        _raise_preserved_unknown_native_failure(exc)
        # A concrete adapter may genuinely omit dataset(). RemoteJava's
        # dynamic method routing is different: its documented allowlisted call
        # must remain strict, including API/Worker failures.
        if (not isinstance(results, RemoteJava)
                and not accessor_declared
                and isinstance(exc, ExecutionContractError)
                and exc.code == "API_UNSUPPORTED"):
            return None
        raise
    if dataset_collection is None:
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_UNVERIFIED",
            "Results.dataset() returned no collection",
            details={"publish_allowed": False}, stage="post_dispatch",
        )
    return dataset_collection


def _check_direct_numerical_reference(model: Any, node: Any, tag: str, stage: str) -> None:
    numerical = _call(_call(model, "result"), "numerical")
    if _call(node, "tag") != tag or tag not in tag_list(numerical):
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_DRIFT", f"numerical feature disappeared or changed tag at {stage}",
            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )
    _require_direct_entity_reference(node, _call(numerical, "get", tag), stage, kind="feature")


def _check_direct_dataset_references(model: Any, anchors: Any, stage: str) -> None:
    if not isinstance(anchors, Mapping) or not anchors:
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_UNVERIFIED", f"original dataset witnesses are unavailable at {stage}",
            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )
    datasets = _call(_call(model, "result"), "dataset")
    tags = tag_list(datasets)
    for tag, original in anchors.items():
        if type(tag) is not str or not tag or original is None:
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_UNVERIFIED", f"original dataset witness is malformed at {stage}",
                details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
            )
        if tag not in tags:
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_DRIFT", f"numerical source dataset disappeared at {stage}",
                details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
            )
        _require_direct_entity_reference(original, _call(datasets, "get", tag), stage, kind="dataset")


def _direct_binding_handle_context(
    model: Any,
    *,
    results_collection: Any | None = None,
    numerical_collection: Any | None = None,
    dataset_collection: Any | None = None,
) -> dict[str, Any]:
    """Acquire the result collections once for one numerical evaluation."""
    results = results_collection if results_collection is not None else _call(model, "result")
    return {
        "results": results,
        "numerical": (numerical_collection if numerical_collection is not None
                      else _call(results, "numerical")),
        "datasets": (dataset_collection if dataset_collection is not None
                     else _call(results, "dataset")),
        "solutions": _call(model, "sol"),
        "dataset_anchors": {},
        "solution_anchor": None,
        "component_anchor": None,
        "geometry_anchor": None,
        "study_collection": None,
    }


class _DirectDatasetResolverResultsView:
    """Reuse the operation's result.dataset collection in the shared resolver."""

    __slots__ = ("_results", "_datasets")

    def __init__(self, results: Any, datasets: Any) -> None:
        self._results = results
        self._datasets = datasets

    def dataset(self) -> Any:
        _retain_unknown_dispatch_owner(self._results, self._datasets)
        return _fence_native_receiver(self._datasets)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._results, name)


class _DirectDatasetResolverModelView:
    """Route resolver reads through already retained result and solver lists."""

    __slots__ = ("_model", "_context")

    def __init__(self, model: Any, context: Mapping[str, Any]) -> None:
        self._model = model
        self._context = context

    def result(self) -> _DirectDatasetResolverResultsView:
        results = self._context.get("results")
        datasets = self._context.get("datasets")
        if results is None or datasets is None:
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_UNVERIFIED",
                "retained result/dataset collections are unavailable to the resolver",
            )
        _retain_unknown_dispatch_owner(self._model, results)
        return _DirectDatasetResolverResultsView(results, datasets)

    def sol(self) -> Any:
        solutions = self._context.get("solutions")
        if solutions is None:
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_UNVERIFIED",
                "retained solution collection is unavailable to the resolver",
            )
        _retain_unknown_dispatch_owner(self._model, solutions)
        return _fence_native_receiver(solutions)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._model, name)


def _direct_numerical_feature_witness(
    node: Any, feature_tag: str, context: Mapping[str, Any], stage: str,
) -> None:
    """Re-resolve the tagged feature through the current Results accessor."""
    results = context.get("results")
    if results is None:
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_UNVERIFIED", f"Results handle is unavailable at {stage}",
            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )
    if _call(node, "tag") != feature_tag:
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_DRIFT", f"numerical feature disappeared or changed tag at {stage}",
            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )
    current = _direct_current_tagged_entity(
        results, "numerical", feature_tag, stage, kind="numerical feature",
    )
    _require_direct_entity_reference(
        node, current, stage, kind="feature",
    )


def _direct_numerical_feature_collection_witness(
    node: Any, feature_tag: str, results: Any, stage: str,
) -> None:
    """Re-read a concrete adapter's current numerical list when it lacks tag lookup."""
    if _call(node, "tag") != feature_tag:
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_DRIFT", f"numerical feature changed tag at {stage}",
            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )
    try:
        numerical_collection = _call(results, "numerical")
        current_tags = tag_list(numerical_collection)
    except Exception as exc:
        _raise_preserved_unknown_native_failure(exc)
        raise
    if feature_tag not in current_tags:
        raise ExecutionContractError(
            "NATIVE_RESULT_BINDING_DRIFT", f"numerical feature disappeared at {stage}",
            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )
    current = _direct_current_tagged_entity(
        numerical_collection, "get", feature_tag, stage, kind="numerical feature",
    )
    _require_direct_entity_reference(node, current, stage, kind="feature")


def _direct_current_tagged_entity(
    receiver: Any, accessor: str, tag: str, stage: str, *, kind: str,
) -> Any:
    """Resolve a bound tag through its current documented model accessor."""
    try:
        return _call(receiver, accessor, tag)
    except Exception as exc:
        _raise_preserved_unknown_native_failure(exc)
        code = _worker_failure_code(exc)
        message = str(exc).lower()
        if code in {"NODE_NOT_FOUND", "TAG_NOT_FOUND"} or "no such tag" in message:
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_DRIFT",
                f"{kind} disappeared at {stage}",
                details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
            ) from exc
        raise


def _direct_dataset_chain_witness(
    model: Any,
    dataset_binding: Mapping[str, Any],
    context: dict[str, Any],
    stage: str,
    *,
    previous_nodes: Any = None,
) -> dict[str, Any]:
    """Re-read each tagged source node and the selected solver through retained collections."""
    def refuse(code: str, message: str) -> None:
        raise ExecutionContractError(
            code, message, details={"stage": stage, "publish_allowed": False},
            stage="post_dispatch",
        )

    if dataset_binding.get("binding_complete") is not True:
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"numerical dataset chain is incomplete at {stage}")
    chain = dataset_binding.get("dataset_chain")
    dataset_tag = dataset_binding.get("dataset")
    if (not isinstance(chain, Sequence) or isinstance(chain, (str, bytes, Mapping))
            or not chain or any(type(tag) is not str or not tag for tag in chain)
            or len(set(chain)) != len(chain) or dataset_tag not in chain):
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"numerical dataset chain is unreadable at {stage}")

    datasets = context.get("datasets")
    results = context.get("results")
    if datasets is None or results is None:
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"dataset collection is unavailable at {stage}")

    prior_rows_by_tag: dict[str, Mapping[str, Any]] = {}
    if previous_nodes is not None:
        if (not isinstance(previous_nodes, Sequence) or isinstance(previous_nodes, (str, bytes, Mapping))
                or any(not isinstance(row, Mapping) or type(row.get("tag")) is not str for row in previous_nodes)):
            refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"original dataset-node witness is malformed at {stage}")
        prior_rows_by_tag = {row["tag"]: row for row in previous_nodes}
        if list(prior_rows_by_tag) != list(chain):
            refuse("NATIVE_RESULT_BINDING_DRIFT", f"numerical dataset chain changed at {stage}")

    anchors = context.get("dataset_anchors")
    if not isinstance(anchors, dict):
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"dataset-node anchors are unavailable at {stage}")
    rows: list[dict[str, Any]] = []
    row_by_tag: dict[str, dict[str, Any]] = {}
    for chain_tag in chain:
        current = _direct_current_tagged_entity(
            results, "dataset", chain_tag, stage, kind="dataset",
        )
        original = anchors.get(chain_tag)
        if original is None:
            if previous_nodes is not None:
                refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"dataset anchor {chain_tag!r} is unavailable at {stage}")
            anchors[chain_tag] = current
        else:
            _require_direct_entity_reference(original, current, stage, kind="dataset")
        row = {
            "tag": chain_tag,
            "type": _call(current, "getType"),
            "properties": _direct_binding_properties(current, stage),
        }
        prior = prior_rows_by_tag.get(chain_tag)
        if prior is not None and row != dict(prior):
            refuse("NATIVE_RESULT_BINDING_DRIFT", f"numerical source dataset properties changed at {stage}")
        rows.append(row)
        row_by_tag[chain_tag] = row

    def string_property(row: Mapping[str, Any], name: str) -> str | None:
        properties = row.get("properties")
        entry = properties.get(name) if isinstance(properties, Mapping) else None
        if entry is None:
            return None
        if not isinstance(entry, Mapping) or entry.get("type") != "String":
            refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"dataset {name!r} reference is unreadable at {stage}")
        value = entry.get("value")
        if type(value) is not str:
            refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"dataset {name!r} reference is malformed at {stage}")
        return value

    observed_edges: set[tuple[str, str, str]] = set()
    for row in rows:
        dtype, source_tag = row.get("type"), row.get("tag")
        if dtype in _DERIVED_DATASET_TYPES:
            target = string_property(row, "data")
            if target:
                observed_edges.add((source_tag, "data", target))
            elif dtype != "Join":
                refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"dataset data edge is unreadable at {stage}")
        if dtype == "Join":
            target = string_property(row, "data2")
            if target:
                observed_edges.add((source_tag, "data2", target))
            else:
                refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"Join data2 edge is unreadable at {stage}")
    raw_edges = dataset_binding.get("dataset_edges")
    if not isinstance(raw_edges, Sequence) or isinstance(raw_edges, (str, bytes, Mapping)):
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"numerical dataset edges are unreadable at {stage}")
    expected_edges = {
        (edge.get("from"), edge.get("property"), edge.get("to"))
        for edge in raw_edges if isinstance(edge, Mapping)
    }
    if (len(expected_edges) != len(raw_edges) or observed_edges != expected_edges
            or any(target not in chain for _source, _property, target in observed_edges)):
        refuse("NATIVE_RESULT_BINDING_DRIFT", f"numerical dataset edges changed at {stage}")

    root_row = row_by_tag.get(dataset_tag)
    binding_properties = dataset_binding.get("properties")
    root_properties = root_row.get("properties") if isinstance(root_row, Mapping) else None
    if not isinstance(binding_properties, Mapping) or not isinstance(root_properties, Mapping):
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"root dataset properties are unavailable at {stage}")
    for name, value in binding_properties.items():
        observed = root_properties.get(name)
        if not isinstance(observed, Mapping) or observed.get("value") != value:
            refuse("NATIVE_RESULT_BINDING_DRIFT", f"root dataset property {name!r} changed at {stage}")

    solution_tag = dataset_binding.get("solution")
    solutions = context.get("solutions")
    if type(solution_tag) is not str or not solution_tag or solutions is None:
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"selected solution is unavailable at {stage}")
    solution_node = _direct_current_tagged_entity(
        model, "sol", solution_tag, stage, kind="solution",
    )
    solution_anchor = context.get("solution_anchor")
    if solution_anchor is None:
        if previous_nodes is not None:
            refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"original solution anchor is unavailable at {stage}")
        context["solution_anchor"] = solution_node
        solution_anchor = solution_node
    else:
        _require_direct_solution_reference(solution_anchor, solution_node, stage)

    component_tag, geometry_tag = dataset_binding.get("component"), dataset_binding.get("geometry")
    if type(component_tag) is not str or not component_tag or type(geometry_tag) is not str or not geometry_tag:
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"dataset component/geometry binding is incomplete at {stage}")
    try:
        component_node = _call(model, "component", component_tag)
    except Exception as exc:
        _raise_preserved_unknown_native_failure(exc)
        refuse("NATIVE_RESULT_BINDING_DRIFT" if previous_nodes is not None
               else "NATIVE_RESULT_BINDING_UNVERIFIED",
               f"dataset component disappeared or became unreadable at {stage}")
    component_anchor = context.get("component_anchor")
    if component_anchor is None:
        if previous_nodes is not None:
            refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"original component anchor is unavailable at {stage}")
        context["component_anchor"] = component_node
    else:
        _require_direct_entity_reference(component_anchor, component_node, stage, kind="component")

    geometry_anchor = context.get("geometry_anchor")
    geometry_accessor = _python_method_is_declared(component_node, "geom")
    if geometry_accessor is None or (
        geometry_accessor and _python_method_accepts_positional(component_node, "geom", 1)
    ):
        if geometry_anchor is None:
            # Establish the original geometry from its owning collection once;
            # subsequent boundaries use the current tagged accessor directly.
            geometry_collection = _call(component_node, "geom")
            if geometry_tag not in tag_list(geometry_collection):
                refuse("NATIVE_RESULT_BINDING_DRIFT", f"dataset geometry disappeared at {stage}")
            geometry_node = _call(geometry_collection, "get", geometry_tag)
        else:
            geometry_node = _direct_current_tagged_entity(
                component_node, "geom", geometry_tag, stage, kind="geometry",
            )
    else:
        # Legacy concrete adapters may expose only geom() -> list. Keep their
        # path without probing geom(tag), but re-read the list at each boundary
        # so a same-tag collection replacement cannot leave a stale witness.
        geometry_collection = _call(component_node, "geom")
        if geometry_tag not in tag_list(geometry_collection):
            refuse("NATIVE_RESULT_BINDING_DRIFT", f"dataset geometry disappeared at {stage}")
        geometry_node = _call(geometry_collection, "get", geometry_tag)
    if geometry_anchor is None:
        if previous_nodes is not None:
            refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"original geometry anchor is unavailable at {stage}")
        context["geometry_anchor"] = geometry_node
    else:
        try:
            _require_direct_entity_reference(geometry_anchor, geometry_node, stage, kind="geometry")
        except ExecutionContractError as exc:
            if (exc.code == "NATIVE_RESULT_BINDING_DRIFT"
                    and geometry_accessor is None):
                # Record the current list only on an observed tagged-identity
                # change. The direct geom(tag) witness remains authoritative;
                # this is an economical diagnostic for collection replacement.
                try:
                    current_geometry_collection = _call(component_node, "geom")
                    tag_list(current_geometry_collection)
                except Exception as observation_exc:
                    _raise_preserved_unknown_native_failure(observation_exc)
                    raise
            raise

    return {
        "dataset_nodes": rows,
        "dataset_anchors": anchors,
        "solution_node": solution_node,
        "solution_anchor": solution_anchor,
    }


def _direct_study_collection(model: Any, context: dict[str, Any]) -> Any:
    """Reuse one model study collection while re-reading its tags at each boundary."""
    if context.get("study_collection") is None:
        context["study_collection"] = _call(model, "study")
    return context["study_collection"]



def _check_incomplete_direct_source_drift(model: Any, expected: Mapping[str, Any], stage: str) -> None:
    """Identify observed source changes even if the new chain cannot resolve."""
    source = expected.get("source")
    nodes = source.get("dataset_nodes") if isinstance(source, Mapping) else None
    if not isinstance(nodes, (list, tuple)):
        return
    datasets = _call(_call(model, "result"), "dataset")
    tags = tag_list(datasets)
    for previous in nodes:
        if not isinstance(previous, Mapping) or type(previous.get("tag")) is not str:
            return
        tag = previous["tag"]
        if tag not in tags:
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_DRIFT", f"numerical source dataset disappeared at {stage}",
                details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
            )
        node = _call(datasets, "get", tag)
        if (_call(node, "getType") != previous.get("type")
                or _direct_binding_properties(node, stage) != previous.get("properties")):
            raise ExecutionContractError(
                "NATIVE_RESULT_BINDING_DRIFT", f"numerical source dataset changed at {stage}",
                details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
            )
    selected = source.get("selected_solution") if isinstance(source, Mapping) else None
    solution_tag = selected.get("tag") if isinstance(selected, Mapping) else None
    if type(solution_tag) is str and solution_tag not in tag_list(_call(model, "sol")):
        raise ExecutionContractError(
            "SOLUTION_IDENTITY_DRIFT", f"numerical source solution disappeared at {stage}",
            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
        )


def _direct_numerical_binding_snapshot(
    model: Any, node: Any, feature_type: str, stage: str,
    expected: Mapping[str, Any] | None = None,
    *,
    feature_tag: str,
    results_collection: Any | None = None,
    numerical_collection: Any | None = None,
    dataset_collection: Any | None = None,
) -> dict[str, Any]:
    """Observe a persistent numerical node and its resolved source before publication."""
    from copy import deepcopy

    def refuse(code: str, message: str) -> None:
        raise ExecutionContractError(
            code, message, details={"stage": stage, "publish_allowed": False},
            stage="post_dispatch",
        )

    def string_array(value: Any, name: str) -> list[str]:
        if type(value) is str:
            return [value]
        if (isinstance(value, Sequence) and not isinstance(value, (str, bytes, Mapping))
                and all(type(item) is str for item in value)):
            return list(value)
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"{name} is not a readable string array at {stage}")
        raise AssertionError("unreachable")

    actual_type = _call(node, "getType")
    if actual_type != feature_type:
        refuse("NATIVE_RESULT_BINDING_DRIFT", f"numerical feature type changed at {stage}")
    expressions = string_array(_call(node, "getStringArray", "expr"), "expressions")
    units = string_array(_call(node, "getStringArray", "unit"), "units")

    # Snapshot the complete published inventory, including solution selectors
    # that vary across numerical feature types. The declared value type chooses
    # exactly one getter; a failed read is never hidden by another getter.
    properties = _direct_binding_properties(node, stage)
    dataset_tag = _direct_numerical_dataset_tag(properties, stage)
    if expected is not None and dataset_tag != expected.get("dataset"):
        refuse("NATIVE_RESULT_BINDING_DRIFT", f"numerical dataset changed at {stage}")

    dataset_collection_witness = dataset_collection
    if dataset_collection_witness is None and isinstance(expected, Mapping):
        handle_context = expected.get("_handle_context")
        if isinstance(handle_context, Mapping):
            dataset_collection_witness = handle_context.get("datasets")
    if dataset_collection_witness is None:
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"dataset collection witness is unavailable at {stage}")
    if dataset_tag is None:
        refuse(
            "NATIVE_RESULT_BINDING_UNVERIFIED",
            f"numerical data selection is empty while Results.dataset() is exposed at {stage}",
        )

    if not expressions or any(not item for item in expressions):
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"numerical expressions are empty at {stage}")
    if len(units) not in (0, len(expressions)):
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"numerical units do not align with expressions at {stage}")

    if expected is None:
        handle_context = _direct_binding_handle_context(
            model, results_collection=results_collection,
            numerical_collection=numerical_collection,
            dataset_collection=dataset_collection,
        )
        dataset_binding = _resolve_dataset_binding(
            _DirectDatasetResolverModelView(model, handle_context), dataset_tag,
        )
        _raise_dataset_binding_unknown(dataset_binding)
    else:
        handle_context = expected.get("_handle_context")
        dataset_binding = expected.get("_resolved_dataset_binding")
        if not isinstance(handle_context, dict) or not isinstance(dataset_binding, Mapping):
            refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"retained result binding handles are unavailable at {stage}")
    _direct_numerical_feature_witness(node, feature_tag, handle_context, stage)
    if expected is not None and any((
        dataset_tag != expected.get("dataset"),
        expressions != expected.get("expressions"),
        units != expected.get("units"),
        properties != expected.get("properties"),
    )):
        refuse("NATIVE_RESULT_BINDING_DRIFT", f"numerical node binding changed at {stage}")
    if (not isinstance(dataset_binding, Mapping)
            or dataset_binding.get("binding_complete") is not True
            or dataset_binding.get("dataset") != dataset_tag
            or type(dataset_binding.get("solution")) is not str
            or not dataset_binding.get("solution")):
        if expected is not None:
            _check_incomplete_direct_source_drift(model, expected, stage)
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"numerical dataset chain is incomplete at {stage}")

    solution_tag = dataset_binding["solution"]
    prior_nodes = None
    if expected is not None:
        previous_source = expected.get("source")
        prior_nodes = previous_source.get("dataset_nodes") if isinstance(previous_source, Mapping) else None
    source_witness = _direct_dataset_chain_witness(
        model, dataset_binding, handle_context, stage, previous_nodes=prior_nodes,
    )
    chain_nodes = source_witness["dataset_nodes"]
    dataset_anchors = source_witness["dataset_anchors"]
    solution = source_witness["solution_node"]
    solution_anchor = source_witness["solution_anchor"]
    solution, solution_info = _result_solution_context(
        model, solution_tag, solution_node=solution,
    )
    if solution is None:
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"dataset-bound solution is unavailable at {stage}")
    if solution_info is None:
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"SolutionInfo is unavailable at {stage}")
    solution_type = _call(solution, "getType")
    sequence_type = _call(solution, "getSequenceType")
    attached = _call(solution, "isAttached")
    study = _call(solution, "study")
    size = _call(solution, "getSize")
    size_multi = _call(solution, "getSizeMulti")
    count = _call(solution, "getNU", "Sol")

    solution_binding = _result_solution_binding(
        model, solution_tag, _skip_empty_outer_tuple_diagnostic=True,
        _solution_node=solution, _solution_info=solution_info,
    )
    _raise_solution_binding_unknown(solution_binding)
    previous_counts = expected.get("solution_counts") if isinstance(expected, Mapping) else None
    if isinstance(previous_counts, Mapping):
        changed_size = (
            isinstance(size, (list, tuple)) and len(size) == 2
            and all(type(value) is int and value >= 0 for value in size)
            and size[1] != previous_counts.get("size")
        )
        changed_multi = (
            isinstance(size_multi, (list, tuple)) and len(size_multi) == 2
            and all(type(value) is int and value >= 0 for value in size_multi)
            and list(size_multi) != previous_counts.get("size_multi")
        )
        changed_nu = (type(count) is int and count >= 0 and count != previous_counts.get("nu_sol"))
        if changed_size or changed_multi or changed_nu:
            refuse("SOLUTION_COUNT_DRIFT", f"numerical solution count changed at {stage}")
    if (type(solution_type) is not str or not solution_type
            or type(sequence_type) is not str or not sequence_type
            or type(attached) is not bool or (study is not None and type(study) is not str)
            or not isinstance(size, Sequence) or isinstance(size, (str, bytes, Mapping))
            or len(size) != 2 or any(type(v) is not int or v < 0 for v in size)
            or not isinstance(size_multi, Sequence) or isinstance(size_multi, (str, bytes, Mapping))
            or not size_multi or any(type(v) is not int or v < 0 for v in size_multi)
            or type(count) is not int or not 1 <= count <= 4096):
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"numerical solution identity is incomplete at {stage}")

    # A count alone cannot detect reordered solutions. Only a complete native
    # pair mapping or the existing independently verified singleton witness
    # can bind the components to the same selected solution identities.
    singleton_witness = None
    solution_metadata = None
    if (isinstance(solution_binding, Mapping)
            and solution_binding.get("pair_mapping_complete") is True
            and isinstance(solution_binding.get("solnum_pairs"), Sequence)
            and bool(solution_binding.get("solnum_pairs"))):
        selected_count = _direct_selected_solution_count(
            solution_binding, properties, size, size_multi, count, stage, expected=expected,
        )
        solution_metadata = _direct_solution_metadata(
            solution, solution_tag, solution_binding, stage, expected=expected,
            solution_info=solution_info,
        )
    else:
        study_collection = _direct_study_collection(model, handle_context)
        observation = _single_stored_solution_count_observation(
            model, dataset_binding, solution_tag,
            _solution_node=solution, _solution_info=solution_info,
            _study_collection=study_collection,
        )
        _raise_dataset_binding_unknown(observation)
        _raise_dataset_binding_unknown(observation.get("observation") if isinstance(observation, Mapping) else None)
        if (not _has_bounded_count_only_witness(observation)
                or observation.get("numeric_solution_count") != 1
                or count != 1 or size[1] != 1):
            refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"numerical solution mapping is incomplete at {stage}")
        def singleton_prop(name: str) -> Any:
            entry = properties.get(name)
            return entry.get("value") if isinstance(entry, Mapping) else None

        inner_mode, outer_mode = singleton_prop("innerinput"), singleton_prop("outerinput")
        representation = singleton_prop("solrepresentation")
        if (representation not in (None, "solnum")
                or (representation is None and any(singleton_prop(name) is not None for name in (
                    "looplevelinput", "looplevel", "looplevelindices")))
                or inner_mode not in (None, "all", "first", "last")
                or outer_mode not in (None, "all", "first", "last")
                or (inner_mode is None and singleton_prop("solnum") is not None)
                or (inner_mode is None and singleton_prop("solnumindices") is not None)
                or (outer_mode is None and singleton_prop("outersolnum") is not None)
                or (outer_mode is None and singleton_prop("outersolnumindices") is not None)):
            refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"singleton selection lacks a mapped identity at {stage}")
        singleton_witness = _count_only_identity_snapshot(dataset_binding, observation)
        selected_count = 1

    roi = ({"scope": "none"} if feature_type in {"EvalGlobal", "Global"}
           else _direct_binding_selection(node, stage, optional=True))
    if expected is not None and roi != expected.get("roi"):
        refuse("NATIVE_RESULT_BINDING_DRIFT", f"numerical selection changed at {stage}")
    if roi.get("scope") != "none" and roi.get("geometry") != dataset_binding.get("geometry"):
        refuse("NATIVE_RESULT_BINDING_UNVERIFIED", f"numerical selection geometry differs at {stage}")

    source_identity = _result_binding_identity_snapshot(dataset_binding, solution_binding, solution_tag)
    source_identity["dataset_properties"] = deepcopy(dataset_binding.get("properties"))
    source_identity["dataset_nodes"] = chain_nodes
    source_identity["singleton_witness"] = singleton_witness
    source_identity["solver_metadata"] = solution_metadata
    axis_counts: dict[str, Any] = {}
    if isinstance(solution_binding, Mapping):
        for name in ("outer_indices", "inner_indices", "solnum_pairs"):
            axis = solution_binding.get(name)
            if isinstance(axis, Sequence) and not isinstance(axis, (str, bytes, Mapping)):
                axis_counts[name] = len(axis)
        inner_by_outer = solution_binding.get("inner_indices_by_outer")
        if isinstance(inner_by_outer, Mapping):
            axis_counts["inner_indices_by_outer"] = {
                key: len(axis) for key, axis in inner_by_outer.items()
                if isinstance(axis, Sequence) and not isinstance(axis, (str, bytes, Mapping))
            }
    snapshot = {
        "type": actual_type, "dataset": dataset_tag, "expressions": expressions,
        "units": units, "properties": properties, "roi": roi,
        "source": source_identity,
        "solution_counts": {"size": size[1], "size_multi": list(size_multi),
                            "nu_sol": count, "axes": axis_counts, "selected": selected_count},
        "solver": {"solution": solution_tag, "type": solution_type, "sequence": sequence_type,
                   "attached": attached, "study": study, "degrees_of_freedom": size[0]},
        "_solution_anchor": solution_anchor,
        "_dataset_anchors": dataset_anchors,
        "_resolved_dataset_binding": dataset_binding,
        "_handle_context": handle_context,
    }
    if expected is not None:
        previous_solution_counts = expected.get("solution_counts")
        current_solution_counts = snapshot["solution_counts"]

        def axis_count_signature(value: Any) -> tuple[Any, ...] | None:
            if not isinstance(value, Mapping):
                return None
            inner_counts = value.get("inner_indices_by_outer", {})
            if not isinstance(inner_counts, Mapping):
                return None
            lengths = list(inner_counts.values())
            if any(type(item) is not int or item < 0 for item in lengths):
                return None
            return (
                value.get("outer_indices"), value.get("inner_indices"),
                value.get("solnum_pairs"), tuple(sorted(lengths)),
            )

        count_fields_changed = (
            not isinstance(previous_solution_counts, Mapping)
            or any(current_solution_counts.get(name) != previous_solution_counts.get(name)
                   for name in ("size", "size_multi", "nu_sol", "selected"))
            or axis_count_signature(current_solution_counts.get("axes"))
            != axis_count_signature(previous_solution_counts.get("axes"))
        )
        if count_fields_changed:
            refuse("SOLUTION_COUNT_DRIFT", f"numerical solution count changed at {stage}")
        if snapshot["solver"] != expected.get("solver"):
            refuse("NATIVE_RESULT_BINDING_DRIFT", f"numerical solution identity changed at {stage}")
        expected_source = expected.get("source")
        if (isinstance(expected_source, Mapping)
                and source_identity.get("selected_solution") != expected_source.get("selected_solution")):
            refuse("NATIVE_RESULT_BINDING_DRIFT", f"numerical solution axes changed at {stage}")
        if (isinstance(expected_source, Mapping)
                and source_identity.get("solver_metadata") != expected_source.get("solver_metadata")):
            refuse("NATIVE_RESULT_BINDING_DRIFT", f"numerical solution values changed at {stage}")
        if snapshot != expected:
            refuse("NATIVE_RESULT_BINDING_DRIFT", f"numerical source binding changed at {stage}")
    return snapshot


def result_numerical_manage(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Manage user-visible Numerical features with typed paths/readback."""
    action = require_string(arguments.get("action"), "action")
    if action not in {"list", "create", "get", "inspect", "update", "set", "run", "evaluate", "remove"}:
        raise ExecutionContractError("INVALID_REQUEST", f"unknown numerical_manage action: {action!r}")
    # Validate the entire request shape before resolving the model.  A bad
    # property/path must not consume an engine call or create a partial node.
    definition_raw = arguments.get("definition", {})
    definition = require_mapping(definition_raw, "definition") if action != "list" else {}
    prevalidated_properties: list[tuple[str, Any]] | None = None
    prevalidated_create: tuple[dict[str, Any], str, str] | None = None
    if action == "create":
        if arguments.get("path") is not None:
            create_path, create_tag = _result_feature_create_path(arguments["path"], "numerical")
        else:
            create_tag = require_string(definition["tag"], "definition.tag") if definition.get("tag") is not None else ""
            create_path = _result_path("numerical", create_tag) if create_tag else {}
        create_type = require_string(definition.get("type_id", "EvalGlobal"), "definition.type_id")
        if create_type not in SUPPORTED_NUMERICAL_TYPES:
            raise ExecutionContractError("API_UNSUPPORTED", f"numerical feature type {create_type!r} is not supported")
        prevalidated_properties = _normalise_feature_definition(definition, allowed=_NUMERICAL_PROPERTY_NAMES)
        prevalidated_create = (create_path, create_tag, create_type)
    elif action in {"update", "set"}:
        prevalidated_properties = _normalise_feature_definition(definition, allowed=_NUMERICAL_PROPERTY_NAMES)
    elif action in {"get", "inspect", "run", "evaluate", "remove"}:
        _validate_result_feature_path(arguments.get("path"), "numerical")
    model = bound_model(worker, model_tag)
    results = _call(model, "result")
    numerical_list = _call(results, "numerical")
    tags = tag_list(numerical_list)

    if action == "list":
        features: list[dict[str, Any]] = []
        read_errors: list[dict[str, Any]] = []
        for tag in tags:
            node = _call(numerical_list, "get", tag)
            features.append({"tag": tag, "type_id": _node_type(node, read_errors),
                             "expr": _string_or_none(node, "expr", read_errors, tag=tag),
                             "dataset": _string_or_none(node, "data", read_errors, tag=tag),
                             "path": _result_path("numerical", tag)})
        return {"action": "list", "features": features, "count": len(features), "tags": tags,
                "read_errors": read_errors,
                "readback": {"readable": not read_errors, "source": "engine.tags/get"}}

    if action == "create":
        if prevalidated_create is not None:
            canonical, tag, type_id = prevalidated_create
        else:  # defensive, the prevalidation branch above always sets this
            tag = _unique_tag(tags)
            canonical, type_id = _result_path("numerical", tag), "EvalGlobal"
        if not tag:
            tag = _unique_tag(tags)
            canonical = _result_path("numerical", tag)
        properties = prevalidated_properties or []
        if tag in tags:
            raise ExecutionContractError("TAG_CONFLICT", f"numerical feature {tag!r} already exists")
        applied: list[Any] = []
        failed: list[Any] = []
        not_executed: list[Any] = []
        try:
            node = _call(numerical_list, "create", tag, type_id)
        except Exception as exc:
            failed.append({"step": "create", "error": {"code": getattr(exc, "code", "ENGINE_CALL_FAILED"), "message": str(exc)}})
            not_executed.extend({"step": "property", "property": name} for name, _ in properties)
            return {"action": action, "tag": tag, "type_id": type_id, "created": False,
                    **_probe_completion(applied=applied, failed=failed, not_executed=not_executed, readback={"readable": False, "match": False}, execution_state_unknown=True)}
        applied.append({"step": "create", "requested": {"tag": tag, "type_id": type_id}})
        if tag not in tag_list(numerical_list):
            failed.append({"step": "create", "error": {"code": "EXECUTION_STATE_UNKNOWN", "message": "post-create numerical tag readback did not confirm the node"}})
            return {"action": action, "tag": tag, "type_id": type_id, "created": True,
                    **_probe_completion(applied=applied, failed=failed, not_executed=[{"step": "property", "property": name} for name, _ in properties], readback={"readable": False, "match": False}, execution_state_unknown=True)}
        prop_applied, prop_failed, prop_not_executed, prop_unknown = _probe_write_properties(node, properties)
        applied.extend(prop_applied)
        failed.extend(prop_failed)
        not_executed.extend(prop_not_executed)
        readback = _result_readback(node, properties)
        return {"action": action, "tag": tag, "type_id": type_id, "created": True, "path": canonical,
                **_probe_completion(applied=applied, failed=failed, not_executed=not_executed, readback=readback, execution_state_unknown=prop_unknown)}

    if action in {"run", "evaluate"}:
        canonical, tag = _validate_result_feature_path(arguments.get("path"), "numerical")
        if tag not in tags:
            raise node_not_found(f"numerical feature {tag!r} does not exist; existing: {tags}")
        owner = numerical_list
        node = _call(owner, "get", tag)
    else:
        canonical, tag, owner, node = _result_feature_target(
            worker, model_tag, arguments.get("path"), "numerical",
        )
    if action in {"get", "inspect"}:
        props: dict[str, Any] = {}
        names_probe = call_probe(node, "properties")
        if names_probe["ok"] and isinstance(names_probe["value"], (list, tuple)):
            for name in list(names_probe["value"])[:100]:
                value = _prop_value(node, str(name))
                if value is not None:
                    props[str(name)] = value
        return {"action": action, "tag": tag, "path": canonical, "type_id": _node_type(node, []), "properties": props,
                "readback": {"readable": True, "properties": props}}
    if action in {"update", "set"}:
        properties = prevalidated_properties or []
        applied, failed, not_executed, execution_unknown = _probe_write_properties(node, properties)
        return {"action": action, "tag": tag, "path": canonical, "updated": True,
                **_probe_completion(applied=applied, failed=failed, not_executed=not_executed,
                                    readback=_result_readback(node, properties), execution_state_unknown=execution_unknown)}
    if action in {"run", "evaluate"}:
        feature_type: str | None = None
        try:
            feature_type = _call(node, "getType")
            if type(feature_type) is not str or not feature_type:
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN",
                    "existing numerical feature type could not be verified before run",
                )
            if feature_type not in SUPPORTED_NUMERICAL_TYPES:
                return {
                    "action": action,
                    "tag": tag,
                    "path": canonical,
                    "status": {
                        "ok": False,
                        "execution_state_unknown": False,
                        "engine_error": {
                            "code": "API_UNSUPPORTED",
                            "message": f"existing numerical feature type {feature_type!r} is not supported for evaluation",
                        },
                    },
                }
            if feature_type == "EvalPoint":
                def _evalpoint_solution_snapshot(
                    dataset_binding: Mapping[str, Any],
                    roi_identity: Mapping[str, Any],
                    stage: str,
                    expected_binding: Mapping[str, Any] | None = None,
                    *,
                    solution_node: Any,
                    handle_context: dict[str, Any],
                ) -> tuple[int, dict[str, Any]]:
                    solution_tag = dataset_binding.get("solution")
                    if type(solution_tag) is not str or not solution_tag:
                        raise ExecutionContractError(
                            "NATIVE_RESULT_BINDING_UNVERIFIED",
                            f"EvalPoint dataset has no verified solution identity at {stage}",
                        )
                    try:
                        solution_info = _call(solution_node, "getSolutioninfo")
                        solution_type = _call(solution_node, "getType")
                        sequence_type = _call(solution_node, "getSequenceType")
                        attached = _call(solution_node, "isAttached")
                        study = _call(solution_node, "study")
                        size = _call(solution_node, "getSize")
                        size_multi = _call(solution_node, "getSizeMulti")
                        numeric_count = _call(solution_node, "getNU", "Sol")
                    except Exception as exc:
                        _raise_preserved_unknown_native_failure(exc)
                        raise ExecutionContractError(
                            "NATIVE_RESULT_BINDING_UNVERIFIED",
                            f"EvalPoint SolverSequence count/identity could not be read at {stage}",
                        ) from exc

                    # Reuse this one SolutionInfo handle for mapping and fallback count evidence.
                    solution_binding = _result_solution_binding(
                        model, solution_tag, _skip_empty_outer_tuple_diagnostic=True,
                        _solution_node=solution_node, _solution_info=solution_info,
                    )
                    _raise_solution_binding_unknown(solution_binding)
                    previous_identity = expected_binding.get("solution_identity") if expected_binding else None
                    previous_solver = (previous_identity.get("solver_sequence")
                                       if isinstance(previous_identity, Mapping) else None)
                    if isinstance(previous_solver, Mapping):
                        previous_size = previous_solver.get("get_size")
                        changed_size = (
                            isinstance(size, (list, tuple)) and len(size) == 2
                            and all(type(value) is int and value >= 0 for value in size)
                            and isinstance(previous_size, (list, tuple)) and len(previous_size) == 2
                            and size[1] != previous_size[1]
                        )
                        changed_multi = (
                            isinstance(size_multi, (list, tuple)) and len(size_multi) == 2
                            and all(type(value) is int and value >= 0 for value in size_multi)
                            and list(size_multi) != previous_solver.get("get_size_multi")
                        )
                        changed_nu = (type(numeric_count) is int and numeric_count >= 0
                                      and numeric_count != previous_solver.get("get_nu_sol"))
                        if changed_size or changed_multi or changed_nu:
                            raise ExecutionContractError(
                                "SOLUTION_COUNT_DRIFT", f"EvalPoint solution count changed at {stage}",
                                details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
                            )
                    if (type(solution_type) is not str or not solution_type
                            or type(sequence_type) is not str or not sequence_type
                            or type(attached) is not bool
                            or (study is not None and type(study) is not str)
                            or not isinstance(size, Sequence)
                            or isinstance(size, (str, bytes))
                            or len(size) != 2
                            or any(type(value) is not int or value < 0 for value in size)
                            or size[0] <= 0 or not 1 <= size[1] <= 4096
                            or not isinstance(size_multi, Sequence)
                            or isinstance(size_multi, (str, bytes))
                            or len(size_multi) != 2
                            or any(type(value) is not int or value < 0 for value in size_multi)
                            or type(numeric_count) is not int
                            or not 1 <= numeric_count <= 4096):
                        raise ExecutionContractError(
                            "NATIVE_RESULT_BINDING_UNVERIFIED",
                            f"EvalPoint SolverSequence count/identity is malformed at {stage}",
                        )
                    solver_identity = {
                        "solution": solution_tag,
                        "solution_type": solution_type,
                        "sequence_type": sequence_type,
                        "attached": attached,
                        "study": study,
                        "get_size": list(size),
                        "get_size_multi": list(size_multi),
                        "get_nu_sol": numeric_count,
                    }

                    def _verify_solution_count(solution_count: int) -> None:
                        if (size[1] != solution_count
                                or list(size_multi) != [1, solution_count]
                                or numeric_count != solution_count):
                            raise ExecutionContractError(
                                "NATIVE_RESULT_BINDING_UNVERIFIED",
                                f"EvalPoint numeric count differs across SolverSequence witnesses at {stage}",
                                details={"stage": stage, "publish_allowed": False},
                            )

                    outer_indices = (
                        solution_binding.get("outer_indices")
                        if isinstance(solution_binding, Mapping) else None
                    )
                    inner_by_outer = (
                        solution_binding.get("inner_indices_by_outer")
                        if isinstance(solution_binding, Mapping) else None
                    )
                    if (not isinstance(solution_binding, Mapping)
                            or solution_binding.get("pair_mapping_complete") is not True
                            or not isinstance(outer_indices, Sequence)
                            or isinstance(outer_indices, (str, bytes))
                            or len(outer_indices) != 1
                            or type(outer_indices[0]) is not int
                            or outer_indices[0] < 1
                            or not isinstance(inner_by_outer, Mapping)):
                        solution_binding = None

                    if isinstance(solution_binding, Mapping):
                        outer_index = outer_indices[0]
                        inner_indices = inner_by_outer.get(outer_index)
                        if inner_indices is None:
                            inner_indices = inner_by_outer.get(str(outer_index))
                        if (not isinstance(inner_indices, Sequence)
                                or isinstance(inner_indices, (str, bytes))
                                or not inner_indices
                                or any(type(index) is not int or index < 1 for index in inner_indices)
                                or len(set(inner_indices)) != len(inner_indices)):
                            raise ExecutionContractError(
                                "NATIVE_RESULT_BINDING_UNVERIFIED",
                                f"EvalPoint inner solution count is unavailable at {stage}",
                            )
                        solution_count = len(inner_indices)
                        if solution_count > 4096:
                            raise ExecutionContractError(
                                "NATIVE_RESULT_BINDING_UNVERIFIED",
                                f"EvalPoint solution count exceeds the bounded direct-read limit at {stage}",
                            )
                        _verify_solution_count(solution_count)
                        pairs = solution_binding.get("solnum_pairs")
                        if (not isinstance(pairs, Sequence)
                                or isinstance(pairs, (str, bytes))
                                or len(pairs) != solution_count):
                            raise ExecutionContractError(
                                "NATIVE_RESULT_BINDING_UNVERIFIED",
                                f"EvalPoint solution pair count differs from its inner axis at {stage}",
                            )
                        count_identity = _count_only_identity_snapshot(
                            dataset_binding, None, requested_roi_selection=roi_identity,
                        )
                        axes_identity = {
                            name: solution_binding.get(name)
                            for name in (
                                "outer_indices", "inner_indices", "inner_indices_by_outer",
                                "solnum_pairs", "solnum_by_pair", "parameter_names_by_pair",
                                "parameter_values_by_pair", "parameter_units_by_pair",
                                "level_names", "pair_mapping_complete", "read_errors",
                            )
                        }
                        return solution_count, {
                            "source": "verified_single_outer_SolutionInfo_mapping",
                            "count_identity": count_identity,
                            "solver_sequence": solver_identity,
                            "solution_axes": axes_identity,
                        }, solution_node

                    count_observation = _single_stored_solution_count_observation(
                        model, dataset_binding, solution_tag,
                        _solution_node=solution_node, _solution_info=solution_info,
                        _study_collection=_direct_study_collection(model, handle_context),
                    )
                    _raise_dataset_binding_unknown(count_observation)
                    solver_observation = count_observation.get("observation")
                    if isinstance(solver_observation, Mapping):
                        _raise_dataset_binding_unknown(solver_observation)
                    if not _has_bounded_count_only_witness(count_observation):
                        raise ExecutionContractError(
                            "NATIVE_RESULT_BINDING_UNVERIFIED",
                            f"EvalPoint has neither a complete single-outer SolutionInfo mapping nor a bounded numeric-count witness at {stage}",
                        )
                    solution_count = int(count_observation["numeric_solution_count"])
                    _verify_solution_count(solution_count)
                    return solution_count, {
                        "source": "verified_bounded_numeric_count",
                        "count_identity": _count_only_identity_snapshot(
                            dataset_binding, count_observation,
                            requested_roi_selection=roi_identity,
                        ),
                        "solver_sequence": solver_identity,
                    }, solution_node

                def _evalpoint_binding_snapshot(
                    stage: str,
                    expected_binding: Mapping[str, Any] | None = None,
                ) -> dict[str, Any]:
                    actual_type = _call(node, "getType")
                    if actual_type != "EvalPoint":
                        raise ExecutionContractError(
                            "NATIVE_RESULT_BINDING_DRIFT",
                            f"EvalPoint type changed or became unreadable at {stage}",
                        )
                    feature_properties = _direct_binding_properties(node, stage)
                    dataset_tag = _direct_numerical_dataset_tag(feature_properties, stage)
                    if dataset_tag is None:
                        if expected_binding is not None and expected_binding.get("dataset") is not None:
                            raise ExecutionContractError(
                                "NATIVE_RESULT_BINDING_DRIFT",
                                f"EvalPoint dataset changed at {stage}",
                                details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
                            )
                        raise ExecutionContractError(
                            "NATIVE_RESULT_BINDING_UNVERIFIED",
                            f"EvalPoint dataset readback is unavailable at {stage}",
                        )

                    def _string_array(value: Any, name: str) -> list[str]:
                        if type(value) is str:
                            return [value]
                        if (isinstance(value, Sequence)
                                and not isinstance(value, (str, bytes, Mapping))
                                and all(type(item) is str for item in value)):
                            return list(value)
                        raise ExecutionContractError(
                            "NATIVE_RESULT_BINDING_UNVERIFIED",
                            f"EvalPoint {name} readback is not a string array at {stage}",
                        )

                    expressions = _string_array(
                        _call(node, "getStringArray", "expr"), "expression",
                    )
                    units = _string_array(
                        _call(node, "getStringArray", "unit"), "unit",
                    )

                    if expected_binding is None:
                        handle_context = _direct_binding_handle_context(
                            model, results_collection=results,
                            numerical_collection=numerical_list,
                        )
                        dataset_binding = _resolve_dataset_binding(
                            _DirectDatasetResolverModelView(model, handle_context), dataset_tag,
                        )
                        _raise_dataset_binding_unknown(dataset_binding)
                    else:
                        handle_context = expected_binding.get("_handle_context")
                        dataset_binding = expected_binding.get("_resolved_dataset_binding")
                        if not isinstance(handle_context, dict) or not isinstance(dataset_binding, Mapping):
                            raise ExecutionContractError(
                                "NATIVE_RESULT_BINDING_UNVERIFIED",
                                f"EvalPoint retained binding handles are unavailable at {stage}",
                                details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
                            )
                    _direct_numerical_feature_witness(node, tag, handle_context, stage)
                    prior_dataset = (expected_binding.get("dataset_binding")
                                     if isinstance(expected_binding, Mapping) else None)
                    prior_nodes = prior_dataset.get("dataset_nodes") if isinstance(prior_dataset, Mapping) else None
                    source_witness = _direct_dataset_chain_witness(
                        model, dataset_binding, handle_context, stage, previous_nodes=prior_nodes,
                    )
                    dataset_nodes = source_witness["dataset_nodes"]
                    dataset_anchors = source_witness["dataset_anchors"]
                    if expected_binding is not None and (
                            expressions != expected_binding.get("expressions")
                            or units != expected_binding.get("units")):
                        raise ExecutionContractError(
                            "NATIVE_RESULT_BINDING_DRIFT",
                            f"EvalPoint expression or unit changed at {stage}",
                            details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
                        )
                    if not expressions or any(not expression for expression in expressions):
                        raise ExecutionContractError(
                            "NATIVE_RESULT_BINDING_UNVERIFIED",
                            f"EvalPoint expression readback is empty at {stage}",
                        )
                    if len(units) != len(expressions):
                        raise ExecutionContractError(
                            "NATIVE_RESULT_BINDING_UNVERIFIED",
                            f"EvalPoint units cannot be aligned to its expressions at {stage}",
                        )

                    if (not isinstance(dataset_binding, Mapping)
                            or dataset_binding.get("binding_complete") is not True
                            or dataset_binding.get("dataset") != dataset_tag
                            or not isinstance(dataset_binding.get("dataset_type"), str)
                            or not dataset_binding.get("dataset_type")):
                        if expected_binding is not None:
                            if dataset_tag != expected_binding.get("dataset"):
                                raise ExecutionContractError(
                                    "NATIVE_RESULT_BINDING_DRIFT",
                                    f"EvalPoint dataset changed at {stage}",
                                    details={"stage": stage, "publish_allowed": False}, stage="post_dispatch",
                                )
                        raise ExecutionContractError(
                            "NATIVE_RESULT_BINDING_UNVERIFIED",
                            f"EvalPoint dataset binding is incomplete at {stage}",
                        )
                    try:
                        selection_node = _call(node, "selection")
                        roi_geometry = _call(selection_node, "geom")
                        roi_dimension = _call(selection_node, "dim")
                        roi_named = _call(selection_node, "named")
                        roi_entities = require_entity_id_array(
                            _call(selection_node, "entities"),
                            "EvalPoint.selection().entities()",
                            allow_empty=False,
                        )
                        roi_inheriting = _call(selection_node, "isInheriting")
                    except Exception as exc:
                        _raise_preserved_unknown_native_failure(exc)
                        raise ExecutionContractError(
                            "NATIVE_RESULT_BINDING_UNVERIFIED",
                            f"EvalPoint ROI could not be read at {stage}",
                        ) from exc
                    if (type(dataset_binding.get("component")) is not str
                            or not dataset_binding.get("component")
                            or type(dataset_binding.get("geometry")) is not str
                            or not dataset_binding.get("geometry")
                            or type(roi_dimension) is not int
                            or roi_dimension != 0
                            or (roi_named is not None and type(roi_named) is not str)
                            or type(roi_inheriting) is not bool):
                        raise ExecutionContractError(
                            "NATIVE_RESULT_BINDING_UNVERIFIED",
                            f"EvalPoint ROI identity is incomplete or differs from its dataset at {stage}",
                            details={"stage": stage, "publish_allowed": False},
                        )
                    if roi_geometry != dataset_binding.get("geometry"):
                        expected_roi = (
                            expected_binding.get("roi_identity")
                            if isinstance(expected_binding, Mapping) else None
                        )
                        if (isinstance(expected_roi, Mapping)
                                and type(roi_geometry) is str
                                and roi_geometry != expected_roi.get("geometry")):
                            raise ExecutionContractError(
                                "NATIVE_RESULT_BINDING_DRIFT",
                                f"EvalPoint ROI geometry changed at {stage}",
                                details={"stage": stage, "publish_allowed": False},
                            )
                        raise ExecutionContractError(
                            "NATIVE_RESULT_BINDING_UNVERIFIED",
                            f"EvalPoint ROI identity differs from its dataset at {stage}",
                            details={"stage": stage, "publish_allowed": False},
                        )
                    roi_identity = {
                        "component": dataset_binding["component"],
                        "geometry": roi_geometry,
                        "entity_dimension": roi_dimension,
                        "named": roi_named,
                        "entities": sorted(roi_entities),
                        "is_inheriting": roi_inheriting,
                    }
                    solution_count, solution_identity, solution_anchor = _evalpoint_solution_snapshot(
                        dataset_binding, roi_identity, stage, expected_binding,
                        solution_node=source_witness["solution_node"],
                        handle_context=handle_context,
                    )
                    dataset_identity = {
                        key: dataset_binding.get(key)
                        for key in (
                            "dataset", "dataset_type", "solution", "component", "geometry",
                            "dataset_chain", "dataset_edges", "properties",
                        )
                    }
                    dataset_identity["dataset_nodes"] = dataset_nodes
                    return {
                        "type": actual_type,
                        "dataset": dataset_tag,
                        "dataset_binding": dataset_identity,
                        "expressions": expressions,
                        "units": units,
                        "roi_identity": roi_identity,
                        "solution_count": solution_count,
                        "solution_identity": solution_identity,
                        "_solution_anchor": source_witness["solution_anchor"],
                        "_dataset_anchors": dataset_anchors,
                        "_resolved_dataset_binding": dataset_binding,
                        "_handle_context": handle_context,
                    }

                def _require_evalpoint_binding_match(
                    current: Mapping[str, Any],
                    expected: Mapping[str, Any],
                    stage: str,
                ) -> None:
                    if current.get("solution_count") != expected.get("solution_count"):
                        raise ExecutionContractError(
                            "SOLUTION_COUNT_DRIFT",
                            f"EvalPoint solution count changed at {stage}",
                            details={"stage": stage, "publish_allowed": False},
                        )
                    expected_solution_identity = expected.get("solution_identity")
                    if (isinstance(expected_solution_identity, Mapping)
                            and expected_solution_identity.get("source") == "verified_bounded_numeric_count"
                            and all(current.get(key) == expected.get(key) for key in (
                                "type", "dataset", "expressions", "units", "roi_identity",
                            ))
                            and current.get("solution_identity") != expected_solution_identity):
                        raise ExecutionContractError(
                            "SOLUTION_COUNT_DRIFT",
                            f"EvalPoint count-only dataset or solution identity changed at {stage}",
                            details={"stage": stage, "publish_allowed": False},
                            stage="post_dispatch",
                        )
                    current_public = {key: value for key, value in current.items() if not key.startswith("_")}
                    expected_public = {key: value for key, value in expected.items() if not key.startswith("_")}
                    if current_public != expected_public:
                        raise ExecutionContractError(
                            "NATIVE_RESULT_BINDING_DRIFT",
                            f"EvalPoint dataset, ROI, expression, unit, or solution identity changed at {stage}",
                            details={"stage": stage, "publish_allowed": False},
                        )

                binding_before_run = _evalpoint_binding_snapshot("before run")
                if len(binding_before_run["expressions"]) != 1:
                    raise ExecutionContractError(
                        "POINT_IDENTITY_UNVERIFIED",
                        "multi-expression EvalPoint output is withheld because no reliable ordered point identity is available",
                        details={"point_identity_witness": "UNAVAILABLE", "publish_allowed": False},
                    )

                _call(node, "run")
                binding_after_run = _evalpoint_binding_snapshot(
                    "after run", expected_binding=binding_before_run,
                )
                _require_evalpoint_binding_match(
                    binding_after_run, binding_before_run, "after run",
                )

                # The post-run snapshot is also the pre-read baseline. The
                # next native operation is isComplex(), followed by the
                # retained pre_getdata_check immediately before each payload
                # getter, so another full snapshot here would duplicate the
                # same boundary without adding an observation.
                read_stages = iter(("before real getter", "before imaginary getter"))

                def _verify_evalpoint_before_component_read() -> None:
                    stage = next(read_stages, "before additional component getter")
                    current = _evalpoint_binding_snapshot(
                        stage, expected_binding=binding_before_run,
                    )
                    _require_evalpoint_binding_match(
                        current, binding_before_run, stage,
                    )

                raw_real, raw_imag, is_complex, raw_layout = _feature_components(
                    node,
                    feature_kind="EvalPoint",
                    num_expressions=1,
                    pre_getdata_check=_verify_evalpoint_before_component_read,
                    # A selected-entity count says nothing about EvalPoint's
                    # ordered numeric sample axis. No current witness binds
                    # the separate real/imaginary reads to point identities.
                )
                binding_after_read = _evalpoint_binding_snapshot(
                    "after numeric read", expected_binding=binding_before_run,
                )
                _require_evalpoint_binding_match(
                    binding_after_read, binding_before_run, "after numeric read",
                )
                real_shape = _validate_direct_numerical_components(
                    raw_real,
                    layout=raw_layout,
                    num_expressions=1,
                    label="EvalPoint real component",
                )
                if real_shape[1] != binding_before_run["solution_count"]:
                    raise ExecutionContractError(
                        "FIELD_ARRAY_SHAPE_MISMATCH",
                        "EvalPoint numeric solution columns differ from the verified selection",
                    )
                if is_complex:
                    if raw_imag is None:
                        raise ExecutionContractError("COMPLEX_DATA_ERROR", "complex EvalPoint has no imaginary component")
                    imag_shape = _validate_direct_numerical_components(
                        raw_imag,
                        layout=raw_layout,
                        num_expressions=1,
                        label="EvalPoint imaginary component",
                    )
                    if imag_shape != real_shape:
                        raise ExecutionContractError("COMPLEX_DATA_ERROR", "EvalPoint real and imaginary shapes differ")
                elif raw_imag is not None:
                    raise ExecutionContractError("COMPLEX_DATA_ERROR", "real EvalPoint unexpectedly returned imaginary data")
                if is_complex:
                    data = raw_real
                    imaginary_data = raw_imag
                else:
                    # Keep the legacy point-row/solution-column matrix while
                    # retaining numeric cells for a real-only result.
                    data = [
                        [
                            raw_real[0][solution_index][point_index]
                            for solution_index in range(real_shape[1])
                        ]
                        for point_index in range(real_shape[2])
                    ]
                    imaginary_data = None
            elif (dataset_collection := _result_dataset_collection_exposed(results)) is not None:
                binding_before_run = _direct_numerical_binding_snapshot(
                    model, node, feature_type, "before run", feature_tag=tag,
                    results_collection=results, numerical_collection=numerical_list,
                    dataset_collection=dataset_collection,
                )
                _call(node, "run")
                _direct_numerical_binding_snapshot(
                    model, node, feature_type, "after run", binding_before_run, feature_tag=tag,
                )

                def _verify_direct_component_binding() -> None:
                    _direct_numerical_binding_snapshot(
                        model, node, feature_type, "before component read", binding_before_run, feature_tag=tag,
                    )

                expressions = binding_before_run["expressions"]

                def _verify_direct_real_payload(payload: Any, layout: str) -> tuple[int, ...]:
                    shape = _validate_direct_numerical_components(
                        payload, layout=layout, num_expressions=len(expressions),
                        label=f"{feature_type} real component",
                    )
                    selected_solution_count = binding_before_run["solution_counts"].get("selected")
                    if (type(selected_solution_count) is int
                            and shape[1] != selected_solution_count):
                        raise ExecutionContractError(
                            "FIELD_ARRAY_SHAPE_MISMATCH",
                            f"{feature_type} solution axis differs from the verified selection",
                        )
                    return shape

                raw_real, raw_imag, is_complex, raw_layout = _feature_components(
                    node,
                    feature_kind=feature_type,
                    num_expressions=len(expressions),
                    pre_getdata_check=_verify_direct_component_binding,
                    real_payload_guard=_verify_direct_real_payload,
                )
                _direct_numerical_binding_snapshot(
                    model, node, feature_type, "after component read", binding_before_run, feature_tag=tag,
                )
                real_shape = _verify_direct_real_payload(raw_real, raw_layout)
                if is_complex:
                    if raw_imag is None:
                        raise ExecutionContractError(
                            "COMPLEX_DATA_ERROR",
                            f"{feature_type} is complex but has no imaginary component",
                        )
                    imag_shape = _validate_direct_numerical_components(
                        raw_imag,
                        layout=raw_layout,
                        num_expressions=len(expressions),
                        label=f"{feature_type} imaginary component",
                    )
                    if imag_shape != real_shape:
                        raise ExecutionContractError(
                            "COMPLEX_DATA_ERROR",
                            f"{feature_type} real and imaginary shapes differ",
                        )
                elif raw_imag is not None:
                    raise ExecutionContractError(
                        "COMPLEX_DATA_ERROR",
                        f"{feature_type} returned imaginary values with a real complex-status flag",
                    )
                data = raw_real
                imaginary_data = raw_imag if is_complex else None
            else:
                # Keep the established fake-model path when its result
                # collection does not expose dataset entities. Such adapters
                # cannot provide stable chain/solver witnesses; still bind
                # every read to the node-local type, data, expr and unit
                # observations that the adapter does expose.
                node_binding_before_run = _direct_numerical_node_snapshot(
                    node, feature_type, "before run", model=model,
                    results=results, feature_tag=tag,
                )
                _call(node, "run")
                _direct_numerical_node_snapshot(
                    node, feature_type, "after run", node_binding_before_run,
                    model=model, results=results, feature_tag=tag,
                )

                def _verify_direct_node_binding_before_getdata() -> None:
                    _direct_numerical_node_snapshot(
                        node, feature_type, "before component read", node_binding_before_run,
                        model=model, results=results, feature_tag=tag,
                    )

                expressions = node_binding_before_run["expressions"]
                raw_real, raw_imag, is_complex, raw_layout = _feature_components(
                    node,
                    feature_kind=feature_type,
                    num_expressions=len(expressions),
                    pre_getdata_check=_verify_direct_node_binding_before_getdata,
                )
                _direct_numerical_node_snapshot(
                    node, feature_type, "after component read", node_binding_before_run,
                    model=model, results=results, feature_tag=tag,
                )
                real_shape = _validate_direct_numerical_components(
                    raw_real,
                    layout=raw_layout,
                    num_expressions=len(expressions),
                    label=f"{feature_type} real component",
                )
                if is_complex:
                    if raw_imag is None:
                        raise ExecutionContractError(
                            "COMPLEX_DATA_ERROR",
                            f"{feature_type} is complex but has no imaginary component",
                        )
                    imag_shape = _validate_direct_numerical_components(
                        raw_imag,
                        layout=raw_layout,
                        num_expressions=len(expressions),
                        label=f"{feature_type} imaginary component",
                    )
                    if imag_shape != real_shape:
                        raise ExecutionContractError(
                            "COMPLEX_DATA_ERROR",
                            f"{feature_type} real and imaginary shapes differ",
                        )
                elif raw_imag is not None:
                    raise ExecutionContractError(
                        "COMPLEX_DATA_ERROR",
                        f"{feature_type} returned imaginary values with a real complex-status flag",
                    )
                data = raw_real
                imaginary_data = raw_imag if is_complex else None
            try:
                json_payload = {"data": data}
                if is_complex:
                    json_payload["imaginary"] = imaginary_data
                json.dumps(json_payload, allow_nan=False)
            except (TypeError, ValueError, OverflowError):
                return {
                    "action": action,
                    "tag": tag,
                    "path": canonical,
                    "status": {
                        "ok": False,
                        "execution_state_unknown": False,
                        "engine_error": {
                            "code": "INVALID_JSON_RESULT",
                            "message": "numerical feature result is not finite JSON",
                        },
                    },
                }
            response = {"action": action, "tag": tag, "path": canonical, "data": data,
                        "status": {"ok": True, "execution_state_unknown": False}}
            if is_complex:
                response.update({"is_complex": True, "imaginary": imaginary_data})
            return response
        except Exception as exc:
            known_direct_refusal = _is_known_direct_numerical_refusal(exc)
            getter_failure = getattr(exc, _NUMERICAL_GETTER_FAILURE_ATTR, None)
            failure_code = (
                getter_failure.get("failure_code")
                if isinstance(getter_failure, Mapping)
                else None
            )
            unknown_state = _worker_failure_unknown(exc)
            worker_code = _worker_failure_code(exc) or error_code_of(exc) or getattr(exc, "code", None)
            from ._java_worker import JavaWorkerError, JavaWorkerTimeout
            seen: set[int] = set()
            cause: BaseException | None = exc
            java_worker_failure = False
            while cause is not None and id(cause) not in seen:
                seen.add(id(cause))
                if isinstance(cause, (JavaWorkerError, JavaWorkerTimeout)):
                    java_worker_failure = True
                    break
                cause = cause.__cause__
            if unknown_state and (java_worker_failure or worker_code in (None, "EXECUTION_STATE_UNKNOWN")):
                error_code = "EXECUTION_STATE_UNKNOWN"
            elif unknown_state:
                # Keep the original structured code for concrete synthetic
                # adapters while retaining execution_state_unknown=True below.
                error_code = worker_code
            else:
                error_code = (
                    failure_code if isinstance(failure_code, str) and failure_code
                    else getattr(exc, "code", "ENGINE_CALL_FAILED")
                )
            engine_error = {
                "code": error_code,
                "message": ("numerical feature result is not finite JSON"
                            if error_code == "INVALID_JSON_RESULT" else str(exc)),
            }
            return {"action": action, "tag": tag, "path": canonical,
                    "status": {"ok": False, "execution_state_unknown": not known_direct_refusal,
                               "engine_error": engine_error}}
    try:
        _call(owner, "remove", tag)
    except Exception as exc:
        return {"action": action, "tag": tag, "path": canonical, "removed": False,
                **_probe_completion(applied=[], failed=[{"step": "remove", "error": {"code": getattr(exc, "code", "ENGINE_CALL_FAILED"), "message": str(exc)}}], not_executed=[], readback={"readable": False, "match": False}, execution_state_unknown=True)}
    remaining = tag_list(owner)
    if tag in remaining:
        return {"action": action, "tag": tag, "path": canonical, "removed": True,
                **_probe_completion(applied=[{"step": "remove", "tag": tag}], failed=[{"step": "remove", "error": {"code": "EXECUTION_STATE_UNKNOWN", "message": "post-remove numerical tags still contain the feature"}}], not_executed=[], readback={"readable": False, "match": False, "tags": remaining}, execution_state_unknown=True)}
    return {"action": action, "tag": tag, "path": canonical, "removed": True, "verified_removed": True,
            **_probe_completion(applied=[{"step": "remove", "tag": tag}], failed=[], not_executed=[], readback={"readable": True, "match": True, "tags": remaining})}


def result_table_manage(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Manage user-visible tables with one verified mutation path per step."""
    action = require_string(arguments.get("action"), "action")
    if action not in {"list", "create", "get", "inspect", "set", "clear", "remove"}:
        raise ExecutionContractError("INVALID_REQUEST", f"unknown table_manage action: {action!r}")
    raw_definition = require_mapping(arguments.get("definition", {}), "definition") if action != "list" else {}
    prevalidated_table_path: tuple[dict[str, Any], str] | None = None
    if action == "create":
        if arguments.get("path") is not None:
            prevalidated_table_path = _result_feature_create_path(arguments["path"], "table")
        unknown = set(raw_definition) - {"tag", "type_id", "data", "imaginary", "headers"}
        if unknown:
            raise ExecutionContractError("INVALID_REQUEST", f"definition has unsupported table fields: {sorted(unknown)}")
        if "data" in raw_definition:
            _table_matrix(raw_definition["data"], "definition.data")
        if "imaginary" in raw_definition:
            _table_matrix(raw_definition["imaginary"], "definition.imaginary")
        if "imaginary" in raw_definition and "data" not in raw_definition:
            raise ExecutionContractError("INVALID_REQUEST", "definition.imaginary requires definition.data")
        if "data" in raw_definition and "imaginary" in raw_definition:
            data_shape = _table_matrix(raw_definition["data"], "definition.data")
            imaginary_shape = _table_matrix(raw_definition["imaginary"], "definition.imaginary")
            if len(imaginary_shape) != len(data_shape) or any(
                len(imag_row) != len(data_row)
                for imag_row, data_row in zip(imaginary_shape, data_shape)
            ):
                raise ExecutionContractError("INVALID_REQUEST", "definition.imaginary shape differs from data")
        if "headers" in raw_definition:
            headers = raw_definition["headers"]
            if not isinstance(headers, Sequence) or isinstance(headers, (str, bytes, Mapping)) or not all(isinstance(v, str) and v for v in headers):
                raise ExecutionContractError("INVALID_REQUEST", "definition.headers must be an array of strings")
        table_type = require_string(raw_definition.get("type_id", "Table"), "definition.type_id")
        if table_type != "Table":
            raise ExecutionContractError("API_UNSUPPORTED", f"table type {table_type!r} is not supported")
    elif action == "set":
        _validate_result_feature_path(arguments.get("path"), "table")
        unknown = set(raw_definition) - {"data", "imaginary", "headers"}
        if unknown:
            raise ExecutionContractError("INVALID_REQUEST", f"definition has unsupported table fields: {sorted(unknown)}")
        if "data" not in raw_definition and "headers" not in raw_definition:
            raise ExecutionContractError("INVALID_REQUEST", "table.set requires data or headers")
        if "data" in raw_definition:
            _table_matrix(raw_definition["data"], "definition.data")
        if "imaginary" in raw_definition:
            _table_matrix(raw_definition["imaginary"], "definition.imaginary")
        if "imaginary" in raw_definition and "data" not in raw_definition:
            raise ExecutionContractError("INVALID_REQUEST", "definition.imaginary requires definition.data")
        if "data" in raw_definition and "imaginary" in raw_definition:
            data_shape = _table_matrix(raw_definition["data"], "definition.data")
            imaginary_shape = _table_matrix(raw_definition["imaginary"], "definition.imaginary")
            if len(imaginary_shape) != len(data_shape) or any(
                len(imag_row) != len(data_row)
                for imag_row, data_row in zip(imaginary_shape, data_shape)
            ):
                raise ExecutionContractError("INVALID_REQUEST", "definition.imaginary shape differs from data")
    elif action in {"get", "inspect", "clear", "remove"}:
        _validate_result_feature_path(arguments.get("path"), "table")
    model = bound_model(worker, model_tag)
    results = _call(model, "result")
    table_list = _call(results, "table")
    tags = tag_list(table_list)

    if action == "list":
        tables: list[dict[str, Any]] = []
        unreadable: list[dict[str, Any]] = []
        for tag in tags:
            node = _call(table_list, "get", tag)
            readback = _table_readback(node)
            tables.append({"tag": tag, "path": _result_path("table", tag), "headers": readback.get("headers"), "readback": readback})
            if not readback.get("readable"):
                unreadable.append({
                    "step": "readback",
                    "tag": tag,
                    "error": {
                        "code": "EXECUTION_STATE_UNKNOWN",
                        "message": "table list readback was not fully readable",
                    },
                    "readback": readback,
                })
        list_readback = {
            "readable": not unreadable,
            "match": None,
            "source": "engine.tags/get",
            "unreadable": [row["tag"] for row in unreadable],
        }
        response = {"action": action, "tables": tables, "count": len(tables), "tags": tags,
                    "readback": list_readback}
        if unreadable:
            # A list is still a read-only operation, but a failed native getter
            # must be visible in the public result instead of looking like a
            # complete real-only table inventory.
            response.update(_probe_completion(
                applied=[], failed=unreadable, not_executed=[],
                readback=list_readback, execution_state_unknown=True,
            ))
        return response

    if action == "create":
        if prevalidated_table_path is not None:
            canonical, tag = prevalidated_table_path
        else:
            tag = require_string(raw_definition.get("tag"), "definition.tag") if raw_definition.get("tag") is not None else _unique_tag(tags)
            canonical = _result_path("table", tag)
        type_id = require_string(raw_definition.get("type_id", "Table"), "definition.type_id")
        if tag in tags:
            raise ExecutionContractError("TAG_CONFLICT", f"table {tag!r} already exists")
        applied: list[Any] = []
        failed: list[Any] = []
        not_executed: list[Any] = []
        try:
            node = _call(table_list, "create", tag, type_id)
        except Exception as exc:
            failed.append({"step": "create", "error": {"code": getattr(exc, "code", "ENGINE_CALL_FAILED"), "message": str(exc)}})
            return {"action": action, "tag": tag, "type_id": type_id, "created": False,
                    **_probe_completion(applied=applied, failed=failed, not_executed=[], readback={"readable": False, "match": False}, execution_state_unknown=True)}
        applied.append({"step": "create", "requested": {"tag": tag, "type_id": type_id}})
        if tag not in tag_list(table_list):
            failed.append({"step": "create", "error": {"code": "EXECUTION_STATE_UNKNOWN", "message": "post-create table tag readback did not confirm the node"}})
            return {"action": action, "tag": tag, "type_id": type_id, "created": True,
                    **_probe_completion(applied=applied, failed=failed, not_executed=[], readback={"readable": False, "match": False}, execution_state_unknown=True)}
        data_applied, data_failed, data_not_executed, data_unknown = _table_write(node, raw_definition)
        applied.extend(data_applied)
        failed.extend(data_failed)
        not_executed.extend(data_not_executed)
        # Verify the actual engine identity and every requested table field in
        # one final read.  A late header setter can alter previously written
        # data, so the per-step readback above is not sufficient on its own.
        readback = None
        if not failed:
            readback = _table_definition_targets(
                node,
                raw_definition,
                expected_tag=tag,
                expected_type=type_id,
            )
            data_unknown = _table_final_write_check(readback, failed, unknown=data_unknown)
        else:
            # The first failed setter is the stop boundary; preserve its
            # target-scoped readback without issuing a second mutation or
            # inventing an unscoped match value.
            readback = next(
                (step.get("readback") for step in reversed(applied)
                 if isinstance(step, Mapping) and isinstance(step.get("readback"), Mapping)),
                {"readable": False, "match": False},
            )
        return {"action": action, "tag": tag, "type_id": type_id, "path": canonical, "created": True,
                **_probe_completion(applied=applied, failed=failed, not_executed=not_executed, readback=readback, execution_state_unknown=data_unknown)}

    canonical, tag, owner, node = _result_feature_target(worker, model_tag, arguments.get("path"), "table")
    if action in {"get", "inspect"}:
        readback = _table_readback(node)
        response = {"action": action, "tag": tag, "path": canonical, "headers": readback.get("headers"), "data": readback.get("data"),
                    "imaginary": readback.get("imaginary"), "readback": readback}
        if not readback.get("readable"):
            response.update(_probe_completion(
                applied=[],
                failed=[{
                    "step": "readback",
                    "error": {
                        "code": "EXECUTION_STATE_UNKNOWN",
                        "message": "table readback was not fully readable",
                    },
                }],
                not_executed=[],
                readback=readback,
                execution_state_unknown=True,
            ))
        return response
    if action == "set":
        applied, failed, not_executed, execution_unknown = _table_write(node, raw_definition)
        if not failed:
            readback = _table_definition_targets(node, raw_definition)
            execution_unknown = _table_final_write_check(readback, failed, unknown=execution_unknown)
        else:
            readback = next(
                (step.get("readback") for step in reversed(applied)
                 if isinstance(step, Mapping) and isinstance(step.get("readback"), Mapping)),
                {"readable": False, "match": False},
            )
        return {"action": action, "tag": tag, "path": canonical,
                **_probe_completion(applied=applied, failed=failed, not_executed=not_executed,
                                    readback=readback, execution_state_unknown=execution_unknown)}
    if action == "clear":
        try:
            _call(node, "clearTableData")
        except Exception as exc:
            return {"action": action, "tag": tag, "path": canonical, "cleared": False,
                    **_probe_completion(applied=[], failed=[{"step": "clear", "error": {"code": getattr(exc, "code", "ENGINE_CALL_FAILED"), "message": str(exc)}}], not_executed=[], readback={"readable": False, "match": False}, execution_state_unknown=True)}
        readback = _table_readback(node, expected_data=[])
        if not readback.get("readable") or readback.get("match") is not True:
            code = "EXECUTION_STATE_UNKNOWN" if not readback.get("readable") else "READBACK_MISMATCH"
            return {"action": action, "tag": tag, "path": canonical, "cleared": False,
                    **_probe_completion(applied=[{"step": "clear", "readback": readback}], failed=[{"step": "clear", "error": {"code": code, "message": "clear readback did not confirm an empty table"}}], not_executed=[], readback=readback, execution_state_unknown=not readback.get("readable"))}
        return {"action": action, "tag": tag, "path": canonical, "cleared": True,
                **_probe_completion(applied=[{"step": "clear", "readback": readback}], failed=[], not_executed=[], readback=readback)}
    try:
        _call(owner, "remove", tag)
    except Exception as exc:
        return {"action": action, "tag": tag, "path": canonical, "removed": False,
                **_probe_completion(applied=[], failed=[{"step": "remove", "error": {"code": getattr(exc, "code", "ENGINE_CALL_FAILED"), "message": str(exc)}}], not_executed=[], readback={"readable": False, "match": False}, execution_state_unknown=True)}
    remaining = tag_list(owner)
    if tag in remaining:
        return {"action": action, "tag": tag, "path": canonical, "removed": True,
                **_probe_completion(applied=[{"step": "remove", "tag": tag}], failed=[{"step": "remove", "error": {"code": "EXECUTION_STATE_UNKNOWN", "message": "post-remove table tags still contain the table"}}], not_executed=[], readback={"readable": False, "match": False, "tags": remaining}, execution_state_unknown=True)}
    return {"action": action, "tag": tag, "path": canonical, "removed": True, "verified_removed": True,
            **_probe_completion(applied=[{"step": "remove", "tag": tag}], failed=[], not_executed=[], readback={"readable": True, "match": True, "tags": remaining})}


# ---------------------------------------------------------------------------
# W17 Field Export (result.field_export)
# ---------------------------------------------------------------------------

def result_field_export(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Export field data / solutions to local files with chunk pagination (T049)."""
    spec = require_mapping(arguments.get("spec", {}), "spec")
    fmt = require_string(arguments.get("format", "json"), "format").lower()
    dest = require_string(arguments.get("destination"), "destination")
    overwrite = require_bool(arguments.get("overwrite", False), "overwrite")
    if fmt not in {"json", "csv"}:
        # The format is a request-shape decision and is checked before the
        # trusted root is resolved or result_evaluate can dispatch.  Preserve
        # that fact in the managed witness so the public refusal stays a
        # concrete API_UNSUPPORTED response instead of being wrapped as an
        # execution-state UNKNOWN.
        raise PreWriteRefusal(
            "API_UNSUPPORTED",
            f"Unsupported export format {fmt!r}; supported formats are 'json' and 'csv'",
        )

    # Resolve the destination *before* doing any work: the delivered version ran the
    # whole evaluation first and only then discovered that the destination escapes the
    # approved roots, so a refused export had already spent engine time and told the
    # caller nothing until the end.  Containment is checked here, and the resolved path
    # is what the store publishes.
    store = ArtifactStore(project_root=trusted_project_root(worker))
    planned_destination = store.resolve_safe_path(dest, allow_overwrite=overwrite)

    export_spec = dict(spec)
    export_spec["storage"] = "inline"
    eval_res = result_evaluate(worker, model_tag, {"spec": export_spec})

    return store.export_field_data(
        str(planned_destination), eval_res, fmt=fmt, allow_overwrite=overwrite
    )


class _QuarantineReturnedResult(Exception):
    """Carry a returned failure envelope through lease exit without changing it."""

    def __init__(self, result: Any) -> None:
        super().__init__("result lease must quarantine returned failure or UNKNOWN data")
        self.result = result


def _validate_result_lease_data(result: Any) -> None:
    """Reject Worker proxies and non-JSON values before a result lease can release."""
    from ._java_worker import RemoteJava

    active: set[int] = set()

    def visit(value: Any) -> None:
        if isinstance(value, RemoteJava):
            raise ExecutionContractError(
                "INVALID_JSON_RESULT",
                "result output contains a RemoteJava proxy instead of JSON data",
            )
        if value is None or type(value) in (str, bool, int):
            return
        if type(value) is float:
            if not math.isfinite(value):
                raise ExecutionContractError(
                    "INVALID_JSON_RESULT", "result output contains a non-finite number",
                )
            return
        if isinstance(value, Mapping):
            marker = id(value)
            if marker in active:
                raise ExecutionContractError(
                    "INVALID_JSON_RESULT", "result output contains a cyclic mapping",
                )
            active.add(marker)
            try:
                for key, child in value.items():
                    if type(key) is not str:
                        raise ExecutionContractError(
                            "INVALID_JSON_RESULT", "result output mapping keys must be strings",
                        )
                    visit(child)
            finally:
                active.remove(marker)
            return
        if isinstance(value, (list, tuple)):
            marker = id(value)
            if marker in active:
                raise ExecutionContractError(
                    "INVALID_JSON_RESULT", "result output contains a cyclic sequence",
                )
            active.add(marker)
            try:
                for child in value:
                    visit(child)
            finally:
                active.remove(marker)
            return
        raise ExecutionContractError(
            "INVALID_JSON_RESULT", "result output contains a non-JSON value",
        )

    visit(result)


def _result_lease_output_requires_quarantine(result: Any) -> bool:
    """Recognize structured UNKNOWN and returned failure envelopes recursively."""
    from ._java_worker import _structured_worker_unknown

    if _structured_worker_unknown(result):
        return True

    def visit_history(value: Any) -> bool:
        """Safety signals that stay live even inside expected diagnostic records."""
        if isinstance(value, Mapping):
            if (value.get("cleanup_failed") is True
                    or any(value.get(key) is True for key in (
                        "execution_state_unknown", "engine_state_unknown"))):
                return True
            for key in ("status", "verification_status", "solve_status", "acceptance_status"):
                state = value.get(key)
                if isinstance(state, str) and state.strip().upper() in {
                        "FAILED", "FAILURE", "ERROR", "PARTIAL", "BLOCKED",
                        "NOT_RUN", "UNKNOWN"}:
                    return True
            return any(visit_history(child) for child in value.values())
        if isinstance(value, (list, tuple)):
            return any(visit_history(child) for child in value)
        return False

    def visit(value: Any, below_success: bool = False) -> bool:
        if isinstance(value, Mapping):
            if (any(value.get(key) is False for key in ("ok", "success"))
                    or value.get("cleanup_failed") is True):
                return True
            for key in ("error", "engine_error", "failure"):
                error = value.get(key)
                if error is not None and error != "" and error != [] and error != {} and error is not False:
                    return True
            for key in ("failed", "read_errors", "errors"):
                failures = value.get(key)
                if failures is not None and failures != [] and failures != {} and failures != "":
                    return True
            for key in ("status", "verification_status", "solve_status", "acceptance_status"):
                state = value.get(key)
                if isinstance(state, str):
                    normalized = state.strip().upper()
                    if normalized in {"FAILED", "FAILURE", "ERROR", "PARTIAL", "BLOCKED", "NOT_RUN"}:
                        return True
                    # Scientific provenance may legitimately be unverified
                    # while the Worker execution and cleanup remain known.
                    # Keep UNKNOWN quarantined on every status field, including
                    # solve_status; UNVERIFIED alone is not a handle-lifetime
                    # failure.
                    if normalized == "UNKNOWN":
                        return True
            # A resolved, explicitly successful row keeps its parameter- and
            # EvalGlobal-evaluation attempt records as historical evidence:
            # their ok:false/error entries are expected non-fatal diagnostics
            # wherever they nest below that successful row.  Safety-critical
            # signals (cleanup_failed, execution/engine state unknown, UNKNOWN
            # status) still quarantine from inside those records.
            below_success = below_success or (
                value.get("ok") is True or value.get("success") is True
                or any(isinstance(value.get(key), str)
                       and str(value.get(key)).strip().upper() in {"SUCCESS", "SUCCEEDED", "OK"}
                       for key in ("status", "solve_status"))
            )
            for key, child in value.items():
                if below_success and key in {
                        "attempt", "attempts", "attempted_evalglobal",
                        "expression_evaluator_attempts"}:
                    if visit_history(child):
                        return True
                    continue
                if visit(child, below_success):
                    return True
            return False
        if isinstance(value, (list, tuple)):
            # A successful envelope does not vouch for entries collected in a
            # list: each row must state its own success before its attempt
            # history is read as non-fatal evidence.
            return any(visit(child, False) for child in value)
        return False

    return visit(result)


def _with_result_handle_lease(worker: Any, callback):
    """Lease a complete public result call and quarantine failures before return."""
    from ._java_worker import PersistentJavaWorker, handle_lease

    if type(worker) is not PersistentJavaWorker:
        return callback()
    try:
        with handle_lease(worker):
            result = callback()
            _validate_result_lease_data(result)
            if _result_lease_output_requires_quarantine(result):
                raise _QuarantineReturnedResult(result)
    except _QuarantineReturnedResult as signal:
        return signal.result
    return result


def _lease_public_result(function):
    """Apply the direct-call lease without replacing nested result identities."""

    @wraps(function)
    def leased(worker, model_tag, arguments, *args, **kwargs):
        return _with_result_handle_lease(
            worker,
            lambda: function(worker, model_tag, arguments, *args, **kwargs),
        )

    return leased


# Direct users and managed dispatch both enter leases. The Worker lease nests
# by identity, so a returned failure/UNKNOWN also quarantines the outer owner.
# The ticket must bind the same wrapped function that the dispatcher calls.
result_evaluate = _lease_public_result(result_evaluate)
result_at_points = _lease_public_result(result_at_points)
_BUILTIN_RESULT_AT_POINTS = result_at_points
result_numerical_manage = _lease_public_result(result_numerical_manage)



OPERATIONS: dict[str, Any] = {
    "dataset.list": dataset_list,
    "dataset.create": dataset_create,
    "dataset.inspect": dataset_inspect,
    "dataset.update": dataset_update,
    "dataset.remove": dataset_remove,
    "dataset.solution_indices": dataset_solution_indices,
    "result.evaluate": result_evaluate,
    "result.at_points": result_at_points,
    "result.sample_path": sample_path,
    "result.numerical_manage": result_numerical_manage,
    "result.table_manage": result_table_manage,
    "result.field_export": result_field_export,
}

#: Operation id -> the argument names this layer accepts (envelope fields such as
#: ``model_ref``/``session_id`` pass through ``_g3_common.ENVELOPE_FIELDS``).
OPERATION_ARGUMENTS: dict[str, tuple[str, ...]] = {
    "dataset.list": ("filter",),
    "dataset.create": ("tag", "type_id", "definition"),
    "dataset.inspect": ("path",),
    "dataset.update": ("path", "definition"),
    "dataset.remove": ("path",),
    "dataset.solution_indices": ("path",),
    "result.evaluate": ("spec",),
    "result.at_points": ("spec", "points", "coordinate_unit", "frame"),
    "result.sample_path": ("spec", "path_definition"),
    "result.numerical_manage": ("action", "path", "definition"),
    "result.table_manage": ("action", "path", "definition"),
    "result.field_export": ("spec", "format", "destination", "overwrite"),
}

#: Operation id -> arguments that must be present for the call to be meaningful.
OPERATION_REQUIRED: dict[str, tuple[str, ...]] = {
    "dataset.list": (),
    "dataset.create": ("tag", "type_id", "definition"),
    "dataset.inspect": ("path",),
    "dataset.update": ("path", "definition"),
    "dataset.remove": ("path",),
    "dataset.solution_indices": ("path",),
    "result.evaluate": ("spec",),
    "result.at_points": ("spec", "points", "coordinate_unit", "frame"),
    "result.sample_path": ("spec", "path_definition"),
    "result.numerical_manage": ("action",),
    "result.table_manage": ("action",),
    "result.field_export": ("spec", "format", "destination"),
}

__all__ = [
    "ACCEPTED_SPEC_KEYS",
    "ACCEPTED_SOLUTION_SPEC_KEYS",
    "AGGREGATE_MODES",
    "ALLOWLIST_ADDITIONS",
    "ALLOWLIST_AVAILABLE_UNUSED",
    "COMPLEX_MODES",
    "EPHEMERAL_TAG_STEM",
    "MAX_EXPRESSIONS",
    "MAX_SAMPLE_POINTS",
    "MIN_SAMPLE_POINTS",
    "NUMERICAL_FEATURE_TYPE",
    "OPERATIONS",
    "OPERATION_ARGUMENTS",
    "OPERATION_ID",
    "OPERATION_REQUIRED",
    "PATH_KINDS",
    "REFUSED_SPEC_KEYS",
    "SUPPORTED_DATASET_TYPES",
    "SUPPORTED_NUMERICAL_TYPES",
    "TIME_DEPENDENT_STUDY_STEPS",
    "UNVERIFIED_PATHS",
    "dataset_create",
    "dataset_inspect",
    "dataset_list",
    "dataset_remove",
    "dataset_solution_indices",
    "dataset_update",
    "result_at_points",
    "result_evaluate",
    "result_field_export",
    "result_numerical_manage",
    "result_table_manage",
    "sample_path",
    "verify_artifact_chunks",
]

IMPLEMENTED_GETTER_PROVENANCE = {"getLevels": "R10 SolutionInfo comsol_api_solver.51.10; implemented by reviewed Native R7 Worker getter hunk"}
