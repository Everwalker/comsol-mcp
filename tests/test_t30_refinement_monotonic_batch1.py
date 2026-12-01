"""T30 regression coverage for ordered convergence refinement checks.

All registered-path cases are synthetic records returned by a stub resolver;
these tests do not open historical state, a Worker, or COMSOL.
"""

import math

import pytest

from comsol_mcp._g3_w20_validation import (
    ConvergenceStep,
    ConvergenceStudy,
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_UNVERIFIED,
    validate_convergence,
)


AXES = ("mesh_size_metric", "time_step", "tolerance")


def _study(rows):
    study = ConvergenceStudy()
    for level, row in enumerate(rows, 1):
        study.add_step(
            ConvergenceStep(
                level=level,
                mesh_size_metric=row["mesh_size_metric"],
                time_step=row["time_step"],
                tolerance=row["tolerance"],
                error=row["error"],
                resources={},
            )
        )
    return study


def _rows(values, *, errors=(0.5, 0.2, 0.1)):
    rows = []
    for index in range(3):
        row = {
            "mesh_size_metric": 1.0,
            "time_step": 1.0,
            "tolerance": 1.0,
            "error": errors[index],
        }
        for axis, axis_values in values.items():
            row[axis] = axis_values[index]
        rows.append(row)
    return rows


def _external_result(rows):
    return validate_convergence(None, "synthetic-model", {"cases": rows})


def _registered_result(monkeypatch, rows):
    from comsol_mcp import _convergence_store

    monkeypatch.setattr(
        _convergence_store,
        "resolve_cases",
        lambda _worker, _refs, *, model_tag=None: rows,
    )
    refs = [{"convergence_id": f"synthetic-{index}"} for index in range(3)]
    return validate_convergence(None, "synthetic-model", {"cases": refs})


@pytest.mark.parametrize("axis", AXES)
def test_each_single_refinement_axis_can_support_a_monotonic_study(axis):
    result = _study(_rows({axis: (1.0, 0.5, 0.25)})).analyze_trend()

    assert result["status"] == STATUS_PASS
    assert result["trend"] == "monotonic"


def test_mixed_refinement_accepts_repeated_individual_axis_values_when_each_step_refines():
    # Each full tuple differs and each transition strictly refines at least
    # one axis, although every individual axis has a repeated value.
    rows = _rows(
        {
            "mesh_size_metric": (1.0, 1.0, 0.5),
            "time_step": (1.0, 0.5, 0.5),
            "tolerance": (1.0, 1.0, 0.5),
        }
    )

    result = _study(rows).analyze_trend()

    assert result["status"] == STATUS_PASS
    assert result["trend"] == "monotonic"


@pytest.mark.parametrize("axis", AXES)
def test_each_axis_reversal_fails_even_when_error_keeps_falling(axis):
    result = _study(_rows({axis: (1.0, 0.5, 0.75)})).analyze_trend()

    assert result["status"] == STATUS_FAIL
    assert result["trend"] == "refinement_reversal"


@pytest.mark.parametrize("mesh", [(1.0, 0.5, 1.0), (1.0, 1.0, 0.5)])
def test_duplicate_parameter_tuple_is_static_parameter(mesh):
    result = _study(_rows({"mesh_size_metric": mesh})).analyze_trend()

    assert result["status"] == STATUS_FAIL
    assert result["trend"] == "static_parameter"


def test_wholly_coarsening_control_preserves_not_refined_result():
    result = _study(
        _rows(
            {
                "mesh_size_metric": (1.0, 2.0, 3.0),
                "time_step": (1.0, 2.0, 3.0),
                "tolerance": (1.0, 2.0, 3.0),
            }
        )
    ).analyze_trend()

    assert result["status"] == STATUS_FAIL
    assert result["trend"] == "not_refined"


@pytest.mark.parametrize(
    ("axis", "bad_value"),
    [
        ("mesh_size_metric", math.nan),
        ("time_step", math.inf),
        ("tolerance", -math.inf),
        ("error", math.nan),
    ],
)
def test_non_finite_direct_parameters_fail_closed(axis, bad_value):
    rows = _rows({})
    rows[1][axis] = bad_value

    result = _study(rows).analyze_trend()

    assert result["status"] == STATUS_FAIL
    assert result["trend"] == "non_finite"


