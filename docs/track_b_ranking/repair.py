"""Experiment: rank a line by whether changing it alone would explain the whole run.

One failing value cannot say whether ``wptr`` missed a toggle or ``rptr`` made an
extra one. The other expected values can. For each statement and each ``if``,
replay the design from the trace's inputs with that one place changed the same
way every time it runs (one result bit inverted, or the condition negated), and
compare every output with the golden model. A place is *consistent* when some
single change removes the failure and breaks nothing.

Two amounts of evidence are measured separately:
- ``prefix``: golden values up to and including the first failure. These always
  apply, because the inputs up to there were produced by correct outputs.
- ``full``: the whole golden run. Valid only for an open-loop testbench, whose
  inputs do not react to the outputs (true of these four cases).

Nothing is ranked when the unchanged replay does not reproduce the trace exactly.
Experiment code, not product code. See README.md.
"""
import argparse
import collections
import dataclasses
import importlib
import json
from collections.abc import Iterator
from multiprocessing import Pool
from pathlib import Path

from src.causal import SliceOptions, analyze_failure
from src.causal import expr as ir
from src.causal import fourstate as fs
from src.causal.ast_graph import DesignGraph, build_design_graph
from src.causal.fourstate import Tri, Vec
from src.contracts import EdgeType, FailureAnchor, SamplingPhase, SourceSpan
from src.waveform import VcdWaveformProvider, parse_vcd

BEFORE, SETTLED = SamplingPhase.BEFORE, SamplingPhase.SETTLED
FIRST_EDGE_PS, PERIOD_PS = 5000, 10000  # benchmarks/*/manifest.json; an experiment-only shortcut
Place = tuple[int, int]  # first and last source line


class Abstain(Exception):
    """The replay cannot model this design or run."""


@dataclasses.dataclass(frozen=True)
class Change:
    """``bit`` of the value written at ``place`` inverted, or, if None, its condition negated."""

    place: Place
    bit: int | None


def place_of(span: SourceSpan | None) -> Place:
    if span is None:
        raise Abstain("no source location")
    return span.line, span.end_line or span.line


class Replay:
    def __init__(self, design: DesignGraph, provider: VcdWaveformProvider, scope: str) -> None:
        self.design, self.provider, self.scope = design, provider, scope
        self.drivers = {}
        for name, found in design.drivers.items():
            if len(found) != 1 or found[0].unsupported or found[0].intermediate:
                raise Abstain(f"{name}: driver not modeled")
            self.drivers[name] = found[0]
        self.regs = [n for n, d in self.drivers.items() if d.edge_type is EdgeType.SEQUENTIAL]
        self.inputs: dict[tuple[str, int, SamplingPhase], Vec | None] = {}
        self.edges = 0
        while self.traced(next(iter(self.drivers)), self.edges, SETTLED) is not None:
            self.edges += 1

    def traced(self, name: str, edge: int, phase: SamplingPhase) -> Vec | None:
        key = (name, edge, phase)
        if key not in self.inputs:
            try:
                value = self.provider.get_value_at(f"{self.scope}.{name}", FIRST_EDGE_PS + PERIOD_PS * edge, phase=phase)
                self.inputs[key] = Vec(value.bits)
            except Exception:
                self.inputs[key] = None
        return self.inputs[key]

    def changes(self) -> list[Change]:
        found: dict[Change, None] = {}
        for driver in self.drivers.values():
            for a in driver.assigns:
                for bit in range(a.rhs.width):
                    found[Change(place_of(a.span), bit)] = None
                for g in a.guards:
                    if g.kind in (ir.GuardKind.IF, ir.GuardKind.TERNARY) and g.span is not None:
                        found[Change(place_of(g.span), None)] = None
        return list(found)

    def target_of(self, place: Place) -> str:
        """The signal a place decides: chosen from the RTL alone, so it is the same in every run."""
        names = {n for n, d in self.drivers.items() for a in d.assigns
                 if place_of(a.span) == place or any(g.span is not None and place_of(g.span) == place for g in a.guards)}
        return min(names, key=lambda n: ("[" in n, n))

    def states(self, change: Change | None, fired: set[int] | None = None) -> Iterator[tuple[int, SamplingPhase, ir.Lookup]]:
        """Every (edge, phase, lookup) in time order, with ``change`` applied throughout."""
        state = {n: self.traced(n, 0, BEFORE) or fs.unknown(self.design.signals[n].width) for n in self.regs}

        def view(edge: int, phase: SamplingPhase, regs: dict[str, Vec]) -> ir.Lookup:
            memo: dict[str, Vec | None] = {}

            def look(name: str) -> Vec | None:
                if name in regs:
                    return regs[name]
                if name not in memo:
                    memo[name] = None  # a combinational loop reads as unavailable
                    memo[name] = (self.run(name, look, None, change, edge, fired) if name in self.drivers
                                  else self.traced(name, edge, phase))
                return memo[name]
            return look

        for edge in range(self.edges):
            before = view(edge, BEFORE, state)
            yield edge, BEFORE, before
            state = {n: self.run(n, before, state[n], change, edge, fired) for n in self.regs}
            yield edge, SETTLED, view(edge, SETTLED, state)

    def run(self, name: str, look: ir.Lookup, old: Vec | None, change: Change | None, edge: int,
            fired: set[int] | None) -> Vec:
        width = self.design.signals[name].width
        bits = old.bits if old is not None else "x" * width
        for a in self.drivers[name].assigns:
            verdicts, hit = [], False
            for g in a.guards:
                t = ir.evaluate_guard(g, look)
                if change is not None and change.bit is None and g.span is not None and place_of(g.span) == change.place:
                    t, hit = fs.tri_not(t), True
                verdicts.append(t)
            if hit and fired is not None:
                fired.add(edge)
            runs = fs.tri_and(*verdicts)
            if runs is Tri.FALSE:
                continue
            value = ir.evaluate(a.rhs, look).bits
            if change is not None and change.bit is not None and place_of(a.span) == change.place:
                i = len(value) - 1 - change.bit
                if i >= 0:
                    value = value[:i] + {"0": "1", "1": "0"}.get(value[i], value[i]) + value[i + 1:]
                    if fired is not None and runs is Tri.TRUE:
                        fired.add(edge)
            if a.full_write:
                new = value[-width:]
            elif a.written is not None:
                o, w = a.written
                new = bits[:o] + value[-w:] + bits[o + w:]
            else:
                raise Abstain(f"{name}: write position not modeled")
            bits = new if runs is Tri.TRUE else "".join(p if p == q else "x" for p, q in zip(bits, new))
        return Vec(bits)

    def check_unchanged(self) -> None:
        for edge, phase, look in self.states(None):
            for name in self.drivers:
                seen, mine = self.traced(name, edge, phase), look(name)
                if seen is not None and mine is not None and seen.bits != mine.bits:
                    raise Abstain(f"replay differs from the trace: {name} edge {edge} {phase.value} {seen.bits} {mine.bits}")


