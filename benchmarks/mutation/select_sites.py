"""Choose sealed held-out bug sites mechanically (#88, Phase 4 proposal item 1).

Nobody on the team is blind to Track B's ranking results, so held-out bugs are
not hand-picked. Instead:

1. **Commit the seed first.** Write a secret seed to a file kept off GitHub and
   post only its hash::

       python benchmarks/mutation/select_sites.py commit --seed-file SEED

2. **Select.** Every candidate site is one fixed operator (``OPERATORS``,
   version ``OPERATORS_VERSION``) applied at one place in the RTL. Sites are
   tried in an order set by the seed, and a site is kept only when the
   unchanged testbench detects it: the detect command exits 1 ("a test
   failed"). Exit 0 (not detected) and anything else (it didn't build or
   apply) drop the site::

       python benchmarks/mutation/select_sites.py select --seed-file SEED \\
           --rtl benchmarks/picorv32/rtl/picorv32.v --patch-path rtl/picorv32.v \\
           --count 5 --out ~/sealed-picorv32 \\
           --detect "uv run --no-project --with cocotb==1.9.2 python benchmarks/picorv32/run.py \\
                     --patch {patch} --out {work}"

   The detect command must **not** run WaveRoot (no ``--waveroot``).

3. **Post the bundle hash.** The kept patches and graders go to ``OUT/bundle``.
   Only counts and the bundle's SHA-256 are printed, never a line, operator or
   test name, so nothing sealed reaches a terminal you might paste from.

Each kept site gets a patch (applies with ``git apply`` in a copy of the design
root) and a grader with ``accepted_spans`` in the format of
``benchmarks/picorv32/graders``. Everything else, including the detect
command's output, stays in ``OUT``, which belongs outside the repository.

Candidate sites skip comments, preprocessor-conditional regions
(`` `ifdef``/`` `ifndef`` ... `` `endif``), and lines that call a system task
other than ``$signed``/``$unsigned``. Everything else is decided by the
testbench, not by a person.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

OPERATORS_VERSION = "ops-v1"

# (operator id, pattern, replacement). Patterns are matched on code with
# comments blanked out; binary operators need surrounding spaces, so "<=" as a
# non-blocking assignment and unary uses are never touched.
OPERATORS: tuple[tuple[str, str, str], ...] = (
    ("eq_to_ne", r"(?<=[\s(])==(?=[\s(])", "!="),
    ("ne_to_eq", r"(?<=[\s(])!=(?=[\s(])", "=="),
    ("and_to_or", r"(?<=[\s)])&&(?=[\s(!])", "||"),
    ("or_to_and", r"(?<=[\s)])\|\|(?=[\s(!])", "&&"),
    ("bitand_to_bitor", r"(?<= )&(?= )", "|"),
    ("bitor_to_bitand", r"(?<= )\|(?= )", "&"),
    ("add_to_sub", r"(?<= )\+(?= )", "-"),
    ("sub_to_add", r"(?<= )-(?= )", "+"),
    ("ge_to_gt", r"(?<= )>=(?= )", ">"),
    ("gt_to_ge", r"(?<= )>(?= )", ">="),
    ("signed_to_unsigned", r"\$signed\(", "$unsigned("),
    ("unsigned_to_signed", r"\$unsigned\(", "$signed("),
)

DETECTED, NOT_DETECTED = 1, 0
_TASK = re.compile(r"\$(?!signed\(|unsigned\()\w")


@dataclass(frozen=True)
class Site:
    operator: str
    line: int  # 1-based
    column: int  # 0-based, in the line
    old: str
    new: str

    def key(self) -> str:
        return f"{self.operator}:{self.line}:{self.column}"


def blank_comments(text: str) -> list[str]:
    """``text``'s lines with comments replaced by spaces (columns kept)."""
    out: list[str] = []
    in_block = False
    for line in text.split("\n"):
        chars = list(line)
        i = 0
        in_string = False
        while i < len(chars):
            pair = line[i:i + 2]
            if in_block:
                if pair == "*/":
                    chars[i] = chars[i + 1] = " "
                    in_block = False
                    i += 2
                    continue
                chars[i] = " "
            elif in_string:
                if chars[i] == "\\":
                    i += 2
                    continue
                if chars[i] == '"':
                    in_string = False
            elif chars[i] == '"':
                in_string = True
            elif pair == "//":
                for j in range(i, len(chars)):
                    chars[j] = " "
                break
            elif pair == "/*":
                chars[i] = chars[i + 1] = " "
                in_block = True
                i += 2
                continue
            i += 1
        out.append("".join(chars))
    return out


