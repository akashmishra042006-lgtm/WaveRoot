"""The repair search and the ranking built on it (spec 12).

The design is a counter that must wrap from 2 to 0 and wraps to 1 instead. Only
``zero``, registered one cycle later, is compared, so the slice alone blames the
register nearest the failure. The trace comes from ``_run``, a direct Python model of the RTL, not a simulator;
the integration tests cover simulated designs.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

import src.causal.repair as repair_module
from src.causal import RepairOptions, SliceOptions, analyze_failure
from src.cluster.batch import BuildOptions, build_cluster_report
from src.contracts import (
    AnalysisStatus,
    BitRange,
    CausalReport,
    ComparisonMode,
    GoldenHeader,
    GoldenRecord,
    GoldenSignal,
    GoldenTrace,
    InvalidQueryError,
    LogicValue,
    MockSignal,
    MockTrace,
    MockWaveformProvider,
    SamplingPhase,
    SignalDecl,
    SignalSample,
    TraceCoverage,
)
from src.repair_order import order_batch, slice_order
from src.waveform import compare
from src.waveform.expected import expected_run

RTL = """\
module dut (
  input  logic       clk, rst_n, step,
  output logic       zero,
  output logic [2:0] count
);
  always_ff @(posedge clk) begin
    if (!rst_n)
      count <= 3'd0;
    else if (step) begin
      if (count == 3'd2)
        count <= 3'd1;
      else
        count <= count + 3'd1;
    end
  end
  always_ff @(posedge clk) zero <= count == 3'd0;
endmodule
"""
BUG = 11  # must be 3'd0
SCOPE = "tb.dut"
# Deliberately uneven: nothing may assume a clock period.
EDGES = (5_000, 15_000, 27_000, 34_000, 50_000, 60_000, 71_000, 90_000, 95_000, 105_000)
STEADY = (0, 0, 1, 1, 1, 0, 1, 1, 1, 0)
SLOW = (0, 0, 1, 0, 1, 0, 1, 1, 0, 1)


def _run(steps: Sequence[int], wrap_to: int) -> list[int]:
    """``count`` after each edge; reset is active for the first two."""
    count, after = 0, []
    for edge, step in enumerate(steps):
        if edge < 2:
            count = 0
        elif step:
            count = wrap_to if count == 2 else count + 1
        after.append(count)
    return after


def _zero(counts: list[int]) -> list[int]:
    """``zero`` after every edge but the first, whose ``count`` was still unknown."""
    return [int(c == 0) for c in counts[:-1]]


def _signal(name: str, width: int, samples: list[tuple[int, str]]) -> MockSignal:
    kept = [s for i, s in enumerate(samples) if i == 0 or s[1] != samples[i - 1][1]]
    return MockSignal(
        decl=SignalDecl(path=f"{SCOPE}.{name}", width=width, bit_range=None if width == 1 else BitRange(left=width - 1, right=0)),
        samples=tuple(SignalSample(time_ps=t, value=LogicValue(width=width, bits=b)) for t, b in kept),
    )


def _trace(steps: Sequence[int]) -> MockWaveformProvider:
    counts = _run(steps, wrap_to=1)
    clock = [(0, "0")] + [s for t in EDGES for s in ((t, "1"), (t + 2_000, "0"))]
    # Inputs change 1 ns before the edge that samples them.
    signals = (
        _signal("clk", 1, clock),
        _signal("rst_n", 1, [(0, "0"), (EDGES[2] - 1_000, "1")]),
        _signal("step", 1, [(0, "0")] + [(t - 1_000, str(s)) for t, s in zip(EDGES, steps)]),
        _signal("count", 3, [(t, f"{c:03b}") for t, c in zip(EDGES, counts)]),
        _signal("zero", 1, [(t, str(z)) for t, z in zip(EDGES[1:], _zero(counts))]),
    )
    return MockWaveformProvider(MockTrace(coverage=TraceCoverage(start_ps=0, end_ps=EDGES[-1] + 5_000), signals=signals))


def _golden(steps: Sequence[int]) -> GoldenTrace:
    header = GoldenHeader(
        type="metadata", schema_version=1, mode=ComparisonMode.CYCLE, clock=f"{SCOPE}.clk", reset=f"{SCOPE}.rst_n",
        reset_active="0", sampling=SamplingPhase.SETTLED, signals=(GoldenSignal(name="zero", path=f"{SCOPE}.zero", width=1),),
    )
    records = tuple(
        GoldenRecord(type="expected", epoch=0, cycle_index=i, values={"zero": str(z)})
        for i, z in enumerate(_zero(_run(steps, wrap_to=0))[1:])
    )
    return GoldenTrace(header=header, records=records)


def _analyze(tmp_path: Path, steps: Sequence[int], rtl: str = RTL, *, search: bool = True, **options: object) -> CausalReport:
    path = tmp_path / "dut.sv"
    path.write_text(rtl, encoding="utf-8")
    provider, golden = _trace(steps), _golden(steps)
    failure = compare(provider, golden).failure
    assert failure is not None
    return analyze_failure(
        failure, provider, [path], root=tmp_path,
        options=SliceOptions(trace_scope=SCOPE, reset_path=f"{SCOPE}.rst_n", reset_active="0"),
        expected=expected_run(provider, golden) if search else None,
        repair=RepairOptions(**options),  # type: ignore[arg-type]
    )


def _lines(report: CausalReport) -> list[int]:
    return [s.location.line for s in sorted(report.suspects, key=lambda s: s.rank) if s.location is not None]


def _codes(report: CausalReport) -> set[str]:
    return {d.code for d in report.diagnostics}


def test_expected_values_sit_on_the_recorded_edges() -> None:
    run = expected_run(_trace(STEADY), _golden(STEADY))
    assert run.edges == EDGES
    assert sorted(run.values) == list(EDGES[2:]), "the two reset edges expect nothing"
    assert run.values[EDGES[5]] == {f"{SCOPE}.zero": "1"}
    handshake = _golden(STEADY).header.model_copy(update={"mode": ComparisonMode.HANDSHAKE})
    with pytest.raises(InvalidQueryError):
        expected_run(_trace(STEADY), _golden(STEADY).model_copy(update={"header": handshake}))


def test_the_line_that_repairs_the_failure_ranks_first(tmp_path: Path) -> None:
    plain = _analyze(tmp_path, STEADY, search=False)
    report = _analyze(tmp_path, STEADY, open_loop=True)
    assert plain.repairs is None and _lines(plain)[0] != BUG, "the slice alone does not find it"
    assert _lines(report)[0] == BUG
    assert report.repairs is not None and report.repairs.complete
    best = next(c for c in report.repairs.candidates if c.location.line == BUG)
    assert best.one_execution and "bit 0" in best.every_execution
    assert (best.active_cycles, best.observed_cycles) == (1, 6)
    assert _lines(plain) == [s.location.line for s in slice_order(report) if s.location][: len(plain.suspects)]
    assert CausalReport.model_validate_json(report.model_dump_json()) == report


def test_an_every_time_change_is_claimed_only_for_an_open_loop_testbench(tmp_path: Path) -> None:
    report = _analyze(tmp_path, STEADY)
    assert report.repairs is not None and not report.repairs.open_loop
    assert _lines(report)[0] == BUG
    assert all(not c.every_execution for c in report.repairs.candidates)


def test_a_line_that_only_reaches_the_failure_through_unmodeled_logic_is_not_a_candidate(tmp_path: Path) -> None:
    report = _analyze(tmp_path, STEADY, RTL.replace("zero <= count == 3'd0;", "zero <= $past(count) == 3'd0;"))
    assert report.repairs is None or report.repairs.candidates == ()


def test_stopping_the_search_keeps_the_slice_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plain = _analyze(tmp_path, STEADY, search=False)
    limited = _analyze(tmp_path, STEADY, max_evaluations=0)
    assert limited.repairs is not None and not limited.repairs.complete
    assert "REPAIR_SEARCH_LIMIT" in _codes(limited) and _lines(limited) == _lines(plain)
    late = _analyze(tmp_path, STEADY, time_limit_s=-1.0)
    assert late.repairs is None and "REPAIR_TIME_LIMIT" in _codes(late) and _lines(late) == _lines(plain)


def test_a_failure_the_golden_does_not_show_first_is_not_searched(tmp_path: Path) -> None:
    path = tmp_path / "dut.sv"
    path.write_text(RTL, encoding="utf-8")
    provider, golden = _trace(STEADY), _golden(STEADY)
    failure = compare(provider, golden).failure
    assert failure is not None
    values = {t: dict(v) for t, v in expected_run(provider, golden).values.items()}
    values[EDGES[2]] = {f"{SCOPE}.zero": "0"}  # an earlier mismatch than the one reported
    run = repair_module.ExpectedRun(edges=EDGES, phase=SamplingPhase.SETTLED, values=values)
    report = analyze_failure(failure, provider, [path], root=tmp_path, options=SliceOptions(trace_scope=SCOPE), expected=run)
    assert report.repairs is None and "REPAIR_NOT_APPLICABLE" in _codes(report)


def test_an_unknown_failing_value_keeps_the_slice_order_for_a_lone_report(tmp_path: Path) -> None:
    report = _analyze(tmp_path, STEADY)
    assert report.failure is not None
    unknown = report.model_copy(update={"failure": report.failure.model_copy(update={"actual": LogicValue(width=1, bits="x")})})
    (alone,) = order_batch([unknown])
    assert alone.suspects[0].location == slice_order(report)[0].location
    assert all(_lines(r)[0] == BUG for r in order_batch([unknown, unknown])), "runs that agree are evidence"


def test_a_batch_uses_only_lines_that_repair_every_run(tmp_path: Path) -> None:
    reports = [_analyze(tmp_path, steps, open_loop=True) for steps in (STEADY, SLOW)]
    assert [_lines(r)[0] for r in order_batch(reports)] == [BUG, BUG]
    first, second = reports
    assert second.repairs is not None
    without = second.model_copy(update={
        "repairs": second.repairs.model_copy(update={
            "candidates": tuple(c for c in second.repairs.candidates if c.location.line != BUG)})})
    assert all(_lines(r)[0] != BUG for r in order_batch([first, without]))
    plain = _analyze(tmp_path, SLOW, search=False)
    mixed = order_batch([first, plain])
    assert mixed[1] == plain and _lines(mixed[0]) == [s.location.line for s in slice_order(first) if s.location]


def test_clustering_ranks_the_runs_of_one_rtl_together(tmp_path: Path) -> None:
    rtl, runs = tmp_path / "rtl", tmp_path / "runs"
    rtl.mkdir()
    runs.mkdir()
    for name, steps in (("steady", STEADY), ("slow", SLOW)):
        report = _analyze(rtl, steps, open_loop=True)
        (runs / f"{name}.json").write_text(report.model_dump_json())
    options = BuildOptions(rtl=(rtl / "dut.sv",), trace_scope=SCOPE)
    (cluster,) = build_cluster_report(runs, options).clusters
    assert cluster.blast_radius == 2 and {m.top_suspect_line for m in cluster.members} == {BUG}

    plain = _analyze(rtl, SLOW, search=False)
    (runs / "slow.json").write_text(plain.model_dump_json())
    members = [m for c in build_cluster_report(runs, options).clusters for m in c.members]
    assert BUG not in {m.top_suspect_line for m in members}, "one run without a search: all keep the slice's order"


def test_a_report_without_a_search_serializes_as_before(tmp_path: Path) -> None:
    report = _analyze(tmp_path, STEADY, search=False)
    assert report.status is AnalysisStatus.FAIL and "repairs" not in json.loads(report.model_dump_json())


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda c: c.update(one_execution=False, every_execution=[]), "at least one repairing change"),
        (lambda c: c.update(active_cycles=99), "exceeds observed_cycles"),
        (lambda c: c["location"].update(line=1, end_line=1), "must also be a suspect"),
        (lambda c: c.update(slice_rank=99), "slice ranks"),
    ],
)
def test_the_contract_rejects_an_inconsistent_candidate(tmp_path: Path, change, message: str) -> None:  # type: ignore[no-untyped-def]
    data = json.loads(_analyze(tmp_path, STEADY).model_dump_json())
    change(data["repairs"]["candidates"][0])
    with pytest.raises(ValueError, match=message):
        CausalReport.model_validate_json(json.dumps(data))
