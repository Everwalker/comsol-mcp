"""COMSOL-facing implementation for the bounded G2 operation set."""
from __future__ import annotations

import base64
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import math
from pathlib import Path
import time
from typing import Any, Callable, Mapping
from uuid import uuid4

import stat as stat_module

from ._atomic_save import AtomicSaveError, _observed_presence, atomic_save
from ._execution_contract import ExecutionContractError, PreWriteRefusal, canonical_project_path
from ._g2_code import describe_source, execution_result
from ._g2_contract import (
    NodePath, engine_value_spec, property_schema_from_engine, resolve_node_path,
    signature_spec, typed_value_from_engine, validate_property_set,
    validate_typed_value,
)
from ._g2_property_path_guard import require_known_file_path
from ._g2_transactions import INVARIANT_TYPES, TransactionRecord, run_transaction, transaction_fingerprint
from ._platform_win_fs import private_mkdir


NODE_ACTION_FIELDS = {
    "node.create": ({"parent", "collection", "tag", "type_id"}, {"properties"}),
    "node.copy": ({"source", "target_parent", "tag"}, set()),
    "node.remove": ({"path"}, {"cascade", "authorization"}),
    "node.label_set": ({"path", "label"}, set()),
    "node.active_set": ({"path", "active"}, set()),
    "node.move": ({"path"}, {"before", "after"}),
    "node.selection_get": ({"path"}, {"selection_name"}),
    "node.selection_set": ({"path", "selection"}, {"selection_name"}),
}


