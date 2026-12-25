"""Prototype of golden-free ranking (#125), replayed on the traces collect.py saved.

A design-note experiment, not product code: it patches ``_Slicer._rank`` in
process and changes nothing in ``src/``. See README.md.

From the failing observation, find single bits whose flip would have produced the
expected value, and follow each back through logic and registers. A register write
that merely passes the followed bit through is not where the value was set.
"""
import argparse
import collections
import json
from multiprocessing import Pool
from pathlib import Path

from src.causal import SliceOptions, analyze_failure
from src.causal import backward_slicer as bs
from src.causal import expr as ir
from src.causal import fourstate as fs
from src.causal.fourstate import Tri, Vec
from src.contracts import EdgeType, FailureAnchor, SamplingPhase
from src.waveform import VcdWaveformProvider, parse_vcd

BEFORE, SETTLED = SamplingPhase.BEFORE, SamplingPhase.SETTLED
MAX_STEPS = 400


def flip(bits, i):
    return bits[:i] + ("1" if bits[i] == "0" else "0") + bits[i + 1:]


def run_driver(driver, lookup, old):
    """Value of the driver's target after one execution, and the last write that ran."""
    bits, last = old, None
    for a in driver.assigns:
        t = fs.tri_and(*[ir.evaluate_guard(x, lookup) for x in a.guards])
        if t is Tri.UNKNOWN:
            return None, None
        if t is Tri.FALSE:
            continue
        v = ir.evaluate(a.rhs, lookup).bits
        if a.full_write:
            bits = v
        elif a.written is not None:
            o, w = a.written
            bits = bits[:o] + v[-w:] + bits[o + w:]
        else:
            return None, None
        last = a
    return bits, last


def explicit(a):
    """The write states bits by position (a concat/select/constant), not by arithmetic."""
    def arith(e):
        return isinstance(e, ir.Binary) or any(arith(c) for c in ir.children(e))
    return not arith(a.rhs)


def trails(sl, anchor, gaps=None):
    """(computing origins, explicit pass-throughs, arithmetic pass-throughs) as node keys.

    ``gaps``, when given, counts why the search could not follow something. It
    never changes the result.
    """
    gap = collections.Counter() if gaps is None else gaps
    want = sl._failure.expected
    got = sl._sample(*anchor)
    compute, stated, passed = {}, {}, {}
    if want is None or got is None or set(want.bits + got.bits) - set("01") or want.width != got.width:
        gap["failure_value"] += 1  # X/Z, or no expected value to flip towards
        return compute, stated, passed
    todo, seen = collections.deque([(anchor, want.bits)]), set()
    while todo and len(seen) < MAX_STEPS:
        key, desired = todo.popleft()
        if (key, desired) in seen:
            continue
        seen.add((key, desired))
        sig, cyc, ph = key
        drivers = sl._design.drivers.get(sig, ())
        if len(drivers) != 1 or drivers[0].unsupported or drivers[0].intermediate:
            if drivers:  # none at all is an input: a natural end
                gap["driver"] += 1
            continue
        d = drivers[0]
        seq = d.edge_type is EdgeType.SEQUENTIAL
        if seq and ph is BEFORE:  # carry to the previous edge
            if cyc > 0 and (cyc - 1) in sl._times:
                todo.append(((sig, cyc - 1, SETTLED), desired))
            continue
        at = BEFORE if seq else ph
        look = sl._lookup(cyc, at)
        oldv = sl._sample(sig, cyc, BEFORE) if seq else None
        now = sl._sample(*key)
        if now is None or (seq and oldv is None):
            gap["unobserved"] += 1
            continue
        old = oldv.bits if seq else "x" * now.width
        base, last = run_driver(d, look, old)
        if base != now.bits:
            gap["replay_mismatch"] += 1
            continue
        names = {sig: 1} if seq else {}
        for a in d.assigns:
            for e in [a.rhs, *(o for x in a.guards for o in ir.guard_operands(x))]:
                for r in ir.collect_reads(e):
                    names[r.signal] = 1
        flips = [i for i in range(now.width) if now.bits[i] != desired[i]]
        self_copy = False
        found = False
        for n in names:
            v = sl._sample(n, cyc, at)
            if v is None or set(v.bits) - set("01") or v.width > 256:
                gap["operand_value"] += 1
                continue
            for i in range(v.width):
                fv = flip(v.bits, i)

                def flipped(s, n=n, fv=fv):
                    return Vec(fv) if s == n else look(s)
                res, _ = run_driver(d, flipped, fv if (seq and n == sig) else old)
                if res != desired:
                    continue
                found = True
                if not seq:
                    todo.append(((n, cyc, at), fv))
                elif n == sig and flips == [i] and now.bits[i] == v.bits[i]:
                    self_copy = True
                    todo.append(((n, cyc, at), fv))
        if not found and not seq:
            gap["no_single_bit"] += 1
        if seq and last is not None:
            if self_copy:
                (stated if explicit(last) else passed)[key] = 1
            else:
                compute[key] = 1
    if todo:
        gap["step_limit"] += 1
    return compute, stated, passed


