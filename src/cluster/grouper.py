"""Group signed artifacts into ``FailureCluster``s (spec §18.3).

1. **Exact pass.** Artifacts with the same ``signature_id`` form one group.
2. **Near-duplicate pass.** ``root_cause`` groups are visited by size
   (descending), then id. A group joins the first earlier *primary* group that
   either

   * drives the same register (``merge_same_driver``, **default off**): equal
     ``rtl_file``, ``module_name``, ``signal_stem`` and ``archetype``, differing
     only in line span or predicates; or
   * has a representative whose top-5 suspect set has Jaccard similarity at
     least ``fuzzy_threshold`` (default 0.80; ``None`` disables) with the
     primary's representative.

   Otherwise it becomes a primary. Merges compare only against primaries (no
   chaining), and fallback buckets are never merged. Merged members keep their
   own ``signature_id`` and the cluster lists them in ``merged_signature_ids``.

   Why the same-driver rule exists, and why it is off by default: Track B's
   rank-1 line for one bug varies by seed. On ``case_01_fifo_wrap`` (bug at
   ``fifo.sv:38``), 4 of 9 failing schedules rank the sibling
   ``wptr <= wptr + 1`` (line 40) first (Jaccard 0.67 with the rest), so one
   bug becomes two clusters; the rule joins them (ARI 0.0 -> 1.0). But with a
   second, real bug at line 40, the rule grows the mixed cluster from 12 to 17
   runs and points its representative at the wrong bug (ARI 0.195 -> 0.019;
   ``docs/plan_p3_part1.md``, P1-T1). Splitting is the safer error, so the rule
   is opt-in and :func:`related_by_driver` lets displays link such clusters
   without merging them.
3. **Representative.** Within the primary's own-signature members: not
   truncated first, then the smallest causal graph (nodes plus edges), then
   ``(test_name, artifact_path)``.

Clusters come out with ``drift_status = unknown``; Part 2's store sets drift.
The result does not depend on input order.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final

from src.cluster.contracts import DriftStatus, FailureCluster, SignatureKind
from src.cluster.signature import SignedArtifact

DEFAULT_FUZZY_THRESHOLD: Final = 0.80

__all__ = ["DEFAULT_FUZZY_THRESHOLD", "group", "jaccard", "related_by_driver"]


def jaccard(a: frozenset[tuple[str, int]], b: frozenset[tuple[str, int]]) -> float:
    """Jaccard similarity; two empty sets are not similar (0.0)."""
    union = a | b
    return len(a & b) / len(union) if union else 0.0


@dataclass
class _Group:
    signature_id: str
    artifacts: list[SignedArtifact]
    merged: list[SignedArtifact] = field(default_factory=list)

    @property
    def kind(self) -> SignatureKind:
        return self.artifacts[0].signature.kind

    def representative(self) -> SignedArtifact:
        return min(
            self.artifacts,
            key=lambda a: (a.truncated, a.cone_size, a.member.test_name, a.member.artifact_path),
        )


def _driver(g: _Group) -> tuple[str, str, str, str] | None:
    cone = g.artifacts[0].signature.normalized_cone
    return None if cone is None else cone.driver_key()


def group(
    artifacts: Sequence[SignedArtifact],
    *,
    fuzzy_threshold: float | None = DEFAULT_FUZZY_THRESHOLD,
    merge_same_driver: bool = False,
) -> tuple[FailureCluster, ...]:
    """Cluster ``artifacts``. ``fuzzy_threshold=None`` and ``merge_same_driver=False``
    together give exact-signature clusters only."""
    if fuzzy_threshold is not None and not 0.0 < fuzzy_threshold <= 1.0:
        raise ValueError("fuzzy_threshold must be in (0, 1]")
    keys = [a.member.key() for a in artifacts]
    if len(set(keys)) != len(keys):
        raise ValueError("each (test_name, artifact_path) may be signed only once")

    by_id: dict[str, _Group] = {}
    for artifact in sorted(artifacts, key=lambda a: a.member.key()):
        sid = artifact.signature.signature_id
        by_id.setdefault(sid, _Group(sid, [])).artifacts.append(artifact)
    ordered = sorted(by_id.values(), key=lambda g: (-len(g.artifacts), g.signature_id))

    primaries: list[_Group] = []
    for g in ordered:
        if g.kind is SignatureKind.ROOT_CAUSE:
            profile = g.representative().profile
            driver = _driver(g)

            def similar(p: _Group) -> bool:
                if p.kind is not SignatureKind.ROOT_CAUSE:
                    return False
                if merge_same_driver and _driver(p) == driver:
                    return True
                return fuzzy_threshold is not None and jaccard(p.representative().profile, profile) >= fuzzy_threshold

            target = next((p for p in primaries if similar(p)), None)
            if target is not None:
                target.merged.extend(g.artifacts)
                continue
        primaries.append(g)

    clusters = [_cluster(g) for g in primaries]
    links = related_by_driver(clusters)  # §18.3.6: shown to users, never merged
    clusters = [
        FailureCluster.model_validate({**c.model_dump(), "same_register_as": links.get(c.signature.signature_id, ())})
        for c in clusters
    ]
    return tuple(sorted(clusters, key=lambda c: (-c.blast_radius, c.signature.signature_id)))


def _cluster(g: _Group) -> FailureCluster:
    rep = g.representative()
    everyone = sorted(g.artifacts + g.merged, key=lambda a: a.member.key())
    modules = sorted(
        {a.signature.normalized_cone.module_name for a in everyone if a.signature.normalized_cone is not None}
    )
    return FailureCluster(
        signature=rep.signature,
        blast_radius=len(everyone),
        affected_modules=tuple(modules),
        drift_status=DriftStatus.UNKNOWN,
        first_seen_commit=None,
        representative_member=rep.member,
        representative_report_path=rep.report_path,
        members=tuple(a.member for a in everyone),
        merged_signature_ids=tuple(sorted({a.signature.signature_id for a in g.merged})),
        suggested_sva=rep.assertion,
    )


def related_by_driver(clusters: Sequence[FailureCluster]) -> dict[str, tuple[str, ...]]:
    """For each ``root_cause`` cluster, the other clusters whose signature drives
    the same register (same file, module, signal and archetype), sorted by id.

    A display hint ("same register as ..."), never a merge: the clusters may be
    one bug that Track B ranked differently by seed, or two bugs.
    """
    keys: dict[str, tuple[str, str, str, str]] = {}
    for c in clusters:
        cone = c.signature.normalized_cone
        if cone is not None:
            keys[c.signature.signature_id] = cone.driver_key()
    return {
        sid: tuple(sorted(other for other, k in keys.items() if k == key and other != sid))
        for sid, key in keys.items()
    }
