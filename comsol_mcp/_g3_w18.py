"""W18 domain operations: real plotting, geometry rendering, views, and exports.

Provides:
- plot.list: list plot groups and child features with dataset/solution bindings
- plot.group_create: create 1D, 2D, or 3D plot group
- plot.feature_create: create child plot features (Surface, Contour, Slice, Line, etc.)
- plot.update: update properties on plot group or feature
- plot.remove: remove plot feature or entire plot group
- plot.render: execute plot and export image artifact with ImageContent return
- plot.geometry_render: render geometry or mesh to image artifact
- plot.view_manage: list, inspect, create, update views and camera properties
- export.list: list export features under result/export
- export.create: create export feature (Image, Plot, Data, etc.)
- export.update: update properties on export feature
- export.run: execute export and verify artifact file, size, and hash
- export.remove: remove export feature without deleting produced file
"""
from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
import uuid

from ._artifact_store import ArtifactStore, trusted_project_root
from ._execution_contract import ExecutionContractError, PreWriteRefusal
from ._g2_contract import NodePath
from ._g2_engine import _call, _worker_failure_unknown
from ._g3_common import (
    bound_model,
    node_not_found,
    optional_property_available,
    require_bool,
    require_int,
    require_mapping,
    require_number,
    require_string,
    tag_list,
)

from ._plot_render_binding import normalize_plot_render_binding


def _existing_node(container: Any, tag: str, kind: str) -> Any:
    """Check the engine's list before asking COMSOL for a tagged child."""
    # Getter-only Python test doubles predate the list interface. RemoteJava
    # exposes tags dynamically, so an unsuccessful native probe never falls
    # back to a blind get.
    if not callable(getattr(container, "tags", None)):
        return _call(container, "get", tag)
    members = tag_list(container)
    if tag not in members:
        raise node_not_found(f"{kind} {tag!r} not found; the engine reports {kind}={members}")
    return _call(container, "get", tag)


def _resolve_tag(target: Any) -> str:
    if isinstance(target, str):
        cleaned = target.strip().strip("/")
        parts = cleaned.split("/")
        return parts[-1]
    if isinstance(target, Mapping) and "segments" in target:
        segs = target["segments"]
        if segs and isinstance(segs[-1], Mapping) and "tag" in segs[-1]:
            return str(segs[-1]["tag"])
    return str(target).strip()


def _resolve_plot_path(path: Any) -> tuple[str, ...]:
    if isinstance(path, str):
        cleaned = path.strip().strip("/")
        parts = [p for p in cleaned.split("/") if p]
        if parts and parts[0] == "result":
            parts = parts[1:]
        if not parts:
            raise ExecutionContractError("INVALID_REQUEST", "plot path cannot be empty")
        if len(parts) > 3:
            raise ExecutionContractError("UNSUPPORTED_PATH_DEPTH", f"plot path depth {len(parts)} exceeds maximum supported depth 3")
        if len(parts) == 1:
            return (parts[0], None)
        return tuple(parts)
    if isinstance(path, Mapping) and "segments" in path:
        segs = [s for s in path["segments"] if isinstance(s, Mapping) and s.get("accessor") != "result"]
        tags = [str(s.get("tag", "")) for s in segs if s.get("tag")]
        if not tags:
            tag = _resolve_tag(path)
            return (tag, None)
        if len(tags) > 3:
            raise ExecutionContractError("UNSUPPORTED_PATH_DEPTH", f"plot path depth {len(tags)} exceeds maximum supported depth 3")
        if len(tags) == 1:
            return (tags[0], None)
        return tuple(tags)
    tag = _resolve_tag(path)
    return (tag, None)


def _stage_and_publish_image(
    store: ArtifactStore,
    staging_path: Path,
    target_path: Path,
    *,
    allow_overwrite: bool,
    expected_fmt: str = "png",
    missing_error_code: str = "RENDER_FAILED",
) -> tuple[bytes, str, int, int]:
    """Validate freshly generated image at staging_path and atomically publish to target_path."""
    if not staging_path.is_file():
        raise ExecutionContractError(missing_error_code, f"COMSOL export failed to create file at {staging_path}")

    raw_bytes = staging_path.read_bytes()
    if len(raw_bytes) == 0:
        try: staging_path.unlink(missing_ok=True)
        except Exception: pass
        raise ExecutionContractError(missing_error_code, f"Rendered file is empty (0 bytes): {staging_path}")

    actual_w, actual_h = 0, 0
    if expected_fmt == "png":
        if not raw_bytes.startswith(b"\x89PNG\r\n\x1a\n") or len(raw_bytes) < 33:
            try: staging_path.unlink(missing_ok=True)
            except Exception: pass
            raise ExecutionContractError("IMAGE_DECODE_ERROR", "Rendered file does not have valid PNG header signature")

        import struct, zlib
        offset = 8
        n_bytes = len(raw_bytes)
        has_ihdr = False
        has_idat = False
        has_iend = False
        while offset + 12 <= n_bytes:
            chunk_len = struct.unpack(">I", raw_bytes[offset:offset+4])[0]
            chunk_type = raw_bytes[offset+4:offset+8]
            if offset + 12 + chunk_len > n_bytes:
                try: staging_path.unlink(missing_ok=True)
                except Exception: pass
                raise ExecutionContractError("IMAGE_DECODE_ERROR", f"Truncated PNG chunk {chunk_type.decode('latin1', 'replace')}")
            chunk_data = raw_bytes[offset+8:offset+8+chunk_len]
            crc = struct.unpack(">I", raw_bytes[offset+8+chunk_len:offset+12+chunk_len])[0]
            calc_crc = zlib.crc32(raw_bytes[offset+4:offset+8+chunk_len])
            if crc != calc_crc:
                try: staging_path.unlink(missing_ok=True)
                except Exception: pass
                raise ExecutionContractError("IMAGE_DECODE_ERROR", f"CRC mismatch in chunk {chunk_type.decode('latin1', 'replace')}")
            if chunk_type == b"IHDR":
                if offset != 8 or chunk_len != 13:
                    try: staging_path.unlink(missing_ok=True)
                    except Exception: pass
                    raise ExecutionContractError("IMAGE_DECODE_ERROR", "Corrupted or misplaced IHDR chunk")
                actual_w, actual_h = struct.unpack(">II", chunk_data[:8])
                if actual_w <= 0 or actual_h <= 0:
                    try: staging_path.unlink(missing_ok=True)
                    except Exception: pass
                    raise ExecutionContractError("IMAGE_DECODE_ERROR", f"Invalid dimensions {actual_w}x{actual_h}")
                has_ihdr = True
            elif chunk_type == b"IDAT":
                if chunk_len > 0:
                    has_idat = True
            elif chunk_type == b"IEND":
                if not (has_ihdr and has_idat):
                    try: staging_path.unlink(missing_ok=True)
                    except Exception: pass
                    raise ExecutionContractError("IMAGE_DECODE_ERROR", "IEND chunk before IHDR or IDAT")
                has_iend = True
                break
            offset += 12 + chunk_len

        if not (has_ihdr and has_idat and has_iend):
            try: staging_path.unlink(missing_ok=True)
            except Exception: pass
            raise ExecutionContractError("IMAGE_DECODE_ERROR", "Incomplete PNG missing IHDR, IDAT, or IEND chunk")

    # Atomic publish (never fallback to existing target)
    if staging_path != target_path:
        if allow_overwrite:
            os.replace(staging_path, target_path)
        else:
            try:
                os.link(staging_path, target_path)
                staging_path.unlink()
            except FileExistsError as exc:
                try: staging_path.unlink(missing_ok=True)
                except Exception: pass
                raise ExecutionContractError(
                    "DESTINATION_EXISTS",
                    f"Destination appeared before atomic no-clobber publish: {target_path}",
                ) from exc
            except OSError:
                if target_path.exists():
                    try: staging_path.unlink(missing_ok=True)
                    except Exception: pass
                    raise ExecutionContractError(
                        "DESTINATION_EXISTS",
                        f"Destination already exists: {target_path}",
                    )
                os.replace(staging_path, target_path)

    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    store.register_artifact(target_path)
    return raw_bytes, sha256, actual_w, actual_h


