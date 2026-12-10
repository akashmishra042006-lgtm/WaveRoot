"""The Phase 3 clustering criterion (tests/p3_gate_rules.py), tested on Part 1's
development set (41 real V1 runs), never on the regression suite."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from src.cluster.canonicalize import SourceIndex, declared_trace_scope
from src.cluster.contracts import ClusterReport, MemberStatus
from src.cluster.grouper import group
from src.cluster.signature import SignedArtifact, sign_report
from src.contracts import CausalReport
from tests.p3_gate_rules import check, max_unlocalized_per_bug, max_unlocalized_total

REPO = Path(__file__).resolve().parents[1]
REAL = REPO / "tests/fixtures/cluster/real"
SCOPE = declared_trace_scope("", "tb", "dut")  # the committed reports' recorded prefix is ""


def signed(truncate: set[str] = frozenset()) -> list[SignedArtifact]:  # type: ignore[assignment]
    out = []
    sources: dict[str, SourceIndex] = {}
    for f in sorted(REAL.glob("*.json")):
        data = json.loads(f.read_text())
        causal = data["causal"]
        if f.stem in truncate:  # a run whose Track B slice was truncated: unlocalized by P1-T3
            causal = {**causal, "truncated": True, "diagnostics": [{"code": "SLICE_NODE_LIMIT", "message": "x"}]}
        index = sources.setdefault(data["case_id"], SourceIndex(REPO / "benchmarks" / data["case_id"]))
        out.append(sign_report(CausalReport.model_validate(causal), test_name=f.stem, artifact_path=f"runs/{f.stem}",
                               anchor_source=None, report_path=f"runs/{f.stem}/r.json", sources=index,
                               trace_scope=SCOPE))
    return out


def report_of(artifacts: list[SignedArtifact]) -> ClusterReport:
    clusters = group(artifacts)
    counts = {s: sum(m.status is s for c in clusters for m in c.members) for s in MemberStatus}
    return ClusterReport.model_validate(dict(
        schema_version=1, provenance={"kind": "analysis", "note": "gate rule test"}, run_id="r1", commit_sha=None,
        created_at_utc="2026-12-10T00:00:00Z", scanned_artifacts=len(artifacts), total_artifacts=len(artifacts),
        localized_count=counts[MemberStatus.LOCALIZED], unlocalized_count=counts[MemberStatus.UNLOCALIZED],
        compile_error_count=counts[MemberStatus.COMPILE_ERROR], timeout_count=counts[MemberStatus.TIMEOUT],
        clusters=[c.model_dump(mode="json") for c in clusters],
    ))


def truth_of(artifacts: list[SignedArtifact], *, bug: Callable[[str], str] | None = None,
             unlocalized: set[str] = frozenset()) -> dict[str, Any]:  # type: ignore[assignment]
    rows = []
    for a in artifacts:
        name = a.member.test_name
        rows.append({"path": a.member.artifact_path, "failing": True, "variant": "mutant",
                     "localized": name not in unlocalized,
                     "bug": bug(name) if bug else name.split("__")[0]})
    return {"suite": "waveroot-regression-suite", "artifacts": rows}


def fifo(n: int) -> list[str]:
    return sorted(p.stem for p in REAL.glob("case_01_fifo_wrap__*.json"))[:n]


def codes(result: Any) -> list[str]:
    return sorted(v.split()[0] for v in result.violations)


def test_the_development_set_passes_with_its_same_register_fifo_split() -> None:
    """41 runs, 4 bugs, FIFO split 5/4 across lines 38 and 40 of `wptr`: allowed (C4)."""
    a = signed()
    report = report_of(a)
    assert len(report.clusters) == 5
    result = check(report, truth_of(a))
    assert result.violations == [] and result.track_b_findings == {}


def test_a_split_across_two_registers_fails() -> None:
    a = signed()
    merged = {"case_02_axi_skid": "one", "case_03_mac_overflow": "one"}
    result = check(report_of(a), truth_of(a, bug=lambda n: merged.get(n.split("__")[0], n.split("__")[0])))
    assert any(v.startswith("C4 one: split across two registers") for v in result.violations)


def test_more_than_two_clusters_fails() -> None:
    a = signed()
    merged = {"case_01_fifo_wrap": "one", "case_02_axi_skid": "one"}
    result = check(report_of(a), truth_of(a, bug=lambda n: merged.get(n.split("__")[0], n.split("__")[0])))
    assert "C4 one: localized runs in 3 root_cause clusters (1-2 allowed)" in result.violations


def test_one_truncated_run_is_a_recorded_track_b_finding_not_a_failure() -> None:
    run = fifo(1)[0]
    a = signed(truncate={run})
    result = check(report_of(a), truth_of(a, unlocalized={run}))
    assert result.violations == []
    assert result.track_b_findings == {"case_01_fifo_wrap": ["fail:truncated"]}


@pytest.mark.parametrize(("runs", "expected"), [(2, ["T2"]), (1, [])])
def test_systemic_track_b_loss_fails(runs: int, expected: list[str]) -> None:
    lost = set(fifo(runs))
    a = signed(truncate=lost)
    assert codes(check(report_of(a), truth_of(a, unlocalized=lost))) == expected


def runs_of(case: str, n: int) -> list[str]:
    return sorted(p.stem for p in REAL.glob(f"{case}__*.json"))[:n]


def test_the_caps_scale_with_the_suite() -> None:
    """T2 (ruled Dec 10 after #112): one per five failing runs per bug, one
    per ten across the suite, never below 1 and 2."""
    assert [max_unlocalized_per_bug(n) for n in (3, 5, 9, 10, 12)] == [1, 1, 1, 2, 2]
    assert [max_unlocalized_total(n) for n in (19, 29, 32, 41)] == [2, 2, 3, 4]


@pytest.mark.parametrize(("runs", "expected"), [(2, []), (3, ["T2"])])
def test_a_bigger_bug_tolerates_more(runs: int, expected: list[str]) -> None:
    """The AXI bug has 12 failing runs, so its cap is 2."""
    lost = set(runs_of("case_02_axi_skid", runs))
    a = signed(truncate=lost)
    assert codes(check(report_of(a), truth_of(a, unlocalized=lost))) == expected


def test_a_suite_wide_loss_above_the_cap_fails() -> None:
    """41 failing runs: suite cap 4. Five lost, none over its bug's cap."""
    lost = {*runs_of("case_01_fifo_wrap", 1), *runs_of("case_02_axi_skid", 2),
            *runs_of("case_03_mac_overflow", 1), *runs_of("case_04_alu_xprop", 1)}
    a = signed(truncate=lost)
    assert codes(check(report_of(a), truth_of(a, unlocalized=lost))) == ["T2"]


def test_a_localized_run_lost_to_a_fallback_bucket_fails() -> None:
    """Class (b): Track B localized it (truth), but the report has it in a
    fallback bucket. That is a clustering loss, capped at 0."""
    run = fifo(1)[0]
    a = signed(truncate={run})  # the report loses it; the truth still says localized
    result = check(report_of(a), truth_of(a))
    assert [v for v in result.violations if v.startswith("C1")] == [
        f"C1 case_01_fifo_wrap: localized runs not in a root_cause cluster: ['runs/{run}']"
    ]


def test_an_unlocalized_run_in_a_root_cause_cluster_fails() -> None:
    run = fifo(1)[0]
    a = signed()
    assert "C2" in codes(check(report_of(a), truth_of(a, unlocalized={run})))


def test_a_bug_needs_localized_runs() -> None:
    lost = set(fifo(9)[1:])  # 8 of 9 FIFO runs unlocalized, 1 localized
    a = signed(truncate=lost)
    result = check(report_of(a), truth_of(a, unlocalized=lost))
    assert "C3 case_01_fifo_wrap: 1 localized run(s), at least 2 required" in result.violations


def test_the_largest_cluster_must_hold_half_of_the_localized_runs() -> None:
    lost = set(fifo(9)[:6])  # 6 of 9 localized runs lost from the report: 3 of 9 left
    a = signed(truncate=lost)
    result = check(report_of(a), truth_of(a))
    assert "C1" in codes(result) and any(v.startswith("C5 case_01_fifo_wrap") for v in result.violations)
