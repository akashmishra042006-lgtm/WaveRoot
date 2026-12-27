"""Phase 3 regression suite generator (benchmarks/regression_suite/generate.py).

The unit tests check the schedules (deterministic, accepted by the reference
model, independent of the held-out set) and the copied case. The integration
test runs one real schedule per variant through the analysis path.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from benchmarks.common.cases import CASES
from benchmarks.held_out import generate as held_out
from benchmarks.regression_suite import generate as suite
from src.app.service import load_manifest, resolve_inside


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.case_id)
def test_schedules_are_deterministic_and_accepted_by_the_reference(case) -> None:  # type: ignore[no-untyped-def]
    first = [suite.generate_schedule(case, i) for i in (1, 2, 3)]
    again = [suite.generate_schedule(case, i) for i in (1, 2, 3)]
    assert first == again
    assert len({s.text for s in first}) == 3
    for schedule in first:
        assert suite._accepted_by_reference(case, schedule.text)
        rows = [line for line in schedule.text.splitlines() if not line.startswith("#")]
        assert len(rows) == suite.LENGTH + suite.DRAIN
        assert len(rows[0].split()) == 1 + len(case.golden.COLUMNS)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.case_id)
def test_schedules_are_not_the_held_out_set(case) -> None:  # type: ignore[no-untyped-def]
    """Part 1's merge rules were designed on held-out 01-08 (#91); the suite must not reuse them."""
    held = {held_out.generate_case(case, i)[0].split("\n", 2)[2] for i in range(1, len(held_out.PROFILES[case.case_id]) + 1)}
    held_profiles = set(held_out.PROFILES[case.case_id])
    for i in range(1, suite.DEFAULT_SEEDS + 1):
        schedule = suite.generate_schedule(case, i)
        body = schedule.text.split("\n", 4)[4]
        assert all(body not in h for h in held)
        assert schedule.profile not in held_profiles


def test_written_case_is_a_valid_manifest_with_only_suite_schedules(tmp_path: Path) -> None:
    case = CASES[0]
    schedules = [suite.generate_schedule(case, i) for i in (1, 2)]
    path = suite.write_case(case, schedules, tmp_path)
    manifest = load_manifest(path)
    assert set(manifest.schedules) == {"rs_01", "rs_02"}
    for name, stim in manifest.schedules.items():
        assert resolve_inside(manifest.directory, stim).read_text() == schedules[int(name[-2:]) - 1].text
    # RTL paths are relative to the copied case, as in the original (decision 13).
    data = json.loads(path.read_text())
    assert data["analysis_inputs"]["rtl"] == ["rtl/mutant/fifo.sv"]
    assert (path.parent / "rtl" / "mutant" / "fifo.sv").read_bytes() == case.rtl("mutant").read_bytes()
    assert "documented_first_failure" not in data
    # Rewriting replaces the copy rather than mixing old and new schedules.
    path = suite.write_case(case, schedules[:1], tmp_path)
    assert set(load_manifest(path).schedules) == {"rs_01"}
    assert not (path.parent / "stim" / "rs_02.stim").exists()


def test_summary_counts_ground_truth_by_construction() -> None:
    def artifact(case: str, variant: str, status: str, localized: bool) -> dict[str, object]:
        failing = status != "pass"
        return {"case_id": case, "variant": variant, "status": status, "failing": failing, "localized": localized,
                "bug": case if failing and variant == "mutant" else None,
                "false_positive": failing and variant == "correct"}

    counts = suite.summarize([
        artifact("a", "mutant", "fail", True), artifact("a", "correct", "pass", False),
        artifact("b", "mutant", "pass", False), artifact("b", "correct", "fail", False),
        artifact("c", "mutant", "error", False),
    ])
    assert counts["scanned"] == 5 and counts["failing"] == 3
    assert counts["failing_with_bug"] == 2 and counts["localized"] == 1
    assert counts["false_positives"] == 1 and counts["errors"] == 1
    assert counts["expected_root_causes"] == 2  # a and c; b's mutant was not detected
    assert counts["by_case"]["b"] == {"mutant_runs": 1, "mutant_failing": 0, "localized": 0}


