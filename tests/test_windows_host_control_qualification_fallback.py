"""Software-fixture checks for the managed qualification host-control fallback.

Covers the real SCM issuer route, store admission and its unchanged literal
scope journal, the executor-side scope recomputation and the AppContainer
RESTORE pre-check. All data is synthetic Windows data on Darwin: no COMSOL, no
native SDK, no live service and no native admission. None of it is native or
product acceptance evidence.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
from types import MappingProxyType, SimpleNamespace

import pytest

from comsol_mcp import _w26_os_resources as resources
from comsol_mcp import _windows_appcontainer as leaf
from comsol_mcp import _windows_appcontainer_lifecycle as lifecycle
from comsol_mcp import _windows_host_change as changes
from comsol_mcp import _windows_t037_qualification_recipe as recipes
from comsol_mcp import _windows_worker_bootstrap as prepared
from comsol_mcp._host_scoped_provider import (
    MANAGED_QUALIFICATION_APPLY_SCOPE_SCHEMA, MANAGED_QUALIFICATION_RESTORE_SCOPE_SCHEMA,
    scope_sha256,
)
from comsol_mcp._operation_store import OperationStore
from comsol_mcp._project_authority import ProjectAuthority
from comsol_mcp._windows_host_change import _SOFTWARE_TEST_TOKEN
from comsol_mcp._windows_t037 import WindowsT037ProfileV2
from comsol_mcp._windows_t037_broker import (
    WindowsScmServiceBroker, WindowsT037HostControlIssuer, _SCM_TEST_API_TOKEN,
)
from tests.test_windows_host_change import _grant, _plan, _profile, _write_provider
from tests.test_windows_t037_broker import _ScmApi

SOURCE_SHA256 = "a" * 64
BOOTSTRAP_PLAN_SHA256 = "d" * 64
OTHER_BOOTSTRAP_PLAN_SHA256 = "f" * 64


def _manifest(plan_sha256=BOOTSTRAP_PLAN_SHA256, service_profile_sha256=SOURCE_SHA256):
    """Sealed prepared manifest carrying only the Bootstrap plan digest."""
    return prepared.PreparedLaunchManifest(
        path="C:/comsol/prepared/launch-manifest.json",
        installation_prefix="C:/comsol", service_profile_sha256=service_profile_sha256,
        plan_sha256=plan_sha256, vendor_source_root="C:/vendor", vendor_files=(),
        server_image="bin/mphserver.exe", server_config="bin/mphserver",
        version_file="bin/version.txt", ordered_classpath=(),
        worker_source=prepared.WORKER_SOURCE,
        worker_source_sha256=prepared.WORKER_SOURCE_SHA256,
        worker_source_pin=MappingProxyType({}), jdk_files=MappingProxyType({}),
        generated_classes=(), role_cwds=MappingProxyType({}),
        role_cwd_facts=MappingProxyType({}), runtime_temporaries=MappingProxyType({}),
        configuration_files=(), _seal=prepared._MANIFEST_SEAL)


def _wrapper(profile, *, manifest=None, source_sha256=SOURCE_SHA256):
    return WindowsT037ProfileV2(profile, source_sha256, {"device": 1, "inode": 2},
                                "SOFTWARE_FIXTURE_ONLY", prepared_launch=manifest)


def _recipe(manifest, *, runtime_id="runtime-fallback-test", comsol_version="6.4.0.293",
            roles=("server", "worker")):
    return recipes.QualificationRecipe(recipes.manifest_digest(manifest), runtime_id,
                                       comsol_version, tuple(roles))


def _plan_with(profile, recipe=None, *, extra_input=False, appcontainer=False):
    """The already approved action set, optionally with one recipe entry."""
    if appcontainer:
        policy = profile.windows_isolation
        actions = [{"action_id": "appcontainer-create",
                    "resource_kind": "appcontainer_profile",
                    "resource_name": policy.appcontainer_profile_name, "operation": "CREATE",
                    "desired": {"profile_id": profile.applied_policy_id,
                                "policy_sha256": resources._sha256(policy.as_dict())},
                    "baseline_identity": None, "baseline_sha256": None,
                    "backup_path": None, "backup_sha256": None}]
    else:
        # The approved plan document normalizes proposals to proposed_* fields,
        # so a rebuild supplies the four explicit None proposal fields itself.
        base = _plan(profile).as_dict()
        actions = [{"action_id": action["action_id"], "resource_kind": action["resource_kind"],
                    "resource_name": action["resource_name"], "operation": action["operation"],
                    "desired": action["desired"], "baseline_identity": None,
                    "baseline_sha256": None, "backup_path": None, "backup_sha256": None}
                   for action in base["change_manifest"]]
    operator_inputs = {}
    if recipe is not None:
        operator_inputs[recipes.KEY] = recipe.as_dict()
        if extra_input:
            operator_inputs["operator_note"] = "extra-intent"
    return resources.build_host_change_plan(profile, change_manifest=actions,
                                            operator_inputs=operator_inputs)


def _managed_scope(profile, *, phase, recipe, source_sha256=SOURCE_SHA256,
                   bootstrap_plan_sha256=BOOTSTRAP_PLAN_SHA256, host_id=None):
    """The closed scope the issuer and the executor each rebuild on their own."""
    qualification = recipe.as_dict()
    qualification.pop("prepared_manifest_sha256")
    qualification["bootstrap_plan_sha256"] = bootstrap_plan_sha256
    return {
        "schema": (MANAGED_QUALIFICATION_APPLY_SCOPE_SCHEMA if phase == "APPLY"
                   else MANAGED_QUALIFICATION_RESTORE_SCOPE_SCHEMA),
        "platform": "windows", "ownership_mode": "originalManagedLifetime",
        "host_source": {"t037_source_sha256": source_sha256,
                        "host_resource_profile_sha256": profile.sha256,
                        "host_id": host_id or profile.host_id},
        "root": profile.root.as_dict(),
        "qualification": qualification, "phase": phase,
    }


def _grant_row(profile, action, authorization_ref, scope, *, minutes=60):
    return {"project_id": profile.project_id, "action": action,
            "authorization_ref_sha256": hashlib.sha256(authorization_ref.encode()).hexdigest(),
            "scope_sha256": scope_sha256(profile.project_id, action, scope),
            "expires_at_utc": (datetime.now(timezone.utc) + timedelta(minutes=minutes))
            .strftime("%Y-%m-%dT%H:%M:%SZ")}


def _route(tmp_path, monkeypatch, grants, *, directory="provider"):
    """Real store and real pinned provider; only the Windows workspace lookup is stubbed."""
    profile = _profile()
    store = OperationStore(tmp_path / "operations.sqlite")
    provider = _write_provider(tmp_path / directory, profile, grants(profile))
    authority = ProjectAuthority(store, workspace_root=tmp_path,
                                 permission_provider=lambda: {"host_control", "inspect"},
                                 grant_ceiling={"host_control", "inspect"},
                                 authorization_verifier=provider)
    monkeypatch.setattr(authority, "authorize_operation",
                        lambda project_id, permission: {
                            "project_id": project_id, "workspace": profile.root.path,
                            "policy": {"permissions": [permission]},
                        })
    return profile, store, provider, authority


def _issue_apply(profile, authority, provider, wrapper, plan, authorization_ref, *,
                 with_wrapper=True, profile_source_sha256=None):
    """Issue inside one real synthetic SCM service callback, as the broker requires."""
    holder = {}

    def main(runtime):
        runtime.mark_running()
        try:
            issuer = WindowsT037HostControlIssuer(
                authority=authority, provider=provider, profile=profile,
                profile_source_sha256=(SOURCE_SHA256 if profile_source_sha256 is None
                                       else profile_source_sha256),
                **({"trusted_profile_wrapper": wrapper} if with_wrapper else {}))
            holder["request"] = issuer.issue(runtime, phase="APPLY", plan=plan,
                                             authorization_ref=authorization_ref)
        except BaseException as error:  # surfaced to the assertion, never swallowed
            holder["error"] = error
        service.handler(1, 0, None, None)

    service = _ScmApi()
    WindowsScmServiceBroker._for_software_test(profile.windows_isolation.service_name, main,
                                               api=service, token=_SCM_TEST_API_TOKEN).run()
    return holder


def _begin(store, authority, provider, profile, *, phase, plan_sha256, authorization_ref,
           fallback_scope=None, source_plan_sha256=None, source_receipt_sha256=None):
    return store.begin_host_control_operation(
        authority=authority, provider=provider, profile=profile, phase=phase,
        plan_sha256=plan_sha256, authorization_ref=authorization_ref,
        baseline={"dependency_sha256": "e" * 64},
        source_plan_sha256=source_plan_sha256, source_receipt_sha256=source_receipt_sha256,
        fallback_scope=fallback_scope)


def _admissions(store):
    return store.db.execute(
        "SELECT * FROM host_control_admissions ORDER BY admission_id").fetchall()


def _admission_identities(store):
    """Durable identity, state and journal digest of every admission row."""
    return [(row["admission_id"], row["operation_id"], row["job_id"], row["state"],
             row["plan_sha256"], row["scope_sha256"]) for row in _admissions(store)]



def test_issuer_uses_the_qualification_grant_only_after_the_literal_scope_is_refused(
        tmp_path, monkeypatch):
    manifest = _manifest()
    recipe = _recipe(manifest)
    profile, store, provider, authority = _route(
        tmp_path, monkeypatch,
        lambda p: [_grant_row(p, "host.change.apply", "qual-apply",
                              _managed_scope(p, phase="APPLY", recipe=recipe))])
    try:
        plan = _plan_with(profile, recipe)
        holder = _issue_apply(profile, authority, provider,
                              _wrapper(profile, manifest=manifest), plan, "qual-apply")
        assert "error" not in holder, repr(holder.get("error"))
        request = holder["request"]
        assert request.phase == "APPLY" and request.plan is plan
        assert request.profile_sha256 == profile.sha256
        assert request.profile_source_sha256 == SOURCE_SHA256
        # No scope, recipe or envelope ever travels on the request object.
        assert not hasattr(request, "fallback_scope")
        assert _admissions(store) == []
    finally:
        provider.close()
        store.close()


@pytest.mark.parametrize("mode", ["no_wrapper", "unprepared_wrapper", "unrelated_qualification"])
def test_a_valid_literal_apply_grant_still_authorizes_without_any_qualification(
        tmp_path, monkeypatch, mode):
    manifest = _manifest()
    recipe = _recipe(manifest)
    plan = _plan_with(_profile(), recipe)

    def grants(p):
        rows = [_grant(p, "host.change.apply", "literal-once", plan.sha256, phase="APPLY")]
        if mode == "unrelated_qualification":
            rows.append(_grant_row(p, "host.change.apply", "literal-once",
                                   _managed_scope(p, phase="APPLY", recipe=recipe,
                                                  bootstrap_plan_sha256=OTHER_BOOTSTRAP_PLAN_SHA256)))
        return rows

    profile, store, provider, authority = _route(tmp_path, monkeypatch, grants)
    try:
        wrapper = _wrapper(profile, manifest=(None if mode == "unprepared_wrapper" else manifest))
        holder = _issue_apply(profile, authority, provider, wrapper, plan, "literal-once",
                              with_wrapper=(mode != "no_wrapper"))
        assert "error" not in holder, repr(holder.get("error"))
        assert holder["request"].approval.plan_sha256 == plan.sha256
        assert _admissions(store) == []
    finally:
        provider.close()
        store.close()


@pytest.mark.parametrize("fault", ["copied_source", "foreign_profile", "not_a_wrapper"])
def test_issuer_refuses_a_wrapper_that_is_not_the_exact_loaded_profile(tmp_path, monkeypatch, fault):
    manifest = _manifest()
    recipe = _recipe(manifest)
    plan = _plan_with(_profile(), recipe)
    profile, store, provider, authority = _route(
        tmp_path, monkeypatch,
        lambda p: [_grant_row(p, "host.change.apply", "qual-apply",
                              _managed_scope(p, phase="APPLY", recipe=recipe))])
    try:
        if fault == "copied_source":
            presented = replace(_wrapper(profile, manifest=manifest),
                                source_sha256=OTHER_BOOTSTRAP_PLAN_SHA256)
        elif fault == "foreign_profile":
            presented = _wrapper(replace(profile, host_id="host-other"), manifest=manifest)
        else:
            presented = profile
        holder = _issue_apply(profile, authority, provider, presented, plan, "qual-apply")
        assert "request" not in holder
        assert holder["error"].code == "HOST_CONTROL_ISSUER_TRUSTED_COMPONENT_REQUIRED"
        assert _admissions(store) == []
    finally:
        provider.close()
        store.close()


@pytest.mark.parametrize("fault", ["no_wrapper", "no_manifest", "wrong_manifest", "extra_input",
                                   "no_recipe", "wrong_bootstrap", "wrong_runtime", "wrong_version",
                                   "wrong_roles", "expired", "wrong_ref"])
def test_issuer_refuses_apply_unless_every_qualification_binding_is_exact(tmp_path, monkeypatch, fault):
    manifest = _manifest()
    recipe = _recipe(manifest)
    grant_kwargs = {}
    plan_recipe = recipe
    if fault == "wrong_manifest":
        plan_recipe = _recipe(_manifest(plan_sha256=OTHER_BOOTSTRAP_PLAN_SHA256))
    if fault == "wrong_bootstrap":
        grant_kwargs["bootstrap_plan_sha256"] = OTHER_BOOTSTRAP_PLAN_SHA256
    grant_recipe = recipe
    if fault == "wrong_runtime":
        grant_recipe = _recipe(manifest, runtime_id="other-runtime")
    elif fault == "wrong_version":
        grant_recipe = _recipe(manifest, comsol_version="6.3.0.290")
    elif fault == "wrong_roles":
        grant_recipe = _recipe(manifest, roles=("worker",))
    grant_ref = "other-ref" if fault == "wrong_ref" else "qual-apply"
    minutes = -5 if fault == "expired" else 60
    profile, store, provider, authority = _route(
        tmp_path, monkeypatch,
        lambda p: [_grant_row(p, "host.change.apply", grant_ref,
                              _managed_scope(p, phase="APPLY", recipe=grant_recipe, **grant_kwargs),
                              minutes=minutes)])
    try:
        if fault == "no_recipe":
            plan = _plan_with(profile, None)
        elif fault == "extra_input":
            plan = _plan_with(profile, plan_recipe, extra_input=True)
        else:
            plan = _plan_with(profile, plan_recipe)
        wrapper = _wrapper(profile, manifest=(None if fault == "no_manifest" else manifest))
        holder = _issue_apply(profile, authority, provider, wrapper, plan, "qual-apply",
                              with_wrapper=(fault != "no_wrapper"))
        assert "request" not in holder
        assert holder["error"].code == "HOST_CONTROL_AUTHORIZATION_REQUIRED"
        assert _admissions(store) == []
    finally:
        provider.close()
        store.close()


def _literal_scope_from_row(profile, row):
    return {"root": profile.root.as_dict(), "host_id": profile.host_id,
            "profile_sha256": profile.sha256, "plan_sha256": row["plan_sha256"],
            "phase": row["phase"], "source_plan_sha256": row["source_plan_sha256"],
            "source_receipt_sha256": row["source_receipt_sha256"]}


def test_store_admits_apply_and_restore_and_still_journals_the_literal_scope(tmp_path, monkeypatch):
    manifest = _manifest()
    recipe = _recipe(manifest)
    profile, store, provider, authority = _route(
        tmp_path, monkeypatch, lambda p: [
            _grant_row(p, "host.change.apply", "qual-apply",
                       _managed_scope(p, phase="APPLY", recipe=recipe)),
            _grant_row(p, "host.change.restore", "qual-restore",
                       _managed_scope(p, phase="RESTORE", recipe=recipe))])
    try:
        plan = _plan_with(profile, recipe)
        _record, apply_admission = _begin(
            store, authority, provider, profile, phase="APPLY", plan_sha256=plan.sha256,
            authorization_ref="qual-apply",
            fallback_scope=_managed_scope(profile, phase="APPLY", recipe=recipe))
        _record, restore_admission = _begin(
            store, authority, provider, profile, phase="RESTORE", plan_sha256="9" * 64,
            authorization_ref="qual-restore", source_plan_sha256=plan.sha256,
            source_receipt_sha256="8" * 64,
            fallback_scope=_managed_scope(profile, phase="RESTORE", recipe=recipe))
        rows = {row["phase"]: row for row in _admissions(store)}
        assert set(rows) == {"APPLY", "RESTORE"}
        for phase, row in rows.items():
            action = "host.change." + phase.lower()
            assert row["scope_sha256"] == scope_sha256(
                profile.project_id, action, _literal_scope_from_row(profile, row))
            assert row["scope_sha256"] != scope_sha256(
                profile.project_id, action, _managed_scope(profile, phase=phase, recipe=recipe))
        assert apply_admission["state"] == restore_admission["state"] == "ADMITTED"
        metadata = store.get_operation(apply_admission["operation_id"])["metadata"]
        assert metadata["host_control"]["plan_sha256"] == plan.sha256
        assert "qualification" not in metadata["host_control"]
    finally:
        provider.close()
        store.close()


def test_store_consumes_the_reference_once_and_refuses_an_expired_qualification(tmp_path, monkeypatch):
    manifest = _manifest()
    recipe = _recipe(manifest)
    profile, store, provider, authority = _route(
        tmp_path, monkeypatch, lambda p: [
            _grant_row(p, "host.change.apply", "qual-apply",
                       _managed_scope(p, phase="APPLY", recipe=recipe))])
    try:
        plan = _plan_with(profile, recipe)
        scope = _managed_scope(profile, phase="APPLY", recipe=recipe)
        _begin(store, authority, provider, profile, phase="APPLY", plan_sha256=plan.sha256,
               authorization_ref="qual-apply", fallback_scope=scope)
        with pytest.raises(resources.ResourcePolicyError) as replayed:
            _begin(store, authority, provider, profile, phase="APPLY", plan_sha256=plan.sha256,
                   authorization_ref="qual-apply", fallback_scope=scope)
        assert replayed.value.code == "HOST_CONTROL_AUTHORIZATION_REPLAYED"
        admitted = _admission_identities(store)
        assert len(admitted) == 1

        # The expired grant lives in a second, isolated store and provider, so a
        # row that the valid admission above already committed can never be
        # mistaken for one this expired request would add.
        expired_root = tmp_path / "expired-route"
        expired_root.mkdir()
        (expired_profile, expired_store, expired_provider,
         expired_authority) = _route(
            expired_root, monkeypatch, lambda p: [
                _grant_row(p, "host.change.apply", "qual-apply",
                           _managed_scope(p, phase="APPLY", recipe=recipe), minutes=-5)],
            directory="expired-provider")
        try:
            before = _admission_identities(expired_store)
            with pytest.raises(resources.ResourcePolicyError) as refused:
                _begin(expired_store, expired_authority, expired_provider, expired_profile,
                       phase="APPLY", plan_sha256=plan.sha256,
                       authorization_ref="qual-apply", fallback_scope=scope)
            assert refused.value.code == "HOST_CONTROL_AUTHORIZATION_REQUIRED"
            assert _admission_identities(expired_store) == before == []
        finally:
            expired_provider.close()
            expired_store.close()
        # The expired attempt also never disturbs the committed valid admission.
        assert _admission_identities(store) == admitted
    finally:
        provider.close()
        store.close()


@pytest.mark.parametrize("tamper", ["host_id", "root", "profile_sha", "phase_schema",
                                   "phase_value", "not_mapping"])
def test_store_refuses_a_fallback_that_does_not_name_the_admitted_binding(tmp_path, monkeypatch, tamper):
    manifest = _manifest()
    recipe = _recipe(manifest)
    plan = _plan_with(_profile(), recipe)
    profile, store, provider, authority = _route(
        tmp_path, monkeypatch, lambda p: [
            _grant_row(p, "host.change.apply", "qual-apply",
                       _managed_scope(p, phase="APPLY", recipe=recipe))])
    try:
        scope = _managed_scope(profile, phase="APPLY", recipe=recipe)
        if tamper == "host_id":
            scope = {**scope, "host_source": {**scope["host_source"], "host_id": "host-other"}}
        elif tamper == "root":
            scope = {**scope, "root": {**scope["root"], "file_id": "other-file"}}
        elif tamper == "profile_sha":
            scope = {**scope, "host_source": {**scope["host_source"],
                                             "host_resource_profile_sha256": "1" * 64}}
        elif tamper == "phase_schema":
            scope = {**scope, "schema": MANAGED_QUALIFICATION_RESTORE_SCOPE_SCHEMA}
        elif tamper == "phase_value":
            scope = {**scope, "phase": "RESTORE"}
        else:
            scope = "not-a-mapping"
        with pytest.raises(resources.ResourcePolicyError) as refused:
            _begin(store, authority, provider, profile, phase="APPLY", plan_sha256=plan.sha256,
                   authorization_ref="qual-apply", fallback_scope=scope)
        assert refused.value.code == "HOST_CONTROL_AUTHORIZATION_REQUIRED"
        assert _admissions(store) == []
    finally:
        provider.close()
        store.close()


_SHELL_MARKER = "SOFTWARE_ONLY_FIXTURE_SHELL"


def _sealed_origin(wrapper, *, profile_path="trusted-startup-profile.json"):
    """A real loader origin, issued with the private native loader token."""
    return changes._TrustedProfileLoadOrigin(
        wrapper=wrapper, profile_path=profile_path,
        seal=changes._NATIVE_PROFILE_LOADER_TOKEN)


def _scope_shell(profile, *, origin, software_only=False):
    """SOFTWARE_ONLY shell that supplies only what the real scope method reads.

    object.__new__ gives this object no store, provider, authority or Windows
    API, and it claims no native executor: only software_only, the loaded
    profile and a sealed loader origin are set, so the production
    _managed_qualification_scope runs unstubbed. Any attempt to reach the store
    would fail on a missing attribute. This is a software seam and is not native
    Windows or product acceptance evidence.
    """
    shell = object.__new__(changes.WindowsHostChangeExecutor)
    shell.software_fixture_marker = _SHELL_MARKER
    shell.software_only = software_only
    shell.profile = profile
    shell._trusted_profile_load_origin = origin
    return shell


def test_the_executor_itself_rebuilds_the_apply_and_restore_qualification_scope():
    manifest = _manifest()
    recipe = _recipe(manifest)
    profile = _profile()
    plan = _plan_with(profile, recipe)
    shell = _scope_shell(profile, origin=_sealed_origin(_wrapper(profile, manifest=manifest)))
    applied = shell._managed_qualification_scope(
        plan, phase="APPLY", plan_sha256=plan.sha256, source_plan_sha256=None)
    assert applied == _managed_scope(profile, phase="APPLY", recipe=recipe)
    restore_sha = "9" * 64
    restored = shell._managed_qualification_scope(
        plan, phase="RESTORE", plan_sha256=restore_sha, source_plan_sha256=plan.sha256)
    assert restored == _managed_scope(profile, phase="RESTORE", recipe=recipe)
    # A qualification grant binds the Bootstrap plan, never a runtime plan.
    assert restore_sha not in repr(restored)


@pytest.mark.parametrize("fault", ["wrong_manifest", "extra_input", "no_origin",
                                   "forged_origin", "foreign_wrapper", "unprepared_wrapper",
                                   "software_only", "wrong_plan_binding",
                                   "unsupported_phase", "not_a_plan"])
def test_the_executor_never_invents_a_qualification_scope(fault):
    manifest = _manifest()
    recipe = _recipe(manifest)
    profile = _profile()
    plan = _plan_with(profile, recipe, extra_input=(fault == "extra_input"))
    manifest_sha = (BOOTSTRAP_PLAN_SHA256 if fault != "wrong_manifest"
                    else OTHER_BOOTSTRAP_PLAN_SHA256)
    launch = None if fault == "unprepared_wrapper" else _manifest(plan_sha256=manifest_sha)
    if fault == "no_origin":
        origin = None
    elif fault == "forged_origin":
        origin = SimpleNamespace(profile_wrapper=_wrapper(profile, manifest=launch),
                                 profile_path="forged.json", _seal=None)
    else:
        origin_profile = (replace(profile, host_id="host-other")
                          if fault == "foreign_wrapper" else profile)
        origin = _sealed_origin(_wrapper(origin_profile, manifest=launch))
    shell = _scope_shell(profile, origin=origin, software_only=(fault == "software_only"))
    assert shell._managed_qualification_scope(
        plan.as_dict() if fault == "not_a_plan" else plan,
        phase=("DELETE" if fault == "unsupported_phase" else "APPLY"),
        plan_sha256=("7" * 64 if fault == "wrong_plan_binding" else plan.sha256),
        source_plan_sha256=None) is None


@pytest.mark.parametrize("binding", ["apply_wrong_plan", "apply_names_a_source",
                                    "restore_without_source_plan", "restore_source_is_other",
                                    "restore_source_only_as_plan"])
def test_the_executor_binds_the_fallback_plan_digest_to_one_exact_phase(binding):
    """A qualification fallback never crosses phases; the literal route stays intact."""
    manifest = _manifest()
    recipe = _recipe(manifest)
    profile = _profile()
    plan = _plan_with(profile, recipe)
    restore_sha = "9" * 64
    cases = {
        "apply_wrong_plan": ("APPLY", "7" * 64, None),
        "apply_names_a_source": ("APPLY", plan.sha256, plan.sha256),
        "restore_without_source_plan": ("RESTORE", plan.sha256, None),
        "restore_source_is_other": ("RESTORE", restore_sha, "6" * 64),
        "restore_source_only_as_plan": ("RESTORE", plan.sha256, restore_sha),
    }
    phase, plan_sha256, source_plan_sha256 = cases[binding]
    shell = _scope_shell(profile, origin=_sealed_origin(_wrapper(profile, manifest=manifest)))
    assert shell._managed_qualification_scope(
        plan, phase=phase, plan_sha256=plan_sha256,
        source_plan_sha256=source_plan_sha256) is None
    # The same shell still answers its own phase, so the refusal above is the
    # binding rule and not a broken fixture.
    assert shell._managed_qualification_scope(
        plan, phase="APPLY", plan_sha256=plan.sha256, source_plan_sha256=None) is not None
    assert shell._managed_qualification_scope(
        plan, phase="RESTORE", plan_sha256=restore_sha,
        source_plan_sha256=plan.sha256) is not None


def test_the_store_admits_the_scope_the_executor_itself_recomputed(tmp_path, monkeypatch):
    manifest = _manifest()
    recipe = _recipe(manifest)
    profile = _profile()
    plan = _plan_with(profile, recipe)
    recomputed = _scope_shell(
        profile, origin=_sealed_origin(_wrapper(profile, manifest=manifest)),
    )._managed_qualification_scope(plan, phase="APPLY", plan_sha256=plan.sha256,
                                   source_plan_sha256=None)
    assert recomputed is not None
    route_profile, store, provider, authority = _route(
        tmp_path, monkeypatch, lambda p: [
            _grant_row(p, "host.change.apply", "qual-apply", recomputed)],
        directory="recomputed-provider")
    try:
        _record, admission = _begin(store, authority, provider, route_profile, phase="APPLY",
                                    plan_sha256=plan.sha256, authorization_ref="qual-apply",
                                    fallback_scope=recomputed)
        row = _admissions(store)[0]
        assert admission["state"] == "ADMITTED"
        literal = scope_sha256(route_profile.project_id, "host.change.apply",
                               _literal_scope_from_row(route_profile, row))
        assert row["scope_sha256"] == literal
        assert row["scope_sha256"] != scope_sha256(
            route_profile.project_id, "host.change.apply", recomputed)
    finally:
        provider.close()
        store.close()


def test_store_admits_a_valid_literal_scope_beside_an_unusable_fallback(tmp_path, monkeypatch):
    recipe = _recipe(_manifest())
    plan = _plan_with(_profile(), recipe)
    profile, store, provider, authority = _route(
        tmp_path, monkeypatch, lambda p: [
            _grant(p, "host.change.apply", "literal-once", plan.sha256, phase="APPLY")],
        directory="literal-store-provider")
    try:
        _begin(store, authority, provider, profile, phase="APPLY", plan_sha256=plan.sha256,
               authorization_ref="literal-once",
               fallback_scope=_managed_scope(profile, phase="APPLY", recipe=recipe,
                                             bootstrap_plan_sha256=OTHER_BOOTSTRAP_PLAN_SHA256))
        row = _admissions(store)[0]
        assert row["scope_sha256"] == scope_sha256(
            profile.project_id, "host.change.apply", _literal_scope_from_row(profile, row))
    finally:
        provider.close()
        store.close()



def test_admit_refuses_for_a_software_executor_and_forwards_a_native_scope(tmp_path, monkeypatch):
    """The software executor stays literal-only; a native scope reaches the store."""
    manifest = _manifest()
    recipe = _recipe(manifest)
    profile, store, provider, authority = _route(
        tmp_path, monkeypatch, lambda p: [
            _grant_row(p, "host.change.apply", "qual-apply",
                       _managed_scope(p, phase="APPLY", recipe=recipe))],
        directory="admit-provider")
    executor = changes.WindowsHostChangeExecutor._for_software_test(
        store=store, authority=authority, profile=profile, api=SimpleNamespace(),
        token=_SOFTWARE_TEST_TOKEN)
    try:
        plan = _plan_with(profile, recipe)
        # Mirrors the existing AppContainer lifecycle fixture: an origin is
        # attached to a software-test executor to exercise the wiring only.
        executor._trusted_profile_load_origin = changes._TrustedProfileLoadOrigin(
            wrapper=_wrapper(profile, manifest=manifest), profile_path="trusted-profile.json",
            seal=changes._NATIVE_PROFILE_LOADER_TOKEN)
        approval = resources.HostChangeApproval(plan.sha256, "qual-apply")
        baseline = {"dependency_sha256": "e" * 64}
        with pytest.raises(resources.ResourcePolicyError) as refused:
            executor._admit(phase="APPLY", plan_sha256=plan.sha256, approval=approval,
                            baseline=baseline, plan=plan)
        assert refused.value.code == "HOST_CONTROL_AUTHORIZATION_REQUIRED"
        assert _admissions(store) == []

        asked = []

        def recomputed(candidate, *, phase, plan_sha256, source_plan_sha256):
            asked.append((candidate is plan, phase, plan_sha256, source_plan_sha256))
            return _managed_scope(profile, phase="APPLY", recipe=recipe)

        # A native executor cannot be constructed on Darwin, so the executor's
        # own recomputation is stubbed at its own seam; everything downstream is
        # the unchanged production path.
        monkeypatch.setattr(executor, "_managed_qualification_scope", recomputed)
        admission = executor._admit(phase="APPLY", plan_sha256=plan.sha256,
                                    approval=approval, baseline=baseline, plan=plan)
        assert asked == [(True, "APPLY", plan.sha256, None)]
        # _admit hands back its private admission handle, never the store tuple.
        assert type(admission) is changes._ExecutionAdmission
        assert admission.operation_id and admission.job_id and admission.admission_id
        row = _admissions(store)[0]
        assert row["admission_id"] == admission.admission_id
        assert store.host_control_admission_state(admission.admission_id) == "ADMITTED"
        operation = store.get_operation(admission.operation_id)
        assert operation["status"] == "QUEUED"
        assert operation["operation"] == "host.change.apply"
        assert store.operation_job(admission.operation_id)["job_id"] == admission.job_id
        # The qualification-backed admission still journals the literal scope.
        assert row["scope_sha256"] == scope_sha256(
            profile.project_id, "host.change.apply", _literal_scope_from_row(profile, row))
    finally:
        provider.close()
        store.close()


class _ProviderRecorder:
    """Wraps the pinned provider only to observe which scopes were asked."""

    def __init__(self, provider):
        self.provider = provider
        self.asked = []

    def verify_scope(self, project_id, action, scope, authorization_ref):
        self.asked.append((action, dict(scope)))
        return self.provider.verify_scope(project_id, action, scope, authorization_ref)

    def _assert_stable(self):
        self.provider._assert_stable()


def _appcontainer_pair(executor, plan):
    """The deterministic AppContainer CREATE receipt and restore fingerprint."""
    action = changes._normalize_supported_actions(plan, executor.profile)[1][0]
    rows = ({"action_id": action["action_id"], "resource_kind": "appcontainer_profile",
             "resource_key": action["resource_key"],
             "created_resource_sha256": resources._sha256(
                 lifecycle._expected_created_resource(executor.profile)),
             "prior_resource_sha256": None, "prior_backup_path": None},)
    receipt = resources.AppliedHostChangeReceipt(
        plan.sha256, executor.profile.host_id, "windows", rows,
        resources._sha256(changes._receipt_payload_v2(plan, executor.profile, rows)))
    return action, receipt


def _appcontainer_selection(executor, plan, receipt, action, *, api):
    restore_body, restore_sha, expected_sha = lifecycle._restore_selection_digest(
        plan, executor.profile, receipt, action)
    effect = SimpleNamespace(executor=SimpleNamespace(api=api), api=api,
                             _restore_attempt=None)
    request = SimpleNamespace(plan=plan, receipt=receipt,
                              project_id=executor.profile.project_id)
    return lifecycle.ProfileRestoreSelection(
        daemon=SimpleNamespace(), request=request, record={}, executor=executor, effect=effect,
        action=action, plan_sha256=plan.sha256, receipt_sha256=receipt.receipt_sha256,
        restore_sha256=restore_sha, restore_body=restore_body,
        expected_resource_sha256=expected_sha, seal=lifecycle._RESTORE_SELECTION_SEAL)


@pytest.mark.parametrize("qualified", [True, False])
def test_appcontainer_restore_precheck_asks_the_same_provider_about_the_same_scope(
        tmp_path, monkeypatch, qualified):
    manifest = _manifest()
    recipe = _recipe(manifest)
    profile, store, provider, authority = _route(
        tmp_path, monkeypatch, lambda p: [
            _grant_row(p, "host.change.restore", "restore-once",
                       _managed_scope(p, phase="RESTORE", recipe=recipe))],
        directory="leaf-provider")
    api = SimpleNamespace(_service_sid_observe=lambda name: {"unconfigured": True})
    executor = changes.WindowsHostChangeExecutor._for_software_test(
        store=store, authority=authority, profile=profile, api=api,
        token=_SOFTWARE_TEST_TOKEN)
    try:
        plan = _plan_with(profile, None, appcontainer=True)
        action, receipt = _appcontainer_pair(executor, plan)
        selection = _appcontainer_selection(executor, plan, receipt, action, api=api)
        executor._on_select_original_appcontainer_profile_effect = lambda *args: selection
        recorder = _ProviderRecorder(provider)
        executor.provider = recorder
        if qualified:
            monkeypatch.setattr(executor, "_managed_qualification_scope",
                                lambda candidate, *, phase, plan_sha256, source_plan_sha256:
                                _managed_scope(profile, phase="RESTORE", recipe=recipe))
        outcome = None
        try:
            leaf.restore(executor, plan, receipt, authorization_ref="restore-once")
        except BaseException as error:  # the deliberately wrong subject follows the gate
            outcome = error
        literal = {"root": profile.root.as_dict(), "host_id": profile.host_id,
                   "profile_sha256": profile.sha256, "plan_sha256": selection.restore_sha256,
                   "phase": "RESTORE", "source_plan_sha256": plan.sha256,
                   "source_receipt_sha256": receipt.receipt_sha256}
        expected = [("host.change.restore", literal)]
        if qualified:
            expected.append(("host.change.restore",
                             _managed_scope(profile, phase="RESTORE", recipe=recipe)))
        assert recorder.asked == expected
        code = getattr(outcome, "code", None)
        if qualified:
            assert code not in {"HOST_CONTROL_AUTHORIZATION_REQUIRED",
                                "HOST_CONTROL_ROOT_AUTHORITY_MISMATCH"}
        else:
            assert code == "HOST_CONTROL_AUTHORIZATION_REQUIRED"
        assert _admissions(store) == []
    finally:
        provider.close()
        store.close()


def test_store_journal_keeps_the_appcontainer_deterministic_restore_scope(tmp_path, monkeypatch):
    manifest = _manifest()
    recipe = _recipe(manifest)
    profile, store, provider, authority = _route(
        tmp_path, monkeypatch, lambda p: [
            _grant_row(p, "host.change.restore", "restore-once",
                       _managed_scope(p, phase="RESTORE", recipe=recipe))],
        directory="leaf-journal-provider")
    executor = changes.WindowsHostChangeExecutor._for_software_test(
        store=store, authority=authority, profile=profile, api=SimpleNamespace(),
        token=_SOFTWARE_TEST_TOKEN)
    try:
        plan = _plan_with(profile, None, appcontainer=True)
        action, receipt = _appcontainer_pair(executor, plan)
        _body, restore_sha, _expected = lifecycle._restore_selection_digest(
            plan, profile, receipt, action)
        _record, admission = _begin(
            store, authority, provider, profile, phase="RESTORE", plan_sha256=restore_sha,
            authorization_ref="restore-once", source_plan_sha256=plan.sha256,
            source_receipt_sha256=receipt.receipt_sha256,
            fallback_scope=_managed_scope(profile, phase="RESTORE", recipe=recipe))
        row = _admissions(store)[0]
        assert row["plan_sha256"] == restore_sha
        assert row["scope_sha256"] == scope_sha256(
            profile.project_id, "host.change.restore", _literal_scope_from_row(profile, row))
        assert admission["state"] == "ADMITTED"
    finally:
        provider.close()
        store.close()
