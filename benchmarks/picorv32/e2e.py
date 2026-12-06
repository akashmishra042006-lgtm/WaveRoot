"""Phase 2 end to end on PicoRV32 (P3-05): every bug through the cocotb hook
and ``waveroot explain --anchor``, with no golden and no testbench edits.

    uv run --with cocotb==1.9.2 python benchmarks/picorv32/e2e.py --out DIR

For each bug:

1. ``run.py --bug BUG --waveroot`` builds and runs the unchanged testbench
   (the same for every variant) and captures its failures (cocotb hook),
2. every capture is explained with ``waveroot explain --anchor`` as a user would
   run it, with the patched RTL and the trace scope the run detected,
3. only then the grader is read (its hash checked against the analyzed RTL)
   and the rank of the mutated line in each causal report is recorded.

Nothing is dropped: a run that errors, a bug that is not detected, a capture
that cannot be resolved, and a report without the mutated line are all rows,
and every count is reported over all bugs. Ranks are measured and reported as
found; nothing here asserts them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
TOP = "picorv32_axi"
RUN_TIMEOUT_S = 900


def bugs() -> list[str]:
    return sorted(p.stem for p in (HERE / "patches").glob("*.patch"))


def run_bug(bug: str, out: Path) -> tuple[int, dict[str, object] | None, str]:
    """run.py --waveroot for one bug: exit code, its JSON summary, and an error tail."""
    cmd = ["uv", "run", "--with", "cocotb==1.9.2", "python", str(HERE / "run.py"),
           "--bug", bug, "--out", str(out), "--waveroot"]
    # cocotb's runner refuses to start when it sees pytest's per-test variable.
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    try:
        proc = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=RUN_TIMEOUT_S, env=env, check=False)
    except subprocess.TimeoutExpired:
        return -1, None, f"run.py did not finish within {RUN_TIMEOUT_S} s"
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("{")]
    if not lines:
        return proc.returncode, None, (proc.stdout[-1000:] + proc.stderr[-1000:]).strip()
    return proc.returncode, json.loads(lines[-1]), ""


def explain(capture: str, rtl: Path, trace_scope: str | None) -> tuple[int, dict[str, object] | None, str]:
    """``waveroot explain --anchor`` on one capture, as a subprocess."""
    cmd = [sys.executable, "-m", "src.app.cli", "explain", "--anchor", capture, "--json"]
    if trace_scope is not None:
        cmd += ["--rtl", str(rtl), "--trace-scope", trace_scope, "--top", TOP]
    proc = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=RUN_TIMEOUT_S, check=False)
    data = json.loads(proc.stdout) if proc.stdout.strip() else None
    return proc.returncode, data, proc.stderr.strip()[:400]


def mutated_line_rank(report: dict[str, object], bug: str, rtl: Path) -> dict[str, object]:
    """Read the grader (only now, after analysis) and find the mutated line among the suspects."""
    grader = json.loads((HERE / "graders" / f"{bug}.json").read_text())
    (span,) = grader["mutation"]["accepted_spans"]
    if hashlib.sha256(rtl.read_bytes()).hexdigest() != span["sha256"]:
        return {"rank": None, "note": "analyzed RTL does not match the grader's revision; not ranked"}
    ids = {s["id"] for s in report["sources"]}  # type: ignore[union-attr]
    line = span["start_line"]
    hits = sorted(
        (s["rank"], s["location"]["line"], s["location"]["end_line"])
        for s in report["suspects"]  # type: ignore[union-attr]
        if s.get("location") and s["location"]["source_id"] in ids
        and s["location"]["line"] <= line <= s["location"]["end_line"]
    )
    return {
        "mutated_line": line,
        "rank": hits[0][0] if hits else None,
        "rank_span_lines": hits[0][2] - hits[0][1] + 1 if hits else None,
    }


def measure(bug: str, out: Path) -> dict[str, object]:
    row: dict[str, object] = {"bug": bug}
    code, summary, error = run_bug(bug, out)
    row["run_exit_code"] = code
    if summary is None or summary.get("status") == "error":
        row["outcome"] = "run_error"
        row["note"] = error or str(summary.get("message") if summary else "")
        return row
    if summary["status"] != "fail":
        row["outcome"] = "not_detected"
        return row
    tests = summary["tests"]
    row["failing_tests"] = sorted(n for n, t in tests.items() if t["status"] == "fail")  # type: ignore[union-attr]
    waveroot = summary.get("waveroot") or {}
    captures: list[str] = list(waveroot.get("anchors", []))  # type: ignore[union-attr]
    with_context = set(waveroot.get("monitor_contexts", []))  # type: ignore[union-attr]
    trace_scope = waveroot.get("trace_scope")  # type: ignore[union-attr]
    rtl = out / bug / "src" / "rtl" / "picorv32.v"
    row["trace_scope"] = trace_scope
    row["captures"] = []
    if not captures:
        row["outcome"] = "no_capture"
        return row
    for capture in captures:
        entry: dict[str, object] = {"capture": Path(capture).name, "has_context": capture in with_context}
        exit_code, data, err = explain(capture, rtl, trace_scope if isinstance(trace_scope, str) else None)
        entry["explain_exit_code"] = exit_code
        if data is None:
            entry["explain"] = "invalid_input"
            entry["explain_error"] = err
        else:
            entry["explain"] = data["status"]
            entry["diagnostics"] = sorted({d["code"] for d in data["diagnostics"]})  # type: ignore[union-attr, index]
            failure = data.get("failure")
            if failure:
                o = failure["observation"]  # type: ignore[index]
                entry["anchor"] = f"{failure['signal_path']} @ {o['time_ps']} ps"  # type: ignore[index]
            causal = data.get("causal")
            entry["causal"] = causal is not None
            if causal is not None:
                entry["suspects"] = len(causal["suspects"])  # type: ignore[index, arg-type]
                entry["truncated"] = causal["truncated"]  # type: ignore[index]
                entry.update(mutated_line_rank(causal, bug, rtl))  # type: ignore[arg-type]
        row["captures"].append(entry)  # type: ignore[union-attr]
    entries: list[dict[str, object]] = row["captures"]  # type: ignore[assignment]
    ranks = [e["rank"] for e in entries if isinstance(e.get("rank"), int)]
    row["best_rank"] = min(ranks) if ranks else None  # type: ignore[type-var]
    if ranks:
        row["outcome"] = "ranked"
    elif any(e.get("causal") for e in entries):
        row["outcome"] = "analyzed_not_ranked"
    elif any(e.get("anchor") for e in entries):
        row["outcome"] = "resolved_not_analyzed"
    else:
        row["outcome"] = "not_resolved"
    return row


def tally(rows: list[dict[str, object]]) -> dict[str, str]:
    total = len(rows)

    def count(pred: object) -> str:
        return f"{sum(1 for r in rows if pred(r))}/{total}"  # type: ignore[operator]

    def best(r: dict[str, object]) -> int | None:
        value = r.get("best_rank")
        return value if isinstance(value, int) else None

    return {
        "detected": count(lambda r: r["outcome"] not in ("run_error", "not_detected")),
        "captured": count(lambda r: r["outcome"] not in ("run_error", "not_detected", "no_capture")),
        "resolved": count(lambda r: r["outcome"] in ("ranked", "analyzed_not_ranked", "resolved_not_analyzed")),
        "analyzed": count(lambda r: r["outcome"] in ("ranked", "analyzed_not_ranked")),
        "top1": count(lambda r: (best(r) or 0) == 1),
        "top2": count(lambda r: 1 <= (best(r) or 0) <= 2),
        "top3": count(lambda r: 1 <= (best(r) or 0) <= 3),
        "run_errors": count(lambda r: r["outcome"] == "run_error"),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", type=Path, required=True, help="build and results directory")
    args = ap.parse_args(argv)
    rows = [measure(bug, args.out.resolve()) for bug in bugs()]
    print(json.dumps({"bugs": len(rows), "counts": tally(rows), "rows": rows}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
