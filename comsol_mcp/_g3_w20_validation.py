"""W20 Validation Module: Three-layer validation system (Execution, Numerical, Physical).

Implements B01-B09 for the COMSOL MCP project:
- B01: Structural Pre-Checks
- B02: Numerical Metrics
- B03, B04, B08: Frozen Oracle / Benchmark Checker
- B05: Convergence Study
- B06: Three-Layer Status Model
- B09: Validation Report
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
import types
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ._execution_contract import ExecutionContractError
from ._g2_engine import _actual_tags, _call, _worker_failure_unknown


# 1. Three-Layer Status Model (B06)
STATUS_PASS = "PASS"
STATUS_FAIL = "FAIL"
STATUS_UNVERIFIED = "UNVERIFIED"
STATUS_NOT_COVERED = "NOT_COVERED"
STATUS_INCOMPLETE = "INCOMPLETE"
STATUS_NOT_APPLICABLE = "NOT_APPLICABLE"
STATUS_BLOCKED = "BLOCKED"
STATUS_ERROR = "ERROR"
STATUS_UNSUPPORTED = "UNSUPPORTED"
STATUS_UNKNOWN = "UNKNOWN"


def _raise_worker_unknown(exc: Exception) -> None:
    if (_worker_failure_unknown(exc)
            or (getattr(exc, "code", None) == "ENGINE_UNRESPONSIVE"
                and not getattr(exc, "safe_retry", False))):
        if isinstance(exc, ExecutionContractError) and exc.code == "EXECUTION_STATE_UNKNOWN":
            raise exc
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN", "validation probe ended with an unknown Worker state",
            stage="post_dispatch", details={"execution_state_unknown": True},
        ) from exc


@dataclass
class ValidationStatus:
    """Three independent status axes for validation."""
    execution_status: str = STATUS_UNVERIFIED
    numerical_verification_status: str = STATUS_UNVERIFIED
    physical_validation_status: str = STATUS_UNVERIFIED


# 2. Structural Pre-Check Rules (B01)
@dataclass
class RuleDeclaration:
    applicable_modules: List[str]
    version: str
    dimension: List[int]
    read_permission: bool
    coverage_scope: str
    unsupported_reason: Optional[str] = None


@dataclass
class RuleResult:
    status: str
    declaration: RuleDeclaration
    details: Dict[str, Any] = field(default_factory=dict)


class StructuralPreCheck:
    """Base class for structural validation rules."""
    def __init__(self, declaration: RuleDeclaration):
        self.declaration = declaration
        
    def check_completeness(self, model_data: Dict[str, Any]) -> RuleResult:
        # Unknown getters / unparseable expressions -> UNVERIFIED, NOT PASS
        return RuleResult(STATUS_UNVERIFIED, self.declaration, {"message": "Not implemented"})


# 3. Numerical Metrics (B02)
def finite_check(values: Sequence[float]) -> bool:
    try:
        return all(math.isfinite(v) for v in values)
    except (TypeError, ValueError):
        return False


def range_check(values: Sequence[float], min_val: float, max_val: float) -> bool:
    try:
        return all(min_val <= v <= max_val for v in values)
    except (TypeError, ValueError):
        return False


def weighted_statistics(values: Sequence[float], weights: Sequence[float]) -> Dict[str, float]:
    if not values or not weights or len(values) != len(weights):
        raise ValueError("Invalid values or weights")
    sum_w = sum(weights)
    if sum_w <= 0:
        raise ValueError("Non-positive weights sum")
    
    mean = sum(v * w for v, w in zip(values, weights)) / sum_w
    variance = sum(w * (v - mean)**2 for v, w in zip(values, weights)) / sum_w
    std = math.sqrt(max(0.0, variance))
    rms = math.sqrt(sum(w * (v**2) for v, w in zip(values, weights)) / sum_w)
    
    return {"mean": mean, "std": std, "rms": rms}


def integral_check(values: Sequence[float], weights: Sequence[float]) -> float:
    if not values or not weights or len(values) != len(weights):
        raise ValueError("Invalid inputs")
    return sum(v * w for v, w in zip(values, weights))


def conservation_residual(inflow: float, outflow: float, normalization: float) -> float:
    if abs(normalization) < 1e-12:
        raise ValueError("Small denominator")
    return abs(inflow - outflow) / abs(normalization)


def benchmark_error(observed: float, expected: float, is_relative: bool = False) -> float:
    if is_relative:
        if abs(expected) < 1e-12:
            raise ValueError("Small denominator for relative error")
        return abs(observed - expected) / abs(expected)
    return abs(observed - expected)


# 4. Frozen Oracle / Benchmark Checker (B03, B04, B08)
@dataclass(frozen=True)
class FrozenExpectation:
    name: str
    expected_value: float
    tolerance: float
    is_relative: bool = False
    unit: str = ""
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("Expectation name must be a non-empty string")
        if not math.isfinite(self.expected_value):
            raise ValueError(f"Expectation {self.name} expected_value must be finite, got {self.expected_value}")
        if not math.isfinite(self.tolerance) or self.tolerance <= 0:
            raise ValueError(f"Expectation {self.name} tolerance must be positive and finite, got {self.tolerance}")


class FrozenOracle:
    def __init__(self, name: str = "", required_observations: Optional[Sequence[str]] = None) -> None:
        self.name = name
        self._expectations: dict[str, FrozenExpectation] = {}
        self.frozen: bool = False
        self._required_observations: set[str] = set(required_observations or [])
        self._digest: Optional[str] = None

    @property
    def expectations(self) -> Mapping[str, FrozenExpectation]:
        """Read-only view of expectations preventing mutation via public attribute."""
        return types.MappingProxyType(self._expectations)

    @property
    def required_observations(self) -> frozenset[str]:
        return frozenset(self._required_observations)

    def set_expectation(self, exp: FrozenExpectation) -> None:
        if self.frozen:
            raise RuntimeError("Cannot modify oracle after freezing")
        self._expectations[exp.name] = exp
        self._required_observations.add(exp.name)

    def freeze(self) -> None:
        self.frozen = True
        payload = []
        for k in sorted(self._expectations.keys()):
            e = self._expectations[k]
            payload.append(f"{e.name}:{e.expected_value}:{e.tolerance}:{e.is_relative}:{e.unit}")
        self._digest = hashlib.sha256(";".join(payload).encode("utf-8")).hexdigest()

    @property
    def digest(self) -> str:
        if not self.frozen or self._digest is None:
            raise RuntimeError("Oracle must be frozen to obtain digest")
        return self._digest

    def check_observation(self, name: str, observed: Any) -> Tuple[str, float]:
        if not self.frozen:
            raise RuntimeError("Oracle must be frozen before checking")
        if name not in self._expectations:
            return STATUS_UNVERIFIED, 0.0

        exp = self._expectations[name]
        if observed is None or isinstance(observed, bool) or not isinstance(observed, (int, float)):
            return STATUS_FAIL, float("inf")
        obs_float = float(observed)
        if not math.isfinite(obs_float):
            return STATUS_FAIL, float("inf")
        try:
            err = benchmark_error(obs_float, exp.expected_value, exp.is_relative)
            if err <= exp.tolerance:
                return STATUS_PASS, err
            return STATUS_FAIL, err
        except (ValueError, TypeError):
            return STATUS_FAIL, float("inf")


def create_steady_state_oracle() -> FrozenOracle:
    """Creates the copper block steady-state oracle with 4 required observations."""
    oracle = FrozenOracle(
        name="steady_state_copper_block",
        required_observations=["T_0.0125", "T_0.025", "T_0.0375", "HeatFlow"],
    )
    oracle.set_expectation(FrozenExpectation("T_0.0125", 312.5, 0.1, False, unit="K", description="Temperature at x=0.0125m"))
    oracle.set_expectation(FrozenExpectation("T_0.025", 325.0, 0.1, False, unit="K", description="Temperature at x=0.025m"))
    oracle.set_expectation(FrozenExpectation("T_0.0375", 337.5, 0.1, False, unit="K", description="Temperature at x=0.0375m"))
    oracle.set_expectation(FrozenExpectation("HeatFlow", 80.0, 0.01, True, unit="W", description="Boundary heat flow rate"))
    oracle.freeze()
    return oracle


def transient_analytical_solution(x: float, t: float) -> float:
    L = 1.0
    alpha = 1.0
    return 300.0 + 10.0 * math.sin(math.pi * x / L) * math.exp(- (math.pi**2) * alpha * t / (L**2))


def create_transient_oracle(name: str = "transient_diffusion") -> FrozenOracle:
    """Creates the transient sine decay oracle with 9 required observations."""
    xs = [0.25, 0.5, 0.75]
    ts = [0.01, 0.03, 0.1]
    reqs = [f"T_{x}_{t}" for x in xs for t in ts]
    oracle = FrozenOracle(name=name, required_observations=reqs)
    for x in xs:
        for t in ts:
            name_t = f"T_{x}_{t}"
            expected = transient_analytical_solution(x, t)
            oracle.set_expectation(FrozenExpectation(name_t, expected, 0.1, False, unit="K", description=f"Temperature at x={x}m, t={t}s"))
    oracle.freeze()
    return oracle


@dataclass
class ObservationRef:
    """Authentic observation provenance and hash binding."""
    observation_id: str
    model_tag: str
    dataset: str
    observations: dict[str, Any]
    producer_operation_id: str
    source_identity: str = ""
    runtime_version: str = ""
    sha256: str = ""
    model_ref: dict[str, Any] = field(default_factory=dict)
    solution_ref: dict[str, Any] = field(default_factory=dict)
    units: dict[str, str] = field(default_factory=dict)
    scope: str = "MODEL_EVALUATED"

    def as_dict(self) -> dict[str, Any]:
        return {
            "observation_id": self.observation_id,
            "model_tag": self.model_tag,
            "dataset": self.dataset,
            "observations": dict(self.observations),
            "producer_operation_id": self.producer_operation_id,
            "source_identity": self.source_identity,
            "runtime_version": self.runtime_version,
            "sha256": self.sha256,
            "model_ref": dict(self.model_ref),
            "solution_ref": dict(self.solution_ref) if isinstance(self.solution_ref, Mapping) else self.solution_ref,
            "units": dict(self.units),
            "scope": self.scope,
        }


def _unpack_wrapped_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    args = dict(arguments)
    if "arguments" in args and isinstance(args["arguments"], Mapping):
        inner = dict(args.pop("arguments"))
        conflicts = [k for k in inner if k in args and args[k] is not None and args[k] != inner[k]]
        if conflicts:
            raise ValueError(f"Conflicting parameter values in wrapped arguments: {conflicts}")
        for k, v in inner.items():
            if k not in args or args[k] is None:
                args[k] = v
    return args


# 5. Convergence Study (B05)
@dataclass
class ConvergenceStep:
    level: int
    mesh_size_metric: float
    tolerance: float
    time_step: float
    error: float
    resources: Dict[str, Any]


class ConvergenceStudy:
    def __init__(self, criteria: Optional[Dict[str, Any]] = None) -> None:
        self.steps: List[ConvergenceStep] = []
        self.criteria: Dict[str, Any] = criteria or {}

    def add_step(self, step: ConvergenceStep) -> None:
        self.steps.append(step)

    def analyze_trend(self) -> Dict[str, Any]:
        if len(self.steps) < 3:
            return {"status": STATUS_UNVERIFIED, "message": "At least 3 steps required"}

        # The request order defines coarse-to-fine levels for registered cases.
        sorted_steps = sorted(self.steps, key=lambda s: s.level)
        refinement_axes = ([s.mesh_size_metric for s in sorted_steps],
                           [s.time_step for s in sorted_steps],
                           [s.tolerance for s in sorted_steps])
        errors = [s.error for s in sorted_steps]
        try:
            finite = all(
                math.isfinite(value)
                for values in (*refinement_axes, errors)
                for value in values
            )
        except (TypeError, ValueError, OverflowError):
            finite = False
        if not finite:
            return {
                "status": STATUS_FAIL,
                "trend": "non_finite",
                "errors": errors,
                "message": "Non-finite convergence parameters encountered",
            }

        parameter_tuples = list(zip(*refinement_axes))
        if len(set(parameter_tuples)) != len(parameter_tuples):
            return {
                "status": STATUS_FAIL,
                "trend": "static_parameter",
                "errors": errors,
                "message": "Repeated convergence parameter tuple across levels",
            }

        # Together with nonincreasing axes below, unique tuples require a
        # strict decrease on at least one axis at every adjacent level.
        nondecreasing = all(
            all(axis[i] >= axis[i - 1] for i in range(1, len(axis)))
            for axis in refinement_axes
        )
        if nondecreasing:
            return {
                "status": STATUS_FAIL,
                "trend": "not_refined",
                "errors": errors,
                "message": "No mesh size, time step or tolerance decreases across levels",
            }

        nonincreasing = all(
            all(axis[i] <= axis[i - 1] for i in range(1, len(axis)))
            for axis in refinement_axes
        )
        if not nonincreasing:
            return {
                "status": STATUS_FAIL,
                "trend": "refinement_reversal",
                "errors": errors,
                "message": "Every refinement axis must be nonincreasing at each level",
            }

        if all(errors[i] == errors[0] for i in range(len(errors))):
            monotonic = False
        else:
            improvements = [errors[i] <= errors[i - 1] for i in range(1, len(errors))]
            monotonic = all(improvements)

        max_allowed = self.criteria.get("absolute_error_max")
        if max_allowed is None:
            max_allowed = self.criteria.get("target_error", self.criteria.get("threshold"))
        finest_error = errors[-1]
        target_met = True
        if max_allowed is not None:
            try:
                if isinstance(max_allowed, bool):
                    raise ValueError("boolean is not an error threshold")
                max_allowed_val = float(max_allowed)
                if not math.isfinite(max_allowed_val) or max_allowed_val < 0:
                    raise ValueError("threshold must be finite and non-negative")
            except (TypeError, ValueError, OverflowError):
                return {
                    "status": STATUS_FAIL,
                    "trend": "invalid_criteria",
                    "errors": errors,
                    "message": "Error threshold must be a finite, non-negative number",
                }
            if finest_error > max_allowed_val:
                target_met = False

        if not target_met:
            return {
                "status": STATUS_FAIL,
                "trend": "monotonic" if monotonic else "fluctuating",
                "errors": errors,
                "finest_error": finest_error,
                "target_error": max_allowed,
                "message": f"Finest level error {finest_error} exceeds target {max_allowed}",
            }

        status = STATUS_PASS if (monotonic and target_met) else STATUS_FAIL
        return {
            "status": status,
            "trend": "monotonic" if monotonic else "fluctuating",
            "errors": errors,
            "finest_error": finest_error,
            "message": ("Convergence trend analyzed" if max_allowed is None else "Convergence trend analyzed and target verified")
                       if status == STATUS_PASS else "Convergence criteria not satisfied",
        }


# 6. Validation Report (B09)
@dataclass
class ValidationReport:
    source_identity: str
    runtime_version: str
    model_ref: Any
    dataset_ref: str
    rule_version: str
    input_assumptions: Dict[str, Any]
    frozen_expectations: Dict[str, Any]
    raw_observations: Dict[str, Any]
    error_tolerance_data: Dict[str, Any]
    coverage_exclusions: Dict[str, Any]
    warnings: List[str]
    evidence_hash: str
    input_assumption_sensitivity: Any = None
    caller_status_claims: Dict[str, Any] = field(default_factory=dict)
    physical_rule_coverage: list[dict[str, str]] = field(default_factory=list)

    @property
    def input_assumption_sensitivity_status(self) -> str:
        value = self.input_assumption_sensitivity
        if value is None or (isinstance(value, (Mapping, list, tuple, str, bytes)) and not value):
            return "NOT_RUN"
        return STATUS_UNVERIFIED

    def _presentation_fields(self) -> dict[str, Any]:
        return {
            "report_evidence_provenance": "CALLER_SUPPLIED_NOT_AUTHENTICATED",
            "model_validated": False,
            "caller_status_claims_provenance": "CALLER_SUPPLIED_NOT_AUTHENTICATED",
            "input_assumption_provenance_status": (
                "CALLER_SUPPLIED_NOT_AUTHENTICATED" if self.input_assumptions else "NOT_PROVIDED"
            ),
            "input_assumption_sensitivity_status": self.input_assumption_sensitivity_status,
            "calibration_validation_boundary": (
                "CALIBRATION_FIT_IS_NOT_INDEPENDENT_PHYSICAL_VALIDATION"
            ),
            "physical_validation_status": STATUS_UNVERIFIED,
        }

    def to_json(self) -> str:
        payload = dict(self.__dict__)
        if not self.physical_rule_coverage:
            payload.pop("physical_rule_coverage")
        payload.update(self._presentation_fields())
        return json.dumps(payload, default=str)

    @staticmethod
    def _markdown_json_block(value: Any) -> str:
        encoded = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str)
        longest_backtick_run = max((len(run) for run in re.findall(r"`+", encoded)), default=0)
        fence = "`" * max(3, longest_backtick_run + 1)
        return f"{fence}json\n{encoded}\n{fence}\n\n"
        
    def to_markdown(self) -> str:
        md = f"# Validation Report: {self.source_identity}\n\n"
        md += f"**Runtime Version:** {self.runtime_version}\n"
        md += f"**Dataset:** {self.dataset_ref}\n\n"
        md += ("**Evidence provenance:** Caller-supplied report data and status claims are not "
               "authenticated as evidence for the current model.\n\n")
        md += "## Caller-Supplied Status Claims\n"
        md += "**Provenance status:** `CALLER_SUPPLIED_NOT_AUTHENTICATED`.\n\n"
        md += self._markdown_json_block(self.caller_status_claims)
        md += "## Input Assumptions and Provenance\n"
        md += self._markdown_json_block(self.input_assumptions)
        provenance_status = self._presentation_fields()["input_assumption_provenance_status"]
        md += (f"**Provenance status:** `{provenance_status}`. Caller-provided source, estimated, and "
               "calibration labels are preserved as supplied, not authenticated; omitted labels are not inferred.\n\n")
        md += "**Calibration boundary:** Calibration fitting is not independent physical validation.\n"
        md += "**Physical validation status:** `UNVERIFIED`.\n\n"
        if self.physical_rule_coverage:
            md += "## Physical Rule Coverage\n"
            md += self._markdown_json_block(self.physical_rule_coverage)
        md += "## Input Assumption Sensitivity\n"
        if self.input_assumption_sensitivity_status == "NOT_RUN":
            md += "**Status:** `NOT_RUN` (no sensitivity evidence/reference was supplied).\n\n"
        else:
            md += ("**Status:** `UNVERIFIED` (caller-supplied evidence/reference; this report does not "
                   "compute or authenticate it).\n\n")
        md += self._markdown_json_block(self.input_assumption_sensitivity)
        md += "## Frozen Expectations\n"
        md += self._markdown_json_block(self.frozen_expectations)
        md += "## Observations\n"
        md += self._markdown_json_block(self.raw_observations)
        md += "## Results\n"
        md += self._markdown_json_block(self.error_tolerance_data)
        md += f"**Evidence Hash:** `{self.evidence_hash}`\n"
        return md


# ---------------------------------------------------------------------------
# G3 operations dispatch implementations for validate.*
# ---------------------------------------------------------------------------


def check_expression_syntax(expr_str: str) -> tuple[bool, str]:
    if not isinstance(expr_str, str) or not expr_str.strip():
        return False, "Empty expression"
    s = expr_str.strip()
    stack = []
    pairs = {')': '(', ']': '[', '}': '{'}
    for ch in s:
        if ch in "([{":
            stack.append(ch)
        elif ch in ")]}":
            if not stack or stack[-1] != pairs[ch]:
                return False, f"Mismatched bracket '{ch}'"
            stack.pop()
    if stack:
        return False, f"Unclosed bracket '{stack[-1]}'"
    if re.search(r'[+\-*/^]\s*[)\]}]', s):
        return False, "Dangling operator before closing bracket"
    if re.search(r'[+\-*/^]\s*$', s):
        return False, "Dangling operator at end of expression"
    if re.search(r'[+\-*/^]\s*[*/^]', s) or re.search(r'[+\-*/^]\s*[+\-]\s*[+\-*/^]', s) or re.search(r'[+\-]\s*[+\-]', s):
        return False, "Consecutive operators"
    return True, "Valid syntax"


def validate_structure(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """validate.structure: inspect model structure for components, geometries, selections, physics, mesh, study."""
    arguments = _unpack_wrapped_arguments(arguments)

    findings: list[dict[str, Any]] = []
    rules_evaluated: list[str] = []
    unsupported_reasons: list[str] = []

    components: list[str] = []
    geometries: list[str] = []
    physics_list: list[str] = []
    meshes: list[str] = []
    studies: list[str] = []
    selections: list[str] = []
    materials: list[str] = []

    model = None
    try:
        client = getattr(worker, "client", lambda: worker)()
        if client is not None:
            model = _call(client, "model", model_tag)
    except Exception as exc:
        unsupported_reasons.append(f"Model handle unreachable through engine: {exc}")

    if model is not None:
        try:
            comp_node = _call(model, "component")
            comp_tags = _call(comp_node, "tags") if hasattr(comp_node, "tags") else []
            components = list(comp_tags) if comp_tags else []
            rules_evaluated.append("component.existence")
            if not components:
                findings.append({"rule": "component.existence", "status": STATUS_FAIL, "message": "No components found in model"})
            else:
                findings.append({"rule": "component.existence", "status": STATUS_PASS, "components": components})
        except Exception as exc:
            rules_evaluated.append("component.existence")
            findings.append({"rule": "component.existence", "status": STATUS_UNVERIFIED, "message": f"Could not inspect components: {exc}"})

        try:
            geom_node = _call(model, "geom")
            geom_tags = _call(geom_node, "tags") if hasattr(geom_node, "tags") else []
            geometries = list(geom_tags) if geom_tags else []
            rules_evaluated.append("geometry.existence")
            if not geometries and components:
                findings.append({"rule": "geometry.existence", "status": STATUS_FAIL, "message": "No geometry sequence found"})
            else:
                findings.append({"rule": "geometry.existence", "status": STATUS_PASS, "geometries": geometries})
        except Exception as exc:
            rules_evaluated.append("geometry.existence")
            findings.append({"rule": "geometry.existence", "status": STATUS_UNVERIFIED, "message": f"Could not inspect geometries: {exc}"})

        try:
            phys_node = _call(model, "physics")
            phys_tags = _call(phys_node, "tags") if hasattr(phys_node, "tags") else []
            physics_list = list(phys_tags) if phys_tags else []
            rules_evaluated.append("physics.activation")
            if not physics_list:
                findings.append({"rule": "physics.activation", "status": STATUS_FAIL, "message": "No physics interfaces active"})
            else:
                findings.append({"rule": "physics.activation", "status": STATUS_PASS, "physics": physics_list})
        except Exception as exc:
            rules_evaluated.append("physics.activation")
            findings.append({"rule": "physics.activation", "status": STATUS_UNVERIFIED, "message": f"Could not inspect physics: {exc}"})

        try:
            mesh_node = _call(model, "mesh")
            mesh_tags = _call(mesh_node, "tags") if hasattr(mesh_node, "tags") else []
            meshes = list(mesh_tags) if mesh_tags else []
            rules_evaluated.append("mesh.existence")
            if not meshes:
                findings.append({"rule": "mesh.existence", "status": STATUS_FAIL, "message": "No mesh sequences defined"})
            else:
                findings.append({"rule": "mesh.existence", "status": STATUS_PASS, "meshes": meshes})
        except Exception as exc:
            rules_evaluated.append("mesh.existence")
            findings.append({"rule": "mesh.existence", "status": STATUS_UNVERIFIED, "message": f"Could not inspect mesh: {exc}"})

        try:
            study_node = _call(model, "study")
            study_tags = _call(study_node, "tags") if hasattr(study_node, "tags") else []
            studies = list(study_tags) if study_tags else []
            rules_evaluated.append("study.connection")
            if not studies:
                findings.append({"rule": "study.connection", "status": STATUS_FAIL, "message": "No studies defined"})
            else:
                findings.append({"rule": "study.connection", "status": STATUS_PASS, "studies": studies})
        except Exception as exc:
            rules_evaluated.append("study.connection")
            findings.append({"rule": "study.connection", "status": STATUS_UNVERIFIED, "message": f"Could not inspect study: {exc}"})

        try:
            sel_node = _call(model, "selection")
            sel_tags = _call(sel_node, "tags") if hasattr(sel_node, "tags") else []
            selections = list(sel_tags) if sel_tags else []
            rules_evaluated.append("selection.existence")
            findings.append({"rule": "selection.existence", "status": STATUS_PASS, "selections": selections})
        except Exception as exc:
            rules_evaluated.append("selection.existence")
            findings.append({"rule": "selection.existence", "status": STATUS_UNVERIFIED, "message": f"Could not inspect selections: {exc}"})

        try:
            mat_node = _call(model, "material")
            mat_tags = _call(mat_node, "tags") if hasattr(mat_node, "tags") else []
            materials = list(mat_tags) if mat_tags else []
            rules_evaluated.append("material.existence")
            if not materials:
                findings.append({"rule": "material.existence", "status": STATUS_FAIL, "message": "No materials defined in model"})
            else:
                findings.append({"rule": "material.existence", "status": STATUS_PASS, "materials": materials})
        except Exception as exc:
            rules_evaluated.append("material.existence")
            findings.append({"rule": "material.existence", "status": STATUS_UNVERIFIED, "message": f"Could not inspect materials: {exc}"})
    else:
        mock_data = arguments.get("model_data") or arguments.get("scope") or {}
        if isinstance(mock_data, dict) and mock_data:
            rules_evaluated.append("model_data.provided")
            components = mock_data.get("components", [])
            geometries = mock_data.get("geometries", [])
            physics_list = mock_data.get("physics", [])
            meshes = mock_data.get("meshes", [])
            studies = mock_data.get("studies", [])
            selections = mock_data.get("selections", [])
            materials = mock_data.get("materials", [])
            if not components or not studies:
                findings.append({"rule": "model_data.provided", "status": STATUS_FAIL, "message": "Missing required components or studies"})
            else:
                findings.append({"rule": "model_data.provided", "status": STATUS_PASS})
        else:
            rules_evaluated.append("unsupported_inspection")
            unsupported_reasons.append("Model handle is unavailable for engine read; rule results marked UNVERIFIED")

    has_fail = any(f.get("status") == STATUS_FAIL for f in findings)
    has_unverified = any(f.get("status") == STATUS_UNVERIFIED for f in findings)

    if has_fail:
        overall_status = STATUS_FAIL
    elif unsupported_reasons or has_unverified or not rules_evaluated:
        overall_status = STATUS_UNVERIFIED
    else:
        overall_status = STATUS_PASS

    return {
        "status": overall_status,
        "execution_status": STATUS_PASS,
        "numerical_verification_status": STATUS_NOT_APPLICABLE,
        "physical_validation_status": STATUS_UNVERIFIED,
        "rules_evaluated": rules_evaluated,
        "findings": findings,
        "inventory": {
            "components": components,
            "geometries": geometries,
            "physics": physics_list,
            "meshes": meshes,
            "studies": studies,
            "selections": selections,
            "materials": materials,
        },
        "unsupported_reasons": unsupported_reasons,
    }


def validate_preflight(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """validate.preflight: pre-solve check for structural completeness, materials, mesh, study."""
    arguments = _unpack_wrapped_arguments(arguments)

    struct_res = validate_structure(worker, model_tag, arguments)
    findings = list(struct_res.get("findings", []))
    inventory = struct_res.get("inventory", {})
    unsupported = list(struct_res.get("unsupported_reasons", []))

    ready_to_solve = False
    if struct_res["status"] == STATUS_PASS:
        if inventory.get("components") and inventory.get("studies") and (inventory.get("physics") or inventory.get("meshes")):
            mat_failed = any(f.get("rule") == "material.existence" and f.get("status") == STATUS_FAIL for f in findings)
            if not mat_failed:
                ready_to_solve = True
                findings.append({"check": "preflight.ready", "status": STATUS_PASS, "message": "Model ready for solve"})
            else:
                findings.append({"check": "preflight.ready", "status": STATUS_FAIL, "message": "Missing required materials"})
        else:
            findings.append({"check": "preflight.ready", "status": STATUS_FAIL, "message": "Missing required physics, components, or studies"})
    elif struct_res["status"] == STATUS_UNVERIFIED or unsupported:
        findings.append({"check": "preflight.ready", "status": STATUS_UNVERIFIED, "message": "Cannot confirm readiness without verified model structure"})
    else:
        findings.append({"check": "preflight.ready", "status": STATUS_FAIL, "message": "Structural defects prevent solving"})

    overall_status = STATUS_PASS if ready_to_solve else (STATUS_FAIL if any(f.get("status") == STATUS_FAIL for f in findings) else STATUS_UNVERIFIED)

    return {
        "status": overall_status,
        "execution_status": STATUS_PASS,
        "numerical_verification_status": STATUS_NOT_APPLICABLE,
        "physical_validation_status": STATUS_UNVERIFIED,
        "ready_to_solve": ready_to_solve,
        "checks_evaluated": list(struct_res.get("rules_evaluated", [])),
        "findings": findings,
        "inventory": inventory,
        "unsupported_reasons": unsupported,
    }


def _validation_model(worker, model_tag):
    try:
        client = getattr(worker, "client", lambda: worker)()
        model = _call(client, "model", model_tag) if client is not None else None
        return model, "client_unavailable" if client is None else "model_unavailable"
    except Exception as exc:
        if _worker_failure_unknown(exc):
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                "engine model lookup ended with an unknown execution state; the operation may have completed and no retry is implied",
                stage="post_dispatch", details={"model_tag": model_tag, "cause_type": type(exc).__name__},
            ) from exc
        return None, f"model_lookup_failed:{type(exc).__name__}"


def _finite_number(value):
    return type(value) is int or (isinstance(value, float) and math.isfinite(value))


def _unit_request(item, context):
    for source in (item, context):
        if isinstance(source, Mapping):
            for key in ("expected_unit", "unit", "units", "check_units", "unit_check", "unit_consistency", "check_unit_consistency"):
                if key in source and source[key] is not None and source[key] is not False:
                    return source[key]
    return None


def validate_expressions(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """validate.expressions: syntax, finite check, and known unit consistency."""
    arguments = _unpack_wrapped_arguments(arguments)

    raw_expressions = arguments.get("expressions", [])
    if not raw_expressions:
        return {
            "status": STATUS_UNVERIFIED,
            "execution_status": STATUS_PASS,
            "numerical_verification_status": STATUS_UNVERIFIED,
            "physical_validation_status": STATUS_UNVERIFIED,
            "expressions_checked": 0,
            "findings": [],
            "message": "No expressions provided for validation",
        }

    expressions = []
    for item in raw_expressions:
        if isinstance(item, str):
            expressions.append({"name": item, "expr": item})
        elif isinstance(item, dict):
            expressions.append(item)
        else:
            expressions.append({"name": str(item), "expr": "", "invalid_type": True})

    findings: list[dict[str, Any]] = []

    model, unavailable = _validation_model(worker, model_tag)

    for item in expressions:
        if item.get("invalid_type"):
            findings.append({"name": item.get("name", "unknown"), "status": STATUS_FAIL, "reason": "Invalid expression specification type"})
            continue
        expr = item.get("expr") or item.get("expression") or ""
        name = item.get("name") or "unnamed"
        val = item.get("value")

        if not expr and val is None:
            findings.append({"name": name, "status": STATUS_FAIL, "reason": "Empty expression and value"})
            continue

        valid_syntax, syntax_msg = check_expression_syntax(expr) if expr else (True, "No expr string")
        if not valid_syntax:
            findings.append({"name": name, "expr": expr, "status": STATUS_FAIL, "reason": syntax_msg})
            continue

        if val is not None and not _finite_number(val):
            findings.append({"name": name, "expr": expr, "status": STATUS_FAIL, "reason": "Invalid or non-finite value (NaN/Inf)"})
            continue

        finding = {"name": name, "expr": expr, "status": STATUS_UNVERIFIED}
        expected = _unit_request(item, arguments.get("context"))
        if expected is not None or "[" in expr:
            finding["unit_check"] = STATUS_UNVERIFIED
        if not expr:
            finding.update(source="caller_only", reason="caller_value_only_no_model_evaluation")
        elif model is None:
            finding.update(source="syntax_only", reason="syntax_only_no_model", unavailable_reason=unavailable)
        else:
            finding["source"] = "engine"
            try:
                param_node = _call(model, "param")
                eval_val = _call(param_node, "evaluate", expr)
                if not _finite_number(eval_val):
                    finding.update(status=STATUS_FAIL, reason="Engine result is not a finite number (NaN/Inf)")
                elif "unit_check" not in finding:
                    finding["status"] = STATUS_PASS
                else:
                    # Only an exact engine unit witness proves the requested unit.
                    # Different spellings may be equivalent, so leave them unverified.
                    finding["reason"] = "unit_consistency_unverified"
                    if isinstance(expected, str) and expected.strip():
                        try:
                            actual = _call(param_node, "evaluateUnit", expr)
                        except Exception as exc:
                            _raise_worker_unknown(exc)
                        else:
                            if actual == expected.strip():
                                finding.update(status=STATUS_PASS, unit_check=STATUS_PASS)
                                del finding["reason"]
            except Exception as exc:
                if _worker_failure_unknown(exc):
                    raise ExecutionContractError(
                        "EXECUTION_STATE_UNKNOWN",
                        "engine parameter/evaluate probe ended with an unknown execution state; the operation may have completed and no retry is implied",
                        stage="post_dispatch",
                        details={
                            "expression": name,
                            "cause_type": type(exc).__name__,
                        },
                    ) from exc
                findings.append({"name": name, "expr": expr, "status": STATUS_FAIL, "reason": f"Engine evaluate failed: {exc}"})
                continue

        findings.append(finding)

    has_fail = any(f.get("status") == STATUS_FAIL for f in findings)
    has_unverified = any(f.get("status") == STATUS_UNVERIFIED for f in findings)
    if has_fail:
        status = STATUS_FAIL
    elif has_unverified or not findings:
        status = STATUS_UNVERIFIED
    else:
        status = STATUS_PASS

    return {
        "status": status,
        "execution_status": STATUS_PASS,
        "numerical_verification_status": status,
        "physical_validation_status": STATUS_UNVERIFIED,
        "expressions_checked": len(expressions),
        "findings": findings,
    }


_BOUNDARY_RULES = frozenset({
    "conflicting_temperature_boundaries", "bc.temperature_inflow", "bc.thermal_insulation", "bc.temperature",
})


def _physical_rule_coverage(rules: Any) -> list[dict[str, str]]:
    """A requested name alone cannot establish that a supported check ran."""
    if not isinstance(rules, (list, tuple)) or any(not isinstance(r, str) or not r.strip() for r in rules):
        raise ExecutionContractError("INVALID_REQUEST", "physical rules must be a list of nonempty names",
                                     stage="validation")
    return [{"rule": name, "status": STATUS_UNVERIFIED if name in _BOUNDARY_RULES else STATUS_NOT_COVERED}
            for name in rules]


_SCOPE_FIELDS = {
    "component": ("component", "component_tag"),
    "physics": ("physics", "physics_tag"),
    "geometry": ("geometry", "geom", "geom_tag", "geometry_tag"),
    "dimension": ("dimension", "dim", "entity_dim", "entity_dimension"),
}


def _boundary_scope(values):
    return {field: values[key] for field, keys in _SCOPE_FIELDS.items() for key in keys if key in values}


def _boundary_kind(feature, *, allow_tag_fallback: bool = True):
    explicit = [v for v in (feature.get("type"), feature.get("feature_type"))
                if isinstance(v, str) and v.strip()]
    if explicit:
        value = explicit[0]
    elif "type" in feature or "feature_type" in feature or not allow_tag_fallback:
        return None
    else:
        value = feature.get("tag")
    token = re.sub(r"[^a-z]", "", str(value).lower())
    if token in {"thermalinsulation", "insulation", "tins", "ins", "bcthermalinsulation"}:
        return "bc.thermal_insulation"
    if token in {"temperatureinflow", "inflowtemperature", "tempinflow", "inflowtemp", "bctemperatureinflow"}:
        return "bc.temperature_inflow"
    if token in {"temperature", "temperatureboundary", "temperatureboundarycondition", "temp", "bctemperature"}:
        return "bc.temperature"
    return None


def _boundary_read(node, method, *args):
    """Optional, read-only metadata. An uncertain worker reply always stops inspection."""
    try:
        return _call(node, method, *args)
    except Exception as exc:
        if _worker_failure_unknown(exc):
            raise
        return None


def _live_boundaries(model, scope):
    components = _boundary_read(model, "component")
    tags = _actual_tags(components) if components is not None else []
    rows = []
    checked = False
    untyped_in_scope = False
    for component in tags or [None]:
        if component and scope.get("component", component) != component:
            continue
        parent = _call(model, "component", component) if component else model
        for tag in _actual_tags(_call(parent, "physics")):
            if scope.get("physics", tag) != tag:
                continue
            physics = _call(parent, "physics", tag)
            comp = component or _boundary_read(physics, "component")
            if comp is not None and not isinstance(comp, str):
                comp = _boundary_read(comp, "tag")
            geom = _boundary_read(physics, "geom")
            if geom is not None and not isinstance(geom, str):
                geom = _boundary_read(geom, "tag")
            base = dict(component=comp, physics=tag, geometry=geom)
            if all(base.get(k) == v for k, v in scope.items()):
                checked = True
            container = _boundary_read(physics, "feature")
            for ftag in _actual_tags(container if container is not None else physics):
                feature = _call(physics, "feature", ftag)
                raw_type = _boundary_read(feature, "getType")
                row = dict(base, tag=ftag, type=raw_type)
                selection = _boundary_read(feature, "selection")
                dim = _boundary_read(selection, "inputDimension")
                if dim is None:
                    dim = _boundary_read(selection, "dim")
                if dim is None:
                    dim = _boundary_read(feature, "dim")
                row["dimension"] = dim
                if not geom:
                    row["geometry"] = _boundary_read(selection, "geom") or _boundary_read(feature, "geom")
                if not all(row.get(k) == v for k, v in scope.items()):
                    continue
                checked = True
                if not isinstance(raw_type, str) or not raw_type.strip():
                    untyped_in_scope = True
                    continue
                if not _boundary_kind(row, allow_tag_fallback=False):
                    continue
                entities = _boundary_read(selection, "entities")
                if entities is None:
                    for d in ([dim] if dim is not None else [2, 1, 0]):
                        ids = _boundary_read(selection, "entities", d)
                        if ids is not None:
                            entities = ids
                            if len(ids) or dim is not None:
                                row["dimension"] = d
                                break
                if entities is None:
                    entities = _boundary_read(selection, "getIntArray", "entities")
                if entities is None:
                    entities = _boundary_read(selection, "getIntArray")
                if entities is None:
                    entities = _boundary_read(selection, "get")
                row["entities"] = entities
                rows.append(row)
    return rows, checked, untyped_in_scope


def _check_boundaries(finding, rows, checked, *, untyped_in_scope=False):
    rule = finding["rule"]
    conflict_rule = rule == "conflicting_temperature_boundaries"
    kinds = {"bc.temperature", "bc.temperature_inflow"} if conflict_rule else {rule}
    matches = [row for row in rows if _boundary_kind(row) in kinds]
    finding["features_checked"] = [row.get("tag", "bc") for row in matches]
    if not matches and not untyped_in_scope:
        finding["reason"] = "no_matching_features_in_scope"
        if checked and not conflict_rule:
            finding["status"] = STATUS_FAIL
        return

    owners = {}
    unreadable = False
    for row in matches:
        ids = row.get("entities")
        if row.get("read_error") or not isinstance(ids, (list, tuple)) or any(type(i) is not int or i < 0 for i in ids):
            unreadable = True
            continue
        if not ids:
            finding.update(status=STATUS_FAIL, reason="empty_selection")
            return
        component, geometry = row.get("component"), row.get("geometry")
        # Retain any partial namespace as well as the physics fallback.
        namespace = (component, geometry, None if component and geometry else row.get("physics"))
        for entity in set(ids):
            key = (*namespace, row.get("dimension"), entity)
            owners.setdefault(key, []).append(row.get("tag", "bc"))
    conflicts = {str(key): tags for key, tags in owners.items() if len(tags) > 1}
    if conflicts:
        finding.update(status=STATUS_FAIL, reason="conflicting_selections", conflicts=conflicts)
    elif untyped_in_scope:
        finding.update(status=STATUS_UNVERIFIED, reason="unavailable_feature_type")
    elif unreadable:
        finding.update(status=STATUS_UNVERIFIED, reason="unreadable_selection")
    else:
        finding["status"] = STATUS_PASS


def validate_boundary_conditions(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """validate.boundary_conditions: diagnose missing, conflicting, or unassigned boundary conditions."""
    arguments = _unpack_wrapped_arguments(arguments)

    rules = arguments.get("rules", [])
    if not rules:
        return {
            "status": STATUS_UNVERIFIED,
            "execution_status": STATUS_PASS,
            "numerical_verification_status": STATUS_NOT_APPLICABLE,
            "physical_validation_status": STATUS_UNVERIFIED,
            "rules_evaluated": [],
            "findings": [],
            "message": "No boundary condition rules requested",
        }

    findings: list[dict[str, Any]] = _physical_rule_coverage(rules)
    boundary_data = arguments.get("boundary_data") or arguments.get("model_data")

    scope = arguments.get("scope")
    if scope is None or scope in ("all", "model"):
        scope = {}
    elif isinstance(scope, str):
        scope = {"physics": scope}
    model, unavailable = _validation_model(worker, model_tag)
    try:
        if not isinstance(scope, Mapping) or len(_boundary_scope(scope)) != len(scope):
            raise ValueError("unsupported boundary scope")
        scope = _boundary_scope(scope)
        if any(value is None or value == "" for value in scope.values()):
            raise ValueError("empty boundary scope target")
        untyped_in_scope = False
        if model is not None:
            rows, checked, untyped_in_scope = _live_boundaries(model, scope)
        elif isinstance(boundary_data, Mapping):
            rows = []
            for feature in boundary_data.get("boundaries", []):
                row = {**feature, **_boundary_scope(boundary_data), **_boundary_scope(feature)}
                if all(row.get(k) == v for k, v in scope.items()):
                    rows.append(row)
            checked = bool(rows)
        else:
            rows, checked = [], False
        for finding in findings:
            if finding["rule"] in _BOUNDARY_RULES:
                _check_boundaries(finding, rows, checked, untyped_in_scope=untyped_in_scope)
                if model is None and not boundary_data:
                    finding["unavailable_reason"] = unavailable
    except Exception as exc:
        if _worker_failure_unknown(exc):
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN", "boundary inspection ended with an unknown execution state",
                stage="post_dispatch", details={"model_tag": model_tag, "cause_type": type(exc).__name__},
            ) from exc
        for finding in findings:
            if finding["status"] == STATUS_UNVERIFIED:
                finding.update(reason="boundary_inspection_unavailable", message=str(exc), features_checked=[])

    has_fail = any(f.get("status") == STATUS_FAIL for f in findings)
    uncovered = [f for f in findings if f["status"] == STATUS_NOT_COVERED]
    has_unverified = any(f["status"] == STATUS_UNVERIFIED for f in findings)
    if has_fail:
        status = STATUS_FAIL
    elif uncovered or has_unverified or not findings:
        status = STATUS_UNVERIFIED
    else:
        status = STATUS_PASS

    return {
        "status": status,
        "execution_status": STATUS_PASS,
        "numerical_verification_status": STATUS_NOT_APPLICABLE,
        "physical_validation_status": STATUS_UNVERIFIED,
        "rules_evaluated": [f["rule"] for f in findings if f["status"] != STATUS_NOT_COVERED],
        "findings": findings,
        **({"physical_rule_coverage": uncovered} if uncovered else {}),
    }


def validate_solution(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Report criteria.physical_rules independently of the numerical checks."""
    arguments = _unpack_wrapped_arguments(arguments)
    criteria = arguments.get("criteria")
    coverage = _physical_rule_coverage(criteria.get("physical_rules", [])) if isinstance(criteria, Mapping) else []
    result = _validate_solution_impl(worker, model_tag, arguments)
    if coverage:
        result["physical_rule_coverage"] = coverage
    if result.get("scope") == "EXTERNAL_DATA_ONLY":
        return {**result,
                "external_numerical_verification_status": result["numerical_verification_status"],
                "numerical_verification_status": STATUS_UNVERIFIED}
    return result


