"""Phase 3 regression suite: a multi-seed regression directory with ground truth.

Writes a directory that looks like a nightly regression of the four Phase 1
benchmark cases, for ``waveroot cluster`` (spec §18) to collapse into root
causes, and a ground-truth manifest to grade the clusters against.

    uv run python -m benchmarks.regression_suite.generate --out DIR [--seeds 10] [--cases case_01_fifo_wrap ...]

For each case and seed it writes one fresh stimulus schedule, then runs both
the mutant and the correct variant through the real analysis path (Track A's
comparison and Track B's causal engine, bounded), exactly as
``waveroot analyze --json`` does. Each run's record is a regression artifact.

**Independence.** The schedules are not the held-out ones. Phase 3 Part 1's
merge rules were designed on the committed held-out profiles 01-08 (PR #91), so
those are the clustering development set. Here every knob of every schedule
(valid/ready stickiness and density, data style, reset and configuration
timing) is drawn from a seeded generator in its own namespace
(``regression_suite/v1/<case>/<n>``; but see ``base_seed``: v1's namespace had
no effect, so Track B's ranking experiments drew the same schedules), not
chosen by hand. The only feedback is
the reference model, which rejects a degenerate schedule (spec 8.1); no mutant
is consulted. Whether a mutant is detected on a schedule is a measured outcome.

**Ground truth** is by construction, not analysis: each case carries exactly one
injected bug (its ``rtl/mutant`` file), so every failing mutant run belongs to
that case's bug. A failing correct-variant run is a false positive and has no
bug. Passing runs are artifacts too (they are scanned, not members), so a
clustering tool can be checked for "nothing failed" versus "nothing found".

Layout of ``DIR``::

    cases/<case_id>/          copy of the case (manifest with only rs_* schedules, rtl, tb, stim)
    runs/<case_id>/<schedule>/<variant>/report.json   one artifact per run
    expected_clusters.json    the ground truth and the measured run outcomes

Simulator run directories go to ``--work`` (default ``DIR.work``, beside
``DIR``), so that every ``report.json`` under ``DIR`` is exactly one artifact.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import random
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from benchmarks.common.cases import CASES, Case
from benchmarks.held_out.generate import DRAIN, LENGTH, MAX_ATTEMPTS, Profile, _rows

SUITE_VERSION = 1
NAMESPACE = f"regression_suite/v{SUITE_VERSION}"
V1_NAMESPACE = "regression_suite/v1"
DEFAULT_SEEDS = 10
# Failure target (#96 decision 1): at least this many failing runs over the full
# suite and at least this many failing mutant runs per bug, so a split bug is
# visible. If a run misses it, raise --seeds; never hand-pick seeds. Schedule n
# depends only on (case, n), so raising the count keeps rs_01.. unchanged.
TARGET_MIN_FAILING = 24
TARGET_MIN_PER_BUG = 5
TOOLS = {"verilator": ["verilator", "--version"], "icarus": ["iverilog", "-V"]}

DATA_STYLES = {
    "case_01_fifo_wrap": ("random",),
    "case_02_axi_skid": ("random",),
    "case_03_mac_overflow": ("small", "full", "extreme", "mixed"),
    "case_04_alu_xprop": ("random", "equal", "nibble"),
}


@dataclass(frozen=True)
class Schedule:
    case_id: str
    name: str
    seed: int
    attempt: int
    profile: Profile
    text: str


def schedule_name(index: int) -> str:
    return f"rs_{index:02d}"


def draw_profile(case_id: str, rng: random.Random) -> Profile:
    """Every knob drawn from the seed; nothing chosen with a mutant in view."""
    reset_at = rng.randint(6, LENGTH - 6) if rng.random() < 0.35 else 0
    return Profile(
        stay_valid=round(rng.uniform(0.0, 1.0), 2),
        p_valid=round(rng.uniform(0.3, 1.0), 2),
        stay_ready=round(rng.uniform(0.0, 1.0), 2),
        p_ready=round(rng.uniform(0.15, 1.0), 2),
        data=rng.choice(DATA_STYLES[case_id]),
        reset_at=reset_at,
        reset_len=rng.randint(1, 3) if reset_at else 2,
        config_at=rng.randint(0, 24) if case_id == "case_04_alu_xprop" else 0,
    )


def _accepted_by_reference(case: Case, text: str) -> bool:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "schedule.stim"
        path.write_text(text)
        try:
            case.golden.goldens_for(path)  # reference model only; never a mutant
        except ValueError:
            return False
    return True


def base_seed(namespace: str, case_id: str, index: int) -> int:
    """The first seed tried for schedule ``index`` of ``case_id`` in ``namespace``.

    v1's formula kept only the last four bytes of the text, so it never depended
    on the namespace: any other suite would have repeated v1's schedules. It is
    kept for v1 alone, whose graded schedules must stay reproducible. Every other
    namespace hashes the whole text.
    """
    text = f"{namespace}/{case_id}/{index}".encode()
    if namespace == V1_NAMESPACE:
        return int.from_bytes(text[-4:], "big")
    return int.from_bytes(hashlib.sha256(text).digest()[:4], "big")


def generate_schedule(case: Case, index: int) -> Schedule:
    """Schedule ``index`` (1-based) of ``case``: a pure function of the two and the namespace."""
    base = base_seed(NAMESPACE, case.case_id, index)
    columns = " ".join(case.golden.COLUMNS)
    for attempt in range(MAX_ATTEMPTS):
        seed = base + attempt
        rng = random.Random(seed)
        profile = draw_profile(case.case_id, rng)
        rows = _rows(case.case_id, profile, rng)
        name = schedule_name(index)
        text = "\n".join([
            f"# {case.case_id} regression-suite schedule {name} (benchmarks/regression_suite/generate.py)",
            f"# namespace {NAMESPACE}, seed {seed}, attempt {attempt}; profile {profile}",
            f"# {LENGTH} drawn cycles, then {DRAIN} drain cycles",
            f"# Columns: rst_n {columns}",
            *(" ".join(r) for r in rows),
        ]) + "\n"
        if _accepted_by_reference(case, text):
            return Schedule(case.case_id, name, seed, attempt, profile, text)
    raise RuntimeError(f"{case.case_id} {schedule_name(index)}: no acceptable schedule in {MAX_ATTEMPTS} attempts")


def write_case(case: Case, schedules: Sequence[Schedule], out: Path) -> Path:
    """Copy the case into ``out/cases`` with only the suite's schedules; return its manifest."""
    target = out / "cases" / case.case_id
    if target.exists():
        shutil.rmtree(target)
    for part in ("rtl", "tb"):
        shutil.copytree(case.directory / part, target / part)
    (target / "stim").mkdir(parents=True)
    manifest = json.loads((case.directory / "manifest.json").read_text())
    manifest["schedules"] = {}
    stimulus = []
    for schedule in schedules:
        rel = f"stim/{schedule.name}.stim"
        (target / rel).write_text(schedule.text)
        manifest["schedules"][schedule.name] = {"stim": rel, "regression_suite": True, "seed": schedule.seed}
        stimulus.append(rel)
    manifest["analysis_inputs"]["stimulus"] = stimulus
    # The documented first failure belongs to the case's own directed schedule.
    manifest.pop("documented_first_failure", None)
    path = target / "manifest.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    return path


