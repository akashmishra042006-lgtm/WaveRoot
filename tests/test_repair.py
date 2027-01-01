"""The repair search and the ranking built on it (spec 12).

The design is a counter that must wrap from 2 to 0 and wraps to 1 instead. Only
``zero``, registered one cycle later, is compared, so the slice alone blames the
register nearest the failure. The trace comes from ``_run``, a direct Python model of the RTL, not a simulator;
the integration tests cover simulated designs.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

import src.causal.backward_slicer as slicer_module
import src.causal.repair as repair_module
from src.causal import RepairOptions, SliceOptions, analyze_failure
from src.cluster.batch import BuildOptions, build_cluster_report
from src.contracts import (
    AnalysisStatus,
    BitRange,
    CausalReport,
    ComparisonMode,
    FailureKind,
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
from src.app.adapters import CausalContext, TrackBCausal
from src.app.runner import RunRecord, RunStatus
from src.cluster.contracts import ClusterReport, DriftStatus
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
    assert plain.schema_version == 1 and report.schema_version == 2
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


def _unknown_report(tmp_path: Path) -> CausalReport:
    report = _analyze(tmp_path, STEADY)
    assert report.failure is not None
    failure = report.failure.model_copy(update={"kind": FailureKind.UNKNOWN_VALUE, "actual": LogicValue(width=1, bits="x")})
    nodes = tuple(n.model_copy(update={"value": failure.actual}) if n.id == report.anchor_node_id else n for n in report.nodes)
    return report.model_copy(update={"failure": failure, "nodes": nodes})


def test_an_unknown_failing_value_keeps_the_slice_order_for_a_lone_report(tmp_path: Path) -> None:
    unknown = _unknown_report(tmp_path)
    (alone,) = order_batch([unknown])
    assert alone.suspects[0].location == slice_order(unknown)[0].location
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
    assert mixed == [first, plain]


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
    assert {m.test_name: m.top_suspect_line for m in members} == {"steady": BUG, "slow": _lines(plain)[0]}


@pytest.mark.parametrize("problem", ["raises", "unlocalized"])
def test_a_failed_joint_ranking_keeps_each_runs_own_signature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    rtl, runs = tmp_path / "rtl", tmp_path / "runs"
    rtl.mkdir()
    runs.mkdir()
    for name, steps in (("steady", STEADY), ("slow", SLOW)):
        (runs / f"{name}.json").write_text(_analyze(rtl, steps).model_dump_json())
    options = BuildOptions(rtl=(rtl / "dut.sv",), trace_scope=SCOPE)

    def broken(reports: Sequence[CausalReport]) -> list[CausalReport]:
        if problem == "raises":
            raise RuntimeError("no order")
        return [r.model_copy(update={"suspects": tuple(s.model_copy(update={"location": None}) for s in r.suspects)}) for r in reports]

    monkeypatch.setattr("src.cluster.batch.order_batch", broken)
    members = [m for c in build_cluster_report(runs, options).clusters for m in c.members]
    assert len(members) == 2 and {m.status.value for m in members} == {"localized"}
    assert all(m.top_suspect_line == BUG and m.detail and "ranked together" in m.detail for m in members)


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
        (lambda c: c.update(slice_rank=6), "slice ranks"),  # of 6 suspects, the slice listed 5
    ],
)
def test_the_contract_rejects_an_inconsistent_candidate(tmp_path: Path, change, message: str) -> None:  # type: ignore[no-untyped-def]
    data = json.loads(_analyze(tmp_path, STEADY).model_dump_json())
    change(data["repairs"]["candidates"][0])
    with pytest.raises(ValueError, match=message):
        CausalReport.model_validate_json(json.dumps(data))


def test_repair_envelope_and_evidence_are_checked_on_read(tmp_path: Path) -> None:
    data = json.loads(_analyze(tmp_path, STEADY, open_loop=True).model_dump_json())
    for value in (None, data["repairs"]):
        with pytest.raises(ValueError, match="forbids repairs"):
            CausalReport.model_validate(dict(data, schema_version=1, repairs=value))
    with pytest.raises(ValueError, match="requires repairs"):
        CausalReport.model_validate(dict(data, repairs=None))
    search = data["repairs"]
    search["open_loop"] = False
    with pytest.raises(ValueError, match="requires open_loop"):
        CausalReport.model_validate(data)
    search["open_loop"] = True
    for changes in (["bit 00"], ["bit -1"], ["flip"], ["condition", "condition"]):
        search["candidates"][0]["every_execution"] = changes
        with pytest.raises(ValueError, match="repair change"):
            CausalReport.model_validate(data)


def test_the_contract_rejects_two_suspects_on_a_candidates_line(tmp_path: Path) -> None:
    data = json.loads(_analyze(tmp_path, STEADY).model_dump_json())
    listed = {json.dumps(c["location"]) for c in data["repairs"]["candidates"]}
    spare = next(s for s in data["suspects"] if json.dumps(s["location"]) not in listed)
    spare["location"] = data["repairs"]["candidates"][0]["location"]
    with pytest.raises(ValueError, match="one suspect"):
        CausalReport.model_validate_json(json.dumps(data))


def test_a_search_stopped_by_its_evaluation_limit_decides_nothing_for_a_batch(tmp_path: Path) -> None:
    done = _analyze(tmp_path, STEADY)
    assert done.repairs is not None and _lines(done)[0] == BUG
    stopped = done.model_copy(update={"repairs": done.repairs.model_copy(update={"complete": False})})
    assert order_batch([done, stopped]) == [done, stopped]


def test_the_batch_order_is_one_order(tmp_path: Path) -> None:
    """Equal evidence must not leave each run with its own first line."""
    report = _analyze(tmp_path, STEADY, open_loop=True)
    assert report.repairs is not None
    first, other = [c for c in report.repairs.candidates if c.slice_rank is not None][:2]

    def with_cycles(a: int, b: int) -> CausalReport:
        assert report.repairs is not None
        pair = tuple(c.model_copy(update={"every_execution": ("bit 0",), "active_cycles": n, "observed_cycles": 6})
                     for c, n in ((first, a), (other, b)))
        return report.model_copy(update={"repairs": report.repairs.model_copy(update={"candidates": pair})})

    tops = {_lines(r)[0] for r in order_batch([with_cycles(1, 4), with_cycles(4, 1)])}
    assert len(tops) == 1


# -- two bugs in one RTL ----------------------------------------------------

TWO_BUGS = """\
module dut (input logic clk, rst_n, sel, a, b, output logic out);
  logic x, y, q;
  always_ff @(posedge clk)
    x <= a & b;
  always_ff @(posedge clk)
    y <= a ^ b;
  always_ff @(posedge clk)
    if (sel) q <= x;
    else q <= y;
  always_ff @(posedge clk)
    out <= q;
