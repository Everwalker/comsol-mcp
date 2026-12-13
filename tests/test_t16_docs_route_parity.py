"""T16 error-search fix on the control docs route, plus the retained old routes.

Two shipped entries reach the same offline documentation index:

* the published fallback route: registry_call/operation_call with a dotted id
  such as docs.error_search is validated against the action catalog schema by
  _g2_registry.validate_call and handled by ManagedBackend._invoke_g2_control;
* the control-plane route: ControlDaemon.dispatch accepts the legacy underscore
  names listed in CONTROL_READS and sends them to _control_read.

The only product change under test is docs.error_search on the control route:
the error field feeds the query, node_type stays a content filter, and node_type
is never mapped onto the product dimension. docs_examples, docs_search and
docs_get keep the control-route behaviour they had before this change, and the
tests below pin that retained behaviour instead of pretending it was aligned:
docs_examples still searches the caller query verbatim, still accepts error as a
query alias, and still passes node_type to the product filter. That last point is
a retained defect of the withdrawn part, recorded so it is not mistaken for
fixed or verified behaviour.

Availability refusals (UNAVAILABLE), content misses (NOT_FOUND), documentation
root permission refusals, unknown or empty sources, cross-version refusals,
control timeout admission, the missing-argument refusal, and the fact that docs
reads consult no project authority are pinned so the fix cannot quietly widen or
narrow a guarantee.

Boundaries that are NOT proven here: no control socket, no job queue, no COMSOL
engine, no installed help corpus, and no claim that any retrieved example is a
verified example. The corpus below is synthetic. The shipped difference between
the two entries (the registry route validates the catalog schema, the control
read route does not) is pinned as-is and is not unified here.
"""
from __future__ import annotations

import threading
import types
from pathlib import Path

import pytest

from comsol_mcp._control_daemon import CONTROL_READS, ControlDaemon
from comsol_mcp._execution_contract import ExecutionContractError
from comsol_mcp._g2_docs import OfflineDocsIndex
from comsol_mcp._g2_registry import registry_describe, validate_call
from comsol_mcp._managed_backend import ManagedBackend

PROJECT_ID = "t16-parity-project"
CORPUS_VERSION = "6.4"
OTHER_VERSION = "6.3"
NODE_TYPE_NEEDLE = "preconditioner"
VERSION_FILTER_QUERY = "Mock"

# Three synthetic help pages for one release. Two mention the node type used as
# the content filter and one does not, so a content-level narrowing stays
# visibly different from an availability refusal.
CORPUS = {
    "help/com.comsol.help.mock/comsol_api_general.47.34.html": (
        "<html>\n<body>\n<h2>Mock 6.4 - model.probe()</h2>\n<h3>Syntax</h3>\n"
        "<p>model.probe().create( &lt;tag&gt; , type );</p>\n<h3>Description</h3>\n"
        "<p>Creates a probe. The preconditioner attribute and the out of memory "
        "behaviour of the direct solver are described on this page.</p>\n</body>\n</html>\n"
    ),
    "help/com.comsol.help.mock/comsol_ref_solver.36.149.html": (
        "<html>\n<body>\n<h2>Mock 6.4 - The Iterative Solvers</h2>\n"
        "<p>Use an iterative solver when the preconditioner runs out of memory.</p>\n"
        "</body>\n</html>\n"
    ),
    "help/com.comsol.help.mock/comsol_ref_running.38.24.html": (
        "<html>\n<body>\n<h2>Mock 6.4 - Running COMSOL</h2>\n"
        "<p>Notes about cores and licences only, nothing else.</p>\n</body>\n</html>\n"
    ),
}


