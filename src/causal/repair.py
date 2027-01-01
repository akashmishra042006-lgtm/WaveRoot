"""Which RTL lines could be changed to repair a failing run?

The backward slice ranks lines from one wrong value. A golden trace holds every
expected value, so this module asks a stronger question of each statement and
condition: if it alone had behaved differently, would the outputs be right?

1. **Every execution.** The same change (one result bit inverted, or the
   condition negated) each time the line runs makes every expected value of the
   whole run match. Valid only when the testbench is open loop: a testbench that
   reacts to the outputs would have driven other inputs after the failure.
2. **One execution.** The change during one clock cycle, or one unbroken run of
   at most ``window`` cycles in which the line is active, makes every expected
   value match up to and including the first failure.

Only the difference from the recorded trace is simulated. A signal whose driver
is not modeled, or whose model does not reproduce the trace at every edge up to
the failure, becomes ``x`` as soon as something it reads differs, and an output
that is ``x`` never counts as a match. State the model cannot follow (a latch, an
asynchronous reset, a register on another or a disturbed clock, a block that is
not analyzed) becomes ``x`` at that moment, not at the next edge, and stays ``x``.
An operator that turns ``x`` into a known value, such as ``===``, gives ``x`` when
what it reads is unknown because of the change. So a reported candidate repairs
the modeled run, and an unmodeled design yields fewer candidates, not wrong ones.
One gap is known: signals that a user function reads without taking them as
arguments are not seen.

The search is bounded by a count of driver evaluations, not by time, so the same
inputs give the same answer on every machine. One-execution candidates are tried
in the order they are ranked (least active first, then by the slice's rank), so a
stopped search still holds the best of them. ``deadline`` is a safety net: when it
is passed, nothing is reported at all.
"""

from __future__ import annotations

import heapq
import time
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Final

from src.causal import expr as ir
from src.causal import fourstate as fs
from src.causal.ast_graph import DesignGraph, Driver, GuardedAssign, ProcessKind
from src.causal.fourstate import BinaryOp, CaseFlavor, Tri, Vec
from src.contracts import (
    ContractError,
    Diagnostic,
    EdgeType,
    ExpectedRun,
    RepairCandidate,
    RepairSearch,
    SamplingPhase,
    SourceSpan,
    WaveformProvider,
)

__all__ = ["RepairOptions", "find_repairs"]

BEFORE: Final = SamplingPhase.BEFORE
SETTLED: Final = SamplingPhase.SETTLED
_MEMO_LIMIT: Final = 400_000
_CONDITIONS: Final = (ir.GuardKind.IF, ir.GuardKind.TERNARY)
_KNOWN_FROM_X: Final = (BinaryOp.CASE_EQ, BinaryOp.CASE_NE, BinaryOp.WILD_EQ, BinaryOp.WILD_NE)
_CHECK_EVERY: Final = 4096  # driver evaluations or statements between two looks at the clock
_HELD: Final = "-"  # a combinational bit that no assignment wrote: a latch holds its value
_STATELESS: Final = (ProcessKind.CONTINUOUS, ProcessKind.PORT, ProcessKind.INSTANCE)

Place = tuple[str, int, int]  # source id, first and last line
Bit = int | str | None  # a result bit, "x" for all of them unknown, None for the condition


@dataclass(frozen=True, slots=True)
class RepairOptions:
    """``open_loop`` must be declared by the caller, never inferred.

    ``deadline`` is a ``time.monotonic()`` value; ``time_limit_s`` counts from the
    start of the search. Whichever comes first applies.
    """

    open_loop: bool = False
    window: int = 40
    max_evaluations: int = 4_000_000
    time_limit_s: float | None = None
    deadline: float | None = None


