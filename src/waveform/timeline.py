"""Shared exact edge/epoch indexing for comparison and Phase 2 resolvers.

No period, sampling phase or event time is inferred. The public lookup scans
only through its requested edge; later corrupt/ambiguous evidence cannot erase
an earlier observation. TimelineError carries the comparison diagnostic.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass

from src.contracts import (
    MAX_TIME_PS,
    AnalysisStatus,
    ContractError,
    Diagnostic,
    IndeterminateClockError,
    InvalidQueryError,
    Observation,
    OutOfRangeError,
    SamplingPhase,
    WaveformProvider,
)

_BEFORE = SamplingPhase.BEFORE
_SETTLED = SamplingPhase.SETTLED


class TimelineError(ContractError):
    def __init__(self, status: AnalysisStatus, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.diagnostic = Diagnostic(code=code, message=message)


@dataclass
class _Timeline:
    provider: WaveformProvider
    clock_path: str
    reset_path: str
    reset_active: str
    end_ps: int | None = None
    unknown_clock_times: tuple[int, ...] = ()
    active_from: int | None = None
    in_epoch: bool = False
    epoch: int = -1
    cycle: int = 0

    def __post_init__(self) -> None:
        if self.reset_active not in ("0", "1"):
            raise InvalidQueryError("reset_active must be '0' or '1'")
        for role, path in (("clock", self.clock_path), ("reset", self.reset_path)):
            width = self.provider.get_signal_decl(path).width
            if width != 1:
                raise TimelineError(
                    AnalysisStatus.INVALID_INPUT,
                    "WIDTH_MISMATCH",
                    f"{role} signal {path} is {width} bits wide; it must be 1 bit",
                )

    def advance(self, time_ps: int) -> bool:
        """Consume the next recorded rising edge; True means an active cycle."""
        self.require_known_clock(time_ps)
        before = self.provider.get_value_at(
            self.reset_path, time_ps, phase=_BEFORE
        ).bits
        if before == self.reset_active:
            if self.active_from is None:
                self.active_from = time_ps
            _require_stable_reset(self, time_ps, before)
            self.in_epoch = False
            return False
        if before not in ("0", "1"):
            if self.active_from is not None:
                raise TimelineError(
                    AnalysisStatus.INCONCLUSIVE,
                    "RESET_UNKNOWN",
                    f"reset {self.reset_path} is {before!r} before the clock edge at {time_ps} ps",
                )
            return False
        if self.active_from is None:
            return False
        _require_stable_reset(self, time_ps, before)
        if self.in_epoch:
            self.cycle += 1
        else:
            self.in_epoch, self.epoch, self.cycle = True, self.epoch + 1, 0
        return True

    def require_known_clock(self, before_ps: int | None) -> None:
        """Spec 6.1: an x/z clock transition after reset is first observed active,
        and before ``before_ps`` (or anywhere later, if None), may hide an edge."""
        if self.active_from is None:
            return
        times = self.unknown_clock_times
        position = bisect.bisect_right(times, self.active_from)
        if position < len(times) and (before_ps is None or times[position] < before_ps):
            raise TimelineError(
                AnalysisStatus.INCONCLUSIVE,
                "CLOCK_UNKNOWN_TRANSITION",
                f"clock {self.clock_path} goes to or from x/z at {times[position]} ps "
                "after reset was observed; an edge may have been missed",
            )


@dataclass(frozen=True, slots=True)
class _Cut:
    """Why the edge scan stops before the end of the trace."""

    code: str  # TRACE_GAP or CLOCK_INDETERMINATE
    detail: str


def _clock_edges(run: _Timeline) -> tuple[tuple[int, ...], _Cut | None]:
    """Rising edges in time order up to the first dump gap or ambiguous clock instant.

    Evidence is taken chronologically: a gap or same-timestamp clock glitch only
    limits the edges after it, so it cannot erase an earlier divergence.
    """
    provider = run.provider
    coverage = provider.get_coverage()
    end_ps = coverage.end_ps if run.end_ps is None else run.end_ps
    whole = provider.get_window_slice([run.clock_path], coverage.start_ps, end_ps + 1)
    scan_end = whole.unavailable[0].start_ps if whole.unavailable else end_ps + 1
    cut = _Cut("TRACE_GAP", "") if whole.unavailable else None

    window = whole.signals[0]
    previous = window.initial.bits if window.initial is not None else "x"
    unknown: list[int] = []
    for sample in window.samples:
        if sample.time_ps >= scan_end:
            break
        if previous in ("x", "z") or sample.value.bits in ("x", "z"):
            unknown.append(sample.time_ps)
        previous = sample.value.bits
    run.unknown_clock_times = tuple(unknown)

    if scan_end <= coverage.start_ps:
        return (), cut
    try:
        return provider.get_clock_edges(
            run.clock_path, coverage.start_ps, scan_end
        ), cut
    except IndeterminateClockError as error:
        ambiguous = _first_ambiguous_instant(run, coverage.start_ps, scan_end)
        edges = (
            provider.get_clock_edges(run.clock_path, coverage.start_ps, ambiguous)
            if ambiguous > coverage.start_ps
            else ()
        )
        return edges, _Cut("CLOCK_INDETERMINATE", str(error))


def _first_ambiguous_instant(run: _Timeline, start_ps: int, end_ps: int) -> int:
    """Smallest t in [start_ps, end_ps) such that edges over [start_ps, t] are ambiguous."""
    clock = run.clock_path
    low, high = start_ps, end_ps - 1
    while low < high:
        middle = (low + high) // 2
        try:
            run.provider.get_clock_edges(clock, start_ps, middle + 1)
        except IndeterminateClockError:
            high = middle
        else:
            low = middle + 1
    return low


def _require_stable_reset(run: _Timeline, time_ps: int, reset_before: str) -> None:
    """Spec 7: a reset change at the edge timestamp makes the comparison inconclusive."""
    reset = run.reset_path
    message = f"reset {reset} changes at the clock edge at {time_ps} ps"
    if run.provider.get_value_at(reset, time_ps, phase=_SETTLED).bits != reset_before:
        raise TimelineError(AnalysisStatus.INCONCLUSIVE, "RESET_AT_EDGE", message)
    try:
        # Reset is one bit, so the edge query refuses several transitions at one
        # timestamp, such as a 1 -> 0 -> 1 pulse whose final value is unchanged.
        run.provider.get_clock_edges(reset, time_ps, time_ps + 1)
    except IndeterminateClockError as error:
        raise TimelineError(
            AnalysisStatus.INCONCLUSIVE, "RESET_AT_EDGE", f"{message}: {error}"
        ) from error


def observation_at_edge(
    provider: WaveformProvider,
    *,
    clock_path: str,
    reset_path: str,
    reset_active: str,
    time_ps: int,
    phase: SamplingPhase,
) -> Observation:
    """Resolve exact epoch/cycle at a recorded rising edge, with caller-supplied phase.

    Raises ContractError (including TimelineError) on missing or ambiguous
    evidence. Does not establish whether an assertion actually sampled that
    phase, identify a failing signal, or reproduce a failure value.
    """
    if (
        isinstance(time_ps, bool)
        or not isinstance(time_ps, int)
        or not 0 <= time_ps <= MAX_TIME_PS
    ):
        raise InvalidQueryError(
            "time_ps must be an exact non-negative integer picosecond count"
        )
    if not isinstance(phase, SamplingPhase):
        raise InvalidQueryError("phase must be a SamplingPhase")
    coverage = provider.get_coverage()
    if not coverage.start_ps <= time_ps <= coverage.end_ps:
        raise OutOfRangeError(f"{time_ps} ps lies outside trace coverage")
    timeline = _Timeline(provider, clock_path, reset_path, reset_active, end_ps=time_ps)
    edges, cut = _clock_edges(timeline)
    for edge in edges:
        timeline.advance(edge)
    if cut is not None:
        raise TimelineError(
            AnalysisStatus.INCONCLUSIVE,
            cut.code,
            cut.detail or "a dump gap prevents establishing the requested edge",
        )
    timeline.require_known_clock(time_ps + 1)
    if not edges or edges[-1] != time_ps:
        raise TimelineError(
            AnalysisStatus.INCONCLUSIVE,
            "NOT_CLOCK_EDGE",
            f"{clock_path} has no recorded rising edge at {time_ps} ps; time is never snapped",
        )
    if timeline.active_from is None:
        raise TimelineError(
            AnalysisStatus.UNSUPPORTED,
            "NO_RESET_OBSERVED",
            f"reset {reset_path} was never observed active before a clock edge",
        )
    if not timeline.in_epoch:
        raise TimelineError(
            AnalysisStatus.INCONCLUSIVE,
            "RESET_ACTIVE",
            f"reset {reset_path} is active at {time_ps} ps",
        )
    return Observation(
        epoch=timeline.epoch, cycle=timeline.cycle, phase=phase, time_ps=time_ps
    )