def golden_values(source: Path, schedule: str, scope: str) -> tuple[SamplingPhase, dict[int, dict[str, str]]]:
    """Expected output bits by clock edge, from the case's cycle-mode golden model."""
    case = next(p for p in source.parents if (p / "manifest.json").exists())
    manifest = json.loads((case / "manifest.json").read_text())
    module = importlib.import_module(manifest["golden"]["module"])
    cycle, _ = module.goldens_for(case / manifest["schedules"][schedule]["stim"])
    names = {s.name: s.path.rsplit(".", 1)[1] for s in cycle.header.signals}
    rows = [{names[n]: v for n, v in r.values.items()} for r in cycle.records]
    return cycle.header.sampling, {i: (r.epoch, r.cycle_index, rows[i]) for i, r in enumerate(cycle.records)}  # type: ignore[misc]


def on_edges(replay: Replay, records: dict, reset: str, active: str) -> dict[int, dict[str, str]]:
    """Map (epoch, cycle) to clock edges: an epoch starts at the first edge sampled out of reset."""
    out: dict[int, dict[str, str]] = {}
    index = {(e, c): v for e, c, v in records.values()}
    epoch, cycle, inside = -1, 0, False
    for edge in range(replay.edges):
        r = replay.traced(reset, edge, BEFORE)
        if r is None or r.bits == active:
            inside = False
            continue
        if not inside:
            epoch, cycle, inside = epoch + 1, 0, True
        if (epoch, cycle) in index:
            out[edge] = index[(epoch, cycle)]
        cycle += 1
    return out


def consistent(replay: Replay, change: Change | None, want: dict[int, dict[str, str]], phase: SamplingPhase,
               failing: int) -> tuple[bool, bool, int]:
    """(explains the prefix, explains the full run, edges changed up to the failure)."""
    fired: set[int] = set()
    prefix = False
    for edge, at, look in replay.states(change, fired):
        if at is not phase:
            continue
        for name, bits in want.get(edge, {}).items():
            got = look(name)
            if got is None or got.bits != bits:
                return prefix, False, len([e for e in fired if e <= failing])
        if edge == failing:
            prefix = True
    return prefix, True, len([e for e in fired if e <= failing])


def load(d: Path):
    j = json.loads((d / "in.json").read_text())
    provider = VcdWaveformProvider(parse_vcd((d / "t.vcd").read_text()))
    failure = FailureAnchor.model_validate_json(json.dumps(j["failure"]))
    sources = [Path(s) for s in j["sources"]]
    options = SliceOptions(trace_scope=j["trace_scope"], reset_path=j["reset_path"], reset_active=j["reset_active"],
                           case_id=j["case_id"], include_waveform=False, synthesize_assertion=False)
    return j, provider, failure, sources, options


