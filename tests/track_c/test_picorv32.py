"""PicoRV32 benchmark (benchmarks/picorv32/): pinned core, bug patches, graders,
and the assembler/reference model the testbench uses for expected results.

Unit tests need no simulator. The integration tests build the core with
Verilator through cocotb 1.9.2 (fetched by ``uv run --with``) and check that
the clean core passes and every injected bug is detected by the unchanged
testbench. Detection is what they check; localization is reported elsewhere
(docs/plan_p2_part3.md, P3-05), never asserted here.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BENCH = REPO / "benchmarks" / "picorv32"
RTL = BENCH / "rtl" / "picorv32.v"
UPSTREAM_SHA256 = "0836050971b3c6cdd28ac3b1e5719a67fb645161912bef1e472e63995ceb0622"
BUGS = sorted(p.stem for p in (BENCH / "patches").glob("*.patch"))

sys.path.insert(0, str(BENCH / "tb"))
import rv32  # noqa: E402


def _patched(bug: str, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The benchmark's own ``prepare``, with ``core.autocrlf=true`` forced as
    Git for Windows sets it system-wide: the patched core must keep LF endings
    on every host, or its hash (and every report's source hash) changes."""
    from benchmarks.picorv32 import run

    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.autocrlf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    return run.prepare(bug, tmp / "work")


def test_vendored_core_is_the_pinned_upstream_file() -> None:
    assert hashlib.sha256(RTL.read_bytes()).hexdigest() == UPSTREAM_SHA256
    assert UPSTREAM_SHA256 in (BENCH / "UPSTREAM.md").read_text()
    assert "Permission to use, copy, modify, and/or distribute this software" in RTL.read_text()[:1200]


def test_three_bugs_each_with_a_grader() -> None:
    assert BUGS == sorted(p.stem for p in (BENCH / "graders").glob("*.json"))
    assert len(BUGS) == 3