endmodule
"""
X_BUG, Y_BUG, CORRECT = 4, 6, 11  # must be a | b and ~(a & b); ``out <= q`` is right
_X = (1, (1, 1, 1, 1, 1, 1, 0, 1, 0, 1), (1, 1, 1, 1, 1, 1, 1, 1, 0, 1))  # sel, a, b: only line 4 is wrong
_Y = (0, (1, 1, 1, 1, 1, 1, 0, 1, 0, 1), (0, 0, 0, 0, 0, 0, 0, 1, 0, 1))  # only line 6 is wrong


def _two_bug_report(root: Path, stimulus: tuple[int, Sequence[int], Sequence[int]], **options: object) -> CausalReport:
    sel, a, b = stimulus

    def outputs(fixed: bool) -> Mapping[str, list[int]]:
        x = y = q = out = 0
        seen: dict[str, list[int]] = {"x": [], "y": [], "q": [], "out": []}
        for i, j in zip(a, b):
            x, y, q, out = (i | j if fixed else i & j), (1 - (i & j) if fixed else i ^ j), (x if sel else y), q
            for name, value in (("x", x), ("y", y), ("q", q), ("out", out)):
                seen[name].append(value)
        return seen

    def before(values: Sequence[int]) -> list[tuple[int, str]]:
        return [(0, str(values[0]))] + [(t - 1_000, str(v)) for t, v in zip(EDGES[1:], values[1:])]

    reset = [0, 0, 0] + [1] * (len(EDGES) - 3)
    signals = [_signal("clk", 1, [(0, "0")] + [s for t in EDGES for s in ((t, "1"), (t + 2_000, "0"))])]
    signals += [_signal(n, 1, before(v)) for n, v in (("rst_n", reset), ("sel", [sel] * len(EDGES)), ("a", a), ("b", b))]
    signals += [_signal(n, 1, [(0, "x")] + [(t, str(v)) for t, v in zip(EDGES, vs)]) for n, vs in outputs(False).items()]
    provider = MockWaveformProvider(
        MockTrace(coverage=TraceCoverage(start_ps=0, end_ps=EDGES[-1] + 5_000), signals=tuple(signals)))
    header = _golden(STEADY).header.model_copy(
        update={"signals": (GoldenSignal(name="out", path=f"{SCOPE}.out", width=1),)})
    golden = GoldenTrace(header=header, records=tuple(
        GoldenRecord(type="expected", epoch=0, cycle_index=i, values={"out": str(v)})
        for i, v in enumerate(outputs(True)["out"][3:])))
    path = root / "dut.sv"
    path.write_text(TWO_BUGS, encoding="utf-8")
    failure = compare(provider, golden).failure
    assert failure is not None
    return analyze_failure(
        failure, provider, [path], root=root,
        options=SliceOptions(trace_scope=SCOPE, reset_path=f"{SCOPE}.rst_n", reset_active="0"),
        expected=expected_run(provider, golden), repair=RepairOptions(**options),  # type: ignore[arg-type]
    )


def _day(root: Path, day: int, failing: Mapping[str, CausalReport], passing: Sequence[str]) -> ClusterReport:
    runs = root / f"day{day}"
    runs.mkdir()
    for name, report in failing.items():
        (runs / f"{name}.json").write_text(report.model_dump_json())
    for name in passing:
        done = {
            "schema_version": 1, "provenance": {"kind": "analysis", "note": "a passing run"},
            "status": "pass", "failure": None, "nodes": [], "suspects": [],
        }
        (runs / f"{name}.json").write_text(json.dumps(done))
    result = build_cluster_report(runs, BuildOptions(
        rtl=(root / "dut.sv",), trace_scope=SCOPE, db=root / "history.db", run_id=f"run-{day}", commit_sha=str(day) * 7))
    assert result.scanned_artifacts == len(failing) + len(passing)
    return ClusterReport.model_validate_json(result.model_dump_json())


@pytest.mark.parametrize("open_loop", [False, True])
def test_two_bugs_in_one_rtl_stay_two_clusters(tmp_path: Path, open_loop: bool) -> None:
    """``out <= q`` can repair one execution of either bug, but it explains neither."""
    x, y = (_two_bug_report(tmp_path, s, open_loop=open_loop) for s in (_X, _Y))
    assert (_lines(x)[0], _lines(y)[0]) == (X_BUG, Y_BUG)
    assert all(CORRECT in {c.location.line for c in r.repairs.candidates} for r in (x, y) if r.repairs)
    assert [_lines(r)[0] for r in order_batch([x, y])] == [X_BUG, Y_BUG]
    assert len(_day(tmp_path, 1, {"x": x, "y": y}, []).clusters) == 2


def test_a_live_bug_is_not_reported_resolved_when_another_bug_joins_its_batch(tmp_path: Path) -> None:
    x, y = (_two_bug_report(tmp_path, s) for s in (_X, _Y))
    _day(tmp_path, 1, {"seed_a": y}, ["seed_b", "other"])
    second = _day(tmp_path, 2, {"seed_b": y, "other": x}, ["seed_a"])
    assert second.resolved == ()
    status = {c.members[0].top_suspect_line: c.drift_status for c in second.clusters}
    assert status == {X_BUG: DriftStatus.NEW, Y_BUG: DriftStatus.PERSISTENT}


@pytest.mark.parametrize("limit", [{"time_limit_s": -1.0}, {"max_evaluations": 0}])
@pytest.mark.parametrize("reverse", [False, True])
def test_incomplete_peer_cannot_resolve_a_live_failure(tmp_path: Path, limit: dict[str, float], reverse: bool) -> None:
    live = _analyze(tmp_path, STEADY)
    stopped = _analyze(tmp_path, STEADY, **limit)
    first = _day(tmp_path, 1, {"seed_a": live}, ["seed_b", "other"])
    peers = {"seed_b": stopped, "other": live} if reverse else {"seed_b": live, "other": stopped}
    second = _day(tmp_path, 2, peers, ["seed_a"])
    assert not second.resolved
    statuses = {c.signature.signature_id: c.drift_status for c in second.clusters}
    assert statuses[first.clusters[0].signature.signature_id] == DriftStatus.PERSISTENT
    assert set(statuses.values()) == {DriftStatus.PERSISTENT, DriftStatus.NEW}


def test_history_uses_the_individual_signature_when_joint_ranking_changes_it(tmp_path: Path) -> None:
    # With an unknown failure a single report keeps the slice order. Two
    # agreeing reports promote the repair, so the displayed signature changes.
    unknown = _unknown_report(tmp_path)
    (alone,) = order_batch([unknown])
    first = _day(tmp_path, 1, {"old": alone}, ["a", "b"])
    individual = first.clusters[0].signature.signature_id

    joint = _day(tmp_path, 2, {"a": alone, "b": alone}, ["old"])
    (cluster,) = joint.clusters
    assert cluster.signature.signature_id != individual and not joint.resolved
    assert cluster.drift_status == DriftStatus.PERSISTENT and cluster.first_seen_commit == "1111111"
    assert all(m.detail and individual in m.detail for m in cluster.members)

    third = _day(tmp_path, 3, {"old": alone}, ["a", "b"])
    (back,) = third.clusters
    assert not third.resolved and back.signature.signature_id == individual
    assert back.drift_status == DriftStatus.PERSISTENT and back.first_seen_commit == "1111111"
    fixed = _day(tmp_path, 4, {}, ["old", "a", "b"])
    assert [entry.signature_id for entry in fixed.resolved] == [individual]


def test_joint_ranking_leaves_other_designs_drift_comparable(tmp_path: Path) -> None:
    (alone,) = order_batch([_unknown_report(tmp_path)])
    stable = _analyze(tmp_path, STEADY)
    (tmp_path / "other.sv").write_bytes((tmp_path / "dut.sv").read_bytes())
    (source,) = stable.sources
    stable = stable.model_copy(update={"sources": (source.model_copy(update={"path": "other.sv"}),)})
    _day(tmp_path, 1, {"stable": stable}, [])
    result = _day(tmp_path, 2, {"stable": stable, "a": alone, "b": alone}, [])
    assert result.localized_count == 3 and not result.resolved
    assert {c.blast_radius: c.drift_status for c in result.clusters} == {
        1: DriftStatus.PERSISTENT, 2: DriftStatus.NEW,
    }


def _one_bug_two_signatures(tmp_path: Path) -> dict[str, CausalReport]:
    """Two failures of one bug that sign differently alone and alike together."""
    (alone,) = order_batch([_unknown_report(tmp_path)])
    return {"a": alone, "b": _analyze(tmp_path, STEADY)}


@pytest.mark.parametrize(("fails", "passes"), [("a", "b"), ("b", "a")])
def test_a_shrinking_batch_does_not_resolve_the_bug_that_still_fails(tmp_path: Path, fails: str, passes: str) -> None:
    both = _one_bug_two_signatures(tmp_path)
    first = _day(tmp_path, 1, both, [])
    assert len(first.clusters) == 1
    second = _day(tmp_path, 2, {fails: both[fails]}, [passes])
    (live,) = second.clusters
    assert live.drift_status == DriftStatus.PERSISTENT and live.first_seen_commit == "1111111"
    assert not second.resolved, "the same bug still fails"
    fixed = _day(tmp_path, 3, {}, ["a", "b"])
    assert [entry.signature_id for entry in fixed.resolved] == [live.signature.signature_id]
    assert not _day(tmp_path, 4, {}, ["a", "b"]).resolved, "reported once"


def test_unchanged_failures_ranked_together_are_persistent_then_resolved_once(tmp_path: Path) -> None:
    both = _one_bug_two_signatures(tmp_path)
    days = [_day(tmp_path, day, both, []) for day in (1, 2, 3)]
    assert [c.drift_status for d in days for c in d.clusters] == [DriftStatus.NEW, DriftStatus.PERSISTENT, DriftStatus.PERSISTENT]
    shown = days[0].clusters[0].signature.signature_id
    fixed = _day(tmp_path, 4, {}, ["a", "b"])
    (entry,) = fixed.resolved
    assert entry.signature_id == shown and entry.last_blast_radius == 2, "listed as the cluster people saw"


def test_a_bug_that_moves_to_another_test_is_not_resolved(tmp_path: Path) -> None:
    both = _one_bug_two_signatures(tmp_path)
    _day(tmp_path, 1, both, ["c"])
    moved = _day(tmp_path, 2, {"c": both["a"]}, ["a", "b"])
    assert not moved.resolved and moved.clusters[0].drift_status == DriftStatus.PERSISTENT
    assert len(_day(tmp_path, 3, {}, ["a", "b", "c"]).resolved) == 1


def test_a_history_written_before_joint_ranking_still_opens(tmp_path: Path) -> None:
    both = _one_bug_two_signatures(tmp_path)
    _day(tmp_path, 1, {"a": both["a"]}, ["b"])
    with sqlite3.connect(tmp_path / "history.db") as db:
        db.execute("DROP TABLE shown_as")
    db.close()
    second = _day(tmp_path, 2, both, [])
    assert not second.resolved and second.clusters[0].drift_status == DriftStatus.PERSISTENT


# -- the adapter ------------------------------------------------------------


def _adapter_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, adapter: TrackBCausal, provider: MockWaveformProvider) -> CausalReport:
    (tmp_path / "dut.sv").write_text(RTL, encoding="utf-8")
    (tmp_path / "t.vcd").write_text("")
    monkeypatch.setattr("src.waveform.parse_vcd", lambda text: None)
    monkeypatch.setattr("src.waveform.VcdWaveformProvider", lambda parsed: provider)
    failure = compare(provider, _golden(STEADY)).failure
    assert failure is not None
    context = CausalContext(case_id="c", root=tmp_path, top="tb", dut_instance="dut", reset_path=f"{SCOPE}.rst_n",
                            reset_active="0", golden=_golden(STEADY))
    run = RunRecord(status=RunStatus.OK, run_dir=tmp_path, message="", trace=tmp_path / "t.vcd", trace_scope_prefix="")
    return adapter.analyze(failure, run, [tmp_path / "dut.sv"], context)


def test_a_golden_that_cannot_be_placed_on_the_trace_is_explained(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    trace = _trace(STEADY)._trace
    late = EDGES[-1] - 1_000  # after the failure, so the comparison still reports it
    signals = tuple(
        s.model_copy(update={"samples": (*s.samples, SignalSample(time_ps=late, value=LogicValue(width=1, bits="x")))})
        if s.decl.path == f"{SCOPE}.rst_n" else s for s in trace.signals)
    provider = MockWaveformProvider(trace.model_copy(update={"signals": signals}))
    report = _adapter_run(tmp_path, monkeypatch, TrackBCausal(), provider)
    assert report.repairs is None and report.suspects
    assert "REPAIR_NOT_APPLICABLE" in _codes(report)


def test_the_search_limit_counts_the_whole_causal_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Time spent before the search is not available to it, or the step's own limit loses the report."""
    clock = {"now": 100.0}
    monkeypatch.setattr("time.monotonic", lambda: clock["now"])
    real = slicer_module.slice_failure

    def slow_slice(*args: object, **kwargs: object) -> CausalReport:
        clock["now"] += 3.0
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(slicer_module, "slice_failure", slow_slice)
    provider = _trace(STEADY)
    assert _adapter_run(tmp_path, monkeypatch, TrackBCausal(repair_time_limit_s=4.0), provider).repairs is not None
    report = _adapter_run(tmp_path, monkeypatch, TrackBCausal(repair_time_limit_s=2.0), provider)
    assert report.repairs is None and report.suspects
    assert "REPAIR_TIME_LIMIT" in _codes(report)
