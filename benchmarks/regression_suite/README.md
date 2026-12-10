# Phase 3 regression suite (Part 3, Dev 3)

A generated nightly regression of the four Phase 1 benchmark cases, with ground
truth, for `waveroot cluster` (spec §18) to collapse into root causes.

```sh
uv run python -m benchmarks.regression_suite.generate --out DIR [--seeds 10] [--cases case_01_fifo_wrap ...]
```

For each case and seed, the generator writes one fresh stimulus schedule. It
then runs both the mutant and the correct variant through the real analysis
path: Track A's comparison and Track B's causal engine, bounded, exactly as
`waveroot analyze --json` does. Each run record is one artifact. The default is
10 seeds per case: 40 schedules and 80 runs.

## Failure target

Agreed on #96 (decision 1):
- **Target:** at least 24 failing runs over the full suite, and at least 5
  failing mutant runs per bug. One run per bug can't show whether a bug is
  split across clusters, so the per-bug floor matters as much as the total.
- **Default:** 10 seeds per case. The first run, with 6 seeds, gave 19 failing
  runs, and MAC overflow failed on only 3 of 6, so 6 was short.
- **If a run misses the target, raise `--seeds`. Never hand-pick seeds.**
  Schedule `rs_NN` depends only on the case and `NN`, so a higher count keeps
  every earlier schedule and adds new ones. Choosing which seeds to keep would
  bias the grade. Report the count that first meets the target, as found.

`expected_clusters.json` records the outcome under `target`: `met`,
`failing_with_bug` and `bugs_below_floor`. The generator prints a warning on a
miss but still exits 0, because the directory it wrote is valid. A `--cases`
subset is held to the per-bug floor only (`min_failing` is `null`).

## Layout

| Path | Contents |
| --- | --- |
| `DIR/cases/<case_id>/` | A copy of the case with only the suite's `rs_NN` schedules. RTL paths stay relative to it (decision 13). |
| `DIR/runs/<case_id>/<schedule>/<variant>/report.json` | One artifact per run, passing runs included. |
| `DIR/expected_clusters.json` | Ground truth and the measured outcome of every run. |
| `DIR.work/` (`--work`) | Simulator run directories, kept outside `DIR` so that each `report.json` under `DIR` is exactly one artifact. |

## Ground truth

Ground truth comes from how the suite is built, not from analysis. Each case
has exactly one injected bug (its `rtl/mutant` file), so every failing mutant
run belongs to that case's bug:
- `artifacts[].bug`: the bug of a failing mutant run, and `null` for every other run.
- `artifacts[].false_positive`: a failing correct-variant run. It has no bug.
- `counts`: totals over all artifacts:
  - `scanned`: every run, passing included;
  - `failing`, `failing_with_bug`;
  - `localized`: as spec §18.1.2 defines it, a fail report with ranked suspects that is not truncated;
  - `false_positives`, `errors`;
  - `expected_root_causes`: the number of distinct bugs among the failing runs.

Detection, localization and false positives are measured, not chosen. A mutant
that a schedule does not expose is a passing artifact, not a missing member.
A perfect clustering puts the failing runs with the same `bug` in one cluster
and runs with different bugs in different clusters. A false positive must not
join a bug's cluster.

## Independence from Part 1's development set

The schedules are not the held-out ones. Phase 3 Part 1's merge rules were
designed on the committed held-out profiles 01-08 (#91), so those 41 schedules
are its development set. Here every knob of every schedule is drawn from a
seeded generator in its own namespace (`regression_suite/v1/<case>/<n>`). The
knobs are valid/ready stickiness and density, data style, and reset and
configuration timing. None is chosen by hand.

The only feedback is the reference model, which rejects a degenerate schedule
(spec 8.1). No mutant is consulted. `tests/track_c/test_regression_suite.py`
checks that no schedule or profile repeats a held-out one.

Report the first clustering run on this suite as found, once. Tuning Part 1's
rules on it afterwards makes it a development set too. To add data, use a new
namespace (`v2`) rather than re-seeding.

## Grading a cluster report

```sh
uv run python -m benchmarks.regression_suite.grade REPORT.json DIR/expected_clusters.json [--json]
```

`grade.py` validates the `ClusterReport` (spec §18) and compares it with the
ground truth. Member `artifact_path`s are relative to `DIR`. It reports, as found:
- coverage: failing artifacts the report is missing, and members the suite did
  not record as failing;
- adjusted Rand index (ARI) over all members and over root-cause members only;
- false merges: a root-cause cluster holding more than one truth group;
- split bugs: a bug whose root-cause members fall in more than one cluster;
- members per bug in fallback buckets, which count as unlocalized rather than
  as merges;
- false positives that share a bug's cluster.

It asserts nothing. Exit 0 when grading ran, 2 for an invalid report or truth
file.

## Not yet included

- **PicoRV32.** Its Phase 2 path does not localize the injected bugs (0/3 in
  the top 3; `benchmarks/picorv32/README.md`), and bug 2 produces no anchor.
  Clusters keyed on its top suspects would group runs by the wrong line. Add
  PicoRV32 once Track B ranks its bugs, or as a separately reported row.
