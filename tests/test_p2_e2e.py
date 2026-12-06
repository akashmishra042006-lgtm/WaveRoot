"""Phase 2 end to end (P3-05): the three PicoRV32 bugs through the cocotb hook
(``run.py --waveroot``, unchanged testbench, no golden) and ``waveroot explain
--anchor`` as subprocesses, via ``benchmarks/picorv32/e2e.py``.

What is asserted is the pipeline's behaviour, never localization quality: every
bug is a row (errored runs included), the counts are over all bugs, a capture
with a context is resolved to the store the testbench checked and analyzed by
Track B, and a capture without one is refused as invalid input rather than
guessed. Ranks are reported as found in docs/plan_p2_part3.md.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
E2E = REPO / "benchmarks" / "picorv32" / "e2e.py"
BUGS = sorted(p.stem for p in (REPO / "benchmarks" / "picorv32" / "patches").glob("*.patch"))
OUTCOMES = {"run_error", "not_detected", "no_capture", "not_resolved", "resolved_not_analyzed",
            "analyzed_not_ranked", "ranked"}


@pytest.mark.integration
def test_every_bug_through_the_hook_and_explain_anchor(tmp_path: Path) -> None:
    if shutil.which("verilator") is None or shutil.which("uv") is None:
        pytest.fail("verilator and uv are required (hard gate, not a skip)")
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    proc = subprocess.run([sys.executable, str(E2E), "--out", str(tmp_path)], cwd=REPO,
                          capture_output=True, text=True, timeout=3000, env=env, check=False)
    assert proc.returncode == 0, proc.stderr[-2000:]
    summary = json.loads(proc.stdout)
    rows = {r["bug"]: r for r in summary["rows"]}
    assert sorted(rows) == BUGS and summary["bugs"] == len(BUGS)
    assert all(v.endswith(f"/{len(BUGS)}") for v in summary["counts"].values()), summary["counts"]
    for row in rows.values():
        assert row["outcome"] in OUTCOMES, row
        # The unchanged testbench detects every bug (as in test_picorv32.py) and the hook captures it.
        assert row["outcome"] not in ("run_error", "not_detected", "no_capture"), row
        assert row["run_exit_code"] == 1, row
        for capture in row["captures"]:
            if capture["has_context"]:
                # A wrong full-word store: resolved at the checked bus signal, then analyzed.
                assert capture["explain_exit_code"] == 1 and capture["explain"] == "fail", capture
                assert capture["anchor"].startswith(f"{row['trace_scope']}.mem_axi_wdata @ "), capture
                assert capture["causal"] is True and capture["suspects"] >= 1, capture
                assert "rank" in capture  # measured; its value is reported, never asserted
            else:
                # No context (e.g. a protocol check, spec 17.3): refused, never guessed.
                assert capture["explain_exit_code"] == 2 and capture["explain"] == "invalid_input", capture
                assert "no valid context" in capture["explain_error"], capture
    assert summary["counts"]["detected"] == f"{len(BUGS)}/{len(BUGS)}"
