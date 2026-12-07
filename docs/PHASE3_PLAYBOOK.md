# WaveRoot — Phase 3 Playbook: Nightly Regression Clustering & Drift Tracking

This playbook is designed to be committed directly to `docs/PHASE3_PLAYBOOK.md` on `main`. It contains the post-Phase 2 verification checklist, the updated Fable-free model routing guide, the 3-person zero-conflict branch split, all copy-paste prompts for Steps 0–3, and the Phase 3 verification gates.

---

## 1. Pre-Phase 3 Verification Checklist (Post-Phase 2 Audit)

Run and confirm these two items on `main` (commit `11b464ce` or newer) before branching for Phase 3. Have Claude Code inspect the files and record findings in `docs/phase3_precheck.md`.

### Check 1: Full Phase 2 CI & Real Simulator Coverage
- [ ] Inspect `.github/workflows/ci.yml` and confirm CI actively executes (not silently skips) `tests/test_p2_e2e.py`, `tests/test_log_anchor.py`, `tests/test_cocotb_resolver.py`, and `tests/track_c/test_picorv32.py`.
- [ ] Run `uv run mypy src/` and `uv run pytest` locally and verify 0 failures.
- [ ] Confirm `docs/onboarding_test.md` passes end-to-end on a clean checkout.

### Check 2: Waveform Backend Throughput (`src/waveform/fst.py` & `pyproject.toml`)
- [ ] Inspect `src/waveform/fst.py` and `pyproject.toml`: confirm whether FST files are read natively via `pywellen` (Rust) or via subprocess conversion (`fst2vcd` / pure Python).
- [ ] Benchmark opening and slicing 50 copies of a PicoRV32 FST trace (`benchmarks/picorv32/`).
- [ ] **Decision Gate:** If `fst.py` shells out to `fst2vcd` or takes more than 1.5s per trace, add a Ticket 0 in Phase 3 Part 2 to swap the reader to `pywellen` before running parallel `waveroot cluster` batches.

---

## 2. Updated Model Stack (No Fable 5.2 Required)

| Role | Model & Effort Setting | Why It Fits |
| :--- | :--- | :--- |
| **Contract Lock & Core Algorithms** | **Claude Opus 5.5** (`/effort high`) in Claude Code | 1M context window, adaptive thinking, native repo access, top FrontierCode 2.0 performance |
| **Multi-File Scaffolding & Test Grinding** | **Claude Opus 5.5** (`/effort medium`) or **Claude Sonnet 5.5** | Fast, cost-effective ticket execution; use Sonnet 5.5 for pure unit-test expansion |
| **Architecture Second Opinion & React UI** | **GPT-6.2 Astra** (`gpt-6.2-astra`) | Strong UI generation and system design; always instruct it to explicitly list blockers/assumptions |
| **Cold PR Diff Audits** | **GPT-6.2 Sol** (`high` reasoning) or **GPT-6.2 Astra** | Cross-vendor review catches Claude blind spots at low cost |

---

## 3. Phase 3 Architecture & Core Design Rules

Phase 3 turns WaveRoot from a single-trace debugger into a CI-native regression triage engine that collapses hundreds of failing tests into unique root causes and tracks regression drift across commits.

1. **Compile `pyslang` Once Per Commit:** Re-elaborating `ast_graph.py` 200 times for 200 failing tests on the same RTL commit wastes minutes. Build the structural AST graph **once** per `(rtl_files, defines, top_module)` key and share/cache it across every trace worker via `src/causal/graph_io.py`.
2. **Keep `src/contracts.py` Lean:** Put Phase 3's clustering and history schemas in a dedicated `src/cluster/contracts.py` module so V1 and Phase 2 tests never churn.
3. **Seed-Invariant Signature Normalization:** Two randomized seeds hitting the exact same RTL bug fail at different timestamps (`sim_time_ps`) and carry different data payloads. `RootCauseSignature` must hash **structural + control-flow identity** (repo-relative POSIX RTL path, line span, module/signal path stripped of testbench top prefix, active branch predicate chain, and failure archetype)—never timestamps or data payloads.
4. **Zero-Infra Historical Store (`sqlite3`):** Use Python's built-in `sqlite3` (WAL mode) in `.waveroot/history.db` storing only lightweight run summaries, commit SHAs, test names, and signature hashes (zero raw RTL or waveforms).

