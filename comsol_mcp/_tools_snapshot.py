#!/usr/bin/env python3
"""MCP tools: run_visible_main_iteration, save_main_model_snapshot, commit_current_main_model, save_model."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from comsol_mcp._server import session_server as _srv
from comsol_mcp._state import (
    _run_tool, _now_iso, _resolve_output_path, _runtime_output_dir,
    _read_workflow_state, _write_workflow_state, _append_operation,
    _sanitize_snapshot_label, _workflow_snapshot_path,
    _safe_model_label, _safe_model_path, _safe_model_tag,
)
from comsol_mcp._connection import _require_client
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._model import (
    _require_visible_main, _block_if_visible_main_locked,
    _visible_main_identity, _visible_main_mismatch, _visible_main_lock_enabled,
    _set_current_model, _save_model_copy,
)

# A managed commit may hand the publication of its own main file to the managed route that
# admitted it.  The managed backend installs that publisher for the duration of this one
# dispatch and resets it immediately afterwards; the value is never read from a request, and
# every other caller sees no publisher and keeps its baseline save.
from contextvars import ContextVar

_MANAGED_MAIN_PUBLISHER: ContextVar = ContextVar("comsol_managed_main_publisher", default=None)


def set_managed_main_publisher(publisher):
    """Install this dispatch's managed main-file publisher; returns its reset token."""
    return _MANAGED_MAIN_PUBLISHER.set(publisher)


def reset_managed_main_publisher(token) -> None:
    """Remove the publisher installed by set_managed_main_publisher."""
    _MANAGED_MAIN_PUBLISHER.reset(token)


def run_visible_main_iteration(label: str, parameters_json: str = "[]", study_tag: str = "", metrics_json: str = "[]") -> str:
    """Run one locked visible-main iteration: set parameters, solve, extract metrics, save a copy snapshot."""

    def _impl() -> dict[str, Any]:
        from comsol_mcp._tools_params import (
            get_core_metrics, _validate_metric_definitions,
            _parse_parameter_updates, _apply_parameter_updates,
        )
        from comsol_mcp._tools_workflow import _run_study_on_model
        from comsol_mcp._state import ToolExecutionError
        _validate_metric_definitions(metrics_json)  # reject before any writes/solve

        model = _require_visible_main("run_visible_main_iteration")
        before = _visible_main_identity(model)
        updates = _parse_parameter_updates(parameters_json or "[]")
        updated = _apply_parameter_updates(model, updates)

        study = str(study_tag or "").strip()
        try:
            _run_study_on_model(model, study)
        except Exception as exc:
            raise ToolExecutionError(
                "Study execution failed after parameter writes; no metric or snapshot acceptance is available.",
                data={
                    "parameters_applied": updated,
                    "solve_success": False,
                    "metric_evaluation_success": False,
                    "snapshot_saved": False,
                    "acceptance_status": "not_evaluated",
                    "safe_retry": False,
                },
            ) from exc

        # Metrics are task supplied; do not invoke legacy model-specific probes.
        metrics_payload = json.loads(get_core_metrics(metrics_json))
        metrics_data = metrics_payload.get("data", {})
        metric_rows = metrics_data.get("results", []) if isinstance(metrics_data, dict) else []
        if (
            not metrics_payload.get("success", False)
            or metrics_data.get("solve_status") != "success"
            or not metric_rows
            or not all(isinstance(row, dict) and row.get("ok", False) for row in metric_rows)
        ):
            raise ToolExecutionError(
                metrics_payload.get("error", "Required metrics failed or were partial; snapshot was not saved."),
                data={
                    "execution_success": True,
                    "parameters_applied": updated,
                    "solve_success": True,
                    "metric_evaluation_success": False,
                    "metric_evaluation": metrics_data,
                    "snapshot_saved": False,
                    "acceptance_status": "failed",
                },
            )
        snapshot_payload = json.loads(save_main_model_snapshot(label))
        if not snapshot_payload.get("success", False):
            raise RuntimeError(snapshot_payload.get("error", "save_main_model_snapshot failed"))
        after = _visible_main_identity(model)
        mismatches = _visible_main_mismatch(model)
        if before["tag"] != after["tag"] or before["path"] != after["path"] or mismatches:
            raise RuntimeError(
                "Visible main identity changed during iteration: "
                f"before={before}; after={after}; mismatches={mismatches}"
            )
        _append_operation(
            {
                "event": "visible_main_iteration_completed",
                "label": _sanitize_snapshot_label(label),
                "parameters": updated,
                "study_tag": study,
                "snapshot_path": snapshot_payload.get("data", {}).get("snapshot_path", ""),
                "identity": after,
            }
        )
        return {
            "label": _sanitize_snapshot_label(label),
            "parameters": updated,
            "study_tag": study,
            "metrics": metrics_payload.get("data", {}),
            "snapshot": snapshot_payload.get("data", {}),
            "identity_before": before,
            "identity_after": after,
            "execution_success": True,
            "metric_evaluation_success": True,
            "acceptance_status": "not_evaluated",
        }

    return _run_tool("run_visible_main_iteration", _impl)


