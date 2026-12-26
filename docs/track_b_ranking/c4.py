"""Score gate rule C4 and the #125 fallback (C4-B) on development runs, per ranking.

Every run is signed and grouped with the product's own code, once per ranking:
- ``today``: the shipped order.
- ``run``:   suspects that ``repair.py`` finds consistent with the full golden run first.
- ``batch``: as ``run``, but when several places explain a run, the one that
  explains the most failing runs of the same RTL goes first.
- ``every``: a place counts only if one same change there explains every failing
  run of that RTL, and there are at least two. Otherwise, today's order.

C4-B is the fallback as #125 words it: at most two rank-1 registers per bug, and
the second must feed the comparison that failed.
"""
import argparse
import collections
import json
from multiprocessing import Pool
from pathlib import Path

from docs.track_b_ranking import repair
from docs.track_b_ranking.repair import TRUTH, explain
from src.causal.ast_graph import build_design_graph
from src.causal import SliceOptions, analyze_failure
from src.causal import expr as ir
from src.cluster.canonicalize import SourceIndex
from src.cluster.contracts import SignatureKind
from src.cluster.grouper import group
from src.cluster.signature import sign_report
from src.contracts import CausalNode, CausalReport, EdgeType, FailureAnchor, SourceSpan, SuspectLocation
from src.waveform import VcdWaveformProvider, parse_vcd

MODES = ("today", "run", "batch", "every")


def analyzed(d: Path):
    j, _, places, why = explain(d)
    targets, changes = dict(repair.TARGETS), set(repair.CHANGES)
    options = SliceOptions(trace_scope=j["trace_scope"], reset_path=j["reset_path"], reset_active=j["reset_active"],
                           case_id=j["case_id"], include_waveform=False, synthesize_assertion=False)
    report = analyze_failure(FailureAnchor.model_validate_json(json.dumps(j["failure"])),
                             VcdWaveformProvider(parse_vcd((d / "t.vcd").read_text())),
                             [Path(s) for s in j["sources"]], root=Path(j["root"]), options=options)
    return d, j, report, places["full"], (targets, changes)


def promote(report: CausalReport, wanted: list[tuple[int, int]], targets: dict, j: dict,
            provider: VcdWaveformProvider) -> CausalReport:
    """``report`` with the suspects at ``wanted`` first, adding any the slice never listed.

    An added suspect points at the signal its line decides, observed at the
    failure. The result must pass the real contract.
    """
    listed = {(s.location.line, s.location.end_line): s for s in reversed(report.suspects) if s.location}
    nodes, front = list(report.nodes), []
    assert report.failure is not None
    seen = report.failure.observation
    source = next(s.id for s in report.sources if "/rtl/" in f"/{s.path}" or len(report.sources) == 1)
    for n, place in enumerate(wanted):
        if place in listed:
            front.append(listed[place])
            continue
        path = f"{j['trace_scope']}.{targets[place]}"
        span = SourceSpan(source_id=source, line=place[0], end_line=place[1])
        node = next((x for x in nodes if x.signal_path == path), None)
        if node is None:
            try:
                value = provider.get_value_at(path, seen.time_ps, phase=seen.phase)
            except Exception:
                value = None  # an untraced array element: observed as nothing, never guessed
            node = CausalNode(id=f"added{n}", signal_path=path, observation=seen, value=value, location=span)
            nodes.append(node)
        front.append(SuspectLocation(id=f"a{n}", rank=1, node_id=node.id, location=span,
                                     reason="Changing this line alone explains every expected output of the run."))
    chosen = {s.id for s in front}
    ranked = [*front, *(s for s in report.suspects if s.id not in chosen)]
    data = report.model_copy(update={"nodes": tuple(nodes), "suspects": tuple(
        s.model_copy(update={"rank": i, "id": f"s{i}"}) for i, s in enumerate(ranked, 1))})
    return CausalReport.model_validate_json(data.model_dump_json())


def fan_in(sources: list[Path], root: Path, signal: str) -> set[str]:
    """Registers read by ``signal`` through combinational logic only (itself, if a register)."""
    design = build_design_graph(sources, root=root)
    found, todo, seen = set(), [signal], set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        for driver in design.drivers.get(name, ()):
            if driver.edge_type is EdgeType.SEQUENTIAL:
                found.add(name)
                continue
            for a in driver.assigns:
                for e in [a.rhs, *(o for g in a.guards for o in ir.guard_operands(g))]:
                    todo += [r.signal for r in ir.collect_reads(e)]
    return found