def test_direct_study_sorts_levels_before_checking_refinement():
    study = _study(_rows({"mesh_size_metric": (1.0, 0.5, 0.25)}))
    study.steps[:] = [study.steps[2], study.steps[0], study.steps[1]]

    assert study.analyze_trend()["status"] == STATUS_PASS


def test_external_validate_convergence_preserves_numeric_string_levels():
    rows = _rows({"mesh_size_metric": (1.0, 0.5, 0.25)})
    for index, row in enumerate(rows, 1):
        row["level"] = str(index)

    assert _external_result(rows)["analysis"]["status"] == STATUS_PASS


def test_external_validate_convergence_keeps_caller_data_unverified_and_reports_reversal():
    result = _external_result(
        _rows({"time_step": (1.0, 0.5, 0.75)})
    )

    assert result["scope"] == "EXTERNAL_DATA_ONLY"
    assert result["status"] == STATUS_FAIL
    assert result["numerical_verification_status"] == STATUS_UNVERIFIED
    assert result["model_validated"] is False
    assert result["analysis"]["trend"] == "refinement_reversal"


def test_registered_validate_convergence_accepts_mixed_mesh_and_tolerance_refinement(monkeypatch):
    rows = _rows(
        {
            "mesh_size_metric": (1.0, 0.5, 0.5),
            "tolerance": (1e-3, 1e-3, 5e-4),
        }
    )

    result = _registered_result(monkeypatch, rows)

    assert result["scope"] == "REGISTERED_NATIVE_REFINEMENT"
    assert result["numerical_verification_status"] == STATUS_PASS
    assert result["model_validated"] is True


@pytest.mark.parametrize("axis", AXES)
def test_registered_validate_convergence_accepts_single_axis_refinement(monkeypatch, axis):
    result = _registered_result(
        monkeypatch,
        _rows({axis: (1.0, 0.5, 0.25)}),
    )

    assert result["numerical_verification_status"] == STATUS_PASS
    assert result["model_validated"] is True


@pytest.mark.parametrize("axis", AXES)
def test_registered_validate_convergence_rejects_axis_reversal(monkeypatch, axis):
    result = _registered_result(
        monkeypatch,
        _rows({axis: (1.0, 0.5, 0.75)}),
    )

    assert result["numerical_verification_status"] == STATUS_FAIL
    assert result["model_validated"] is False
    assert result["analysis"]["trend"] == "refinement_reversal"


@pytest.mark.parametrize("mesh", [(1.0, 0.5, 1.0), (1.0, 1.0, 0.5)])
def test_registered_validate_convergence_rejects_repeated_parameter_tuple(monkeypatch, mesh):
    result = _registered_result(
        monkeypatch,
        _rows({"mesh_size_metric": mesh}),
    )

    assert result["numerical_verification_status"] == STATUS_FAIL
    assert result["model_validated"] is False
    assert result["analysis"]["trend"] == "static_parameter"


@pytest.mark.parametrize("field", ("mesh_size_metric", "tolerance", "error"))
def test_registered_validate_convergence_fails_closed_on_non_finite_parameters(monkeypatch, field):
    rows = _rows({})
    rows[1][field] = math.inf

    result = _registered_result(monkeypatch, rows)

    assert result["numerical_verification_status"] == STATUS_FAIL
    assert result["model_validated"] is False
    assert result["analysis"]["trend"] == "non_finite"


def test_external_validate_convergence_fails_closed_on_non_finite_mesh():
    rows = _rows({})
    rows[1]["mesh_size_metric"] = math.nan

    result = _external_result(rows)

    assert result["scope"] == "EXTERNAL_DATA_ONLY"
    assert result["numerical_verification_status"] == STATUS_UNVERIFIED
    assert result["model_validated"] is False
    assert result["analysis"]["trend"] == "non_finite"
