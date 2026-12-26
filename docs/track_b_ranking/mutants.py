"""Mechanical one-line mutants of the four development designs, to test repair.py broadly.

Every operator is applied wherever it matches in the *correct* RTL, and a seed
picks up to ``--per-case`` of them, so no bug is chosen by hand. Only the four
Phase 1 designs are used: PicoRV32 and fpu_adder have sealed bugs (#88) and are
never touched. Schedules come from their own namespace. Icarus runs them all.
"""
import argparse
import collections
import hashlib
import json
import re
from multiprocessing import get_context
from pathlib import Path

from benchmarks.common.cases import CASES
from benchmarks.mutation.select_sites import OPERATORS, blank_comments
from benchmarks.regression_suite import generate
from docs.track_b_ranking.collect import FIFO, fifo_mutants, job

NAMESPACE = "track_b_ranking/mutants1"
# "modeled": some single inverted bit or negated condition, applied every time, can undo it.
# "unmodeled": the right value differs from the wrong one by more than that, or by data.
EXTRA = (
    ("drop_not", r"~(?=\w)|!(?=\w)", "", "modeled"),
    ("negate_if", r"(?<=if \()(?=[^)])(.*)(?=\)( begin)?$)", r"!(\1)", "modeled"),
    ("stuck", r"(?<![\w])(\w+)(\s*)<= (?!\1;)[^;]+;", r"\1\2<= \1;", "unmodeled"),
    ("const_bit", r"(\d+'b[01]*)([01])\b", None, "modeled"),
    ("const_two", r"(?<='d)1\b", "2", "unmodeled"),
    ("wptr_for_rptr", r"\bwptr\b(?!\s*<=)", "rptr", "unmodeled"),
    ("rptr_for_wptr", r"\brptr\b(?!\s*<=)", "wptr", "unmodeled"),
    ("a_for_b", r"\bb\b(?=[ ;)])", "a", "unmodeled"),
    ("swap_arms", r"\? (\w+)\s*: (\w+);", r"? \2 : \1;", "unmodeled"),
)
OPS_MODELED = {"eq_to_ne", "ne_to_eq"}


def sites(text: str) -> list[tuple[str, str, int, str]]:
    """(operator, family, line, mutated text) for every place an operator applies."""
    lines, found = text.split("\n"), []
    table = [(o, p, r, "modeled" if o in OPS_MODELED else "unmodeled") for o, p, r in OPERATORS] + list(EXTRA)
    for number, code in enumerate(blank_comments(text)):
        if re.match(r"\s*(`|module|input|output|logic|\);|end)", code):
            continue
        for name, pattern, new, family in table:
            for m in re.finditer(pattern, code):
                put = (m.group(1) + ("1" if m.group(2) == "0" else "0")) if new is None else (
                    m.expand(new) if "\\" in new else new)
                line = code[:m.start()] + put + code[m.end():]
                if line != code:
                    found.append((name, family, number + 1, "\n".join([*lines[:number], line, *lines[number + 1:]])))
    return found


def for_icarus(manifest: Path) -> None:
    """Point the copied case at Icarus, which lacks ``break`` and ``$fgets`` into a string."""
    manifest.write_text(manifest.read_text().replace('"simulator": "verilator"', '"simulator": "icarus"'))
    tb = manifest.parent / "tb/tb.sv"
    text = tb.read_text()
    if "break;" in text:
        for old, new in (("  string line;", "  reg [8*256-1:0] line;"),  # as case_04's testbench does
                         ("    forever begin\n      @(negedge clk);", "    begin : drive forever begin\n      @(negedge clk);"),
                         ("    end\n    #2;", "    end end\n    #2;")):
            assert text.count(old) == 1, (tb, old)
            text = text.replace(old, new)
        tb.write_text(text.replace("break;", "disable drive;"))


