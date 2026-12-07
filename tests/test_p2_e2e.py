"""Phase 2 end to end on PicoRV32 (docs/plan_p2_part3.md, P3-05).

The clean core and every injected bug go through the Phase 2 path, as a
user runs it:

1. a cocotb run with WaveRoot capture (``benchmarks/picorv32/run.py
   --waveroot``, which wraps ``Runner.test`` with the same ``watch_runner`` the
   pytest plugin and ``waveroot_watch`` use);
2. ``waveroot explain --anchor`` on every capture, with ``--rtl``,
   ``--trace-scope`` and ``--top`` declared, never guessed;
3. Track B's ranked suspects, graded against each bug's grader.

The same runs are also measured on the Phase 1 golden path
(``localize.py``), so the report shows both ranks side by side.

**What is asserted.** Every run and every capture yields a row; nothing is
dropped. The clean core captures nothing. Every bug captures at least one
failure. Each capture either resolves (exit 1, a failure at the testbench's
own recorded edge, a Track B report) or is refused with exit 2 or 3 and a
reason. **Ranks are reported, not asserted** (see
docs/plan_p2_part3.md): Track B's coverage, not this path, decides them
today (issue #67).

**Deviation from P3-05's "no testbench edits".** Monitor evidence needs the
PicoRV32 testbench's opt-in ``WAVEROOT_MONITOR`` hook (spec §17.5 item 10).
Without it, a cocotb failure carries no declared signal, and nothing can be
anchored without guessing.

The measurement is ``benchmarks/picorv32/e2e.py`` (also runnable by hand);
this test runs it and asserts. The report is written to
``$WAVEROOT_E2E_REPORT`` when set (CI can keep it as an artifact) and printed
with ``-s``.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from benchmarks.picorv32 import e2e
from tests.track_c.test_picorv32 import BUGS

GOLDEN = e2e.GOLDEN


@pytest.mark.integration
def test_phase2_end_to_end_on_picorv32(tmp_path: Path) -> None:
    if shutil.which("verilator") is None or shutil.which("uv") is None:
        pytest.fail("verilator and uv are required (hard gate, not a skip)")
    # The measurement lives in benchmarks/picorv32/e2e.py, so it can also be run by hand.
    report = e2e.report(tmp_path)
    rows: list[dict[str, object]] = report["runs"]  # type: ignore[assignment]

    text = json.dumps(report, indent=2)
    print(text)
    if os.environ.get("WAVEROOT_E2E_REPORT"):
        Path(os.environ["WAVEROOT_E2E_REPORT"]).write_text(text + "\n")

    by_bug = {str(r["bug"]): r for r in rows}
    assert set(by_bug) == {"clean", *BUGS}, "every run keeps a row"
    for name, row in by_bug.items():
        assert "error" not in row, (name, row)
    assert by_bug["clean"]["run_exit"] == 0 and by_bug["clean"]["captures"] == [], (
        by_bug["clean"]
    )
    for bug in BUGS:
        row = by_bug[bug]
        captures: list[dict[str, object]] = row["captures"]  # type: ignore[assignment]
        assert row["run_exit"] == 1 and captures, (bug, row)
        for capture in captures:
            if capture["explain_exit"] == 1:
                assert capture["status"] == "fail" and "rank" in capture, (bug, capture)
                # The anchor is the testbench's own recorded edge, not the later assertion time.
                assert capture["anchor_time_ps"] == str(capture["testbench_edge_ps"]), (
                    bug,
                    capture,
                )
            else:
                assert capture["explain_exit"] in (2, 3) and capture["status"] in (
                    "invalid_input",
                    "inconclusive",
                    "unsupported",
                ), (bug, capture)
        assert row[GOLDEN], (bug, "the golden path keeps its row")
    # Counts are over every bug, errored runs included.
    for path in report["counts"].values():  # type: ignore[union-attr]
        assert all(value.endswith(f"/{len(BUGS)}") for value in path.values()), report["counts"]