def _validate_solution_impl(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """validate.solution: verify solution existence, finite check, range, benchmark error."""

    solution = dict(arguments.get("solution") or {})
    if not solution and ("dataset" in arguments or "tag" in arguments):
        solution = {"dataset": arguments.get("dataset") or arguments.get("tag")}

    criteria = dict(arguments.get("criteria") or {})
    if arguments.get("oracle") is not None and "oracle" not in criteria:
        criteria["oracle"] = arguments["oracle"]
    if arguments.get("observations") is not None and "observations" not in criteria:
        criteria["observations"] = arguments["observations"]
    if arguments.get("values") is not None and "values" not in criteria:
        criteria["values"] = arguments["values"]
    if arguments.get("range") is not None and "range" not in criteria:
        criteria["range"] = arguments["range"]

    obs_ref = arguments.get("observation_ref") or criteria.get("observation_ref")
    scope = "EXTERNAL_DATA_ONLY"
    observation_origin = "CALLER_SUPPLIED"

    dataset_name = solution.get("dataset") or solution.get("tag")
    checks: dict[str, Any] = {}
    metrics: dict[str, Any] = {}
    oracle_results: dict[str, Any] = {}

    if obs_ref is not None:
        from ._observation_store import resolve_observation, numeric_values
        try:
            record, sample = resolve_observation(worker, model_tag, obs_ref)
            if any(k in criteria for k in ("values", "observations")):
                raise ExecutionContractError("OBSERVATION_OVERRIDE_REFUSED", "Caller cannot replace registered values")
            if dataset_name and dataset_name != record["dataset"]:
                raise ExecutionContractError("DATASET_MISMATCH", "Observation dataset differs from requested solution")
            if not dataset_name:
                dataset_name = record["dataset"]
            criteria["values"] = numeric_values(sample["values"])
            # Named oracle observations must identify exact registered array
            # entries; their numeric values never come from the caller.
            selectors = arguments.get("observation_selectors", {})
            if selectors:
                observations = {}
                for name, path in selectors.items():
                    value = sample["values"]
                    for index in path:
                        if type(index) is not int or index < 0:
                            raise ValueError("invalid observation index")
                        value = value[index]
                    observations[name] = float(value)
                criteria["observations"] = observations
            observation_origin = "REGISTERED_W17"
            scope = "MODEL_VALIDATED"
        except (ExecutionContractError, ValueError, KeyError, TypeError, IndexError) as exc:
            _raise_worker_unknown(exc)
            return {"status": STATUS_FAIL, "execution_status": STATUS_PASS,
                    "numerical_verification_status": STATUS_FAIL,
                    "physical_validation_status": STATUS_UNVERIFIED,
                    "scope": getattr(exc, "code", "INVALID_REF"), "model_validated": False,
                    "solution": solution, "checks": {"observation_ref_valid": False},
                    "metrics": {}, "oracle_results": {}, "message": str(exc)}

    if not solution and not criteria:
        return {
            "status": STATUS_FAIL,
            "execution_status": STATUS_PASS,
            "numerical_verification_status": STATUS_FAIL,
            "physical_validation_status": STATUS_UNVERIFIED,
            "scope": scope,
            "model_validated": False,
            "solution": {},
            "checks": {},
            "metrics": {},
            "oracle_results": {},
            "message": "Empty solution specification and criteria",
        }

    passed = True

    if dataset_name:
        try:
            client = getattr(worker, "client", lambda: worker)()
            if client is None:
                raise ValueError("model client is unavailable")
            model = _call(client, "model", model_tag)
            res_node = _call(model, "result")
            dsets = _actual_tags(_call(res_node, "dataset"))
        except Exception as exc:
            _raise_worker_unknown(exc)
            checks["dataset_exists"] = STATUS_UNVERIFIED
        else:
            if dataset_name not in dsets:
                return {
                    "status": STATUS_FAIL,
                    "execution_status": STATUS_PASS,
                    "numerical_verification_status": STATUS_FAIL,
                    "physical_validation_status": STATUS_UNVERIFIED,
                    "observation_origin": observation_origin,
                    "scope": scope,
                    "model_validated": False,
                    "solution": solution,
                    "checks": {"dataset_exists": False},
                    "metrics": {},
                    "oracle_results": {},
                    "message": f"Dataset '{dataset_name}' does not exist in model. Available: {dsets}",
                }
            checks["dataset_exists"] = True

        if checks["dataset_exists"] == STATUS_UNVERIFIED and scope == "MODEL_VALIDATED":
            return {
                "status": STATUS_INCOMPLETE,
                "execution_status": STATUS_PASS,
                "numerical_verification_status": STATUS_UNVERIFIED,
                "physical_validation_status": STATUS_UNVERIFIED,
                "observation_origin": observation_origin,
                "scope": "REGISTERED_OBSERVATION_UNVERIFIED",
                "model_validated": False,
                "solution": solution,
                "checks": checks,
                "metrics": {},
                "oracle_results": {},
                "message": "The registered observation's dataset could not be verified",
            }

        if scope == "MODEL_VALIDATED":
            from ._g3_results import _resolve_dataset_binding
            binding = _resolve_dataset_binding(model, dataset_name, requested_solution=record["solution"])
            if (not isinstance(binding, Mapping) or binding.get("binding_complete") is not True
                    or binding.get("solution") != record["solution"]):
                checks["dataset_binding"] = STATUS_UNVERIFIED
                return {
                    "status": STATUS_INCOMPLETE,
                    "execution_status": STATUS_PASS,
                    "numerical_verification_status": STATUS_UNVERIFIED,
                    "physical_validation_status": STATUS_UNVERIFIED,
                    "observation_origin": observation_origin,
                    "scope": "REGISTERED_OBSERVATION_UNVERIFIED",
                    "model_validated": False,
                    "solution": solution,
                    "checks": checks,
                    "metrics": {},
                    "oracle_results": {},
                    "message": "The registered observation's dataset binding to its solution could not be verified",
                }
            checks["dataset_binding"] = True

    values = criteria.get("values", [])
    if values and isinstance(values, Sequence):
        is_finite = finite_check(values)
        checks["finite"] = is_finite
        if not is_finite:
            passed = False

        if is_finite and values:
            try:
                metrics["statistics"] = weighted_statistics(values, [1.0] * len(values))
            except Exception:
                pass

    if "range" in criteria:
        bounds = criteria["range"]
        try:
            if not isinstance(bounds, (list, tuple)) or len(bounds) != 2 or not values:
                raise ValueError("range requires two bounds and numeric values")
            min_v, max_v = map(float, bounds)
            if not math.isfinite(min_v) or not math.isfinite(max_v) or min_v > max_v:
                raise ValueError("range bounds must be finite and ordered")
            in_range = range_check(values, min_v, max_v)
        except (TypeError, ValueError, OverflowError):
            in_range = False
            checks["range_error"] = "range requires two finite, ordered bounds and numeric values"
        checks["range"] = in_range
        if not in_range:
            passed = False

    oracle_name = criteria.get("oracle")
    if oracle_name:
        registered_oracles = {
            "steady_state_copper_block": create_steady_state_oracle,
            "transient_diffusion": create_transient_oracle,
            "transient_sine_diffusion": lambda: create_transient_oracle(name="transient_sine_diffusion"),
        }
        if oracle_name not in registered_oracles:
            passed = False
            checks["oracle_registered"] = False
            return {
                "status": STATUS_FAIL,
                "execution_status": STATUS_PASS,
                "numerical_verification_status": STATUS_FAIL,
                "physical_validation_status": STATUS_UNVERIFIED,
                "scope": scope,
                "model_validated": False,
                "solution": solution,
                "checks": checks,
                "metrics": metrics,
                "oracle_results": {},
                "message": f"Unknown or unregistered oracle '{oracle_name}'",
            }

        oracle = registered_oracles[oracle_name]()
        obs = criteria.get("observations", {})
        required = oracle.required_observations
        provided_keys = set(obs.keys())
        missing_keys = required - provided_keys

        if missing_keys:
            passed = False
            checks["required_observations_complete"] = False
            return {
                "status": STATUS_FAIL,
                "execution_status": STATUS_PASS,
                "numerical_verification_status": STATUS_FAIL,
                "physical_validation_status": STATUS_UNVERIFIED,
                "scope": scope,
                "model_validated": False,
                "solution": solution,
                "checks": {"required_observations_complete": False, "missing": sorted(missing_keys)},
                "metrics": metrics,
                "oracle_results": {k: {"status": STATUS_FAIL, "error": float("inf"), "reason": "Missing required observation"} for k in missing_keys},
                "message": f"Missing required observations for oracle '{oracle_name}': {sorted(missing_keys)}",
            }

        checks["required_observations_complete"] = True
        for k, v in obs.items():
            status, err = oracle.check_observation(k, v)
            oracle_results[k] = {"status": status, "error": err}
            if status != STATUS_PASS:
                passed = False

    if not values and not oracle_name:
        passed = False

    model_validated = (passed and scope == "MODEL_VALIDATED")

    result = {
        "status": STATUS_PASS if passed else STATUS_FAIL,
        "execution_status": STATUS_PASS,
        "numerical_verification_status": STATUS_PASS if passed else STATUS_FAIL,
        "physical_validation_status": STATUS_UNVERIFIED,
        "observation_origin": observation_origin,
        "scope": scope,
        "model_validated": model_validated,
        "solution": solution,
        "checks": checks,
        "metrics": metrics,
        "oracle_results": oracle_results,
    }

    if scope == "MODEL_VALIDATED" and oracle_name in {"transient_diffusion", "transient_sine_diffusion"}:
        from ._convergence_store import register_case
        try:
            result['convergence_ref'] = register_case(worker,model_tag,obs_ref,oracle_name,oracle_results)
        except Exception as exc:
            _raise_worker_unknown(exc)
            result['convergence_record_status'] = 'UNAVAILABLE'
            result['convergence_record_error'] = str(exc)
    return result


def validate_conservation(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Evaluate caller data without presenting it as a bound model observation."""
    result = _validate_conservation_external(worker, model_tag, arguments)
    return {
        **result,
        "scope": "EXTERNAL_DATA_ONLY",
        "model_validated": False,
        "external_numerical_verification_status": result["numerical_verification_status"],
        "numerical_verification_status": STATUS_UNVERIFIED,
    }


def _validate_conservation_external(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """validate.conservation: energy, mass, or flux conservation residual validation."""
    arguments = _unpack_wrapped_arguments(arguments)

    definition = dict(arguments.get("definition") or {})
    if not definition:
        definition = {k: v for k, v in arguments.items() if k != "definition"}

    has_terms = any(k in definition for k in ("inflow", "outflow", "power", "source_term", "source_rate", "storage_rate"))
    if not definition or not has_terms:
        return {
            "status": STATUS_FAIL,
            "execution_status": STATUS_PASS,
            "numerical_verification_status": STATUS_FAIL,
            "physical_validation_status": STATUS_UNVERIFIED,
            "passed": False,
            "residual": float("inf"),
            "message": "Empty or missing conservation definition; actual inflow/outflow/power measurements required",
        }

    try:
        inflow = float(definition.get("inflow", 0.0))
        outflow = float(definition.get("outflow", 0.0))
        storage_rate = float(definition.get("storage_rate", 0.0))

        if "source_term" in definition or "source_rate" in definition:
            source_term = float(definition.get("source_term", definition.get("source_rate", 0.0)))
        elif "power" in definition:
            source_term = float(definition["power"])
        else:
            source_term = 0.0

        tolerance = float(definition.get("tolerance", 0.01))
    except (ValueError, TypeError) as exc:
        return {
            "status": STATUS_FAIL,
            "execution_status": STATUS_PASS,
            "numerical_verification_status": STATUS_FAIL,
            "physical_validation_status": STATUS_UNVERIFIED,
            "residual": float("inf"),
            "passed": False,
            "message": f"Invalid numerical value in conservation definition: {exc}",
        }

    if any(not math.isfinite(x) for x in (inflow, outflow, storage_rate, source_term, tolerance)):
        return {
            "status": STATUS_FAIL,
            "execution_status": STATUS_PASS,
            "numerical_verification_status": STATUS_FAIL,
            "physical_validation_status": STATUS_UNVERIFIED,
            "residual": float("inf"),
            "passed": False,
            "message": "Non-finite term (NaN/Inf) encountered in conservation check",
        }

    if tolerance <= 0:
        return {
            "status": STATUS_FAIL,
            "execution_status": STATUS_PASS,
            "numerical_verification_status": STATUS_FAIL,
            "physical_validation_status": STATUS_UNVERIFIED,
            "residual": float("inf"),
            "passed": False,
            "message": f"Non-positive tolerance {tolerance} is invalid for conservation check",
        }

    norm_candidate = definition.get("normalization")
    if norm_candidate is not None:
        normalization = float(norm_candidate)
    else:
        flux_sum = abs(inflow) + abs(outflow) + abs(source_term) + abs(storage_rate)
        normalization = flux_sum if flux_sum > 0 else 1.0

    if abs(normalization) < 1e-12:
        return {
            "status": STATUS_FAIL,
            "execution_status": STATUS_PASS,
            "numerical_verification_status": STATUS_FAIL,
            "physical_validation_status": STATUS_UNVERIFIED,
            "residual": float("inf"),
            "passed": False,
            "message": "Near-zero normalization denominator for conservation residual",
        }

    imbalance = abs((inflow + source_term) - (outflow + storage_rate))
    res = imbalance / abs(normalization)
    passed = (res <= tolerance)

    return {
        "status": STATUS_PASS if passed else STATUS_FAIL,
        "execution_status": STATUS_PASS,
        "numerical_verification_status": STATUS_PASS if passed else STATUS_FAIL,
        "physical_validation_status": STATUS_UNVERIFIED,
        "inflow": inflow,
        "outflow": outflow,
        "storage_rate": storage_rate,
        "source_term": source_term,
        "normalization": normalization,
        "residual": res,
        "tolerance": tolerance,
        "passed": passed,
    }


def validate_convergence(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """validate.convergence: mesh, time-step, or domain sensitivity convergence study."""
    arguments = _unpack_wrapped_arguments(arguments)
    cases = arguments.get("cases") or []
    metrics = arguments.get("metrics") or []
    criteria = arguments.get("criteria") or {}

    registered = bool(cases and any(isinstance(c,dict) and 'convergence_id' in c for c in cases))
    if registered:
        from ._convergence_store import resolve_cases
        try:
            records = resolve_cases(worker,cases,model_tag=model_tag)
            cases = [dict(record,level=i+1) for i,record in enumerate(records)]
        except ExecutionContractError as exc:
            _raise_worker_unknown(exc)
            return {'status':STATUS_FAIL,'execution_status':STATUS_PASS,
                    'numerical_verification_status':STATUS_FAIL,'physical_validation_status':STATUS_UNVERIFIED,
                    'scope':exc.code,'message':str(exc),'model_validated':False}

    study = ConvergenceStudy(criteria=criteria)
    for c in cases:
        if isinstance(c, dict):
            step = ConvergenceStep(
                level=int(c.get("level", 1)),
                mesh_size_metric=float(c.get("mesh_size_metric", c.get("mesh_size", 1.0))),
                tolerance=float(c.get("tolerance", 1e-3)),
                time_step=float(c.get("time_step", c.get("dt", 0.01))),
                error=float(c.get("error", 0.1)),
                resources=c.get("resources", {}),
            )
            study.add_step(step)

    analysis = study.analyze_trend()
    trend_status = analysis.get("status", STATUS_UNVERIFIED)

    return {
        "status": trend_status if registered else STATUS_FAIL,
        "execution_status": STATUS_PASS,
        "numerical_verification_status": trend_status if registered else STATUS_UNVERIFIED,
        "physical_validation_status": STATUS_UNVERIFIED,
        "scope": "REGISTERED_NATIVE_REFINEMENT" if registered else "EXTERNAL_DATA_ONLY",
        "model_validated": registered and trend_status == STATUS_PASS,
        "cases_count": len(cases),
        "analysis": analysis,
        "registered_cases": cases if registered else [],
        "metrics": metrics,
    }


def validate_report(worker: Any, model_tag: str, arguments: Mapping[str, Any], *,
                    _report_publisher: Callable[..., Any] | None = None) -> dict[str, Any]:
    """validate.report: aggregate validation results and generate JSON and Markdown reports."""
    arguments = _unpack_wrapped_arguments(arguments)

    requested_destination = arguments.get("destination")
    if requested_destination and not callable(_report_publisher):
        raise ExecutionContractError("MANAGED_CONTEXT_REQUIRED", "report publication requires a backend-owned project capability",
                                     stage="validation")
    # Only the backend-owned publisher may write; the request names no root.
    raw_overwrite = arguments.get("overwrite", False)
    if isinstance(raw_overwrite, str):
        lowered = raw_overwrite.strip().lower()
        if lowered in ("true", "1", "yes"):
            overwrite = True
        elif lowered in ("false", "0", "no"):
            overwrite = False
        else:
            raise ValueError(f"Invalid boolean string for overwrite: {raw_overwrite!r}")
    elif isinstance(raw_overwrite, bool):
        overwrite = raw_overwrite
    elif raw_overwrite is None:
        overwrite = False
    else:
        raise ValueError(f"overwrite must be boolean, got {type(raw_overwrite).__name__}")

    data = arguments.get("data") or {}
    if not isinstance(data, dict) and isinstance(data, Mapping):
        data = dict(data)
    elif not isinstance(data, dict):
        data = {}

    source_id = data.get("source_identity", "g3_8_pinned")
    runtime_ver = data.get("runtime_version", "UNKNOWN")
    dataset_ref = data.get("dataset_ref", "dset1")
    rule_ver = data.get("rule_version", "W20.2")

    evidence_content = json.dumps(data, sort_keys=True)
    evidence_hash = hashlib.sha256(evidence_content.encode("utf-8")).hexdigest()

    caller_status_claims: dict[str, Any] = {}
    profile = data.get("profile")
    coverage = _physical_rule_coverage(profile.get("physical_rules", [])) if isinstance(profile, Mapping) else []
    requested = dict.fromkeys(row["rule"] for row in coverage)

    def collect_status_claims(value: Any, path: str = "$") -> None:
        if isinstance(value, Mapping):
            # Child validation results are caller data here. Reuse names only.
            rows = value.get("physical_rule_coverage")
            if isinstance(rows, list):
                for row in rows:
                    name = row.get("rule") if isinstance(row, Mapping) else None
                    if isinstance(name, str) and name.strip():
                        requested[name] = None
            for key in ("status", "numerical_verification_status", "physical_validation_status"):
                if key in value:
                    caller_status_claims[f"{path}.{key}"] = value[key]
            for key, child in value.items():
                collect_status_claims(child, f"{path}.{key}")
        elif isinstance(value, (list, tuple)):
            for index, child in enumerate(value):
                collect_status_claims(child, f"{path}[{index}]")

    collect_status_claims(data)

    child_statuses = []
    if "status" in data:
        child_statuses.append(data["status"])
    if "numerical_verification_status" in data:
        child_statuses.append(data["numerical_verification_status"])

    err_tol = data.get("error_tolerance_data") or {}
    if isinstance(err_tol, dict):
        if "numerical_verification_status" in err_tol:
            child_statuses.append(err_tol["numerical_verification_status"])
        if "status" in err_tol:
            child_statuses.append(err_tol["status"])

    for k, v in data.items():
        if isinstance(v, dict):
            if "status" in v:
                child_statuses.append(v["status"])
            if "numerical_verification_status" in v:
                child_statuses.append(v["numerical_verification_status"])

    if any(s == STATUS_FAIL for s in child_statuses):
        overall_status = STATUS_FAIL
        exec_status = STATUS_PASS
        num_status = STATUS_FAIL
    elif any(s == STATUS_ERROR for s in child_statuses):
        overall_status = STATUS_ERROR
        exec_status = STATUS_ERROR
        num_status = STATUS_ERROR
    elif any(s == STATUS_BLOCKED for s in child_statuses):
        overall_status = STATUS_BLOCKED
        exec_status = STATUS_BLOCKED
        num_status = STATUS_BLOCKED
    elif any(s == STATUS_UNSUPPORTED for s in child_statuses):
        overall_status = STATUS_UNSUPPORTED
        exec_status = STATUS_PASS
        num_status = STATUS_UNSUPPORTED
    elif any(s in (STATUS_UNKNOWN, "UNKNOWN") for s in child_statuses):
        overall_status = STATUS_INCOMPLETE
        exec_status = STATUS_PASS
        num_status = STATUS_UNVERIFIED
    elif any(s == STATUS_UNVERIFIED for s in child_statuses) or not child_statuses:
        # Report construction completed, while the supplied validation evidence
        # remains unverified. Keep that numerical state separate from operation
        # classification, where INCOMPLETE is a known successful outcome.
        overall_status = STATUS_INCOMPLETE
        exec_status = STATUS_PASS
        num_status = STATUS_UNVERIFIED
    elif all(s == STATUS_PASS for s in child_statuses):
        overall_status = STATUS_INCOMPLETE
        exec_status = STATUS_PASS
        num_status = STATUS_UNVERIFIED
    else:
        overall_status = STATUS_UNVERIFIED
        exec_status = STATUS_PASS
        num_status = STATUS_UNVERIFIED

    report = ValidationReport(
        source_identity=source_id,
        runtime_version=runtime_ver,
        model_ref=model_tag,
        dataset_ref=dataset_ref,
        rule_version=rule_ver,
        input_assumptions=data.get("input_assumptions", {}),
        frozen_expectations=data.get("frozen_expectations", {}),
        raw_observations=data.get("raw_observations", {}),
        error_tolerance_data=err_tol,
        coverage_exclusions=data.get("coverage_exclusions", {}),
        warnings=data.get("warnings", []),
        evidence_hash=evidence_hash,
        input_assumption_sensitivity=data.get("input_assumption_sensitivity"),
        caller_status_claims=caller_status_claims,
        physical_rule_coverage=_physical_rule_coverage(list(requested)),
    )

    report_json = report.to_json()
    report_md = report.to_markdown()

    publication = None
    if requested_destination and callable(_report_publisher):
        publication = _report_publisher(requested_destination, overwrite, report_json, report_md)

    res = {
        "status": overall_status,
        "execution_status": exec_status,
        "numerical_verification_status": num_status,
        "physical_validation_status": STATUS_UNVERIFIED,
        "scope": "CALLER_SUPPLIED_DATA_ONLY",
        "model_validated": False,
        "report_summary": {
            "source_identity": source_id,
            "runtime_version": runtime_ver,
            "rule_version": rule_ver,
            "evidence_hash": evidence_hash,
        },
        "report_markdown": report_md,
        "report_json": report_json,
    }
    if report.physical_rule_coverage:
        res["physical_rule_coverage"] = report.physical_rule_coverage
    if publication is not None:
        res["publication"] = publication
    return res


OPERATIONS: dict[str, Callable[[Any, str, dict], dict]] = {
    "validate.preflight": validate_preflight,
    "validate.structure": validate_structure,
    "validate.expressions": validate_expressions,
    "validate.boundary_conditions": validate_boundary_conditions,
    "validate.solution": validate_solution,
    "validate.conservation": validate_conservation,
    "validate.convergence": validate_convergence,
    "validate.report": validate_report,
}