def jobs(work: Path, per_case: int, schedules: int, doubles: int, namespace: str,
         known_schedules: int) -> list[tuple[Path, str, Path, str]]:
    generate.NAMESPACE = namespace  # never the graded suite's
    todo = []
    for case in CASES:
        text = case.rtl("correct").read_text()
        order = sorted(sites(text), key=lambda s: hashlib.sha256(f"{namespace}/{case.case_id}/{s[0]}/{s[2]}/{s[3]}".encode()).hexdigest())
        drawn = [generate.generate_schedule(case, i) for i in range(1, schedules + 1)]
        for n, (name, family, line, mutated) in enumerate(order[:per_case]):
            label = f"mut.{case.case_id[:7]}.{family}.{name}.{line}.{n}"
            manifest = generate.write_case(case, drawn, work / "rtl" / label)
            for_icarus(manifest)
            (manifest.parent / "rtl/mutant" / case.rtl("mutant").name).write_text(mutated)
            todo += [(work, label, manifest, s.name) for s in drawn]
        # Two bugs in one design: seeded pairs on different lines, applied together.
        pairs = [(x, y) for x, y in zip(order[::2], order[1::2]) if x[2] != y[2]][:doubles]
        for n, (x, y) in enumerate(pairs):
            lines, base, other = x[3].split("\n"), text.split("\n"), y[3].split("\n")
            lines[y[2] - 1] = other[y[2] - 1]
            assert sum(p != q for p, q in zip(base, lines)) == 2
            label = f"two.{case.case_id[:7]}.pairs.{x[0]}-{y[0]}.{x[2]}+{y[2]}.{n}"
            manifest = generate.write_case(case, drawn, work / "rtl" / label)
            for_icarus(manifest)
            (manifest.parent / "rtl/mutant" / case.rtl("mutant").name).write_text("\n".join(lines))
            todo += [(work, label, manifest, s.name) for s in drawn]
        # The bugs already studied, on schedules nobody has looked at.
        known = {f"{case.case_id}.fresh": case.rtl("mutant").read_text()} if known_schedules else {}
        if known and case.case_id == FIFO:
            known |= {f"{k}.fresh": v for k, v in fifo_mutants().items()}
        more = [generate.generate_schedule(case, i) for i in range(1, known_schedules + 1)]
        for label, rtl in known.items():
            manifest = generate.write_case(case, more, work / "rtl" / label)
            for_icarus(manifest)
            (manifest.parent / "rtl/mutant" / case.rtl("mutant").name).write_text(rtl)
            todo += [(work, label, manifest, s.name) for s in more]
        print(f"{case.case_id}: {len(order)} sites, {min(per_case, len(order))} used")
    return todo


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("work", type=Path, help="a new directory outside the repository")
    parser.add_argument("--per-case", type=int, default=24)
    parser.add_argument("--schedules", type=int, default=6)
    parser.add_argument("--doubles", type=int, default=0, help="designs with two of the bugs at once, per case")
    parser.add_argument("--known", type=int, default=0, help="fresh schedules for each already studied bug")
    parser.add_argument("--namespace", default=NAMESPACE, help="draws other schedules and picks other sites")
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()
    work = args.work.resolve()
    work.mkdir(parents=True)
    todo = jobs(work, args.per_case, args.schedules, args.doubles, args.namespace, args.known)
    status: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    with get_context("spawn").Pool(args.workers) as pool:
        for label, _, saved, outcome in pool.imap_unordered(job, todo, chunksize=2):
            status[label]["fail" if saved else outcome] += 1
    (work / "status.json").write_text(json.dumps(status, indent=1))
    total = sum(status.values(), collections.Counter())
    print(f"{len(todo)} runs of {len(status)} mutants: {dict(total)}")
    print(f"mutants with a failing run: {sum(c['fail'] > 0 for c in status.values())}")
    print("mutants that did not build or run:", [k for k, c in status.items() if set(c) - {"fail", "pass"}])


if __name__ == "__main__":
    main()
