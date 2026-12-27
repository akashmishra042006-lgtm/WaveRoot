"""Phase 2 end to end on PicoRV32 (docs/plan_p2_part3.md, P3-05), as one command.

    uv run python benchmarks/picorv32/e2e.py --out DIR [--report FILE]

The clean core and every injected bug go through the Phase 2 path, as a
user runs it:

1. a cocotb run with WaveRoot capture (``run.py --waveroot``, which wraps
   ``Runner.test`` with the same ``watch_runner`` the pytest plugin and
   ``waveroot_watch`` use; cocotb 1.9.2 is fetched with ``uv run --with``);
2. ``waveroot explain --anchor`` on every capture, with ``--rtl``,
   ``--trace-scope`` and ``--top`` declared, never guessed;
3. Track B's ranked suspects, graded against each bug's grader (read only
   after analysis).

The same runs are also measured on the Phase 1 golden path (``localize.py``),
so the report shows both side by side, with counts over all bugs. Every run
and every capture keeps a row; errors and refusals are rows, not drops.
Ranks are measured and reported as found, never asserted here.

``tests/test_p2_e2e.py`` runs this in CI and asserts the pipeline's behaviour.
Use this script to re-measure by hand, e.g. after a Track B change.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
TOP = "picorv32_axi"
TIMEOUT_S = 900
GOLDEN = "golden (Phase 1, localize.py)"


def bugs() -> list[str]:
    return sorted(p.stem for p in (HERE / "patches").glob("*.patch"))


def run_variant(bug: str | None, out: Path) -> tuple[int, dict[str, object]]:
    """``run.py --waveroot`` for the clean core (``None``) or one bug: its exit
    code and JSON summary. A run that prints no summary is an ``error`` row."""
    cmd = ["uv", "run", "--with", "cocotb==1.9.2", "python", str(HERE / "run.py"),
           "--out", str(out), "--waveroot"]
    if bug:
        cmd += ["--bug", bug]
    # cocotb's runner refuses to start when it sees pytest's per-test variable.
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    try:
        proc = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=TIMEOUT_S,
                              env=env, check=False)
    except subprocess.TimeoutExpired:
        return -1, {"status": "error", "message": f"run.py did not finish within {TIMEOUT_S} s"}
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("{")]
    if not lines:
        tail = (proc.stdout[-1000:] + proc.stderr[-1000:]).strip()
        return proc.returncode, {"status": "error", "message": f"run.py printed no summary: {tail}"}
    return proc.returncode, json.loads(lines[-1])


def mutated_line(bug: str) -> tuple[int, int]:
    span = json.loads((HERE / "graders" / f"{bug}.json").read_text())["mutation"]["accepted_spans"][0]
    return int(span["start_line"]), int(span["end_line"])


def rank(suspects: list[dict[str, object]], lines: tuple[int, int]) -> int | None:
    """Rank of the first suspect whose line span overlaps the mutated span."""
    for suspect in suspects:
        where = suspect.get("location")
        if isinstance(where, dict) and where["line"] <= lines[1] and lines[0] <= where["end_line"]:
            return int(suspect["rank"])  # type: ignore[call-overload]
    return None


def explain(capture: str, rtl: Path, scope: str) -> tuple[int, dict[str, object] | None, str]:
    cmd = [sys.executable, "-m", "src.app.cli", "explain", "--anchor", capture, "--rtl", str(rtl),
           "--trace-scope", scope, "--top", TOP, "--json"]
    proc = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=TIMEOUT_S, check=False)
    data = json.loads(proc.stdout) if proc.stdout.strip() else None
    return proc.returncode, data, proc.stderr.strip()


def golden(runs: Path) -> dict[str, dict[str, object]]:
    cmd = [sys.executable, str(HERE / "localize.py"), "--runs", str(runs)]
    # The repair search takes minutes per bug.
    proc = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=TIMEOUT_S * max(1, len(bugs())), check=False)
    try:
        summary = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {bug: {"status": "error", "detail": (proc.stderr or proc.stdout)[-500:]} for bug in bugs()}
    return {row["bug"]: row for row in summary.get("rows", [])}


def capture_row(bug: str | None, capture: str, rtl: Path, scope: str, edge_ps: object) -> dict[str, object]:
    code, data, err = explain(capture, rtl, scope)
    row: dict[str, object] = {"capture": Path(capture).name, "explain_exit": code}
    if data is None:
        row.update(status="invalid_input" if code == 2 else "error", reason=err.splitlines()[-1] if err else "")
        return row
    evidence = data.get("evidence") or {}
    row.update(
        status=data["status"],
        evidence=evidence.get("kind"),  # type: ignore[union-attr]
        check_id=evidence.get("check_id"),  # type: ignore[union-attr]
        diagnostics=sorted({d["code"] for d in data["diagnostics"]}),  # type: ignore[union-attr, index]
    )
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
        row.update(rank=rank(suspects, mutated_line(bug)), suspects=len(suspects), truncated=causal["truncated"])
    return row


def counts(rows: list[dict[str, object]]) -> dict[str, dict[str, str]]:
    """Each path's outcome over all bugs (the clean core is not counted)."""
    bug_rows = [r for r in rows if r["bug"] != "clean"]
    total = len(bug_rows)

    def phase2_best(r: dict[str, object]) -> int | None:
        ranks = [c["rank"] for c in r["captures"] if isinstance(c.get("rank"), int)]  # type: ignore[union-attr]
        return min(ranks) if ranks else None  # type: ignore[type-var]

    def golden_rank(r: dict[str, object]) -> int | None:
        value = (r.get(GOLDEN) or {}).get("rank")  # type: ignore[union-attr]
        return value if isinstance(value, int) else None

    def of(pred: object) -> str:
        return f"{sum(1 for r in bug_rows if pred(r))}/{total}"  # type: ignore[operator]

    return {
        "phase2": {
            "run_errors": of(lambda r: "error" in r),
            "captured": of(lambda r: bool(r["captures"])),
            "resolved": of(lambda r: any(c.get("anchor") for c in r["captures"])),  # type: ignore[union-attr]
            "analyzed": of(lambda r: any("rank" in c for c in r["captures"])),  # type: ignore[union-attr]
            "top1": of(lambda r: phase2_best(r) == 1),
            "top3": of(lambda r: (phase2_best(r) or 99) <= 3),
        },
        "golden": {
            "top1": of(lambda r: golden_rank(r) == 1),
            "top3": of(lambda r: (golden_rank(r) or 99) <= 3),
        },
    }


