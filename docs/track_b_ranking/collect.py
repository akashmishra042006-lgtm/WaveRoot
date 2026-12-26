"""Simulate each development schedule once and save what replay.py needs.

Writes ``WORK/caps/<set>__<schedule>/`` (the trace and the failure) for every
schedule the mutant fails. New schedules come from their own namespace;
``regression_suite/v1`` is never generated or run. See README.md.
"""
import argparse
import json
import shutil
from multiprocessing import get_context
from pathlib import Path

from benchmarks.common.cases import CASES
from benchmarks.regression_suite import generate

REPO = Path(__file__).resolve().parents[2]
NAMESPACE = "track_b_ranking/dev1"
FIFO = "case_01_fifo_wrap"


def job(args: tuple[Path, str, Path, str]) -> tuple[str, str, bool, str]:
    work, label, manifest, schedule = args
    from src.app.adapters import AdapterError, WaveformComparison
    from src.app.runner import Limits, Runner
    from src.app.service import AnalysisService

    out = work / "caps" / f"{label}__{schedule}"

    class Capture:
        name = "capture"
        kind = "analysis"

        def analyze(self, failure, run, sources, context):  # type: ignore[no-untyped-def]
            out.mkdir(parents=True)
            shutil.copy(run.trace, out / "t.vcd")
            prefix = run.trace_scope_prefix
            (out / "in.json").write_text(json.dumps({
                "label": label, "schedule": schedule, "failure": json.loads(failure.model_dump_json()),
                "sources": [str(s) for s in sources], "root": str(context.root),
                "trace_scope": f"{prefix}{context.top}.{context.dut_instance}",
                "reset_path": f"{prefix}{context.reset_path}", "reset_active": context.reset_active,
                "case_id": context.case_id,
            }))
            raise AdapterError("captured; replay.py runs Track B")

    service = AnalysisService(Runner(work / "sim" / f"{label}__{schedule}", Limits(wall_clock_s=180)),
                              WaveformComparison(), Capture(), causal_timeout_s=None)
    outcome = service.analyze(manifest, variant="mutant", schedule=schedule)
    return label, schedule, (out / "in.json").exists(), outcome.status.value


def edit(text: str, *pairs: tuple[str, str]) -> str:
    for old, new in pairs:
        if text.count(old) != 1:
            raise SystemExit(f"the FIFO mutant no longer contains exactly one {old!r}")
        text = text.replace(old, new)
    return text


def fifo_mutants() -> dict[str, str]:
    """RTL of the extra FIFO sets. Line numbers match the shipped mutant's."""
    shipped = (REPO / "benchmarks" / FIFO / "rtl/mutant/fifo.sv").read_text()
    restyled = edit(
        shipped,
        ("  logic       pop;\n", "  logic       pop; logic [1:0] winc, rinc; "
         "assign winc = wptr[1:0] + 2'd1; assign rinc = rptr[1:0] + 2'd1;\n"),
        ("wptr <= wptr + 3'd1;", "wptr <= {wptr[2], winc};"),
        ("rptr <= rptr + 3'd1;", "rptr <= {rptr[2], rinc};"),
    )
    opposite = edit(
        restyled,
        ("wptr <= {wptr[2], 2'b00};", "wptr <= {~wptr[2], 2'b00};"),
        ("rptr <= {rptr[2], rinc};", "rptr <= {rptr[2] ^ (rptr[1:0] == 2'b01), rinc};"),
    )
    bug_b = (REPO / "tests/fixtures/cluster/two_bug/rtl/mutant/fifo.sv").read_text()
    return {"fifoB": bug_b, "styleOmit": restyled, "styleExtra": opposite}


def jobs(work: Path) -> list[tuple[Path, str, Path, str]]:
    generate.NAMESPACE = NAMESPACE  # never the graded suite's
    found: list[tuple[Path, str, Path, str]] = []
    for case in CASES:
        manifest = case.directory / "manifest.json"
        committed = list(json.loads(manifest.read_text())["schedules"])
        found += [(work, f"{case.case_id}.dev", manifest, name) for name in committed]
        drawn = [generate.generate_schedule(case, i) for i in range(1, (20 if case.case_id == FIFO else 6) + 1)]
        new = generate.write_case(case, drawn, work / "new")
        found += [(work, f"{case.case_id}.new", new, s.name) for s in drawn]
        if case.case_id != FIFO:
            continue
        for name, rtl in fifo_mutants().items():
            if name == "fifoB":
                copy = work / "fifoB.dev"
                shutil.copytree(case.directory, copy)
                (copy / "rtl/mutant/fifo.sv").write_text(rtl)
                found += [(work, "fifoB.dev", copy / "manifest.json", s) for s in committed]
            label = "fifoB.new" if name == "fifoB" else name
            made = generate.write_case(case, drawn[:12], work / label)
            (made.parent / "rtl/mutant/fifo.sv").write_text(rtl)
            found += [(work, label, made, s.name) for s in drawn[:12]]
    return found


def expected(saved: bool, status: str) -> bool:
    """A run either fails and is saved, or passes; anything else broke."""
    return status == ("fail" if saved else "pass")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("work", type=Path, help="a new directory outside the repository")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    work = args.work.resolve()
    work.mkdir(parents=True)  # refuses to reuse one
    todo = jobs(work)
    print(f"{len(todo)} simulations", flush=True)
    broken = 0
    with get_context("spawn").Pool(args.workers) as pool:
        for label, schedule, saved, status in pool.imap_unordered(job, todo):
            if not expected(saved, status):
                broken += 1
                print(f"broken run: {label} {schedule} ({status})", flush=True)
            elif not saved:
                print(f"no failure to rank: {label} {schedule} ({status})", flush=True)
    caps = work / "caps"
    print(f"saved {len(list(caps.iterdir())) if caps.exists() else 0} failing runs")
    if broken:
        raise SystemExit(f"{broken} of {len(todo)} runs broke, so {work} is incomplete: do not replay it")


if __name__ == "__main__":
    main()