def _apply_properties(node: Any, props: Mapping[str, Any]) -> None:
    for key, value in props.items():
        try:
            if isinstance(value, bool):
                _call(node, "set", key, value)
            elif isinstance(value, int):
                _call(node, "set", key, value)
            elif isinstance(value, float):
                _call(node, "set", key, value)
            elif isinstance(value, str):
                _call(node, "set", key, value)
            elif isinstance(value, (list, tuple)):
                if value and all(isinstance(r, (list, tuple)) for r in value):
                    # 2D matrix: pass as list of lists, preserving numeric/string types
                    _call(node, "set", key, [list(r) for r in value])
                else:
                    if all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in value):
                        _call(node, "set", key, list(value))
                    elif all(isinstance(x, str) for x in value):
                        _call(node, "set", key, list(value))
                    elif all(isinstance(x, bool) for x in value):
                        _call(node, "set", key, list(value))
                    else:
                        str_list = [str(x) for x in value]
                        _call(node, "set", key, str_list)
            elif isinstance(value, Mapping):
                for subkey, subval in value.items():
                    _call(node, "setEntry", key, str(subkey), str(subval))
            else:
                _call(node, "set", key, value)
        except Exception as exc:
            raise ExecutionContractError(
                "PROPERTY_SET_FAILED",
                f"Failed to set property {key!r}={value!r} on node: {exc}",
            ) from exc


