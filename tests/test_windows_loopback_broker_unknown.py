from comsol_mcp import _windows_loopback_exemption as loopback


class _Bridge:
    def __init__(self, state):
        self.state = state
        self.writes = []

    def read(self):
        return self.state

    def write(self, entries):
        self.writes.append(entries)


def test_uncertain_apply_never_issues_an_automatic_compensation_write():
    baseline, applied = [], [{"sid_hex": "010203", "attributes": 0}]
    bridge = _Bridge(applied)
    assert loopback._compensate(bridge, baseline, applied) == "EFFECT_PRESENT_RECOVERY_REQUIRED"
    assert bridge.writes == []


def test_uncertain_restore_never_automatically_replays_the_restore():
    baseline, applied = [], [{"sid_hex": "010203", "attributes": 0}]
    bridge = _Bridge(applied)
    assert loopback._restore_recovery(bridge, baseline, applied) == "APPLIED_STATE_RECOVERY_REQUIRED"
    assert bridge.writes == []
