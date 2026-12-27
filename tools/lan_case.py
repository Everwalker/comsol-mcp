"""Public MCP thermal benchmark. Start with model.create(dimension=2)."""
from math import isfinite
from uuid import uuid4


def _path(*pairs):
    return {"segments": [{"collection": c, "tag": t} for c, t in pairs]}


_COMP = ("component", "comp1")
_STUDY = _path(("study", "std1"))
_TOL_K = 0.1  # 0.1% of the imposed temperature difference


def _temperature(call, kelvin):
    rows = call("parameter.get", {"names": ["Thot"], "evaluate": True})["parameters"]
    row, = rows
    value = row["evaluated"]
    if (row["name"] != "Thot" or row["expression"] != f"{kelvin}[K]"
            or row.get("evaluate_errors") or row.get("unit_error")
            or value["kind"] != "float64" or value["shape"] != [] or value["data"] != kelvin):
        raise ValueError(f"Thot readback differs from {kelvin} K")
    return row


def build(call):
    """Unit square, constant conductivity, insulated horizontal edges."""
    parameters = []
    for kelvin in (350, 400):
        call("parameter.set", {"parameters": [{"name": "Thot", "expression": f"{kelvin}[K]"}]})
        parameters.append(_temperature(call, kelvin))

    geom = _path(_COMP, ("geom", "geom1"))
    call("geometry.feature_create", {"parent": geom, "tag": "r1", "type_id": "Rectangle",
                                     "properties": {"size": [1.0, 1.0]}})
    call("geometry.build", {"geometry": geom})
    mesh = setup_physics(call)
    return {"parameters": parameters, "mesh": mesh}


def setup_physics(call):
    call("material.create", {"component": "comp1", "tag": "mat1", "type_id": "Common"})
    k = "10[W/(m*K)]"
    call("material.set_properties", {
        "path": _path(_COMP, ("material", "mat1")), "group": "def",
        "properties": {"density": "7850[kg/m^3]", "heatcapacity": "475[J/(kg*K)]",
                       "thermalconductivity": [[k, "0", "0"], ["0", k, "0"], ["0", "0", k]]}})
    domain = {"component": "comp1", "geometry": "geom1"}
    call("physics.create", {**domain, "tag": "ht", "type_id": "HeatTransfer"})
    ht = ("physics", "ht")
    for tag, edge, temperature in (("temp1", 1, "300[K]"), ("temp2", 4, "Thot")):
        call("physics.feature_create", {"parent": _path(_COMP, ht), "tag": tag,
                                        "type_id": "TemperatureBoundary", "entity_dimension": 1,
                                        "properties": {"T0": temperature}})
        call("physics.selection_set", {
            "path": _path(_COMP, ht, ("feature", tag)),
            "selection": {**domain, "kind": "explicit", "entity_dimension": 1, "entities": [edge]}})
    call("mesh.create", {**domain, "tag": "mesh1", "mode": "physics_controlled"})
    mesh = call("mesh.build", {"path": _path(_COMP, ("mesh", "mesh1"))})
    call("study.create", {"tag": "std1"})
    call("study.step_create", {"study": _STUDY, "tag": "stat", "type_id": "Stationary",
                               "properties": {}})
    return mesh


def solve(call):
    """One dispatch only. Recovery and reconciliation belong to the caller."""
    data = call("study.run", {"study": _STUDY, "timeout_s": 180})
    if data.get("computation_timestamp_changed") is not True:
        raise ValueError("study.run did not confirm a new computation")
    return data


def _dataset(call):
    rows = [d for d in call("dataset.list", {})["datasets"] if d["type_id"] == "Solution"]
    if len(rows) != 1 or not rows[0].get("solution"):
        raise ValueError("expected a single bound Solution dataset")
    return rows[0]


def check(call):
    """Recover the current solution from the model, including after reload."""
    parameter = _temperature(call, 400)
    dataset = _dataset(call)
    points = [{"x": x, "y": y} for y in (0.25, 0.75) for x in (0.2, 0.5, 0.8)]
    data = call("result.at_points", {
        "spec": {"expressions": ["T"], "units": ["K"], "complex_mode": "real",
                 "solution": {"dataset": dataset["tag"]}},
        "points": points, "coordinate_unit": "m", "frame": "spatial"})
    if (data["status"]["ok"] is not True or data["is_complex"] is not False
            or data["dataset"] != dataset["tag"] or data["solution"] != dataset["solution"]
            or data["dataset_binding"]["binding_complete"] is not True
            or data["coordinate_readback"]["status"] != "VERIFIED"
            or data["coordinate_readback"]["unit"] != "m"
            or data["feature_readback"]["data_status"] != "VERIFIED"
            or data["feature_readback"]["data"] != dataset["tag"]
            or data["points"] != points or data["expressions"] != ["T"]
            or data["expression_units"] != {"T": "K"}):
        raise ValueError("invalid temperature sampling receipt")
    # T044 supports both numeric singleton counts and explicit outer/inner axes.
    expression, = data["values"]
    if data["field_array"] is not None:
        expression, = expression
    values, = expression
    if (not isinstance(values, list) or len(values) != len(points)
            or any(type(v) not in (int, float) or not isfinite(v) for v in values)):
        raise ValueError("expected six finite temperatures")
    expected = [300 + 100 * p["x"] for p in points]
    error = max(abs(v - t) for v, t in zip(values, expected))
    if error > _TOL_K:
        raise ValueError(f"temperature error {error} K exceeds {_TOL_K} K")
    return {"parameter": parameter, "dataset": dataset["tag"], "solution": dataset["solution"],
            "points_m": points, "temperature_K": values, "expected_K": expected,
            "max_error_K": error, "tolerance_K": _TOL_K}


def render(call):
    dataset = _dataset(call)
    token = uuid4().hex
    tag = "pg" + token[:12]
    group = _path(("result", tag))
    call("plot.group_create", {"tag": tag, "dimension": 2, "dataset": dataset["path"]})
    call("plot.feature_create", {"group": group, "tag": "surf1", "type_id": "Surface",
                                 "properties": {"expr": "T"}})
    destination = f"temperature-{token}.png"
    data = call("plot.render", {"path": group, "options": {"format": "png",
                                                           "destination": destination}})
    if (data["format"] != "png" or data["byte_size"] <= 0 or not data["sha256"]
            or data["binding_complete"] is not True or data["dataset"] != dataset["tag"]
            or data["solution"] != dataset["solution"]):
        raise ValueError("invalid temperature PNG receipt")
    return {**data, "destination": destination}
