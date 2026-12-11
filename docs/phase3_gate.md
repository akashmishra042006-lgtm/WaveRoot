# Phase 3 verification gate: status

Dev 1 coordinates final end-to-end integration (CLAUDE.md). This file tracks
every Phase 3 gate item. Each item is one of:
- **met**: checked on `main`, with the evidence named;
- **partial**: some of the evidence exists;
- **pending**: it needs Part 2 (`src/cluster/discovery.py`, `batch.py`,
  `store.py`).

A skipped test is never counted as evidence.

Sources:
- `docs/PHASE3_PLAYBOOK.md` §6 (the gate) and §5 Step 3 (the end-to-end run);
- the gate changes agreed in the #90 and #93 reviews (spec §18).

Status as of December 10, 2026, with Parts 1 and 3 merged and Part 2 open
as #108. Decisions D1-D3 were ruled on December 10 (see Rulings). Dev 3
approved C1-C5 and scaled T2 at `9999bd0`.

**First grade (December 11, 2026 UTC, CI run 48686110694 on `84a7bbd`): E1
failed on C4.** The FIFO bug split across three `root_cause` clusters, two on
`fifo.wptr` and one on `fifo.rptr`. Every other check passed. Raw outputs,
verbatim: [`docs/phase3_first_grade/`](phase3_first_grade/README.md).
Dev 1's verdict is on #125: this is a Track B ranking finding, since only 2
of 8 FIFO runs rank the mutated line first. Keep C1-C5 for a fresh `v2` run
after a ranking fix. Awaiting Dev 2's and Dev 3's replies under D2.

## Summary

| # | Gate item | Status | Waiting on |
| --- | --- | --- | --- |
| G1 | Cross-OS hash determinism (restated) | partial | Part 2 discovery paths |
| G2a | Clustering parses each source once | met | none |
| G2b | Track B elaborates once per design in the batch | pending | Neil's P2-T1, after #108 |
| G3 | Corrupted artifact isolation | pending | Neil's P2-T4, after #108 |
| G4 | Parallel workers give identical reports (restated) | partial | #108 merging |
| G5 | SQLite lock resilience | pending | Part 2 store |
| G6 | UI drill-down loop and the "same register as …" link | partial | contract field (Dev 1), Track C display and assertions, a live run |
| G7 | Track B localization on fresh seeds | met (first grade: 0 unlocalized) | none |
| E1 | Clustering criterion on the regression suite | **failed (C4)** at the first grade | a team decision (D2: Dev 2 and Dev 3 approve any criterion change) |
| E2 | `NEW` → `PERSISTENT` → `RESOLVED` drift | pending | Part 2 identity and lookback rules |
| E3 | Markdown comment under 15 KB | met | none |
| E4 | Exit codes and `scanned_artifacts` | met | none |

`tests/test_p3_e2e.py` is the end-to-end test. It is wired now and skips, with
that reason, until `src.cluster.batch` exists. It has never run, so its
first run after Part 2 is also its own check.

## Gate items (playbook §6)

**G1. Cross-OS hash determinism.** Restated in the #90 reviews (Neil and Akash
agree): *Windows-style input paths hash identically.*
- Met for Part 1:
  - the cone's paths must be relative POSIX, so an OS spelling cannot reach
    the hash (§18.2.4);
  - a pinned test fixes the canonical JSON and the digest;
  - `normalize_rtl_path` folds Windows, WSL and POSIX spellings, and is
    tested on each;
  - Verilator 5.020 (`TOP.` prefix) and 5.054 naming give identical ids,
    tested;
  - the committed real reports were made on macOS, and Linux CI groups them
    identically;
  - Neil ran Part 1 on native Windows: every test passed except ones that
    wrote RTL in text mode (now bytes in Part 1's tests;
    `benchmarks/picorv32/run.prepare` is Track C's) and the live test, which
    needs Verilator.
- To close: Part 2's discovery must pass artifact and report paths through
  `normalize_rtl_path` against the artifacts root. The end-to-end run should
  include one Windows-spelled `--rtl`/artifacts path.

**G2. Single elaboration (split by D3).** The playbook's "elaborates once"
is about Track B's pyslang elaboration (playbook §5, Part 2: build the graph
once per `(rtl_files, top_module)`, then resolve and slice in parallel).
Clustering never elaborates.
- **G2a, clustering parses: met.** Part 1 does one syntax-only parse per
  unique `(path, SHA-256)`.
  - `test_each_unique_source_is_parsed_once_per_batch`: 41 real reports, 4
    files, 4 parses.
  - With `N` workers that each build their own index, there are at most
    `N × files` parses. That is accepted and disclosed: a parse of `fifo.sv`
    takes about 0.9 ms, so at most about 16 ms on the suite.
  - If Part 2 warms the index, it uses an executor `initializer`, not
    per-task pickling (a pickled warm index is about 2.5× its source).
