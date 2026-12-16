"""Exercise registered catalog actions offline using the existing Java doubles."""

import hashlib

import pytest

from comsol_mcp import _g3_definition_validation as definitions
from comsol_mcp import _g3_model_domains as domains
from comsol_mcp._execution_contract import ExecutionContractError, PreWriteRefusal
from tests import test_g3_definition_validation as dv
from tests import test_g3_model_domains as md


def test_function_validate_domain_and_refusals(monkeypatch):
    validate = definitions.OPERATIONS["function.validate"]
    dv._patch_function_reader(monkeypatch)
    model = dv._FunctionModel()
    worker = dv._Worker(model)
    domain = {"lower": 0, "upper": 1, "unit": "m"}
    args = {"path": dv._function_path(), "checks": {"domain": domain}}
    result = validate(worker, "m", args)
    assert result["checks"][0]["status"] == "PASS"
    domain["upper"] = 0
    with pytest.raises(ExecutionContractError, match="below upper"):
        validate(worker, "m", args)
    domain["upper"] = 1
    monkeypatch.setattr(definitions._w13, "_function_evaluate_arity", lambda *_: 2)
    with pytest.raises(PreWriteRefusal, match="one-dimensional"):
        validate(worker, "m", args)
    monkeypatch.setattr(model.func("interp1"), "getType", lambda: "Analytic")
    with pytest.raises(PreWriteRefusal, match="Analytic"):
        validate(worker, "m", args)


def test_selection_rebind_rechecks_geometry_after_preview(monkeypatch):
    rebind = definitions.OPERATIONS["selection.rebind"]
    selection = dv._SpatialSelectionNode()
    worker = dv._Worker(dv._Model(dv._Component(selection_node=selection)))
    preview = rebind(worker, "m", dv._selection_args())
    assert preview["preview"] and not preview["write_performed"]
    assert preview["requested_semantics"]["properties"]["xmax"] == 1
    monkeypatch.setattr(selection, "geom", lambda: "geom2")
    with pytest.raises(ExecutionContractError) as error:
        rebind(worker, "m", dv._selection_args(preview=False))
    assert error.value.code == "API_UNSUPPORTED"
    assert selection.set_calls == []


def test_mapping_validate_requires_bound_samples(monkeypatch):
    validate = definitions.OPERATIONS["definition.mapping_validate"]
    dv._patch_coupling_properties(monkeypatch)
    monkeypatch.setattr("comsol_mcp._g3_results.result_at_points",
                        lambda worker, tag, args: dv._operator_response(args))
    worker = dv._Worker(dv._Model())
    evaluation = dv._evaluation()
    result = validate(worker, "m", dv._mapping_args(evaluation=evaluation))
    assert result["status"] == "SAMPLED"
    assert result["checks"]["sampled_operator_values_match"] == "PASS"
    assert result["checks"]["source_mesh_coverage"] == "UNVERIFIED"
    del evaluation["solution"]["inner"]
    with pytest.raises(ExecutionContractError) as error:
        validate(worker, "m", dv._mapping_args(evaluation=evaluation))
    assert error.value.code == "INVALID_REQUEST"


@pytest.fixture
def managed_context(monkeypatch, tmp_path):
    monkeypatch.setattr(domains, "_managed_model", lambda *_: (object(), md.MODEL_REF, object()))
    return md._context(tmp_path)


def test_geometry_repair_refuses_duplicate_without_rerunning(monkeypatch, managed_context):
    repair = domains.OPERATIONS["geometry.repair"]
    geom = md._Geometry()
    create = geom.features.create

    def create_feature(tag, kind):
        node = create(tag, kind)
        node.values["repairtol"] = 0.01
        node.value_types["repairtol"] = "Double"
        return node

    monkeypatch.setattr(geom.features, "create", create_feature)
    monkeypatch.setattr(domains, "resolve_path", lambda *a, **kw: (md.COMP_GEOM_PATH, geom))
    monkeypatch.setattr(domains, "_verify_owned_checkpoint_branch", lambda *_: {"checkpoint_sha256": "a" * 64})
    args = md._args(managed_context, geometry=md.COMP_GEOM_PATH, plan={
        "tag": "rep1", "input_objects": ["cyl1"], "properties": {"repairtol": 0.02}})
    worker = md._Worker()
    result = repair(worker, "m", args)
    assert result["status"] == "APPLIED"
    assert result["applied"][0]["selection_readback"] == ["cyl1"]
    assert result["applied"][1]["readback"] == pytest.approx(0.02)
    with pytest.raises(PreWriteRefusal) as error:
        repair(worker, "m", args)
    assert error.value.code == "TAG_CONFLICT"
    assert geom.run_count == 1


def test_mesh_export_checks_element_count_and_bytes(monkeypatch, tmp_path, managed_context):
    export = domains.OPERATIONS["mesh.export"]
    mesh = md._Mesh()
    monkeypatch.setattr(domains, "_mesh_path_context",
                        lambda *a, **kw: (md.COMP_MESH_PATH, mesh, "comp1", "mesh1"))
    md._patch_export_helpers(monkeypatch, tmp_path)
    args = md._args(managed_context, path=md.COMP_MESH_PATH,
                    format="mphtxt", destination="exports/grid.mphtxt")
    worker = md._Worker()
    result = export(worker, "m", args)
    assert result["status"] == "APPLIED"
    assert result["file"]["sha256"] == hashlib.sha256(b"synthetic mesh export").hexdigest()
    mesh.count = 0
    with pytest.raises(PreWriteRefusal) as error:
        export(worker, "m", args)
    assert error.value.code == "MESH_EMPTY"