def _tool_version(simulator: str) -> str:
    try:
        done = subprocess.run(TOOLS[simulator], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable"
    return (done.stdout or done.stderr).strip().splitlines()[0] if (done.stdout or done.stderr) else "unknown"


def run_suite(
    out: Path, work: Path, cases: Sequence[Case], seeds: int, causal_timeout_s: float
) -> dict[str, object]:
    from src.app.adapters import TrackBCausal, WaveformComparison
    from src.app.runner import Limits, Runner
    from src.app.service import AnalysisService

    service = AnalysisService(
        Runner(work, Limits(wall_clock_s=180)), WaveformComparison(),
        TrackBCausal(repair_time_limit_s=causal_timeout_s / 2),
        causal_timeout_s=causal_timeout_s,
    )
    artifacts: list[dict[str, object]] = []
    schedules_out: list[dict[str, object]] = []
    for case in cases:
        schedules = [generate_schedule(case, i) for i in range(1, seeds + 1)]
        manifest = write_case(case, schedules, out)
        for schedule in schedules:
            schedules_out.append({
                "case_id": case.case_id, "schedule": schedule.name, "seed": schedule.seed,
                "attempt": schedule.attempt, "profile": repr(schedule.profile),
            })
            for variant in ("mutant", "correct"):
                outcome = service.analyze(manifest, variant=variant, schedule=schedule.name)
                rel = Path("runs") / case.case_id / schedule.name / variant / "report.json"
                (out / rel).parent.mkdir(parents=True, exist_ok=True)
                (out / rel).write_text(json.dumps(outcome.to_json(), indent=2) + "\n")
                status = outcome.status.value
                failing = status != "pass"
                localized = is_localized(outcome.causal)
                artifacts.append({
                    "path": rel.as_posix(),
                    "case_id": case.case_id,
                    "schedule": schedule.name,
                    "variant": variant,
                    "status": status,
                    "failing": failing,
                    "localized": localized,
                    # By construction: the case's one injected bug, for a failing mutant run only.
                    "bug": case.case_id if failing and variant == "mutant" else None,
                    "false_positive": failing and variant == "correct",
                })
    return {"artifacts": artifacts, "schedules": schedules_out}


def is_localized(report: object | None) -> bool:
    """Spec §18.1.2: a complete, untruncated fail report with a ranked top suspect.

    A truncated slice's missing nodes are not evidence of irrelevance (§12), so
    its rank-1 suspect is not counted as a localization.
    """
    if report is None:
        return False
    return bool(getattr(report, "suspects", ())) and not getattr(report, "truncated", False)


def summarize(artifacts: Sequence[dict[str, object]]) -> dict[str, object]:
    def count(pred: Callable[[dict[str, object]], object]) -> int:
        return sum(1 for a in artifacts if pred(a))

    by_case: dict[str, dict[str, int]] = {}
    for a in artifacts:
        row = by_case.setdefault(str(a["case_id"]), {"mutant_runs": 0, "mutant_failing": 0, "localized": 0})
        if a["variant"] == "mutant":
            row["mutant_runs"] += 1
            row["mutant_failing"] += int(bool(a["failing"]))
            row["localized"] += int(bool(a["failing"]) and bool(a["localized"]))
    return {
        "scanned": len(artifacts),
        "failing": count(lambda a: a["failing"]),
        "failing_with_bug": count(lambda a: a["bug"] is not None),
        "localized": count(lambda a: a["failing"] and a["localized"]),
        "false_positives": count(lambda a: a["false_positive"]),
        "errors": count(lambda a: a["status"] == "error"),
        "expected_root_causes": len({a["bug"] for a in artifacts if a["bug"] is not None}),
        "by_case": by_case,
    }


def target_status(counts: dict[str, object], full_suite: bool) -> dict[str, object]:
    """Whether a run meets the failure target, measured, never enforced.

    The total applies only to a run of all four cases; the per-bug floor applies
    to every case run. A miss means "raise --seeds", not "pick other seeds".
    """
    by_case = counts["by_case"]
    assert isinstance(by_case, dict)
    short = sorted(case for case, row in by_case.items() if row["mutant_failing"] < TARGET_MIN_PER_BUG)
    failing = counts["failing_with_bug"]
    assert isinstance(failing, int)
    total_short = full_suite and failing < TARGET_MIN_FAILING
    return {
        "min_failing": TARGET_MIN_FAILING if full_suite else None,
        "min_per_bug": TARGET_MIN_PER_BUG,
        "failing_with_bug": failing,
        "bugs_below_floor": short,
        "met": not short and not total_short,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, required=True, help="directory to write the regression into")
    parser.add_argument("--work", type=Path, default=None,
                        help="simulator run directories (default: DIR.work beside --out)")
    parser.add_argument("--seeds", type=int, default=DEFAULT_SEEDS, help=f"schedules per case (default {DEFAULT_SEEDS})")
    parser.add_argument("--cases", nargs="+", choices=[c.case_id for c in CASES], default=None,
                        help="limit to these cases (default: all four)")
    parser.add_argument("--causal-timeout", type=float, default=120.0, metavar="SECONDS",
                        help="Track B's limit per failing run (default 120)")
    args = parser.parse_args(argv)
    if args.seeds < 1:
        parser.error("--seeds must be at least 1")
    cases = [c for c in CASES if args.cases is None or c.case_id in args.cases]
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    work: Path = args.work or out.with_name(out.name + ".work")
    if work.resolve() == out.resolve() or out.resolve() in work.resolve().parents:
        parser.error("--work must be outside --out, so each report.json under --out is one artifact")
    result = run_suite(out, work, cases, args.seeds, args.causal_timeout)
    artifacts = result["artifacts"]
    assert isinstance(artifacts, list)
    counts = summarize(artifacts)
    target = target_status(counts, full_suite=len(cases) == len(CASES))
    manifest = {
        "suite": "waveroot-regression-suite",
        "suite_version": SUITE_VERSION,
        "namespace": NAMESPACE,
        "seeds_per_case": args.seeds,
        "note": ("Ground truth by construction: one injected bug per case. Detection, localization and "
                 "false positives are measured, not chosen. Not a held-out set for Phase 3 Part 1's rules "
                 "until reported as found, once."),
        "bugs": {c.case_id: {"rtl": f"cases/{c.case_id}/rtl/mutant/{c.rtl_name}.sv",
                             "grader": f"benchmarks/graders/{c.case_id}.json"} for c in cases},
        "tools": {sim: _tool_version(sim) for sim in sorted({c.simulator for c in cases})},
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "counts": counts,
        "target": target,
        "schedules": result["schedules"],
        "artifacts": artifacts,
    }
    (out / "expected_clusters.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps(manifest["counts"], indent=2))
    if not target["met"]:
        print(f"failure target missed ({target}): rerun with a higher --seeds; do not hand-pick seeds",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
