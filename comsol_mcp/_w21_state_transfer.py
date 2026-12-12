"""Opt-in scalar initialization on a single Cartesian component and time axis."""
import re
import sys
import uuid

from . import _w21_execution as w21
from ._execution_contract import ExecutionContractError, PreWriteRefusal
from ._g2_engine import _call, result_unknown_dispatch_scope
from ._g3_common import fail_on_unknown_probes, tag_list
from ._java_worker import _structured_worker_unknown
from ._observation_store import solution_identity
from ._w21_execution import require


def _identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,62}", value)


def _finite(value):
    return type(value) in (int, float) and abs(value) <= sys.float_info.max


def _confirmed(value):
    if _structured_worker_unknown(value) or (isinstance(value, dict) and (
            value.get("status") in ("EXECUTION_STATE_UNKNOWN", "ENGINE_STATE_UNKNOWN", "DISPATCHED_UNVERIFIED")
            or value.get("code") in ("ENGINE_UNRESPONSIVE", "WORKER_TIMEOUT"))):
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "Unresolved engine response during transfer",
                                     stage="post_dispatch", details={"execution_state_unknown": True})
    return value


def _axis(indices, dataset, solution, study, time, position):
    """Prove one unswept stored time axis, including each actual native index."""
    _confirmed(indices)
    times = indices.get("time_values")
    pairs = indices.get("solnum_pairs")
    rows = indices.get("parameters", {}).get("by_pair")
    require(indices.get("study") == study and indices.get("parameters_complete") is True
            and indices.get("outer_indices") == [1] and isinstance(rows, dict)
            and isinstance(times, list) and times and all(map(_finite, times))
            and all(a < b for a, b in zip(times, times[1:])) and times[position] == time
            and isinstance(pairs, list) and len(times) == len(pairs) == len(rows)
            and indices.get("solution_count") == len(times),
            "One complete stored time axis with the required endpoint is mandatory")
    for item, value in zip(pairs, times):
        require(isinstance(item, dict) and item.get("outer") == 1
                and all(type(item.get(k)) is int and item[k] > 0 for k in ("outer", "inner", "solnum")),
                "Malformed native solution tuple")
        row = rows.get(f"1:{item['inner']}")
        require(isinstance(row, dict) and row.get("names") == ["t"] and row.get("units") == ["s"]
                and row.get("values") == [value] and _finite(row["values"][0])
                and type(row.get("solnum")) is int and row["solnum"] == item["solnum"],
                "Stored seconds and SolutionInfo tuple disagree or contain extra parameters")
    inner = [p["inner"] for p in pairs]
    require(inner == sorted(set(inner)) == indices.get("inner_indices")
            and len(set(p["solnum"] for p in pairs)) == len(pairs), "Ambiguous solution ordering")
    return w21._resolve_state_map_source_pair(indices, {
        "dataset": dataset, "solution": solution, "outer": 1, "time": [{"value": time, "unit": "s"}]})


def _geometry(model, dataset, solution, component, unit):
    binding = _confirmed(w21._resolve_dataset_binding(model, dataset, requested_solution=solution))
    require(binding and binding.get("binding_complete") is True and binding.get("dataset_type") == "Solution"
            and binding.get("solution") == solution and binding.get("component") == component,
            "A direct Solution dataset on the specified component is required")
    node = _call(_call(_call(model, "result"), "dataset"), "get", dataset)
    require(_call(node, "getString", "solution") == solution and _call(node, "getString", "frametype") == "spatial",
            "Explicit spatial solution binding required")
    for name, expected in (("phase", 0), ("scalefactor", 1)):
        value = _call(node, "getDouble", name)
        require(_finite(value) and value == expected, "Scaled or phase-shifted datasets are unsupported")
    context = w21._coordinate_context(model, node, [], dataset_binding=binding)
    dim = context["space_dimension"]
    require(context.get("axisymmetric") is False and context["length_unit"] == unit
            and type(dim) is int and 1 <= dim <= 3, "Cartesian geometry and exact length unit required")
    return context["geometry"], dim