@pytest.mark.parametrize("bug", BUGS)
def test_patch_changes_exactly_the_graded_line(bug: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    patched = _patched(bug, tmp_path, monkeypatch)
    assert b"\r" not in patched.read_bytes()
    grader = json.loads((BENCH / "graders" / f"{bug}.json").read_text())
    (span,) = grader["mutation"]["accepted_spans"]
    assert hashlib.sha256(patched.read_bytes()).hexdigest() == span["sha256"]
    before, after = RTL.read_text().split("\n"), patched.read_text().split("\n")
    assert len(before) == len(after)
    changed = [n for n, (a, b) in enumerate(zip(before, after), start=1) if a != b]
    assert changed == [span["start_line"]] == [span["end_line"]]
    support = grader["track_b_support_before_analysis"]
    assert support["driver_span"][0] <= span["start_line"] <= support["driver_span"][1]


def test_encoder_matches_known_encodings() -> None:
    assert rv32.i_type(1, 0, 0, 1, 0x13) == 0x00100093      # addi x1, x0, 1
    assert rv32.r_type(0, 2, 1, 2, 3) == 0x0020A1B3         # slt x3, x1, x2
    assert rv32.b_type(8, 2, 1, 7) == 0x0020F463            # bgeu x1, x2, +8
    assert rv32.s_type(4, 3, 10, 2) == 0x00352223           # sw x3, 4(x10)
    assert rv32.u_type(0x80000, 1, 0x37) == 0x800000B7      # lui x1, 0x80000
    assert rv32.j_type(-4, 0) == 0xFFDFF06F                 # jal x0, -4
    with pytest.raises(ValueError):
        rv32.i_type(2048, 0, 0, 1, 0x13)                    # does not fit in 12 bits


@pytest.mark.skipif(shutil.which("llvm-mc") is None, reason="llvm-mc not installed")
@pytest.mark.parametrize("name", sorted(rv32.PROGRAMS))
def test_programs_disassemble_cleanly_with_llvm(name: str) -> None:
    """An independent decoder accepts every word (no invalid encodings)."""
    code = rv32.PROGRAMS[name]().assemble()
    text = " ".join(f"0x{b:02x}" for word in code for b in word.to_bytes(4, "little"))
    out = subprocess.run(["llvm-mc", "--disassemble", "-triple=riscv32", "-mattr=-c"],
                         input=text, capture_output=True, text=True, check=True)
    lines = [ln for ln in out.stdout.splitlines() if ln.strip() and not ln.strip().startswith(".text")]
    assert len(lines) == len(code) and "invalid" not in (out.stdout + out.stderr).lower()


def test_reference_model_semantics_at_the_sign_boundary() -> None:
    p = rv32.Program()
    p.li(1, 0x8000_0000)
    p.li(2, 1)
    p.li(10, rv32.RESULTS)
    p.slt(3, 1, 2)
    p.sw(3, 10, 0)        # signed: 0x80000000 < 1 -> 1
    p.sltu(3, 1, 2)
    p.sw(3, 10, 4)        # unsigned: 0x80000000 < 1 -> 0
    p.addi(3, 0, 1)
    p.branch("bgeu", 1, 2, "t")
    p.addi(3, 0, 0)
    p.label("t")
    p.sw(3, 10, 8)        # unsigned >=: taken -> 1
    p.ebreak()
    mem = rv32.run_reference(p.assemble())
    assert [mem[rv32.RESULTS + 4 * i] for i in range(3)] == [1, 0, 1]


def test_programs_stay_below_the_result_area() -> None:
    for name, build in rv32.PROGRAMS.items():
        assert 4 * len(build().assemble()) <= rv32.RESULTS, name


def test_rerun_removes_old_evidence_but_preserves_other_files(tmp_path: Path) -> None:
    from benchmarks.picorv32.run import clear_run_evidence, results

    details = tmp_path / "failures"
    details.mkdir()
    (details / "compare.json").write_text(json.dumps({
        "message": "old failure", "sim_time_ps": 123, "failure_edge_ps": 100,
    }))
    for name in ("results.xml", "dump.fst", "dump.vcd", "named.vcd"):
        (tmp_path / name).write_text("stale")
    (tmp_path / "notes.txt").write_text("keep")
    clear_run_evidence(tmp_path)
    assert not details.exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["notes.txt"]
    clear_run_evidence(tmp_path)  # also works when no earlier run exists
    xml = tmp_path / "results.xml"
    xml.write_text('<testsuite><testcase name="test_compare"/></testsuite>')
    assert results(xml, details) == {"test_compare": {"status": "pass", "message": None}}


def test_results_keep_assertion_and_handshake_times_distinct(tmp_path: Path) -> None:
    from benchmarks.picorv32.run import results

    xml = tmp_path / "results.xml"
    xml.write_text('<testsuite><testcase name="test_compare"><failure/></testcase></testsuite>')
    (tmp_path / "compare.json").write_text(json.dumps({
        "message": "wrong store", "sim_time_ps": 6820000, "failure_edge_ps": 6810000,
    }))
    entry = results(xml, tmp_path)["test_compare"]
    assert entry["sim_time_ps"] == 6820000
    assert entry["failure_edge_ps"] == 6810000


def test_skipped_test_is_not_a_pass(tmp_path: Path) -> None:
    from benchmarks.picorv32.run import results

    xml = tmp_path / "results.xml"
    xml.write_text('<testsuite><testcase name="test_compare"><skipped/></testcase></testsuite>')
    assert results(xml, tmp_path)["test_compare"]["status"] == "skipped"


def _run(bug: str | None, out: Path, *, waveroot: bool = False) -> tuple[int, dict[str, object]]:
    if shutil.which("verilator") is None or shutil.which("uv") is None:
        pytest.fail("verilator and uv are required (hard gate, not a skip)")
    # --waveroot imports WaveRoot inside the simulator, so it runs in the project environment.
    project = [] if waveroot else ["--no-project"]
    cmd = ["uv", "run", *project, "--with", "cocotb==1.9.2", "python", str(BENCH / "run.py"), "--out", str(out)]
    if bug:
        cmd += ["--bug", bug]
    if waveroot:
        cmd.append("--waveroot")
    # cocotb's runner refuses to start when it sees pytest's per-test variable.
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    proc = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=900, env=env)
    summary = [ln for ln in proc.stdout.splitlines() if ln.startswith("{")]
    assert summary, proc.stdout[-2000:] + proc.stderr[-2000:]
    return proc.returncode, json.loads(summary[-1])


@pytest.mark.integration
def test_clean_core_passes(tmp_path: Path) -> None:
    code, summary = _run(None, tmp_path)
    assert code == 0 and summary["status"] == "pass", summary
    assert summary["waves"], "no FST trace was written"


EXPECTED = {
    "bug_01_branch_bgeu_signed": ({"test_compare"}, "wrong store at"),
    "bug_02_axi_wvalid_held": ({"test_compare", "test_memory"}, "second W beat"),
    "bug_03_alu_slt_unsigned": ({"test_compare"}, "wrong store at"),
}


@pytest.mark.integration
@pytest.mark.parametrize("bug", BUGS)
def test_each_bug_is_detected_by_the_unchanged_testbench(bug: str, tmp_path: Path) -> None:
    code, summary = _run(bug, tmp_path)
    assert code == 1 and summary["status"] == "fail", summary
    tests = summary["tests"]
    assert isinstance(tests, dict)
    failing = {name for name, t in tests.items() if t["status"] == "fail"}
    want, text = EXPECTED[bug]
    assert failing == want, tests
    assert all(text in str(tests[name]["message"]) for name in failing), tests
    for name in failing:
        entry = tests[name]
        assert isinstance(entry["failure_edge_ps"], int)
        assert entry["failure_edge_ps"] < entry["sim_time_ps"]
        assert f"at {entry['failure_edge_ps']} ps:" in entry["message"]