---

## 4. Three-Part Team Split (Zero-Conflict Branches)

| Part & Owner | Git Branch | Owned Directories | Core Deliverable | Model Split |
| :--- | :--- | :--- | :--- | :--- |
| **Step 0 (Dev 1)** | `main` | `docs/phase3_precheck.md`, `src/cluster/contracts.py`, `tests/fixtures/cluster/` | Verify Phase 2 checks, lock Phase 3 contracts & multi-failure mock fixtures | **Opus 5.5** (`/effort high`) |
| **Part 1 (Dev 1)** | `feat/p3-signature` | `src/cluster/canonicalize.py`, `src/cluster/signature.py`, `src/cluster/grouper.py`, `tests/test_cluster_signature.py` | Seed-invariant `NormalizedCone`, SHA-256 `RootCauseSignature`, near-duplicate similarity grouping, failure archetype tagging | **Opus 5.5** (`high`) -> **Opus 5.5** (`medium`) |
| **Part 2 (Dev 2)** | `feat/p3-batch-store` | `src/cluster/discovery.py`, `src/cluster/batch.py`, `src/cluster/store.py`, `tests/test_cluster_batch.py` | Artifact discovery, single-elaboration AST cache + parallel worker pool, SQLite historical drift tracker (`NEW`/`PERSISTENT`/`FLAKY`/`RESOLVED`) | **Opus 5.5** (`high`) -> **Opus 5.5** (`medium`) |
| **Part 3 (Dev 3)** | `feat/p3-cli-ui-bench` | `src/app/cluster_cli.py`, `src/app/api.py`, `ui/src/components/ClusterView.tsx`, `benchmarks/regression_suite/`, `tests/test_p3_e2e.py` | `waveroot cluster` CLI (`--json` & `--markdown` PR summary), `/api/clusters` FastAPI route, React blast-radius triage panel, 24-run multi-seed benchmark | **Opus 5.5** (`medium`) + **GPT-6.2 Astra** (UI) |

---

## 5. Ready-to-Run Prompt Playbook

### Step 0: Pre-Check & Phase 3 Contract Lock on `main`
* **Owner:** Dev 1 on `main`
* **Model:** `claude-opus-5-5` (`/effort high`)
* **Action:** Run once, commit, and push to `main` before Dev 2 and Dev 3 branch.

```xml
<role>
You are the Chief Systems Architect for `WaveRoot`.
</role>

<context>
Read `spec.md`, `CLAUDE.md`, `.github/workflows/ci.yml`, `pyproject.toml`, `src/waveform/fst.py`, and `src/contracts.py`.
Before building Phase 3 (Nightly Regression Clustering), we need to verify our Phase 2 baseline and lock Phase 3's additive data contracts. Do NOT modify V1/Phase 2 models in `src/contracts.py`.
</context>

<task>
1. Audit `.github/workflows/ci.yml` and `src/waveform/fst.py` and write concrete findings into `docs/phase3_precheck.md`:
   - Confirm whether CI executes `tests/test_p2_e2e.py`, `tests/test_log_anchor.py`, `tests/test_cocotb_resolver.py`, and `tests/track_c/test_picorv32.py`.
   - Confirm whether `src/waveform/fst.py` uses native `pywellen` or shells out to `fst2vcd`, and note any throughput bottleneck for 100+ trace batches.
2. Create `src/cluster/__init__.py` and `src/cluster/contracts.py` (Pydantic v2, strict mypy) defining:
   - `DriftStatus` enum: `NEW`, `PERSISTENT`, `FLAKY`, `RESOLVED`, `UNKNOWN`
   - `ClusterMember`: `test_name`, `artifact_path`, `anchor_source`, `fail_time_ps`, `top_suspect_file`, `top_suspect_line`, `status` (`LOCALIZED`, `UNLOCALIZED`, `COMPILE_ERROR`, `TIMEOUT`)
   - `NormalizedCone`: seed-invariant representation (canonicalized RTL file relative path, line span, module hierarchy stripped of testbench root, top active branch predicates, failure archetype)
   - `RootCauseSignature`: deterministic `signature_id` (16-char hex prefix of SHA-256), `schema_version`, `normalized_cone`, `human_label`
   - `FailureCluster`: `signature`, `blast_radius` (int), `affected_modules`, `drift_status`, `first_seen_commit`, `representative_member`, `representative_report_path`, `members: list[ClusterMember]`, `suggested_sva`
   - `ClusterReport`: `run_id`, `commit_sha`, `created_at_utc`, `total_artifacts`, `localized_count`, `unlocalized_count`, `compile_error_count`, `clusters: list[FailureCluster]` (sorted by blast_radius desc, then signature_id asc)
3. Create deterministic mock fixtures in `tests/fixtures/cluster/mock_cluster_report.json` (12 failing runs collapsing into 3 clusters: 7 FIFO wrap failures, 3 AXI skid drops, 2 unlocalized timeouts) and `tests/test_cluster_contracts.py`.
4. Run `uv run mypy src/` and `uv run pytest tests/test_cluster_contracts.py` until green.
</task>
```