def save_main_model_snapshot(snapshot_label: str) -> str:
    """Save a named snapshot from the current server-side model using the persisted workflow naming policy."""

    def _impl() -> dict[str, Any]:
        model = _require_visible_main("save_main_model_snapshot")
        workflow = _read_workflow_state()
        sanitized_label = _sanitize_snapshot_label(snapshot_label)
        snapshot_path = _workflow_snapshot_path(sanitized_label, workflow)
        before = _visible_main_identity(model)
        _save_model_copy(model, snapshot_path)
        after = _visible_main_identity(model)
        mismatches = _visible_main_mismatch(model, workflow)
        if before != after:
            mismatches.append(f"identity changed after snapshot: before={before}, after={after}")
        if mismatches:
            raise RuntimeError("Snapshot save changed visible main identity: " + "; ".join(mismatches))
        workflow = _write_workflow_state(
            {
                "last_action": "save_main_model_snapshot",
                "last_snapshot_label": sanitized_label,
                "last_snapshot_path": str(snapshot_path),
                "last_snapshot_at": _now_iso(),
                "snapshot_save_mode": "copy",
                "last_snapshot_identity_after": after,
            }
        )
        return {
            "snapshot_label": sanitized_label,
            "snapshot_path": str(snapshot_path),
            "snapshot_save_mode": "copy",
            "identity_before": before,
            "identity_after": after,
            "workflow": workflow,
        }

    return _run_tool("save_main_model_snapshot", _impl)


def commit_current_main_model(snapshot_label: str = "") -> str:
    """Save a named snapshot, then overwrite the persisted current main model with the current server-side state."""

    def _impl() -> dict[str, Any]:
        _block_if_visible_main_locked("commit_current_main_model")
        model = _require_visible_main("commit_current_main_model")
        client = _require_client()
        workflow = _read_workflow_state()
        current_main = str(workflow.get("current_main_model_path", "") or "").strip()
        if not current_main:
            raise RuntimeError("No current main model path is configured in workflow_state.json.")
        resolved_main = _resolve_output_path(current_main, _runtime_output_dir() / "current_main_model.mph")
        resolved_main_label = Path(resolved_main).name
        label = _sanitize_snapshot_label(snapshot_label.strip() or "update")
        snapshot_path = _workflow_snapshot_path(label, workflow)
        _save_model_copy(model, snapshot_path)
        model.java.label(resolved_main_label)
        publisher = _MANAGED_MAIN_PUBLISHER.get()
        main_publication = None
        if publisher is None:
            model.save(str(resolved_main))
        else:
            # The admitted route re-checks this exact target and file object, keeps the
            # previous bytes until the durable registration lands, and writes the
            # destination record atomically; a refusal here stops the commit before the
            # workflow state is advanced.
            try:
                main_publication = publisher(str(resolved_main))
            except ExecutionContractError as exc:
                # A legacy tool callback failure is published as its message, and that
                # message also lands in the durable operation record, so only the codes
                # travel here: the route's own text can name host-private staging paths,
                # and the full original exception stays available as this error's cause.
                reason = str(exc.details.get("accounting_code") or exc.code)
                raise RuntimeError(
                    f"{exc.code}: managed main-model publication did not complete [{reason}]; "
                    "see the durable operation record for this request") from exc
        # Saving the selected main model must not evict unrelated server models.
        removed_conflicts: list[dict[str, str]] = []
        removed_after_commit: list[dict[str, str]] = []
        kept_after_commit = []
        # The managed RemoteModel publisher writes a complete candidate and
        # retains the bound server model's source identity.  Keep the artifact
        # destination separate so the visible-main guard can still observe a
        # later external change to the server model path.
        _set_current_model(model, origin="workflow-main-committed")
        identity = _visible_main_identity(model)
        workflow = _write_workflow_state(
            {
                "last_action": "commit_current_main_model",
                "last_snapshot_label": label,
                "last_snapshot_path": str(snapshot_path),
                "last_snapshot_at": _now_iso(),
                "snapshot_save_mode": "copy",
                "last_commit_label": label,
                "last_commit_at": _now_iso(),
                "last_committed_current_main_model_path": str(resolved_main),
                "last_committed_current_main_model_label": resolved_main_label,
                "current_main_model_path": str(resolved_main),
                "last_commit_removed_conflict_count": len(removed_conflicts),
                "visible_main_locked": True,
                "guard_level": "strict",
                "main_model_tag": identity["tag"],
                "main_model_label": identity["label"],
                "main_model_path": identity["path"] or str(resolved_main),
                "workflow_stage": "visible_main_locked",
                "last_prune_keep_mode": "not-requested",
                "last_prune_removed_count": 0,
            }
        )
        commit_payload = {
            "snapshot_label": label,
            "snapshot_path": str(snapshot_path),
            "current_main_model_path": str(resolved_main),
            "current_main_model_label": resolved_main_label,
            "current_main_identity": identity,
            "save_mode": "atomic_copy",
            "removed_conflicts": removed_conflicts,
            "remaining_loaded_models": kept_after_commit,
            "workflow": workflow,
        }
        if main_publication is not None:
            # The durable receipt for this commit then carries the real publication: its
            # destination, bytes, registration and record status.  A later overwrite of
            # those bytes is answered from that receipt.
            commit_payload["main_publication"] = main_publication
        return commit_payload

    return _run_tool("commit_current_main_model", _impl)


def save_model(path: str = "") -> str:
    """Save the current server-side model to disk."""

    def _impl() -> dict[str, Any]:
        from comsol_mcp._model import _save_model_path

        model = _require_visible_main("save_model")
        if str(path or "").strip() and _visible_main_lock_enabled():
            _block_if_visible_main_locked("save_model(path)")
        target = _save_model_path(model, path)
        return {
            "label": _safe_model_label(model),
            "saved_path": str(target),
        }

    return _run_tool("save_model", _impl)


def register(mcp_instance) -> None:
    mcp_instance.add_tool(run_visible_main_iteration)
    mcp_instance.add_tool(save_main_model_snapshot)
    mcp_instance.add_tool(commit_current_main_model)
    mcp_instance.add_tool(save_model)
