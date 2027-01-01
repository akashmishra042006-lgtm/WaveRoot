"""The repair search against a real simulator (spec 12).

A candidate claims that changing one line during one execution makes every
expected value match up to the failure. Each design here has one bug and one
other line that would repair the failing output but break another compared one,
through logic the search does not fully model. Icarus runs that change, so the
test does not rely on the search's own idea of the design.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from src.causal import RepairOptions, SliceOptions, analyze_failure
from src.contracts import (
    CausalReport,
    ComparisonMode,
    GoldenHeader,
    GoldenRecord,
    GoldenSignal,
    GoldenTrace,
    SamplingPhase,
)
from src.waveform import VcdWaveformProvider, compare
from src.waveform.expected import expected_run

pytestmark = pytest.mark.integration

FLIP_NS = 45  # the clock edge at which the changed line runs once
CYCLES = 9
BENCH = """`timescale 1ns/1ps
module tb;
  logic clk = 0, rst_n = 0, d = 0, t = 0;
  dut dut(.clk(clk), .rst_n(rst_n), .d(d), .t(t));
  always #5 clk = ~clk;
  initial begin
    $dumpfile("t.vcd"); $dumpvars(0, DUMP);
    for (int c = 0; c < CYCLES; c++) begin
      @(posedge clk); #1; t = c == 4; if (c == 1) rst_n = 1;
    end
    $finish;
  end
endmodule
"""
HEAD = """`timescale 1ns/1ps
module dut(input logic clk, rst_n, d, t, output logic a, output logic [3:0] o);
  logic g;
  always_ff @(posedge clk)
    if (!rst_n) g <= 1'b0;
    else g <= d; // FLIP
  always_ff @(posedge clk) a <= g ^ t; // BUG
