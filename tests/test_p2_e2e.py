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

The report is written to ``$WAVEROOT_E2E_REPORT`` when set (CI can keep it as
an artifact) and printed with ``-s``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.track_c.test_picorv32 import BENCH, BUGS, REPO, _run

GOLDEN = "golden (Phase 1, localize.py)"


def _mutated_line(bug: str) -> tuple[int, int]:
    span = json.loads((BENCH / "graders" / f"{bug}.json").read_text())["mutation"][
        "accepted_spans"
    ][0]
    return int(span["start_line"]), int(span["end_line"])


def _rank(suspects: list[dict[str, object]], lines: tuple[int, int]) -> int | None:
    """Rank of the first suspect whose line span overlaps the mutated span."""
    for suspect in suspects:
        where = suspect.get("location")
        if (
            isinstance(where, dict)
            and where["line"] <= lines[1]
            and lines[0] <= where["end_line"]
        ):
            return int(suspect["rank"])  # type: ignore[call-overload]
    return None


def _explain(
    capture: str, rtl: Path, scope: str
) -> tuple[int, dict[str, object] | None, str]:
    cmd = [
        sys.executable,
        "-m",
        "src.app.cli",
        "explain",
        "--anchor",
        capture,
        "--rtl",
        str(rtl),
        "--trace-scope",
        scope,
        "--top",
        "picorv32_axi",
        "--json",
    ]
    proc = subprocess.run(
        cmd, cwd=REPO, capture_output=True, text=True, timeout=900, check=False
    )
    data = json.loads(proc.stdout) if proc.stdout.strip() else None
    return proc.returncode, data, proc.stderr.strip()


def _golden(runs: Path) -> dict[str, dict[str, object]]:
    cmd = [sys.executable, str(BENCH / "localize.py"), "--runs", str(runs)]
    proc = subprocess.run(
        cmd, cwd=REPO, capture_output=True, text=True, timeout=900, check=False
    )
    try:
        summary = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {
            bug: {"status": "error", "detail": (proc.stderr or proc.stdout)[-500:]}
            for bug in BUGS
        }
    return {row["bug"]: row for row in summary.get("rows", [])}


def _capture_row(
    bug: str | None, capture: str, rtl: Path, scope: str, edge_ps: object
) -> dict[str, object]:
    code, data, err = _explain(capture, rtl, scope)
    row: dict[str, object] = {"capture": Path(capture).name, "explain_exit": code}
    if data is None:
        row.update(
            status="invalid_input" if code == 2 else "error",
            reason=err.splitlines()[-1] if err else "",
        )
        return row
    evidence = data.get("evidence") or {}
    row.update(
        status=data["status"],
        evidence=evidence.get("kind"),
        check_id=evidence.get("check_id"),
        diagnostics=sorted({d["code"] for d in data["diagnostics"]}),
    )  # type: ignore[union-attr,index]
    failure = data.get("failure")
    if isinstance(failure, dict):
        obs = failure["observation"]
        row.update(
            anchor=f"{failure['signal_path']} epoch {obs['epoch']} cycle {obs['cycle']} "
            f"{obs['phase']} @ {obs['time_ps']} ps",
            anchor_time_ps=obs["time_ps"],
            testbench_edge_ps=edge_ps,
        )
    causal = data.get("causal")
    if isinstance(causal, dict) and bug is not None:
        suspects = causal["suspects"]
        row.update(
            rank=_rank(suspects, _mutated_line(bug)),
            suspects=len(suspects),
            truncated=causal["truncated"],
        )
    return row


@pytest.mark.integration
def test_phase2_end_to_end_on_picorv32(tmp_path: Path) -> None:
    report: dict[str, object] = {
        "path": "run.py --waveroot -> explain --anchor -> Track B",
        "runs": [],
    }
    rows: list[dict[str, object]] = report["runs"]  # type: ignore[assignment]
    for bug in [None, *BUGS]:
        code, summary = _run(bug, tmp_path, waveroot=True)
        name = bug or "clean"
        waveroot = summary.get("waveroot") or {}
        row: dict[str, object] = {
            "bug": name,
            "run_status": summary.get("status"),
            "run_exit": code,
            "captures": [],
        }
        rows.append(row)
        if not isinstance(waveroot, dict) or "anchors" not in waveroot:
            row["error"] = summary.get("message", "no WaveRoot capture summary")
            continue
        scope = str(waveroot.get("trace_scope") or "picorv32_axi")
        rtl = tmp_path / name / "src" / "rtl" / "picorv32.v"
        tests = summary.get("tests") or {}
        edge = (tests.get("test_compare") or {}).get("failure_edge_ps")  # type: ignore[union-attr]
        row["captures"] = [
            _capture_row(bug, c, rtl, scope, edge) for c in waveroot["anchors"]
        ]
    golden = _golden(tmp_path)
    for row in rows:
        if row["bug"] != "clean":
            g = golden.get(str(row["bug"]), {})
            row[GOLDEN] = {
                k: g.get(k)
                for k in (
                    "comparison",
                    "status",
                    "anchor",
                    "rank",
                    "suspects",
                    "truncated",
                    "detail",
                )
                if g.get(k) is not None
            }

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
