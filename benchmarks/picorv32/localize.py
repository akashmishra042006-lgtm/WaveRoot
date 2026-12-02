"""Measure Track B localization on the PicoRV32 bugs with today's pipeline.

    uv run python benchmarks/picorv32/localize.py --runs DIR

``DIR`` holds the run directories ``run.py --out DIR`` wrote (``clean`` and one
per bug). For each bug:

1. a cycle-mode golden of the core's AXI outputs is taken from the **clean**
   run's trace (sampled after every rising edge, one epoch per reset release),
2. Track A compares the bug run's trace with it and reports the first failure,
3. Track B slices back from that failure over the patched RTL,
4. only then the grader is read (its hash checked against the analyzed RTL)
   and the rank of the mutated line is recorded, as found.

This is a measurement, not the Phase 2 path: Phase 2 replaces the golden with
anchors from the cocotb hook (part 1) and simulator logs (part 2).

One normalization is applied, and reported: cocotb's Verilator main writes an
unnamed root scope (``$scope module  $end``), which the VCD grammar does not
allow and Track A rejects. The script renames that scope to ``TOP`` (no value
or time changes) before parsing. Track A support for it is Dev 1's to decide.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from src.causal import SliceOptions, analyze_failure  # noqa: E402
from src.contracts import (  # noqa: E402
    AnalysisStatus,
    ComparisonMode,
    GoldenHeader,
    GoldenRecord,
    GoldenSignal,
    GoldenTrace,
    SamplingPhase,
)
from src.waveform import VcdWaveformProvider, parse_vcd  # noqa: E402
from src.waveform.options import WaveformOptions, run_comparison  # noqa: E402

HERE = Path(__file__).resolve().parent
SCOPE = "TOP.picorv32_axi"
CLOCK, RESET = f"{SCOPE}.clk", f"{SCOPE}.resetn"
# The core's outputs: everything it drives onto the AXI bus, and trap.
OUTPUTS = ("mem_axi_awvalid", "mem_axi_awaddr", "mem_axi_wvalid", "mem_axi_wdata", "mem_axi_wstrb",
           "mem_axi_bready", "mem_axi_arvalid", "mem_axi_araddr", "mem_axi_rready", "trap")
UNNAMED_ROOT = re.compile(r"^\$scope module\s+\$end$", re.MULTILINE)


def vcd_text(run_dir: Path) -> tuple[str, bool]:
    """The run's trace as VCD text, with an unnamed root scope named TOP.
    Returns (text, whether the rename was needed)."""
    vcd = run_dir / "dump.vcd"
    subprocess.run(["fst2vcd", "-f", str(run_dir / "dump.fst"), "-o", str(vcd)], check=True, capture_output=True)
    text = vcd.read_text()
    named, count = UNNAMED_ROOT.subn("$scope module TOP $end", text, count=1)
    return named, bool(count)


def golden_from(provider: VcdWaveformProvider) -> GoldenTrace:
    """Settled values of OUTPUTS after every rising edge of each reset epoch,
    epochs and cycles counted the way Track A counts them (reset sampled
    before the edge, active low)."""
    widths = {name: provider.get_signal_decl(f"{SCOPE}.{name}").width for name in OUTPUTS}
    header = GoldenHeader(
        type="metadata", schema_version=1, mode=ComparisonMode.CYCLE, clock=CLOCK, reset=RESET,
        reset_active="0", sampling=SamplingPhase.SETTLED,
        signals=tuple(GoldenSignal(name=n, path=f"{SCOPE}.{n}", width=w) for n, w in widths.items()),
    )
    records: list[GoldenRecord] = []
    epoch, cycle, seen_active, in_epoch = -1, 0, False, False
    coverage = provider.get_coverage()
    # The final timestep is never compared (spec 9), so the window ends there.
    for t in provider.get_clock_edges(CLOCK, coverage.start_ps, coverage.end_ps):
        reset = provider.get_value_at(RESET, t, phase=SamplingPhase.BEFORE).bits
        if reset == "0":
            seen_active, in_epoch = True, False
            continue
        if not seen_active:
            continue
        if in_epoch:
            cycle += 1
        else:
            in_epoch, epoch, cycle = True, epoch + 1, 0
        values = {n: provider.get_value_at(f"{SCOPE}.{n}", t, phase=SamplingPhase.SETTLED).bits for n in OUTPUTS}
        records.append(GoldenRecord(type="expected", epoch=epoch, cycle_index=cycle, values=values))
    return GoldenTrace(header=header, records=tuple(records))


def measure(runs: Path, bug: str, golden_path: Path) -> dict[str, object]:
    run_dir = runs / bug
    rtl = run_dir / "src" / "rtl" / "picorv32.v"
    text, renamed = vcd_text(run_dir)
    named = run_dir / "named.vcd"
    named.write_text(text)
    row: dict[str, object] = {"bug": bug, "root_scope_renamed": renamed}
    comparison = run_comparison(WaveformOptions(trace=named, golden=golden_path))
    row["comparison"] = comparison.status.value
    failure = comparison.failure
    if comparison.status is not AnalysisStatus.FAIL or failure is None:
        row["note"] = "Track A found no failure; nothing to localize"
        return row
    o = failure.observation
    row["anchor"] = f"{failure.signal_path} epoch {o.epoch} cycle {o.cycle} {o.phase.value} @ {o.time_ps} ps"
    provider = VcdWaveformProvider(parse_vcd(text))
    started = time.monotonic()
    report = analyze_failure(
        failure, provider, [rtl], root=rtl.parent.parent, top="picorv32_axi",
        options=SliceOptions(trace_scope=SCOPE, reset_path=RESET, reset_active="0", case_id=f"picorv32.{bug}"),
    )
    row["causal_seconds"] = round(time.monotonic() - started, 2)
    row["suspects"] = len(report.suspects)
    row["truncated"] = report.truncated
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
    clean_text, renamed = vcd_text(args.runs / "clean")
    golden = golden_from(VcdWaveformProvider(parse_vcd(clean_text)))
    golden_path = args.runs / "golden_axi.jsonl"
    golden_path.write_text(golden.to_jsonl())
    rows = [measure(args.runs, bug, golden_path) for bug in bugs]
    summary = {"golden_records": len(golden.records), "clean_root_scope_renamed": renamed, "rows": rows}
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