def candidate_sites(text: str) -> list[Site]:
    """Every (operator, place) the fixed operator list allows, in file order."""
    code = blank_comments(text)
    sites: list[Site] = []
    depth = 0
    for number, line in enumerate(code, start=1):
        stripped = line.strip()
        if re.match(r"`(ifdef|ifndef)\b", stripped):
            depth += 1
            continue
        if re.match(r"`endif\b", stripped):
            depth = max(0, depth - 1)
            continue
        if depth or stripped.startswith("`") or _TASK.search(line):
            continue
        for operator, pattern, replacement in OPERATORS:
            for match in re.finditer(pattern, line):
                sites.append(Site(operator, number, match.start(), match.group(0), replacement))
    return sorted(sites, key=lambda s: (s.line, s.column, s.operator))


def seeded_order(sites: Sequence[Site], seed: bytes) -> list[Site]:
    """The order sites are tried in: fixed by the seed, unknowable without it."""
    return sorted(sites, key=lambda s: hashlib.sha256(seed + b"\0" + s.key().encode()).hexdigest())


def mutate(text: str, site: Site) -> str:
    lines = text.split("\n")
    line = lines[site.line - 1]
    assert line[site.column:site.column + len(site.old)] == site.old, site
    lines[site.line - 1] = line[:site.column] + site.new + line[site.column + len(site.old):]
    return "\n".join(lines)


def unified_patch(before: str, after: str, path: str) -> str:
    diff = difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True), f"a/{path}", f"b/{path}", n=3)
    return f"diff --git a/{path} b/{path}\n" + "".join(diff)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def bundle_hash(bundle: Path) -> str:
    """SHA-256 over every file's relative path and content hash, sorted: the
    value to post on #88 before anything is revealed."""
    digest = hashlib.sha256()
    for path in sorted(p for p in bundle.rglob("*") if p.is_file()):
        digest.update(f"{path.relative_to(bundle).as_posix()}\0{sha256_file(path)}\n".encode())
    return digest.hexdigest()


Detector = Callable[[Path, Path], tuple[int, str]]


def _split_command(template: str) -> list[str]:
    if os.name != "nt":
        return shlex.split(template)
    tokens = shlex.split(template, posix=False)
    return [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in {'"', "'"} else t for t in tokens]


def command_detector(template: str, cwd: Path) -> Detector:
    """Runs ``template`` with ``{patch}`` and ``{work}`` filled in; returns its
    exit code and combined output (kept in the sealed folder, never printed)."""
    if "{patch}" not in template:
        raise SystemExit("--detect must contain {patch}")
    if "--waveroot" in template:
        raise SystemExit("--detect must not run WaveRoot on sealed bugs (#88)")

    def detect(patch: Path, work: Path) -> tuple[int, str]:
        argv = [part.replace("{patch}", str(patch)).replace("{work}", str(work)) for part in _split_command(template)]
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
        return proc.returncode, proc.stdout + proc.stderr

    return detect