def validate_node_action(operation: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Structural and TypedValue obligations, independent of an engine receiver."""
    from ._g2_public_api import IDENTITY_FIELDS
    from ._g2_contract import ACCESSOR_METHODS
    required, optional = NODE_ACTION_FIELDS[operation]
    if not isinstance(arguments, Mapping) or set(arguments) - required - optional - IDENTITY_FIELDS or not required <= set(arguments):
        raise PreWriteRefusal("INVALID_REQUEST", f"{operation} has missing or unknown fields")
    body = {key: value for key, value in arguments.items() if key not in IDENTITY_FIELDS}
    for field in ("path", "parent", "source", "target_parent", "before", "after"):
        if field in body:
            if field == "path" and operation == "node.remove":
                from . import _g2_group_remove
                if _g2_group_remove.is_model_root_nodegroup_path(body[field]):
                    continue
            NodePath.from_wire(body[field], allow_empty=field in {"parent", "target_parent", "path"} and operation in {"node.create", "node.copy", "node.selection_get", "node.selection_set", "node.label_set", "node.active_set"})
    for field in ("tag", "type_id", "collection", "selection_name"):
        if field in body and (not isinstance(body[field], str) or not body[field] or any(c in body[field] for c in "/\\\x00")):
            raise PreWriteRefusal("INVALID_REQUEST", f"{field} must be one nonempty tag/type identifier")
    if operation == "node.create":
        if type(body["collection"]) is not str:
            raise PreWriteRefusal("INVALID_NODE_PATH", "collection has no typed path accessor")
        if body["collection"] not in ACCESSOR_METHODS:
            raise PreWriteRefusal("INVALID_NODE_PATH", "collection has no typed path accessor")
        body["properties"] = validate_property_set(body.get("properties", []))
        for item in body["properties"]:
            value = item["value"]
            if value["kind"] in {"int64", "complex128"} or len(value["shape"]) > 2:
                raise PreWriteRefusal("API_UNSUPPORTED", "no reviewed PropFeature setter for this kind/rank")
            signature = value.get("java_signature")
            if signature:
                spec = signature_spec(signature)
                if not spec or spec["kind"] != ("string" if value["kind"] == "expression" else value["kind"]) or spec["rank"] != len(value["shape"]):
                    raise PreWriteRefusal("PROPERTY_TYPE_MISMATCH", "initial property has incompatible exact Java signature")
    elif operation == "node.active_set" and type(body["active"]) is not bool:
        raise PreWriteRefusal("INVALID_REQUEST", "active must be a boolean")
    elif operation == "node.label_set" and not isinstance(body["label"], str):
        raise PreWriteRefusal("INVALID_REQUEST", "label must be a string")
    elif operation == "node.remove":
        body.setdefault("cascade", False)
        if type(body["cascade"]) is not bool:
            raise PreWriteRefusal("INVALID_REQUEST", "cascade must be a boolean")
        if "authorization" in body:
            from . import _g2_general_remove, _g2_group_remove
            if _g2_group_remove.is_model_root_nodegroup_path(body["path"]):
                raise PreWriteRefusal("INVALID_REQUEST", "authorization belongs to the consent-gated ordinary-entity route and never applies to the model-root NodeGroup ungroup",
                                      details={"receiver_accessed": False, "mutation_dispatched": False})
            _g2_general_remove.validate_consent(body["path"], body["authorization"])
    elif operation == "node.move":
        if ("before" in body) == ("after" in body):
            raise PreWriteRefusal("INVALID_REQUEST", "move requires exactly one before/after anchor")
    elif operation == "node.selection_set":
        from ._g3_common import validate_selection_spec
        body["selection"] = validate_selection_spec(body["selection"])
        kind_fields = {
            "named": {"kind", "component", "tag", "geometry_revision"},
            "explicit": {"kind", "component", "geometry", "entity_dimension", "entities", "geometry_revision"},
            "all": {"kind", "component", "geometry", "entity_dimension", "geometry_revision"},
            "inherited": {"kind", "component", "geometry_revision"},
            "objects": {"kind", "component", "geometry", "object_tags", "entity_dimension", "geometry_revision"},
            "spatial": {"kind", "component", "geometry", "entity_dimension", "query", "geometry_revision"},
        }
        if set(body["selection"]) - kind_fields[body["selection"]["kind"]]:
            raise PreWriteRefusal("INVALID_REQUEST", "SelectionSpec contains fields inapplicable to its kind")
    return body


def _public_require(worker: Any, node: Any, interface: str, method: str, parameters: tuple[str, ...],
                    returns: str | None = None):
    from ._g2_public_api import describe_receiver, supports, supports_release
    descriptor = describe_receiver(worker, node)
    if not supports_release(descriptor["runtime_version"]) or not supports(descriptor, interface, method, parameters, returns):
        raise PreWriteRefusal("API_UNSUPPORTED", f"actual public receiver has no reviewed {interface}.{method}{parameters}")
    return descriptor


def _actual_tags(node: Any) -> list[str]:
    tags = _call(node, "tags")
    if not isinstance(tags, (list, tuple)) or not all(isinstance(tag, str) and tag for tag in tags) or len(set(tags)) != len(tags):
        raise PreWriteRefusal("EXECUTION_STATE_UNKNOWN", "typed collection returned invalid actual tags")
    return list(tags)


def _entity_parent(worker: Any, model_tag: str, path: Mapping[str, Any]):
    parsed = NodePath.from_wire(path, allow_empty=False)
    leaf = parsed.segments[-1]
    if leaf.collection is None:
        raise PreWriteRefusal("API_UNSUPPORTED", "action requires a tagged entity, not an accessor/container")
    parent_path = NodePath(parsed.segments[:-1]).as_dict()
    parent = resolve_node_path(_model(worker, model_tag), parent_path)
    container = _call(parent, leaf.collection)
    return parent_path, container, leaf


def prepare_node_action(worker: Any, model_tag: str, operation: str, arguments: Mapping[str, Any], *, model_revision: int | None = None) -> dict[str, Any]:
    """Resolve the actual public capability before taking any new write ticket."""
    from ._g2_public_api import MODEL_ENTITY, describe_receiver, supports, supports_release
    body = validate_node_action(operation, arguments)
    prepared: dict[str, Any] = {"body": body}
    if operation == "node.remove":
        from . import _g2_group_remove
        if body["cascade"] is not False:
            raise PreWriteRefusal("API_UNSUPPORTED", "cascade=true has no reviewed dependency-safe remove adapter",
                                  details={"receiver_accessed": False, "unknown_obligations": ["complete incoming consumer graph", "authorized cascade scope"]})
        if _g2_group_remove.is_model_root_nodegroup_path(body["path"]):
            if body.get("authorization") is not None:
                raise PreWriteRefusal("INVALID_REQUEST", "authorization belongs to the consent-gated ordinary-entity route and never applies to the model-root NodeGroup ungroup",
                                      details={"receiver_accessed": False, "mutation_dispatched": False})
            model = _model(worker, model_tag)
            prepared["group_remove"] = _g2_group_remove.prepare(
                worker, model, body["path"], model_tag=model_tag, model_revision=model_revision
            )
            prepared["descriptor"] = prepared["group_remove"].get("model_descriptor")
            return prepared
        if "authorization" not in body:
            # A removal of an ordinary or nested entity without the exact closed
            # consent keeps the original T13 pre-write refusal: impact scope,
            # incoming consumers, enumeration completeness, and cross-list
            # retention all remain open.  With the consent, the bounded
            # snapshot-compare adapter below carries those obligations openly.
            raise PreWriteRefusal("API_UNSUPPORTED", "no reviewed removal adapter for ordinary or nested entities; the impact scope and incoming-consumer graph are not established, so cross-list retention cannot be proven before the first mutation",
                                  details={"receiver_accessed": False, "known_scope": {"path": body["path"]},
                                           "unknown_obligations": ["public descendant-scope contract for remove(String) per receiver family",
                                                                   "incoming expression/selection/consumer graph (no verified public 6.4 getter)",
                                                                   "provably complete child enumeration for arbitrary receivers",
                                                                   "cross-list retention proof before the first mutation"],
                                           "reviewed_alternative": "model-root NodeGroup structural ungroup only",
                                           "complete": False})
        from . import _g2_general_remove
        prepared["general_remove"] = _g2_general_remove.prepare(
            worker, model_tag, body, model_revision=model_revision)
        prepared["descriptor"] = prepared["general_remove"]["container_descriptor"]
        return prepared
    model = _model(worker, model_tag)
    string = "java.lang.String"
    list_interface = "com.comsol.model.ModelEntityList"
    if operation == "node.create":
        parent = resolve_node_path(model, body["parent"])
        container = _call(parent, body["collection"])
        descriptor = describe_receiver(worker, container)
        owners = ("com.comsol.model.GeomFeatureList", "com.comsol.model.PropFeatureList")
        owner = next((owner for owner in owners if supports(descriptor, owner, "create", (string, string))), None)
        if owner is None:
            raise PreWriteRefusal("API_UNSUPPORTED", "typed list lacks reviewed create(String,String)")
        _public_require(worker, container, owner, "create", (string, string))
        if body["tag"] in _actual_tags(container):
            raise PreWriteRefusal("IDEMPOTENCY_KEY_CONFLICT", "target tag already exists; no identity proof permits overwrite")
        prepared.update(container=container, descriptor=descriptor,
                        target_path={"segments": body["parent"]["segments"] + [{"collection": body["collection"], "tag": body["tag"]}]})
    elif operation == "node.copy":
        source = resolve_node_path(model, body["source"])
        source_parent, source_list, leaf = _entity_parent(worker, model_tag, body["source"])
        target = resolve_node_path(model, body["target_parent"])
        container = _call(target, leaf.collection)
        descriptor = _public_require(worker, container, list_interface, "copy", (string, string))
        if body["tag"] in _actual_tags(container):
            raise PreWriteRefusal("IDEMPOTENCY_KEY_CONFLICT", "copy target tag already exists")
        source_tag_path = leaf.tag
        if source_parent != body["target_parent"]:
            # A tag-only same-list adapter is verified. No unverified formatter
            # turns an implementation model path into a cross-parent tag path.
            raise PreWriteRefusal("API_UNSUPPORTED", "cross-parent tag-path formatter requires native adapter verification")
        from . import _g2_copy_subtree as copy_view
        # Reuse the same resolved source-list receiver; proxy handle equality
        # does not establish native list identity.
        descriptor = _public_require(worker, source_list, list_interface, "copy", (string, string))
        order_before = _actual_tags(source_list)
        if leaf.tag not in order_before or body["tag"] in order_before:
            raise PreWriteRefusal("NODE_NOT_FOUND", "exact copy source/target native tags changed")
        copy_budget = copy_view.new_budget(body["source"])
        source_projection = copy_view.observe(worker, model_tag, body["source"], copy_budget, "source_prepare")
        prepared.update(source=source, container=source_list, descriptor=descriptor, source_tag_path=source_tag_path,
                        order_before=order_before, copy_budget=copy_budget, source_projection=source_projection,
                        target_path={"segments": body["target_parent"]["segments"] + [{"collection": leaf.collection, "tag": body["tag"]}]})
    else:
        node = resolve_node_path(model, body["path"])
        prepared["node"] = node
        if operation in {"node.label_set", "node.active_set"}:
            method, getter, parameter, setter_return, getter_return = (
                ("label", "label", string, MODEL_ENTITY, string) if operation == "node.label_set"
                else ("active", "isActive", "boolean", MODEL_ENTITY, "boolean")
            )
            descriptor = _public_require(worker, node, MODEL_ENTITY, method, (parameter,), setter_return)
            _public_require(worker, node, MODEL_ENTITY, getter, (), getter_return)
            if type(getter) is not str:
                raise PreWriteRefusal("API_UNSUPPORTED", "node setter readback has no reviewed ModelEntity getter")
            if getter not in {"label", "isActive"}:
                raise PreWriteRefusal("API_UNSUPPORTED", "node setter readback has no reviewed ModelEntity getter")
            before = _call(node, getter)
            prepared.update(method=method, getter=getter, before=before, descriptor=descriptor)
        elif operation == "node.move":
            parent_path, container, leaf = _entity_parent(worker, model_tag, body["path"])
            anchor_field = "before" if "before" in body else "after"
            anchor_parent, _, anchor = _entity_parent(worker, model_tag, body[anchor_field])
            if parent_path != anchor_parent or leaf.collection != anchor.collection or leaf.tag == anchor.tag:
                raise PreWriteRefusal("INVALID_NODE_PATH", "move anchor must be another entity in the same actual list")
            descriptor = _public_require(worker, container, "com.comsol.model.IListMove", "move", (string, "int"))
            order = _actual_tags(container)
            if leaf.tag not in order or anchor.tag not in order:
                raise PreWriteRefusal("NODE_NOT_FOUND", "move source/anchor not in actual tags")
            expected = [tag for tag in order if tag != leaf.tag]
            index = expected.index(anchor.tag) + (1 if anchor_field == "after" else 0)
            expected.insert(index, leaf.tag)
            prepared.update(container=container, tag=leaf.tag, index=index, order_before=order, expected_order=expected, descriptor=descriptor)
        else:
            selection_name = body.get("selection_name")
            owner_descriptor = describe_receiver(worker, node)
            if not supports_release(owner_descriptor["runtime_version"]):
                raise PreWriteRefusal("API_UNSUPPORTED", "selection owner runtime version has no reviewed adapter")
            selection_parameters = () if selection_name is None else (string,)
            if not any(supports(owner_descriptor, interface, "selection", selection_parameters) for interface in owner_descriptor["interfaces"]):
                raise PreWriteRefusal("API_UNSUPPORTED", "owner has no exact public selection getter")
            selection = _call(node, "selection", *(() if selection_name is None else (selection_name,)))
            descriptor = describe_receiver(worker, selection)
            if not supports_release(descriptor["runtime_version"]):
                raise PreWriteRefusal("API_UNSUPPORTED", "selection receiver runtime version has no reviewed adapter")
            prepared.update(selection=selection, descriptor=descriptor)
            if operation == "node.selection_set":
                spec = body["selection"]
                segments = NodePath.from_wire(body["path"]).segments
                component = next((segment.tag for segment in segments if segment.collection == "component"), None)
                if spec.get("component") is not None and spec["component"] != component:
                    raise PreWriteRefusal("INVALID_REQUEST", "selection component differs from its actual owner path")
                if "geometry_revision" in spec:
                    raise PreWriteRefusal("API_UNSUPPORTED", "no verified geometric revision getter; model revision is not geometry revision")
                interface = "com.comsol.model.Selection"
                if spec["kind"] in {"spatial", "objects"}:
                    raise PreWriteRefusal("API_UNSUPPORTED", "this local selection adapter does not support spatial/object selection")
                if spec["kind"] == "named":
                    _public_require(worker, selection, "com.comsol.model.LocalSelection", "named", (string,))
                    # Resolve the named dependency in the same component before mutation.
                    _call(_call(model, "component", component), "selection", spec["tag"])
                elif spec["kind"] in {"explicit", "all"}:
                    if "entity_dimension" not in spec:
                        raise PreWriteRefusal("INVALID_REQUEST", "local entity selection needs entity_dimension")
                    geom_parameters = (string, "int") if spec.get("geometry") else ("int",)
                    _public_require(worker, selection, interface, "geom", geom_parameters)
                    _public_require(worker, selection, interface, "set" if spec["kind"] == "explicit" else "all", ("[I",) if spec["kind"] == "explicit" else ())
                    if spec.get("geometry"):
                        _call(_call(model, "component", component), "geom", spec["geometry"])
                else:
                    _public_require(worker, selection, interface, "inherit", ("boolean",))
                    _public_require(worker, selection, interface, "isInheriting", ())
            prepared["owner_descriptor"] = owner_descriptor
    return prepared


def _node_action_data(operation, prepared, model_ref):
    body = prepared["body"]
    path = body.get("path") or prepared.get("target_path")
    return {"schema_version": 1, "operation": operation, "status": "OBSERVED", "complete": True,
            "source_identity": {"model_ref": model_ref}, "evidence": {"descriptor": prepared.get("descriptor")},
            "coverage": [{"path": path, "field": "requested action readback", "status": "VERIFIED"}], "errors": []}


def execute_node_action(worker: Any, model_tag: str, operation: str, prepared: Mapping[str, Any], *,
                        model_ref: Mapping[str, Any], path_guard: Any | None = None) -> dict[str, Any]:
    from ._g3_common import apply_local_selection, selection_state
    body = prepared["body"]
    data = _node_action_data(operation, prepared, model_ref)
    mutation_possible = False
    try:
        if operation == "node.create":
            # type_id is the structural argument passed to create(), not a
            # caller-declared semantic exemption. The resulting getType() is
            # checked below before any initial property setter is called.
            for item in body["properties"]:
                require_known_file_path(body["type_id"], item["name"], item["value"])
            if path_guard is not None:
                # T20 independent-review B1 (2026-11-09) dispatch-boundary re-check.
                # The managed backend already screened these same validated initial
                # property values *before* it took the write ticket, so the normal
                # public route refuses without ever creating the node.  This second
                # pass costs one bounded re-walk of the path-shaped leaves and can
                # only refuse here — strictly before the create call — so the
                # dispatch witness still proves no mutation-class engine call and
                # the refusal keeps its own code instead of degrading into a
                # post-create EXECUTION_STATE_UNKNOWN.  It does NOT close TOCTOU:
                # a same-UID component swap between the pre-dispatch scan and the
                # engine's later use of the value remains an open, recorded
                # limitation — the scan is a mitigation, never a sandbox.
                for item in body["properties"]:
                    path_guard(item["value"], where=f"initial properties[{item['name']!r}]")
            mutation_possible = True
            _call(prepared["container"], "create", body["tag"], body["type_id"])
            data.update(created=True, created_path=prepared["target_path"], type_id=body["type_id"], applied=[], failed=[], not_executed=[])
            created = resolve_node_path(_model(worker, model_tag), prepared["target_path"])
            actual_type = _call(created, "getType")
            data["readback"] = {"type_id": actual_type}
            if actual_type != body["type_id"]:
                raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "created type differs from requested type")
            if body["properties"]:
                # Authoritative property metadata becomes available only now.
                result = property_set(worker, model_tag, prepared["target_path"], body["properties"])
                data.update({key: value for key, value in result.get("data", {}).items() if key in {"applied", "failed", "not_executed"}})
                if not result.get("success"):
                    data["property_result"] = result
                    raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "node exists but initial property writes were incomplete")
            data["dependency_check"] = {"scope": "initial requested properties", "complete": True}
        elif operation == "node.copy":
            from . import _g2_copy_subtree as copy_view
            data["readback"] = {"source_prepare": prepared["source_projection"]}
            before = copy_view.observe(worker, model_tag, body["source"], prepared["copy_budget"], "source_fresh")
            try:
                copy_view.match_observed(prepared["source_projection"], before, body["source"], body["source"])
            except ExecutionContractError as exc:
                raise PreWriteRefusal("API_UNSUPPORTED", "observed copy source changed before mutation", details=exc.details).with_cause(exc) from exc
            order_before = _actual_tags(prepared["container"])
            if order_before != prepared["order_before"]:
                raise PreWriteRefusal("API_UNSUPPORTED", "copy native source list changed before mutation")
            mutation_possible = True
            _call(prepared["container"], "copy", body["tag"], prepared["source_tag_path"])
            order_after = _actual_tags(prepared["container"])
            data["readback"].update(native_order_before=order_before, native_order_after=order_after)
            copy_view.require_copy_order(order_before, order_after, prepared["source_tag_path"], body["tag"])
            after = copy_view.observe(worker, model_tag, prepared["target_path"], prepared["copy_budget"], "target_after")
            data["readback"]["target"] = copy_view.legacy_summary(after, prepared["target_path"])
            source_after = copy_view.observe(worker, model_tag, body["source"], prepared["copy_budget"], "source_after")
            data["readback"]["source_after"] = source_after
            copy_view.match_observed(before, source_after, body["source"], body["source"])
            comparison = copy_view.match_observed(before, after, body["source"], prepared["target_path"])
            data.update(source_path=body["source"], target_path=prepared["target_path"], copy_method="copy(String,String)",
                        source_tag_path=prepared["source_tag_path"],
                        dependency_check={"complete": False, "incoming_complete": False,
                                          "scope": "actual observed recursive typed fields/children/order only; native and reference obligations remain open",
                                          "status": "UNVERIFIED", "observed_comparison": comparison, "budget": prepared["copy_budget"].as_dict()})
            data["readback"]["source"] = copy_view.legacy_summary(before, body["source"])
            data["coverage"].extend(before["coverage"] + after["coverage"] + source_after["coverage"])
            data["errors"].extend(before["errors"] + after["errors"] + source_after["errors"])
            data["complete"] = False
            data["status"] = "INCOMPLETE"
            data["coverage"].append({"path": prepared["target_path"], "field": "complete dependency graph", "status": "UNSUPPORTED", "reason": "no verified public incoming/reference graph getter"})
        elif operation in {"node.label_set", "node.active_set"}:
            method, getter = prepared.get("method"), prepared.get("getter")
            requested = body["label" if operation == "node.label_set" else "active"]
            if type(method) is not str:
                raise PreWriteRefusal("API_UNSUPPORTED", "prepared node setter method is unavailable")
            if method not in {"label", "active"}:
                raise PreWriteRefusal("API_UNSUPPORTED", "prepared node setter method is unavailable")
            if type(getter) is not str:
                raise PreWriteRefusal("API_UNSUPPORTED", "prepared node readback getter is unavailable")
            if getter not in {"label", "isActive"}:
                raise PreWriteRefusal("API_UNSUPPORTED", "prepared node readback getter is unavailable")
            if ((operation == "node.label_set" and (method, getter) != ("label", "label"))
                    or (operation == "node.active_set" and (method, getter) != ("active", "isActive"))):
                raise PreWriteRefusal("API_UNSUPPORTED", "prepared node setter/readback pair is outside the reviewed ModelEntity methods")
            mutation_possible = True
            _call(prepared["node"], method, requested)
            after = _call(prepared["node"], getter)
            if type(after) is not type(requested) or after != requested:
                raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "setter actual typed readback differs from request")
            data.update(path=body["path"], before=prepared["before"], after=after)
            if operation == "node.active_set":
                data["validity_observation"] = {"rebuild_or_solve": "NOT_RUN"}
            else:
                data["requested_label"] = requested
        elif operation == "node.move":
            mutation_possible = True
            index = {"kind": "int32", "shape": [], "data": prepared["index"], "java_signature": "int"}
            _call(prepared["container"], "move", prepared["tag"], index)
            after = _actual_tags(prepared["container"])
            if after != prepared["expected_order"]:
                raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "actual native order differs from the requested move")
            data.update(path=body["path"], anchor=body.get("before", body.get("after")), order_before=prepared["order_before"], order_after=after, index_dispatched=prepared["index"])
        elif operation == "node.remove":
            from . import _g2_general_remove, _g2_group_remove
            def mark_group_remove_dispatch() -> None:
                nonlocal mutation_possible
                mutation_possible = True
            if prepared.get("general_remove") is not None:
                _g2_general_remove.execute(
                    worker, prepared["general_remove"], _model(worker, model_tag), model_ref, data,
                    before_dispatch=mark_group_remove_dispatch
                )
            else:
                _g2_group_remove.execute(
                    worker, prepared["group_remove"], _model(worker, model_tag), model_ref, data,
                    before_dispatch=mark_group_remove_dispatch
                )
        elif operation in {"node.selection_get", "node.selection_set"}:
            selection = prepared["selection"]
            data.update(path=body["path"], selection_name=body.get("selection_name"), public_interfaces=prepared["descriptor"]["interfaces"])
            if operation == "node.selection_set":
                mutation_possible = True
                data["requested"] = body["selection"]
                result = apply_local_selection(selection, worker, model_tag, None, body["selection"], owner=prepared["node"])
                data["applied"] = result["applied"]
            state = selection_state(selection)
            from ._g3_common import require_entity_id_array
            # Never publish an untyped list as COMSOL integer entity IDs.
            if state.get("entities") is not None:
                try:
                    state["entities"] = require_entity_id_array(state["entities"], "selection.entities()", allow_empty=True)
                except ExecutionContractError as exc:
                    state["entities"] = None
                    state["entities_error"] = str(exc)
            if state.get("is_inheriting") is not None and type(state["is_inheriting"]) is not bool:
                state["is_inheriting"] = None
                state["is_inheriting_error"] = "actual getter did not return boolean"
            state["kind"] = ("named" if isinstance(state.get("named"), str) and state["named"]
                             else "inherited" if state.get("is_inheriting") is True else "UNKNOWN")
            state["geometry_revision"] = None
            state["geometry_revision_status"] = "UNVERIFIED_NO_PUBLIC_GETTER"
            data["selection"] = state
            data["readback"] = state
            data.update(complete=False, status="INCOMPLETE")
            data["coverage"].append({"path": body["path"], "field": "geometry_revision/selection-kind", "status": "UNSUPPORTED", "reason": "entity IDs do not prove all versus explicit; no reviewed geometric revision getter"})
            errors = {name: value for name, value in state.items() if name.endswith("_error") and value is not None}
            if errors:
                data["complete"] = False
                data["status"] = "INCOMPLETE"
                data["errors"] = [{"path": body["path"], "field": name, "message": str(value), "stage": "readback", "dispatched": mutation_possible, "mutation_possible": mutation_possible} for name, value in errors.items()]
            if operation == "node.selection_set" and body["selection"]["kind"] == "inherited" and state.get("is_inheriting") is not True:
                raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "inherited selection cannot be confirmed by actual readback")
        else:
            raise PreWriteRefusal("API_UNSUPPORTED", "remove dependency adapter is unavailable")
        return {"success": True, "data": data}
    except Exception as exc:
        if not mutation_possible:
            raise
        data.update(status="UNKNOWN", complete=False)
        if operation == "node.copy":
            data["evidence"]["copy_failure"] = exc.as_dict() if isinstance(exc, ExecutionContractError) else {"cause_type": type(exc).__name__, "message": str(exc)}
        elif operation == "node.remove":
            failure = (
                exc.as_dict() if isinstance(exc, ExecutionContractError)
                else {"cause_type": type(exc).__name__, "message": str(exc),
                      "worker_reply": dict(getattr(exc, "reply", {}) or {})}
            )
            data["evidence"]["general_remove_failure" if prepared.get("general_remove") is not None else "group_remove_failure"] = failure
        data["errors"].append({"code": getattr(exc, "code", "NODE_ACTION_FAILED"), "message": str(exc), "stage": "post_dispatch", "dispatched": True, "mutation_possible": True})
        return {"success": False, "execution_state_unknown": True, "partial_change": True, "data": data,
                "error": {"code": "EXECUTION_STATE_UNKNOWN", "message": str(exc), "safe_retry": False}}


class _UnknownDispatchAttempt:
    """Attempt-local first-UNKNOWN latch with strong retention after failure."""

    __slots__ = ("first_unknown", "first_call", "owners", "skipped_dispatches", "retained")

    def __init__(self, owners: tuple[Any, ...] = ()) -> None:
        self.first_unknown: BaseException | None = None
        self.first_call: dict[str, Any] | None = None
        self.owners: list[Any] = list(owners)
        self.skipped_dispatches: list[dict[str, Any]] = []
        self.retained = False

    def retain(self, *owners: Any) -> None:
        self.owners.extend(owner for owner in owners if owner is not None)

    def latch(self, exc: BaseException, receiver: Any, method: str, args: tuple[Any, ...]) -> None:
        if self.first_unknown is not None:
            return
        self.first_unknown = exc
        self.first_call = {
            "method": method,
            "receiver": receiver,
            "args": args,
            "exception": exc,
        }
        self.retain(receiver, args, exc)
        self.retained = True
        _UNKNOWN_DISPATCH_RETAINED.append(self)

    def block(self, receiver: Any, method: str, args: tuple[Any, ...]) -> BaseException:
        self.skipped_dispatches.append({
            "method": method,
            "receiver_type": type(receiver).__name__,
            "argument_count": len(args),
        })
        assert self.first_unknown is not None
        return self.first_unknown


_UNKNOWN_DISPATCH_CONTEXT: ContextVar[_UnknownDispatchAttempt | None] = ContextVar(
    "comsol_result_unknown_dispatch_attempt", default=None
)
_UNKNOWN_DISPATCH_RETAINED: list[_UnknownDispatchAttempt] = []


@contextmanager
def result_unknown_dispatch_scope(*owners: Any):
    """Fence one result-evaluate attempt after its first structured UNKNOWN.

    Nested scopes reuse the existing attempt. Calls outside this opt-in scope
    retain their historical dispatch and cleanup behavior.
    """
    active = _UNKNOWN_DISPATCH_CONTEXT.get()
    if active is not None:
        active.retain(*owners)
        yield active
        return

    attempt = _UnknownDispatchAttempt(tuple(owners))
    token = _UNKNOWN_DISPATCH_CONTEXT.set(attempt)
    try:
        try:
            yield attempt
        except BaseException:
            if attempt.first_unknown is not None:
                raise attempt.first_unknown
            raise
        else:
            if attempt.first_unknown is not None:
                raise attempt.first_unknown
    finally:
        _UNKNOWN_DISPATCH_CONTEXT.reset(token)


def _retain_unknown_dispatch_owner(*owners: Any) -> None:
    active = _UNKNOWN_DISPATCH_CONTEXT.get()
    if active is not None:
        active.retain(*owners)


def _active_unknown_dispatch_attempt() -> _UnknownDispatchAttempt | None:
    return _UNKNOWN_DISPATCH_CONTEXT.get()


def _latch_unknown_dispatch(exc: BaseException, receiver: Any, method: str,
                            args: tuple[Any, ...] = ()) -> None:
    """Latch a local generation-integrity failure into the active result fence."""
    attempt = _active_unknown_dispatch_attempt()
    if attempt is not None:
        attempt.latch(exc, receiver, method, args)


def _model(worker: Any, model_tag: str) -> Any:
    attempt = _active_unknown_dispatch_attempt()
    if attempt is not None and attempt.first_unknown is not None:
        raise attempt.block(worker, "client.model", (model_tag,))
    try:
        return worker.client().model(model_tag)
    except Exception as exc:
        if attempt is not None and _worker_failure_unknown(exc):
            attempt.latch(exc, worker, "client.model", (model_tag,))
            raise
        raise ExecutionContractError("NODE_NOT_FOUND", f"bound model {model_tag!r} is unavailable") from exc
    except BaseException as exc:
        if attempt is not None:
            attempt.latch(exc, worker, "client.model", (model_tag,))
        raise


def _call(node: Any, method: str, *args: Any) -> Any:
    attempt = _active_unknown_dispatch_attempt()
    if attempt is not None and attempt.first_unknown is not None:
        raise attempt.block(node, method, args)
    try:
        try:
            callback = getattr(node, method)
        except AttributeError as exc:
            if attempt is not None and _worker_failure_unknown(exc):
                raise
            raise ExecutionContractError(
                "API_UNSUPPORTED", f"selected node does not expose {method}()"
            ) from exc
        return callback(*args)
    except ExecutionContractError as exc:
        if attempt is not None and _worker_failure_unknown(exc):
            attempt.latch(exc, node, method, args)
        raise
    except Exception as exc:
        if attempt is not None and _worker_failure_unknown(exc):
            attempt.latch(exc, node, method, args)
            raise
        # The worker's reply carries the engine's own exception text; keep a
        # bounded copy so an engine refusal stays diagnosable instead of being
        # flattened into a bare exception-class name.
        detail = str(exc)
        if len(detail) > 600:
            detail = detail[:600] + "…(truncated)"
        raise ExecutionContractError("ENGINE_CALL_FAILED", f"COMSOL {method} call failed: {type(exc).__name__}: {detail}") from exc
    except BaseException as exc:
        if attempt is not None:
            attempt.latch(exc, node, method, args)
        raise


# ---------------------------------------------------------------------------
# R02: complete node discovery, per-level pagination, errors and budgets.
# ---------------------------------------------------------------------------

_CURSOR_VERSION = 1

# Authoritative child-collection candidates for the installed COMSOL 6.4
# API surface (verified by javap of the installed
# apiplugins/com.comsol.api_1.0.0.jar: Model, ModelNode/Component, Material,
# Results, GeomSequence, MeshSequence, Physics, Study, SolverSequence).  A
# node exposes a subset; an absent accessor means "this node does not support
# this collection" and is omitted, while every other probe failure is
# reported in ``errors`` and never silently turned into an empty list.
COLLECTION_CANDIDATES: tuple[dict[str, str], ...] = (
    {"collection": "component", "method": "component"},
    {"collection": "geom", "method": "geom"},
    {"collection": "mesh", "method": "mesh"},
    {"collection": "physics", "method": "physics"},
    {"collection": "material", "method": "material"},
    {"collection": "propertyGroup", "method": "propertyGroup"},
    {"collection": "func", "method": "func"},
    {"collection": "variable", "method": "variable"},
    {"collection": "selection", "method": "selection"},
    {"collection": "coordSystem", "method": "coordSystem"},
    {"collection": "cpl", "method": "cpl"},
    {"collection": "pair", "method": "pair"},
    {"collection": "multiphysics", "method": "multiphysics"},
    {"collection": "feature", "method": "feature"},
    {"collection": "study", "method": "study"},
    {"collection": "sol", "method": "sol"},
    {"collection": "dataset", "method": "dataset"},
    {"collection": "numerical", "method": "numerical"},
    {"collection": "table", "method": "table"},
    {"collection": "export", "method": "export"},
    {"collection": "view", "method": "view"},
    {"collection": "extraDim", "method": "extraDim"},
)

_SEARCH_BUDGET_LIMITS = {"max_nodes": (1, 100_000), "max_seconds": (0.0, 600.0), "max_rpc": (1, 1_000_000)}
_DEFAULT_SEARCH_BUDGET = {"max_nodes": 2000, "max_seconds": 20.0, "max_rpc": 5000}


def _sha256_json(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _worker_generation(worker: Any) -> int | None:
    try:
        return int(worker.generation)
    except Exception:
        return None


def _cursor_context(worker: Any, model_tag: str, model_revision: int | None, kind: str, scope_hash: str) -> dict[str, Any]:
    return {"v": _CURSOR_VERSION, "kind": kind, "model_tag": str(model_tag),
            "worker_generation": _worker_generation(worker), "model_revision": model_revision,
            "scope_hash": scope_hash}


def _cursor_encode(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _cursor_decode(cursor: Any) -> dict[str, Any]:
    if not isinstance(cursor, str) or not cursor.strip():
        raise ExecutionContractError("INVALID_CURSOR", "cursor must be a non-empty string")
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8"))
    except Exception as exc:  # malformed base64 or JSON
        raise ExecutionContractError("INVALID_CURSOR", "cursor is not a valid continuation token") from exc
    if not isinstance(payload, dict) or payload.get("v") != _CURSOR_VERSION:
        raise ExecutionContractError("INVALID_CURSOR", "cursor has an unsupported format or version")
    return payload


def _cursor_verify(payload: Mapping[str, Any], expected: Mapping[str, Any]) -> None:
    """Reject a cursor that belongs to another model epoch or another query.

    A stale cursor is never silently restarted from the first item: the caller
    must re-issue the request deliberately.
    """
    for field in ("kind", "model_tag", "worker_generation", "model_revision", "scope_hash"):
        if payload.get(field) != expected.get(field):
            raise ExecutionContractError("CURSOR_STALE", f"cursor is stale or belongs to another query ({field} changed)")


def _worker_failure_code(exc: BaseException) -> str | None:
    """Extract the structured worker failure code from an exception chain."""
    seen: set[int] = set()
    cause: BaseException | None = exc
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        failure = getattr(cause, "failure", None)
        if isinstance(failure, Mapping) and isinstance(failure.get("code"), str):
            return str(failure["code"])
        reply = getattr(cause, "reply", None)
        if isinstance(reply, Mapping) and isinstance(reply.get("code"), str):
            return str(reply["code"])
        cause = cause.__cause__
    return None


def _worker_failure_unknown(exc: BaseException) -> bool:
    """Read an explicit unknown-state signal from a worker failure chain.

    The Java worker can return a normal engine error code together with
    ``execution_state_unknown=true`` when the engine may have started the
    operation.  Callers must preserve that bit even when a later readback is
    readable; the readback describes the observation, not whether the failed
    operation completed.  A Worker timeout or an exception without a
    structured failure code is also unresolved. Human-readable messages do
    not determine the outcome.
    """
    from ._java_worker import JavaWorkerError, JavaWorkerTimeout, _structured_worker_unknown

    seen: set[int] = set()
    cause: BaseException | None = exc
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if (isinstance(cause, JavaWorkerTimeout)
                or (isinstance(cause, JavaWorkerError)
                    and (not isinstance(cause.failure.get("code"), str)
                         or not cause.failure.get("code")))
                or _structured_worker_unknown({
            name: getattr(cause, name, None) for name in (
                "code", "execution_state_unknown", "engine_state_unknown", "failure", "reply", "details")
        })):
            return True
        cause = cause.__cause__
    return False


def _unsupported_collection(exc: ExecutionContractError) -> bool:
    """True when the node simply does not expose the probed accessor."""
    if exc.code == "API_UNSUPPORTED":
        return True
    return _worker_failure_code(exc) in {"METHOD_NOT_APPLICABLE"}


def _discovery_unknown_error(exc: BaseException, context: str) -> ExecutionContractError:
    """Abort record for one structured UNKNOWN inside a discovery operation.

    Only the structured signals already read by ``_worker_failure_unknown``
    (the explicit ``EXECUTION_STATE_UNKNOWN`` code, an
    ``execution_state_unknown``/``engine_state_unknown`` record, or a cause
    chain carrying one) qualify; message text alone never does.  Callers must
    raise this immediately: after the first UNKNOWN the operation performs no
    further dispatch to that worker and never reports completeness.
    """
    if isinstance(exc, ExecutionContractError) and exc.code == "EXECUTION_STATE_UNKNOWN":
        return exc
    wrapped = ExecutionContractError("EXECUTION_STATE_UNKNOWN", f"{context}: {exc}")
    wrapped.__cause__ = exc
    return wrapped


def _parse_search_budget(value: Any) -> dict[str, Any]:
    budget = dict(_DEFAULT_SEARCH_BUDGET)
    if value is None:
        return budget
    if not isinstance(value, Mapping):
        raise ExecutionContractError("INVALID_REQUEST", "budget must be an object")
    unknown = sorted(set(value) - set(_SEARCH_BUDGET_LIMITS))
    if unknown:
        raise ExecutionContractError("INVALID_REQUEST", f"budget has unsupported fields: {', '.join(unknown)}")
    for name, (low, high) in _SEARCH_BUDGET_LIMITS.items():
        if name not in value:
            continue
        item = value[name]
        if isinstance(item, bool) or not isinstance(item, (int, float)) or not low <= item <= high:
            raise ExecutionContractError("INVALID_REQUEST", f"budget.{name} is outside its supported range")
        budget[name] = int(item) if name != "max_seconds" else float(item)
    return budget


_MODEL_ENTITY_LIST = "com.comsol.model.ModelEntityList"
_ORDER_WITNESS_MAX_MEMBERS = 500


def _order_failure(stage: str, exc: Exception | None = None, *, code: str | None = None,
                   message: str | None = None) -> dict[str, Any]:
    detail = message if message is not None else (str(exc) if exc is not None else "")
    if len(detail) > 600:
        detail = detail[:600] + "…(truncated)"
    error_code = code or getattr(exc, "code", None) or (type(exc).__name__ if exc is not None else "UNVERIFIED")
    return {"stage": stage, "code": str(error_code),
            "error_type": type(exc).__name__ if exc is not None else None,
            "message": detail}


def _solver_feature_order_witness(worker: Any, solver_node: Any, solver_path: Mapping[str, Any],
                                  children: list[dict[str, Any]], *, listing_complete: bool
                                  ) -> tuple[dict[str, Any], int]:
    """Read one actual solver feature-list order twice through its typed receiver.

    Child display order remains the existing tag-sorted order. The witness is
    separate and never inferred from that display list. The two stable samples
    are not an atomic snapshot relative to other clients.
    """
    calls = 0
    base = {"schema": "COMSOL_MODEL_ENTITY_LIST_INDEX_ORDER_WITNESS_V1",
            "order_status": "UNVERIFIED", "path": dict(solver_path), "collection": "feature",
            "max_members": _ORDER_WITNESS_MAX_MEMBERS,
            "sample_atomicity": "TWO_STABLE_SAMPLES_NOT_ATOMIC_TO_OTHER_CLIENTS",
            "receiver_reused_for_all_reads": True,
            "tags_before": None, "index_samples": [], "tags_after": None,
            "ordered_tags": None, "tag_indices": None, "receiver": None,
            "provenance_failure": None}

    def fail(stage: str, exc: Exception | None = None, *, code: str | None = None,
             message: str | None = None) -> tuple[dict[str, Any], int]:
        result = dict(base)
        result["provenance_failure"] = _order_failure(stage, exc, code=code, message=message)
        return result, calls

    if not listing_complete:
        return fail("children_listing", code="CHILDREN_LISTING_INCOMPLETE",
                    message="the filtered public child listing is incomplete or paginated")
    try:
        calls += 1
        collection = _call(solver_node, "feature")
    except Exception as exc:
        return fail("feature_collection", exc)
    if collection is None:
        return fail("feature_collection", code="COLLECTION_PROBE_FAILED",
                    message="feature accessor returned null")
    try:
        calls += 1
        descriptor = _public_require(worker, collection, _MODEL_ENTITY_LIST, "index",
                                     ("java.lang.String",), returns="int")
    except Exception as exc:
        return fail("public_descriptor", exc)
    try:
        calls += 1
        raw_tags = _call(collection, "tags")
    except Exception as exc:
        return fail("tags_before", exc)

    def exact_tags(value: Any) -> list[str] | None:
        if (not isinstance(value, (list, tuple)) or
                not all(type(tag) is str and tag for tag in value) or
                len(set(value)) != len(value)):
            return None
        return list(value)

    tags_before = exact_tags(raw_tags)
    if tags_before is None:
        return fail("tags_before", code="INVALID_TAG_INVENTORY",
                    message="ModelEntityList.tags() must return unique nonempty strings")
    base["tags_before"] = list(tags_before)
    if len(tags_before) > _ORDER_WITNESS_MAX_MEMBERS:
        return fail("member_bound", code="ORDER_WITNESS_MEMBER_LIMIT",
                    message=f"feature list has {len(tags_before)} members; index witness limit is {_ORDER_WITNESS_MAX_MEMBERS}")
    child_tags = [row.get("tag") for row in children]
    if (any(type(tag) is not str or not tag for tag in child_tags) or
            sorted(child_tags) != sorted(tags_before)):
        return fail("children_tag_binding", code="CHILDREN_TAG_SET_MISMATCH",
                    message="the exact solver feature tags differ from the filtered node.children listing")

    def read_sample(stage: str) -> list[dict[str, Any]]:
        nonlocal calls
        sample: list[dict[str, Any]] = []
        base["index_samples"].append(sample)
        for tag in tags_before:
            calls += 1
            value = _call(collection, "index", tag)
            if type(value) is not int:
                raise ExecutionContractError("INVALID_ORDER_INDEX",
                    f"index({tag!r}) returned {type(value).__name__}, expected exact int")
            if value < 0:
                raise ExecutionContractError("INVALID_ORDER_INDEX",
                    f"index({tag!r}) returned negative index {value}")
            sample.append({"tag": tag, "index": value})
        values = [row["index"] for row in sample]
        if len(set(values)) != len(values) or sorted(values) != list(range(len(tags_before))):
            raise ExecutionContractError("INVALID_ORDER_INDEX",
                f"{stage} indices are not a unique contiguous 0..n-1 permutation")
        return sample

    try:
        first = read_sample("index_sample_1")
    except Exception as exc:
        return fail("index_sample_1", exc)
    try:
        second = read_sample("index_sample_2")
    except Exception as exc:
        return fail("index_sample_2", exc)
    if first != second:
        return fail("index_stability", code="INDEX_SAMPLE_CHANGED",
                    message="ModelEntityList.index(String) changed between the two samples")
    try:
        calls += 1
        raw_after = _call(collection, "tags")
    except Exception as exc:
        return fail("tags_after", exc)
    tags_after = exact_tags(raw_after)
    base["tags_after"] = list(tags_after) if tags_after is not None else None
    if tags_after != tags_before:
        return fail("tags_stability", code="TAG_INVENTORY_CHANGED",
                    message="ModelEntityList.tags() changed between the before/after observations")

    ordered = [row["tag"] for row in sorted(first, key=lambda row: row["index"])]
    worker_generation = getattr(worker, "generation", None)
    base.update({"order_status": "VERIFIED_STABLE_TWO_SAMPLES",
                 "receiver": {"interface": _MODEL_ENTITY_LIST, "method": "index",
                              "parameters": ["java.lang.String"], "returns": "int",
                              "runtime_version": descriptor["runtime_version"],
                              "runtime_version_raw": descriptor["runtime_version_raw"],
                              "runtime_version_format": descriptor["runtime_version_format"],
                              "java_type": getattr(collection, "java_type", None),
                              "worker_generation": worker_generation if type(worker_generation) is int else None},
                 "tag_indices": first, "ordered_tags": ordered})
    return base, calls


def _collect_children(worker: Any, node: Any, *, collection: str | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Return (rows, errors, rpc_calls) for one node.

    Production workers expose ``probe_children`` (one engine-side batch).
    Fixture/plain workers fall back to per-collection proxy probing; that path
    is intentionally more chatty and reports its actual call count. An
    explicit collection filter is applied before either worker path; omitting
    it preserves the original all-collection probe and its completeness rules.
    """
    candidates = ([dict(row) for row in COLLECTION_CANDIDATES]
                  if collection is None else
                  [dict(row) for row in COLLECTION_CANDIDATES
                   if row["collection"] == collection])
    if not candidates:
        raise ExecutionContractError("INVALID_REQUEST", "collection is not a supported child collection")
    batch = getattr(worker, "probe_children", None)
    if callable(batch):
        return _children_from_batch_reply(batch(node, candidates))
    return _probe_children_via_node(node, candidates)


def _normalise_child_row(row: Any) -> dict[str, Any] | None:
    if not isinstance(row, Mapping):
        return None
    collection = row.get("collection")
    if not isinstance(collection, str) or not collection:
        return None
    if row.get("accessor") is True:
        return {"collection": collection, "tag": None, "accessor": True}
    tag = row.get("tag")
    if not isinstance(tag, str) or not tag:
        return None
    return {"collection": collection, "tag": tag}


def _normalise_child_errors(value: Any) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    if not isinstance(value, list):
        return errors
    for row in value:
        if isinstance(row, Mapping):
            errors.append({"collection": str(row.get("collection", "")), "code": str(row.get("code", "PROBE_FAILED")),
                           "message": str(row.get("message", ""))})
    return errors


def _children_from_batch_reply(reply: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    if not isinstance(reply, Mapping) or not isinstance(reply.get("children"), list) or not isinstance(reply.get("errors", []), list):
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "worker children probe returned an invalid reply")
    rows = [row for row in (_normalise_child_row(item) for item in reply["children"]) if row is not None]
    return rows, _normalise_child_errors(reply.get("errors")), 1


def _probe_children_via_node(node: Any, candidates: list[Mapping[str, str]] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Probe child collections through one node's proxy accessors.

    A structured UNKNOWN from any probe aborts the whole operation via
    ``_discovery_unknown_error``: no further candidate is dispatched and the
    caller cannot report a complete listing.  Genuine absence stays omitted,
    other probe failures are recorded and probing continues.
    """
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    rpc = 0
    for spec in (COLLECTION_CANDIDATES if candidates is None else candidates):
        collection = spec["collection"]
        method = spec["method"]
        rpc += 1
        try:
            if type(method) is not str:
                raise ExecutionContractError("API_UNSUPPORTED", f"unreviewed child-collection accessor {method!r}")
            if method not in {
                "component", "geom", "mesh", "physics", "material", "propertyGroup",
                "func", "variable", "selection", "coordSystem", "cpl", "pair",
                "multiphysics", "feature", "study", "sol", "dataset", "numerical",
                "table", "export", "view", "extraDim",
            }:
                raise ExecutionContractError("API_UNSUPPORTED", "unreviewed child-collection accessor")
            container = _call(node, method)
        except ExecutionContractError as exc:
            if _worker_failure_unknown(exc):
                raise _discovery_unknown_error(exc, f"{collection} collection probe")
            if not _unsupported_collection(exc):
                errors.append({"collection": collection, "code": _worker_failure_code(exc) or exc.code, "message": str(exc)})
            continue
        if container is None:
            errors.append({"collection": collection, "code": "COLLECTION_PROBE_FAILED", "message": "accessor returned null"})
            continue
        rpc += 1
        try:
            tags = _call(container, "tags")
        except ExecutionContractError as exc:
            if _worker_failure_unknown(exc):
                raise _discovery_unknown_error(exc, f"{collection} tags probe")
            if _unsupported_collection(exc):
                # A zero-arg accessor that returns a node (for example a Work
                # Plane's inner geometry) rather than a tag container.
                rows.append({"collection": collection, "tag": None, "accessor": True})
            else:
                errors.append({"collection": collection, "code": "TAGS_PROBE_FAILED", "message": str(exc)})
            continue
        for tag in list(tags or []):
            rows.append({"collection": collection, "tag": str(tag)})
    return rows, errors, rpc


def _safe_node_field(node: Any, method: str) -> str | None:
    try:
        value = _call(node, method)
    except Exception:
        return None
    return None if value is None else str(value)


def _discovery_node_field(node: Any, method: str, errors: list[dict[str, Any]] | None) -> str | None:
    """Read one identity getter inside a discovery walk, classifying its failure.

    * genuine absence (API_UNSUPPORTED / METHOD_NOT_APPLICABLE) stays tolerated
      and yields no error row;
    * a completed ordinary failure is recorded as an explicit error row so the
      enclosing search cannot claim completeness;
    * a structured UNKNOWN aborts the whole operation through
      ``_discovery_unknown_error`` — no further dispatch after the first
      UNKNOWN, and never a match silently dropped as if the getter were absent.
    """
    try:
        value = _call(node, method)
    except Exception as exc:
        if _worker_failure_unknown(exc):
            raise _discovery_unknown_error(exc, f"node {method} getter")
        code = getattr(exc, "code", None) or "ENGINE_CALL_FAILED"
        absent = code == "API_UNSUPPORTED" or _worker_failure_code(exc) == "METHOD_NOT_APPLICABLE"
        if not absent and errors is not None and len(errors) < 50:
            errors.append({"collection": "@node", "code": str(code),
                           "message": f"identity getter {method}() failed: {exc}"})
        return None
    return None if value is None else str(value)


def _matches_query(node: Any, query: Mapping[str, Any], path_tag: str | None = None,
                   errors: list[dict[str, Any]] | None = None) -> tuple[bool, str | None, str | None, str | None]:
    tag = _discovery_node_field(node, "tag", errors)
    if (tag is None or not tag) and path_tag:
        tag = path_tag
    type_id = _discovery_node_field(node, "getType", errors)
    label = _discovery_node_field(node, "label", errors)
    if "tag" in query and query.get("tag") != tag:
        return False, tag, type_id, label
    wanted_type = query.get("type_id", query.get("type"))
    if ("type_id" in query or "type" in query) and wanted_type != type_id:
        return False, tag, type_id, label
    if "label" in query and query.get("label") != label:
        return False, tag, type_id, label
    return True, tag, type_id, label


def _segment_for_row(row: Mapping[str, Any]) -> dict[str, str]:
    if row.get("accessor"):
        return {"accessor": str(row["collection"])}
    return {"collection": str(row["collection"]), "tag": str(row["tag"])}


def _walk_from_reply(reply: Any) -> dict[str, Any]:
    """Validate the worker `walk` reply before it reaches the wire result."""
    if not isinstance(reply, Mapping):
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "worker walk returned an invalid reply")
    raw_matches, raw_errors = reply.get("matches"), reply.get("errors", [])
    visited, complete, truncated = reply.get("visited"), reply.get("complete"), reply.get("truncated_reason")
    if not isinstance(raw_matches, list) or not isinstance(raw_errors, list):
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "worker walk reply has invalid lists")
    if isinstance(visited, bool) or not isinstance(visited, int) or visited < 0 or not isinstance(complete, bool):
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "worker walk reply has invalid counters")
    if truncated is not None and not isinstance(truncated, str):
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "worker walk reply has an invalid truncation reason")
    results: list[dict[str, Any]] = []
    for row in raw_matches:
        if not isinstance(row, Mapping) or not isinstance(row.get("segments"), list):
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "worker walk match row is invalid")
        segments: list[dict[str, Any]] = []
        for segment in row["segments"]:
            if not isinstance(segment, Mapping):
                raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "worker walk segment is invalid")
            if set(segment) == {"accessor"}:
                segments.append({"accessor": str(segment["accessor"])})
            elif set(segment) == {"collection", "tag"}:
                segments.append({"collection": str(segment["collection"]), "tag": str(segment["tag"])})
            else:
                raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "worker walk segment has an unsupported shape")
        results.append({"path": {"segments": segments}, "tag": row.get("tag"),
                        "type_id": row.get("type_id"), "label": row.get("label")})
    return {"results": results, "errors": _normalise_child_errors(raw_errors), "visited": visited,
            "complete": complete, "truncated_reason": truncated}


def _walk_fixture(worker: Any, node: Any, query: Mapping[str, Any], budget: Mapping[str, Any], skip_visited: int, limit: int) -> dict[str, Any]:
    """Deterministic BFS for fixture/plain workers without a batch walk.

    Semantics match the worker `walk` command: one visit per node, children of
    a node sorted by (collection, tag), a visit counter that re-walks the
    prefix for a resumed cursor, and budgets that only charge *new* nodes.
    """
    queue: deque[tuple[Any, list[dict[str, Any]]]] = deque([(node, [])])
    visited = 0
    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    truncated: str | None = None
    complete = False
    rpc = 0
    started = time.monotonic()
    while queue:
        if visited - skip_visited >= budget["max_nodes"]:
            truncated = "node_budget"; break
        if time.monotonic() - started > budget["max_seconds"]:
            truncated = "time_budget"; break
        if rpc >= budget["max_rpc"]:
            truncated = "rpc_budget"; break
        current, segments = queue.popleft()
        visited += 1
        if visited > skip_visited:
            path_tag = segments[-1].get("tag") if segments and isinstance(segments[-1], Mapping) else None
            matched, tag, type_id, label = _matches_query(current, query, path_tag=path_tag, errors=errors)
            if matched:
                results.append({"path": {"segments": list(segments)}, "tag": tag, "type_id": type_id, "label": label})
                if len(results) >= limit:
                    truncated = "match_limit"; break
        rows, probe_errors, probe_rpc = _probe_children_via_node(current)
        rpc += probe_rpc
        for row in probe_errors:
            if len(errors) < 50:
                errors.append(row)
        for row in rows:
            if len(queue) + visited - skip_visited > budget["max_nodes"]:
                break
            try:
                child_collection = row["collection"]
                if row.get("accessor"):
                    if type(child_collection) is not str:
                        raise ExecutionContractError("API_UNSUPPORTED", "unreviewed child-collection accessor")
                    if child_collection not in {
                        "component", "geom", "mesh", "physics", "material", "propertyGroup",
                        "func", "variable", "selection", "coordSystem", "cpl", "pair",
                        "multiphysics", "feature", "study", "sol", "dataset", "numerical",
                        "table", "export", "view", "extraDim",
                    }:
                        raise ExecutionContractError("API_UNSUPPORTED", "unreviewed child-collection accessor")
                    child = _call(current, child_collection)
                else:
                    if type(child_collection) is not str:
                        raise ExecutionContractError("API_UNSUPPORTED", "unreviewed child-collection accessor")
                    if child_collection not in {
                        "component", "geom", "mesh", "physics", "material", "propertyGroup",
                        "func", "variable", "selection", "coordSystem", "cpl", "pair",
                        "multiphysics", "feature", "study", "sol", "dataset", "numerical",
                        "table", "export", "view", "extraDim",
                    }:
                        raise ExecutionContractError("API_UNSUPPORTED", "unreviewed child-collection accessor")
                    child = _call(current, child_collection, row["tag"])
            except ExecutionContractError as exc:
                if _worker_failure_unknown(exc):
                    raise _discovery_unknown_error(exc, "child resolve")
                if len(errors) < 50:
                    errors.append({"collection": row["collection"], "code": "CHILD_RESOLVE_FAILED", "message": str(exc)})
                continue
            queue.append((child, segments + [_segment_for_row(row)]))
    else:
        complete = True
    return {"results": results, "errors": errors, "visited": visited, "complete": complete, "truncated_reason": truncated}


def inspect_node(worker: Any, model_tag: str, path: Mapping[str, Any], *, include_values: bool = False,
                 include_properties: bool = True) -> dict[str, Any]:
    if type(include_values) is not bool:
        raise ExecutionContractError("INVALID_REQUEST", "include_values must be a boolean")
    if type(include_properties) is not bool:
        raise ExecutionContractError("INVALID_REQUEST", "include_properties must be a boolean")
    if include_values and not include_properties:
        raise ExecutionContractError(
            "INVALID_REQUEST", "include_values requires include_properties=true")
    model = _model(worker, model_tag)
    node = resolve_node_path(model, path)
    parsed_path = NodePath.from_wire(path)
    result: dict[str, Any] = {"path": parsed_path.as_dict()}
    for field, method in (("tag", "tag"), ("label", "label"), ("type_id", "getType")):
        try: result[field] = str(_call(node, method))
        except ExecutionContractError: result[field] = None
    if include_properties:
        result["properties"] = property_schema_from_engine(node)["properties"]
    else:
        result["properties_requested"] = False
        result["properties_status"] = "NOT_REQUESTED"
        if parsed_path.segments and parsed_path.segments[-1].collection == "physics":
            try:
                identifier = _call(node, "identifier")
            except ExecutionContractError as exc:
                # An accessor this node does not carry is a definite readback
                # gap, never an unresolved engine state.  ``_call`` reports a
                # missing accessor as API_UNSUPPORTED and an accessor that
                # raises AttributeError when invoked as a determinate
                # ENGINE_CALL_FAILED whose cause is that AttributeError; both
                # mean the same thing for this optional Physics getter.
                unavailable = (exc.code == "API_UNSUPPORTED"
                               or (exc.code == "ENGINE_CALL_FAILED"
                                   and isinstance(exc.__cause__, AttributeError)))
                if not unavailable:
                    raise
                result.update({
                    "identifier": None,
                    "identifier_status": "UNAVAILABLE",
                    "identifier_unavailable_reason": "API_UNSUPPORTED",
                })
            else:
                if isinstance(identifier, str) and identifier.strip():
                    result.update({"identifier": identifier, "identifier_status": "OBSERVED",
                                   "identifier_unavailable_reason": None})
                else:
                    result.update({"identifier": None, "identifier_status": "UNAVAILABLE",
                                   "identifier_unavailable_reason": "INVALID_OR_EMPTY_READBACK"})
    if include_values:
        # Reuse the authoritative typed getter path.  Generic PropFeature.get
        # is intentionally not used: it can collapse an empty vector and an
        # expression into an ambiguous JSON value.
        result["values"] = property_get(worker, model_tag, path,
                                        [str(prop["name"]) for prop in result["properties"]])["properties"]
    return result


def children_node(worker: Any, model_tag: str, path: Mapping[str, Any], *, cursor: str | None = None,
                  limit: int = 100, model_revision: int | None = None,
                  collection: str | None = None) -> dict[str, Any]:
    """List every child of one node with per-level pagination.

    One worker batch per call on the production path.  ``complete`` is true
    only when this page is the last one and every collection probe succeeded;
    ``errors`` lists probe failures explicitly instead of turning them into an
    empty list.  A structured ``EXECUTION_STATE_UNKNOWN`` probe failure aborts
    the whole call: no further probe is dispatched to the worker and the
    operation surfaces as ``EXECUTION_STATE_UNKNOWN`` rather than as a merely
    incomplete listing.  A cursor is bound to the model epoch (worker
    generation and managed revision) and to the exact children list; a stale
    cursor is rejected, never restarted from the first child.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
        raise ExecutionContractError("INVALID_REQUEST", "limit must be between 1 and 500")
    if collection is not None and (not isinstance(collection, str)
                                   or collection not in {row["collection"] for row in COLLECTION_CANDIDATES}):
        raise ExecutionContractError("INVALID_REQUEST", "collection is not a supported child collection")
    model = _model(worker, model_tag)
    node = resolve_node_path(model, path)
    parsed = NodePath.from_wire(path)
    rows, errors, rpc_calls = _collect_children(worker, node, collection=collection)
    if collection is not None and (
            any(row.get("collection") != collection for row in rows)
            or any(row.get("collection") != collection for row in errors)):
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN", "worker children probe returned a collection outside the requested filter")
    rows.sort(key=lambda row: (row["collection"], row.get("tag") or ""))
    list_hash = _sha256_json(rows)
    scope = (parsed.as_dict() if collection is None else
             {"path": parsed.as_dict(), "collection_filter": collection})
    scope_hash = _sha256_json(scope)
    offset = 0
    if cursor is not None:
        payload = _cursor_decode(cursor)
        _cursor_verify(payload, _cursor_context(worker, model_tag, model_revision, "children", scope_hash))
        if payload.get("list_sha256") != list_hash:
            raise ExecutionContractError("CURSOR_STALE", "the node's children changed since the cursor was issued")
        offset = payload.get("offset")
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= len(rows):
            raise ExecutionContractError("INVALID_CURSOR", "cursor offset is invalid")
    page = rows[offset:offset + limit]
    next_offset = offset + len(page)
    next_cursor = None
    if next_offset < len(rows):
        payload = _cursor_context(worker, model_tag, model_revision, "children", scope_hash)
        payload.update({"list_sha256": list_hash, "offset": next_offset, "total": len(rows)})
        next_cursor = _cursor_encode(payload)
    complete = next_cursor is None and not errors
    collection_order = None
    if (collection == "feature" and len(parsed.segments) == 1
            and parsed.segments[0].collection == "sol"):
        collection_order, order_rpc_calls = _solver_feature_order_witness(
            worker, node, parsed.as_dict(), rows,
            listing_complete=(complete and cursor is None))
        rpc_calls += order_rpc_calls
    result = {"path": parsed.as_dict(), "children": page, "next_cursor": next_cursor,
              "total": len(rows), "complete": complete, "truncated": next_cursor is not None,
              "incomplete": bool(errors), "errors": errors, "rpc_calls": rpc_calls}
    if collection is not None:
        result["collection_filter"] = collection
    if collection_order is not None:
        result["collection_order"] = collection_order
    return result


def find_nodes(worker: Any, model_tag: str, query: Mapping[str, Any], *, root: Mapping[str, Any] | None = None,
               limit: int = 100, cursor: str | None = None, model_revision: int | None = None,
               budget: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Search the node tree with a deterministic, resumable walk.

    The production worker executes the walk inside one engine-side call
    (``walk_nodes``); fixture/plain workers use an equivalent Python BFS.  A
    resumed cursor re-walks the already-visited prefix (re-validated against
    the model epoch) and continues with new nodes only, so budgets are not
    consumed twice.  Search interruption due to ordinary probe or getter
    errors is reported as ``errors`` with ``complete=false``; it is never
    reported as NOT_FOUND.  A page with such errors has no continuation
    cursor: a later clean page cannot establish coverage of the gap.  Start
    a fresh search instead.  A structured ``EXECUTION_STATE_UNKNOWN`` failure
    aborts the walk immediately: no further dispatch follows it, and the
    operation surfaces as ``EXECUTION_STATE_UNKNOWN``.
    """
    if not isinstance(query, Mapping):
        raise ExecutionContractError("INVALID_REQUEST", "query must be an object")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
        raise ExecutionContractError("INVALID_REQUEST", "limit must be between 1 and 500")
    parsed_budget = _parse_search_budget(budget)
    root = root or {"segments": []}
    parsed_root = NodePath.from_wire(root)
    scope_hash = _sha256_json({"query": dict(query), "root": parsed_root.as_dict()})
    skip_visited = 0
    if cursor is not None:
        payload = _cursor_decode(cursor)
        _cursor_verify(payload, _cursor_context(worker, model_tag, model_revision, "find", scope_hash))
        skip_visited = payload.get("visited")
        if isinstance(skip_visited, bool) or not isinstance(skip_visited, int) or skip_visited < 0:
            raise ExecutionContractError("INVALID_CURSOR", "cursor visit counter is invalid")
    model = _model(worker, model_tag)
    node = resolve_node_path(model, parsed_root)
    walker = getattr(worker, "walk_nodes", None)
    if callable(walker):
        reply = walker(node, query=dict(query), candidates=list(COLLECTION_CANDIDATES),
                       max_nodes=parsed_budget["max_nodes"], max_seconds=parsed_budget["max_seconds"],
                       skip_visited=skip_visited, limit=limit)
        data = _walk_from_reply(reply)
    else:
        data = _walk_fixture(worker, node, dict(query), parsed_budget, skip_visited, limit)
    base_segments = parsed_root.as_dict()["segments"]
    results = data["results"]
    if base_segments:
        results = [{"path": {"segments": base_segments + row["path"]["segments"]}, "tag": row.get("tag"),
                    "type_id": row.get("type_id"), "label": row.get("label")} for row in results]
    complete = bool(data["complete"]) and not data["errors"]
    next_cursor = None
    if data["truncated_reason"] is not None and not data["errors"]:
        payload = _cursor_context(worker, model_tag, model_revision, "find", scope_hash)
        payload.update({"visited": data["visited"]})
        next_cursor = _cursor_encode(payload)
    return {"results": results, "count": len(results), "complete": complete,
            "truncated": data["truncated_reason"] is not None, "truncated_reason": data["truncated_reason"],
            "incomplete": not complete, "next_cursor": next_cursor, "errors": data["errors"],
            "visited": data["visited"], "budget": parsed_budget,
            "status": "SUCCEEDED" if complete else "INCOMPLETE"}


def property_schema(worker: Any, model_tag: str, path: Mapping[str, Any], name: str | None = None) -> dict[str, Any]:
    return property_schema_from_engine(resolve_node_path(_model(worker, model_tag), path), name,
                                        probe_has_property=name is not None)


def _is_deterministic_nonfinite_property_read_failure(exc: BaseException) -> bool:
    candidate: BaseException | None = exc
    for _ in range(4):
        reply = getattr(candidate, "reply", None)
        failure = reply.get("failure") if isinstance(reply, Mapping) else None
        if (
            isinstance(reply, Mapping) and reply.get("type") == "call"
            and reply.get("status") == "FAILED" and isinstance(failure, Mapping)
            and failure.get("code") == "NON_FINITE_JSON_VALUE"
            and failure.get("non_finite_property_read") is True
            and failure.get("execution_state_unknown") is False
            and failure.get("post_dispatch") is True
            and "serialization_failed" not in failure
        ):
            return True
        candidate = getattr(candidate, "__cause__", None)
        if candidate is None:
            break
    return False


def property_get(worker: Any, model_tag: str, path: Mapping[str, Any], names: list[str]) -> dict[str, Any]:
    if not isinstance(names, list) or not names or not all(isinstance(name, str) and name for name in names):
        raise ExecutionContractError("INVALID_REQUEST", "names must be a non-empty array of strings")
    node = resolve_node_path(_model(worker, model_tag), path)
    # A full ``properties()`` enumeration is one remote Worker round trip per
    # metadata field for every property.  ``property_get`` is often called
    # once per candidate property, so enumerating the complete table here can
    # exhaust the local TCP ephemeral-port pool before the actual getter is
    # reached.  Query only the requested properties, with one schema request
    # per distinct name, while preserving duplicate names in the response.
    schemas = {
        name: property_schema_from_engine(node, name)
        for name in dict.fromkeys(names)
    }
    values = []
    for name in names:
        row = schemas.get(name)
        if not row or row.get("metadata_status") != "KNOWN":
            raise ExecutionContractError("API_UNSUPPORTED", f"authoritative value metadata is unavailable for property {name!r}")
        getter, kind, rank = row.get("getter"), row.get("kind"), row.get("shape_rank")
        if type(getter) is not str:
            raise ExecutionContractError("API_UNSUPPORTED", f"property {name!r} has unsupported value metadata")
        if not isinstance(kind, str) or not isinstance(rank, int):
            raise ExecutionContractError("API_UNSUPPORTED", f"property {name!r} has unsupported value metadata")
        if getter not in {
            "getBoolean", "getBooleanArray", "getBooleanMatrix",
            "getInt", "getIntArray", "getIntMatrix",
            "getDouble", "getDoubleArray", "getDoubleMatrix",
            "getString", "getStringArray", "getStringMatrix",
        }:
            raise ExecutionContractError("API_UNSUPPORTED", f"property {name!r} has unsupported value metadata")
        try:
            raw = _call(node, getter, name)
        except Exception as exc:
            if _is_deterministic_nonfinite_property_read_failure(exc):
                raise ExecutionContractError(
                    "API_UNSUPPORTED",
                    "COMSOL property readback contains a non-finite numeric value",
                    stage="post_dispatch",
                    details={"property": name, "readback": "NON_FINITE",
                             "non_finite_property_read": True,
                             "execution_state_unknown": False, "post_dispatch": True},
                ) from exc
            raise
        typed = typed_value_from_engine(raw, kind=kind)
        if len(typed["shape"]) != rank:
            raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", f"getter {getter} returned a value with an unexpected rank")
        typed["java_signature"] = row.get("java_signature")
        values.append({"name": name, "value": typed})
    return {"path": NodePath.from_wire(path).as_dict(), "properties": values}


def _schemas_for(node: Any, properties: list[dict[str, Any]], *,
                 on_probe_error: Callable[[Exception, str], None] | None = None) -> dict[str, dict[str, Any]]:
    # As in ``property_get``, keep the metadata query bounded by the caller's
    # requested names.  This also ensures a multi-property setter does not
    # perform an unrelated whole-node enumeration before validating input.
    by_name = {
        name: property_schema_from_engine(node, name, on_probe_error=on_probe_error)
        for name in dict.fromkeys(
            item.get("name") for item in properties if isinstance(item, Mapping) and isinstance(item.get("name"), str)
        )
    }
    out: dict[str, dict[str, Any]] = {}
    for item in properties:
        row = by_name.get(item["name"], {})
        if row.get("metadata_status") == "KNOWN":
            out[item["name"]] = {
                "kind": row.get("kind"), "shape_rank": row.get("shape_rank"),
                "java_signature": row.get("java_signature"), "getter": row.get("getter"),
                "allowed_values": row.get("allowed_values"),
                "metadata_status": "KNOWN",
            }
        else:
            out[item["name"]] = {"metadata_status": "UNKNOWN"}
    return out


# COMSOL stores a PropFeature expression as Java String text and has no
# engine-side "expression" kind.  The recorded comparison rule therefore
# treats expression/string as one textual semantic kind and still requires
# byte-equal text: a COMSOL-normalized expression (whitespace, units) is
# reported as a mismatch so the caller can reconcile, never silently
# accepted.  Numeric comparisons are exact unless the caller passes an
# explicit ``numeric_tolerance``; no implicit tolerance exists.
_TEXTUAL_KINDS = frozenset({"string", "expression"})


def _typed_readback_comparison(requested: Mapping[str, Any], returned: Mapping[str, Any], *, numeric_tolerance: float | None = None) -> dict[str, Any]:
    """Return a small record describing why a typed round trip matched.

    The only cross-kind equivalence is expression<->string, which mirrors the
    engine's storage representation and is recorded in the result instead of
    being an implicit widening.
    """
    requested_kind, returned_kind = requested.get("kind"), returned.get("kind")
    record: dict[str, Any] = {"requested_kind": requested_kind, "returned_kind": returned_kind}
    if requested.get("shape") != returned.get("shape"):
        return {**record, "matched": False, "rule": "shape_mismatch"}
    if requested_kind == returned_kind:
        rule = "exact"
    elif requested_kind in _TEXTUAL_KINDS and returned_kind in _TEXTUAL_KINDS:
        rule = "exact_text_expression_string_mapping"
    else:
        return {**record, "matched": False, "rule": "kind_mismatch"}
    if requested.get("data") == returned.get("data"):
        return {**record, "matched": True, "rule": rule}
    requested_data, returned_data = requested.get("data"), returned.get("data")
    if (rule == "exact" and requested_kind == "float64" and numeric_tolerance is not None
            and isinstance(requested_data, (int, float)) and not isinstance(requested_data, bool)
            and isinstance(returned_data, (int, float)) and not isinstance(returned_data, bool)
            and math.isfinite(float(requested_data)) and math.isfinite(float(returned_data))
            and abs(float(requested_data) - float(returned_data)) <= float(numeric_tolerance)):
        return {**record, "matched": True, "rule": "explicit_numeric_tolerance", "numeric_tolerance": float(numeric_tolerance)}
    return {**record, "matched": False, "rule": rule + "_data_mismatch"}


def _typed_readback_matches(requested: Mapping[str, Any], returned: Mapping[str, Any]) -> bool:
    """Compare the parts of a scalar/vector property contract we can prove."""
    return bool(_typed_readback_comparison(requested, returned)["matched"])


def _actual_node_type_id_for_file_property(node: Any) -> str:
    """Read the resolved engine node's structural type; never use caller hints."""
    try:
        type_id = _call(node, "getType")
    except Exception as exc:
        if _worker_failure_unknown(exc):
            if isinstance(exc, ExecutionContractError) and exc.code == "EXECUTION_STATE_UNKNOWN":
                raise
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                "the resolved node's getType() read ended in an unresolved Worker state",
                stage="post_dispatch",
                details={"probe": "getType", "cause_type": type(exc).__name__,
                         "cause_code": getattr(exc, "code", None)},
            ) from exc
        if not isinstance(exc, ExecutionContractError) or exc.code != "API_UNSUPPORTED":
            raise
        raise PreWriteRefusal(
            "API_UNSUPPORTED",
            "the engine did not provide an authoritative node type for filename semantics",
        ) from exc
    if not isinstance(type_id, str) or not type_id:
        raise PreWriteRefusal(
            "API_UNSUPPORTED",
            "the engine returned no authoritative node type for filename semantics",
        )
    return type_id


def property_set(worker: Any, model_tag: str, path: Mapping[str, Any], properties: list[dict[str, Any]],
                 *, path_guard: Any | None = None,
                 on_probe_error: Callable[[Exception, str], None] | None = None) -> dict[str, Any]:
    node = resolve_node_path(_model(worker, model_tag), path)
    return _property_set_resolved(node, path, properties, path_guard=path_guard, on_probe_error=on_probe_error)


def _property_set_resolved(node: Any, path: Mapping[str, Any], properties: list[dict[str, Any]],
                           *, path_guard: Any | None = None,
                           on_probe_error: Callable[[Exception, str], None] | None = None) -> dict[str, Any]:
    """Apply the same property checks to an already verified internal node."""
    node_type_id = (
        _actual_node_type_id_for_file_property(node)
        if any(isinstance(item, Mapping) and item.get("name") == "filename" for item in properties)
        else None
    )
    for item in properties:
        if isinstance(item, Mapping):
            require_known_file_path(node_type_id, item.get("name"), item.get("value"))
    schemas = _schemas_for(node, properties, on_probe_error=on_probe_error)
    for item in properties:
        row = schemas.get(item.get("name")) if isinstance(item, Mapping) else None
        if not row or row.get("metadata_status") != "KNOWN":
            # An unknown property can only be written when the caller carries
            # an explicit, supported Java signature.  This keeps unknown
            # metadata fail-closed while still allowing a versioned adapter
            # to operate on a property absent from a particular COMSOL build.
            raw_value = item.get("value") if isinstance(item, Mapping) else None
            signature = raw_value.get("java_signature") if isinstance(raw_value, Mapping) else None
            sig = signature_spec(signature)
            if sig is None or sig["kind"] != raw_value.get("kind"):
                label = item.get("name") if isinstance(item, Mapping) else "<invalid>"
                raise PreWriteRefusal("API_UNSUPPORTED", f"authoritative value metadata is unavailable for property {label!r}")
            schemas[item["name"]] = {"kind": sig["kind"], "shape_rank": sig["rank"],
                                      "java_signature": signature, "metadata_status": "EXPLICIT"}
    validated = validate_property_set(properties, schemas=schemas)
    for item in validated:
        if item["value"]["kind"] == "int64":
            raise PreWriteRefusal("API_UNSUPPORTED", "COMSOL PropFeature has no verified int64 setter overload")
        row = schemas[item["name"]]
        # A caller-supplied signature is not a substitute for authoritative
        # property metadata.  Without a verified getter we cannot prove the
        # write's target or read back its resulting shape, so reject before the
        # first setter call rather than mutating and discovering that later.
        if type(row.get("getter")) is not str or row.get("getter") not in {
            "getBoolean", "getBooleanArray", "getBooleanMatrix",
            "getInt", "getIntArray", "getIntMatrix",
            "getDouble", "getDoubleArray", "getDoubleMatrix",
            "getString", "getStringArray", "getStringMatrix",
        }:
            raise PreWriteRefusal("API_UNSUPPORTED", f"property {item['name']!r} has no authoritative readback getter")
        if not item["value"].get("java_signature"):
            item["value"]["java_signature"] = row.get("java_signature")
    if path_guard is not None:
        # T20 path-shape partial mitigation: screen every typed value (plain
        # strings and array/matrix string leaves) for every property BEFORE
        # the first set() dispatch, so one crossing item cannot mutate the
        # engine before a later item is refused.  A caller-supplied explicit
        # Java signature (EXPLICIT metadata route) does not exempt a value
        # from this adjudication.  A None screen means the guard is not wired
        # at THIS call site.  Since the 2026-11-09 B1 fix every public managed
        # write route supplies one: node.property_set/index/entry pass it here,
        # and managed node.create screens the same validated initial properties
        # before the write ticket and the create mutation (plus a re-check in
        # execute_node_action), so this function's post-create internal call
        # only ever receives pre-screened values.  Before that fix the create
        # route really did reach a None screen; the old comment claiming None
        # was "never a public managed route" was false and has been removed.
        # A still-unwired None is only reachable from direct adapter-level
        # callers, which carry their own all-or-nothing obligation.
        for item in validated:
            path_guard(item["value"], where=f"properties[{item['name']!r}]")
    applied, failed, not_executed = [], [], []
    execution_state_unknown = False
    for index, item in enumerate(validated):
        dispatch_started = False
        try:
            dispatch_started = True
            _call(node, "set", item["name"], item["value"])
            row = schemas[item["name"]]
            getter = row.get("getter")
            if type(getter) is not str:
                raise PreWriteRefusal("API_UNSUPPORTED", "property readback getter is unavailable")
            if not getter:
                raise PreWriteRefusal("API_UNSUPPORTED", "property readback getter is unavailable")
            if getter not in {
                "getBoolean", "getBooleanArray", "getBooleanMatrix",
                "getInt", "getIntArray", "getIntMatrix",
                "getDouble", "getDoubleArray", "getDoubleMatrix",
                "getString", "getStringArray", "getStringMatrix",
            }:
                raise PreWriteRefusal("API_UNSUPPORTED", "property readback getter is unavailable")
            readback = _call(node, getter, item["name"])
            typed_readback = typed_value_from_engine(readback, kind=row.get("kind"))
            typed_readback["java_signature"] = row.get("java_signature")
            comparison = _typed_readback_comparison(item["value"], typed_readback)
            if not comparison["matched"]:
                execution_state_unknown = True
                failed.append({"name": item["name"], "error": "property readback did not match requested kind/shape/data",
                               "readback": typed_readback, "comparison": comparison, "partial_change": True,
                               "execution_state_unknown": True})
                not_executed.extend(validated[index + 1:])
                break
            applied.append({"name": item["name"], "value": item["value"], "readback": typed_readback,
                            "readback_match": True, "comparison": comparison})
        except Exception as exc:
            execution_state_unknown |= dispatch_started
            failed.append({"name": item["name"], "error": str(exc),
                           "partial_change": bool(applied) or dispatch_started,
                           "execution_state_unknown": dispatch_started})
            not_executed.extend(validated[index + 1:])
            break
    success = not failed
    return {"success": success, "data": {"path": NodePath.from_wire(path).as_dict(), "applied": applied, "failed": failed, "not_executed": not_executed},
            "error": None if success else {"code": "EXECUTION_STATE_UNKNOWN" if execution_state_unknown else "ENGINE_CALL_FAILED",
                                             "message": "one or more property assignments failed", "safe_retry": False},
            "partial_change": bool(applied) or execution_state_unknown, "execution_state_unknown": execution_state_unknown,
            "applied": applied}


# ---------------------------------------------------------------------------
# R03: indexed/keyed writes require a real positional readback.
# ---------------------------------------------------------------------------

# PropFeature's indexed getters, verified by javap against the installed
# COMSOL 6.4.0.293 apiplugins/com.comsol.api_1.0.0.jar:
# getString/getDouble/getInt/getBoolean(String, int) read the value stored at
# an index position.  Keyed properties are read with
# getEntryKeys(String) -> String[] plus getEntryKeyIndex(String, String) -> int:
# that pair, never the request payload, is the authority for which key exists
# and at which position the indexed getter reads.
_INDEXED_GETTERS = {"boolean": "getBoolean", "int32": "getInt", "float64": "getDouble",
                    "string": "getString", "expression": "getString"}


def _typed_readback(node: Any, getter: str, name: str, kind: str | None, *args: Any) -> dict[str, Any]:
    if type(getter) is not str:
        raise ExecutionContractError("API_UNSUPPORTED", "property readback getter is unavailable")
    if getter not in {
        "getBoolean", "getBooleanArray", "getBooleanMatrix",
        "getInt", "getIntArray", "getIntMatrix",
        "getDouble", "getDoubleArray", "getDoubleMatrix",
        "getString", "getStringArray", "getStringMatrix",
    }:
        raise ExecutionContractError("API_UNSUPPORTED", "property readback getter is outside the reviewed value getters")
    raw = _call(node, getter, name, *args)
    return typed_value_from_engine(raw, kind=kind)


def _flatten_positions(value: Any, prefix: tuple[int, ...] = ()) -> dict[tuple[int, ...], Any]:
    """Map every scalar of a rectangular value to its positional index."""
    positions: dict[tuple[int, ...], Any] = {}
    if isinstance(value, list):
        for index, item in enumerate(value):
            positions.update(_flatten_positions(item, prefix + (index,)))
        return positions
    if prefix:
        positions[prefix] = value
    return positions


def _indexed_shape_change(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any] | None:
    before_shape, after_shape = list(before.get("shape") or []), list(after.get("shape") or [])
    return None if before_shape == after_shape else {"before": before_shape, "after": after_shape}


def _indexed_write_verification(before: Mapping[str, Any], after: Mapping[str, Any], indices: list[int],
                                requested: Mapping[str, Any], kind: str | None) -> dict[str, Any]:
    """Compare a ``setIndex`` write with the engine's own positional readback.

    The record always names the target positions, the observed target value,
    every changed/removed non-target position and any engine-side shape change.
    A target that cannot be located in the observed value is a failure, never a
    silent pass.
    """
    record: dict[str, Any] = {
        "scope": "indexed_element_and_non_target_positions",
        "indices": list(indices), "requested": dict(requested),
        "before": dict(before), "after": dict(after),
        "shape_change": _indexed_shape_change(before, after),
        "appended_positions": [], "removed_positions": [], "changed_positions": [],
        "target_positions": [], "target_comparison": None,
        "observed": None, "expected": dict(requested), "unchanged": None,
        "status": "FAIL", "reason": "not_evaluated",
    }
    shape_after = list(after.get("shape") or [])
    data_after = after.get("data")
    requested_rank = len(requested.get("shape") or [])

    def not_locatable(reason: str, detail: str) -> dict[str, Any]:
        record.update(reason=reason, detail=detail, observed=dict(after))
        return record

    if len(indices) == 2:
        if len(shape_after) != 2 or not isinstance(data_after, list):
            return not_locatable("target_not_locatable", "matrix cell write read back a non-matrix value")
        row_index, column_index = indices
        if not (0 <= row_index < len(data_after) and 0 <= column_index < len(data_after[row_index])):
            return not_locatable("target_not_locatable", "observed matrix does not contain the requested cell")
        observed_raw: Any = data_after[row_index][column_index]
        target_positions = {(row_index, column_index)}
    elif requested_rank == 1:
        if len(shape_after) != 2 or not isinstance(data_after, list):
            return not_locatable("target_not_locatable", "row assignment read back a non-matrix value")
        row_index = indices[0]
        if not 0 <= row_index < len(data_after):
            return not_locatable("target_not_locatable", "observed matrix does not contain the requested row")
        observed_raw = list(data_after[row_index])
        target_positions = {(row_index, column) for column in range(len(data_after[row_index]))}
    else:
        if len(shape_after) != 1 or not isinstance(data_after, list):
            return not_locatable("target_not_locatable", "vector element write read back a non-vector value")
        row_index = indices[0]
        if not 0 <= row_index < len(data_after):
            return not_locatable("target_not_locatable", "observed vector does not contain the requested index")
        observed_raw = data_after[row_index]
        target_positions = {(row_index,)}

    observed = typed_value_from_engine(observed_raw, kind=kind)
    comparison = _typed_readback_comparison(requested, observed)
    record["observed"] = observed
    record["target_comparison"] = comparison
    record["target_positions"] = sorted(list(position) for position in target_positions)
    positions_before = _flatten_positions(before.get("data"))
    positions_after = _flatten_positions(data_after)
    record["appended_positions"] = sorted(list(position) for position in positions_after if position not in positions_before)
    record["removed_positions"] = sorted(list(position) for position in positions_before if position not in positions_after)
    record["changed_positions"] = sorted(
        list(position) for position, value in positions_before.items()
        if position in positions_after and position not in target_positions and positions_after[position] != value
    )
    record["unchanged"] = not record["changed_positions"] and not record["removed_positions"]
    if not comparison["matched"]:
        record.update(reason="target_element_mismatch")
        return record
    if record["changed_positions"] or record["removed_positions"]:
        record.update(reason="non_target_positions_changed")
        return record
    record.update(status="PASS", reason=None)
    return record


def _indexed_envelope(*, path: Mapping[str, Any], name: str, indices: list[int], value: Mapping[str, Any],
                      readback: dict[str, Any] | None, verification: Mapping[str, Any] | None,
                      verification_scope: Mapping[str, Any], error: Mapping[str, Any] | None,
                      dispatch_error: bool) -> dict[str, Any]:
    """Uniform applied/failed/not_executed envelope for a single indexed write."""
    verified = bool(verification and verification.get("status") == "PASS")
    unknown = bool(dispatch_error)
    row = {"name": name, "indices": list(indices), "value": value, "readback": readback,
           "readback_match": verified, "verification": verification, "partial_change": True}
    applied = [row] if verified else []
    failed = [] if verified else [{**row, "error": (error or {}).get("message", "indexed write was not verified"),
                                   "execution_state_unknown": unknown}]
    return {
        "success": verified,
        "data": {"path": NodePath.from_wire(path).as_dict(), "name": name, "indices": list(indices),
                 "value": value, "readback": readback, "applied": applied, "failed": failed,
                 "not_executed": [], "verification": verification, "verification_scope": dict(verification_scope),
                 "shape_change": (verification or {}).get("shape_change") if verification else None},
        "error": None if verified else dict(error or {"code": "VERIFICATION_FAILED",
                                                     "message": "indexed write was not verified by engine readback",
                                                     "safe_retry": False}),
        "partial_change": not verified,
        "execution_state_unknown": unknown,
        "applied": applied,
    }


def property_index_set(worker: Any, model_tag: str, path: Mapping[str, Any], name: str, indices: list[int], value: Mapping[str, Any],
                       *, path_guard: Any | None = None) -> dict[str, Any]:
    if not isinstance(indices, list) or not indices or not all(isinstance(item, int) and not isinstance(item, bool) and item >= 0 for item in indices):
        raise PreWriteRefusal("INVALID_REQUEST", "indices must be non-negative integers")
    node = resolve_node_path(_model(worker, model_tag), path)
    node_type_id = _actual_node_type_id_for_file_property(node) if name == "filename" else None
    require_known_file_path(node_type_id, name, value)
    row = property_schema_from_engine(node, name)
    if row.get("metadata_status") != "KNOWN":
        supplied = value.get("java_signature") if isinstance(value, Mapping) else None
        if signature_spec(supplied) is None:
            raise PreWriteRefusal("API_UNSUPPORTED", f"authoritative value metadata is unavailable for property {name!r}")
        row = {"kind": signature_spec(supplied)["kind"], "shape_rank": None,
               "java_signature": supplied, "metadata_status": "EXPLICIT"}
    row_rank = row.get("shape_rank")
    if isinstance(row_rank, int) and ((row_rank == 0) or (row_rank == 1 and len(indices) == 2) or (row_rank == 2 and len(indices) not in (1, 2))):
        raise PreWriteRefusal("PROPERTY_TYPE_MISMATCH", f"indexed assignment does not match property rank {row_rank}")
    expected_rank = 0 if len(indices) == 2 else (max(0, int(row_rank) - 1) if isinstance(row_rank, int) else None)
    expected = {"kind": row.get("kind"), "shape_rank": expected_rank}
    typed = validate_typed_value(value, expected=expected)
    if typed["kind"] == "int64":
        raise PreWriteRefusal("API_UNSUPPORTED", "COMSOL PropFeature has no verified int64 indexed setter overload")
    if not typed.get("java_signature"):
        base_signatures = {
            ("boolean", 0): "boolean", ("int32", 0): "int", ("int64", 0): "long",
            ("float64", 0): "double", ("string", 0): "java.lang.String",
            ("expression", 0): "java.lang.String",
            ("boolean", 1): "boolean[]", ("int32", 1): "int[]", ("int64", 1): "long[]",
            ("float64", 1): "double[]", ("string", 1): "java.lang.String[]",
            ("expression", 1): "java.lang.String[]",
        }
        typed["java_signature"] = base_signatures.get((typed["kind"], len(typed["shape"])))
    if not typed.get("java_signature"):
        raise PreWriteRefusal("PROPERTY_TYPE_MISMATCH", "indexed assignment has no supported Java signature")
    if not isinstance(row.get("getter"), str) or not row.get("getter"):
        raise PreWriteRefusal("API_UNSUPPORTED", f"property {name!r} has no authoritative readback getter")
    if len(indices) not in (1, 2):
        raise PreWriteRefusal("INVALID_REQUEST", "COMSOL setIndex accepts one vector or two matrix indices")
    if len(indices) == 2 and typed["shape"]:
        raise PreWriteRefusal("PROPERTY_TYPE_MISMATCH", "matrix cell assignment requires a scalar typed value")
    if path_guard is not None:
        # Same pre-write screen as property_set: array/matrix string leaves
        # are screened before setIndex (and before the pre-write readback),
        # and an EXPLICIT caller signature grants no path authority.
        path_guard(typed, where=f"value[{name!r}]")
    getter = row.get("getter")
    verification_scope = {
        "scope": "engine_positional_readback", "authoritative_readback": True,
        "compared": ["target_positions", "non_target_positions", "shape_change"],
        "engine": "PropFeature value getter of the same property (whole-property snapshot before and after setIndex)",
        "kind_rule": "kind/shape/data comparison shared with node.property_set; expression<->string is an explicit textual rule and numeric tolerance is never implicit",
    }
    # Read the complete property before dispatching: a failure here proves no
    # setter was called, so an unsupported/unreadable property stays a
    # write-time rejection instead of a post-write unknown.
    before = _typed_readback(node, getter, name, row.get("kind"))
    try:
        # PropFeature.setIndex(name, value, index[, secondIndex]) is the actual
        # COMSOL signature.  The index comes after the typed value, unlike the
        # legacy request's {indices,value} field order.
        if len(indices) == 1:
            _call(node, "setIndex", name, typed, indices[0])
        else:
            _call(node, "setIndex", name, typed, indices[0], indices[1])
    except Exception as exc:
        return _indexed_envelope(
            path=path, name=name, indices=indices, value=typed, readback=None, verification=None,
            verification_scope=verification_scope, dispatch_error=True,
            error={"code": "EXECUTION_STATE_UNKNOWN", "safe_retry": False,
                   "message": f"setIndex was dispatched but the call failed: {type(exc).__name__}"})
    try:
        after = _typed_readback(node, getter, name, row.get("kind"))
    except Exception as exc:
        return _indexed_envelope(
            path=path, name=name, indices=indices, value=typed, readback=None, verification=None,
            verification_scope=verification_scope, dispatch_error=True,
            error={"code": "EXECUTION_STATE_UNKNOWN", "safe_retry": False,
                   "message": f"the write was dispatched but its readback failed: {type(exc).__name__}"})
    verification = _indexed_write_verification(before, after, indices, typed, row.get("kind"))
    error = None if verification["status"] == "PASS" else {
        "code": "VERIFICATION_FAILED", "safe_retry": False,
        "message": f"setIndex on {name!r} was not confirmed by engine readback: {verification['reason']}",
    }
    return _indexed_envelope(path=path, name=name, indices=indices, value=typed, readback=after,
                             verification=verification, verification_scope=verification_scope,
                             error=error, dispatch_error=False)


def _entry_indexed_getter(kind: str | None) -> str:
    getter = _INDEXED_GETTERS.get(str(kind))
    if getter is None:
        raise PreWriteRefusal("API_UNSUPPORTED", f"no authoritative indexed getter exists for kind {kind!r}")
    return getter


def _read_entry_table(node: Any, name: str, kind: str | None) -> dict[str, dict[str, Any]]:
    """Read every keyed entry through getEntryKeys + getEntryKeyIndex + getter.

    Any missing piece of that authoritative path raises before the caller
    writes, so an unreadable keyed property is rejected instead of reported as
    verified from the request payload.
    """
    getter = _entry_indexed_getter(kind)
    keys = _call(node, "getEntryKeys", name)
    if not isinstance(keys, (list, tuple)) or not all(isinstance(item, str) for item in keys):
        raise PreWriteRefusal("ENGINE_CALL_FAILED", f"getEntryKeys({name!r}) did not return a key list")
    table: dict[str, dict[str, Any]] = {}
    for key in keys:
        index = _call(node, "getEntryKeyIndex", name, key)
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise PreWriteRefusal("ENGINE_CALL_FAILED", f"getEntryKeyIndex({name!r}, {key!r}) returned {index!r}")
        table[key] = {"entry_index": index, "value": _typed_readback(node, getter, name, kind, index)}
    return table


def property_entry_set(worker: Any, model_tag: str, path: Mapping[str, Any], name: str, key: str, value: Mapping[str, Any],
                       *, allow_unverified: bool = False, path_guard: Any | None = None) -> dict[str, Any]:
    if not isinstance(name, str) or not name or not isinstance(key, str): raise PreWriteRefusal("INVALID_REQUEST", "name and key are required")
    node = resolve_node_path(_model(worker, model_tag), path)
    node_type_id = _actual_node_type_id_for_file_property(node) if name == "filename" else None
    require_known_file_path(node_type_id, name, value)
    row = property_schema_from_engine(node, name)
    if row.get("metadata_status") != "KNOWN":
        signature = value.get("java_signature") if isinstance(value, Mapping) else None
        spec = signature_spec(signature)
        if spec is None or spec["rank"] != 0:
            raise PreWriteRefusal("API_UNSUPPORTED", f"authoritative value metadata is unavailable for property {name!r}")
        expected = {"kind": spec["kind"], "shape_rank": 0}
    else:
        expected = {"kind": row.get("kind"), "shape_rank": 0}
    if not isinstance(row.get("getter"), str) or not row.get("getter"):
        raise PreWriteRefusal("API_UNSUPPORTED", f"property {name!r} has no authoritative readback getter")
    typed = validate_typed_value(value, expected=expected)
    if typed["kind"] == "int64":
        raise PreWriteRefusal("API_UNSUPPORTED", "COMSOL PropFeature has no verified int64 entry setter overload")
    if not typed.get("java_signature"):
        typed["java_signature"] = {"boolean": "boolean", "int32": "int", "int64": "long",
                                    "float64": "double", "string": "java.lang.String",
                                    "expression": "java.lang.String"}.get(typed["kind"])
    if path_guard is not None:
        # Screen before the unverified dispatch branch and before the
        # keyed-readback path: setEntry must never see a path shape the
        # managed route could not prove project-local.
        path_guard(typed, where=f"value[{name!r}]")
    kind = row.get("kind")
    if allow_unverified:
        # Explicitly requested unverified dispatch: the caller accepts that the
        # stored entry is not read back.  It is never reported as verified and
        # cannot be reached from the public registry schema.
        _call(node, "setEntry", name, key, typed)
        return {"success": True, "data": {"path": NodePath.from_wire(path).as_dict(), "name": name, "key": key,
                                          "value": typed, "readback": None, "applied": [], "failed": [],
                                          "not_executed": [], "verification": {"status": "NOT_RUN", "checked": []},
                                          "verification_scope": {"scope": "engine_dispatch_only",
                                                                 "authoritative_readback": False,
                                                                 "mode": "unverified_dispatch",
                                                                 "reason": "no authoritative keyed readback path was used"}},
                "error": None, "partial_change": False, "execution_state_unknown": False, "applied": []}
    verification_scope = {
        "scope": "engine_entry_readback", "authoritative_readback": True,
        "compared": ["key_present", "key_index", "entry_value", "other_entries"],
        "engine": "PropFeature getEntryKeys + getEntryKeyIndex + the indexed getter of the same property",
        "kind_rule": "kind/shape/data comparison shared with node.property_set; expression<->string is an explicit textual rule and numeric tolerance is never implicit",
    }
    # Fail closed before the write: without the authoritative key/index/getter
    # path there is no way to prove which entry a setEntry call reached.
    try:
        before = _read_entry_table(node, name, kind)
    except ExecutionContractError as exc:
        # A local Python receiver may signal an absent keyed-readback method
        # by raising AttributeError from its callback.  This is still a
        # pre-write refusal; never demote a structured Worker UNKNOWN.
        if (exc.code == "ENGINE_CALL_FAILED" and type(exc.__cause__) is AttributeError
                and not _worker_failure_unknown(exc)):
            raise PreWriteRefusal("API_UNSUPPORTED", "keyed property readback is unavailable") from exc
        raise
    if key in before:
        cross_check = before[key]["entry_index"]
        if isinstance(cross_check, bool) or not isinstance(cross_check, int) or cross_check < 0:
            raise PreWriteRefusal("ENGINE_CALL_FAILED", f"entry index for key {key!r} is invalid")
    try:
        _call(node, "setEntry", name, key, typed)
        after = _read_entry_table(node, name, kind)
    except Exception as exc:
        return _entry_envelope(
            path=path, name=name, key=key, value=typed, kind=kind, before=before, after=None, verification=None,
            verification_scope=verification_scope, dispatch_error=True,
            error={"code": "EXECUTION_STATE_UNKNOWN", "safe_retry": False,
                   "message": f"setEntry was dispatched but the entry could not be read back: {type(exc).__name__}"})
    verification = _entry_write_verification(before, after, key, typed)
    error = None if verification["status"] == "PASS" else {
        "code": "VERIFICATION_FAILED", "safe_retry": False,
        "message": f"setEntry on {name!r}[{key!r}] was not confirmed by engine readback: {verification['reason']}",
    }
    return _entry_envelope(path=path, name=name, key=key, value=typed, kind=kind, before=before, after=after,
                           verification=verification, verification_scope=verification_scope, error=error,
                           dispatch_error=False)


def _entry_write_verification(before: Mapping[str, Mapping[str, Any]], after: Mapping[str, Mapping[str, Any]],
                              key: str, requested: Mapping[str, Any]) -> dict[str, Any]:
    record: dict[str, Any] = {
        "scope": "keyed_entry_and_other_entries",
        "keys_before": list(before), "keys_after": list(after),
        "key_added": key not in before,
        "key_present": key in after,
        "key_index": after[key]["entry_index"] if key in after else None,
        "observed": after[key]["value"] if key in after else None,
        "expected": dict(requested),
        "changed_entries": [], "unexpected_new_keys": [],
        "status": "FAIL", "reason": "not_evaluated",
    }
    if key not in after:
        record.update(reason="entry_key_missing_after_write")
        return record
    expected_index = record["keys_after"].index(key)
    if record["key_index"] != expected_index:
        # Two authoritative APIs disagree about the stored position; the value
        # that the indexed getter returned then describes an unknown entry.
        record.update(reason="entry_index_inconsistent", consistent_index=expected_index)
        return record
    comparison = _typed_readback_comparison(requested, record["observed"])
    record["value_comparison"] = comparison
    record["changed_entries"] = sorted(
        name for name, row in before.items()
        if name != key and (name not in after or after[name]["value"] != row["value"])
    )
    record["unexpected_new_keys"] = sorted(name for name in after if name not in before and name != key)
    record["other_entries_unchanged"] = not record["changed_entries"] and not record["unexpected_new_keys"]
    if not comparison["matched"]:
        record.update(reason="entry_value_mismatch")
        return record
    if not record["other_entries_unchanged"]:
        record.update(reason="other_entries_changed")
        return record
    record.update(status="PASS", reason=None)
    return record


def _entry_envelope(*, path: Mapping[str, Any], name: str, key: str, value: Mapping[str, Any], kind: str | None,
                    before: Mapping[str, Mapping[str, Any]] | None, after: Mapping[str, Mapping[str, Any]] | None,
                    verification: Mapping[str, Any] | None, verification_scope: Mapping[str, Any],
                    error: Mapping[str, Any] | None, dispatch_error: bool) -> dict[str, Any]:
    verified = bool(verification and verification.get("status") == "PASS")
    unknown = bool(dispatch_error)
    readback = after[key]["value"] if isinstance(after, Mapping) and key in after else None
    row = {"name": name, "key": key, "value": value, "readback": readback, "readback_match": verified,
           "verification": verification, "partial_change": True}
    applied = [row] if verified else []
    failed = [] if verified else [{**row, "error": (error or {}).get("message", "keyed write was not verified"),
                                   "execution_state_unknown": unknown}]
    return {
        "success": verified,
        "data": {"path": NodePath.from_wire(path).as_dict(), "name": name, "key": key, "value": value,
                 "readback": readback, "applied": applied, "failed": failed, "not_executed": [],
                 "verification": verification, "verification_scope": dict(verification_scope)},
        "error": None if verified else dict(error or {"code": "VERIFICATION_FAILED",
                                                     "message": "keyed write was not verified by engine readback",
                                                     "safe_retry": False}),
        "partial_change": not verified,
        "execution_state_unknown": unknown,
        "applied": applied,
    }


def create_checkpoint(worker: Any, model_tag: str, destination: Path, label: str, *, include_solution: bool = False) -> dict[str, Any]:
    private_mkdir(destination.parent, parents=True, exist_ok=True)
    model = _model(worker, model_tag)
    started_ns = time.monotonic_ns()
    final = destination
    # Checkpoints are immutable evidence.  Preserve a complete artifact when
    # a label collides and publish a fresh unique path instead of overwriting.
    if final.exists():
        final = destination.with_name(f"{destination.stem}-{uuid4().hex[:12]}{destination.suffix}")
    save_count = 1
    try:
        published = atomic_save(final, lambda temporary: model.save(str(temporary)), final.parent, overwrite=False)
    except AtomicSaveError as exc:
        status = getattr(exc, "publication_status", "not_attempted")
        cause = exc.details if isinstance(getattr(exc, "details", None), dict) else {
            "cause_type": type(exc).__name__,
            "cause_stage": str(getattr(exc, "stage", "unknown")),
            "cause_message": str(exc)[:500],
        }
        if status in ("unknown", "published"):
            # The local publish syscall was actually dispatched for this
            # checkpoint, so this is a publication-state failure for the
            # artifact, not a proven-missing artifact.  ``post_dispatch``
            # records that the engine save callback had already returned;
            # it is not a claim that the engine is still executing.  A
            # retry must re-dispatch a fresh unique save, so safe_retry
            # stays False (no blind retry).  A fresh re-observation of the
            # destination accompanies the wrapper as an observation, not
            # as a physical-state claim.
            presence = _observed_presence(exc.destination)
            details = {**cause, "destination_presence": (
                "observed_present" if presence is True
                else "observed_absent" if presence is False else "observation_denied")}
            raise ExecutionContractError(
                "ARTIFACT_PUBLISH_UNKNOWN",
                f"COMSOL checkpoint publication state is unresolved: {exc}",
                safe_retry=False, stage="post_dispatch", details=details) from exc
        # The publish syscall never started, so this publisher never
        # created the checkpoint name; for the caller the checkpoint
        # record is missing.  The structured cause is carried instead of
        # discarded, and safe_retry stays False.
        raise ExecutionContractError("ARTIFACT_MISSING", "COMSOL checkpoint save failed",
                                     safe_retry=False, details=cause) from exc
    receipt_verified = bool(published.get("checkpoint", {}).get("verified"))
    presence = _observed_presence(final)
    if presence is None:
        # Publication returned; only the readback observation was refused.
        # Claiming the artifact is "missing" here would treat an
        # unobservable destination as absent.
        raise ExecutionContractError(
            "ARTIFACT_PUBLISH_UNKNOWN",
            "checkpoint publication returned but the destination could not be observed on readback",
            safe_retry=False, stage="post_dispatch",
            details={"publication_status": "published", "destination_presence": "observation_denied",
                     "publisher_receipt_verified": receipt_verified})
    if presence is False:
        # Publication itself returned earlier; the name is now observed
        # absent.  The checkpoint record is missing, and the details say
        # honestly that publication had returned rather than hiding it.
        raise ExecutionContractError(
            "ARTIFACT_MISSING", "checkpoint save produced no complete file",
            safe_retry=False,
            details={"publication_status": "published", "destination_presence": "observed_absent",
                     "publisher_receipt_verified": receipt_verified})
    try:
        final_stat = final.stat()
    except OSError as exc:
        raise ExecutionContractError(
            "ARTIFACT_PUBLISH_UNKNOWN", "checkpoint destination changed before it could be statted",
            safe_retry=False, stage="post_dispatch",
            details={"publication_status": "published", "destination_presence": "observation_failed",
                     "publisher_receipt_verified": receipt_verified,
                     "cause_type": type(exc).__name__, "cause_message": str(exc)[:500]}) from exc
    if (not receipt_verified or not stat_module.S_ISREG(final_stat.st_mode)
            or final_stat.st_size <= 0):
        # The destination was observed present but does not verify as a
        # complete regular file after a returned publication; that is a
        # publication/divergence state, not an artifact simply missing.
        raise ExecutionContractError(
            "ARTIFACT_PUBLISH_UNKNOWN",
            "checkpoint publication returned but the destination did not verify as a complete regular file",
            safe_retry=False, stage="post_dispatch",
            details={"publication_status": "published", "destination_presence": "observed_present",
                     "publisher_receipt_verified": receipt_verified,
                     "observed_size": final_stat.st_size,
                     "regular_file": stat_module.S_ISREG(final_stat.st_mode)})
    digest = hashlib.sha256(final.read_bytes()).hexdigest()
    elapsed_ms = round((time.monotonic_ns() - started_ns) / 1_000_000, 3)
    return {"checkpoint_id": f"checkpoint-{digest[:20]}", "path": str(final), "label": label,
            "sha256": digest, "size": final.stat().st_size, "save_count": save_count,
            "save_elapsed_ms": elapsed_ms, "include_solution_requested": bool(include_solution),
            "solution_scope": "included_by_COMSOL_save_unverified",
            "restore_scope": {"model_settings": True, "solution": "included_by_COMSOL_save_unverified",
                              "external_dependencies": False, "gui_state": "unknown"}}


def execute_transaction(worker: Any, model_tag: str, actions: list[dict[str, Any]], *, runner: Any, invariants: list[dict[str, Any]] | None = None, checkpoint_id: str | None = None,
                        model_ref: Mapping[str, Any] | None = None, revision: int | None = None,
                        pre_revision: int | None = None) -> dict[str, Any]:
    """Apply the actions, then verify the declared invariants against the model.

    ``success`` requires both a completed action set and no failing *required*
    invariant.  A required invariant that fails keeps the applied actions, the
    checkpoint reference and the recovery option visible; it never masquerades
    as an atomic rollback.
    """
    record = run_transaction(actions, runner=runner, invariants=invariants, checkpoint_id=checkpoint_id,
                             model_ref=model_ref, revision=revision, pre_revision=pre_revision,
                             invariant_verifier=_invariant_verifier(worker, model_tag))
    executed = record.execution_status == "SUCCEEDED"
    success = executed and record.verification_status != "FAILED"
    return {"success": success, "data": record.as_dict(),
            "error": None if success else record.error,
            "partial_change": record.execution_status == "PARTIAL" or (executed and record.verification_status == "FAILED"),
            "execution_state_unknown": record.execution_state_unknown,
            "transaction_id": record.transaction_id}


# ---------------------------------------------------------------------------
# R04: live evaluation of the typed invariant vocabulary.
# ---------------------------------------------------------------------------

# Selection readback is authoritative through com.comsol.model.Selection:
# ``int[] entities()`` and ``int[] entities(int)`` were verified with javap on
# 2026-09-20 against the installed COMSOL 6.4.0.293 apiplugins jar
# (com.comsol.api_1.0.0.jar), where SelectionFeature extends ...Selection and
# the worker method allowlist already exposes "entities".  A node without that
# accessor fails the check with evidence instead of being assumed non-empty.
_SELECTION_DIMENSIONS = (0, 1, 2, 3)


def _invariant_verifier(worker: Any, model_tag: str) -> Any:
    def verify(declaration: Mapping[str, Any], _index: int) -> dict[str, Any]:
        return evaluate_invariant(worker, model_tag, declaration)
    return verify


def evaluate_invariant(worker: Any, model_tag: str, declaration: Mapping[str, Any]) -> dict[str, Any]:
    """Evaluate one declared invariant against the live bound model."""
    if not isinstance(declaration, Mapping):
        raise ExecutionContractError("INVALID_INVARIANT", "invariant must be an object")
    kind = declaration.get("type")
    if kind not in INVARIANT_TYPES:
        raise ExecutionContractError("INVARIANT_UNSUPPORTED", f"unsupported invariant type {kind!r}")
    path = declaration.get("path")
    expected: dict[str, Any] = {"path": path}
    try:
        node = resolve_node_path(_model(worker, model_tag), path)
    except ExecutionContractError as exc:
        if kind == "node_exists" and exc.code == "NODE_NOT_FOUND":
            return {"status": "FAIL", "reason": "node_not_found",
                    "observed": {"error": exc.code, "message": str(exc)}, "expected": expected}
        return {"status": "NOT_RUN", "reason": "node_resolution_unavailable",
                "observed": {"error": exc.code, "message": str(exc)}, "expected": expected}

    if kind == "node_exists":
        return {"status": "PASS", "reason": None,
                "observed": {"tag": _safe_node_field(node, "tag"), "type_id": _safe_node_field(node, "getType")},
                "expected": expected}

    if kind == "node_type":
        expected = {**expected, "type_id": declaration.get("type_id")}
        observed_type = _safe_node_field(node, "getType")
        if observed_type is None:
            return {"status": "NOT_RUN", "reason": "type_readback_unavailable", "observed": {}, "expected": expected}
        if observed_type != declaration.get("type_id"):
            return {"status": "FAIL", "reason": "node_type_mismatch",
                    "observed": {"type_id": observed_type}, "expected": expected}
        return {"status": "PASS", "reason": None, "observed": {"type_id": observed_type}, "expected": expected}

    if kind in {"property_equals", "property_tolerance"}:
        name = declaration.get("name")
        expected = {**expected, "name": name}
        schema = property_schema_from_engine(node, name)
        if schema.get("metadata_status") != "KNOWN":
            return {"status": "FAIL", "reason": "property_metadata_unknown",
                    "observed": {"metadata_status": schema.get("metadata_status"), "value_type": schema.get("value_type")},
                    "expected": expected}
        getter = schema["getter"]
        if type(getter) is not str:
            raise ExecutionContractError("API_UNSUPPORTED", "known property metadata has no string getter")
        if getter not in {
            "getBoolean", "getBooleanArray", "getBooleanMatrix",
            "getInt", "getIntArray", "getIntMatrix",
            "getDouble", "getDoubleArray", "getDoubleMatrix",
            "getString", "getStringArray", "getStringMatrix",
        }:
            raise ExecutionContractError("API_UNSUPPORTED", "known property metadata has an unreviewed getter")
        raw = _call(node, getter, name)
        observed = typed_value_from_engine(raw, kind=schema.get("kind"))
        if kind == "property_equals":
            requested = validate_typed_value(declaration.get("value"))
            comparison = _typed_readback_comparison(requested, observed)
            status = "PASS" if comparison["matched"] else "FAIL"
            # ``observed``/``expected`` are both TypedValue objects so the
            # evidence is directly comparable; the declaration that names the
            # property lives in the durable record's ``invariants``.
            return {"status": status, "reason": None if status == "PASS" else "value_mismatch",
                    "observed": observed, "expected": requested, "comparison": comparison}
        if schema.get("kind") not in {"float64", "int32"}:
            return {"status": "FAIL", "reason": "property_not_numeric", "observed": observed,
                    "expected": {"kind": schema.get("kind"), "value": declaration.get("value")}}
        if isinstance(raw, (list, tuple)):
            return {"status": "FAIL", "reason": "property_not_scalar", "observed": observed,
                    "expected": {"value": declaration.get("value"), "tolerance": declaration.get("tolerance")}}
        target, tolerance = float(declaration["value"]), float(declaration["tolerance"])
        delta = abs(float(observed["data"]) - target)
        status = "PASS" if delta <= tolerance else "FAIL"
        return {"status": status, "reason": None if status == "PASS" else "value_outside_tolerance",
                "observed": {**observed, "target": target, "tolerance": tolerance, "delta": delta},
                "expected": {"value": target, "tolerance": tolerance, "kind": schema.get("kind")}}

    if kind in {"selection_non_empty", "selection_dimension"}:
        if kind == "selection_non_empty" and declaration.get("selection_name") is not None:
            names = {_safe_node_field(node, "tag"), _safe_node_field(node, "label")}
            expected = {**expected, "selection_name": declaration["selection_name"]}
            if declaration["selection_name"] not in names:
                return {"status": "FAIL", "reason": "selection_name_mismatch",
                        "observed": {"tag": None if names == {None} else sorted(name for name in names if name)},
                        "expected": expected}
        try:
            entities = _call(node, "entities")
        except ExecutionContractError as exc:
            return {"status": "FAIL", "reason": "selection_readback_unavailable",
                    "observed": {"error": exc.code, "message": str(exc)}, "expected": expected}
        if not isinstance(entities, (list, tuple)):
            raise ExecutionContractError("ENGINE_CALL_FAILED", "Selection.entities() did not return an entity list")
        entities = [int(entity) for entity in entities]
        if kind == "selection_non_empty":
            status = "PASS" if entities else "FAIL"
            return {"status": status, "reason": None if status == "PASS" else "empty_selection",
                    "observed": {"entities": entities, "count": len(entities)}, "expected": expected}
        dimension = int(declaration["dimension"])
        expected = {**expected, "dimension": dimension}
        in_dimension = _call(node, "entities", dimension)
        if not isinstance(in_dimension, (list, tuple)):
            raise ExecutionContractError("ENGINE_CALL_FAILED", "Selection.entities(dimension) did not return an entity list")
        in_dimension = [int(entity) for entity in in_dimension]
        other_dimensions: dict[str, Any] = {}
        for other in _SELECTION_DIMENSIONS:
            if other == dimension:
                continue
            try:
                other_dimensions[str(other)] = [int(entity) for entity in (_call(node, "entities", other) or [])]
            except ExecutionContractError as exc:
                other_dimensions[str(other)] = {"unreadable": exc.code}
        conflicting = {dim: rows for dim, rows in other_dimensions.items() if isinstance(rows, list) and rows}
        observed = {"dimension": dimension, "entities": in_dimension,
                    "other_dimension_entities": other_dimensions}
        if not in_dimension:
            return {"status": "FAIL", "reason": "empty_selection", "observed": observed, "expected": expected}
        if conflicting:
            return {"status": "FAIL", "reason": "selection_spans_other_dimensions",
                    "observed": observed, "expected": expected}
        return {"status": "PASS", "reason": None, "observed": observed, "expected": expected}

    raise ExecutionContractError("INVARIANT_UNSUPPORTED", f"unsupported invariant type {kind!r}")
