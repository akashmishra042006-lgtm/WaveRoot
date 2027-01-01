"""Order suspects by which lines could repair the failure (spec 12).

The backward slice ranks suspects from one wrong value. When a report carries a
``RepairSearch``, the lines that repair the run go first:

1. in a batch of two or more failing runs of the same RTL, lines where one same
   change, made every time the line runs, repairs every run (open loop only);
2. otherwise lines that repair **every** run of the batch when changed during one
   execution, those active in the smallest share of cycles first, but only when
   each run's own best such line is among them. A line near the output can repair
   one execution of any bug behind it, so runs whose best lines do not repair each
   other may well have different bugs, and must not be joined on that line;
3. otherwise the slice's own order.

A run whose search is missing or stopped early says nothing about the lines it did
not reach, so a batch that holds one uses only rule 3. Every run of a batch gets
the same lines in the same order.

A single report is a batch of one, so only rules 2 and 3 apply to it; when its
failing value has ``x`` or ``z`` bits, only rule 3. Flipping a bit cannot turn
``x`` into a value, so the line that produced it can never qualify, and one run is
too little evidence for the lines that do. The order within a rule falls back to
the slice's rank. This module is pure: it reads
reports and returns reordered copies.
"""

from __future__ import annotations

from collections.abc import Sequence
from fractions import Fraction

from src.contracts import CausalReport, RepairCandidate, SuspectLocation

__all__ = ["order_batch", "slice_order"]

_Place = tuple[str, str, int, int]  # path, sha256, first and last line


def slice_order(report: CausalReport) -> list[SuspectLocation]:
    """The suspects as the backward slice alone ranked them, then those it did not list."""
    suspects = sorted(report.suspects, key=lambda s: s.rank)
    candidates = report.repairs.candidates if report.repairs is not None else ()
    ranks = {c.location: c.slice_rank for c in candidates}
    by_rank = {ranks[s.location]: s for s in suspects if s.location is not None and ranks.get(s.location)}
    others = iter([s for s in suspects if s.location is None or s.location not in ranks])
    added = [s for s in suspects if s.location is not None and s.location in ranks and ranks[s.location] is None]
    listed = len(suspects) - len(added)
    return [by_rank[rank] if rank in by_rank else next(others) for rank in range(1, listed + 1)] + added


def _by_place(report: CausalReport) -> dict[_Place, RepairCandidate]:
    if report.repairs is None:
        return {}
    files = {source.id: (source.path, source.sha256) for source in report.sources}
    return {
        (*files[c.location.source_id], c.location.line, c.location.end_line): c for c in report.repairs.candidates
    }


def _own_best(report: CausalReport, places: dict[_Place, RepairCandidate]) -> _Place | None:
    """The one-execution line this run alone would rank first."""
    last = len(report.suspects) + 1
    return min(
        (p for p, c in places.items() if c.one_execution),
        key=lambda p: (places[p].active_cycles, places[p].slice_rank or last, p), default=None,
    )


def _share(candidate: RepairCandidate) -> Fraction:
    return Fraction(candidate.active_cycles, candidate.observed_cycles)


def _unknown_failure(report: CausalReport) -> bool:
    actual = report.failure.actual if report.failure is not None else None
    return actual is None or not set(actual.bits) <= {"0", "1"}


def order_batch(reports: Sequence[CausalReport]) -> list[CausalReport]:
    """The reports of failing runs of one RTL, each with its suspects reordered.

    The caller groups the reports; they must describe the same source files.
    """
    found = [_by_place(report) for report in reports]
    if not found:
        return []
    together = len(reports) > 1
    if together and not all(r.repairs is not None and r.repairs.complete for r in reports):
        found = [{} for _ in reports]
    common = set(found[0]).intersection(*found[1:])
    if together and all(r.repairs is not None and r.repairs.open_loop for r in reports):
        same = {p for p in common if set(found[0][p].every_execution).intersection(*(f[p].every_execution for f in found))}
    else:
        same = set()
    if not same:
        common = {p for p in common if all(f[p].one_execution for f in found)}
        if not all(_own_best(report, places) in common for report, places in zip(reports, found)):
            common = set()
    chosen = same or common
    if len(reports) == 1 and _unknown_failure(reports[0]):
        chosen = set()

    def key(place: _Place) -> tuple[Fraction, int, _Place]:
        share = sum((_share(places[place]) for places in found), Fraction())
        rank = sum(places[place].slice_rank or len(report.suspects) + 1 for report, places in zip(reports, found))
        return share, rank, place

    front = sorted(chosen, key=key)
    return [_promote(report, [places[place].location for place in front]) for report, places in zip(reports, found)]


def _promote(report: CausalReport, front: Sequence[object]) -> CausalReport:
    rest = slice_order(report)
    by_location = {s.location: s for s in rest if s.location is not None}
    first = [s for location, s in by_location.items() if location in set(front)]
    first.sort(key=lambda s: front.index(s.location))
    suspects = tuple(
        s.model_copy(update={"id": f"s{rank}", "rank": rank})
        for rank, s in enumerate([*first, *(s for s in rest if s.location not in set(front))], start=1)
    )
    return report if suspects == report.suspects else report.model_copy(update={"suspects": suspects})