- **G2b, Track B elaboration in the batch: pending, owner Neil.**
  - If Part 2's batch runs Track B on raw artifacts (`.fst`/`.log`, as G3
    implies), any such path elaborates at most once per
    `(rtl_files, defines, top)`.
  - Shown by a counting test on raw artifacts in Part 2's PR, or by Part 2
    showing that the batch never invokes analysis.
  - **`tests/test_p3_e2e.py` cannot show G2b:** the suite feeds it finished
    `report.json` files only.
  - **Status, #108 review (Dec 10):** in #108, captured anchors are
    elaborated once per capture, with no counting test. That work is deferred
    to Neil's P2-T1. Ruling: #108 may merge without it, but G2b stays open
    and Phase 3 does not sign off until it lands.
  - **Status, Dec 11:** P2-T1 (#119, `bd20438`) and P2-T4 (#120,
    `cff9826`) compile once per `(rtl_files, defines, top)` through
    `compile_design`, serving both the design graph and the assertion index.
    The counting test requires exactly one call for 6 logs. Dev 1 verified
    both and approved them. G2b becomes met when they merge, after Dev 3
    signs off their Track C hooks.
  - **Known follow-up (non-blocking):** `check_design_graph` re-hashes the
    headers a graph recorded but does not re-resolve `` `include``. A
    same-named header added in an earlier search location (the including
    file's own directory) is accepted, though a fresh build would read it.
    This is reachable only within one batch, since the graph is deleted when
    the batch ends. Raised on #119.

**G3. Corrupted artifact isolation.** One 0-byte `.fst` and one compile-error
`.log` in a 24-failure batch must not stop the other 22.
- Ready in Part 1 and the spec:
  - `sign_without_report` buckets `compile_error`/`timeout`/`unlocalized`;
  - §18.5.5 says one bad artifact is a fallback-bucket member, never a
    batch failure.
- To close: Part 2's discovery has to handle both files. The end-to-end test
  then gets a case that adds them to the suite's artifacts. Their file layout
  is Part 2's, so it isn't written yet.
- **Status, #108 review (Dec 10):** #108's discovery reads only `*.json`.
  A 0-byte `.fst` and a compile-error `.log` were *invisible*: not scanned,
  not members, not reported as ignored. Only a 0-byte `report.json` becomes a
  fallback member. Neil's P2-T4 closes this. Ruling: it stays open, and
  Phase 3 does not sign off until it lands.
- **Status, Dec 11:** P2-T4 (#120, `cff9826`) adds simulator-log discovery.
  A failed build is a `compile_error` member, and a missing, ambiguous or
  out-of-root trace is a visible fallback member. Dev 1 verified and
  approved it. G3 closes when #120 merges and the end-to-end case with a
  0-byte `.fst` and a compile-error `.log` is added.

**G4. Parallel workers (restated on Dec 10).** The playbook names
`ProcessPoolExecutor`. #108 uses threads that share one locked
`SourceIndex`, so each file is parsed once (better for G2a). The batch only
signs finished reports, which is light work.
- Ruling: threads are accepted.
- G4 is now: *the report is byte-identical across `--workers`*.

Pickling for a future process pool is met for Part 1:
- a warm `SourceIndex` holds no pyslang object (#91 review, Neil A);
- `test_warm_indexes_sign_identically_in_worker_processes` signs real reports
  in real `spawn` and `fork` worker pools and compares the results with the
  serial ones.

To close:
- #108 merges with `test_workers_do_not_change_the_report` (1 vs 6
  workers);
- the end-to-end test runs with `--workers 4`.

**G5. SQLite lock resilience.** Two concurrent `waveroot cluster --db ...` runs
must both succeed with WAL mode and a busy timeout. This is all Part 2's
`store.py`. Track C's report store (`src/app/cluster_store.py`) is files with
atomic renames, not SQLite. To close: a concurrency test in Part 2's PR, then
two parallel CLI runs here.

**G6. UI drill-down loop, and the "same register as …" link.**
- Met: on Dec 9 `npm --prefix ui run build` passed, and `npm --prefix ui test`
  passed 135 of 135.
- Partial: the cluster tests open a cluster's representative run and reach
  the analysis view (`failure-strip`, the breadcrumb, back to the clusters).
  - They use a mocked client.
  - They don't assert that `Graph.tsx` and `Waveform.tsx` render, which is
    what the gate names.
- Not built: D1 allows a bug to split only into clusters on one register,
  but users can't see that link. `related_by_driver` (Part 1's `grouper.py`)
  is used by nothing in `src/app` or `ui/src`. `ClusterReport` has no field
  to carry it.
- To close:
  - Dev 1: a contract PR adds the link to `FailureCluster`, filled by the
    grouper;
  - Track C shows "same register as …" in the CLI, the Markdown and the UI;
  - Track C adds `Graph.tsx` and `Waveform.tsx` render assertions to the
    drill-down test;
  - Dev 1 checks one real loop: `waveroot cluster` on the suite, then
    `waveroot serve`, then a click through to the graph and waveform.

**G7. Track B localization on fresh seeds (recorded, owner Track B).**
- On the development set, all 41 failing runs were localized: complete
  slices of at most 193 nodes, against the 5,000-node limit.
- The expectation on the suite is the same, 0 unlocalized runs per bug.
- Any unlocalized run is recorded here once, as found, with its fallback key
  (`fail:truncated`, `fail:<code>`). It is a Track B finding, not a
  clustering failure, and nothing is retuned on the suite to remove it.
- The end-to-end test fails on it only when the loss is systemic, above T2's
  caps, which scale with the suite (cap ruling, below).

## End-to-end run (playbook §5 Step 3, `tests/test_p3_e2e.py`)

**E1. The clustering criterion.** The test generates the default suite (10
seeds × 4 cases, mutant and correct, since #112). If the suite misses its
recorded failure target (`target.met` in `expected_clusters.json`: at least
24 failing runs, at least 5 per bug), the test stops **before clustering**,
so the reserved first run stays unused. Otherwise it runs the real CLI with
4 workers and a fresh history database. Then it grades with
`benchmarks/regression_suite/grade.py` and checks the criterion in
`tests/p3_gate_rules.py`.

The criterion is fixed **before** the first run (D1 and the cap ruling).
`tests/test_p3_gate_rules.py` tests it on the development set, never on the
suite. In the rules below, `L` is a bug's failing runs that the truth file
marks localized, and `U` is the rest.
- **From `grade.py`:**
  - every failing run is a member, and nothing else is;
  - no false merges;
  - no false positive joins a bug's cluster.
- **C1.** Every run in `L` is in a `root_cause` cluster. Clustering may lose
  no localized run (cap 0).
- **C2.** Every run in `U` is in a fallback bucket, never a `root_cause`
  cluster (P1-T3).
- **C3.** `L` has at least 1 run, and at least 2 when the bug has 3 or more
  failing runs, so the next two rules can't pass vacuously.
- **C4.** `L` falls in 1 or 2 `root_cause` clusters, and 2 only when they
  drive the same register (`related_by_driver`). A split across two
  registers fails.
- **C5.** The largest of those clusters holds at least half of `L`.
- **T2.** Track B's unlocalized runs, `U`, may number at most
  `max(1, n_bug // 5)` per bug (`n_bug` is the bug's failing runs) and
  `max(2, failing // 10)` across the suite. Below that they are recorded
  under G7.

The test prints `grade.py`'s full JSON (ARI, splits) as found. With
`WAVEROOT_P3_E2E_OUT=DIR` it also saves `cluster_report.json`, `grade.json`
and `gate_rules.json`. The first graded run's files are committed verbatim
before any commentary (D2). The suite is the independent check of Part 1's
rules: its first clustering run is reported once, as found, and the rules are
not tuned on it (suite README, #91).

**E2. Drift.** Needs Part 2's test identity and lookback rules (§18.4.3), so
it isn't written yet. The plan is a second "commit" in which one case is
fixed: its mutant artifacts are replaced by the same schedules' correct-variant
runs, which are real runs of fixed RTL on the same stimulus.
- That case must go `NEW` → `RESOLVED`.
- The others must go `NEW` → `PERSISTENT`.
- A third commit with an artifact missing must not report it resolved (Neil's
  rule in the #90 review).

**E3. Markdown under 15 KB.** Met at unit level:
`tests/track_c/test_cluster_cli.py` checks the limit on a synthetic 120-cluster report and that it says what it dropped. The
end-to-end test checks it on the real suite, plus that the comment has no
external URL.

**E4. Exit codes and counts.** Met at unit level (#94, #97). The end-to-end
test checks `scanned_artifacts`, `total_artifacts` and `localized_count`
against the suite's own counts, and the exit code (1 when anything failed).

## Rulings (Dev 1, December 10, 2026)

Each decision was argued by two agents for and against, with a rebuttal
round, before the ruling.

- **D1. Split bugs.** The playbook's "zero split bugs" can't be met while
  Track B's rank-1 suspect varies by seed. The FIFO bug splits 5/4 between
  lines 38 and 40 on the development set (#91). Merging every cluster that
  drives the same register is worse: on the two-bug fixture, ARI drops from
  0.497 to 0.019.
  - **Ruling:** the criterion is C1-C5 above, asserted in the test before the
    first run. "Zero split bugs" is deferred to Track B's ranking, not
    dropped. (This line first cited Part 1's P1-T6, but P1-T6 is
    representative confidence, not ranking (`docs/plan_p3_part1.md`). The
    ranking work is the Track B ticket proposed in #125.)
  - The link that makes a same-register split acceptable must be visible to
    users (G6).
- **Cap on unlocalized runs.** It splits in two:
  - Clustering losses (a localized run that ends up in a fallback bucket) are
    capped at 0: C1.
  - Track B's own unlocalized runs are expected to be 0, as on the
    development set. They are recorded as a Track B finding (G7) and fail
    the test only when systemic (T2).
  - Why not a cap of 0 on Track B's runs: 0 of 41 only bounds Track B's rate
    below about 7%. At a true 2% rate, a cap of 0 would fail the 24 suite
    runs 38% of the time; a cap of 1 per bug, about 2%.
  - **Scaled on December 10, before the first run.** #112 raised the suite to
    10 seeds (about 32 failing runs). Under independent losses, the rate
    depends on how those failures split across bugs. Exact binomial
    calculations for Dev 3's example allocations give:

    | Failing runs per bug | 2% loss, old caps fail | 2% loss, scaled T2 fails | 15% loss, scaled T2 fails |
    | --- | --- | --- | --- |
    | 8 / 8 / 8 / 8 | 5.02% | 4.11% | 83.54% |
    | 11 / 8 / 8 / 5 | 5.22% | 2.65% | 79.68% |
    | 13 / 9 / 5 / 5 | 5.50% | 2.37% | 79.08% |
    | 10 / 10 / 7 / 5 | 5.22% | 1.53% | 76.60% |

    Thus the healthy false-fail rate is about 1.5–4.1% for these allocations,
    and detection at 15% loss is about 77–84%. These are modeled examples,
    not measured suite results or bounds for every allocation. The caps
    themselves are unchanged. Dev 3 approved C1-C5 and scaled T2 under D2.
  - That kind of failure can't be fixed legitimately either: retuning or
    re-seeding on the suite is forbidden.
- **D2. Who runs Step 3.** CLAUDE.md gives final end-to-end integration to
  Dev 1. But Dev 1 also wrote Part 1, whose rules the run grades.
  - **Ruling:** Dev 1 owns `tests/test_p3_e2e.py`, `tests/p3_gate_rules.py`
    and this file.
  - Dev 3, who owns the suite, its truth and its grader, approves the
    criterion before Part 2 merges.
    [Approval on #102](https://github.com/akashmishra042006-lgtm/WaveRoot/pull/102#issuecomment-7572721201)
    was given for `9999bd0` on December 10. The requested statistical wording
    correction above changes no criterion or threshold.
  - The first graded run happens in CI or is run by Dev 3. Its raw outputs
    are committed verbatim before any commentary.
  - After that run, the criterion changes only with Dev 2's and Dev 3's
    approval.
- **D3. "Elaborates once".** It is about Track B, not clustering.
  - **Ruling:** split G2 into G2a (met) and G2b (Neil, a counting test in
    Part 2).
  - Neil chooses the batch mechanism.
