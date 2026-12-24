"""The Phase 3 clustering criterion (docs/phase3_gate.md, decision D1 and the
cap ruling), fixed before the regression suite's first clustering run.

``check(report, truth)`` returns the violations (each fails the gate) and the
per-bug Track B findings (recorded, not failing). It reads only the
``ClusterReport`` and the suite's ``expected_clusters.json``, so
``tests/test_p3_gate_rules.py`` tests it on synthetic inputs without the suite.

For each bug, ``L`` is its failing runs that the truth file marks ``localized``
(spec §18.1.2: a complete, untruncated fail report with ranked suspects), and
``U`` the rest.

- **Clustering, hard (Part 1/Part 2):**
  - C1. every run in ``L`` is a member of a ``root_cause`` cluster: no
    localized run is lost to a fallback bucket;
  - C2. every run in ``U`` is in a fallback bucket, never a ``root_cause``
    cluster (a truncated slice is not a root cause, P1-T3);
  - C3. ``L`` is not vacuous: at least 1 run, and at least 2 when the bug has
    3 or more failing runs;
  - C4. ``L`` falls in 1 or 2 ``root_cause`` clusters, and 2 only when they
    drive the same register (``related_by_driver``);
  - C5. the largest of those clusters holds at least half of ``L``.
- **Track B localization on fresh seeds (gate item G7):**
  - T1. the expectation is ``|U| == 0`` per bug, as on the development set
    (41/41 localized). Any ``U`` is recorded as a Track B finding, with its
    fallback keys;
  - T2. a hard failure only when the loss is systemic. The caps scale with
    the suite (ruled Dec 10, after #112 raised it to 10 seeds), so a healthy
    for 32 failing runs and independent 2% losses, the example allocations
    documented in the gate fail about 1.5–4.1% of the time, depending on
    how the failing runs split across bugs:
    at most ``max(1, n_bug // 5)`` per bug, where ``n_bug`` is the bug's
    failing runs, and at most ``max(2, failing // 10)`` across the suite.

Coverage, false merges and false positives are checked by ``grade.py``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field

from src.cluster.contracts import ClusterReport, SignatureKind
from src.cluster.grouper import related_by_driver

MIN_UNLOCALIZED_PER_BUG = 1
MIN_UNLOCALIZED_TOTAL = 2


def max_unlocalized_per_bug(failing_runs: int) -> int:
    """T2's per-bug cap: one unlocalized run per five failing runs, at least 1."""
    return max(MIN_UNLOCALIZED_PER_BUG, failing_runs // 5)


def max_unlocalized_total(failing_runs: int) -> int:
    """T2's suite-wide cap: one per ten failing runs, at least 2."""
    return max(MIN_UNLOCALIZED_TOTAL, failing_runs // 10)


@dataclass
class GateResult:
    violations: list[str] = field(default_factory=list)
    track_b_findings: dict[str, list[str]] = field(default_factory=dict)  # bug -> fallback keys of U


def check(report: ClusterReport, truth: Mapping[str, object]) -> GateResult:
    result = GateResult()
    artifacts = truth.get("artifacts")
    assert isinstance(artifacts, list), "expected_clusters.json has no artifacts list"

    where: dict[str, tuple[str, SignatureKind, str | None]] = {}  # path -> (cluster id, kind, fallback key)
    for cluster in report.clusters:
        sig = cluster.signature
        for member in cluster.members:
            where[member.artifact_path] = (sig.signature_id, sig.kind, sig.fallback_key)
    related = related_by_driver(report.clusters)

    localized: dict[str, list[str]] = defaultdict(list)
    unlocalized: dict[str, list[str]] = defaultdict(list)
    for entry in artifacts:
        if isinstance(entry, dict) and entry.get("failing") and isinstance(entry.get("bug"), str):
            (localized if entry.get("localized") else unlocalized)[entry["bug"]].append(str(entry["path"]))

    for bug in sorted(set(localized) | set(unlocalized)):
        runs_l, runs_u = localized[bug], unlocalized[bug]
        lost = [p for p in runs_l if p not in where or where[p][1] is not SignatureKind.ROOT_CAUSE]
        if lost:
            result.violations.append(f"C1 {bug}: localized runs not in a root_cause cluster: {lost}")
        promoted = [p for p in runs_u if p in where and where[p][1] is SignatureKind.ROOT_CAUSE]
        if promoted:
            result.violations.append(f"C2 {bug}: unlocalized runs in a root_cause cluster: {promoted}")
        floor = 2 if len(runs_l) + len(runs_u) >= 3 else 1
        if len(runs_l) < floor:
            result.violations.append(f"C3 {bug}: {len(runs_l)} localized run(s), at least {floor} required")
        sizes: dict[str, int] = defaultdict(int)
        for p in runs_l:
            if p in where and where[p][1] is SignatureKind.ROOT_CAUSE:
                sizes[where[p][0]] += 1
        if not 1 <= len(sizes) <= 2:
            result.violations.append(f"C4 {bug}: localized runs in {len(sizes)} root_cause clusters (1-2 allowed)")
        elif len(sizes) == 2:
            a, b = sorted(sizes)
            if b not in related.get(a, ()):
                result.violations.append(f"C4 {bug}: split across two registers ({a}, {b})")
        if sizes and runs_l and 2 * max(sizes.values()) < len(runs_l):
            result.violations.append(f"C5 {bug}: largest cluster holds {max(sizes.values())} of {len(runs_l)}")
        if runs_u:
            result.track_b_findings[bug] = sorted(str(where[p][2]) if p in where else "missing" for p in runs_u)
        cap = max_unlocalized_per_bug(len(runs_l) + len(runs_u))
        if len(runs_u) > cap:
            result.violations.append(f"T2 {bug}: {len(runs_u)} unlocalized runs (Track B), more than {cap}")
    total = sum(len(v) for v in unlocalized.values())
    failing = total + sum(len(v) for v in localized.values())
    if total > max_unlocalized_total(failing):
        result.violations.append(f"T2 suite: {total} unlocalized runs (Track B), more than "
                                 f"{max_unlocalized_total(failing)}")
    return result