def test_failure_target_is_measured_against_24_total_and_5_per_bug() -> None:
    def counts(per_case: dict[str, int]) -> dict[str, object]:
        return {"failing_with_bug": sum(per_case.values()),
                "by_case": {c: {"mutant_runs": 10, "mutant_failing": n, "localized": n} for c, n in per_case.items()}}

    # The first 6-seed run (#96): 19 failing, MAC at 3.
    first = suite.target_status(counts({"fifo": 5, "axi": 5, "mac": 3, "alu": 6}), full_suite=True)
    assert not first["met"] and first["bugs_below_floor"] == ["mac"]
    # Every bug at the floor but 20 in total: the total still misses.
    assert not suite.target_status(counts({"a": 5, "b": 5, "c": 5, "d": 5}), full_suite=True)["met"]
    assert suite.target_status(counts({"a": 5, "b": 9, "c": 5, "d": 5}), full_suite=True)["met"]
    # A --cases subset is held to the per-bug floor only.
    subset = suite.target_status(counts({"a": 5}), full_suite=False)
    assert subset["met"] and subset["min_failing"] is None
    assert suite.DEFAULT_SEEDS == 10


def test_localized_follows_spec_18_1_2() -> None:
    """Ranked suspects count only from an untruncated report."""
    from types import SimpleNamespace

    assert suite.is_localized(SimpleNamespace(suspects=[object()], truncated=False))
    assert not suite.is_localized(SimpleNamespace(suspects=[object()], truncated=True))
    assert not suite.is_localized(SimpleNamespace(suspects=[], truncated=False))
    assert not suite.is_localized(None)


def test_work_directory_must_be_outside_the_artifacts(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        suite.main(["--out", str(tmp_path), "--work", str(tmp_path / "work"), "--seeds", "1"])


@pytest.mark.integration
def test_one_schedule_through_the_real_analysis_path(tmp_path: Path) -> None:
    case = CASES[0]
    if shutil.which(case.simulator) is None:
        pytest.fail(f"{case.simulator} is required (hard gate, not a skip)")
    out = tmp_path / "suite"
    assert suite.main(["--out", str(out), "--seeds", "1", "--cases", case.case_id]) == 0
    reports = sorted(p.relative_to(out).as_posix() for p in out.rglob("report.json"))
    assert reports == [f"runs/{case.case_id}/rs_01/correct/report.json", f"runs/{case.case_id}/rs_01/mutant/report.json"]
    assert (tmp_path / "suite.work").is_dir()
    truth = json.loads((out / "expected_clusters.json").read_text())
    assert truth["counts"]["scanned"] == 2
    by_variant = {a["variant"]: a for a in truth["artifacts"]}
    for variant, artifact in by_variant.items():
        record = json.loads((out / artifact["path"]).read_text())
        assert record["record"] == "waveroot-track-c-run" and record["variant"] == variant
        assert record["status"] == artifact["status"]
        assert record["fixture_mode"] is False  # real analysis, never fixture causal data
    # Detection is measured, so only the bookkeeping is asserted.
    mutant = by_variant["mutant"]
    assert mutant["bug"] == (case.case_id if mutant["failing"] else None)
    assert by_variant["correct"]["bug"] is None


def test_v1_seeds_stay_as_graded() -> None:
    """v1's schedules were graded with these seeds; they must never change."""
    seeds = {(c, n): suite.base_seed("regression_suite/v1", c, n) for c in (k.case_id for k in CASES) for n in range(1, 100)}
    for (case_id, n), seed in seeds.items():
        assert seed == int.from_bytes(f"regression_suite/v1/{case_id}/{n}".encode(), "big") % 2**32
    assert seeds["case_01_fifo_wrap", 1] == 1634742065


def test_another_suite_draws_other_schedules(monkeypatch: pytest.MonkeyPatch) -> None:
    def rows(namespace: str) -> set[tuple[str, str]]:
        monkeypatch.setattr(suite, "NAMESPACE", namespace)
        drawn = [suite.generate_schedule(c, n) for c in CASES for n in (1, 2)]
        return {(s.case_id, "\n".join(x for x in s.text.splitlines() if not x.startswith("#"))) for s in drawn}

    v1, v2 = rows("regression_suite/v1"), rows("regression_suite/v2")
    assert len(v2) == 2 * len(CASES)
    assert not v1 & v2


def test_no_two_schedules_of_a_new_suite_share_a_seed_range() -> None:
    """v1's seeds for n and n+1 are neighbours, so a rejected draw can repeat the next schedule."""
    for case_id in (c.case_id for c in CASES):
        seeds = sorted(suite.base_seed("regression_suite/v2", case_id, n) for n in range(1, 100))
        assert min(b - a for a, b in zip(seeds, seeds[1:])) >= suite.MAX_ATTEMPTS