---

### Step 1A: Dev 1 — Signature Normalization & Grouping
* **Branch:** `feat/p3-signature`
* **Model:** `claude-opus-5-5` (`/effort high`)

```xml
<role>
You are the Principal Verification & Causal Deduplication Architect owning `src/cluster/canonicalize.py`, `src/cluster/signature.py`, and `src/cluster/grouper.py`.
</role>

<context>
Read `spec.md`, `src/contracts.py`, `src/cluster/contracts.py`, `src/causal/backward_slicer.py`, and `ui/fixtures/real_fifo_fail.json`.
Do NOT touch `src/waveform/`, `src/causal/`, or `src/app/`.
</context>

<task>
1. Implement `src/cluster/canonicalize.py`:
   - Convert a `CausalReport` into a seed-invariant `NormalizedCone`.
   - Strip absolute filesystem prefixes (normalize to repo-relative POSIX paths), strip testbench top-level prefixes (`TOP.`, `tb.`, `tb_top.`), strip cycle timestamps and data payloads, and preserve canonical `(rtl_file, line_start, line_end, module_name, signal_stem, active_predicate_lines)`.
   - Classify deterministic failure archetypes (e.g., `X_PROPAGATION`, `HANDSHAKE_DROP`, `COUNTER_OR_PTR_WRAP`, `ARITHMETIC_OVERFLOW`, `CONTROL_BRANCH`, `UNKNOWN`) from graph metadata and 4-state transitions.
2. Implement `src/cluster/signature.py`:
   - Compute a deterministic SHA-256 `RootCauseSignature` from canonical JSON serialization of `NormalizedCone` so identical RTL bugs triggered on different seeds, timestamps, or testbench wrappers ALWAYS hash to the exact same `signature_id`.
   - Handle `UNLOCALIZED`, `TIMEOUT`, and `COMPILE_ERROR` reports in dedicated deterministic fallback buckets rather than mixing them into RTL bug clusters.
3. Implement `src/cluster/grouper.py`:
   - Group `list[tuple[ClusterMember, CausalReport]]` by exact `signature_id`.
   - Add an optional secondary near-duplicate merge pass (`--fuzzy-threshold`, default `0.80` Jaccard similarity on normalized top-5 suspect `(file, line)` pairs) that records merged sub-signatures transparently so engineers can inspect why two traces grouped together.
   - Select the cleanest `representative_member` per cluster (shortest causal cone with highest localization confidence).
4. Write thorough tests in `tests/test_cluster_signature.py` proving:
   - Two different seeds of the same bug produce the identical `signature_id`.
   - Two distinct bugs in the same `.sv` file at different lines never collide.
   - Cross-platform path normalization (Windows backslashes vs WSL POSIX paths) hashes identically.
5. Output `docs/plan_p3_part1.md` with remaining polish tickets for Opus 5.5 (`medium`).
</task>
```

