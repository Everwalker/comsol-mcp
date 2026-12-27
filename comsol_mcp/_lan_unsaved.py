"""Read-only LAN disconnect preflight, under the session admission fence."""
from ._g3_managed_models import _saved_baseline


def disconnect_blocker(context, lifecycle):
    """Return the first refusal and exact model, or None. Never dispatch to Worker."""
    if lifecycle.get("server_ownership") != "mcp_managed":
        return None
    ref = None
    try:
        ledger = context.service.ledger
        if (context.server_ownership != "mcp_managed"
                or ledger.session_id != lifecycle["session_id"]
                or ledger.server_instance_id != lifecycle["server_instance_id"]
                or context.project_id != lifecycle["project_id"]):
            return "MODEL_STATE_UNKNOWN", None
        for tag, state in ledger._models.items():
            if state.retired or ledger.model_ownership.get(tag) != "mcp_owned":
                continue
            ref = state.ref.as_dict()
            if state.active_operation_id is not None:
                return "SESSION_BUSY", ref
            if state.dirty or state.external_event_counter != state.observed_external_event_counter:
                return "MODEL_STATE_UNKNOWN", ref
            baseline = _saved_baseline({
                "project_id": context.project_id, "project_root": context.project_root,
                "operation_store": context.backend.store, "backend": context.backend,
                "model_ref": ref,
            }, ref, state.revision)
            if baseline["state"] == "UNSAVED" or not baseline["revision_matches"]:
                return "UNSAVED_CHANGES", ref
    except Exception:
        # Missing ledger, unreadable registration or unavailable producer proof.
        return "SAVED_STATE_UNKNOWN", ref
    return None
