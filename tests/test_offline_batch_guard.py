"""Tiny synthetic fixtures for offline_batch_guard. No repository tests, no COMSOL.

Each case allocates at most tens of megabytes and uses short sample and grace windows.
The cases exist to pin the honesty rules: a hung single test and a start-up hang are
still stopped, an empty or all-skipped selection is never a pass, an unguarded run is
never a pass, a broken sampler is lost contact, and a bad allowlist or a stale output
root is refused before any child exists.
"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

TOOL = (Path(__file__).resolve().parents[1] / "tools" / "offline_batch_guard"
        / "offline_batch_guard.py")
STATIC_SOURCE = TOOL.read_text(encoding="utf-8")
ALLOC = "48000000"
PYROOT = str(Path(sys.executable).resolve().parent)

SMALL = []
for _i in range(3):
    SMALL += ["def test_small_%d():" % _i, "    assert sum(range(10)) == 45", ""]
NO_TESTS = ["def helper():", "    return 1", ""]
ALL_SKIPPED = ["import pytest", ""]
for _i in range(2):
    ALL_SKIPPED += ["@pytest.mark.skip(reason='synthetic')", "def test_skipped_%d():" % _i,
                    "    assert False", ""]
STUCK = ["import time", ""] + SMALL + ["def test_stuck():", "    big = bytearray(" + ALLOC + ")",
         "    assert len(big) == " + ALLOC, "    time.sleep(30)", ""]
HANG = ["import time", "def test_hang():", "    time.sleep(30)", ""]
IMPORT_HANG = ["import time", "_BIG = bytearray(" + ALLOC + ")", "assert len(_BIG) == " + ALLOC,
               "time.sleep(30)", "def test_never_reached():", "    assert False", ""]
FAILING = ["def test_failing():", "    raise AssertionError()", ""]
STUBBORN = ["import signal, time",
            "signal.signal(signal.SIGTERM, lambda *a: time.sleep(30))", "", "_K = []", ""]
for _i in range(4):
    STUBBORN += ["def test_stub_%d():" % _i, "    _K.append(bytearray(" + ALLOC + "))",
                 "    time.sleep(1)", ""]


def sha_for(files):
    return hashlib.sha256((chr(10).join(files) + chr(10)).encode("utf-8")).hexdigest()


def write_repo(tmp_path, entries):
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True, exist_ok=True)
    for name, lines in entries:
        (root / "tests" / name).write_text(chr(10).join(lines) + chr(10), encoding="utf-8")
    return root


def guard_cmd(root, out, basetemp, names, digest=None):
    files = ["tests/" + name for name in names]
    return [sys.executable, "-B", str(TOOL), "--repo", str(root), "--python", sys.executable,
            "--interpreter-root", PYROOT, "--basetemp-root", str(basetemp), "--out", str(out),
            "--reviewed-manifest-sha256", digest or sha_for(files), "--files"] + files


def run_guard(root, out, basetemp, names, extra=(), digest=None):
    proc = subprocess.run(guard_cmd(root, out, basetemp, names, digest) + list(extra),
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=300)
    receipt_path = out / "receipt.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8")) if receipt_path.is_file() else None
    return proc, receipt


def test_pass_records_peak_sources_attribution_and_end_state(tmp_path):
    root = write_repo(tmp_path, [("t_a.py", SMALL)])
    proc, receipt = run_guard(root, tmp_path / "out", tmp_path / "bt", ["t_a.py"],
                              ["--limit-mib", "600", "--sample-interval-s", "0.05"])
    assert proc.returncode == 0, proc.stdout
    assert receipt["status"] == "pass" and receipt["guard"] != "none"
    batch = receipt["batches"][0]
    assert batch["samples"] > 0 and batch["parent_sampled_peak_bytes"] > 0
    assert batch["child_high_water_bytes"] > 0
    assert batch["parent_peak_attribution"] is not None
    assert batch["peak_sources"]["parent_sampled_current_rss"] == batch["parent_sampled_peak_bytes"]
    assert batch["witness_last_row_kind"] == "session_end"
    assert batch["witness_session_exit_status"] == 0
    assert batch["execution_summary"]["executed"] == 3
    assert batch["executed"] == 3 and batch["collected"] == 3


def test_manifest_mismatch_is_refused(tmp_path):
    root = write_repo(tmp_path, [("t_a.py", SMALL), ("t_b.py", SMALL)])
    proc, receipt = run_guard(root, tmp_path / "out", tmp_path / "bt", ["t_a.py"], [],
                              digest=sha_for(["tests/t_a.py", "tests/t_b.py"]))
    assert proc.returncode == 6, proc.stdout
    assert receipt is None


def test_empty_selection_and_all_skipped_are_never_a_pass(tmp_path):
    root = write_repo(tmp_path, [("t_empty.py", NO_TESTS)])
    proc, receipt = run_guard(root, tmp_path / "out1", tmp_path / "bt1", ["t_empty.py"],
                              ["--limit-mib", "600"])
    assert proc.returncode == 8, proc.stdout
    assert receipt["counts"] == {"no_execution": 1}
    assert receipt["batches"][0]["collected"] == 0

    root = write_repo(tmp_path, [("t_skip.py", ALL_SKIPPED)])
    proc, receipt = run_guard(root, tmp_path / "out2", tmp_path / "bt2", ["t_skip.py"],
                              ["--limit-mib", "600"])
    assert proc.returncode == 8, proc.stdout
    batch = receipt["batches"][0]
    assert batch["status"] == "no_execution" and batch["executed"] == 0
    assert batch["collected"] == 2


def test_import_phase_growth_is_stopped_with_no_witness_rows(tmp_path):
    root = write_repo(tmp_path, [("t_import.py", IMPORT_HANG)])
    proc, receipt = run_guard(root, tmp_path / "out", tmp_path / "bt", ["t_import.py"],
                              ["--limit-mib", "60", "--sample-interval-s", "0.05", "--grace-s", "1"])
    assert proc.returncode == 2, proc.stdout
    batch = receipt["batches"][0]
    assert batch["status"] == "over_limit"
    assert batch["witness_rows"] == 0
    assert batch["attribution_phase_at_stop"] == "pre_collect_or_import"
    assert batch["parent_peak_attribution"]["latched_node"] == ""
    assert batch["parent_peak_attribution"]["latched_phase"] == "pre_collect_or_import"
    assert batch["parent_sampled_peak_bytes"] > batch["limit_bytes"]


def test_hung_single_test_is_stopped_without_new_witness_rows(tmp_path):
    root = write_repo(tmp_path, [("t_stuck.py", STUCK)])
    proc, receipt = run_guard(root, tmp_path / "out", tmp_path / "bt", ["t_stuck.py"],
                              ["--limit-mib", "60", "--sample-interval-s", "0.05", "--grace-s", "1"])
    assert proc.returncode == 2, proc.stdout
    batch = receipt["batches"][0]
    assert batch["status"] == "over_limit"
    assert batch["attribution_node_at_stop"] == "tests/t_stuck.py::test_stuck"
    assert batch["witness_rows"] == 8 and batch["execution_summary"] is None
    assert batch["parent_peak_attribution"]["latched_phase"] == "test_body"


def test_hang_without_growth_is_a_timeout(tmp_path):
    root = write_repo(tmp_path, [("t_hang.py", HANG)])
    proc, receipt = run_guard(root, tmp_path / "out", tmp_path / "bt", ["t_hang.py"],
                              ["--limit-mib", "600", "--timeout-s", "1", "--sample-interval-s", "0.05",
                               "--grace-s", "1"])
    assert proc.returncode == 3, proc.stdout
    assert receipt["counts"] == {"timeout": 1}
    assert receipt["batches"][0]["stopped_by"] == "timeout"


def test_broken_sampler_becomes_lost_contact_not_pass(tmp_path):
    stub = tmp_path / "flaky_ps.sh"
    counter = tmp_path / "ps_calls"
    stub.write_text("#!/bin/sh" + chr(10) + "echo x >> " + str(counter) + chr(10)
                    + "if [ $(wc -l < " + str(counter) + ") -le 1 ]; then echo 1000; exit 0; fi"
                    + chr(10) + "echo sampler_down >&2; exit 1" + chr(10), encoding="utf-8")
    os.chmod(str(stub), 0o755)
    root = write_repo(tmp_path, [("t_hang.py", HANG)])
    proc, receipt = run_guard(root, tmp_path / "out", tmp_path / "bt", ["t_hang.py"],
                              ["--sampler", "ps_binary", "--ps-path", str(stub),
                               "--max-sample-failures", "3", "--limit-mib", "600",
                               "--sample-interval-s", "0.05", "--timeout-s", "30", "--grace-s", "1"])
    assert proc.returncode == 5, proc.stdout
    batch = receipt["batches"][0]
    assert batch["status"] == "lost_contact" and batch["sample_failures"] >= 3


def test_no_guard_is_never_reported_as_pass(tmp_path):
    root = write_repo(tmp_path, [("t_a.py", SMALL)])
    proc, receipt = run_guard(root, tmp_path / "out", tmp_path / "bt", ["t_a.py"],
                              ["--no-guard", "--limit-mib", "600"])
    assert proc.returncode == 9, proc.stdout
    assert receipt["status"] == "not_guarded"
    assert receipt["protection_claim"] == "NONE_do_not_treat_as_guarded_pass"
    assert receipt["counts"] == {"unguarded_finished": 1}
    assert receipt["batches"][0]["samples"] == 0


def test_failing_batch_is_not_washed_out_by_a_later_pass(tmp_path):
    # a stub sampler keeps this case about ordering honesty rather than timing: with the
    # real sampler a ~0.1 s batch often yields no usable reading and is honestly graded
    # no_sample, which is pinned separately in the two sample-gate cases below
    stub = make_ps_stub(tmp_path, "40000")
    root = write_repo(tmp_path, [("t_fail.py", FAILING), ("t_a.py", SMALL)])
    proc, receipt = run_guard(root, tmp_path / "out", tmp_path / "bt", ["t_fail.py", "t_a.py"],
                              ["--shard-size", "1", "--continue-after-stop", "--limit-mib", "600",
                               "--sample-interval-s", "0.05", "--sampler", "ps_binary",
                               "--ps-path", str(stub)])
    assert proc.returncode == 4, proc.stdout
    assert receipt["counts"] == {"failed": 1, "pass": 1}
    assert receipt["first_nonzero_batch"] == 0
    assert receipt["sample_integrity"]["gate"] == "ok"


def test_stubborn_child_escalates_and_never_touches_decoy(tmp_path):
    decoy = subprocess.Popen(["/bin/sleep", "30"])
    try:
        root = write_repo(tmp_path, [("t_stub.py", STUBBORN)])
        proc, receipt = run_guard(root, tmp_path / "out", tmp_path / "bt", ["t_stub.py"],
                                  ["--limit-mib", "60", "--sample-interval-s", "0.05", "--grace-s", "0.2"])
        assert proc.returncode == 2, proc.stdout
        assert receipt["batches"][0]["escalated_to_kill"] is True
        assert decoy.poll() is None
    finally:
        decoy.kill()
        decoy.wait()


def test_refusals_never_start_a_child(tmp_path):
    root = write_repo(tmp_path, [("t_a.py", SMALL), ("t_b.py", SMALL)])
    out = tmp_path / "out"
    good = sha_for(["tests/t_a.py"])
    index = [0]

    def base():
        index[0] += 1
        return [sys.executable, "-B", str(TOOL), "--repo", str(root), "--python", sys.executable,
                "--interpreter-root", PYROOT, "--basetemp-root", str(tmp_path / ("bt" + str(index[0]))),
                "--out", str(out / ("refused" + str(index[0]))), "--reviewed-manifest-sha256", good]

    cases = [
        [],
        ["--files", "tests/t_a.py", "--files", "tests"],
        ["--files", "tests/t_a.py", "--files", "tests/t_*.py"],
        ["--files", "../outside.py"],
        ["--files", str(root / "tests" / "t_a.py")],
        ["--files", "tests/t_a.py", "tests/t_a.py"],
        ["--files", "tests/t_a.py", "--pytest-arg=--collect-only"],
        ["--files", "tests/t_a.py", "--marker", "not comsol_server or comsol_server"],
        ["--files", "tests/t_a.py", "--limit-mib", "0"],
        ["--files", "tests/t_a.py", "--sampler", "magic_counter"],
        ["--files", "tests/t_a.py", "--sampler", "procfs_statm"],
        ["--files", "tests/t_a.py", "--interpreter-root", str(tmp_path)],
    ]
    for extra in cases:
        proc = subprocess.run(base() + extra, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, timeout=60)
        assert proc.returncode == 6, (extra, proc.stdout)
        assert json.loads(proc.stdout)["status"] == "refused", (extra, proc.stdout)
    assert not (out / "receipt.json").exists()


def test_stale_output_root_is_refused_and_not_rewritten(tmp_path):
    # the sample gate makes a very short batch honest (no usable parent sample is
    # never a pass), so this case pins the sampler with a stub: what is under test
    # here is that a stale --out is refused and the old receipt is not rewritten
    stub = make_ps_stub(tmp_path, "40000")
    root = write_repo(tmp_path, [("t_a.py", SMALL)])
    proc, receipt = run_guard(root, tmp_path / "out", tmp_path / "bt", ["t_a.py"],
                              ["--limit-mib", "600", "--sample-interval-s", "0.05",
                               "--sampler", "ps_binary", "--ps-path", str(stub)])
    assert proc.returncode == 0, proc.stdout
    assert receipt["sample_integrity"]["gate"] == "ok"
    before = (tmp_path / "out" / "receipt.json").read_text(encoding="utf-8")
    proc, second = run_guard(root, tmp_path / "out", tmp_path / "bt2", ["t_a.py"], ["--limit-mib", "600"])
    assert proc.returncode == 6, proc.stdout
    assert "refused" in proc.stdout
    after = (tmp_path / "out" / "receipt.json").read_text(encoding="utf-8")
    assert after == before


def test_static_source_has_no_name_group_or_child_rusage():
    for needle in ("killpg", "os.kill", "pgrep", "pkill", "psutil", "process_iter",
                   "subprocess.check_output", "start_new_session", "setsid",
                   "RUSAGE_CHILDREN", "getrusage"):
        assert needle not in STATIC_SOURCE, needle
    stop = STATIC_SOURCE.split("def stop_exact")[1].split("def run_batch")[0]
    assert "proc.terminate()" in stop and "proc.kill()" in stop

def make_ps_stub(tmp_path, kib):
    stub = tmp_path / "stub_ps.sh"
    stub.write_text("#!/bin/sh" + chr(10) + "echo " + kib + chr(10), encoding="utf-8")
    os.chmod(str(stub), 0o755)
    return stub


def test_missing_usable_sample_with_clean_exit_is_not_a_pass(tmp_path):
    stub = make_ps_stub(tmp_path, "1")
    root = write_repo(tmp_path, [("t_a.py", SMALL)])
    proc, receipt = run_guard(root, tmp_path / "out", tmp_path / "bt", ["t_a.py"],
                              ["--sampler", "ps_binary", "--ps-path", str(stub),
                               "--limit-mib", "600", "--sample-interval-s", "0.05"])
    assert proc.returncode == 10, proc.stdout
    batch = receipt["batches"][0]
    assert batch["status"] == "no_sample"
    assert batch["sample_gate"] == "fail"
    assert batch["returncode"] == 0 and batch["executed"] == 3
    assert batch["samples"] == 0
    assert batch["sample_quality"]["early_or_unusable_samples"] > 0
    assert receipt["sample_integrity"]["gate"] == "fail"
    assert receipt["sample_integrity"]["usable_parent_samples_total"] == 0
    assert receipt["protection_claim"] == "NONE_no_usable_parent_sample"
    assert receipt["status"] == "fail" and receipt["first_nonzero_batch"] == 0


def test_usable_sample_with_clean_exit_still_passes(tmp_path):
    stub = make_ps_stub(tmp_path, "40000")
    root = write_repo(tmp_path, [("t_a.py", SMALL)])
    proc, receipt = run_guard(root, tmp_path / "out", tmp_path / "bt", ["t_a.py"],
                              ["--sampler", "ps_binary", "--ps-path", str(stub),
                               "--limit-mib", "600", "--sample-interval-s", "0.05"])
    assert proc.returncode == 0, proc.stdout
    batch = receipt["batches"][0]
    assert batch["status"] == "pass" and batch["sample_gate"] == "ok"
    assert batch["samples"] > 0
    assert receipt["sample_integrity"]["gate"] == "ok"
    assert receipt["sample_integrity"]["usable_parent_samples_total"] > 0
    assert receipt["protection_claim"] == "parent_sampled_current_rss"
    assert receipt["status"] == "pass"
