"""The proposed cross-run rule, on its own: no simulator, no product code.

Reference for ``docs/contract_shared_trail_writes.md``. A *write* is any
hashable identity of one register-write statement.
"""
from collections.abc import Hashable, Iterable, Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class Shared:
    """One cluster's evidence. ``on_every_trail`` is None when no run has a trail
    (missing evidence); an empty set means the trails have no write in common."""

    runs: int
    runs_with_trail: int
    on_every_trail: frozenset[Hashable] | None


def summarize(runs: Iterable[Iterable[Hashable]]) -> Shared:
    """``runs`` has one entry per member; a member without a trail is empty."""
    all_runs = [frozenset(r) for r in runs]
    trails = [r for r in all_runs if r]
    return Shared(len(all_runs), len(trails), frozenset.intersection(*trails) if trails else None)


def links(clusters: Mapping[str, Shared]) -> dict[tuple[str, str], frozenset[Hashable]]:
    """Cluster pairs (sorted ids) and the writes on every trail of both."""
    out = {}
    ids = sorted(clusters)
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            x, y = clusters[a].on_every_trail, clusters[b].on_every_trail
            if x and y and x & y:
                out[a, b] = x & y
    return out


def by_write(clusters: Mapping[str, Shared]) -> dict[Hashable, tuple[str, ...]]:
    """The proposed report form: each write on every trail of two or more
    clusters, with those clusters' sorted ids. Says the same as ``links``."""
    owners: dict[Hashable, list[str]] = {}
    for sid in sorted(clusters):
        for write in clusters[sid].on_every_trail or ():
            owners.setdefault(write, []).append(sid)
    return {write: tuple(ids) for write, ids in owners.items() if len(ids) > 1}
