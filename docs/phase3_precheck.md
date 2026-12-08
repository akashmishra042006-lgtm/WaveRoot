# Phase 3 pre-check (Step 0, Dev 1)

Checklist from `docs/PHASE3_PLAYBOOK.md` §1, run on `main` at `591aaf9`
(#89 merged) on December 7, 2026. Machine: macOS (Apple silicon), Verilator
5.054, Icarus 13.0, GTKWave `fst2vcd` built from v3.3.116 source.

## Check 1: Phase 2 CI and real-simulator coverage

### What CI runs

`.github/workflows/ci.yml` has three jobs on every PR and push to `main`:

- **python**: `cmp CLAUDE.md AGENTS.md`, `uv sync --locked`, `uv run mypy src/`,
  `uv run pytest -m "not integration" -q`.
- **simulators**: installs Verilator, Icarus and GTKWave from Ubuntu 24.04 apt
  (Verilator 5.020), then `uv run pytest -m integration -q`, then the UI live
  check against the real API.
- **ui**: Vitest, strict build, Chrome layout check.

Latest `main` CI run (591aaf9, run 47929996910, green): unit **1193 passed, 2
skipped**; integration **119 passed, 10 skipped**; UI 109 passed.

### The four named files

| File | Runs in CI? | Notes |
| --- | --- | --- |
| `tests/test_p2_e2e.py` | **Yes** (integration) | Hard-fails if Verilator or `uv` is missing. Gets cocotb 1.9.2 through `uv run --with`, so it doesn't depend on project extras. |
| `tests/test_log_anchor.py` | **Yes** (unit lane) | No skips or integration marks. |
| `tests/test_cocotb_resolver.py` | **Partly** | Unit tests run. `test_real_capture_to_anchor_to_causal` (integration, 2 params) **always skips in CI**. The cocotb-2 param needs `cocotb_tools`, which is in the `cocotb-test` extra, and CI runs `uv sync --locked` without extras. The cocotb-1.9 param needs `WAVEROOT_COCOTB19_PYTHON`, which CI never sets. |
| `tests/track_c/test_picorv32.py` | **Yes**, except 2 tests | The 5 integration tests run (build plus three bugs plus localization). `test_programs_disassemble_cleanly_with_llvm` (2 params) skips without `llvm-mc`. These are the unit lane's 2 skips. |

**All 10 integration skips in CI are the real cocotb captures:** 8 from
`tests/test_cocotb_hook.py::test_real_classic_capture_after_exit` (2 sims × 2
runner kinds × 2 cocotb versions) and 2 from the resolver test above. So the
Phase 2 cocotb hook and resolver are exercised against a real simulator
**only locally**, never in CI. `test_p2_e2e.py` covers the same path end to end
on PicoRV32, so this is not a correctness hole on `main` today, but a
regression in the hook's runner wrapping would not be caught by CI.

**Recommended follow-up (not in this PR; `ci.yml` is shared config):** in the
simulators job, run `uv sync --locked --extra cocotb-test` so the cocotb-2
params run on Verilator 5.020, if cocotb 2.x accepts it. If it doesn't, Icarus
only. Also point `WAVEROOT_COCOTB19_PYTHON` at a `uv venv` with cocotb 1.9.2
(Linux has wheels). Track C owns CI; flag it to Dev 3.

### Local run (mypy plus the whole suite, both lanes)

- `uv run mypy src/`: **Success: no issues found in 46 source files.**
- `uv run pytest` (no marker filter): **1297 passed, 27 skipped, 0 failed** in
  20 min.
  - 10 skips: the cocotb real-capture tests above (same reason as CI; the
    1.9 interpreter was not exported for this run).
  - 15 skips: `tests/track_c/test_runner.py`, `os.waitid` is Linux-only
    (known, #24). These run in CI.
  - 2 skips: `llvm-mc` not installed.

Result: **0 failures** locally and in CI. This was measured before this PR's
changes; the PR adds `tests/test_cluster_contracts.py` (43 tests, all pass).

### Onboarding test: **not run (open)**

`docs/onboarding_test.md` needs a cold tester who is not Dev 1, 2 or 3,
observed by one of us. An agent can't stand in, and Dev 1 can't be cold. Its
prerequisite (#79's README section) is merged. **Status: blocked on finding a
tester.** It doesn't block Phase 3 branching.

## Check 2: waveform backend throughput

`src/waveform/fst.py` **shells out to GTKWave's `fst2vcd`** (argument list, no
shell, stdout captured in memory), then parses the VCD text with Track A's
pure-Python `parse_vcd`. `pywellen` is **not** a runtime dependency; it appears
only in the `cocotb-test` extra, for one test that decodes FST blocks.

**Benchmark:** 50 copies of a PicoRV32 FST (bug 1 run from
`benchmarks/picorv32/run.py`: 42,497 bytes, 394 signals, 13.04 µs simulated,
1.1 MB of VCD text). Each copy went through `fst2vcd` → `parse_vcd` →
`get_window_slice` of 64 signals over full coverage, sequentially in one
process:

| Stage | Median | Max |
| --- | --- | --- |
| `fst2vcd` subprocess | 0.010 s | 0.011 s |
| `parse_vcd` | 0.048 s | 0.054 s |
| slice (64 signals) | 0.042 s | 0.050 s |
| **per trace** | **0.102 s** | **0.109 s** |

50 traces took **5.1 s** in total. Script: `fst_bench.py` (kept out of the
repo; it imports only `src.waveform`).

**Decision gate.** The playbook's rule is "shells out to `fst2vcd` **or** more
than 1.5 s per trace". The first clause holds, so Ticket 0 (native `pywellen`
reader) is **formally triggered** and should be listed in
`docs/plan_p3_part2.md`. The measurement does **not** support making it a
priority. Per-trace cost is about 15x under the limit, and the subprocess is
the cheapest stage, about 10% of the time. Parsing and slicing in Python
dominate, and a pywellen reader would only help them if it also replaced
`parse_vcd`. Caveat: PicoRV32 traces are short. A nightly regression with
long traces (millions of value changes) scales roughly linearly in VCD text
size and should be re-measured before Ticket 0 is dropped. **Dev 1
recommendation:** Ticket 0 is optional and goes last in Part 2, unless Dev 2's
batch benchmark measures over 1.5 s per trace on real regression traces.

## Notes for Phase 3 that the playbook does not cover

1. **Windows.** The Phase 3 gate asks for identical `signature_id` values "on
   Windows and WSL Ubuntu". The November 19 ruling is that Windows is
   unsupported natively (WSL2 only). The contract makes this gate checkable
   without Windows: paths must be relative POSIX before hashing (§18.2.4), and
   a pinned-hash test locks the canonical JSON. Part 1 still has to normalize
   Windows spellings from artifacts it reads. **Decided in the #90 reviews
   (Neil and Akash agree):** the gate is restated as "Windows-style input
   paths hash identically". Part 1 tests it with Windows, WSL and POSIX
   spellings of the same artifacts.
2. **`RESOLVED` clusters.** A resolved signature has no members, so it can't
   be a `FailureCluster` (no representative, `blast_radius` 0). The contract
   lists them separately in `ClusterReport.resolved` (§18.4).
3. **Counts.** The playbook's report has localized, unlocalized and
   compile-error counts but no timeout count, so the counts could not add up.
   `timeout_count` is added (§18.5).
4. **Playbook file paths.** Every existing file the playbook's prompts read
   is on `main` (`src/causal/graph_io.py`, `src/app/api.py`,
   `src/app/bounded.py`, `src/app/service.py`,
   `ui/fixtures/real_fifo_fail.json`).
5. **Empty reports and exit codes.** From Akash's #90 review: a report now
   carries `scanned_artifacts`, so "nothing failed" and "nothing found" differ,
   and `waveroot cluster` exits 0/1/2 (§18.5.5). The playbook's
   "compile error → 2" is replaced: one bad artifact becomes a fallback-bucket
   member instead of failing the batch and hiding the real failures.
6. **Pending ruling: what `history.db` may store.** The playbook says "zero
   raw RTL source code". But `ResolvedSignature` carries a full signature,
   whose cone holds one normalized statement and its enclosing conditions, so
   emitting `resolved` entries needs the store to keep each signature's
   canonical JSON. Neil proposes restating the rule as "no RTL files,
   waveforms or logs; each signature row stores its canonical identity JSON,
   line numbers and label". The alternative is slimming `ResolvedSignature`
   to `signature_id` + `human_label`, which is a contract change. Dev 1 to
   rule before Part 2's store PR.
