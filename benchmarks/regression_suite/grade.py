"""Grade a ``ClusterReport`` (spec §18) against the suite's ground truth.

    uv run python -m benchmarks.regression_suite.grade REPORT.json DIR/expected_clusters.json [--json]

Reads the cluster report written for a regression-suite directory (member
``artifact_path`` values relative to that directory) and the suite's
``expected_clusters.json``, and reports, as found:

* **Coverage.** Failing artifacts the report is missing, and report members the
  suite did not record as failing. Either one means the report is not of this suite
  run, or discovery is wrong. The scores below use only failing artifacts that
  appear in both.
* **Adjusted Rand index** (ARI) between the report's clusters and the true bugs,
  over every scored member (fallback buckets count as clusters), and over the
  members of ``root_cause`` clusters only. A false positive is its own truth
  group, because it has no bug.
* **False merges.** A ``root_cause`` cluster holding more than one truth group.
  Fallback buckets (``unlocalized`` / ``compile_error`` / ``timeout``) are not
  root causes, so mixing there is reported per bug, not as a merge.
* **Split bugs.** A bug whose ``root_cause`` members fall in more than one
  cluster.
* **Unlocalized members per bug.** Failing runs of a bug that landed in a fallback
  bucket. They do not count as split or merged; they are counted separately.

Nothing is asserted: a grade is a measurement. Exit 0 when grading ran, 2 for
an unreadable or invalid report or truth file.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from math import comb
from pathlib import Path

ROOT_CAUSE = "root_cause"


@dataclass(frozen=True)
class Placement:
    """Where the report put one member."""

    cluster: str  # the cluster's own signature_id
    kind: str  # the cluster's signature kind


@dataclass
class Grade:
    scored: int
    missing: list[str] = field(default_factory=list)
    unexpected: list[str] = field(default_factory=list)
    ari_all: float | None = None
    ari_root_cause: float | None = None
    false_merges: list[dict[str, object]] = field(default_factory=list)
    split_bugs: list[dict[str, object]] = field(default_factory=list)
    unlocalized_by_bug: dict[str, int] = field(default_factory=dict)
    false_positives_in_bug_clusters: list[str] = field(default_factory=list)
    clusters: int = 0
    root_cause_clusters: int = 0
    expected_root_causes: int = 0

    def to_json(self) -> dict[str, object]:
        return {
            "scored_members": self.scored,
            "missing_failing_artifacts": self.missing,
            "members_not_failing_in_truth": self.unexpected,
            "ari_all": self.ari_all,
            "ari_root_cause": self.ari_root_cause,
            "false_merges": self.false_merges,
            "split_bugs": self.split_bugs,
            "unlocalized_by_bug": self.unlocalized_by_bug,
            "false_positives_in_bug_clusters": self.false_positives_in_bug_clusters,
            "clusters": self.clusters,
            "root_cause_clusters": self.root_cause_clusters,
            "expected_root_causes": self.expected_root_causes,
        }


class GradeInputError(ValueError):
    """The report or the truth file cannot be graded."""


def adjusted_rand_index(labels_a: Sequence[str], labels_b: Sequence[str]) -> float | None:
    """Hubert-Arabie ARI of two labelings of the same items; None for fewer than 2 items.

    When both labelings are a single group, or both put every item alone, the
    expected index equals the maximum; identical partitions then score 1.0.
    """
    if len(labels_a) != len(labels_b):
        raise ValueError("labelings differ in length")
    n = len(labels_a)
    if n < 2:
        return None
    pairs = sum(comb(c, 2) for c in Counter(zip(labels_a, labels_b, strict=True)).values())
    a = sum(comb(c, 2) for c in Counter(labels_a).values())
    b = sum(comb(c, 2) for c in Counter(labels_b).values())
    expected = a * b / comb(n, 2)
    maximum = (a + b) / 2
    if maximum == expected:
        return 1.0 if pairs == expected else 0.0
    return (pairs - expected) / (maximum - expected)


def truth_labels(truth: Mapping[str, object]) -> dict[str, str]:
    """``artifact path -> truth group`` for every failing artifact in ``expected_clusters.json``."""
    artifacts = truth.get("artifacts")
    if not isinstance(artifacts, list):
        raise GradeInputError("expected_clusters.json has no artifacts list")
    labels: dict[str, str] = {}
    for entry in artifacts:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise GradeInputError("an artifact entry has no path")
        if not entry.get("failing"):
            continue
        bug = entry.get("bug")
        if isinstance(bug, str):
            labels[entry["path"]] = bug
        elif entry.get("false_positive"):
            labels[entry["path"]] = f"false_positive:{entry['path']}"
        else:
            raise GradeInputError(f"{entry['path']}: failing with neither a bug nor false_positive")
    return labels


def placements(report: object) -> dict[str, Placement]:
    """``artifact path -> Placement`` from a validated ``ClusterReport``."""
    out: dict[str, Placement] = {}
    for cluster in report.clusters:  # type: ignore[attr-defined]
        signature = cluster.signature
        for member in cluster.members:
            out[str(member.artifact_path)] = Placement(str(signature.signature_id), str(signature.kind.value))
    return out


def grade(placed: Mapping[str, Placement], truth: Mapping[str, str]) -> Grade:
    """Score ``placed`` (the report) against ``truth`` (failing artifacts only)."""
    scored = sorted(set(placed) & set(truth))
    result = Grade(
        scored=len(scored),
        missing=sorted(set(truth) - set(placed)),
        unexpected=sorted(set(placed) - set(truth)),
        clusters=len({p.cluster for p in placed.values()}),
        root_cause_clusters=len({p.cluster for p in placed.values() if p.kind == ROOT_CAUSE}),
        expected_root_causes=len({label for label in truth.values() if not label.startswith("false_positive:")}),
    )
    result.ari_all = adjusted_rand_index([truth[p] for p in scored], [placed[p].cluster for p in scored])
    rooted = [p for p in scored if placed[p].kind == ROOT_CAUSE]
    result.ari_root_cause = adjusted_rand_index([truth[p] for p in rooted], [placed[p].cluster for p in rooted])

    groups_by_cluster: dict[str, set[str]] = defaultdict(set)
    clusters_by_bug: dict[str, set[str]] = defaultdict(set)
    for path in rooted:
        groups_by_cluster[placed[path].cluster].add(truth[path])
        clusters_by_bug[truth[path]].add(placed[path].cluster)
    for cluster, groups in sorted(groups_by_cluster.items()):
        bugs = {g for g in groups if not g.startswith("false_positive:")}
        positives = sorted(g.removeprefix("false_positive:") for g in groups if g.startswith("false_positive:"))
        if len(groups) > 1:
            result.false_merges.append({"cluster": cluster, "truth_groups": sorted(groups)})
        if bugs and positives:
            result.false_positives_in_bug_clusters += positives
    for bug, clusters in sorted(clusters_by_bug.items()):
        if len(clusters) > 1 and not bug.startswith("false_positive:"):
            result.split_bugs.append({"bug": bug, "clusters": sorted(clusters)})
    for path in scored:
        label = truth[path]
        if placed[path].kind != ROOT_CAUSE and not label.startswith("false_positive:"):
            result.unlocalized_by_bug[label] = result.unlocalized_by_bug.get(label, 0) + 1
    return result


def load(report_path: Path, truth_path: Path) -> tuple[dict[str, Placement], dict[str, str]]:
    from src.cluster.contracts import ClusterReport

    try:
        report = ClusterReport.model_validate_json(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise GradeInputError(f"{report_path}: not a valid ClusterReport: {error}") from None
    try:
        truth = json.loads(truth_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise GradeInputError(f"{truth_path}: {error}") from None
    if not isinstance(truth, dict) or truth.get("suite") != "waveroot-regression-suite":
        raise GradeInputError(f"{truth_path} is not a regression-suite expected_clusters.json")
    return placements(report), truth_labels(truth)


def render(result: Grade) -> str:
    def score(value: float | None) -> str:
        return "n/a (fewer than 2 members)" if value is None else f"{value:.3f}"

    lines = [
        f"scored members        {result.scored}",
        f"clusters              {result.clusters} ({result.root_cause_clusters} root cause); "
        f"expected root causes {result.expected_root_causes}",
        f"ARI, all members      {score(result.ari_all)}",
        f"ARI, root-cause only  {score(result.ari_root_cause)}",
        f"false merges          {len(result.false_merges)}",
        f"split bugs            {len(result.split_bugs)}",
        f"false positives in a bug's cluster  {len(result.false_positives_in_bug_clusters)}",
    ]
    for merge in result.false_merges:
        lines.append(f"  merge  {merge['cluster']}: {', '.join(merge['truth_groups'])}")  # type: ignore[arg-type]
    for split in result.split_bugs:
        lines.append(f"  split  {split['bug']}: {', '.join(split['clusters'])}")  # type: ignore[arg-type]
    for bug, count in sorted(result.unlocalized_by_bug.items()):
        lines.append(f"  unlocalized  {bug}: {count} member(s) in fallback buckets")
    if result.missing:
        lines.append(f"missing failing artifacts ({len(result.missing)}): " + ", ".join(result.missing))
    if result.unexpected:
        lines.append(f"members not failing in the suite ({len(result.unexpected)}): " + ", ".join(result.unexpected))
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("report", type=Path, help="a ClusterReport JSON for the suite directory")
    parser.add_argument("truth", type=Path, help="the suite's expected_clusters.json")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        placed, truth = load(args.report, args.truth)
    except GradeInputError as error:
        print(f"grade: {error}", file=sys.stderr)
        return 2
    result = grade(placed, truth)
    sys.stdout.write(json.dumps(result.to_json(), indent=2) + "\n" if args.json else render(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