---

### Step 1B: Dev 2 — Discovery, Parallel Batch Runner & SQLite Drift Store
* **Branch:** `feat/p3-batch-store`
* **Model:** `claude-opus-5-5` (`/effort high`)

```xml
<role>
You are the Lead Systems Performance & Persistence Architect owning `src/cluster/discovery.py`, `src/cluster/batch.py`, and `src/cluster/store.py`.
</role>

<context>
Read `spec.md`, `docs/phase3_precheck.md`, `src/cluster/contracts.py`, `src/app/service.py`, `src/app/bounded.py`, and `src/causal/graph_io.py`.
Do NOT touch `src/cluster/signature.py` or `ui/`.
</context>

<task>
1. If `docs/phase3_precheck.md` flagged a slow `fst2vcd` bottleneck in `src/waveform/fst.py`, document Ticket 0 in `docs/plan_p3_part2.md` to add native `pywellen` support before scaling batch runs.
2. Implement `src/cluster/discovery.py`:
   - Scan a regression directory for failure artifacts: `.waveroot/anchors/*.json` (Phase 2 cocotb hooks), paired `(sim.log, *.fst/*.vcd)` directories, or pre-generated `CausalReport` JSONs.
   - Deduplicate discovered artifacts deterministically and skip passing tests.
3. Implement `src/cluster/batch.py`:
   - **Single-Elaboration AST Reuse:** Build the `pyslang` AST dependency graph ONCE per unique `(rtl_files, top_module)` using `src/causal/graph_io.py` serialization/caching instead of re-elaborating for every failing trace.
   - Run per-artifact anchor resolution and backward slicing in parallel (`ProcessPoolExecutor` with configurable `--workers` and per-trace timeout/memory bounds reusing `src/app/bounded.py` conventions).
   - Ensure a single corrupted FST or timed-out worker records a `TIMEOUT` / `UNLOCALIZED` `ClusterMember` without aborting the entire batch.
4. Implement `src/cluster/store.py` (using stdlib `sqlite3`, WAL mode):
   - Persist lightweight run metadata (`runs`, `cluster_occurrences`, `signatures`) in `.waveroot/history.db` (storing zero raw RTL source code or waveforms).
   - Implement `classify_drift(current_signatures, branch, lookback_runs=10)` returning `NEW` (unseen in lookback window), `PERSISTENT` (failed in immediately preceding run), `FLAKY` (seen in lookback window with at least one passing gap between occurrences), and `RESOLVED` (present in previous run, absent now).
5. Write unit and concurrency tests in `tests/test_cluster_batch.py` (using mocked workers and temporary SQLite DBs) and output `docs/plan_p3_part2.md` with sequential tickets for Opus 5.5 (`medium`).
</task>
```

---

### Step 1C: Dev 3 — CLI, FastAPI Routes, Multi-Seed Benchmark & React UI
* **Branch:** `feat/p3-cli-ui-bench`
* **Part 1 (CLI/API/Bench):** `claude-opus-5-5` (`/effort medium`)

```xml
<role>
You are the Lead Verification DX & Benchmark Architect owning `src/app/cluster_cli.py`, cluster routes in `src/app/api.py`, and `benchmarks/regression_suite/`.
</role>

<context>
Read `spec.md`, `src/cluster/contracts.py`, `tests/fixtures/cluster/mock_cluster_report.json`, `src/app/cli.py`, `src/app/explain.py`, and `benchmarks/picorv32/e2e.py`.
Build against `mock_cluster_report.json` and thin adapter seams so your branch merges cleanly with Parts 1 and 2. Do NOT touch `src/cluster/signature.py` or `src/cluster/batch.py`.
</context>

<task>
1. Implement `src/app/cluster_cli.py` and register `waveroot cluster` in `src/app/cli.py`:
   - Inputs: `<artifacts_dir>`, `--rtl`, `--top`, `--workers`, `--db .waveroot/history.db`, `--commit-sha`, `--json`, `--markdown <out.md>`.
   - Rich terminal output: top headline ("X failing runs collapsed into Y unique root causes"), ranked blast-radius table showing `Signature ID`, `Drift` (`NEW`/`PERSISTENT`/`FLAKY`), `Failures`, `Top Suspect (file:line)`, and `Representative Test`, plus an expandable suggested SVA per cluster.
   - `--markdown` formatter: compact, self-contained GitHub PR comment table (strictly under 15 KB, no external URLs) ready for Phase 4's GitHub Action.
   - Deterministic exit codes: `0` (0 failures), `1` (clusters found), `2` (compile error / invalid input).
2. Add read-only FastAPI endpoints in `src/app/api.py` (`GET /api/clusters/latest`, `GET /api/clusters/{signature_id}/representative`) serving `ClusterReport` and linking directly to the existing single-trace report endpoint.
3. Build `benchmarks/regression_suite/generate.py`:
   - Generate a deterministic 24-failure multi-seed regression directory across existing V1 benchmarks (`case_01_fifo_wrap`, `case_02_axi_skid`, `case_03_mac_overflow`, `case_04_alu_xprop` using held-out `.stim` seeds) and `benchmarks/picorv32/` (3 injected bugs across multiple test cases) with a ground-truth `expected_clusters.json` grading manifest (target: Adjusted Rand Index = 1.0, zero false merges).
4. Write CLI/API tests in `tests/track_c/test_cluster_cli.py` and output `docs/plan_p3_part3.md`.
</task>
```

* **Part 2 (React UI):** `GPT-6.2 Astra`

```xml
<role>
You are a Principal Frontend & EDA Visualization Engineer.
</role>

<context>
Inspect `src/cluster/contracts.py`, `tests/fixtures/cluster/mock_cluster_report.json`, `ui/src/App.tsx`, `ui/src/styles.css`, and `ui/src/components/Summary.tsx`.
Match our existing WaveRoot UI visual design, theme tokens (`ui/src/theme.ts`), and strict schema validation pattern (`ui/src/model/validate.ts`).
</context>

<task>
Build the Nightly Regression Triage view in `ui/`:
1. Add TypeScript types and runtime validators for `ClusterReport` in `ui/src/model/cluster.ts`.
2. Build `ui/src/components/ClusterView.tsx` showing:
   - KPI strip: Total Failing Runs, Unique Root Causes, Compression Ratio (e.g. "12 -> 3"), and New Regressions count.
   - Ranked Blast-Radius Table: Signature badge, Drift pill (`NEW` red, `PERSISTENT` amber, `FLAKY` purple), Blast Radius bar, Top Suspect `file:line`, and collapsible list of affected tests.
   - One-click "Inspect Representative Trace" action that loads the cluster's representative `CausalReport` directly into the existing `Graph.tsx` + `Waveform.tsx` + `Evidence.tsx` debugger view, with a breadcrumb back to the cluster overview.
3. Add a fixture in `ui/fixtures/cluster_demo.json` and Vitest tests in `ui/src/test/cluster.test.tsx`.
4. Explicitly report any contract gaps, missing API fields, or layout edge cases rather than silently working around them.
</task>
```

---

### Step 2: Ticket Grinding & Cold PR Audit (All 3 Devs)

#### A. Ticket Grinding (`claude-opus-5-5` at `/effort medium` or `claude-sonnet-5-5`)
After Step 1 finishes, commit your core module, run `/clear`, and execute your generated `docs/plan_p3_part[1/2/3].md`:

```xml
<role>
You are a Senior Systems Engineer executing Phase 3 tickets on branch `feat/p3-[signature | batch-store | cli-ui-bench]`.
</role>

<context>
Read `spec.md`, `src/cluster/contracts.py`, and `docs/plan_p3_part[1/2/3].md`.
</context>

<task>
Execute each ticket in `docs/plan_p3_part[1/2/3].md` sequentially.
For every ticket:
1. Stay strictly inside your track's directory boundary.
2. Add unit and edge-case tests in `tests/`.
3. Run `uv run mypy src/` and `uv run pytest` until 100% green.
4. Make one atomic git commit per ticket.
When all tickets pass, open a PR against `main` via `gh pr create --base main`.
</task>

<constraints>
- NEVER modify `src/cluster/contracts.py` on a feature branch.
</constraints>
```

#### B. Cold PR Audit (`GPT-6.2 Sol` at `high` reasoning or `GPT-6.2 Astra`)
Before merging any PR into `main`, export `git diff main...HEAD > pr_p3.patch` and run:

```xml
<role>
You are an Adversarial Principal Systems & EDA Reviewer auditing a Phase 3 Pull Request for `WaveRoot`.
</role>

<context>
Inspect `src/cluster/contracts.py` and the attached `pr_p3.patch`.
</context>

<task>
Audit strictly for these Phase 3 failure modes and explicitly report EVERY blocking defect or hidden assumption (do not omit obstacles):
1. Signature instability: any timestamp, absolute path, OS separator, dict iteration order, or random seed value leaking into `RootCauseSignature.signature_id`.
2. False merges: distinct RTL bugs in the same module colliding onto the same hash or over-aggressive fuzzy Jaccard merging.
3. Concurrency / multiprocessing hazards: unpicklable `pyslang` objects sent across `ProcessPoolExecutor` boundaries, zombie simulator/worker processes, or SQLite `database is locked` errors under parallel writes.
4. Drift misclassification: off-by-one history queries mislabeling `NEW` vs `PERSISTENT` vs `FLAKY` when CI runs are skipped or aborted.
5. UI / API drift: mismatched field names between `src/cluster/contracts.py`, `src/app/api.py`, and `ui/src/model/cluster.ts`.
Output ONLY blocking bugs with exact `file:line` fixes, or `LGTM - SAFE TO MERGE`.
</task>
```

---

### Step 3: Phase 3 E2E Integration on `main`
* **Owner:** Dev 2 or Dev 3 after all 3 PRs merge to `main`
* **Model:** `claude-opus-5-5` (`/effort medium`)

```xml
<role>
You are the Integration Engineer wiring Phase 3 end to end on `main`.
</role>

<context>
Read `spec.md` and `src/cluster/contracts.py`. All three Phase 3 branches have been merged into `main`.
</context>

<task>
Wire `src/cluster/discovery.py`, `src/cluster/batch.py`, `src/cluster/signature.py`, `src/cluster/grouper.py`, `src/cluster/store.py`, and `src/app/cluster_cli.py` together in `tests/test_p3_e2e.py`.
Run `waveroot cluster` end-to-end against `benchmarks/regression_suite/` across two simulated commits in a temporary SQLite DB, and verify:
1. 100% clustering purity against `expected_clusters.json` (zero false merges, zero split bugs).
2. `NEW` -> `PERSISTENT` -> `RESOLVED` drift transitions work accurately.
3. `--markdown` output stays under 15 KB and renders cleanly.
Run `uv run mypy src/` and `uv run pytest tests/test_p3_e2e.py -v` until 100% green.
</task>
```

---

## 6. Phase 3 Verification Gate (Before Starting Phase 4)

- [ ] **Cross-OS Hash Determinism:** Identical `signature_id` values on Windows and WSL Ubuntu for the same failure directory.
- [ ] **Single-Elaboration Speedup:** `pyslang` elaborates once per unique RTL design across the 24-run benchmark batch.
- [ ] **Corrupted Artifact Isolation:** One 0-byte `.fst` and one compile-error `.log` inside a 24-failure batch do not crash the remaining 22 valid traces.
- [ ] **`ProcessPoolExecutor` Pickling Check:** No live `pyslang` C++ AST objects cross multiprocessing queues (works on both Windows `spawn` and Linux `fork`).
- [ ] **SQLite Lock Resilience:** Two concurrent `waveroot cluster --db ...` runs succeed cleanly with WAL mode + busy timeout.
- [ ] **UI Drill-Down Loop:** `npm --prefix ui run build` and `npm --prefix ui test` pass, and clicking a cluster row loads its representative trace into `Graph.tsx` and `Waveform.tsx`.