def _coordinates(mapping, points, bounds, dim):
    def vector(row):
        return isinstance(row, list) and len(row) == dim and all(map(_finite, row))

    scale, offset = mapping["scale"], mapping["offset"]
    require(vector(scale) and vector(offset) and all(scale) and isinstance(points, list)
            and 0 < len(points) <= 1024 and all(map(vector, points))
            and isinstance(bounds, list) and len(bounds) == 2 * dim and all(map(_finite, bounds)),
            "Finite coordinates, nonzero scales and complete geometry bounds required")
    mapped = [[a * x + b for a, x, b in zip(scale, point, offset)] for point in points]
    for i, (a, b) in enumerate(zip(scale, offset)):
        lo, hi = bounds[2*i:2*i+2]
        require(lo < hi and all(lo <= v <= hi for v in (a*lo+b, a*hi+b))
                and all(lo <= p[i] <= hi for p in points + mapped),
                "Target or mapped coordinates exceed the geometry bounds")
    return mapped, ",".join(f"({float(a)})*{x}+({float(b)}[{mapping['coordinate_unit']}])"
                            for a, x, b in zip(scale, "xyz", offset))


def _sample(worker, tag, indices, points, expression, field, component, unit, length, position):
    # Interp alone permits a nonzero extrapolation distance. Regular atN_spatial
    # requires a meshed domain at the evaluation point. shapeorder additionally
    # requires a dependent field. Never request the mesh-independent variants.
    dim = len(points[0])
    witness = f"{component}.at{dim}_spatial({','.join('xyz'[:dim])},shapeorder({field}))"
    expressions = [expression, witness]
    spec = {"expressions": expressions, "units": [unit, ""], "complex_mode": "real",
            "solution": {key: indices[key] for key in ("dataset", "solution")}}
    sample = w21.result_at_points(worker, tag, {
        "points": points, "coordinate_unit": length, "frame": "spatial", "spec": spec})
    require(w21.successful(_confirmed(sample))
            and sample.get("verification_status") == "PASSED" and sample.get("is_complex") is False
            and sample.get("cleanup", {}).get("removed") is True
            and sample.get("result_budget", {}).get("publish_allowed") is True,
            "Unverified or complex Interp result")
    rb, coords = sample["feature_readback"], sample["coordinate_readback"]
    binding = sample["dataset_binding"]
    require(sample["expressions"] == expressions and sample["points"] == points
            and sample["frame"] == "spatial" and sample["coordinate_unit"] == length
            and rb["data_status"] == "VERIFIED" and rb["data"] == sample["dataset"] == indices["dataset"]
            and sample["solution"] == binding["solution"] == indices["solution"]
            and binding["binding_complete"] is True and binding["component"] == component
            and binding["geometry"] == indices["dataset_binding"]["geometry"]
            and coords["status"] == "VERIFIED" and coords["unit"] == length
            and coords["coordinates"] == list(map(list, zip(*points))),
            "Interp binding or spatial coordinates changed")
    fa = sample["field_array"]
    require(fa and fa["axes"] == ["expression", "outer", "inner", "point"]
            and fa["shape"] == [2, 1, len(indices["time_values"]), len(points)]
            and fa["coords"]["outer"] == [1] and fa["coords"]["inner"] == indices["inner_indices"]
            and fa["coords"]["time"] == indices["time_values"] and fa["units"]["time"] == "s"
            and fa["units"]["expression"][expression] == unit and fa["values"] == sample["values"],
            "Interp field axes, time or units changed")
    values, orders = (array[0][position] for array in sample["values"])
    require(len(values) == len(orders) == len(points) and all(map(_finite, values))
            and all(_finite(v) and v > 0 and float(v).is_integer() for v in orders),
            "No finite in-domain dependent field at every requested point")
    return sample, values


def _target_nodes(model, study, step, initial):
    target_study = _call(model, "study", study)
    require(tag_list(_call(target_study, "feature")) == [step], "One target study step required")
    target = _call(target_study, "feature", step)
    physics = _call(_call(model, "component", initial["component"]), "physics", initial["physics"])
    node = _call(physics, "feature", initial["feature"])
    prop = initial["property"]
    require(_call(target, "getType") == "Transient" and _call(target, "getString", "tunit") == "s"
            and _call(target, "solveFor", "/physics/" + initial["physics"]) is True
            and all(_call(n, "isActive") is True for n in (target, physics, node))
            and _call(node, "getType") in ("InitialValues", "init") and prop in _call(node, "properties")
            and _call(node, "getValueType", prop) == "String", "Active scalar initial value required")
    return target, node


def _initialization_readback(target, node, prop, settings, expression):
    actual = {key: _call(target, "getString", key) for key in settings}
    value = _call(node, "getString", prop)
    require(actual == settings and value == expression, "Target initialization did not read back together")
    return dict(actual, expression=value)


