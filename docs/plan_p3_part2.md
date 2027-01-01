# Phase 3, Part 2: discovery, batch runner and history store (Dev 2 / Track B)

Part 2 of `docs/PHASE3_PLAYBOOK.md` (Step 1B), on `feat/p3-batch-store`.
Spec §18 and `src/cluster/contracts.py` are the source of truth; the playbook
is background, and where they differ the spec wins. December 8, 2026.

## Dependencies

| Needs | From | State |
| --- | --- | --- |
| Cluster contracts, `scanned_artifacts`, exit codes, store ruling (§18, §18.4.4, §18.5.5) | Dev 1 | Merged (#90, #93) |
| `sign_report` / `sign_without_report` / `group` / `declared_trace_scope` | Part 1, Dev 1 | Merged (#91) |
| `waveroot cluster` calls `build_cluster_report(artifacts_dir, BuildOptions)`; exit 2 on `BatchUnusableError`; per-branch report store | Part 3, Dev 3 | Merged (#94, #97, #98). Flag wiring onto our `BuildOptions` follows this PR (P2-T2). |
| Regression suite (`runs/<case>/<schedule>/<variant>/report.json`) | Part 3, Dev 3 | Merged (#92) |
| `src/private_output.py` (`create_private`, `write_private`, `protect_state_dir`) | Dev 1 | #109, open. #108 is stacked on it: merge #109 first. |

## Done in Step 1B (core)

- `src/cluster/options.py`: `BuildOptions`, keeping the first six fields in
  #94's positional order. Also `BatchUnusableError`, and `HistoryStoreError`
  as its subclass (both are exit 2).
- `src/cluster/discovery.py`: walks the artifacts root and classifies run
  records, saved bare `CausalReport`s and cocotb anchor captures.
  - It counts passing artifacts as scanned.
  - A recognized but unreadable file is a failing artifact with a `problem`
    code. This includes a 0-byte or truncated `report.json`, one over
    `MAX_ARTIFACT_BYTES`, and JSON nested too deeply to parse.
  - **Test identity** is one rule per kind, readable or not: a run record's
    location under the root (`runs/<case>/<schedule>/<variant>`), a saved
    report's path, an anchor capture's cocotb test name.
  - Duplicates are the same file (hard or symbolic link) or the same bytes
    for the same test; identical reports of two tests are two artifacts.
  - A file symlink out of the root is not followed. WaveRoot's own
    `.waveroot/clusters/` output, anchor sidecars and other hidden
    directories are skipped.
- `src/cluster/batch.py`: `build_cluster_report`. It discovers, signs with
  `options.workers` threads, groups and classifies drift.
  - Every bad artifact becomes a fallback member and never aborts the batch:
    build failure, simulation or Track B timeout, unknown case, invalid
    capture, or an internal error.
  - A record's `case_id` must be one plain path component inside a case
    directory; `../x` is `record:CASE_NOT_FOUND`, never signed.
  - A run record's trace scope is built from its own `trace_scope_prefix`
    plus the manifest's top and DUT instance, as `src/app/adapters.py` does.
    So Verilator 5.020's `TOP.` signs like no prefix. The scope is built by
    Part 1's `declared_trace_scope`, so a malformed prefix is a
    `record:NO_TRACE_SCOPE` fallback, never a guessed scope.
  - An anchor's representative report is written to
    `.waveroot/clusters/reports/<run_id>/<the capture's relative path>`
    (beside Track C's store, one path per capture): 0600, atomically, with a
    `.gitignore` in `.waveroot/` (#109). A read-only artifacts folder makes
    such a batch unusable (exit 2).
  - `run_id` defaults to the creation time plus 8 hex digits of a hash of the
    inputs and options, so the same inputs give the same report (§18.5.4).
- `src/cluster/store.py`: `HistoryStore`, using SQLite in WAL mode with a busy
  timeout and one `BEGIN IMMEDIATE` per run. Full report files are Track C's
  (`src/app/cluster_store.py`, `.waveroot/clusters/`), as agreed on #94.
  - The switch to WAL is retried while another process holds a new database:
    Linux SQLite fails the loser of that first-open race at once, and the
    busy handler doesn't cover it (#108 review; 10 of 60 trials failed in
    WSL before, 0 of 100 after).
  - The database file is created 0600 before SQLite opens it, so `-wal` and
    `-shm` are private too, and `.waveroot/` gets its `.gitignore` (#109).
  - The version and source mode are checked with a read before the switch to
    WAL or any schema statement, so a newer or foreign SQLite file is refused
    untouched: same bytes, same journal mode (#108 re-review).
  - It stores what §18.4.4 allows. Each loaded signature is re-validated
    (its id is recomputed).
  - It records the source mode and refuses to mix modes.
  - Ids are matched only within one schema version and one branch.
  - Drift rules (for §18.4.3 review) are in its module docstring. In short:
    absent is not passed. A signature is `resolved`, and a gap counts toward
    `flaky`, only when every test that hit it was scanned again and passed.
    Any signature still open in the window resolves (failed, not run, then
    passed), and is reported resolved once.
- `tests/test_cluster_batch.py`: 48 tests. Run records wrap Part 1's committed
  real Track B reports. Anchors use a mocked resolver. Each store test uses
  its own temporary SQLite database. The tests cover:
  - the drift transitions;
  - the lookback window;
  - branch isolation;
  - the source-mode refusal and a tampered row;
  - a garbage database file and a duplicate run id;
  - 4 concurrent runs on one database, two OS processes opening new
    databases at once (P2-T8), and the WAL retry itself;
  - privacy of the database and the written reports, and a newer or foreign
    database refused with its bytes and journal mode unchanged;
  - test identity, duplicates, oversized and deeply nested files, a read
    that runs out of memory, a `report.json` holding `{}`, `[]`, `null` or
    another record (a failing member, never dropped), symlinks out of the
    root, and `case_id` traversal;
  - output that is the same with 1 or 6 workers;
  - the CLI's own options object accepted at the seam;
  - a malformed trace prefix becoming a fallback.

## Deviations from the playbook

1. **Threads with bounded subprocesses, not `ProcessPoolExecutor`.**
   Accepted by Dev 1 on #108 (gate G4 restated as "the report is identical
   across `--workers`").
   `src/app/bounded.py` already runs Track B in a fresh interpreter that is
   killed at its deadline (`subprocess`, deliberately not `fork` or
   `multiprocessing` spawn). Batch workers are threads that each wait on one
   such child. The benefits:
   - a stuck trace is killed rather than leaving a pool worker running;
   - no pyslang object ever crosses a process boundary, which meets that
     Phase 3 gate by construction;
   - Part 1's `SourceIndex`, which doesn't pickle once warm (#91 review A), is
     never pickled.

   Signing shares one `SourceIndex` per source root, behind a lock.
2. **Single elaboration: done in P2-T1** (stacked on #108). Run records and
   saved reports are already analyzed, so the batch elaborates nothing for
   them. Anchor captures share one design graph per batch, through a small
   Track C seam (`AnalysisInputs.design_graph`) that Dev 3 reviews.
3. **`representative_report_path` of a run-record cluster names the run
   record itself.** That record contains the `CausalReport`, and
   `src.app.explain.load` already reads both kinds. Track C's representative
   route (P3C-04) should use that loader. Anchor clusters name the extracted
   report that the batch writes.
4. **Log + waveform runs: done in P2-T4** (stacked on P2-T1). The clock,
   reset and simulator are declared in `--config`'s `log_runs` section.
5. **Ticket 0 (pywellen)** is formally triggered by the precheck ("shells
   out"), but measured at 0.10 s per trace. It goes last and is done only if
   P2-T7 measures over 1.5 s.

## Tickets (sequential; Opus 5.5 at `/effort medium`)

Each ticket: stay inside Part 2's files unless the ticket says it
coordinates; add tests; `uv run mypy src/` and `uv run pytest` green; one
commit. Never modify `src/cluster/contracts.py` on this branch.

### P2-T1 Single elaboration for anchor captures (coordinate with Dev 3): done
Closes Phase 3 gate G2b (Dev 1's ruling on #108: not a #108 blocker, but
Phase 3 doesn't sign off without it). Branch `feat/p3-single-elaboration`,
stacked on #108.

Every anchor in a batch shares `BuildOptions.rtl`/`top`, so a batch has one
design, and it is elaborated once.
- **Track C seam (Dev 3 approves):** `AnalysisInputs.design_graph: Path | None`.
  When set, `AnchorCausal` loads the graph, refuses it unless Track B's
  `check_design_graph` confirms it matches the RTL as it is now
  (`CAUSAL_FAILED`), and calls `slice_failure` instead of `analyze_failure`.
  `None` is the old behaviour.
- **Track B (Dev 1's review on #119):** the check covers every compiled file,
  not just the listed ones. `src/causal/elaboration.py` holds the one
  `compile_design` that both `build_design_graph` and `AssertionIndex.build`
  use; it records every file read through `` `include`` (transitively), with
  the defines and include directories. The graph stores them (graph format 2),
  `verify_sources` re-hashes the headers too, and `check_design_graph` refuses
  a graph whose sources, top, preprocessor settings or any header changed.
- **#127 (Dev 1's follow-up):** re-hashing the headers a graph read misses a
  same-named file added *earlier* in slang's search (the including file's own
  directory, then the include directories in order), which a fresh build
  would read instead. The graph now records where each `` `include`` was
  found (`include_searches`), and the check repeats the search
  (`elaboration.search_include`) and refuses a graph whose include now finds
  another file, or none. An absolute include is recorded too, since it may be
  a link to a different file by then. It also records the top as requested (`requested_top`;
  `null` when auto-detected) and refuses a graph built for a named top when
  checked without one, or the reverse (Akash's point on #119).
- **Batch side (`src/cluster/elaborate.py`):** the first capture that needs
  it builds the graph with the same files and root `analyze_resolved` uses,
  in a killable child bounded by `trace_timeout_s`. Other workers wait for
  that one build. A failed build (`CAUSAL_DESIGN_ERROR`, `CAUSAL_FAILED`,
  `CAUSAL_TIMEOUT`) is reported for every capture after resolving it, as
  per-capture elaboration did, and is not repeated.
- **Deviation from the first plan:** the graph goes to a private temporary
  directory that lives only for the batch, not to
  `.waveroot/clusters/graphs/`. Nothing is cached across batches, so a graph
  can't be stale, and nothing is written into the artifacts directory (a
  read-only artifacts folder still works).

Tests (`tests/test_cluster_elaborate.py`, 9): a 24-capture batch with 4
workers calls `build_design_graph` exactly once, and the report is
byte-identical to elaborating per capture (24 calls); a broken design is
elaborated once and every capture gets the per-capture result; the child
build matches the in-process one; a build over the limit is stopped; a graph
from edited RTL or another `top`, or after an included header changed, is never
sliced; the graph is gone after the batch. Production runs each elaboration in a child, so the counting tests run
the same code in process; `test_children_give_the_same_report` shows the
child path gives the same report.

### P2-T2 CLI flags for the extra options (Track C wires `src/app/cli.py`)
Hand Dev 3 the flag list. Each maps to a `BuildOptions` field:
- `--rtl-root`, `--trace-scope`, `--unnamed-root`, `--trace-timeout`;
- `--case-dir` (repeatable), `--localize-truncated`;
- `--history-without-source`, `--lookback`;
- `--fuzzy-threshold` / `--no-fuzzy`, `--merge-same-driver`.

#97 already catches `BatchUnusableError` and its subclass as exit 2 (our #94
review A).

### P2-T3 Report storage for the API (Track C owns it; agreed on #94)
Track C's `src/app/cluster_store.py` writes `.waveroot/clusters/<run_id>.json`
and the `latest` pointer. Part 2's side:
- the default database is `.waveroot/history.db`, beside it;
- `run_id` defaults to `YYYYMMDDTHHMMSSZ-<8 hex>` (no `:`, no leading `.`,
  never `latest`).

Landed in #98: each branch keeps its own `latest-<branch>.json`, so a
feature-branch run never replaces main's.

### P2-T4 Log + waveform runs: done
Closes Phase 3 gate G3 for raw artifacts (same ruling as P2-T1), and G2b for
logs. Branch `feat/p3-log-discovery`, stacked on P2-T1.

- **Config (ours, `src/hooks/log_parser/config.py`):** a new optional
  `log_runs` section of `.waveroot.yml`: `log_file` (default `sim.log`),
  `simulator`, `clock`, `reset`, `reset_active`, `phase`, `include_dirs`
  (relative to the file), `defines`, `simulator_roots`, `allow_unclassified`.
  `BuildOptions.config` passes it; it is never looked up implicitly. A config
  without `log_runs`, or one that doesn't validate, is exit 2. **Track C:**
  `waveroot cluster --config PATH` to wire.
- **Discovery:** a file named `log_file` is a run, named by its directory,
  unless the directory holds a `report.json` (then the record speaks for the
  run and the log is ignored). The log is scanned with the configured rules:
  - a failed build is a failure (a `compile_error` member);
  - failure events, or error-looking lines no rule matched, are a failure;
  - an empty or non-UTF-8 log is `UNREADABLE`;
  - **a log that reports no failure is scanned but is not a pass**: it never
    clears a drift signature, because a run that died early prints none
    either (the resolver's own rule). Decision for the team.
- **Signing:** Track C's `resolve_log` with the directory's one `.vcd`/`.fst`;
  mapping as for anchors with the prefix `log:`. A trace that resolves
  outside the artifacts directory (a link out) is never read; the run is
  `log:WAVEFORM_OUTSIDE_ROOT`, discovery's own boundary.
- **Elaborated once (G2b, after Dev 1's review on #120):** one
  `compile_design` per batch, with the configured include directories and
  defines, in the killable child bounded by `trace_timeout_s`. The design
  graph and the `AssertionIndex` both come from that one compilation, so G2b
  holds as written: one elaboration per `(rtl_files, defines, top)`. A timeout
  is kept and reported for every log (`TIMEOUT`, key `causal`); a compile
  error is reported for every log as `log:INVALID_INPUT`.
- **Track C seams (Dev 3 approves); defaults keep today's behaviour:**
  `LogInputs.assertion_index` (a prebuilt index), `AnalysisInputs.causal`
  (`False` resolves without Track B, with diagnostic `CAUSAL_NOT_RUN`,
  used after the one shared elaboration failed), and `AnalysisInputs.include_dirs`/`defines`, which `resolve_log`
  now fills from its `LogInputs` so Track B elaborates with the same
  preprocessor settings as the index. That also fixes `waveroot explain
  --log`, whose causal step ignored `--define`/`--include-dir` before.

Tests (`tests/test_cluster_logs.py`, 13, real Verilator captures):
- G3: a 24-run batch with a 0-byte `.fst` and a compile-error log gives
  exactly those two fallback members, and the other 22 one root cause;
- 6 logs compile the design exactly once, for both the index and the graph;
- a failed index is tried once and reported for every log;
- a define the RTL needs, declared only in `log_runs.defines`, reaches
  Track B in the batch and in a single `resolve_log`;
- a compilation over the limit stops every log once, as a timeout;
- a trace linked from outside the artifacts directory is never read;
- a clean log never resolves a failure;
- empty and non-UTF-8 logs; a log beside a run record; no config, a config
  without `log_runs`, or an invalid one;
- the declared fields and the config's place in the run id.

### P2-T5 Passing tests for cocotb regressions (done)
A cocotb regression writes captures only for failures. Without its passing
tests, drift can never clear a signature, so it never reports `resolved` or
`flaky`. Discovery now reads cocotb's `results.xml` (and the plugin's
`<test>.result.xml` under pytest) beside the captures:

- a file counts only when every `testcase` carries cocotb's `sim_time_ns`, so
  pytest's own JUnit is ignored; a malformed file, or one with a `DOCTYPE`
  (never expanded), is ignored too. An unreadable results file shows no test
  passed, and is not itself a failure;
- each case is named `classname.name`, the name the cocotb hook gives a
  capture. A passing case is a scanned pass (a `TestOutcome` with no
  signature), so a fixed test clears its signature; a skipped case is not
  scanned;
- a failing case is already its test's capture. Only when no capture names
  the test is it added, as an `unlocalized` `cocotb:NO_CAPTURE` member
  (usually the plugin is not installed), so the failure is never invisible;
- a test passing in two results files is one pass (the second is listed in
  `duplicates` as `file#test`), and a hard link to a results file is read once.

Tests (`tests/test_cluster_cocotb.py`, 6): a real capture (real VCD and RTL,
Track B) clusters as a root cause in run 1, and run 2 with only `results.xml`
reports it `resolved`; the control (the test skipped or absent) never
resolves; per-case classification; pytest JUnit, malformed and `DOCTYPE`
files; duplicate passes; an uncaptured failure is a visible member. Six
mutations (each rule removed) each fail a test.

### P2-T6 Use Part 1's scope helper (done)
`_sign_run_record` calls `declared_trace_scope` (merged in #91) instead of an
inline f-string; `test_verilator_top_prefix_signs_like_no_prefix` is kept and
`test_malformed_trace_prefix_is_a_fallback_not_a_guessed_scope` is added.

### P2-T7 Regression suite run (integration; with Dev 3's P3C-07)
An integration test that:
- runs `generate.py` on a small `--seeds`;
- runs `build_cluster_report` across two simulated commits with a temporary
  database;
- times each trace, which decides Ticket 0.

**Don't tune** the batch or drift logic on the suite before P3C-07 records
its first grade (Dev 3's request on #94).

### P2-T8 Two processes, one database (done in #108)
`test_two_processes_create_and_share_one_database`: two OS processes open six
new databases at the same instants and both runs land in each. The gate's two
parallel CLI runs (#102) remain Dev 1's end-to-end check.

### P2-T9 Drift rules into the spec (coordinate with Dev 1)
After the Part 2 PR's review settles §18.4.3, Dev 1 folds the rules from
`store.py`'s docstring into `spec.md` §18.4 in a contract PR.

### P2-T10 Same-register history for drift (after the Phase 3 grade)
#105's `same_register_as` links clusters within one report only. When the
seeds move a bug's top suspect from one line of a register to another between
runs (FIFO 38 -> 40), the new signature is `new` and nothing points at the old
one, which is not resolved either because its tests still fail. Keep a hash of
`NormalizedCone.driver_key()` per stored signature (a hash, so
`--history-without-source` still keeps no names) and report "new, same
register as <id>, last seen <commit>". Spec change via §18.4.3 with Dev 1; not
before the suite's first grade. Raised in the #105 review.

### Ticket 0 (last, conditional) Native FST reader
Only if P2-T7 measures over 1.5 s per trace: a `pywellen` reader in Track A's
`src/waveform/`. That is Track A's directory, so it's a proposal to Track A,
not a change from this branch.