def score(rows: list, mode: str) -> dict:
    """C4, C4-B and the true-line share for one bug's failing runs."""
    support = collections.Counter(p for _, _, _, places, _ in rows for p in places)
    shared = set.intersection(*(changes for *_, (_, changes) in rows)) if len(rows) > 1 else set()
    signed, tops = [], {}
    for d, j, report, places, (targets, _) in rows:
        if mode == "every":
            places = {p: n for p, n in places.items() if any(c.place == p for c in shared)}
        lines = [(s.location.line, s.location.end_line) for s in report.suspects if s.location]
        at = {p: lines.index(p) if p in lines else 1 << 30 for p in places}
        wanted = sorted(places, key=lambda p: (-support[p] if mode in ("batch", "every") else 0, places[p], at[p]))
        ranked = report if mode == "today" or not wanted else promote(
            report, wanted, targets, j, VcdWaveformProvider(parse_vcd((d / "t.vcd").read_text())))
        tops[d.name] = ranked.suspects[0].location.line if ranked.suspects and ranked.suspects[0].location else None
        signed.append(sign_report(ranked, test_name=d.name, artifact_path=d.name, anchor_source=None,
                                  report_path=f"{d.name}/report.json", sources=SourceIndex(Path(j["root"])),
                                  trace_scope=j["trace_scope"]))
    clusters = [c for c in group(signed) if c.signature.kind is SignatureKind.ROOT_CAUSE]
    ids = [c.signature.signature_id for c in clusters]
    c4 = len(clusters) == 1 or (len(clusters) == 2 and ids[1] in clusters[0].same_register_as)
    runs = {d.name: j for d, j, *_ in rows}
    by_register = collections.defaultdict(list)
    for c in clusters:
        by_register[c.signature.normalized_cone.signal_stem.rsplit(".", 1)[-1]] += [m.artifact_path for m in c.members]
    order = sorted(by_register, key=lambda r: (-len(by_register[r]), r))
    c4b = 1 <= len(order) <= 2
    if c4b and len(order) == 2:
        for name in by_register[order[1]]:
            j = runs[name]
            c4b &= order[1] in {s.rsplit(".", 1)[-1].split("[")[0] for s in fan_in(
                [Path(s) for s in j["sources"]], Path(j["root"]), j["failure"]["signal_path"].removeprefix(j["trace_scope"] + "."))}
    truth = truth_of(rows[0][1]["label"])
    return {"clusters": len(clusters), "registers": order, "C4": c4, "C4-B": c4b,
            "true": sum(t in truth for t in tops.values()), "runs": len(rows), "tops": dict(collections.Counter(tops.values()))}


def truth_of(label: str) -> set[int]:
    if label.startswith(("mut.", "two.")):
        return {int(n) for n in label.split(".")[4].split("+")}
    return next(v for k, v in TRUTH.items() if label.startswith(k))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("works", type=Path, nargs="+")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--min-runs", type=int, default=2, help="bugs with fewer failing runs cannot split")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    caps = sorted(d for w in args.works for d in (w / "caps").iterdir() if (d / "in.json").exists())
    with Pool(args.workers) as pool:
        rows = pool.map(analyzed, caps, chunksize=1)
        by = collections.defaultdict(list)
        for r in rows:
            by[r[1]["label"]].append(r)
        kept = {k: v for k, v in sorted(by.items()) if len(v) >= args.min_runs}
        found = pool.starmap(score, [(v, m) for v in kept.values() for m in MODES], chunksize=2)
    table = {k: dict(zip(MODES, found[i * len(MODES):(i + 1) * len(MODES)])) for i, k in enumerate(kept)}
    if args.json:
        args.json.write_text(json.dumps(table, indent=1))
    print("| Group | Bugs | " + " | ".join(f"C4 {m} | C4-B {m} | true line first {m}" for m in MODES) + " |")
    print("| --- " * (2 + 3 * len(MODES)) + "|")
    groups = collections.defaultdict(list)
    for k in table:
        parts = k.split(".")
        groups[f"{parts[0]} {parts[2]}" if parts[0] in ("mut", "two") else k].append(k)
    for name, ks in groups.items():
        cells = []
        for m in MODES:
            s = [table[k][m] for k in ks]
            cells += [str(sum(x["C4"] for x in s)), str(sum(x["C4-B"] for x in s)),
                      f"{sum(x['true'] for x in s)}/{sum(x['runs'] for x in s)}"]
        print(f"| {name} | {len(ks)} | " + " | ".join(cells) + " |")
    for m in MODES[1:]:
        for what, worse in (("C4 lost", lambda t: t["today"]["C4"] and not t[m]["C4"]),
                            ("true line first in fewer runs", lambda t: t[m]["true"] < t["today"]["true"])):
            print(f"{m}: {what}: {[k for k in table if worse(table[k])]}")
    for m in MODES:
        for rule in ("C4", "C4-B"):
            bad = [k for k in table if table[k][m][rule] and table[k][m]["true"] == 0]
            print(f"{m}: {rule} passes {sum(t[m][rule] for t in table.values())} of {len(table)} bugs, "
                  f"{len(bad)} of them with the true line first in no run")


if __name__ == "__main__":
    main()