def _read_properties(node: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    try:
        prop_names = list(_call(node, "properties") or [])
    except Exception as exc:
        if _worker_failure_unknown(exc):
            raise
        prop_names = []
    for prop in prop_names[:25]:
        try:
            val = _call(node, "getString", prop)
            out[prop] = val
        except Exception as exc:
            if _worker_failure_unknown(exc):
                raise
            pass
    return out


# ---------------------------------------------------------------------------
# plot.* Operations
# ---------------------------------------------------------------------------

def plot_list(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """List plot groups and their child features in the model."""
    model = bound_model(worker, model_tag)
    results = _call(model, "result")
    tags = list(_call(results, "tags") or [])
    plot_groups: list[dict[str, Any]] = []
    read_errors: list[dict[str, Any]] = []

    for tag in tags:
        try:
            pg = _call(results, "get", tag)
            is_pg = getattr(pg, "isPlotGroup", None)
            if callable(is_pg):
                try:
                    if not _call(pg, "isPlotGroup"):
                        continue
                except Exception as exc:
                    if _worker_failure_unknown(exc):
                        raise
                    pass

            pg_type = ""
            try:
                pg_type = str(_call(pg, "getType") or "")
            except Exception as exc:
                if _worker_failure_unknown(exc):
                    raise
                pass

            dataset_tag = ""
            try:
                if optional_property_available(pg, "data"):
                    dataset_tag = str(_call(pg, "getString", "data") or "")
            except Exception as exc:
                if _worker_failure_unknown(exc):
                    raise
                read_errors.append({"tag": tag, "property": "data",
                                    "code": getattr(exc, "code", "ENGINE_CALL_FAILED"),
                                    "message": str(exc)[:500]})

            label = ""
            try:
                label = str(_call(pg, "label") or "")
            except Exception as exc:
                if _worker_failure_unknown(exc):
                    raise
                pass

            features: list[dict[str, Any]] = []
            try:
                feat_container = _call(pg, "feature")
                feat_tags = list(_call(feat_container, "tags") or [])
                for f_tag in feat_tags:
                    feat = _call(feat_container, "get", f_tag)
                    f_type = ""
                    try:
                        f_type = str(_call(feat, "getType") or "")
                    except Exception as exc:
                        if _worker_failure_unknown(exc):
                            raise
                        pass
                    f_props = _read_properties(feat)
                    features.append({
                        "tag": f_tag,
                        "type_id": f_type,
                        "properties": f_props,
                    })
            except Exception as exc:
                if _worker_failure_unknown(exc):
                    raise
                pass

            plot_groups.append({
                "tag": tag,
                "type_id": pg_type or "PlotGroup",
                "label": label,
                "dataset": dataset_tag,
                "features": features,
            })
        except Exception as exc:
            if _worker_failure_unknown(exc):
                raise
            continue

    return {
        "plot_groups": plot_groups,
        "total_count": len(plot_groups),
        "read_errors": read_errors,
        "dataset_metadata_complete": not read_errors,
        "incomplete": bool(read_errors),
    }


def plot_group_create(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Create a 1D/2D/3D plot group."""
    tag = require_string(arguments.get("tag"), "tag")
    dimension = arguments.get("dimension")
    if dimension is not None:
        dim_int = require_int(dimension, "dimension")
    else:
        dim_int = 2

    type_id = arguments.get("type_id")
    if not type_id:
        if dim_int == 1:
            type_id = "PlotGroup1D"
        elif dim_int == 2:
            type_id = "PlotGroup2D"
        elif dim_int == 3:
            type_id = "PlotGroup3D"
        else:
            type_id = f"PlotGroup{dim_int}D"

    dataset = arguments.get("dataset")
    dataset_tag = _resolve_tag(dataset) if dataset else None
    properties = arguments.get("properties") or {}

    model = bound_model(worker, model_tag)
    results = _call(model, "result")
    pg = _call(results, "create", tag, str(type_id))

    if dataset_tag:
        try:
            _call(pg, "set", "data", dataset_tag)
        except Exception as exc:
            raise ExecutionContractError(
                "SCIENTIFIC_BINDING_FAILED",
                f"Failed to bind dataset {dataset_tag!r} to plot group {tag!r}: {exc}",
            ) from exc

    if properties:
        _apply_properties(pg, properties)

    return {
        "tag": tag,
        "type_id": str(type_id),
        "dimension": dim_int,
        "dataset": dataset_tag,
        "properties": dict(properties),
    }


def plot_feature_create(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Create a feature (Surface, Contour, Slice, Line, Arrow, etc.) under a plot group."""
    group_spec = arguments.get("group")
    if not group_spec:
        raise ExecutionContractError("INVALID_REQUEST", "plot.feature_create requires 'group'")
    group_tag = _resolve_tag(group_spec)
    tag = require_string(arguments.get("tag"), "tag")
    type_id = require_string(arguments.get("type_id"), "type_id")
    properties = arguments.get("properties") or {}

    model = bound_model(worker, model_tag)
    results = _call(model, "result")
    pg = _existing_node(results, group_tag, "plot group")

    feat_list = _call(pg, "feature")
    feat = _call(feat_list, "create", tag, type_id)

    if properties:
        _apply_properties(feat, properties)

    return {
        "group": group_tag,
        "tag": tag,
        "type_id": type_id,
        "properties": dict(properties),
    }


def plot_update(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Update properties of a plot group or plot feature."""
    path_spec = arguments.get("path")
    if not path_spec:
        raise ExecutionContractError("INVALID_REQUEST", "plot.update requires 'path'")
    properties = require_mapping(arguments.get("properties", {}), "properties")

    path_tuple = _resolve_plot_path(path_spec)
    pg_tag = path_tuple[0]
    feat_tag = path_tuple[1] if len(path_tuple) > 1 and path_tuple[1] is not None else None
    subfeat_tag = path_tuple[2] if len(path_tuple) > 2 else None
    if len(path_tuple) > 3:
        raise ExecutionContractError("UNSUPPORTED_PATH_DEPTH", f"Plot path depth {len(path_tuple)} exceeds supported depth 3: {path_spec}")

    model = bound_model(worker, model_tag)
    results = _call(model, "result")

    pg = _existing_node(results, pg_tag, "plot group")

    if subfeat_tag:
        feat_list = _call(pg, "feature")
        feat_node = _existing_node(feat_list, feat_tag, "plot feature")
        subfeat_list = _call(feat_node, "feature")
        target_node = _existing_node(subfeat_list, subfeat_tag, "plot subfeature")
    elif feat_tag:
        feat_list = _call(pg, "feature")
        target_node = _existing_node(feat_list, feat_tag, "plot feature")
    else:
        target_node = pg

    _apply_properties(target_node, properties)

    return {
        "path": path_spec,
        "group": pg_tag,
        "feature": feat_tag,
        "subfeature": subfeat_tag,
        "properties": dict(properties),
        "updated": True,
    }


def plot_remove(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Remove a plot group or a child plot feature."""
    path_spec = arguments.get("path")
    if not path_spec:
        raise ExecutionContractError("INVALID_REQUEST", "plot.remove requires 'path'")

    path_tuple = _resolve_plot_path(path_spec)
    pg_tag = path_tuple[0]
    feat_tag = path_tuple[1] if len(path_tuple) > 1 and path_tuple[1] is not None else None
    subfeat_tag = path_tuple[2] if len(path_tuple) > 2 else None
    if len(path_tuple) > 3:
        raise ExecutionContractError("UNSUPPORTED_PATH_DEPTH", f"Plot path depth {len(path_tuple)} exceeds supported depth 3: {path_spec}")

    model = bound_model(worker, model_tag)
    results = _call(model, "result")

    if subfeat_tag:
        try:
            pg = _call(results, "get", pg_tag)
            feat_node = _call(_call(pg, "feature"), "get", feat_tag)
            _call(_call(feat_node, "feature"), "remove", subfeat_tag)
        except Exception as exc:
            raise node_not_found(f"failed to remove plot subfeature {subfeat_tag!r}: {exc}") from exc
    elif feat_tag:
        try:
            pg = _call(results, "get", pg_tag)
            feat_list = _call(pg, "feature")
            _call(feat_list, "remove", feat_tag)
        except Exception as exc:
            raise node_not_found(f"failed to remove plot feature {feat_tag!r}: {exc}") from exc
    else:
        try:
            _call(results, "remove", pg_tag)
        except Exception as exc:
            raise node_not_found(f"failed to remove plot group {pg_tag!r}: {exc}") from exc

    return {
        "path": path_spec,
        "group": pg_tag,
        "feature": feat_tag,
        "subfeature": subfeat_tag,
        "removed": True,
    }


def plot_render(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Render a plot group to an image artifact and return ImageContent and metadata."""
    binding_request = normalize_plot_render_binding(arguments)
    path_spec = arguments.get("path")
    if not path_spec:
        raise ExecutionContractError("INVALID_REQUEST", "plot.render requires 'path'")
    path_tuple = _resolve_plot_path(path_spec)
    pg_tag = path_tuple[0]

    options = binding_request["options"]
    width = int(options.get("width") or 800)
    height = int(options.get("height") or 600)
    if width <= 0 or height <= 0 or width * height > 16 * 1024 * 1024:
        raise ExecutionContractError("INVALID_REQUEST", f"Image dimensions {width}x{height} are invalid or exceed 16M pixel limit")
    fmt = str(options.get("format") or "png").lower()
    if fmt != "png":
        raise ExecutionContractError("INVALID_REQUEST", f"Unsupported image format {fmt!r}: only 'png' is supported")
    dest = options.get("destination")
    if "allow_overwrite" in options:
        raw_ow = options["allow_overwrite"]
        if type(raw_ow) is not bool:
            raise ExecutionContractError("INVALID_REQUEST", f"allow_overwrite must be a boolean, got {type(raw_ow).__name__}")
        allow_overwrite = raw_ow
    else:
        allow_overwrite = False

    root = trusted_project_root(worker)
    store = ArtifactStore(project_root=root)

    if dest:
        target_path = store.resolve_safe_path(dest, allow_overwrite=allow_overwrite)
        if target_path.exists() and not allow_overwrite:
            raise ExecutionContractError("ACCESS_VIOLATION", f"Destination file exists and allow_overwrite is False: {dest}")
    else:
        target_path = store.resolve_safe_path(
            f"g2_artifacts/plots/{pg_tag}_{uuid.uuid4().hex[:8]}.{fmt}",
            allow_overwrite=True,
        )
    target_path.parent.mkdir(parents=True, exist_ok=True)
    staging_path = target_path.with_name(f".staging_{uuid.uuid4().hex[:8]}_{target_path.name}")
    if staging_path.exists():
        try: staging_path.unlink()
        except Exception: pass

    model = bound_model(worker, model_tag)
    results = _call(model, "result")

    pg = _existing_node(results, pg_tag, "plot group")

    available_dset_tags: list[str] = []
    try:
        dset_container = _call(results, "dataset")
        available_dset_tags = list(_call(dset_container, "tags") or [])
    except Exception:
        pass

    from ._dataset_binding import resolve_dataset_binding

    # Apply the strict top-level binding only after its dataset/solution map is
    # proven complete.  Options-only callers keep the legacy routing below.
    dataset_opt = binding_request["dataset"]
    solution_opt = binding_request["solution"]
    explicit_binding: dict[str, Any] | None = None

    if binding_request["mode"] == "explicit":
        explicit_binding = resolve_dataset_binding(
            model, dataset_opt, requested_solution=solution_opt,
        )
        if (explicit_binding.get("binding_complete") is not True
                or not isinstance(explicit_binding.get("solution"), str)
                or not explicit_binding.get("solution")):
            raise ExecutionContractError(
                "SCIENTIFIC_BINDING_FAILED",
                f"SolutionSpec dataset {dataset_opt!r} does not resolve to a complete solution binding",
                stage="validation",
                details={"dataset": dataset_opt, "binding_error": explicit_binding.get("error")},
            )
        if solution_opt is not None and explicit_binding.get("solution") != solution_opt:
            raise ExecutionContractError(
                "SCIENTIFIC_BINDING_FAILED",
                f"dataset {dataset_opt!r} resolves to {explicit_binding.get('solution')!r}, not {solution_opt!r}",
                stage="validation",
            )
        try:
            _call(pg, "set", "data", dataset_opt)
            applied_dataset = str(_call(pg, "getString", "data") or "")
            if applied_dataset != dataset_opt:
                raise ExecutionContractError(
                    "SCIENTIFIC_BINDING_FAILED",
                    f"plot group {pg_tag!r} did not retain requested dataset {dataset_opt!r}",
                    stage="post_dispatch",
                    details={"requested_dataset": dataset_opt, "plot_group_dataset": applied_dataset},
                )
        except ExecutionContractError:
            raise
        except Exception as exc:
            raise ExecutionContractError(
                "SCIENTIFIC_BINDING_FAILED",
                f"Failed to bind dataset {dataset_opt!r} on plot group {pg_tag!r}: {exc}",
                stage="post_dispatch",
            ) from exc
    elif solution_opt is not None:
        sol_str = str(solution_opt)
        # Check if sol_str is directly a dataset tag or maps to one
        target_dataset = None
        if sol_str in available_dset_tags:
            target_dataset = sol_str
            direct_binding = resolve_dataset_binding(model, target_dataset)
            if (direct_binding.get("binding_complete") is not True
                    or not isinstance(direct_binding.get("solution"), str)
                    or not direct_binding.get("solution")):
                raise ExecutionContractError(
                    "SCIENTIFIC_BINDING_FAILED",
                    f"Dataset {target_dataset!r} does not resolve to a complete solution binding",
                    stage="validation",
                    details={"dataset": target_dataset, "binding_error": direct_binding.get("error")},
                )
        else:
            # Search available datasets to find one binding to this solution
            for d_tag in available_dset_tags:
                b = resolve_dataset_binding(model, d_tag)
                if b.get("binding_complete") is True and b.get("solution") == sol_str:
                    target_dataset = d_tag
                    break
        if not target_dataset:
            raise ExecutionContractError(
                "SCIENTIFIC_BINDING_FAILED",
                f"Specified solution {solution_opt!r} is a raw solver tag that does not map to any dataset in model",
            )
        if dataset_opt is not None and str(dataset_opt) != target_dataset:
            b_specified = resolve_dataset_binding(model, str(dataset_opt))
            if (b_specified.get("binding_complete") is not True
                    or b_specified.get("solution") != sol_str):
                raise ExecutionContractError(
                    "SCIENTIFIC_BINDING_FAILED",
                    f"Dataset {dataset_opt!r} does not bind to requested solution {solution_opt!r}",
                )
            target_dataset = str(dataset_opt)
        try:
            _call(pg, "set", "data", target_dataset)
        except Exception as exc:
            raise ExecutionContractError(
                "SCIENTIFIC_BINDING_FAILED",
                f"Failed to bind dataset {target_dataset!r} for solution {solution_opt!r} on plot group {pg_tag!r}: {exc}",
            ) from exc
    elif dataset_opt is not None:
        d_str = str(dataset_opt)
        if d_str != "none" and d_str not in available_dset_tags:
            raise ExecutionContractError(
                "SCIENTIFIC_BINDING_FAILED",
                f"Dataset {d_str!r} does not exist in model.result.dataset.tags()",
            )
        if d_str != "none":
            dataset_binding = resolve_dataset_binding(model, d_str)
            if (dataset_binding.get("binding_complete") is not True
                    or not isinstance(dataset_binding.get("solution"), str)
                    or not dataset_binding.get("solution")):
                raise ExecutionContractError(
                    "SCIENTIFIC_BINDING_FAILED",
                    f"Dataset {d_str!r} does not resolve to a complete solution binding",
                    stage="validation",
                    details={"dataset": d_str, "binding_error": dataset_binding.get("error")},
                )
        try:
            _call(pg, "set", "data", d_str)
        except Exception as exc:
            raise ExecutionContractError(
                "SCIENTIFIC_BINDING_FAILED",
                f"Failed to set dataset {d_str!r} on plot group {pg_tag!r}: {exc}",
            ) from exc

    for opt_key in ("solnum", "t", "looplevel", "innerinput", "outerinput"):
        if opt_key in options:
            try:
                _call(pg, "set", opt_key, str(options[opt_key]))
            except Exception as exc:
                raise ExecutionContractError(
                    "SCIENTIFIC_BINDING_FAILED",
                    f"Failed to set scientific option {opt_key}={options[opt_key]!r} on plot group {pg_tag!r}: {exc}",
                ) from exc

    try:
        _call(pg, "run")
    except Exception as exc:
        raise ExecutionContractError("RENDER_FAILED", f"plot group {pg_tag!r} could not be run: {exc}") from exc

    if binding_request["mode"] == "explicit":
        try:
            rendered_dataset = str(_call(pg, "getString", "data") or "")
        except Exception as exc:
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN", "rendered plot dataset could not be read back",
                stage="post_dispatch", details={"safe_retry": False},
            ) from exc
        if rendered_dataset != dataset_opt:
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN", "plot group dataset changed during render",
                stage="post_dispatch", details={
                    "requested_dataset": dataset_opt, "plot_group_dataset": rendered_dataset,
                    "safe_retry": False,
                },
            )

    export_list = _call(results, "export")
    exp_tag = f"render_{uuid.uuid4().hex[:8]}"
    try:
        exp = _call(export_list, "create", exp_tag, pg_tag, "Image")
    except Exception:
        exp = _call(export_list, "create", exp_tag, "Image")
        try:
            _call(exp, "set", "sourceobject", pg_tag)
        except Exception:
            try:
                _call(exp, "set", "plotgroup", pg_tag)
            except Exception as exc:
                raise ExecutionContractError(
                    "SCIENTIFIC_BINDING_FAILED",
                    f"Failed to bind plot group {pg_tag!r} to export node {exp_tag!r}: {exc}",
                ) from exc

    staging_bound = False
    bound_prop = None
    for prop in ("pngfilename", "filename"):
        try:
            _call(exp, "set", prop, str(staging_path))
            readback = str(_call(exp, "getString", prop) or "")
            if readback == str(staging_path):
                staging_bound = True
                bound_prop = prop
                break
        except Exception:
            pass

    if not staging_bound:
        raise ExecutionContractError(
            "RENDER_FAILED",
            f"Failed to bind and verify staging destination path on export feature {exp_tag!r}",
        )

    try:
        try:
            _call(exp, "set", "size", "manualweb")
        except Exception:
            try:
                _call(exp, "set", "size", "manual")
            except Exception:
                pass
        try:
            _call(exp, "set", "unit", "px")
            _call(exp, "set", "width", width)
            _call(exp, "set", "height", height)
        except Exception:
            pass
    except Exception:
        pass

    cleanup_failed = False
    cleanup_error = None
    try:
        _call(exp, "run")
    finally:
        try:
            _call(export_list, "remove", exp_tag)
        except Exception as exc:
            cleanup_failed = True
            cleanup_error = str(exc)

    dataset_tag = ""
    try:
        dataset_tag = str(_call(pg, "getString", "data") or "")
    except Exception as exc:
        if binding_request["mode"] == "explicit":
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN", "rendered plot dataset could not be verified",
                stage="post_dispatch", details={"safe_retry": False},
            ) from exc
    if binding_request["mode"] == "explicit" and dataset_tag != dataset_opt:
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN", "plot group dataset changed before image publication",
            stage="post_dispatch", details={
                "requested_dataset": dataset_opt, "plot_group_dataset": dataset_tag,
                "safe_retry": False,
            },
        )

    raw_bytes, sha256, actual_w, actual_h = _stage_and_publish_image(
        store,
        staging_path,
        target_path,
        allow_overwrite=allow_overwrite,
        expected_fmt=fmt,
    )
    b64_str = base64.b64encode(raw_bytes).decode("ascii")

    solnum_val = ""
    try:
        solnum_val = str(_call(pg, "getString", "solnum") or "")
    except Exception:
        pass

    time_val = ""
    try:
        time_val = str(_call(pg, "getString", "t") or "")
    except Exception:
        pass

    looplevel_val = ""
    try:
        looplevel_val = str(_call(pg, "getString", "looplevel") or "")
    except Exception:
        pass

    solution_tag = ""
    solution_binding_data: dict[str, Any] = {}
    solution_state = "NO_DATASET_BINDING"
    if dataset_tag and dataset_tag != "none":
        try:
            solution_binding_data = resolve_dataset_binding(model, dataset_tag)
            s = solution_binding_data.get("solution")
            if s:
                solution_tag = str(s)
            if solution_binding_data.get("binding_complete"):
                try:
                    sol_container = _call(model, "sol")
                    if sol_container and solution_tag:
                        sol_node = _call(sol_container, "get", solution_tag)
                        try:
                            is_init = _call(sol_node, "isInitialized")
                        except Exception as exc:
                            if _worker_failure_unknown(exc):
                                raise
                            solution_state = "UNKNOWN_SOLUTION_STATE"
                        else:
                            solution_state = (
                                "CURRENT_SOLUTION" if is_init else "STALE_SOLUTION"
                            ) if isinstance(is_init, bool) else "UNKNOWN_SOLUTION_STATE"
                    else:
                        solution_state = "UNKNOWN_SOLUTION_STATE"
                except Exception as exc:
                    if _worker_failure_unknown(exc):
                        raise
                    solution_state = "UNKNOWN_SOLUTION_STATE"
            else:
                solution_state = "UNKNOWN_SOLUTION_STATE"
        except Exception as exc:
            if _worker_failure_unknown(exc):
                raise
            solution_state = "UNKNOWN_SOLUTION_STATE"

    expressions: list[str] = []
    units: list[str] = []
    child_features: list[dict[str, Any]] = []
    try:
        feat_container = _call(pg, "feature")
        feat_tags = list(_call(feat_container, "tags") or [])
        for ftag in feat_tags:
            try:
                feat = _call(feat_container, "get", ftag)
                f_type = str(_call(feat, "getType") or "")
                f_expr = ""
                try:
                    f_expr = str(_call(feat, "getString", "expr") or "")
                except Exception:
                    pass
                f_unit = ""
                try:
                    f_unit = str(_call(feat, "getString", "unit") or "")
                except Exception:
                    pass
                if f_expr:
                    expressions.append(f_expr)
                if f_unit:
                    units.append(f_unit)
                child_features.append({
                    "tag": ftag,
                    "type_id": f_type,
                    "expression": f_expr,
                    "unit": f_unit,
                })
            except Exception:
                pass
    except Exception:
        pass

    primary_expr = expressions[0] if expressions else ""
    primary_unit = units[0] if units else ""

    provenance = {
        "model_tag": model_tag,
        "plot_group": pg_tag,
        "dataset": dataset_tag,
        "solution": solution_tag or None,
        "binding_complete": solution_binding_data.get("binding_complete") is True,
        "solution_state": solution_state,
        "solnum": solnum_val,
        "time": time_val,
        "looplevel": looplevel_val,
        "expression": primary_expr,
        "unit": primary_unit,
        "expressions": expressions,
        "units": units,
        "features": child_features,
        "options": dict(options),
    }

    result = {
        "plot_group": pg_tag,
        "file_path": str(target_path),
        "format": fmt,
        "byte_size": len(raw_bytes),
        "sha256": sha256,
        "width": actual_w,
        "height": actual_h,
        "dataset": dataset_tag,
        "solution": solution_tag or None,
        "binding_complete": solution_binding_data.get("binding_complete") is True,
        "solution_state": solution_state,
        "solution_binding": solution_binding_data,
        "solnum": solnum_val,
        "time": time_val,
        "expression": primary_expr,
        "unit": primary_unit,
        "provenance": provenance,
        "image_base64": b64_str,
        "image_mime_type": f"image/{fmt}",
        "artifact_ref": str(target_path),
    }
    if cleanup_failed:
        result["status"] = "RENDER_SUCCEEDED_BUT_MODEL_CLEANUP_FAILED"
        result["cleanup_failed"] = True
        result["cleanup"] = {"cleanup_failed": True, "error": cleanup_error}
        result["execution_state_unknown"] = True
        result["requires_model_reconciliation"] = True
        result["model_dirty"] = True
    return result


def plot_geometry_render(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Render a geometry or mesh sequence to an image artifact."""
    geometry_spec = arguments.get("geometry")
    if not geometry_spec:
        raise ExecutionContractError("INVALID_REQUEST", "plot.geometry_render requires 'geometry'")
    geom_tag = _resolve_tag(geometry_spec)
    mode = str(arguments.get("mode") or "geometry").lower()

    options = arguments.get("options") or {}
    width = int(options.get("width") or 800)
    height = int(options.get("height") or 600)
    if width <= 0 or height <= 0 or width * height > 16 * 1024 * 1024:
        raise ExecutionContractError("INVALID_REQUEST", f"Image dimensions {width}x{height} are invalid or exceed 16M pixel limit")
    fmt = str(options.get("format") or "png").lower()
    if fmt != "png":
        raise ExecutionContractError("INVALID_REQUEST", f"Unsupported image format {fmt!r}: only 'png' is supported")
    dest = options.get("destination")
    if "allow_overwrite" in options:
        raw_ow = options["allow_overwrite"]
        if type(raw_ow) is not bool:
            raise ExecutionContractError("INVALID_REQUEST", f"allow_overwrite must be a boolean, got {type(raw_ow).__name__}")
        allow_overwrite = raw_ow
    else:
        allow_overwrite = False

    root = trusted_project_root(worker)
    store = ArtifactStore(project_root=root)

    if dest:
        target_path = store.resolve_safe_path(dest, allow_overwrite=allow_overwrite)
        if target_path.exists() and not allow_overwrite:
            raise ExecutionContractError("ACCESS_VIOLATION", f"Destination file exists and allow_overwrite is False: {dest}")
    else:
        target_path = store.resolve_safe_path(
            f"g2_artifacts/plots/{geom_tag}_{mode}_{uuid.uuid4().hex[:8]}.{fmt}",
            allow_overwrite=True,
        )
    target_path.parent.mkdir(parents=True, exist_ok=True)
    staging_path = target_path.with_name(f".staging_{uuid.uuid4().hex[:8]}_{target_path.name}")
    if staging_path.exists():
        try: staging_path.unlink()
        except Exception: pass

    model = bound_model(worker, model_tag)
    try:
        if mode == "mesh":
            mesh_seq = _call(model, "mesh", geom_tag)
            img_obj = _call(mesh_seq, "image")
        else:
            geom_seq = _call(model, "geom", geom_tag)
            img_obj = _call(geom_seq, "image")
    except Exception as exc:
        raise node_not_found(f"{mode} {geom_tag!r} could not be resolved for image rendering: {exc}") from exc

    try:
        _call(img_obj, "set", "target", "file")
    except Exception:
        pass
    try:
        _call(img_obj, "set", "imagetype", fmt)
    except Exception:
        pass
    try:
        _call(img_obj, "set", f"{fmt}filename", str(staging_path))
    except Exception:
        pass
    try:
        _call(img_obj, "set", "size", "manualweb")
        _call(img_obj, "set", "width", width)
        _call(img_obj, "set", "height", height)
        _call(img_obj, "set", "antialias", "on")
    except Exception:
        pass

    try:
        _call(img_obj, "export")
    except Exception as exc:
        raise ExecutionContractError("RENDER_FAILED", f"Geometry image export failed: {exc}") from exc

    raw_bytes, sha256, actual_w, actual_h = _stage_and_publish_image(
        store,
        staging_path,
        target_path,
        allow_overwrite=allow_overwrite,
        expected_fmt=fmt,
    )
    b64_str = base64.b64encode(raw_bytes).decode("ascii")

    provenance = {
        "model_tag": model_tag,
        "geometry": geom_tag,
        "mode": mode,
        "width": actual_w,
        "height": actual_h,
        "format": fmt,
        "sha256": sha256,
        "options": dict(options),
    }

    return {
        "geometry": geom_tag,
        "mode": mode,
        "file_path": str(target_path),
        "format": fmt,
        "byte_size": len(raw_bytes),
        "sha256": sha256,
        "width": actual_w,
        "height": actual_h,
        "provenance": provenance,
        "image_base64": b64_str,
        "image_mime_type": f"image/{fmt}",
        "artifact_ref": str(target_path),
    }


# COMSOL Programming Reference, model.view(), Camera Settings (6.4 table 2-145).
# The path ends at the view. Only this adapter selects the camera and its getters.
_CAMERA_GETTERS = {
    "position": "getDoubleArray", "target": "getDoubleArray", "up": "getDoubleArray",
    "rotationpoint": "getDoubleArray", "projection": "getString", "zoomanglefull": "getDouble",
}


def _camera_value(name: str, value: Any) -> Any:
    label = f"camera.{name}"
    if name == "projection":
        if value not in ("perspective", "orthographic"):
            raise ExecutionContractError("INVALID_REQUEST", "camera.projection requires perspective or orthographic")
        return value
    if name == "zoomanglefull":
        angle = require_number(value, label)
        if not 0 < angle < 180:
            raise ExecutionContractError("INVALID_REQUEST", "camera.zoomanglefull must be between 0 and 180 degrees")
        return angle
    if _CAMERA_GETTERS.get(name) != "getDoubleArray":
        raise ExecutionContractError("INVALID_REQUEST", f"unsupported camera property {name!r}")
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ExecutionContractError("INVALID_REQUEST", f"{label} requires three coordinates")
    vector = [require_number(item, label) for item in value]
    if name == "up" and not any(vector):
        raise ExecutionContractError("INVALID_REQUEST", "camera.up must be nonzero")
    return vector


def _camera_readback(camera: Any, names: Iterable[str]) -> dict[str, Any]:
    observed = {}
    for name in names:
        getter = _CAMERA_GETTERS.get(name)
        if getter == "getDoubleArray":
            value = _call(camera, "getDoubleArray", name)
        elif getter == "getString":
            value = _call(camera, "getString", name)
        elif getter == "getDouble":
            value = _call(camera, "getDouble", name)
        else:
            raise ExecutionContractError("INVALID_REQUEST", "unsupported camera property")
        try:
            observed[name] = _camera_value(name, value)
        except ExecutionContractError as exc:
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", f"invalid camera.{name} readback") from exc
    return observed


def _view_target(path: Any) -> tuple[str | None, str]:
    if isinstance(path, Mapping):
        parts = NodePath.from_wire(path, allow_empty=False).segments
        if len(parts) == 1 and parts[0].collection == "view":
            return None, str(parts[0].tag)
        if len(parts) == 2 and parts[0].collection == "component" and parts[1].collection == "view":
            return str(parts[0].tag), str(parts[1].tag)
        raise ExecutionContractError("INVALID_NODE_PATH", "expected a view or component/view NodePath")
    tag = require_string(path, "path").strip().strip("/").removeprefix("result/view/").removeprefix("view/")
    if not tag or "/" in tag:
        raise ExecutionContractError("INVALID_NODE_PATH", "use a view tag or a component/view NodePath")
    return None, tag


def plot_view_manage(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Create/update with definition.camera, or inspect the current 3D camera."""
    action_val = arguments.get("action")
    if not action_val:
        if "properties" in arguments or "definition" in arguments:
            action = "update"
        elif "tag" in arguments or "path" in arguments:
            action = "inspect"
        else:
            action = "list"
    else:
        action = require_string(action_val, "action").lower()

    try:
        component, view_tag = _view_target(arguments.get("path", arguments.get("tag", "view1")))
        if "camera" in arguments or ("definition" in arguments and "properties" in arguments):
            raise ExecutionContractError("INVALID_REQUEST", "use definition.camera and definition.properties")
        definition = require_mapping(arguments.get("definition", arguments.get("properties", {})), "definition")
        props = dict(definition)
        dim = require_int(props.pop("dimension", 3), "dimension", minimum=1, maximum=3) if action == "create" else None
        requested = {}
        if "camera" in props:
            settings = require_mapping(props.pop("camera"), "definition.camera")
            if action not in {"create", "update"} or not settings or dim in (1, 2):
                raise ExecutionContractError("INVALID_REQUEST", "camera requires a nonempty 3D view create or update")
            requested = {name: _camera_value(name, value) for name, value in settings.items()}
            if "position" in requested and requested["position"] == requested.get("target"):
                raise ExecutionContractError("INVALID_REQUEST", "camera.position and target must differ")
        if "properties" in props:
            if len(props) != 1:
                raise ExecutionContractError("INVALID_REQUEST", "do not mix flat and nested view properties")
            props = require_mapping(props["properties"], "definition.properties")
        if "camera" in props or "dimension" in props:
            raise ExecutionContractError("INVALID_REQUEST", "camera and dimension are not view properties")
    except ExecutionContractError as exc:
        raise PreWriteRefusal(exc.code, str(exc)) from exc

    model = bound_model(worker, model_tag)
    owner = _existing_node(_call(model, "component"), component, "component") if component else model
    views = _call(owner, "view")
    result: dict[str, Any] = {"view": view_tag, "view_tag": view_tag}
    if component:
        result["component"] = component

    if action == "list":
        tags = list(_call(views, "tags") or [])
        view_items: list[dict[str, Any]] = []
        for v_tag in tags:
            try:
                v = _call(views, "get", v_tag)
                props = _read_properties(v)
                view_items.append({"tag": v_tag, "properties": props})
            except Exception as exc:
                if _worker_failure_unknown(exc):
                    raise
                view_items.append({"tag": v_tag})
        return {"views": view_items, "total_count": len(view_items)}

    if action in {"inspect", "create", "update"}:
        v = _call(views, "create", view_tag, dim) if action == "create" else _existing_node(views, view_tag, "view")
        camera = None
        if requested or (action == "inspect" and callable(getattr(v, "getSDim", None))):
            actual_dim = _call(v, "getSDim")
            if type(actual_dim) is not int or actual_dim not in (1, 2, 3) or (dim is not None and dim != actual_dim):
                raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "invalid or conflicting view dimension readback")
            result.update(model_tag=model_tag, dimension=actual_dim)
            if requested and actual_dim != 3:
                raise PreWriteRefusal("INVALID_REQUEST", "camera requires a 3D view")
            if actual_dim == 3:
                camera = _call(v, "camera")
                if camera is None:
                    raise ExecutionContractError("API_UNSUPPORTED", "3D view did not expose a camera")
        if action == "inspect":
            if camera is not None:
                result["camera"] = _camera_readback(camera, _CAMERA_GETTERS)
            return {**result, "properties": _read_properties(v)}

        _apply_properties(v, props)
        if requested:
            for name, value in requested.items():
                _call(camera, "set", name, list(value) if isinstance(value, list) else value)
            # A later setter can change an earlier field. Verify the final state.
            observed = _camera_readback(camera, requested)
            match = observed == requested
            result.update(camera=observed, requested_camera=requested, readback_match=match,
                          verification={"scope": "camera", "status": "PASSED" if match else "FAILED"})
            if not match:
                return {**result, "ok": False, "status": "PARTIAL_FAILURE", "error": {
                    "code": "CAMERA_READBACK_MISMATCH",
                    "message": "camera readback differs from the requested settings", "safe_retry": False,
                }}
        if action == "create":
            return {**result, "created": True, "definition": definition}
        return {**result, "updated": True, "properties": props}

    if action == "remove":
        try:
            _call(views, "remove", view_tag)
        except Exception as exc:
            if _worker_failure_unknown(exc):
                raise
            raise node_not_found(f"view {view_tag!r} could not be removed: {exc}") from exc
        return {**result, "removed": True}

    raise ExecutionContractError("API_UNSUPPORTED", f"unsupported view action {action!r}")


# ---------------------------------------------------------------------------
# export.* Operations
# ---------------------------------------------------------------------------

def export_list(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """List export features under result/export."""
    model = bound_model(worker, model_tag)
    results = _call(model, "result")
    export_list_node = _call(results, "export")
    tags = list(_call(export_list_node, "tags") or [])
    items: list[dict[str, Any]] = []

    for tag in tags:
        try:
            exp = _call(export_list_node, "get", tag)
            t_id = ""
            try:
                t_id = str(_call(exp, "getType") or "")
            except Exception as exc:
                if _worker_failure_unknown(exc):
                    raise
                pass
            props = _read_properties(exp)
            items.append({
                "tag": tag,
                "type_id": t_id,
                "properties": props,
            })
        except Exception as exc:
            if _worker_failure_unknown(exc):
                raise
            continue

    return {
        "exports": items,
        "total_count": len(items),
    }


def export_create(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Create an export feature (Image, Plot, Data, etc.)."""
    tag = require_string(arguments.get("tag") or arguments.get("path"), "tag")
    type_id = require_string(arguments.get("type_id"), "type_id")
    definition = arguments.get("definition") or arguments.get("properties") or {}

    model = bound_model(worker, model_tag)
    results = _call(model, "result")
    export_list_node = _call(results, "export")

    props = definition.get("properties") if isinstance(definition, Mapping) and "properties" in definition else definition
    source = props.get("plotgroup") or props.get("sourceobject") if isinstance(props, Mapping) else None

    if source:
        try:
            exp = _call(export_list_node, "create", tag, str(source), type_id)
        except Exception:
            exp = _call(export_list_node, "create", tag, type_id)
    else:
        exp = _call(export_list_node, "create", tag, type_id)

    if isinstance(props, Mapping) and props:
        _apply_properties(exp, props)

    return {
        "tag": tag,
        "type_id": type_id,
        "definition": dict(definition),
    }


def export_update(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Update properties on an existing export feature."""
    path_spec = arguments.get("path") or arguments.get("tag")
    if not path_spec:
        raise ExecutionContractError("INVALID_REQUEST", "export.update requires 'path' or 'tag'")
    tag = _resolve_tag(path_spec)
    definition = arguments.get("definition") or arguments.get("properties") or {}

    model = bound_model(worker, model_tag)
    results = _call(model, "result")
    export_list_node = _call(results, "export")

    exp = _existing_node(export_list_node, tag, "export node")

    props = definition.get("properties") if isinstance(definition, Mapping) and "properties" in definition else definition
    if isinstance(props, Mapping) and props:
        _apply_properties(exp, props)

    return {
        "path": path_spec,
        "tag": tag,
        "definition": dict(definition) if isinstance(definition, Mapping) else {"properties": definition},
        "updated": True,
    }


def export_run(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Run an export feature and check/register the produced file artifact."""
    path_spec = arguments.get("path") or arguments.get("tag")
    if not path_spec:
        raise ExecutionContractError("INVALID_REQUEST", "export.run requires 'path' or 'tag'")
    tag = _resolve_tag(path_spec)

    if "allow_overwrite" in arguments:
        raw_ow = arguments["allow_overwrite"]
        if type(raw_ow) is not bool:
            raise ExecutionContractError("INVALID_REQUEST", f"allow_overwrite must be a boolean, got {type(raw_ow).__name__}")
        allow_overwrite = raw_ow
    else:
        allow_overwrite = False

    model = bound_model(worker, model_tag)
    results = _call(model, "result")
    export_list_node = _call(results, "export")

    exp = _existing_node(export_list_node, tag, "export node")

    # Attempt to read configured destination
    filename = None
    orig_prop_name = None
    for prop in ("filename", "pngfilename", "imagefilename", "datafilename", "txtfilename"):
        try:
            val = _call(exp, "getString", prop)
            if val:
                filename = val
                orig_prop_name = prop
                break
        except Exception:
            pass

    root = trusted_project_root(worker)
    store = ArtifactStore(project_root=root)

    if filename:
        target_path = store.resolve_safe_path(filename, allow_overwrite=True)
    else:
        target_path = store.resolve_safe_path(
            f"g2_artifacts/exports/{tag}_{uuid.uuid4().hex[:8]}.out",
            allow_overwrite=True,
        )
    target_path.parent.mkdir(parents=True, exist_ok=True)
    staging_path = target_path.with_name(f".staging_{uuid.uuid4().hex[:8]}_{target_path.name}")
    if staging_path.exists():
        try: staging_path.unlink()
        except Exception: pass

    # Save original property value for restoration in finally
    orig_val = None
    staging_bound = False
    bound_prop = None
    props_to_try = (orig_prop_name,) if orig_prop_name else ("filename", "pngfilename", "imagefilename", "datafilename", "txtfilename")
    for prop in props_to_try:
        if not prop:
            continue
        try:
            current_val = _call(exp, "getString", prop)
            _call(exp, "set", prop, str(staging_path))
            readback = str(_call(exp, "getString", prop) or "")
            if readback == str(staging_path):
                staging_bound = True
                bound_prop = prop
                orig_val = current_val
                break
        except Exception:
            pass

    if not staging_bound:
        raise ExecutionContractError(
            "EXPORT_BINDING_FAILED",
            f"Failed to bind and verify staging destination path on export feature {tag!r}",
        )

    restore_failed = False
    restore_error = None
    try:
        _call(exp, "run")
    finally:
        if bound_prop and orig_val is not None:
            try:
                _call(exp, "set", bound_prop, orig_val)
                rb = str(_call(exp, "getString", bound_prop) or "")
                if rb != str(orig_val):
                    restore_failed = True
                    restore_error = f"Property readback {rb!r} does not match original {orig_val!r}"
            except Exception as exc:
                restore_failed = True
                restore_error = str(exc)

    suffix = target_path.suffix.lower()
    raw_bytes, sha256, actual_w, actual_h = _stage_and_publish_image(
        store,
        staging_path,
        target_path,
        allow_overwrite=allow_overwrite,
        expected_fmt="png" if suffix == ".png" else "raw",
        missing_error_code="EXPORT_FAILED",
    )
    file_size = len(raw_bytes)

    result_payload: dict[str, Any] = {
        "path": path_spec,
        "tag": tag,
        "ran": True,
        "file_path": str(target_path),
        "byte_size": file_size,
        "sha256": sha256,
        "artifact_ref": str(target_path),
    }

    if suffix == ".png":
        result_payload["image_base64"] = base64.b64encode(raw_bytes).decode("ascii")
        result_payload["image_mime_type"] = "image/png"
        result_payload["width"] = actual_w
        result_payload["height"] = actual_h

    if restore_failed:
        result_payload["status"] = "EXPORT_SUCCEEDED_BUT_PROPERTY_RESTORE_FAILED"
        result_payload["property_restore_failed"] = True
        result_payload["property_restore_error"] = restore_error
        result_payload["execution_state_unknown"] = True
        result_payload["requires_model_reconciliation"] = True
        result_payload["model_dirty"] = True

    return result_payload


def export_remove(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Remove an export feature without deleting the exported file."""
    path_spec = arguments.get("path") or arguments.get("tag")
    if not path_spec:
        raise ExecutionContractError("INVALID_REQUEST", "export.remove requires 'path' or 'tag'")
    tag = _resolve_tag(path_spec)

    model = bound_model(worker, model_tag)
    results = _call(model, "result")
    export_list_node = _call(results, "export")

    try:
        _call(export_list_node, "remove", tag)
    except Exception as exc:
        raise node_not_found(f"failed to remove export node {tag!r}: {exc}") from exc

    return {
        "path": path_spec,
        "tag": tag,
        "removed": True,
    }


# ---------------------------------------------------------------------------
# Published Operations Mapping
# ---------------------------------------------------------------------------

OPERATIONS: dict[str, Any] = {
    "plot.list": plot_list,
    "plot.group_create": plot_group_create,
    "plot.feature_create": plot_feature_create,
    "plot.update": plot_update,
    "plot.remove": plot_remove,
    "plot.render": plot_render,
    "plot.geometry_render": plot_geometry_render,
    "plot.view_manage": plot_view_manage,
    "export.list": export_list,
    "export.create": export_create,
    "export.update": export_update,
    "export.run": export_run,
    "export.remove": export_remove,
}
