"""Grading a ClusterReport against the regression suite's ground truth
(benchmarks/regression_suite/grade.py).

The scoring tests use hand-built placements; the loading test uses the
hand-authored mock ClusterReport (tests/fixtures/cluster), which is a contract
fixture, not analysis output.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchmarks.regression_suite import grade as g

MOCK = Path(__file__).parents[1] / "fixtures" / "cluster" / "mock_cluster_report.json"
RC, TO, UN = "root_cause", "timeout", "unlocalized"


def placed(**clusters: tuple[str, list[str]]) -> dict[str, g.Placement]:
    """``cluster_id=(kind, [paths])`` -> placements."""
    return {path: g.Placement(cid, kind) for cid, (kind, paths) in clusters.items() for path in paths}


# -- adjusted Rand index -------------------------------------------------------


def test_ari_known_values() -> None:
    assert g.adjusted_rand_index(list("aabb"), list("xxyy")) == 1.0  # same partition, other names
    assert g.adjusted_rand_index(list("aabb"), list("xyxy")) == pytest.approx(-0.5)
    # sklearn's documented example: [0,0,1,1] vs [0,0,1,2] -> 0.5714...
    assert g.adjusted_rand_index(list("aabb"), list("aabc")) == pytest.approx(4 / 7)
    assert g.adjusted_rand_index(list("aaaa"), list("xxxx")) == 1.0
    assert g.adjusted_rand_index(list("abcd"), list("wxyz")) == 1.0
    assert g.adjusted_rand_index(list("aaaa"), list("wxyz")) == 0.0
    assert g.adjusted_rand_index(["a"], ["x"]) is None
    with pytest.raises(ValueError):
        g.adjusted_rand_index(["a"], ["x", "y"])


# -- scoring -------------------------------------------------------------------

TRUTH = {
    "f1": "fifo", "f2": "fifo", "f3": "fifo",
    "s1": "skid", "s2": "skid",
    "fp": "false_positive:fp",
}


def test_perfect_clustering() -> None:
    result = g.grade(placed(A=(RC, ["f1", "f2", "f3"]), B=(RC, ["s1", "s2"]), C=(RC, ["fp"])), TRUTH)
    assert (result.ari_all, result.ari_root_cause) == (1.0, 1.0)
    assert not result.false_merges and not result.split_bugs and not result.false_positives_in_bug_clusters
    assert (result.scored, result.clusters, result.expected_root_causes) == (6, 3, 2)


def test_false_merge_and_false_positive_in_a_bug_cluster() -> None:
    result = g.grade(placed(A=(RC, ["f1", "f2", "f3", "s1", "s2", "fp"])), TRUTH)
    assert result.false_merges == [{"cluster": "A", "truth_groups": ["false_positive:fp", "fifo", "skid"]}]
    assert result.false_positives_in_bug_clusters == ["fp"]
    assert result.ari_all == 0.0


def test_split_bug() -> None:
    result = g.grade(placed(A=(RC, ["f1", "f2"]), A2=(RC, ["f3"]), B=(RC, ["s1", "s2"]), C=(RC, ["fp"])), TRUTH)
    assert result.split_bugs == [{"bug": "fifo", "clusters": ["A", "A2"]}]
    assert not result.false_merges
    assert result.ari_all is not None and 0 < result.ari_all < 1


def test_fallback_buckets_are_counted_per_bug_not_as_merges() -> None:
    result = g.grade(placed(A=(RC, ["f1", "f2"]), T=(TO, ["f3", "s1"]), U=(UN, ["s2", "fp"])), TRUTH)
    assert not result.false_merges  # mixing in a fallback bucket is not a root-cause merge
    assert result.unlocalized_by_bug == {"fifo": 1, "skid": 2}
    assert result.ari_root_cause == 1.0  # only f1 and f2 are root-cause members
    assert result.ari_all is not None and result.ari_all < 1  # the buckets do mix bugs
    assert result.root_cause_clusters == 1


def test_coverage_is_reported_and_scores_use_the_overlap() -> None:
    result = g.grade(placed(A=(RC, ["f1", "f2", "stray"]), B=(RC, ["s1", "s2"])), TRUTH)
    assert result.missing == ["f3", "fp"]
    assert result.unexpected == ["stray"]
    assert result.scored == 4 and result.ari_all == 1.0


# -- truth and report files ----------------------------------------------------


def truth_file(tmp_path: Path, artifacts: list[dict[str, object]]) -> Path:
    path = tmp_path / "expected_clusters.json"
    path.write_text(json.dumps({"suite": "waveroot-regression-suite", "artifacts": artifacts}))
    return path


def artifact(path: str, *, failing: bool, bug: str | None = None, fp: bool = False) -> dict[str, object]:
    return {"path": path, "failing": failing, "bug": bug, "false_positive": fp}


def test_truth_labels_skip_passing_runs_and_isolate_false_positives(tmp_path: Path) -> None:
    truth = json.loads(truth_file(tmp_path, [
        artifact("a", failing=True, bug="fifo"), artifact("b", failing=False),
        artifact("c", failing=True, fp=True),
    ]).read_text())
    assert g.truth_labels(truth) == {"a": "fifo", "c": "false_positive:c"}
    truth["artifacts"].append(artifact("d", failing=True))
    with pytest.raises(g.GradeInputError, match="neither a bug nor false_positive"):
        g.truth_labels(truth)


def test_grades_the_mock_report_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The mock report's 12 members: 7 FIFO, 3 skid (one fuzzy-merged), 2 timeouts."""
    report = json.loads(MOCK.read_text())
    artifacts = []
    for cluster in report["clusters"]:
        for member in cluster["members"]:
            bug = member["artifact_path"].split("/")[0]
            artifacts.append(artifact(member["artifact_path"], failing=True, bug=bug))
    truth = truth_file(tmp_path, artifacts)
    assert g.main([str(MOCK), str(truth), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["scored_members"] == 12 and data["ari_root_cause"] == 1.0
    assert data["false_merges"] == [] and data["split_bugs"] == []  # the fuzzy merge stays one cluster
    assert data["unlocalized_by_bug"] == {"case_01_fifo_wrap": 1, "case_02_axi_skid": 1}
    assert g.main([str(MOCK), str(truth)]) == 0
    assert "ARI, root-cause only  1.000" in capsys.readouterr().out


def test_invalid_inputs_exit_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    truth = truth_file(tmp_path, [])
    bad = tmp_path / "report.json"
    bad.write_text("{}")
    assert g.main([str(bad), str(truth)]) == 2
    assert "not a valid ClusterReport" in capsys.readouterr().err
    other = tmp_path / "other.json"
    other.write_text(json.dumps({"artifacts": []}))
    assert g.main([str(MOCK), str(other)]) == 2
    assert "not a regression-suite" in capsys.readouterr().err
