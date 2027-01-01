# Phase 3 verification gate: status

Dev 1 coordinates final end-to-end integration (CLAUDE.md). This file tracks
every Phase 3 gate item. Each item is one of:
- **met**: checked on `main`, with the evidence named;
- **partial**: some of the evidence exists;
- **pending**: implementation or verification is outstanding.
- **failed**: a graded run violated a criterion.

A skipped test is never counted as evidence.

Sources:
- `docs/PHASE3_PLAYBOOK.md` §6 (the gate) and §5 Step 3 (the end-to-end run);
- the gate changes agreed in the #90 and #93 reviews (spec §18).

Updated January 1, 2027. Parts 1–3 are on main, including #108.
Dev 3 approved C1–C5 and scaled T2 at `9999bd0` before the first grade.

**First grade (December 11, 2026 UTC, CI run 48686110694 on `84a7bbd`): E1
failed on C4.** The FIFO bug split across three `root_cause` clusters, two on
`fifo.wptr` and one on `fifo.rptr`. Every other check passed. Raw outputs,
verbatim: [`docs/phase3_first_grade/`](phase3_first_grade/README.md).
Only 2 of 8 FIFO failures ranked the mutated line first (#125). The
development results in #132 show the proposed ranking change did not
generalize. Dev 1 supports a proposal for optional shared candidate lines
without changing cluster membership or ranking. C4 would still fail.
Keep v1 as recorded and v2 on hold. D2 governs any criterion change.

## January 1 integration check

Dev 1 checked the combined tree on [main at `68501bc`](https://github.com/akashmishra042006-lgtm/WaveRoot/commit/68501bc4c55ce0d73e594bf3aadcc24ef6934e25).
It includes #139 (schedule seeds, `a85cd98`), #128 (passing cocotb test
names, `2726151`), #136 (cluster CLI options, `66c9332`) and #141
(resolution wording in the CLI and UI, `68501bc`).

The local cluster and CLI tests plus selected regression bookkeeping and
seed checks had 282 passes, one skip and 13 deselections. All 143 UI
tests passed, as did the production UI build and mypy on `src/`.
These checks did not run a fresh grade. To reproduce the Python selection
on that commit from the repository root, run

```sh
python -m pytest -q tests/test_cluster*.py tests/track_c/test_cluster*.py \
  tests/track_c/test_regression_suite.py -m 'not integration' \
  -k 'not test_schedules and not test_written_case and not test_another_suite and not test_one_schedule and not test_summary_counts'
```

## Before the next grade

- Keep the original C4 failure. #139 showed that the previous seed formula
  ignored namespace changes. Dev 1 checked 396 legacy seeds and found
  zero overlapping stimuli between two development namespaces of 80
  schedules each. The seed fix is on main. The independent
  overlap check for the frozen suite remains outstanding.
- Resolve [#140 review findings](https://github.com/akashmishra042006-lgtm/WaveRoot/pull/140#pullrequestreview-6581244111).
  #142 proposes fixes against #140. Its [Phase 3 run](https://github.com/akashmishra042006-lgtm/WaveRoot/actions/runs/53132108182)
  passed on the old schedules at `5ec9e83`. This is development evidence
  only. Review the fixes and recheck the integrated ranking. Hold #137
  implementation until the ranking decision. Do not relax C1–C5.
- Record the exact integrated commit, effective ranking settings, grader
  revision, criterion, namespace and run owner before evaluating. Check
  stimulus overlap independently of mutant outcomes. Keep any reserved
  namespace out of development runs. If overlap invalidates independence,
  stop and document it before grading.
- Track C generates and grades once. Archive raw reports, grade, gate
  rules, JUnit and logs before interpretation. Preserve unsuccessful
  results. Dev 1 checks the evidence and records the release decision.
- [Temporary review coverage](https://github.com/akashmishra042006-lgtm/WaveRoot/issues/125#issuecomment-8273638773):
  Neil covers B and C and counts once. Dev 1 supplies independent review.
  This leaves D2 intact. Before any criterion change, document agreement
  on the temporary process and require two distinct approvals. No vote is
  inferred from Akash. Disclose Neil's custody of the sealed FPU bundle.

## Summary

| # | Gate item | Status | Waiting on |
| --- | --- | --- | --- |
| G1 | Cross-OS hash determinism (restated) | partial | Part 2 discovery paths |
| G2a | Clustering parses each source once | met | none |
| G2b | Track B elaborates once per design in the batch | met | none |
| G3 | Corrupted artifact isolation | met | none |
| G4 | Parallel workers give identical reports (restated) | met | none |
| G5 | SQLite lock resilience | met | none |
| G6 | UI drill-down loop and the "same register as …" link | met | none |
| G7 | Track B localization on fresh seeds | met (first grade: 0 unlocalized) | none |
| E1 | Clustering criterion on the regression suite | **failed (C4)** at the first grade | a team decision (D2: Dev 2 and Dev 3 approve any criterion change) |
| E2 | `NEW` → `PERSISTENT` → `RESOLVED` drift | partial | real development runs passed, reserved suite outstanding |
| E3 | Markdown comment under 15 KB | met | none |
| E4 | Exit codes and `scanned_artifacts` | met | none |

All three tests in `tests/test_p3_e2e.py` ran in CI run 48686110694.
E3 and E4 passed. The only violation was E1's C4.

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
  - Windows CI run 51736756141 (#135) passed the contract and signature
    hashing step. That step does not exercise discovery paths.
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
- **G2b, Track B elaboration in the batch: met, owner Neil.**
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
  - **December 26.** Dev 1 rechecked #119 (`4c0bd80`) and #120
    (`9a70757`). Tests passed for lost and retargeted include symlinks,
    configured captures and a mixed batch with one compilation. Both PRs
    have Dev 1 approval.
  - **January 1.** On main `1e16ab4` after #119, #120 and #130,
    `test_24_captures_of_one_design_elaborate_once` and
    `test_a_log_batch_elaborates_and_indexes_the_design_once` both passed.

**G3. Corrupted artifact isolation.** One 0-byte `.fst` and one compile-error
`.log` in a 24-failure batch must not stop the other 22.
- Ready in Part 1 and the spec:
  - `sign_without_report` buckets `compile_error`/`timeout`/`unlocalized`;
  - §18.5.5 says one bad artifact is a fallback-bucket member, never a
    batch failure.
- #120 already includes the batch case in `tests/test_cluster_logs.py`,
  `test_one_broken_trace_and_one_failed_build_leave_the_other_22_alone`.
  It passed with `localize_truncated=True`. The failed build is a compile
  error, the empty trace is unlocalized and the other 22 runs form one
  root cause under that test setting.
- Dev 1 also ran the CLI with #128 at `318af1a` and the #130 CLI at
  `3edf79e`. Run the same 22 fixture logs with and without the two bad
  artifacts, using separate databases, four workers, the fixture config,
  `--top tb --trace-scope tb` and `--json`. All 22 retained identical
  statuses and signature IDs. The CLI defaults leave those 22 unlocalized
  (`fail:truncated`, NO_DRIVER). This checks isolation only.
- **January 1.** On main `1e16ab4`, the G3 batch test and both CLI runs
  passed. The 22 original test names, statuses and signature IDs matched.
  With 24 inputs, the two additional outcomes were `log:build_failed` and
  `log:INVALID_INPUT`. Separately, #128 at `f885bea` passed its UTF-8 and
  UTF-16 DOCTYPE refusal tests alongside a valid UTF-16 control.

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

Met. On main, #108's `test_workers_do_not_change_the_report` compares
one worker with two six-worker runs. The first graded CLI run used four
workers (`tests/test_p3_e2e.py`).

**G5. SQLite lock resilience.** Two concurrent `waveroot cluster --db ...` runs
must both succeed with WAL mode and a busy timeout. This is all Part 2's
`store.py`. Track C's report store (`src/app/cluster_store.py`) is files with
atomic renames. The store's process and thread concurrency tests passed.
#116 adds two simultaneous CLI invocations against one new database and
checks both commits, the drift outcomes and WAL mode. On main `eb28385`,
all 50 tests across `test_p3_drift_development.py` and
`test_cluster_batch.py` passed, including this case.

**G6. UI drill-down loop, and the "same register as …" link.**
- #104 added the graph and waveform render assertions. #105 carries
  `same_register_as` in the contract and #123 displays it.
- December 26 live check. Analyze the FIFO mutant with Verilator on
  `directed`, `held_out_01` and `held_out_05`. Cluster the three real
  records with the FIFO manifest in `cases/case_01_fifo_wrap/`. Main
  `eb28385` produced the same two cluster objects as the combined
  #128/#136 stack using `--case-dir benchmarks`. The UI, API and cluster
  store were unchanged between those trees.
- In the production UI connected to the local API on the combined stack,
  Dev 1 followed the same-register link from line 38 to 40 and inspected
  both representatives. The graph nodes, waveform tracks and failure
  markers appeared at 85,000 ps (line 40) and 55,000 ps (line 38).
  Both returns restored the two linked clusters.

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

**E2. Drift.** #116 checks the CLI and SQLite history using committed
development reports and synthetic outcomes, including a pass in a different
slot. On December 26, a second development check used real simulation
records on main `eb28385`. With four workers and one fresh database, run
the directed mutant schedule of each case in a stable case-specific slot.
All four localized as new. Replacing only the FIFO record at the same path
with the correct variant resolved just its signature and left three
persistent. Removing the AXI record left two persistent and zero resolved.
This is development evidence only. The reserved suite remains on hold.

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