"""


def _simulate(work: Path, rtl: str, dump: str = "tb", *, bench: str = BENCH) -> VcdWaveformProvider:
    work.mkdir()
    (work / "dut.sv").write_text(rtl)
    (work / "tb.sv").write_text(bench.replace("DUMP", dump).replace("CYCLES", str(CYCLES)))
    subprocess.run(["iverilog", "-g2012", "-o", "sim", "tb.sv", "dut.sv"], cwd=work, check=True, capture_output=True)
    subprocess.run(["vvp", "-n", "sim"], cwd=work, check=True, capture_output=True)
    return VcdWaveformProvider.from_path(work / "t.vcd")


def _golden(trace: VcdWaveformProvider, *, other: str = "tb.dut.o") -> GoldenTrace:
    coverage = trace.get_coverage()
    edges = trace.get_clock_edges("tb.dut.clk", coverage.start_ps, coverage.end_ps + 1)
    live = [e for e in edges if trace.get_value_at("tb.dut.rst_n", e, phase=SamplingPhase.BEFORE).bits == "1"]
    header = GoldenHeader(
        type="metadata", schema_version=1, mode=ComparisonMode.CYCLE, clock="tb.dut.clk", reset="tb.dut.rst_n",
        reset_active="0", sampling=SamplingPhase.SETTLED,
        signals=(GoldenSignal(name="a", path="tb.dut.a", width=1), GoldenSignal(name="o", path=other, width=4)),
    )
    return GoldenTrace(header=header, records=tuple(
        GoldenRecord(type="expected", epoch=0, cycle_index=i, values={
            s.name: trace.get_value_at(s.path, e, phase=SamplingPhase.SETTLED).bits for s in header.signals})
        for i, e in enumerate(live)))


def _analyze(tmp_path: Path, rtl: str, dump: str = "tb", *, bench: str = BENCH, **options: object) -> tuple[CausalReport, GoldenTrace]:
    golden = _golden(_simulate(tmp_path / "fixed", rtl.replace("g ^ t; // BUG", "g;"), bench=bench))
    trace = _simulate(tmp_path / "bug", rtl, dump, bench=bench)
    failure = compare(trace, golden).failure
    assert failure is not None and failure.signal_path == "tb.dut.a"
    return analyze_failure(
        failure, trace, [tmp_path / "bug" / "dut.sv"], root=tmp_path / "bug",
        options=SliceOptions(trace_scope="tb.dut", reset_path="tb.dut.rst_n", reset_active="0"),
        expected=expected_run(trace, golden), repair=RepairOptions(**options),  # type: ignore[arg-type]
    ), golden


def _claimed(report: CausalReport) -> set[int]:
    assert report.repairs is not None, report.diagnostics
    return {c.location.line for c in report.repairs.candidates if c.one_execution}


def _line(rtl: str, mark: str) -> int:
    return next(i for i, text in enumerate(rtl.splitlines(), 1) if mark in text)


UNFAITHFUL = {
    "pure system function": "  assign o = 4'($onehot0({g, 1'b1}));",
    "strict inequality after a function": (
        "  function automatic logic f(input logic i); return i; endfunction\n"
        "  logic u; assign u = f(g);\n  assign o = 4'(u !== 1'b1);"
    ),
    "memory the trace leaves out": (
        "  logic [3:0] rom [0:1];\n  initial begin rom[0] = 4'd1; rom[1] = 4'd2; end\n  assign o = rom[g];"
    ),
    "blocking variable from a function": (
        "  function automatic logic f(input logic i); return i; endfunction\n"
        "  logic c; always @(posedge clk) begin\n    c = f(g);\n    o <= 4'(c);\n  end"
    ),
    "chain of blocking variables": (
        "  logic h1, h2; always_ff @(posedge clk) begin\n    h2 = g;\n    h1 = h2;\n    o <= 4'(h1);\n  end"
    ),
    "blocking accumulator in a loop": (
        "  logic [3:0] c; integer i; always @(posedge clk) begin\n    c = 0;\n"
        "    for (i = 0; i < 2; i = i + 1) c = c + 4'(g);\n    o <= c;\n  end"
    ),
    "blocking variable read by another process": (
        "  logic c; always @(posedge clk) c = g;\n  always @(posedge clk) o <= 4'(c);"
    ),
    "negedge register": "  logic n; always_ff @(negedge clk) n <= g;\n  always_ff @(posedge clk) o <= 4'(n);",
    "inferred latch": (
        "  logic e, l; always_ff @(posedge clk) e <= !(rst_n && t);\n"
        "  always @* if (e) l = g;\n  assign o = e ? 4'd0 : 4'(l);"
    ),
    "always_latch": (
        "  logic e, l; always_ff @(posedge clk) e <= !(rst_n && t);\n"
        "  always_latch if (e) l = g;\n  assign o = e ? 4'd0 : 4'(l);"
    ),
    "gated clock": (
        "  logic k, e; always_latch if (!clk) e = ~g;\n  assign k = clk & e;\n"
        "  always_ff @(posedge k) if (!rst_n) o <= 4'd0; else o <= o + 4'd1;"
    ),
    "signal of a generate block": (
        "  if (1) begin : b\n    logic z; assign z = g;\n  end\n  always_ff @(posedge clk) o <= 4'(b.z);"
    ),
}


@pytest.mark.parametrize("body", UNFAITHFUL.values(), ids=UNFAITHFUL.keys())
def test_a_line_that_breaks_another_output_is_not_a_repair(tmp_path: Path, body: str) -> None:
    rtl = f"{HEAD}{body}\nendmodule\n"
    report, golden = _analyze(tmp_path, rtl)
    changed = _simulate(tmp_path / "changed", rtl.replace("g <= d; // FLIP", f"g <= d ^ ($time == {FLIP_NS});"))
    broken = compare(changed, golden).failure
    assert broken is not None and broken.signal_path == "tb.dut.o", "the change does not repair the run"
    assert report.failure is not None and broken.observation.time_ps <= report.failure.observation.time_ps
    assert _claimed(report) == {_line(rtl, "// BUG")}


def test_an_output_with_a_hidden_dependency_rules_out_every_line(tmp_path: Path) -> None:
    """What a local variable was computed from is not known, so any change may reach ``o``."""
    body = "  always @(posedge clk) begin : p\n    reg v;\n    v = g;\n    o <= 4'(v);\n  end"
    report, _ = _analyze(tmp_path, f"{HEAD}{body}\nendmodule\n")
    assert _claimed(report) == set()


def test_a_condition_that_also_writes_an_unmodeled_signal_is_not_a_repair(tmp_path: Path) -> None:
    rtl = HEAD.replace("else g <= d; // FLIP", "else if (d) begin // FLIP\n      g <= 1'b1;\n      o[1:0] <= 2'b01;\n      o[{1'b1, d}] <= 1'b1;\n    end")
    rtl = rtl.replace("if (!rst_n) g <= 1'b0;", "if (!rst_n) begin g <= 1'b0; o <= 4'd0; end") + "endmodule\n"
    report, golden = _analyze(tmp_path, rtl)
    changed = _simulate(tmp_path / "changed", rtl.replace("if (d) begin", f"if (d ^ ($time == {FLIP_NS})) begin"))
    broken = compare(changed, golden).failure
    assert broken is not None and broken.signal_path == "tb.dut.o"
    assert _claimed(report) == {_line(rtl, "// BUG")}


@pytest.mark.parametrize("combinational", [False, True])
def test_an_asynchronous_reset_acts_at_once(tmp_path: Path, combinational: bool) -> None:
    rtl = HEAD.replace("always_ff @(posedge clk) a <= g ^ t;", "assign a = g ^ t;") if combinational else HEAD
    rtl += "  always_ff @(posedge clk or posedge g) if (g) o <= 4'd0; else o <= 4'd1;\nendmodule\n"
    report, golden = _analyze(tmp_path, rtl)
    at = FLIP_NS + 10 if combinational else FLIP_NS
    changed = _simulate(tmp_path / "changed", rtl.replace("g <= d; // FLIP", f"g <= d ^ ($time == {at});"))
    broken = compare(changed, golden).failure
    assert broken is not None and broken.signal_path == "tb.dut.o"
    assert report.failure is not None and broken.observation.time_ps <= report.failure.observation.time_ps
    # The graph does not retain the event list, so it cannot establish that
    # even a change to the BUG line leaves the process undisturbed.
    assert _claimed(report) == set()


def test_a_signal_read_only_in_an_event_list_can_break_an_output(tmp_path: Path) -> None:
    bench = BENCH.replace("rst_n = 0", "rst_n = 1").replace("    for (", "    #1 rst_n = 0;\n    for (")
    rtl = HEAD + """  wire k = g;
  always_ff @(posedge k or negedge rst_n)
    if (!rst_n) o <= 4'd1;
    else o <= 4'd2;