TARGETS: dict[Place, str] = {}  # of the last explained run
CHANGES: set[Change] = set()  # those that explain the last explained run's full golden


def explain(d: Path) -> tuple[dict, list, dict[str, dict[Place, int]], str | None]:
    """(input record, today's suspects, consistent places with edges changed, why it abstained)."""
    TARGETS.clear()
    CHANGES.clear()
    j, provider, failure, sources, options = load(d)
    report = analyze_failure(failure, provider, sources, root=Path(j["root"]), options=options)
    found: dict[str, dict[Place, int]] = {"prefix": {}, "full": {}}
    try:
        design = build_design_graph(sources, root=Path(j["root"]))
        if design.top_module != j["trace_scope"].rsplit(".", 1)[1] and len(sources) > 1:
            dut = [s for s in sources if "/rtl/" in str(s)]
            design = build_design_graph(dut, root=Path(j["root"]))
        replay = Replay(design, provider, j["trace_scope"])
        replay.check_unchanged()
        phase, records = golden_values(sources[0], j["schedule"], j["trace_scope"])
        want = on_edges(replay, records, j["reset_path"].rsplit(".", 1)[1], j["reset_active"])
        failing = (failure.observation.time_ps - FIRST_EDGE_PS) // PERIOD_PS
        first = next((edge for edge, at, look in replay.states(None) if at is phase and any(
            (got := look(n)) is None or got.bits != bits for n, bits in want.get(edge, {}).items())), None)
        if first != failing:
            raise Abstain(f"golden first differs at edge {first}, the recorded failure is at {failing}")
        for change in replay.changes():
            prefix, full, edges = consistent(replay, change, want, phase, failing)
            if full:
                CHANGES.add(change)
            for name, ok in (("prefix", prefix), ("full", full)):
                if ok:
                    TARGETS[change.place] = replay.target_of(change.place)
                    found[name][change.place] = min(edges, found[name].get(change.place, 1 << 30))
    except Abstain as why:
        return j, list(report.suspects), found, str(why)
    return j, list(report.suspects), found, None


def order(suspects: list, places: dict[Place, int]) -> list[int]:
    """Suspect lines, explained ones first (fewest changed edges), then today's order."""
    lines = [s.location.line for s in suspects if s.location]
    best: dict[int, int] = {}
    for (line, *_), edges in places.items():
        best[line] = min(edges, best.get(line, 1 << 30))
    front = sorted(best, key=lambda n: (best[n], lines.index(n) if n in lines else 1 << 30, n))
    return front + [n for n in lines if n not in best]


TRUTH = {"case_01": {38}, "fifoB": {40}, "styleOmit": {38}, "styleExtra": {46}, "case_02": {30, 31, 32},
         "case_03": {22}, "case_04": {18, 19, 20, 21}}


def one(d: Path) -> dict:
    j, suspects, found, why = explain(d)
    truth = ({int(n) for n in j["label"].split(".")[4].split("+")} if j["label"].startswith(("mut.", "two."))
             else next(v for k, v in TRUTH.items() if j["label"].startswith(k)))
    row = {"label": j["label"], "schedule": j["schedule"], "abstained": why}
    for mode, places in (("today", {}), ("prefix", found["prefix"]), ("full", found["full"])):
        lines = order(suspects, places)
        row[mode] = lines[0] if lines else None
        row[f"{mode}_hit"] = bool(lines) and lines[0] in truth
        row[f"{mode}_holds_truth"] = any(a <= t <= b for a, b in places for t in truth)
        row[f"{mode}_places"] = {str(p[0]): n for p, n in places.items()}
    return row


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("work", type=Path, help="the directory collect.py wrote")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    caps = sorted(d for d in (args.work / "caps").iterdir() if (d / "in.json").exists())
    with Pool(args.workers) as pool:
        rows = pool.map(one, caps, chunksize=1)
    if args.json:
        args.json.write_text(json.dumps(rows, indent=1))
    by = collections.defaultdict(list)
    for r in rows:
        parts = r["label"].split(".")
        by[".".join(parts[:3]) if parts[0] in ("mut", "two") else r["label"]].append(r)
    print("| Set | Runs | Replayed | today | prefix | full | first lines today | first lines prefix | first lines full |")
    print("| --- " * 9 + "|")
    for label, rs in sorted(by.items()):
        firsts = [dict(collections.Counter(r[m] for r in rs).most_common()) for m in ("today", "prefix", "full")]
        print(f"| {label} | {len(rs)} | {sum(r['abstained'] is None for r in rs)} | "
              + " | ".join(str(sum(r[f"{m}_hit"] for r in rs)) for m in ("today", "prefix", "full"))
              + " | " + " | ".join(map(str, firsts)) + " |")
    for why, n in collections.Counter(r["abstained"] for r in rows if r["abstained"]).most_common(8):
        print(f"abstained x{n}: {why}")


if __name__ == "__main__":
    main()