ORIG = bs._Slicer._rank
STATE = {"mode": "off", "info": {}}


def rank(sl, anchor):
    if STATE["mode"] == "off":
        return ORIG(sl, anchor)
    compute, stated, passed = trails(sl, anchor)
    reset = 0
    path = sl._options.reset_path
    rs = sl._local(path) if path else None
    for k in list(compute):  # a reset write is where a trail ends, not an origin
        v = sl._sample(rs, k[1], BEFORE) if rs else None
        if v is not None and v.bits == sl._options.reset_active:
            compute.pop(k)
            reset += 1
    m = STATE["mode"]
    front = compute or stated
    STATE["info"] = dict(compute=len(compute), stated=len(stated), passed=len(passed), reset=reset)
    STATE["info"]["lines"] = sorted({sl._nodes[k].location.line for k in (*compute, *stated, *passed) if k in sl._nodes and sl._nodes[k].location})
    if m == "D":  # computing origins only; pass-throughs are left alone
        front, passed = compute, {}
    if not front:
        return ORIG(sl, anchor)
    distances = sl._distances

    def patched(a):  # changes the order only; a real fix must keep true distances in the text
        h, b, t, v = distances(a)
        if m in "AD":  # computing origins, else explicit pass-throughs
            off = {k: -10_000 for k in front}
        elif m == "B":  # computing origins, then explicit pass-throughs
            off = {**{k: -10_000 for k in stated}, **{k: -20_000 for k in compute}}
        else:  # C: explicit pass-throughs, then computing origins
            off = {**{k: -20_000 for k in stated}, **{k: -10_000 for k in compute}}
        b = {k: n + off.get(k, 10_000 if k in passed else 0) for k, n in b.items()}
        return h, b, t, v
    sl._distances = patched
    try:
        return ORIG(sl, anchor)
    finally:
        sl._distances = distances


bs._Slicer._rank = rank
TRUTH = {"case_01": {38}, "fifoB": {40}, "styleOmit": {38}, "styleExtra": {46}, "case_02": {30, 31, 32}, "case_03": {22}, "case_04": {18, 19, 20, 21}}


def one(d):
    j = json.loads((d / "in.json").read_text())
    p = VcdWaveformProvider(parse_vcd((d / "t.vcd").read_text()))
    f = FailureAnchor.model_validate_json(json.dumps(j["failure"]))
    o = SliceOptions(trace_scope=j["trace_scope"], reset_path=j["reset_path"], reset_active=j["reset_active"],
                     case_id=j["case_id"], include_waveform=False, synthesize_assertion=False)
    row = [j["label"], j["schedule"], f.observation.cycle, f.signal_path.split(".")[-1]]
    truth = next(v for k, v in TRUTH.items() if j["label"].startswith(k))
    STATE["info"] = {}
    for mode in ("off", "A", "B", "C", "D"):
        STATE["mode"] = mode
        r = analyze_failure(f, p, [Path(s) for s in j["sources"]], root=Path(j["root"]), options=o)
        spans = [(s.location.line, s.location.end_line) if s.location else None for s in r.suspects]
        pos = next((i + 1 for i, l in enumerate(spans) if l and any(l[0] <= t <= l[1] for t in truth)), None)
        row += [spans[0][0] if spans and spans[0] else None, pos]
    return row + [STATE["info"]]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("work", type=Path, help="the directory collect.py wrote")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    caps = sorted(d for d in (args.work / "caps").iterdir() if (d / "in.json").exists())
    with Pool(args.workers) as pool:
        rows = pool.map(one, caps, chunksize=2)
    modes = ("today", "A", "B", "C", "D")
    print("| Set | Runs | " + " | ".join(modes) + " | first suspects under A | runs worse under A | lines on every trail | runs with a trail |")
    print("| --- " * (len(modes) + 6) + "|")
    by = collections.defaultdict(list)
    for r in rows:
        by[r[0]].append(r)
    for label, rs in sorted(by.items()):
        first = [str(sum(r[5 + 2 * i] == 1 for r in rs)) for i in range(len(modes))]
        lines = dict(collections.Counter(r[6] for r in rs).most_common())
        worse = sum((r[7] or 99) > (r[5] or 99) for r in rs)
        trails_ = [set(r[-1]["lines"]) for r in rs if r[-1].get("lines")]
        common = sorted(set.intersection(*trails_)) if trails_ else []
        print(f"| {label} | {len(rs)} | " + " | ".join(first) + f" | {lines} | {worse} | {common} | {len(trails_)} |")


if __name__ == "__main__":
    main()
