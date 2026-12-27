"""Measure Track B localization on the PicoRV32 bugs with today's pipeline.

    uv run python benchmarks/picorv32/localize.py --runs DIR

``DIR`` holds the run directories ``run.py --out DIR`` wrote (``clean`` and one
per bug). For each bug:

1. a cycle-mode golden of the core's AXI outputs is taken from the **clean**
   run's trace (sampled after every rising edge, one epoch per reset release),
2. Track A compares the bug run's trace with it and reports the first failure,
3. Track B slices back from that failure over the patched RTL, and ranks first
   the lines that could repair the run (spec 12), which needs this golden,
4. only then the grader is read (its hash checked against the analyzed RTL)
   and the rank of the mutated line is recorded, as found.

This is a measurement, not the Phase 2 path: Phase 2 replaces the golden with
anchors from the cocotb hook (part 1) and simulator logs (part 2).

The core's trace scope depends on the Verilator version, and the script
accepts exactly two known layouts:

- **Older Verilator** (5.020, as in CI) writes an unnamed root scope
  (``$scope module  $end``), which Track A rejects by default. The script asks
  Track A to map it explicitly (``unnamed_root="TOP"``, #53), so the core is
  ``TOP.picorv32_axi``.
- **Newer Verilator** (5.054) writes no root wrapper. The ports sit under
  ``$rootio`` and the core is the top-level scope ``picorv32_axi``.

The script checks which layout each trace uses, refuses a trace that matches
neither or both, and requires every bug trace to use the clean trace's scope.
It reports the layout and Track A's recorded mapping. The trace file itself is
never edited.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from src.causal import RepairOptions, SliceOptions, analyze_failure  # noqa: E402
from src.contracts import (  # noqa: E402
    AnalysisStatus,
    ComparisonMode,
    GoldenHeader,
    GoldenRecord,
    GoldenSignal,
    GoldenTrace,
    SamplingPhase,
)
from src.repair_order import slice_order  # noqa: E402
from src.waveform import VcdWaveformProvider, parse_vcd  # noqa: E402
from src.waveform.expected import expected_run  # noqa: E402
from src.waveform.options import WaveformOptions, run_comparison  # noqa: E402

HERE = Path(__file__).resolve().parent
UNNAMED_ROOT = "TOP"  # what Track A calls cocotb/Verilator's unnamed root scope
# The two trace layouts this measurement knows (see the module docstring).
LAYOUTS = {"TOP.picorv32_axi": "unnamed root mapped to TOP", "picorv32_axi": "named top, no root wrapper"}
# The core's outputs: everything it drives onto the AXI bus, and trap.
OUTPUTS = ("mem_axi_awvalid", "mem_axi_awaddr", "mem_axi_wvalid", "mem_axi_wdata", "mem_axi_wstrb",
           "mem_axi_bready", "mem_axi_arvalid", "mem_axi_araddr", "mem_axi_rready", "trap")


def vcd_path(run_dir: Path) -> Path:
    """The run's FST trace converted to VCD, unchanged."""
    vcd = run_dir / "dump.vcd"
    subprocess.run(["fst2vcd", "-f", str(run_dir / "dump.fst"), "-o", str(vcd)], check=True, capture_output=True)
    return vcd


def load(vcd: Path) -> tuple[VcdWaveformProvider, str | None]:
    """A provider for the trace, and the unnamed-root mapping Track A applied (if any)."""
    parsed = parse_vcd(vcd.read_text(), unnamed_root=UNNAMED_ROOT)
    return VcdWaveformProvider(parsed), parsed.unnamed_root_mapping


def trace_scope(provider: VcdWaveformProvider) -> str:
    """The core's scope in this trace: exactly one known layout must match."""
    from src.contracts import SignalNotFoundError

    found = []
    for scope in LAYOUTS:
        try:
            provider.get_signal_decl(f"{scope}.clk")
        except SignalNotFoundError:
            continue
        found.append(scope)
    if len(found) != 1:
        raise SystemExit(f"trace matches {len(found)} known PicoRV32 layouts {found}; expected exactly one of {list(LAYOUTS)}")
    return found[0]


def golden_from(provider: VcdWaveformProvider, scope: str) -> GoldenTrace:
    """Settled values of OUTPUTS after every rising edge of each reset epoch,
    epochs and cycles counted the way Track A counts them (reset sampled
    before the edge, active low)."""
    clock, reset = f"{scope}.clk", f"{scope}.resetn"
    widths = {name: provider.get_signal_decl(f"{scope}.{name}").width for name in OUTPUTS}
    header = GoldenHeader(
        type="metadata", schema_version=1, mode=ComparisonMode.CYCLE, clock=clock, reset=reset,
        reset_active="0", sampling=SamplingPhase.SETTLED,
        signals=tuple(GoldenSignal(name=n, path=f"{scope}.{n}", width=w) for n, w in widths.items()),
    )
    records: list[GoldenRecord] = []
    epoch, cycle, seen_active, in_epoch = -1, 0, False, False
    coverage = provider.get_coverage()
    # The final timestep is never compared (spec 9), so the window ends there.
    for t in provider.get_clock_edges(clock, coverage.start_ps, coverage.end_ps):
        level = provider.get_value_at(reset, t, phase=SamplingPhase.BEFORE).bits
        if level == "0":
            seen_active, in_epoch = True, False
            continue
        if not seen_active:
            continue
        if in_epoch:
            cycle += 1
        else:
            in_epoch, epoch, cycle = True, epoch + 1, 0
        values = {n: provider.get_value_at(f"{scope}.{n}", t, phase=SamplingPhase.SETTLED).bits for n in OUTPUTS}
        records.append(GoldenRecord(type="expected", epoch=epoch, cycle_index=cycle, values=values))
    return GoldenTrace(header=header, records=tuple(records))