class _AuthorityRecorder:
    """Records every project-authorization lookup the docs route performs."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def authorize_operation(self, project_id: str, effect: str) -> None:
        self.calls.append((project_id, effect))


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    for relative, text in CORPUS.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


@pytest.fixture()
def docs(project_root: Path) -> OfflineDocsIndex:
    index = OfflineDocsIndex(project_root / "docs_index.sqlite3", allowed_roots=[project_root])
    result = index.index(runtime_id="comsol-6.4", sources=[str(project_root / "help")])
    assert result["status"] == "SUCCEEDED"
    assert result["version"] == CORPUS_VERSION
    assert result["indexed_count"] >= len(CORPUS)
    yield index
    index.db.close()


def _daemon(docs: OfflineDocsIndex) -> ControlDaemon:
    """Build a control daemon that only carries the docs read dependency.

    The docs branch reads self.backend.docs_index and nothing else, so the
    public dispatch gate is exercised with a recorder in place of project
    authority; no shipped production method is replaced.
    """
    daemon = ControlDaemon.__new__(ControlDaemon)
    daemon.backend = types.SimpleNamespace(docs_index=docs)
    daemon.store = None
    daemon.lock = None
    daemon.project_authority = _AuthorityRecorder()
    daemon._closing = False
    daemon._control_dispatch_inflight = 0
    daemon._dispatch_condition = threading.Condition()
    return daemon


def control_route_pair(docs: OfflineDocsIndex, operation: str, arguments: dict,
                       execution: dict | None = None):
    """Send a control request through the shipped public dispatch gate."""
    daemon = _daemon(docs)
    request = {"operation": operation, "arguments": dict(arguments),
               "execution": dict(execution if execution is not None else {"project_id": PROJECT_ID})}
    return daemon, daemon.dispatch(request)


def control_route(docs: OfflineDocsIndex, operation: str, arguments: dict,
                  execution: dict | None = None) -> dict:
    return control_route_pair(docs, operation, arguments, execution)[1]


def registry_route(docs: OfflineDocsIndex, operation: str, arguments: dict) -> dict:
    """Reproduce the published fallback chain for one dotted operation.

    The published entry is registry_call/operation_call. Its shipped chain is
    _g2_registry.validate_call (catalog schema, required fields, no extra
    fields) followed by the ManagedBackend control handler that
    _managed_backend.py selects for that operation. Only the handler container
    attributes are supplied here; no shipped logic is replaced. This is not a
    real socket transport of registry_call/operation_call.
    """
    validate_call(operation, arguments)

    class _RouteContainer:
        def __init__(self) -> None:
            self.docs_index = docs
            self._g2_body = ManagedBackend._g2_body

    return ManagedBackend._invoke_g2_control(_RouteContainer(), operation, dict(arguments),
                                            {"project_id": PROJECT_ID}, "t16-parity-op")


def _index_args(sources: list[str]) -> dict:
    return {"project_id": PROJECT_ID, "idempotency_key": "t16-parity-key",
            "runtime_id": "comsol-6.4", "sources": sources}


def test_docs_reads_are_reachable_through_both_shipped_entries(docs):
    assert {"docs_search", "docs_get", "docs_examples", "docs_error_search"} <= set(CONTROL_READS)
    # Each dotted id carries its own catalog schema, so the legal arguments
    # differ per operation. The control read route accepts the same names but
    # never runs that schema check, which a dedicated test below pins.
    for control_name, dotted, extra in (
        ("docs_search", "docs.search", {"query": "out of memory"}),
        ("docs_error_search", "docs.error_search", {"error": "out of memory"}),
    ):
        arguments = dict({"project_id": PROJECT_ID, "version": CORPUS_VERSION}, **extra)
        from_control = control_route(docs, control_name, arguments)
        from_registry = registry_route(docs, dotted, arguments)
        assert from_control["success"] is True, (control_name, from_control)
        assert from_registry["success"] is True, (dotted, from_registry)
        assert from_control["data"] == from_registry["data"], (control_name, from_control)


def test_error_search_routes_return_identical_data(docs):
    arguments = {"project_id": PROJECT_ID, "error": "out of memory",
                 "version": CORPUS_VERSION, "node_type": NODE_TYPE_NEEDLE}
    from_registry = registry_route(docs, "docs.error_search", arguments)
    from_control = control_route(docs, "docs_error_search", arguments)
    assert from_registry["success"] is True and from_control["success"] is True
    assert from_control["data"] == from_registry["data"]
    assert from_control["data"]["status"] == "SUCCEEDED"


def test_error_search_node_type_narrows_content_without_refusing_availability(docs):
    base = {"project_id": PROJECT_ID, "error": VERSION_FILTER_QUERY, "version": CORPUS_VERSION}
    unfiltered = control_route(docs, "docs_error_search", base)
    assert unfiltered["data"]["status"] == "SUCCEEDED"
    assert sorted(hit["title"] for hit in unfiltered["data"]["results"]) == [
        "Mock 6.4 - Running COMSOL", "Mock 6.4 - The Iterative Solvers",
        "Mock 6.4 - model.probe()"]
    filtered = control_route(docs, "docs_error_search", dict(base, node_type=NODE_TYPE_NEEDLE))
    assert filtered["success"] is True
    assert filtered["data"]["status"] == "SUCCEEDED"
    assert sorted(hit["title"] for hit in filtered["data"]["results"]) == [
        "Mock 6.4 - The Iterative Solvers", "Mock 6.4 - model.probe()"]


def test_error_search_zero_match_filter_keeps_the_shipped_index_shape(docs):
    # Shipped index semantics: a content filter that matches no indexed row is
    # reported as UNAVAILABLE, not NOT_FOUND. Callers must not read that as a
    # version or product limitation, so the exact shape is asserted.
    response = control_route(docs, "docs_error_search",
                             {"project_id": PROJECT_ID, "error": VERSION_FILTER_QUERY,
                              "version": CORPUS_VERSION, "node_type": "no_such_node_type"})
    assert response["success"] is True
    assert response["data"] == {"status": "UNAVAILABLE", "version": CORPUS_VERSION,
                                "results": [], "query": VERSION_FILTER_QUERY}


def test_error_search_without_node_type_matches_the_registry_route(docs):
    arguments = {"project_id": PROJECT_ID, "error": "out of memory", "version": CORPUS_VERSION}
    from_registry = registry_route(docs, "docs.error_search", arguments)
    from_control = control_route(docs, "docs_error_search", arguments)
    assert from_registry["data"]["status"] == "SUCCEEDED"
    assert from_control["data"] == from_registry["data"]


def test_error_search_invalid_input_keeps_the_index_refusal(docs):
    # A missing, blank or non-string error stays an index input refusal. It must
    # not be reported as an unavailable index and must not become a generic search.
    responses = {
        "missing error and query": control_route(docs, "docs_error_search",
                                                 {"project_id": PROJECT_ID, "version": CORPUS_VERSION}),
        "blank error": control_route(docs, "docs_error_search",
                                     {"project_id": PROJECT_ID, "error": "   ",
                                      "version": CORPUS_VERSION}),
        "null error": control_route(docs, "docs_error_search",
                                    {"project_id": PROJECT_ID, "error": None,
                                     "version": CORPUS_VERSION}),
        "non-string error": control_route(docs, "docs_error_search",
                                          {"project_id": PROJECT_ID, "error": 7,
                                           "version": CORPUS_VERSION}),
    }
    refused = {label: bool((not response["success"])
                           and response["error"]["code"] == "INVALID_REQUEST")
               for label, response in responses.items()}
    assert refused == {label: True for label in responses}, refused
    for label, response in responses.items():
        message = (response.get("error") or {}).get("message", "")
        assert "offline documentation index is unavailable" not in message, (label, response)


def test_error_search_keeps_the_query_field_fallback_on_the_control_route(docs):
    # The control route historically accepted query as an alias for the error
    # field. The extraction keeps that fallback; the dotted entry reads error.
    fallback = control_route(docs, "docs_error_search",
                             {"project_id": PROJECT_ID, "query": "out of memory",
                              "version": CORPUS_VERSION})
    assert fallback["success"] is True, fallback
    assert fallback["data"]["query"] == "out of memory"
    assert fallback["data"]["status"] == "SUCCEEDED"
    dotted_standard = registry_route(docs, "docs.error_search",
                                     {"project_id": PROJECT_ID, "error": "out of memory",
                                      "version": CORPUS_VERSION})
    assert dotted_standard["data"] == fallback["data"]


def test_error_search_prefers_error_over_query_on_the_control_route(docs):
    # Non-standard combination with both fields supplied. The control route now
    # reads error, which is an observable change for this combination and is
    # recorded here instead of presented as unchanged behaviour.
    both = control_route(docs, "docs_error_search",
                         {"project_id": PROJECT_ID, "error": "out of memory",
                          "query": VERSION_FILTER_QUERY, "version": CORPUS_VERSION})
    assert both["data"]["query"] == "out of memory"


def test_examples_control_route_keeps_the_verbatim_query_and_old_recall(docs):
    # The withdrawn part is not applied: the control route searches the caller
    # query verbatim and keeps the wider recall, while the dotted entry appends
    # the example terms. The two entries stay different and that stays visible.
    arguments = {"project_id": PROJECT_ID, "query": "iterative solver", "version": CORPUS_VERSION}
    from_control = control_route(docs, "docs_examples", arguments)
    from_registry = registry_route(docs, "docs.examples", arguments)
    assert from_control["data"]["query"] == "iterative solver"
    assert from_control["data"]["status"] == "SUCCEEDED"
    assert [hit["title"] for hit in from_control["data"]["results"]] == [
        "Mock 6.4 - The Iterative Solvers"]
    assert from_registry["data"]["query"] == "iterative solver example tutorial"
    assert from_registry["data"]["status"] == "NOT_FOUND"
    assert from_control["data"] != from_registry["data"]


def test_examples_control_route_keeps_the_legacy_error_alias(docs):
    alias = control_route(docs, "docs_examples",
                          {"project_id": PROJECT_ID, "error": "out of memory",
                           "version": CORPUS_VERSION})
    assert alias["success"] is True, alias
    assert alias["data"]["query"] == "out of memory"
    assert alias["data"]["status"] == "SUCCEEDED"


def test_examples_control_route_keeps_the_legacy_node_type_product_alias(docs):
    # Retained defect of the withdrawn part: on the docs_examples control route a
    # node_type still reaches the product filter, so a non-matching product name
    # empties the result. Pinned so nobody reads it as fixed.
    aliased = control_route(docs, "docs_examples",
                            {"project_id": PROJECT_ID, "query": "iterative solver",
                             "version": CORPUS_VERSION, "node_type": "Some Other Product"})
    assert aliased["success"] is True
    assert aliased["data"] == {"status": "UNAVAILABLE", "version": CORPUS_VERSION,
                               "results": [], "query": "iterative solver"}
    content_needle = control_route(docs, "docs_examples",
                                   {"project_id": PROJECT_ID, "query": "iterative solver",
                                    "version": CORPUS_VERSION, "node_type": NODE_TYPE_NEEDLE})
    assert content_needle["data"]["status"] == "UNAVAILABLE"


def test_examples_invalid_input_refusals_are_unchanged(docs):
    responses = {}
    for label, arguments in (
        ("missing query and error", {"project_id": PROJECT_ID, "version": CORPUS_VERSION}),
        ("empty query", {"project_id": PROJECT_ID, "query": "", "version": CORPUS_VERSION}),
        ("blank query", {"project_id": PROJECT_ID, "query": "   ", "version": CORPUS_VERSION}),
        ("null query", {"project_id": PROJECT_ID, "query": None, "version": CORPUS_VERSION}),
        ("non-string query", {"project_id": PROJECT_ID, "query": 5, "version": CORPUS_VERSION}),
        ("list query", {"project_id": PROJECT_ID, "query": ["iterative solver"],
                        "version": CORPUS_VERSION}),
    ):
        responses[label] = control_route(docs, "docs_examples", arguments)
    refused = {label: bool((not response["success"])
                           and response["error"]["code"] == "INVALID_REQUEST")
               for label, response in responses.items()}
    assert refused == {label: True for label in responses}, refused
    for label, response in responses.items():
        message = (response.get("error") or {}).get("message", "")
        assert "offline documentation index is unavailable" not in message, (label, response)


def test_examples_results_make_no_verification_claim(docs):
    # docs.examples only retrieves documentation. Neither entry may imply that a
    # retrieved page is a verified example, and the catalog status says so.
    assert registry_describe("docs.examples")["implementation_status"] == "SUPPORTED_UNVERIFIED"
    arguments = {"project_id": PROJECT_ID, "query": "iterative solver", "version": CORPUS_VERSION}
    for response in (control_route(docs, "docs_examples", arguments),
                     registry_route(docs, "docs.examples", arguments)):
        for key in response["data"]:
            lowered = key.lower()
            assert not any(token in lowered for token in ("verif", "certif", "review", "example_status"))
        for hit in response["data"]["results"]:
            for key in hit:
                lowered = key.lower()
                assert not any(token in lowered for token in ("verif", "certif", "review", "example_status"))


def test_search_product_dimension_is_preserved_on_both_routes(docs):
    base = {"project_id": PROJECT_ID, "query": "out of memory", "version": CORPUS_VERSION}
    for arguments in (dict(base, product="COMSOL"), dict(base, product="Some Other Product")):
        from_registry = registry_route(docs, "docs.search", arguments)
        from_control = control_route(docs, "docs_search", arguments)
        assert from_control["data"] == from_registry["data"]
    matching = control_route(docs, "docs_search", dict(base, product="COMSOL"))
    assert matching["data"]["status"] == "SUCCEEDED"
    absent = control_route(docs, "docs_search", dict(base, product="Some Other Product"))
    assert absent["data"] == {"status": "UNAVAILABLE", "version": CORPUS_VERSION,
                              "results": [], "query": "out of memory"}


def test_docs_get_is_untouched_on_the_control_route(docs):
    documents = control_route(docs, "docs_search",
                              {"project_id": PROJECT_ID, "query": "out of memory",
                               "version": CORPUS_VERSION})
    document_ref = documents["data"]["results"][0]["document_ref"]
    fetched = control_route(docs, "docs_get",
                            {"project_id": PROJECT_ID, "document_ref": document_ref})
    assert fetched["success"] is True, fetched
    assert fetched["data"]["document_ref"] == document_ref
    missing = control_route(docs, "docs_get",
                            {"project_id": PROJECT_ID, "document_ref": "docs:6.4:missing:0"})
    # Shipped shape: the index reports a content miss inside data, so the control
    # envelope stays successful. Pinning the exact dict keeps that distinction.
    assert missing["success"] is True, missing
    assert missing["data"] == {"status": "NOT_FOUND",
                              "document_ref": "docs:6.4:missing:0", "content": ""}
    section_miss = control_route(docs, "docs_get",
                                 {"project_id": PROJECT_ID, "document_ref": document_ref,
                                  "section": "no such section in this page"})
    assert section_miss["data"]["status"] == "NOT_FOUND"
    no_ref = control_route(docs, "docs_get",
                           {"project_id": PROJECT_ID, "document_ref": ""})
    assert no_ref["success"] is False
    assert no_ref["error"]["code"] == "INVALID_REQUEST"


def test_cross_version_refusal_is_preserved_on_both_routes(docs):
    arguments = {"project_id": PROJECT_ID, "error": "out of memory", "version": OTHER_VERSION}
    for response in (registry_route(docs, "docs.error_search", arguments),
                     control_route(docs, "docs_error_search", arguments)):
        assert response["success"] is True
        assert response["data"] == {"status": "UNAVAILABLE", "version": OTHER_VERSION,
                                    "results": [], "query": "out of memory"}


def test_content_miss_stays_not_found_not_unavailable(docs):
    wording = "no such wording in this corpus"
    arguments = {"project_id": PROJECT_ID, "query": wording, "version": CORPUS_VERSION}
    assert registry_route(docs, "docs.search", arguments)["data"]["status"] == "NOT_FOUND"
    assert control_route(docs, "docs_search", arguments)["data"]["status"] == "NOT_FOUND"


def test_empty_index_refusal_is_preserved_on_both_routes(tmp_path: Path, project_root: Path):
    empty = OfflineDocsIndex(tmp_path / "empty_index.sqlite3", allowed_roots=[project_root])
    arguments = {"project_id": PROJECT_ID, "error": "out of memory", "version": CORPUS_VERSION}
    assert registry_route(empty, "docs.error_search", arguments)["data"]["status"] == "UNAVAILABLE"
    assert control_route(empty, "docs_error_search", arguments)["data"]["status"] == "UNAVAILABLE"
    empty.db.close()


def test_documentation_root_permission_refusals_are_preserved(project_root: Path, tmp_path: Path):
    index = OfflineDocsIndex(tmp_path / "roots_index.sqlite3", allowed_roots=[project_root])
    outside = tmp_path / "outside_approved_root.html"
    outside.write_text("not an approved documentation root\n", encoding="utf-8")
    with pytest.raises(ExecutionContractError) as outside_error:
        registry_route(index, "docs.index", _index_args([str(outside)]))
    assert outside_error.value.code == "PERMISSION_DENIED"
    link = project_root / "linked_help"
    link.symlink_to(project_root / "help", target_is_directory=True)
    with pytest.raises(ExecutionContractError) as symlink_error:
        registry_route(index, "docs.index", _index_args([str(link)]))
    assert symlink_error.value.code == "PERMISSION_DENIED"
    index.db.close()


def test_unknown_and_empty_source_refusals_are_preserved(project_root: Path, tmp_path: Path):
    index = OfflineDocsIndex(tmp_path / "unknown_index.sqlite3", allowed_roots=[project_root])
    missing = project_root / "help" / "absent_page.html"
    with pytest.raises(ExecutionContractError) as raised:
        registry_route(index, "docs.index", _index_args([str(missing)]))
    assert raised.value.code == "UNAVAILABLE"
    # The published entry refuses an empty sources list before the handler runs,
    # while the index layer itself would accept it and index nothing. Both layers
    # are asserted so nobody reads one layer leniency as the entry contract.
    with pytest.raises(ExecutionContractError) as empty_entry:
        registry_route(index, "docs.index", _index_args([]))
    assert empty_entry.value.code == "INVALID_REQUEST"
    assert index.index(runtime_id="comsol-6.4", sources=[])["indexed_count"] == 0
    index.db.close()


def test_malformed_control_timeout_is_refused_before_the_docs_branch(docs):
    arguments = {"project_id": PROJECT_ID, "error": "out of memory", "version": CORPUS_VERSION}
    for bad in ("30", -1, True):
        response = control_route(docs, "docs_error_search", arguments,
                                 {"project_id": PROJECT_ID, "rpc_timeout_s": bad})
        assert response["success"] is False
        assert response["error"]["code"] == "INVALID_REQUEST"
        assert "rpc_timeout_s" in response["error"]["message"]


def test_valid_control_timeout_changes_nothing_and_adds_no_ttl_claim(docs):
    arguments = {"project_id": PROJECT_ID, "error": "out of memory", "version": CORPUS_VERSION}
    plain = control_route(docs, "docs_error_search", arguments)
    bounded = control_route(docs, "docs_error_search", arguments,
                            {"project_id": PROJECT_ID, "rpc_timeout_s": 5.0, "execution_timeout_s": 5.0})
    assert plain == bounded
    assert not any("ttl" in key.lower() or "deadline" in key.lower() for key in bounded["data"])


def test_argument_contract_difference_is_pinned_not_hidden(docs):
    # The registry route validates the catalog schema; the control read route
    # does not. This shipped asymmetry is recorded instead of silently unified,
    # so any later change has to update this test on purpose.
    with pytest.raises(ExecutionContractError) as extra_field:
        validate_call("docs.search", {"project_id": PROJECT_ID, "query": "out of memory",
                                      "version": CORPUS_VERSION, "node_type": NODE_TYPE_NEEDLE})
    assert extra_field.value.code == "INVALID_REQUEST"
    with pytest.raises(ExecutionContractError) as missing_required:
        validate_call("docs.error_search", {"project_id": PROJECT_ID, "version": CORPUS_VERSION})
    assert missing_required.value.code == "INVALID_REQUEST"
    unvalidated = control_route(docs, "docs_search",
                                {"project_id": PROJECT_ID, "query": "out of memory",
                                 "version": CORPUS_VERSION, "node_type": NODE_TYPE_NEEDLE})
    assert unvalidated["success"] is True
    assert unvalidated["data"]["status"] == "SUCCEEDED"
    missing_argument = control_route(docs, "docs_error_search", {"version": CORPUS_VERSION})
    assert missing_argument["success"] is False
    assert missing_argument["error"]["code"] == "INVALID_REQUEST"


def test_docs_reads_consult_no_project_authority(docs):
    daemon, response = control_route_pair(docs, "docs_error_search",
                                          {"project_id": PROJECT_ID, "error": "out of memory",
                                           "version": CORPUS_VERSION})
    assert response["success"] is True
    assert daemon.project_authority.calls == []


def test_docs_reads_are_refused_while_closing(docs):
    daemon = _daemon(docs)
    daemon._closing = True
    response = daemon.dispatch({"operation": "docs_error_search",
                                "arguments": {"project_id": PROJECT_ID, "error": "out of memory",
                                              "version": CORPUS_VERSION},
                                "execution": {"project_id": PROJECT_ID}})
    assert response["success"] is False
    assert response["error"]["code"] == "CONTROL_DAEMON_CLOSING"