@pytest.mark.integration
def test_localization_measurement_runs_end_to_end(tmp_path: Path) -> None:
    """benchmarks/picorv32/localize.py on fresh runs: Track A must find each
    bug against the clean run's golden. Ranks are measured and reported, never
    asserted here (docs/plan_p2_part3.md records them as found)."""
    for bug in (None, *BUGS):
        code, _ = _run(bug, tmp_path)
        assert code == (0 if bug is None else 1)
    proc = subprocess.run([sys.executable, str(BENCH / "localize.py"), "--runs", str(tmp_path)],
                          cwd=REPO, capture_output=True, text=True, timeout=900)
    assert proc.returncode == 0, proc.stderr[-2000:]
    summary = json.loads(proc.stdout)
    rows = {r["bug"]: r for r in summary["rows"]}
    assert sorted(rows) == BUGS
    # The layout depends on the Verilator version; the script reports which it found.
    mapped = summary["trace_scope"] == "TOP.picorv32_axi"
    assert summary["trace_scope"] in ("TOP.picorv32_axi", "picorv32_axi"), summary
    for bug, row in rows.items():
        assert row["comparison"] == "fail", (bug, row)
        if mapped:
            # Older Verilator: Track A maps the unnamed root itself (#53); the trace is not edited.
            assert "UNNAMED_ROOT_MAPPED" in row["comparison_diagnostics"] and row["unnamed_root_mapping"] == "TOP", row
        else:
            # Newer Verilator writes no unnamed root, so nothing is mapped.
            assert "UNNAMED_ROOT_MAPPED" not in row["comparison_diagnostics"] and row["unnamed_root_mapping"] is None, row
        assert "rank" in row and row["suspects"] >= 1, (bug, row)


def _explain(capture: str, rtl: Path, waveroot: dict[str, object]) -> tuple[int, dict[str, object]]:
    cmd = [sys.executable, "-m", "src.app.cli", "explain", "--anchor", capture, "--rtl", str(rtl),
           "--trace-scope", str(waveroot["trace_scope"]), "--top", "picorv32_axi", "--json"]
    # No --unnamed-root: the context records the layout's mapping (spec Â§17.5 item 9).
    proc = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=900)
    assert proc.stdout, proc.stderr[-2000:]
    return proc.returncode, json.loads(proc.stdout)


@pytest.mark.integration
@pytest.mark.parametrize("bug", ["bug_01_branch_bgeu_signed", "bug_03_alu_slt_unsigned"])
def test_waveroot_monitor_evidence_is_explained(bug: str, tmp_path: Path) -> None:
    """Spec Â§17.5 item 10: a wrong full-word store becomes monitor evidence that
    `waveroot explain --anchor` resolves against the run's own trace. Localization
    rank is not asserted (Track B; see docs/plan_p2_part3.md)."""
    code, summary = _run(bug, tmp_path, waveroot=True)
    assert code == 1 and summary["status"] == "fail", summary
    # The failure record is unchanged by the opt-in evidence.
    assert summary["tests"]["test_compare"]["message"].startswith("wrong store at the clock edge at"), summary
    waveroot = summary["waveroot"]
    assert len(waveroot["anchors"]) == 1 and waveroot["monitor_contexts"] == waveroot["anchors"], waveroot
    sys.path.insert(0, str(REPO))
    from src.contracts import MonitorFailureEvidence
    from src.hooks.cocotb_plugin.capture import read_evidence

    evidence = read_evidence(Path(waveroot["anchors"][0]))
    assert isinstance(evidence, MonitorFailureEvidence)
    check = evidence.check
    assert check.check_id.startswith("compare.store[") and check.check_id.endswith("].wdata")
    assert check.sample_time_ps < check.edge_time_ps == summary["tests"]["test_compare"]["failure_edge_ps"]
    assert evidence.failure.sim_time_ps > check.edge_time_ps
    code, explained = _explain(waveroot["anchors"][0], tmp_path / bug / "src" / "rtl" / "picorv32.v", waveroot)
    assert code == 1 and explained["status"] == "fail", explained["diagnostics"]
    failure = explained["failure"]
    assert failure["signal_path"] == f"{waveroot['trace_scope']}.mem_axi_wdata"
    assert failure["observation"]["time_ps"] == str(check.edge_time_ps)
    assert failure["expected"] == json.loads(check.expected.model_dump_json())
    assert explained["evidence"]["kind"] == "monitor_equality"
    assert explained["causal"] is not None
    if waveroot.get("unnamed_root"):  # CI's Verilator 5.020 layout
        assert any("recorded in the capture's context" in n for n in explained["notes"]), explained["notes"]


@pytest.mark.integration
@pytest.mark.parametrize("bug", [None, "bug_02_axi_wvalid_held"])
def test_waveroot_monitor_evidence_only_for_data_checks(bug: str | None, tmp_path: Path) -> None:
    """The clean core captures nothing; bug 2's duplicate-W protocol error stays
    a plain capture (spec Â§17.3 excludes protocol-history checks)."""
    code, summary = _run(bug, tmp_path, waveroot=True)
    waveroot = summary["waveroot"]
    assert waveroot["monitor_contexts"] == [], waveroot
    if bug is None:
        assert code == 0 and waveroot["anchors"] == [], summary
    else:
        assert code == 1 and waveroot["anchors"], summary