def measure(runs: Path, bug: str, *, golden: GoldenTrace, golden_path: Path, scope: str) -> dict[str, object]:
    run_dir = runs / bug
    rtl = run_dir / "src" / "rtl" / "picorv32.v"
    vcd = vcd_path(run_dir)
    row: dict[str, object] = {"bug": bug}
    provider, mapping = load(vcd)
    if trace_scope(provider) != scope:
        row["note"] = f"trace layout differs from the clean run's ({scope}); not compared"
        return row
    comparison = run_comparison(WaveformOptions(trace=vcd, golden=golden_path, unnamed_root=UNNAMED_ROOT))
    row["comparison_diagnostics"] = sorted({d.code for d in comparison.diagnostics})
    row["comparison"] = comparison.status.value
    failure = comparison.failure
    if comparison.status is not AnalysisStatus.FAIL or failure is None:
        row["note"] = "Track A found no failure; nothing to localize"
        return row
    o = failure.observation
    row["anchor"] = f"{failure.signal_path} epoch {o.epoch} cycle {o.cycle} {o.phase.value} @ {o.time_ps} ps"
    row["unnamed_root_mapping"] = mapping
    started = time.monotonic()
    report = analyze_failure(
        failure, provider, [rtl], root=rtl.parent.parent, top="picorv32_axi",
        options=SliceOptions(trace_scope=scope, reset_path=f"{scope}.resetn", reset_active="0", case_id=f"picorv32.{bug}"),
        # The testbench's memory answers the core's requests, so it is not open loop.
        expected=expected_run(provider, golden), repair=RepairOptions(open_loop=False),
    )
    row["causal_seconds"] = round(time.monotonic() - started, 2)
    row["suspects"] = len(report.suspects)
    row["truncated"] = report.truncated
    row["repair_candidates"] = len(report.repairs.candidates) if report.repairs else None
    row["repair_search_complete"] = report.repairs.complete if report.repairs else None
    row["diagnostics"] = sorted({d.code for d in report.diagnostics})
    # The grader is read only now, after analysis, and only for the analyzed revision.
    grader = json.loads((HERE / "graders" / f"{bug}.json").read_text())
    (span,) = grader["mutation"]["accepted_spans"]
    if hashlib.sha256(rtl.read_bytes()).hexdigest() != span["sha256"]:
        row["note"] = "analyzed RTL does not match the grader's revision; not ranked"
        return row
    ids = {s.id for s in report.sources}
    hits = sorted(
        (s.rank, s.location.line, s.location.end_line) for s in report.suspects
        if s.location is not None and s.location.source_id in ids
        and s.location.line <= span["start_line"] <= s.location.end_line
    )
    row["rank"] = hits[0][0] if hits else None
    slice_places = [s.location for s in slice_order(report)]
    row["slice_rank"] = next((i for i, at in enumerate(slice_places[:10], 1) if at is not None
                              and at.line <= span["start_line"] <= at.end_line), None)
    row["rank_span_lines"] = (hits[0][2] - hits[0][1] + 1) if hits else None
    row["top3"] = [
        f"#{s.rank} {s.location.line}-{s.location.end_line}" if s.location else f"#{s.rank} (no location)"
        for s in sorted(report.suspects, key=lambda s: s.rank)[:3]
    ]
    return row


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--runs", type=Path, required=True)
    args = ap.parse_args(argv)
    bugs = sorted(p.stem for p in (HERE / "patches").glob("*.patch"))
    clean, mapping = load(vcd_path(args.runs / "clean"))
    scope = trace_scope(clean)
    golden = golden_from(clean, scope)
    golden_path = args.runs / "golden_axi.jsonl"
    golden_path.write_text(golden.to_jsonl())
    # The repair search takes minutes per bug, in one process each.
    with ProcessPoolExecutor(max_workers=max(1, min(4, (os.cpu_count() or 2) // 2))) as pool:
        rows = list(pool.map(partial(measure, args.runs, golden=golden, golden_path=golden_path, scope=scope), bugs))
    summary = {
        "golden_records": len(golden.records),
        "trace_scope": scope,
        "trace_layout": LAYOUTS[scope],
        "clean_unnamed_root_mapping": mapping,
        "rows": rows,
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
