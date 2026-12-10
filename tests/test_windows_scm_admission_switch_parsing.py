"""argv-shape checks for the one bare startup-admission switch on the SCM route.

Both the endpoint reader and the native publisher parse the installed binPath with
the same shared helper.  The barrier switch selects code already inside the pinned
image, so it carries no value; every other switch must keep the exact pairing,
allowed-name and no-duplicate-key rules it already had.  Software only.
"""

from __future__ import annotations

import pytest

from comsol_mcp import _windows_scm_endpoint as endpoint
from comsol_mcp import _windows_scm_publisher_native as publisher
from comsol_mcp import _windows_service_admission as admission

ALLOWED = {"--home", "--windows-scm-service-name", "--windows-t037-profile",
           "--host-provider-config", "--memory-resource-config",
           "--disk-resource-config", "--windows-scm-bootstrap-request"}
SWITCH = admission.BARRIER_FLAG


class Refused(Exception):
    pass


def _on_bad(code):
    raise Refused(code)


def test_the_switch_is_one_pinned_token_shared_by_every_side():
    # The plan/config unit and both services must spell the same token; a drift
    # here would silently un-select the barrier code in the installed image.
    assert endpoint.ADMISSION_BARRIER_SWITCH == SWITCH
    assert admission.BARRIER_FLAG == "--windows-scm-admission-barrier"
    from comsol_mcp import _windows_bootstrap_service_quiescence as owner
    import re
    assert re.fullmatch(owner.BARRIER_FLAG_PATTERN, SWITCH)
    assert owner.valid_barrier_source(admission.CONSUMER_SOURCE_RELPATH)


def parse(rest):
    return endpoint._options(rest, ALLOWED, _on_bad, "SCM_ARGV")


def test_the_bare_switch_is_accepted_once_at_any_position():
    base = ["--home", "C:\\h", "--windows-scm-service-name", "Svc",
            "--windows-t037-profile", "C:\\p.json"]
    for rest in (base + [SWITCH], [SWITCH] + base,
                 base[:2] + [SWITCH] + base[2:]):
        options, barrier = parse(rest)
        assert barrier == 1, rest
        assert set(options) == {"--home", "--windows-scm-service-name",
                               "--windows-t037-profile"}, rest
        # the exact-count rule the publisher applies still balances
        assert len(options) * 2 + barrier == len(rest)


def test_a_second_copy_is_refused_rather_than_absorbed():
    with pytest.raises(Refused) as caught:
        parse(["--home", "C:\\h", SWITCH, SWITCH])
    assert caught.value.args == ("SCM_ARGV",)
    with pytest.raises(Refused):
        parse([SWITCH, "--home", "C:\\h", SWITCH])


def test_the_switch_never_stands_in_for_a_missing_value():
    # A value position is still a value: the token must not be counted as the
    # barrier, and a switch with no value stays an incomplete pairing.
    options, barrier = parse(["--home", SWITCH])
    assert barrier == 0 and options == {"--home": SWITCH}
    with pytest.raises(Refused):
        parse(["--home"])
    with pytest.raises(Refused):
        parse(["--windows-scm-service-name", "Svc", SWITCH, "--home"])


def test_the_existing_command_rules_are_not_loosened_by_the_switch():
    for rest in (["--unknown", "x", SWITCH],              # not an allowed name
                 ["--home", "C:\\h", "--home", "C:\\h", SWITCH],  # duplicate key
                 ["--home", "C:\\h", "loose-token", SWITCH],       # bare token
                 ["--windows-scm-bootstrap-request", "C:\\req", SWITCH]):
        if rest[0] == "--windows-scm-bootstrap-request":
            # the auto-start switch is still a legal *parsed* value: refusing the
            # combination is the service's job, not the shared parser's
            options, barrier = parse(rest)
            assert barrier == 1
            assert options["--windows-scm-bootstrap-request"] == "C:\\req"
            continue
        with pytest.raises(Refused):
            parse(rest)


def test_the_publisher_uses_the_same_helper_and_the_same_switch():
    # The native publisher must not grow its own argv rules: it calls the shared
    # parser, so one token definition cannot drift into two behaviours.
    assert publisher.e is endpoint
    assert publisher.e.ADMISSION_BARRIER_SWITCH == SWITCH
    options, barrier = publisher.e._options(["--home", "C:\\h", SWITCH], ALLOWED,
                                            _on_bad, "SCM_SOURCE")
    assert options == {"--home": "C:\\h"} and barrier == 1
    with pytest.raises(Refused) as caught:
        publisher.e._options([SWITCH, SWITCH], ALLOWED, _on_bad, "SCM_SOURCE")
    assert caught.value.args == ("SCM_SOURCE",)
