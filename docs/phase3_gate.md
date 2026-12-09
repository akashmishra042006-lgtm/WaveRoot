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

Status as of December 9, 2026, with Parts 1 and 3 merged and Part 2 not yet
opened.

## Summary

| # | Gate item | Status | Waiting on |
| --- | --- | --- | --- |
| G1 | Cross-OS hash determinism (restated) | partial | Part 2 discovery paths |
| G2 | Single elaboration per design | partial | Part 2 worker layout (D3) |
| G3 | Corrupted artifact isolation | pending | Part 2 discovery |
| G4 | `ProcessPoolExecutor` pickling | partial | Part 2 batch |
| G5 | SQLite lock resilience | pending | Part 2 store |
| G6 | UI drill-down loop | partial | Track C assertion + a live run |
| E1 | Clustering purity on the regression suite | pending | Part 2, ruling D1 |
| E2 | `NEW` → `PERSISTENT` → `RESOLVED` drift | pending | Part 2 identity and lookback rules |
| E3 | Markdown comment under 15 KB | partial | the end-to-end run |
| E4 | Exit codes and `scanned_artifacts` | partial | the end-to-end run |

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

**G2. Single elaboration.** Clustering never elaborates.
- Part 1 does one syntax-only pyslang parse per unique `(path, SHA-256)`.
  `test_each_unique_source_is_parsed_once_per_batch`: 41 real reports, 4
  files, 4 parses.
- Track B elaborates during `analyze`, once per run, before clustering.
  That is Phase 2's cost, not the batch's.
- To close: decide D3.

**G3. Corrupted artifact isolation.** One 0-byte `.fst` and one compile-error
`.log` in a 24-failure batch must not stop the other 22.
- Ready in Part 1 and the spec:
  - `sign_without_report` buckets `compile_error`/`timeout`/`unlocalized`;
  - §18.5.5 says one bad artifact is a fallback-bucket member, never a
    batch failure.
- To close: Part 2's discovery has to handle both files. The end-to-end test
  then gets a case that adds them to the suite's artifacts. Their file layout
  is Part 2's, so it isn't written yet.

**G4. `ProcessPoolExecutor` pickling.** Met for Part 1:
- a warm `SourceIndex` holds no pyslang object (#91 review, Neil A);
- `test_warm_indexes_sign_identically_in_worker_processes` signs real reports
  in real `spawn` and `fork` worker pools and compares the results with the
  serial ones.

To close, Part 2's batch must use process workers with `--workers N` and run
in the end-to-end test (it passes `--workers 4`).

**G5. SQLite lock resilience.** Two concurrent `waveroot cluster --db ...` runs
must both succeed with WAL mode and a busy timeout. This is all Part 2's
`store.py`. Track C's report store (`src/app/cluster_store.py`) is files with
atomic renames, not SQLite. To close: a concurrency test in Part 2's PR, then
two parallel CLI runs here.

**G6. UI drill-down loop.**
- Met: on Dec 9 `npm --prefix ui run build` passed, and `npm --prefix ui test`
  passed 135 of 135.
- Partial: the cluster tests open a cluster's representative run and reach
  the analysis view (`failure-strip`, the breadcrumb, back to the clusters).
  - They use a mocked client.
  - They don't assert that `Graph.tsx` and `Waveform.tsx` render, which is
    what the gate names.
- To close:
  - Track C adds those two assertions to the drill-down test;
  - Dev 1 checks one real loop: `waveroot cluster` on the suite, then
    `waveroot serve`, then a click through to the graph and waveform.

## End-to-end run (playbook §5 Step 3, `tests/test_p3_e2e.py`)

**E1. Purity against `expected_clusters.json`.** The test generates the
default suite (6 seeds × 4 cases, mutant and correct: 48 runs) and runs the
real CLI with 4 workers and a fresh history database. Then it grades with
`benchmarks/regression_suite/grade.py`. It asserts what must hold whatever the
grouping:
- every failing run is a member, and nothing else is;
- no false merges;
- no false positive joins a bug's cluster.

It prints the split bugs, ARI and unlocalized-per-bug counts for this file,
asserting nothing about them until D1 is ruled. The suite is the independent
check of Part 1's rules: its first clustering run is reported here once, as
found, and the rules are not tuned on it (suite README, #91).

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

## Decisions needed

- **D1. Split bugs (Dev 1).** The playbook's E1 says "zero false merges, zero
  split bugs". Part 1 measured (#91) that grouping alone cannot avoid splits
  while Track B's rank-1 suspect varies by seed: the FIFO bug splits 5/4
  between lines 38 and 40 on the development set.
  - Proposal: hard criteria are full coverage and zero false merges. A split
    bug passes only when every cluster it splits into is a `root_cause`
    cluster of the same register (linked by `related_by_driver`). Splits are
    reported with their counts.
  - The alternative keeps "zero split bugs", which then waits on Track B
    (Part 1's deferred P1-T6).
- **D2. Who runs Step 3.** The playbook names "Dev 2 or Dev 3". CLAUDE.md
  gives final end-to-end integration to Dev 1. Proposal: Dev 1 owns
  `tests/test_p3_e2e.py` and this file; Dev 2 and Dev 3 review them.
- **D3. "Elaborates once" with workers (Part 2).** Each worker that builds its
  own `SourceIndex` parses each file once *per worker*, at most `workers × files`
  parses. To meet the gate literally, Part 2 ships the warm index (it pickles,
  G4) or warms it before forking. Neil to propose in Part 2.