class _Stop(Exception):
    """The search cannot continue; the message says why."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _Unsettled(Exception):
    """Under this change a combinational loop oscillates, so it repairs nothing."""


class _Spent(Exception):
    """``max_evaluations`` was reached."""


@dataclass(frozen=True, slots=True)
class _Change:
    place: Place
    bit: Bit


@dataclass(slots=True)
class _Step:
    """One evaluation of a driver: its value, and the places that were active."""

    value: Vec
    places: tuple[tuple[Place, int | None], ...]  # (place, result width), None for a condition
    held: bool  # no assignment wrote some bit of a combinational signal


@dataclass(slots=True)
class _Found:
    every: dict[Place, list[Bit]] = field(default_factory=dict)
    once: set[Place] = field(default_factory=set)


def _place(span: SourceSpan) -> Place:
    return span.source_id, span.line, span.end_line


def _reads(driver: Driver) -> set[str]:
    found: set[str] = set()
    for assign in driver.assigns:
        found.update(ir.signals_of(assign.rhs))
        for operand in assign.index_operands:
            found.update(ir.signals_of(operand))
        for guard in assign.guards:
            for operand in ir.guard_operands(guard):
                found.update(ir.signals_of(operand))
    return found


def _expressions(driver: Driver) -> Iterable[ir.Expr]:
    for assign in driver.assigns:
        todo = [assign.rhs, *assign.index_operands, *(e for g in assign.guards for e in ir.guard_operands(g))]
        while todo:
            expr = todo.pop()
            yield expr
            todo.extend(ir.children(expr))


def _hides_reads(driver: Driver) -> bool:
    """It holds a value whose own dependencies are not known."""
    return any(isinstance(e, ir.Unsupported) and e.hidden for e in _expressions(driver))


def _hides_unknown(driver: Driver) -> bool:
    """An operator in it can turn ``x`` into a known value."""
    return any(
        (isinstance(e, ir.Convert) and e.two_state) or (isinstance(e, ir.Binary) and e.op in _KNOWN_FROM_X)
        for e in _expressions(driver)
    ) or any(g.flavor is CaseFlavor.CASEX for a in driver.assigns for g in a.guards)


def _may_hold(driver: Driver) -> bool:
    """An unmodeled driver that may keep an earlier value, so it need not recover with its inputs."""
    if driver.edge_type is EdgeType.SEQUENTIAL:
        return True
    if driver.process in _STATELESS:
        return False
    return driver.unsupported is not None or not any(a.full_write and not a.guards for a in driver.assigns)


def _supported(driver: Driver) -> bool:
    return all(a.span is not None and (a.full_write or a.written is not None) for a in driver.assigns)


def find_repairs(
    design: DesignGraph,
    provider: WaveformProvider,
    expected: ExpectedRun,
    *,
    failure_time_ps: int,
    trace_scope: str,
    options: RepairOptions,
    slice_ranks: Mapping[SourceSpan, int] | None = None,
) -> tuple[RepairSearch | None, tuple[Diagnostic, ...]]:
    """The search's result, or None (with the reason) when it could not run.

    ``slice_ranks`` orders lines that were active equally often, as the final
    ranking does.
    """
    ranks = {_place(span): rank for span, rank in (slice_ranks or {}).items()}
    try:
        search = _Search(design, provider, expected, failure_time_ps, trace_scope, options, ranks)
        return search.run()
    except _Stop as stop:
        return None, (Diagnostic(code=stop.code, message=f"{stop}; suspects keep the slice's order"),)


class _Search:
    def __init__(
        self,
        design: DesignGraph,
        provider: WaveformProvider,
        expected: ExpectedRun,
        failure_time_ps: int,
        scope: str,
        options: RepairOptions,
        slice_ranks: Mapping[Place, int],
    ) -> None:
        self.slice_ranks = slice_ranks
        self.design, self.provider, self.scope, self.options = design, provider, scope, options
        self.phase = expected.phase
        self.times = expected.edges
        limits = [] if options.deadline is None else [options.deadline]
        if options.time_limit_s is not None:
            limits.append(time.monotonic() + options.time_limit_s)
        self.deadline = min(limits, default=None)
        self._check_time()
        self.evaluations = 0
        if failure_time_ps not in self.times:
            raise _Stop("REPAIR_NOT_APPLICABLE", "the failure is not at a recorded rising clock edge")
        self.failing = self.times.index(failure_time_ps)

        prefix = f"{scope}."
        self.want: dict[int, dict[str, str]] = {}
        for edge, at in enumerate(self.times):
            values = expected.values.get(at)
            if values:
                self.want[edge] = {}
                for path, bits in values.items():
                    name = path[len(prefix):]
                    if not path.startswith(prefix) or name not in design.signals:
                        raise _Stop("REPAIR_NOT_APPLICABLE", f"cannot model compared signal {path!r} in {scope!r}")
                    self.want[edge][name] = bits
        outputs = {name for values in self.want.values() for name in values}
        if not outputs:
            raise _Stop("REPAIR_NOT_APPLICABLE", "no compared signal belongs to the analyzed design")

        self.sequential = {
            name: any(d.edge_type is EdgeType.SEQUENTIAL for d in found) for name, found in design.drivers.items()
        }
        self._clock_ok: dict[str, bool] = {}
        self._statements = 0
        self._classify()
        self._connect(outputs)
        self.base: dict[tuple[str, int, SamplingPhase], Vec | None] = {}
        self.memo: dict[tuple[object, ...], _Step] = {}
        self.operands: dict[int, tuple[str, ...]] = {}
        self.verdicts: dict[tuple[object, ...], Tri] = {}
        self.values: dict[tuple[object, ...], str] = {}
        self.undefined: dict[tuple[str, int, SamplingPhase], tuple[str, str]] = {}
        self.active: dict[tuple[str, int], set[Place]] = {}
        self.cycles: dict[Place, set[int]] = defaultdict(set)
        self.live: dict[int, dict[tuple[Place, int | None], None]] = defaultdict(dict)

    # ---- the model ------------------------------------------------------

    def _classify(self) -> None:
        """Sort drivers into modeled ones and those whose signals become ``x`` when disturbed."""
        self.drivers: dict[str, Driver] = {}
        self.opaque: set[str] = set()  # reads unknown: disturbed by any difference
        in_order: dict[str, Driver] = {}
        for name, found in self.design.drivers.items():
            driver = found[0]
            # An unrepresented event list can read a signal absent from every
            # assignment. Any change may trigger the process, even between edges.
            missing_clock = any(d.edge_type is EdgeType.SEQUENTIAL and d.clock is None for d in found)
            if missing_clock or not any(d.assigns for d in found) or any(_hides_reads(d) for d in found):
                self.opaque.add(name)
                continue
            if len(found) != 1 or not _supported(driver) or not self._clocked_here(driver):
                continue
            if driver.edge_type is EdgeType.SEQUENTIAL and (driver.intermediate or any(a.blocking for a in driver.assigns)):
                # B-06: a value written with ``=`` and read later in the same process.
                if not any(a.index_operands for a in driver.assigns):
                    in_order[name] = driver
            elif driver.unsupported is None and not driver.intermediate:
                self.drivers[name] = driver
        while True:
            broken = [
                n for n, d in in_order.items()
                if any(m not in in_order for m in d.intermediate) or self._shares_a_line(d, in_order)
            ]
            if not broken:
                break
            for name in broken:
                del in_order[name]
        self.in_order = in_order
        self.drivers.update(in_order)

    def _hidden(self, driver: Driver) -> list[str]:
        """Every same-process variable the driver's value passes through, however many steps back."""
        found: dict[str, None] = {}
        todo = list(driver.intermediate)
        while todo:
            name = todo.pop()
            if name not in found:
                found[name] = None
                todo.extend(m for d in self.design.drivers.get(name, ()) for m in d.intermediate)
        return sorted(found)

    @staticmethod
    def _shares_a_line(driver: Driver, in_order: Mapping[str, Driver]) -> bool:
        """A variable is written on the line that reads it (a loop, or two statements).

        Statements are ordered by line, so which of them ran first is not known.
        """
        for assign in driver.assigns:
            spans = {assign.span, *(g.span for g in assign.guards)}
            read = {s for e in (assign.rhs, *(o for g in assign.guards for o in ir.guard_operands(g))) for s in ir.signals_of(e)}
            for name in read.intersection(driver.intermediate):
                if any(other is not assign and other.span in spans for other in in_order[name].assigns):
                    return True
        return False

    def _clocked_here(self, driver: Driver) -> bool:
        """Registers must change only at the rising edges the golden values are indexed by."""
        if driver.edge_type is not EdgeType.SEQUENTIAL:
            return True
        if driver.clock is None or not driver.clock.rising:
            return False
        name = driver.clock.signal
        if name not in self._clock_ok:
            try:
                path = f"{self.scope}.{name}"
                edges = tuple(self.provider.get_clock_edges(path, self.times[0], self.times[-1] + 1))
            except ContractError:
                edges = ()
            self._clock_ok[name] = edges == self.times
        return self._clock_ok[name]

    def _connect(self, outputs: Iterable[str]) -> None:
        self.reads: dict[str, frozenset[str]] = {}
        for name, found in self.design.drivers.items():
            reads = set().union(*(_reads(d) for d in found))
            for hidden in {h for d in found for h in self._hidden(d)}:
                reads = reads.union(*(_reads(d) for d in self.design.drivers.get(hidden, ())))
            self.reads[name] = frozenset(reads)
        self.clocks = {
            name: frozenset(d.clock.signal for d in found if d.clock is not None) for name, found in self.design.drivers.items()
        }
        cone, todo = set(outputs), list(outputs)
        while todo:
            current = todo.pop()
            for name in self.reads.get(current, frozenset()) | self.clocks.get(current, frozenset()):
                if name not in cone:
                    cone.add(name)
                    todo.append(name)
        self.drivers = {n: d for n, d in self.drivers.items() if n in cone}
        self.order = {n: tuple(sorted(self.reads[n])) for n in self.drivers}
        self.opaque &= cone
        self.readers: dict[str, list[str]] = defaultdict(list)
        for name, names in self.reads.items():
            if name in cone:
                for read in sorted(names | self.clocks[name]):
                    self.readers[read].append(name)
        self.level: dict[str, int] = {name: 0 for name, sequential in self.sequential.items() if sequential}
        for name in self.reads:
            if not self.sequential[name]:
                self._rank_level(name)
        self.owners: dict[tuple[Place, bool], list[str]] = defaultdict(list)
        for name, driver in self.drivers.items():
            group = [driver, *(self.in_order[m] for m in driver.intermediate)] if name in self.in_order else [driver]
            keys: dict[tuple[Place, bool], None] = {}
            for assign in (a for d in group for a in d.assigns):
                assert assign.span is not None
                keys[_place(assign.span), False] = None
                for guard in assign.guards:
                    if guard.span is not None:
                        keys[_place(guard.span), True] = None
            for key in keys:
                self.owners[key].append(name)
        # What else a changed line writes. The model cannot say to what value.
        for name in sorted(cone.intersection(self.design.drivers).difference(self.drivers)):
            spots = {
                (_place(span), condition)
                for d in self.design.drivers[name] for a in d.assigns
                for span, condition in ((a.span, False), *((g.span, True) for g in a.guards)) if span is not None
            }
            for spot in sorted(spots):
                self.owners[spot].append(name)
        self.fragile = {
            name for name, driver in self.drivers.items()
            if any(_hides_unknown(d) for d in (driver, *(self.in_order[m] for m in self._hidden(driver) if m in self.in_order)))
        }
        # Signals that, once disturbed, are unknown for the rest of the run.
        self.sticky = set(self.opaque)
        for name in cone.intersection(self.design.drivers).difference(self.drivers):
            if any(_may_hold(d) for d in self.design.drivers[name]):
                self.sticky.add(name)
        for name, driver in self.drivers.items():
            if self.sequential[name] and any(self._racy(driver, read) for read in self.reads[name]):
                self.sticky.add(name)

    def _racy(self, driver: Driver, read: str) -> bool:
        """``read`` is written with ``=`` at a clock edge by another process: either may run first."""
        return self.sequential.get(read, False) and any(
            d.span != driver.span and any(a.blocking for a in d.assigns) for d in self.design.drivers[read]
        )

    def _rank_level(self, name: str) -> None:
        """Longest combinational path to ``name``; members of a loop get an arbitrary order."""
        stack: list[tuple[str, bool]] = [(name, False)]
        while stack:
            current, done = stack.pop()
            inputs = [r for r in sorted(self.reads[current]) if r in self.reads and not self.sequential[r]]
            if done:
                self.level[current] = 1 + max((self.level[r] for r in inputs), default=0)
            elif current not in self.level:
                self.level[current] = 0
                stack.append((current, True))
                stack.extend((r, False) for r in inputs if r not in self.level)

    # ---- values ---------------------------------------------------------

    def recorded(self, name: str, edge: int, phase: SamplingPhase) -> Vec | None:
        """The trace's value, or the model's for a combinational signal the trace lacks."""
        key = (name, edge, phase)
        if key not in self.base:
            self.base[key] = None
            try:
                value = self.provider.get_value_at(f"{self.scope}.{name}", self.times[edge], phase=phase)
                self.base[key] = Vec(value.bits)
            except ContractError:
                if name in self.drivers and not self.sequential[name]:
                    self.base[key] = self.step(name, lambda n: self.recorded(n, edge, phase), None).value
        return self.base[key]

    def step(self, name: str, look: ir.Lookup, change: _Change | None) -> _Step:
        """One evaluation of the driver of ``name``. Combinational drivers start from ``x``."""
        self.evaluations += 1
        if self.evaluations % _CHECK_EVERY == 0:
            self._check_time()
        old = look(name) if self.sequential[name] else None
        values = tuple(None if v is None else v.bits for v in map(look, self.order[name]))
        key = (name, change, None if old is None else old.bits, values)
        found = self.memo.get(key)
        if found is None:
            if len(self.memo) >= _MEMO_LIMIT:
                self.memo.clear()
            places: dict[tuple[Place, int | None], None] = {}
            start = _HELD * self.design.signals[name].width if not self.sequential[name] else None
            bits = self._run(self.drivers[name], look, old, change, None, places, {}, start)
            found = self.memo[key] = _Step(Vec(bits.replace(_HELD, "x")), tuple(places), _HELD in bits)
        return found

    def _run(
        self,
        driver: Driver,
        look: ir.Lookup,
        old: Vec | None,
        change: _Change | None,
        before: tuple[int, int] | None,
        places: dict[tuple[Place, int | None], None] | None,
        done: dict[tuple[str, int, int], Vec],
        start: str | None = None,
    ) -> str:
        """Execute the driver's assignments in order; stop at line ``before`` if given.

        ``done`` holds the same-process values already computed in this evaluation.
        """
        width = self.design.signals[driver.target].width
        bits = start if start is not None else old.bits if old is not None else "x" * width
        for assign in driver.assigns:
            span = assign.span
            assert span is not None
            self._statements += 1
            if self._statements % _CHECK_EVERY == 0:
                self._check_time()
            if before is not None and (span.line, span.end_line) >= before:
                break
            runs = Tri.TRUE
            for guard in assign.guards:
                spot = guard.span or span
                verdict = self._holds(guard, self._as_of(driver, spot, look, change, done))
                if guard.kind in _CONDITIONS and guard.span is not None:
                    if places is not None:
                        places[_place(guard.span), None] = None
                    if change is not None and change.bit is None and change.place == _place(guard.span):
                        verdict = fs.tri_not(verdict)
                runs = fs.tri_and(runs, verdict)
                if runs is Tri.FALSE:
                    break
            if runs is Tri.FALSE:
                continue
            value = self._value(assign, self._as_of(driver, span, look, change, done))
            if places is not None:
                places[_place(span), len(value)] = None
            if change is not None and change.place == _place(span):
                value = _altered(value, change.bit)
            new = _written(assign, bits, value, width)
            bits = new if runs is Tri.TRUE else "".join(p if p == q else "x" for p, q in zip(bits, new))
        return bits

    def _holds(self, guard: ir.Guard, look: ir.Lookup) -> Tri:
        """``ir.evaluate_guard``, computed once for each set of input values."""
        key = id(guard)  # the design keeps every guard alive for the whole search
        if key not in self.operands:
            self.operands[key] = tuple(sorted({s for e in ir.guard_operands(guard) for s in ir.signals_of(e)}))
        seen = (key, *map(look, self.operands[key]))
        found = self.verdicts.get(seen)
        if found is None:
            if len(self.verdicts) >= _MEMO_LIMIT:
                self.verdicts.clear()
            found = self.verdicts[seen] = ir.evaluate_guard(guard, look)
        return found

    def _value(self, assign: GuardedAssign, look: ir.Lookup) -> str:
        """The bits of ``assign``'s right-hand side, computed once for each set of input values."""
        key = id(assign)
        if key not in self.operands:
            self.operands[key] = tuple(sorted(ir.signals_of(assign.rhs)))
        seen = (key, *map(look, self.operands[key]))
        found = self.values.get(seen)
        if found is None:
            if len(self.values) >= _MEMO_LIMIT:
                self.values.clear()
            found = self.values[seen] = ir.evaluate(assign.rhs, look).bits
        return found

    def _as_of(
        self, driver: Driver, span: SourceSpan, look: ir.Lookup, change: _Change | None,
        done: dict[tuple[str, int, int], Vec],
    ) -> ir.Lookup:
        """What a statement at ``span`` reads: same-process ``=`` writes above it have happened."""
        if not driver.intermediate:
            return look
        hidden = driver.intermediate

        def seen(name: str) -> Vec | None:
            if name not in hidden:
                return look(name)
            key = (name, span.line, span.end_line)
            if key not in done:
                done[key] = Vec(self._run(self.in_order[name], look, look(name), change, key[1:], None, done))
            return done[key]

        return seen

    def _defined(self, name: str, value: Vec, edge: int, phase: SamplingPhase) -> Vec:
        """Keep the traced bit where the model gives ``x`` with or without the change.

        A two-state simulator records some 0 or 1 for an ``'bx`` assignment. Valid
        only while nothing the driver reads differs: the ``x`` may stand for a value
        the model does not compute, and that value could be another one now.
        """
        known = self.undefined.get((name, edge, phase))
        if known is None or "x" not in value.bits:
            return value
        return Vec("".join(t if a == "x" == m else a for a, m, t in zip(value.bits, *known)))

    # ---- agreement with the trace ----------------------------------------

    def calibrate(self, last: int) -> None:
        """Drop every driver that does not reproduce the trace, and record what was active."""
        hidden = [n for n in self.drivers if self.sequential[n] and self.recorded(n, 0, BEFORE) is None]
        for name in hidden:  # e.g. memory words the trace leaves out: simulated from unknown
            self.base[name, 0, BEFORE] = self._unknown(name)
        # In order, so that a long chain the trace leaves out does not recurse once per signal.
        absent = [n for n in self.drivers if not self.sequential[n] and self._is_absent(n)]
        absent.sort(key=lambda n: (self.level[n], n))
        for edge in range(last + 1):
            for name in absent:
                self.recorded(name, edge, BEFORE)
            look = self._look({}, edge, BEFORE)
            new = {n: self.step(n, look, None).value for n in hidden}
            for name, value in new.items():
                self.base[name, edge, SETTLED] = value
                self.base[name, edge + 1, BEFORE] = value
            for name in absent:
                self.recorded(name, edge, SETTLED)
        for name in list(self.drivers):
            if not self._agrees(name, last):
                if any(_may_hold(d) for d in self.design.drivers[name]):
                    self.sticky.add(name)
                del self.drivers[name]
        for name in self.drivers:
            for edge in range(last + 1):
                phase = BEFORE if self.sequential[name] else SETTLED
                places = self.step(name, self._look({}, edge, phase), None).places
                for item in places:
                    self.cycles[item[0]].add(edge)
                    self.live[edge][item] = None

    def _is_absent(self, name: str) -> bool:
        try:
            self.provider.get_signal_decl(f"{self.scope}.{name}")
        except ContractError:
            return True
        return False

    def _agrees(self, name: str, last: int) -> bool:
        sequential = self.sequential[name]
        for edge in range(last + 1):
            active = self.active.setdefault((name, edge), set())
            for phase in (SETTLED,) if sequential else (BEFORE, SETTLED):
                step = self.step(name, self._look({}, edge, BEFORE if sequential else phase), None)
                active.update(place for place, width in step.places if width is not None)
                if step.held:
                    self.sticky.add(name)
                mine, traced = step.value.bits, self.recorded(name, edge, phase)
                if traced is None or len(mine) != len(traced.bits):
                    return False
                if mine != traced.bits:
                    if "x" in traced.bits or any(m not in ("x", t) for m, t in zip(mine, traced.bits)):
                        return False
                    self.undefined[name, edge, phase] = (mine, traced.bits)
            if sequential and edge < last and self.recorded(name, edge, SETTLED) != self.recorded(name, edge + 1, BEFORE):
                return False  # it also changes between edges (an asynchronous reset)
        return True

    def _unknown(self, name: str) -> Vec:
        return Vec("x" * self.design.signals[name].width)

    def _look(self, changed: Mapping[str, Vec], edge: int, phase: SamplingPhase) -> ir.Lookup:
        def look(name: str) -> Vec | None:
            return changed[name] if name in changed else self.recorded(name, edge, phase)
        return look

    # ---- simulating a difference -----------------------------------------

    def _settle(
        self, state: Mapping[str, Vec], edge: int, phase: SamplingPhase, roots: Iterable[str], change: _Change | None
    ) -> dict[str, Vec]:
        """Every signal that differs from the trace, given the state that differs."""
        changed = dict(state)
        owners = {r for r in roots if not self.sequential[r]}
        if not changed and not owners:
            return changed
        heap: list[tuple[int, str]] = []
        queued: set[str] = set()

        def push(name: str, source: str | None = None) -> None:
            # A register changes between edges only if its clock moves or it is not modeled as one.
            if self.sequential[name] and name not in self.sticky and source not in self.clocks[name]:
                return
            if name not in queued:
                queued.add(name)
                heapq.heappush(heap, (self.level[name], name))

        for name in owners:
            push(name)
        for source in state:
            for name in self.readers.get(source, ()):
                push(name, source)
        for name in self.opaque:
            push(name)
        look = self._look(changed, edge, phase)
        rounds = 0
        while heap:
            _, name = heapq.heappop(heap)
            queued.discard(name)
            rounds += 1
            if rounds > 20 * len(self.reads):
                raise _Unsettled
            traced = self.recorded(name, edge, phase)
            disturbed = not self.reads[name].isdisjoint(changed)
            value: Vec | None
            if self.sequential[name] or name in self.sticky or name not in self.drivers:
                lost = (
                    name in self.opaque or (name in state and name in self.sticky)
                    or not self.clocks[name].isdisjoint(changed)
                    or ((disturbed or name in owners) and (name in self.sticky or name not in self.drivers))
                )
                value = self._unknown(name) if lost else changed.get(name, traced) if self.sequential[name] else traced
            else:
                value = self._evaluate(name, look, change if name in owners else None, changed, disturbed, edge, phase)
            if value == changed.get(name, traced):
                continue
            if value is None or value == traced:
                changed.pop(name, None)
            else:
                changed[name] = value
            for reader in self.readers.get(name, ()):
                push(reader, name)
        return changed

    def _evaluate(
        self, name: str, look: ir.Lookup, change: _Change | None, changed: Mapping[str, Vec], disturbed: bool,
        edge: int, phase: SamplingPhase,
    ) -> Vec:
        """The modeled driver's value under a difference."""
        if disturbed and name in self.fragile and any(
            r in changed and "x" in changed[r].bits for r in self.order[name]
        ):
            return self._unknown(name)
        value = self.step(name, look, change).value
        return value if disturbed else self._defined(name, value, edge, phase)

    def _kept(self, state: Mapping[str, Vec], settled: Mapping[str, Vec]) -> dict[str, Vec]:
        """``state`` and what was lost while the signals settled, which the next edge does not bring back."""
        return {**state, **{n: v for n, v in settled.items() if n in self.sticky or self.sequential.get(n)}}

    def _clock(
        self, before: Mapping[str, Vec], edge: int, roots: Iterable[str], change: _Change | None
    ) -> dict[str, Vec]:
        """State that differs after ``edge``."""
        owners = {r for r in roots if self.sequential[r]}
        names = owners | {n for n in before if self.sequential.get(n) or n in self.sticky}
        for source in before:
            names.update(n for n in self.readers.get(source, ()) if self.sequential[n])
        if before or owners:
            names.update(n for n in self.opaque if self.sequential[n])
        look = self._look(before, edge, BEFORE)
        after: dict[str, Vec] = {}
        for name in sorted(names):
            if name not in self.drivers or name in self.sticky or not self.clocks[name].isdisjoint(before):
                value = self._unknown(name)
            else:
                disturbed = name in before or not self.reads[name].isdisjoint(before)
                value = self._evaluate(name, look, change if name in owners else None, before, disturbed, edge, SETTLED)
            if value != self.recorded(name, edge, SETTLED):
                after[name] = value
        return after

    def _verdict(self, changed: Mapping[str, Vec], edge: int) -> Tri:
        """TRUE when every expected value matches, FALSE on a known mismatch."""
        result = Tri.TRUE
        for name, bits in self.want.get(edge, {}).items():
            got = changed[name] if name in changed else self.recorded(name, edge, self.phase)
            if got is None:
                result = Tri.UNKNOWN
            elif got.bits != bits:
                if any(g != b and g != "x" for g, b in zip(got.bits, bits)):
                    return Tri.FALSE
                result = Tri.UNKNOWN
        return result

    def _always(self, change: _Change, last: int) -> bool:
        """Whether the change, applied throughout, makes every expected value match."""
        owners = self.owners[change.place, change.bit is None]
        state: dict[str, Vec] = {}
        for edge in range(last + 1):
            if change.bit is not None and not state and not any(
                n not in self.drivers or change.place in self.active[n, edge] for n in owners
            ):
                if self._verdict({}, edge) is not Tri.TRUE:
                    return False
                continue
            before = self._settle(state, edge, BEFORE, owners, change)
            if self.phase is BEFORE and self._verdict(before, edge) is not Tri.TRUE:
                return False
            state = self._clock(before, edge, owners, change)
            settled = self._settle(state, edge, SETTLED, owners, change)
            if self.phase is SETTLED and self._verdict(settled, edge) is not Tri.TRUE:
                return False
            state = self._kept(state, settled)
        return True

    def _tried_always(self, change: _Change, last: int) -> bool:
        try:
            return self._always(change, last)
        except _Unsettled:
            return False

    def _tried(self, change: _Change, edges: tuple[int, ...], last: int) -> Tri:
        try:
            return self._during(change, edges, last)
        except _Unsettled:
            return Tri.UNKNOWN

    def _during(self, change: _Change, edges: tuple[int, ...], last: int) -> Tri:
        """Whether the change, applied at ``edges`` only, repairs the run up to ``last``.

        A combinational result settles after an edge and is still there before the next.
        """
        owners = self.owners[change.place, change.bit is None]
        chosen, state = set(edges), dict[str, Vec]()
        for edge in range(edges[0], last + 1):
            held = owners if edge - 1 in chosen else ()
            before = self._settle(state, edge, BEFORE, held, change) if state or held else {}
            if self.phase is BEFORE and (verdict := self._verdict(before, edge)) is not Tri.TRUE:
                return verdict
            now = owners if edge in chosen else ()
            state = self._clock(before, edge, now, change)
            after = self._settle(state, edge, SETTLED, now, change) if state or now else {}
            if self.phase is SETTLED and (verdict := self._verdict(after, edge)) is not Tri.TRUE:
                return verdict
            state = self._kept(state, after)
            if edge > edges[-1] and not state and edge < last:
                return Tri.FALSE  # the difference died out, so the failure is unchanged
        return Tri.TRUE

    # ---- the search -------------------------------------------------------

    def run(self) -> tuple[RepairSearch, tuple[Diagnostic, ...]]:
        last = max(self.want) if self.options.open_loop else self.failing
        self.calibrate(last)
        first = next((e for e in sorted(self.want) if self._verdict({}, e) is not Tri.TRUE), None)
        if first != self.failing:
            raise _Stop("REPAIR_NOT_APPLICABLE", "the golden values do not first differ at the reported failure")
        self.evaluations = 0
        found, notes = _Found(), list[Diagnostic]()
        try:
            for place, start in self._by_activity():
                if self._repairs_once(place, start):
                    found.once.add(place)
            if self.options.open_loop:
                self._search_always(found, last)
        except _Spent:
            found.every.clear()
            notes.append(Diagnostic(
                code="REPAIR_SEARCH_LIMIT",
                message=f"the search for repairing changes stopped after {self.options.max_evaluations} evaluations; "
                "only the least active lines were tried",
            ))
        search = RepairSearch(complete=not notes, open_loop=self.options.open_loop, candidates=self._candidates(found))
        self._check_time()
        return search, tuple(notes)

    def _spend(self) -> None:
        self._check_time()
        if self.evaluations > self.options.max_evaluations:
            raise _Spent

    def _check_time(self) -> None:
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise _Stop("REPAIR_TIME_LIMIT", "the search for a repairing change exceeded its time limit")

    def _up_to_failure(self, place: Place) -> list[int]:
        return sorted(e for e in self.cycles[place] if e <= self.failing)

    def _by_activity(self) -> list[tuple[Place, list[int]]]:
        """Places active within ``window`` cycles of the failure, in the order they are ranked."""
        last = len(self.slice_ranks) + 1
        found = [(place, self._up_to_failure(place)) for place in self.cycles]
        recent = [(p, edges) for p, edges in found if edges and edges[-1] >= self.failing - self.options.window]
        return sorted(recent, key=lambda item: (len(item[1]), self.slice_ranks.get(item[0], last), item[0]))

    def _repairs_once(self, place: Place, edges: list[int]) -> bool:
        window, low = self.options.window, max(0, self.failing - self.options.window)
        # A qualifying run ends at or after low. Include one extra edge
        # before the earliest possible start to reject a longer active run.
        recent = edges[bisect_left(edges, low - window):]
        for kind in (None, "value"):
            widths: set[int | None] = set()
            runs: list[list[int]] = []
            for edge in recent:
                self._check_time()
                active = {w for p, w in self.live[edge] if p == place and (w is None) == (kind is None)}
                if not active:
                    continue
                widths.update(active)
                if not runs or runs[-1][-1] != edge - 1:
                    runs.append([])
                runs[-1].append(edge)
            events = [tuple(r) for r in runs if 1 < len(r) <= window and r[-1] >= low]
            events += [(e,) for r in runs for e in r if e >= low]
            for event in sorted(events, key=lambda ev: (-ev[-1], len(ev))):
                self._spend()
                if kind is None:
                    if self._tried(_Change(place, None), event, self.failing) is Tri.TRUE:
                        return True
                    continue
                # If even an unknown result leaves the failure in place, no bit can repair it.
                if self._tried(_Change(place, "x"), event, self.failing) is Tri.FALSE:
                    continue
                for bit in range(max(w for w in widths if w is not None)):
                    self._spend()
                    if self._tried(_Change(place, bit), event, self.failing) is Tri.TRUE:
                        return True
        return False

    def _search_always(self, found: _Found, last: int) -> None:
        for (place, condition), owners in self.owners.items():
            if not any(n in self.drivers for n in owners) or not self._up_to_failure(place):
                continue
            widths = [w for e in self.cycles[place] for p, w in self.live[e] if p == place and w is not None]
            bits: Iterable[Bit] = (None,) if condition else range(max(widths, default=0))
            for bit in bits:
                self._spend()
                if self._tried_always(_Change(place, bit), last):
                    found.every.setdefault(place, []).append(bit)

    def _candidates(self, found: _Found) -> tuple[RepairCandidate, ...]:
        observed = self.failing + 1
        out = []
        for place in found.once | set(found.every):
            source, line, end = place
            names = {n for key in (True, False) for n in self.owners.get((place, key), ()) if n in self.drivers}
            target = min(names, key=lambda n: ("[" in n, n))
            out.append(RepairCandidate(
                location=SourceSpan(source_id=source, line=line, end_line=end),
                signal_path=f"{self.scope}.{target}",
                every_execution=tuple("condition" if b is None else f"bit {b}" for b in found.every.get(place, ())),
                one_execution=place in found.once,
                active_cycles=len(self._up_to_failure(place)),
                observed_cycles=observed,
            ))
        return tuple(sorted(out, key=lambda c: (c.active_cycles, c.location.source_id, c.location.line, c.location.end_line)))


def _altered(value: str, bit: Bit) -> str:
    if bit == "x":
        return "x" * len(value)
    if not isinstance(bit, int) or bit >= len(value):
        return value
    at = len(value) - 1 - bit
    return value[:at] + {"0": "1", "1": "0"}.get(value[at], value[at]) + value[at + 1:]


def _written(assign: GuardedAssign, bits: str, value: str, width: int) -> str:
    if assign.full_write:
        return value[-width:]
    assert assign.written is not None
    offset, size = assign.written
    return bits[:offset] + value[-size:] + bits[offset + size:]

