from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest

from comsol_mcp._unified_routing import RouteError, Router

HOSTS = ("mac64", "win64", "win2027")


@pytest.fixture
def router():
    r = Router(HOSTS, "mac64")
    r.record("win64", {"success": True, "data": {"project": {"project_id": "p"},
              "model_ref": {"session_id": "s"}}, "execution": {"job_id": "j"}})
    r.record("mac64", {"success": True, "data": {"session_id": "other"}})
    return r


def test_default_and_scope(router):
    assert router.select("operation_call", {"arguments": {"request_id": "j",
        "idempotency_key": "s", "properties": {"job_id": "j", "compute_target": "x"}}}) == "mac64"
    args = {"arguments": {"project_id": "p"}, "execution": {"model_ref": {"session_id": "s"}}}
    original = deepcopy(args)
    assert router.select("operation_call", args) == "win64"
    assert args == original
    assert router.select("job_status", {"job_id": "j"}) == "win64"
    assert router.select("read", {"model_ref": {"project_id": "p"}}) == "win64"


@pytest.mark.parametrize("args", [
    {"compute_target": None}, {"compute_target": "local"}, {"compute_target": []},
    {"execution": {"compute_target": "mac64"}}, {"arguments": {"compute_target": None}},
    {"model_ref": {"compute_target": "win64"}}, {"job_id": []}, {"session_id": ""},
    {"job_id": "j", "execution": {"session_id": "other"}},
    {"arguments": {"model_ref": {"project_id": "p"}}, "compute_target": "win2027"},
    {"job_id": "j", "session_id": "unknown"}, {"project_id": "s"},
])
def test_reject(router, args):
    with pytest.raises(RouteError) as exc:
        router.select("read", args)
    assert exc.value.code


def test_reconnect_failure_and_collision(router):
    router.record("mac64", {"success": False, "data": {"job_id": "new"}})
    with pytest.raises(RouteError, match="compute_target"):
        router.select("job_status", {"job_id": "new"})
    assert router.select("job_status", {"job_id": "new", "compute_target": "win64"}) == "win64"
    router.record("win2027", {"success": True, "data": {"jobs": [{"job_id": "j"}]}})
    with pytest.raises(RouteError):
        router.select("job_status", {"job_id": "j"})


@pytest.mark.parametrize("operation", ["session.stop", "job_cancel", "server_disconnect",
    "delete_feature", "geometry.feature_remove", "server_shutdown", "prune_loaded_models"])
@pytest.mark.parametrize("wrapper", [None, "operation_call", "registry_call"])
def test_destructive(router, operation, wrapper):
    args = {"project_id": "p"}
    if wrapper:
        args["operation_id"] = operation
    with pytest.raises(RouteError, match="compute_target"):
        router.select(wrapper or operation, args)
    assert router.select(wrapper or operation, dict(args, compute_target="win64")) == "win64"


@pytest.mark.parametrize("runtime,host", [
    ("comsol-install:C%3A%5CProgram%20Files%5CCOMSOL%5CCOMSOLv2027%5CMultiphysics_copy1", "win2027"),
    ("comsol-install:%2FApplications%2FCOMSOL64%2FMultiphysics", "mac64"),
    ("windows-x64/comsol6.4", "win64"),
])
def test_runtime(router, runtime, host):
    for target in HOSTS:
        args = {"compute_target": target, "arguments": {"runtime_id": runtime}}
        if target == host:
            assert router.select("runtime.inspect", args) == host
        else:
            with pytest.raises(RouteError):
                router.select("runtime.inspect", args)


def test_parallel(router):
    def call(i):
        target = HOSTS[i % 3]
        data = {"session_id": str(i)}
        router.record(target, {"success": True, "execution": data})
        assert router.select("read", data) == target

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(call, range(100)))


def test_opaque_runtime(router):
    args = {"execution": {"runtime_id": "custom"}}
    assert router.select("read", args) == "mac64"
    router.record("win64", {"success": True, "data": {"runtime_id": "custom"}})
    with pytest.raises(RouteError):
        router.select("read", args)
    assert router.select("read", dict(args, compute_target="win64")) == "win64"


def test_config():
    with pytest.raises(RouteError):
        Router(("local",), "local")
    with pytest.raises(RouteError):
        Router(("win64",), "mac64")
    with pytest.raises(RouteError):
        Router(("win64",), "win64").select("read", {"compute_target": "win2027"})