def mapped_transfer(worker, tag, args, checkpoint, record, source):
    """Keep the existing managed compute, checkpoint and observation authority."""
    require(set(args) <= {"action", "checkpoint_id", "target_stage_id", "target_step", "target_sample",
                          "initial_tolerance", "variable_mapping", "reset_history", "coordinate_mapping", "target_initial"}
            and args.get("action", "transfer") == "transfer" and args.get("reset_history", False) is False,
            "Unsupported mapped transfer fields or history reset")
    mapping, initial = args.get("coordinate_mapping"), args.get("target_initial")
    require(isinstance(mapping, dict) and set(mapping) == {
        "type", "direction", "frame", "coordinate_unit", "scale", "offset"}
        and mapping["type"] == "diagonal_affine" and mapping["direction"] == "target_to_source"
        and mapping["frame"] == "spatial" and mapping["coordinate_unit"] in ("m", "cm", "mm", "um", "nm"),
        "Explicit target-to-source spatial diagonal affine mapping required")
    require(isinstance(initial, dict) and set(initial) == {"component", "physics", "feature", "property"}
            and all(map(_identifier, initial.values())), "One explicit target initial value required")
    length, component = mapping["coordinate_unit"], initial["component"]
    fields = source["expressions"]
    variables = args.get("variable_mapping")
    require(len(fields) == 1 and _identifier(fields[0]) and isinstance(variables, dict)
            and set(variables) == set(fields) and _identifier(variables[fields[0]]),
            "One plain source and target field name required")
    src, dst = fields[0], variables[fields[0]]
    unit = checkpoint["units"].get(src)
    require(initial["property"] in (dst, dst + "init") and isinstance(unit, str) and unit.strip()
            and w21.successful(_confirmed(source)) and source["verification_status"] == "PASSED"
            and source["dataset_binding"]["dataset_type"] == "Solution"
            and checkpoint["sample_request"]["spec"].get("selection") is None
            and checkpoint["sample_request"]["spec"].get("entity_dim") is None
            and source["is_complex"] is False and source["complex_mode"] == "real"
            and source["field_array"] == checkpoint["field_array"]
            and source["field_array"]["units"]["expression"] == {src: unit}
            and source["frame"] == checkpoint["sample_request"].get("frame") == "spatial"
            and source["coordinate_unit"] == checkpoint["sample_request"].get("coordinate_unit") == length,
            "Checkpoint must identify a real scalar with explicit compatible units and frame")
    request = args.get("target_sample")
    require(isinstance(request, dict) and set(request) == {"spec", "points", "coordinate_unit", "frame"}
            and request["coordinate_unit"] == length and request["frame"] == "spatial",
            "Explicit target points, unit and spatial frame required")
    spec = request["spec"]
    require(isinstance(spec, dict) and set(spec) <= {"expressions", "solution", "units", "complex_mode"}
            and spec.get("complex_mode", "real") == "real" and spec.get("expressions") == [dst]
            and spec.get("units") == [unit] and isinstance(spec.get("solution"), dict)
            and set(spec["solution"]) == {"dataset", "solution"}, "Target field, unit or solution mismatch")
    dataset, solution = spec["solution"]["dataset"], spec["solution"]["solution"]
    study, step = args.get("target_stage_id"), args.get("target_step", "time")
    time, tol = checkpoint["timestamp_s"], args.get("initial_tolerance")
    require(all(map(_identifier, (dataset, solution, study, step, source["solution"], source["dataset"])))
            and study != checkpoint["source_study"] and dataset != source["dataset"]
            and solution != source["solution"] and source["solution"] != "current"
            and _finite(time) and _finite(tol) and tol > 0,
            "Distinct target study, dataset, solution and positive tolerance required")
    require(checkpoint["checkpoint_id"] == args["checkpoint_id"] and checkpoint["model_ref"] == record["model_ref"]
            and checkpoint["producer"] == record["producer"] and checkpoint["status"] == "COMPLETE"
            and checkpoint["source_solution"] == record["solution"] == source["solution"]
            and checkpoint["source_dataset"] == record["dataset"] == source["dataset"]
            and checkpoint["source_study"] == record["source_identity"]["study"],
            "Checkpoint and registered source observation differ")

    with result_unknown_dispatch_scope(worker), fail_on_unknown_probes():
        model = w21.bound_model(worker, tag)
        src_indices = w21.dataset_solution_indices(worker, tag, {"path": source["dataset"]})
        src_tuple = _axis(src_indices, source["dataset"], source["solution"], checkpoint["source_study"], time, -1)
        require(all(src_indices[k] == checkpoint["solution_indices"][k] for k in
                    ("solnum_pairs", "parameters", "time_values", "dataset_binding")),
                "Checkpoint source binding changed")
        geom, dim = _geometry(model, source["dataset"], source["solution"], component, length)
        require(_geometry(model, dataset, solution, component, length) == (geom, dim),
                "A common source and target geometry is required")
        owner = _call(model, "component", component)
        bounds = _call(_call(owner, "geom", geom), "getBoundingBox")
        mapped, coordinates = _coordinates(mapping, request["points"], bounds, dim)
        expression = (f"withsol('{source['solution']}',{component}.at{dim}_spatial("
                      f"{coordinates},{src}),setind(t,'last'))")
        require(w21._attached_solver_sequence_evidence(model, solution)["study"] == study
                and _call(_call(model, "sol", solution), "isEmpty") is True,
                "Target must be a new empty attached solution")
        target, node = _target_nodes(model, study, step, initial)
        prop = initial["property"]

        # Even the first Interp creates a temporary node. No validation-stage
        # refusal or safe retry is valid after that dispatch boundary.
        try:
            sample, expected = _sample(worker, tag, src_indices, mapped, src, src, component, unit, length, -1)
            _, projected = _sample(worker, tag, src_indices, request["points"], expression, src,
                                   component, unit, length, -1)
            projection_error = max(abs(a-b) for a, b in zip(expected, projected))
            require(projection_error <= tol and solution_identity(worker, tag, source["solution"]) == record["source_identity"],
                    "Mapped expression disagrees with the live source interpolation")
            settings = {"useinitsol": "on", "initmethod": "init"}
            _confirmed(_call(node, "set", prop, expression))
            require(_call(node, "getString", prop) == expression, "Target field initializer did not read back")
            for key, value in settings.items():
                _confirmed(_call(target, "set", key, value))
                require(_call(target, "getString", key) == value, "Study initialization did not read back")
            _initialization_readback(target, node, prop, settings, expression)
            solve = w21.study_run(worker, tag, {"study": {"segments": [{"collection": "study", "tag": study}]}})
            require(w21.successful(_confirmed(solve))
                    and solve["computation_timestamp_changed"] is True and solve["study_tag"] == study
                    and solve["steps"] == [step] and solution in solve["solver_sequences"],
                    "Target computation was not verified")
            target, node = _target_nodes(model, study, step, initial)
            readback = _initialization_readback(target, node, prop, settings, expression)
            require(w21._attached_solver_sequence_evidence(model, solution)["study"] == study
                    and _call(_call(model, "sol", solution), "isEmpty") is False
                    and _geometry(model, dataset, solution, component, length) == (geom, dim)
                    and _geometry(model, source["dataset"], source["solution"], component, length) == (geom, dim)
                    and solution_identity(worker, tag, source["solution"]) == record["source_identity"],
                    "Initialization, solution or geometry changed during solve")
            indices = w21.dataset_solution_indices(worker, tag, {"path": dataset})
            dst_tuple = _axis(indices, dataset, solution, study, time, 0)
            target_sample, observed = _sample(worker, tag, indices, request["points"], dst, dst,
                                              component, unit, length, 0)
            errors = [abs(a-b) for a, b in zip(expected, observed)]
            require(all(map(_finite, errors)), "Nonfinite initial error")
            verified = max(errors) <= tol
            result = dict(
                status="COMPLETE" if verified else "FAILED", coverage_status="PARTIAL",
                verification_scope="single_real_scalar_at_requested_points", domain_physical_status="DEFERRED_TO_W24",
                source_checkpoint_id=checkpoint["checkpoint_id"], source_hash_verified=True,
                source_tuple=src_tuple, target_tuple=dst_tuple, timestamp_s=time, solution_indices=indices,
                variable_mapping=variables, coordinate_mapping=mapping, variable_mapping_applied=verified,
                source_points=mapped, source_values=expected, source_unit=unit, interpolation_max_abs_error=projection_error,
                target_initial=initial, initialization_readback=readback,
                solve=solve, target_sample=target_sample, initial_abs_errors=errors,
                initial_max_abs_error=max(errors), initial_tolerance=tol,
                source_interpolation_ref=w21.register_observation(worker, tag, sample),
                observation_ref=w21.register_observation(worker, tag, target_sample))
            w21.persist("w21transfer", "transfer_" + uuid.uuid4().hex, {"result": result})
            return result
        except PreWriteRefusal as exc:
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", str(exc), stage="post_dispatch",
                                         details={"cause_code": exc.code, "execution_state_unknown": True}) from exc
