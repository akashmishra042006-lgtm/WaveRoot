"""Measure the proposed shared-write links on the traces collect.py saved.

Signs and groups every saved run with the product's own code and today's
ranking, then applies ``shared.py``. Rows say how often the link joins one bug's
clusters and how often it joins two different bugs. See README.md.
"""
import argparse
import collections
import itertools
import json
import statistics
import time
from multiprocessing import Pool
from pathlib import Path

from docs.track_b_ranking import replay
from docs.track_b_ranking.shared import links, summarize
from src.causal import SliceOptions, analyze_failure
from src.causal import backward_slicer as bs
from src.cluster.canonicalize import SourceIndex
from src.cluster.contracts import SignatureKind
from src.cluster.grouper import group
from src.cluster.signature import sign_report
from src.contracts import FailureAnchor
from src.waveform import VcdWaveformProvider, parse_vcd

SEEN: dict = {}


def _rank(sl, anchor):
    """Today's order, unchanged, noting the trail on the side."""
    gaps: collections.Counter = collections.Counter()
    start = time.perf_counter()
    found = replay.trails(sl, anchor, gaps)
    SEEN["ms"] = 1e3 * (time.perf_counter() - start)
    reset = sl._local(sl._options.reset_path) if sl._options.reset_path else None
    writes = set()
    for key in itertools.chain(*found):
        value = sl._sample(reset, key[1], replay.BEFORE) if reset else None
        if value is not None and value.bits == sl._options.reset_active:
            continue  # a reset write is where a trail ends
        node = sl._nodes.get(key)
        if node is None or node.location is None:
            gaps["outside_slice"] += 1
            continue
        writes.add((node.location.line, node.location.end_line, key[0].rsplit(".", 1)[-1]))
    SEEN.update(writes=writes, gaps=dict(gaps))
    return replay.ORIG(sl, anchor)


def one(d: Path):
    j = json.loads((d / "in.json").read_text())
    options = SliceOptions(trace_scope=j["trace_scope"], reset_path=j["reset_path"], reset_active=j["reset_active"],
                           case_id=j["case_id"], include_waveform=False, synthesize_assertion=False)
    SEEN.clear()
    SEEN.update(writes=set(), gaps={"not_ranked": 1}, ms=0.0)
    root = Path(j["root"])
    failure = FailureAnchor.model_validate_json(json.dumps(j["failure"]))
    provider = VcdWaveformProvider(parse_vcd((d / "t.vcd").read_text()))
    reports, took = [], []
    for ranker in (replay.ORIG, _rank):
        bs._Slicer._rank = ranker
        start = time.perf_counter()
        reports.append(analyze_failure(failure, provider, [Path(s) for s in j["sources"]], root=root, options=options))
        took.append(1e3 * (time.perf_counter() - start))
    report = reports[1]
    if report != reports[0]:
        raise SystemExit(f"{d.name}: recording the trail changed the report")
    signed = sign_report(report, test_name=d.name, artifact_path=d.name, anchor_source=None,
                         report_path=f"{d.name}/report.json", sources=SourceIndex(root), trace_scope=j["trace_scope"])
    # Lines, not text, identify a write here: the sets are different versions of
    # one file, and a line keeps "both bugs in one version" representable.
    file = report.sources[0].path if report.sources else "?"
    return j["label"], signed, {(file, *w) for w in SEEN["writes"]}, SEEN["gaps"], (SEEN["ms"], took[0])


def bug(label: str) -> str:
    return label.rsplit(".", 1)[0]


def show(writes) -> str:
    if writes is None:
        return "no trail"
    return ", ".join(f"{w[3]}:{w[1]}" for w in sorted(writes)) or "none in common"


def batch(name: str, rows) -> None:
    trail = {s.member.key(): w for _, s, w, *_ in rows}
    truth = {s.member.key(): bug(label) for label, s, *_ in rows}
    clusters = [c for c in group([s for _, s, *_ in rows]) if c.signature.kind is SignatureKind.ROOT_CAUSE]
    print(f"\n### {name}: {len(rows)} runs, {len(clusters)} root-cause clusters\n")
    print("| Cluster | Top suspect | Runs | With a trail | Bugs in it | On every trail | Same register as |")
    print("| --- | --- | --- | --- | --- | --- | --- |")
    names = {c.signature.signature_id: f"#{i}" for i, c in enumerate(clusters, 1)}
    info, bugs = {}, {}
    for c in clusters:
        sid, cone = c.signature.signature_id, c.signature.normalized_cone
        info[sid] = summarize(trail[m.key()] for m in c.members)
        bugs[sid] = {truth[m.key()] for m in c.members}
        print(f"| {names[sid]} | {cone.signal_stem.rsplit('.', 1)[-1]}:{cone.line_start} | {info[sid].runs} "
              f"| {info[sid].runs_with_trail} | {', '.join(sorted(bugs[sid]))} | {show(info[sid].on_every_trail)} "
              f"| {', '.join(names[o] for o in c.same_register_as) or '-'} |")
    shared = links(info)
    score: collections.Counter = collections.Counter()
    for a, b in itertools.combinations(sorted(info), 2):
        pure = len(bugs[a]) == len(bugs[b]) == 1
        same = "a mixed cluster" if not pure else "one bug" if bugs[a] == bugs[b] else "different bugs"
        score[same, "pairs"] += 1
        score[same, "register"] += b in next(c for c in clusters if c.signature.signature_id == a).same_register_as
        score[same, "writes"] += (a, b) in shared
        if (a, b) in shared:
            print(f"\n- {" and ".join(sorted((names[a], names[b])))} share {show(shared[a, b])} ({same})", end="")
    print()
    for same in ("one bug", "different bugs", "a mixed cluster"):
        print(f"- {same}: {score[same, 'pairs']} pairs; same register {score[same, 'register']}; "
              f"shared writes {score[same, 'writes']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("work", type=Path, help="the directory collect.py wrote")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    caps = sorted(d for d in (args.work / "caps").iterdir() if (d / "in.json").exists())
    with Pool(args.workers) as pool:
        rows = pool.map(one, caps, chunksize=2)
    print("| Set | Runs | With a trail | Why a trail stopped (runs) | Runs without a trail (reasons) |\n| --- | --- | --- | --- | --- |")
    for name in sorted({r[0] for r in rows}):
        mine = [r for r in rows if r[0] == name]
        why = collections.Counter(k for r in mine if r[2] for k in r[3])
        none = collections.Counter("+".join(sorted(r[3])) or "no gap" for r in mine if not r[2])
        print(f"| {name} | {len(mine)} | {sum(bool(r[2]) for r in mine)} | {dict(why)} | {dict(none)} |")
    trail_ms, total_ms = zip(*(r[4] for r in rows))
    print(f"\nEvery report is identical with and without the trail ({len(rows)} runs). Trail search: median "
          f"{statistics.median(trail_ms):.1f} ms, max {max(trail_ms):.1f} ms, against a whole analysis of median "
          f"{statistics.median(total_ms):.1f} ms.")

    def pick(*names):
        return [r for r in rows if bug(r[0]) in names or r[0] in names]
    fifo = "case_01_fifo_wrap"
    batch("shipped FIFO bug", pick(fifo))
    batch("restyled FIFO, same bug", pick("styleOmit"))
    batch("opposite FIFO bug", pick("styleExtra"))
    batch("bug B alone", pick("fifoB"))
    batch("shipped bug and bug B", pick(fifo, "fifoB"))
    batch("restyled and opposite bug", pick("styleOmit", "styleExtra"))
    batch("the four cases", [r for r in rows if r[0].startswith("case_")])


if __name__ == "__main__":
    main()