def report(out: Path) -> dict[str, object]:
    """Run the clean core and every bug, explain every capture, and measure the golden path."""
    rows: list[dict[str, object]] = []
    for bug in [None, *bugs()]:
        code, summary = run_variant(bug, out)
        name = bug or "clean"
        waveroot = summary.get("waveroot") or {}
        row: dict[str, object] = {"bug": name, "run_status": summary.get("status"), "run_exit": code, "captures": []}
        rows.append(row)
        if not isinstance(waveroot, dict) or "anchors" not in waveroot:
            row["error"] = summary.get("message", "no WaveRoot capture summary")
            continue
        scope = str(waveroot.get("trace_scope") or TOP)
        rtl = out / name / "src" / "rtl" / "picorv32.v"
        tests = summary.get("tests") or {}
        edge = (tests.get("test_compare") or {}).get("failure_edge_ps")  # type: ignore[union-attr]
        row["captures"] = [capture_row(bug, c, rtl, scope, edge) for c in waveroot["anchors"]]
    gold = golden(out)
    for row in rows:
        if row["bug"] != "clean":
            g = gold.get(str(row["bug"]), {})
            keys = ("comparison", "status", "anchor", "rank", "slice_rank", "repair_candidates",
                    "repair_search_complete", "causal_seconds", "suspects", "truncated", "detail")
            row[GOLDEN] = {k: g.get(k) for k in keys if g.get(k) is not None}
    return {"path": "run.py --waveroot -> explain --anchor -> Track B", "counts": counts(rows), "runs": rows}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", type=Path, required=True, help="build and results directory")
    ap.add_argument("--report", type=Path, default=None, help="also write the JSON report here")
    args = ap.parse_args(argv)
    text = json.dumps(report(args.out.resolve()), indent=2)
    print(text)
    if args.report is not None:
        args.report.write_text(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