def select(rtl: Path, patch_path: str, seed: bytes, count: int, out: Path, detect: Detector,
           max_tries: int | None = None) -> dict[str, object]:
    """Try sites in seeded order until ``count`` are detected. Writes the
    bundle and a full log under ``out``; returns counts only."""
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} is not empty; use a new folder for each selection")
    text = rtl.read_bytes().decode("utf-8")
    if "\r" in text:
        raise SystemExit(f"{rtl} has CRLF line endings; mutate the LF copy the benchmark uses")
    sites = seeded_order(candidate_sites(text), seed)
    bundle, trials = out / "bundle", out / "trials"
    (bundle / "patches").mkdir(parents=True)
    (bundle / "graders").mkdir()
    trials.mkdir()
    log: list[dict[str, object]] = []
    kept = 0
    tally = {"detected": 0, "not_detected": 0, "error": 0}
    for tried, site in enumerate(sites[:max_tries] if max_tries else sites, start=1):
        if kept == count:
            break
        after = mutate(text, site)
        patch = trials / f"trial_{tried:03d}.patch"
        patch.write_text(unified_patch(text, after, patch_path), encoding="utf-8", newline="\n")
        code, output = detect(patch, trials / f"work_{tried:03d}")
        (trials / f"trial_{tried:03d}.log").write_text(output, encoding="utf-8", newline="\n")
        outcome = "detected" if code == DETECTED else "not_detected" if code == NOT_DETECTED else "error"
        tally[outcome] += 1
        log.append({"trial": tried, "site": site.key(), "exit_code": code, "outcome": outcome})
        if outcome != "detected":
            continue
        kept += 1
        name = f"heldout_{kept:02d}"
        (bundle / "patches" / f"{name}.patch").write_bytes(patch.read_bytes())
        mutated_sha = hashlib.sha256(after.encode("utf-8")).hexdigest()
        grader = {
            "bug": name,
            "comment": "Grader-only ground truth; never an analysis input. Sealed until the ranking change is frozen (#88).",
            "selection": {"tool": "benchmarks/mutation/select_sites.py", "operators": OPERATORS_VERSION,
                          "operator": site.operator, "trial": tried},
            "mutation": {
                "file": patch_path,
                "kind": site.operator,
                "accepted_spans": [
                    {"path": patch_path, "start_line": site.line, "end_line": site.line, "sha256": mutated_sha},
                ],
            },
        }
        (bundle / "graders" / f"{name}.json").write_text(
            json.dumps(grader, indent=2) + "\n", encoding="utf-8", newline="\n")
    summary: dict[str, object] = {
        "operators": OPERATORS_VERSION,
        "seed_sha256": hashlib.sha256(seed).hexdigest(),
        "rtl_sha256": sha256_file(rtl),
        "candidates": len(sites),
        "tried": sum(tally.values()),
        **tally,
        "kept": kept,
        "requested": count,
    }
    (out / "selection.json").write_text(
        json.dumps({**summary, "trials": log}, indent=2) + "\n", encoding="utf-8", newline="\n")
    summary["bundle_sha256"] = bundle_hash(bundle)
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)
    commit = sub.add_parser("commit", help="print the seed file's SHA-256, to post before selecting")
    commit.add_argument("--seed-file", type=Path, required=True)
    pick = sub.add_parser("select", help="choose detected sites in seeded order")
    pick.add_argument("--seed-file", type=Path, required=True)
    pick.add_argument("--rtl", type=Path, required=True, help="the unmodified RTL file to mutate")
    pick.add_argument("--patch-path", required=True, help="the file's path inside patches, e.g. rtl/picorv32.v")
    pick.add_argument("--count", type=int, required=True, help="sites to keep")
    pick.add_argument("--out", type=Path, required=True, help="a new, empty folder outside the repository")
    pick.add_argument("--detect", required=True,
                      help="command run per site, with {patch} (and optionally {work}); exit 1 means detected")
    pick.add_argument("--max-tries", type=int, default=None, help="stop after this many sites")
    args = ap.parse_args(argv)
    seed = args.seed_file.read_bytes()
    if len(seed.strip()) < 16:
        raise SystemExit("the seed file needs at least 16 bytes of secret")
    if args.command == "commit":
        print(hashlib.sha256(seed).hexdigest())
        return 0
    if args.count < 1:
        raise SystemExit("--count must be at least 1")
    repo = Path(__file__).resolve().parents[2]
    out = args.out.expanduser().resolve()
    if out.is_relative_to(repo):
        raise SystemExit("--out must be outside the repository, so sealed bugs can't be committed by accident")
    summary = select(args.rtl, args.patch_path, seed, args.count, out, command_detector(args.detect, repo),
                     args.max_tries)
    print(json.dumps(summary, indent=2))
    return 0 if summary["kept"] == args.count else 1


if __name__ == "__main__":
    sys.exit(main())