endmodule
"""
    report, golden = _analyze(tmp_path, rtl, bench=bench)
    flip = rtl.replace("g <= d; // FLIP", f"g <= d ^ ($time == {FLIP_NS});")
    changed = _simulate(tmp_path / "changed", flip, bench=bench)
    broken = compare(changed, golden).failure
    assert broken is not None and broken.signal_path == "tb.dut.o"
    assert report.failure is not None and broken.observation.time_ps <= report.failure.observation.time_ps
    assert _claimed(report) == set()


def test_a_compared_signal_outside_the_design_cannot_be_ignored(tmp_path: Path) -> None:
    bench = BENCH.replace("  always #5", "  wire [3:0] mon = {3'b000, dut.g};\n  always #5")
    rtl = HEAD + "  assign o = 4'd0;\nendmodule\n"
    fixed = _simulate(tmp_path / "fixed", rtl.replace("g ^ t; // BUG", "g;"), bench=bench)
    golden = _golden(fixed, other="tb.mon")
    trace = _simulate(tmp_path / "bug", rtl, bench=bench)
    failure = compare(trace, golden).failure
    assert failure is not None and failure.signal_path == "tb.dut.a"
    flip = rtl.replace("g <= d; // FLIP", f"g <= d ^ ($time == {FLIP_NS});")
    changed = _simulate(tmp_path / "changed", flip, bench=bench)
    broken = compare(changed, golden).failure
    assert broken is not None and broken.signal_path == "tb.mon"
    assert broken.observation.time_ps < failure.observation.time_ps
    report = analyze_failure(
        failure, trace, [tmp_path / "bug" / "dut.sv"], root=tmp_path / "bug",
        options=SliceOptions(trace_scope="tb.dut", reset_path="tb.dut.rst_n", reset_active="0"),
        expected=expected_run(trace, golden),
    )
    assert report.repairs is None
    assert any(d.code == "REPAIR_NOT_APPLICABLE" and "tb.mon" in d.message for d in report.diagnostics)


STATE = """`timescale 1ns/1ps
module dut(input logic clk, rst_n, d, t, output logic a, output logic [3:0] o);
  logic [1:0] st;
  always_ff @(posedge clk)
    if (!rst_n) st <= 2'd1;
    else st <= {d, ~t}; // STATE
  assign o = 4'd0;
"""


@pytest.mark.parametrize("read", [
    "  always_ff @(posedge clk) a <= st === 2'd1;",
    "  always_ff @(posedge clk) casex (st) 2'b01: a <= 1'b1; default: a <= 1'b0; endcase",
    "  bit [1:0] b; assign b = st;\n  always_ff @(posedge clk) a <= b == 2'd1;",
], ids=["case equality", "casex", "two-state variable"])
def test_an_operator_that_hides_x_does_not_hide_a_repair(tmp_path: Path, read: str) -> None:
    rtl = f"{STATE}{read}\nendmodule\n"
    golden = _golden(_simulate(tmp_path / "fixed", rtl.replace("{d, ~t}", "{d, 1'b1}")))
    trace = _simulate(tmp_path / "bug", rtl)
    failure = compare(trace, golden).failure
    assert failure is not None
    report = analyze_failure(
        failure, trace, [tmp_path / "bug" / "dut.sv"], root=tmp_path / "bug",
        options=SliceOptions(trace_scope="tb.dut", reset_path="tb.dut.rst_n", reset_active="0"),
        expected=expected_run(trace, golden),
    )
    assert _line(rtl, "// STATE") in _claimed(report)


def test_a_long_chain_the_trace_leaves_out_is_searched(tmp_path: Path) -> None:
    n = 400
    chain = "\n".join(f"  assign c{i} = c{i - 1};" for i in range(n, 0, -1))
    names = ", ".join(f"c{i}" for i in range(n + 1))
    rtl = f"{HEAD}  logic {names};\n  assign c0 = 1'b0;\n{chain}\n  assign o = 4'(c{n});\nendmodule\n"
    report, _ = _analyze(tmp_path, rtl, "tb.dut.clk, tb.dut.rst_n, tb.dut.d, tb.dut.t, tb.dut.g, tb.dut.a, tb.dut.o")
    assert _line(rtl, "// BUG") in _claimed(report)
