# Phase 3 Part 1: signatures and grouping (Dev 1)

Branch `feat/p3-signature`. It builds on the cluster contract (spec §18, PR #90)
and owns `src/cluster/canonicalize.py`, `signature.py`, `grouper.py` and
`tests/test_cluster_signature.py`. It does not touch `src/waveform/`,
`src/causal/` or `src/app/`.

## What landed (core)

- **`canonicalize.py`**: turns a `CausalReport` into a `NormalizedCone`, using
  only the rank-1 suspect's location and the RTL text:
  - module name and enclosing `if`/`case`/generate predicate lines come from a
    syntax-only pyslang parse;
  - the source must still match the report's SHA-256;
  - `signal_stem` is relative to the analysis's **declared** trace scope
    (`analyze`: recorded prefix + manifest top + DUT instance, e.g. `tb.dut`).
    Stripping `TOP`/`tb`/`tb_top` by name happens only when a caller passes
    `testbench_roots` explicitly, because name matching can drop a design
    instance named `tb` or keep a testbench top named `top` (Akash, #91);
  - the archetype comes from a fixed rule;
  - `normalize_rtl_path` folds Windows, WSL and POSIX spellings.
- **`signature.py`**: `sign_report` and `sign_without_report`, the
  per-artifact seam for Part 2's workers. They produce a `SignedArtifact`
  (member, signature, report path, top-5 profile, representative-ranking
  data). Unlocalized reports go to fallback buckets keyed
  `<status>:<smallest diagnostic code>`, and canonicalization refusals to
  `canonicalize:<CODE>`.
- **`grouper.py`**: exact grouping by `signature_id`, then a disclosed
  near-duplicate pass (top-5 Jaccard ≥ 0.80; the same-driven-register rule
  is opt-in after P1-T1), comparing against primaries only.
  `related_by_driver` links same-register clusters for displays without
  merging them. The representative is not truncated, has
  the smallest graph, and is then picked by key. Drift is left `unknown` for
  Part 2.

## Evidence (real Track B output, committed in `tests/fixtures/cluster/real/`)

`waveroot analyze --json` ran on every mutant schedule of the four V1
benchmarks (on macOS, Verilator 5.054 / Icarus 13.0). **41 failing schedules →
5 clusters by default, with no false merges.** The FIFO bug splits in two,
and the opt-in same-driver rule gives exactly 4 (one per bug).

**This is a development-set result, not an independent one.** The 41
schedules include the held-out profiles 01–08, and the grouping rules (the
truncation policy, keeping same-driver opt-in, the Jaccard threshold) were
chosen while looking at them. Part 3's `benchmarks/regression_suite` grades
clustering on freshly generated seeds, not these schedules, so that it stays
an independent check (Akash, #91).

| Bug | Failing schedules | Exact ids | Top suspect(s) | Archetype |
| --- | --- | --- | --- | --- |
| case_01 FIFO wrap (truth `fifo.sv:38`) | 9 | **2** (38 ×5, 40 ×4) | `fifo.sv:38`, `fifo.sv:40` (linked by `related_by_driver`) | counter_or_ptr_wrap |
| case_02 AXI skid (truth `elastic.sv:31`) | 12 | 1 | `elastic.sv:31` | handshake_drop |
| case_03 MAC overflow | 9 | 1 | `mac.sv:23-25` | arithmetic_overflow |
| case_04 ALU X-prop | 11 | 1 | `alu.sv:26` | unknown |

Exact ids hold across failure times from 25 ns to 225 ns. **The FIFO split is
the important finding.** Track B's rank-1 line varies by seed for one bug: 4
of 9 schedules rank the sibling `wptr <= wptr + 1` (line 40) first, and their
top-5 sets share only 4 of 6 lines with the rest (Jaccard 0.67). So the
playbook's top-5 Jaccard rule alone leaves one bug as two clusters. The
same-driver rule (same file, module, driven register and archetype) would
join them, but P1-T1 shows it is unsafe as a default.

## Polish tickets (Opus 5.5, medium; one commit each)

1. **P1-T1 False-merge check for the same-driver rule. DONE (Dec 8).**
   Fixture `tests/fixtures/cluster/two_bug/`: the case_01 FIFO with the
   shipped bug fixed and a **different** bug at line 40 (`wptr + 3'd2`). Real
   Track B reports on all 12 schedules. Grouped together with the shipped
   bug's 9 runs:

   | Suite | exact / Jaccard | same-driver |
   | --- | --- | --- |
   | Bug A only (9 runs) | 2 clusters, ARI 0.000 | 1 cluster, ARI 1.000 |
   | Bugs A + B, line-number identity (before P1-T2) | 3 clusters (A 5 · A 4 + B 8 · B 4 on `rptr:46`), ARI 0.195 | 2 clusters (A 9 + B 8 · B 4), ARI 0.019 |
   | Bugs A + B, text identity (after P1-T2) | 4 pure clusters (A 5 · A 4 · B 8 · B 4), ARI 0.497 | 2 clusters (A 9 + B 8 · B 4), ARI 0.019 |

   After P1-T2, A's misranked runs and B's runs no longer collide *in this
   fixture*, because they come from two versions of the file whose line 40
   texts differ (`+ 3'd1` vs `+ 3'd2`). **With both bugs in one commit's
   file, line 40 has one text, so the first finding below still holds.**

   Findings:
   - **No rank-1 identity can separate two bugs in one file version.** Track
     B ranks line 40 first for 4 of bug A's runs, so they carry the same
     evidence as bug B's runs.
   - The same-driver rule grows that mix from 12 to 17 runs, and the
     representative points at line 40 (bug B) for all 9 of bug A's runs.
   - Bug B also splits across registers (`wptr:40` and `rptr:46`), which no
     driver rule fixes.

   **Decision (Dev 1): the same-driver rule is opt-in (`merge_same_driver=
   False` by default).** Splitting is the safer error: a split shows a bug
   twice, while a merge hides one behind the wrong representative.
   `related_by_driver(clusters)` gives displays a "same register as …" link
   instead. **Consequence for the Phase 3 gate:** "ARI = 1.0, zero false
   merges" on the regression suite cannot be met by grouping alone while
   Track B's rank-1 line varies by seed. The lever is Track B ranking (the
   0.3.0 work, #67/#88), not this module. Dev 3's `expected_clusters.json`
   should record the expected split for case_01 rather than assume one
   cluster per bug.
2. **P1-T2 Line-shift robustness across commits. DONE (Dec 8): adopted in
   #90 (92d7c14) at the user's go-ahead.** A second "commit" of the FIFO
   mutant adds one comment line at line 3, and real `analyze` ran on the same
   9 failing schedules (fixture `tests/fixtures/cluster/line_shift/`).
   - Line-number ids: **0 of 9** stable; every rank-1 moves by one line.
   - Text-anchored ids: **9 of 9** stable (test
     `test_an_unrelated_line_shift_keeps_every_signature`).

   The cone now hashes the suspect statement's normalized text, its
   occurrence index among identical statements earlier in the file, and the
   enclosing conditions' normalized expression texts. Line numbers stay in
   the cone for display only. Predicate texts come from the pyslang condition
   expression's own source range.
   - **Duplicate statement texts:** 332 of 1,057 assignment lines in
     `picorv32.v` share their text. For those, the predicate texts and the
     occurrence index carry the identity, and inserting an identical
     statement above still changes the index.
   - Editing the buggy statement or an enclosing condition changes the id,
     by design.
3. **P1-T3 PicoRV32 / Phase 2 inputs. DONE (Dec 8).** Ran `run.py
   --waveroot` on all three bugs, then `explain --anchor --json` and
   `sign_report` (Verilator 5.054, macOS).
   - **Bugs 1 and 3 got the same signature.** Both reports are truncated
     (`SLICE_NODE_LIMIT`, 5,000 nodes, plus `UNSUPPORTED_SCOPE`/`_DRIVER`
     caveats). Both rank `picorv32.v:1961` (`mem_do_wdata`, the downstream
     store-data path) first, so a root-cause cluster would merge two distinct
     bugs under the wrong line.
   - **Decision (Dev 1):** a truncated `fail` report is `unlocalized` by
     default (bucket `fail:truncated`). Its detail names the caveat codes and
     Track B's rank-1 line, so nothing is hidden. A truncated slice's missing
     nodes are not evidence of irrelevance (spec §12).
     `sign_report(localize_truncated=True)` keeps the old behavior. None of
     the 53 V1 reports is truncated, so their results are unchanged.
   - Bug 2: `explain` refuses both captures (exit 2, the known protocol
     refusal), so Part 2 should record them with
     `sign_without_report(UNLOCALIZED, …)`.
   - Verilator 5.020 naming (`TOP.` wrapper) and 5.054 naming (none) give the
     same signature (test). This is simulated by renaming the 5.054 report;
     a real 5.020 run happens only in CI.
   - pyslang parse of the 3,049-line core: 14 ms first, 0.1 ms cached.
   - Fixtures: `tests/fixtures/cluster/picorv32/` (slimmed: anchor plus
     top-10 suspects). Tests rebuild the patched cores with
     `benchmarks/picorv32/run.py:prepare`, byte-identical (SHA-256 checked).
4. **P1-T4 Archetype coverage. DONE (Dec 8): keep `unknown`.** Measured
   the anchor's `FailureKind` across all 11 failing case_04 schedules: 10 are
   `unknown_value` and 1 is `value_mismatch`. Since the archetype is hashed,
   deriving `x_propagation` from it would split the X bug 10/1. Every other
   bug is `value_mismatch` on every schedule (53 V1 reports plus 2 PicoRV32).
   The rule stays structural; case_04 keeps `unknown`. A structural X test
   ("the suspect reads a register missing from its reset branch") was
   considered and **not** adopted: unreset datapath registers are normal
   (FIFO `mem`, most of PicoRV32), so it would mislabel. A structural
   archetype is fixed for a given suspect statement, so it never splits a
   bug. `unknown` only costs label quality.
5. **P1-T5 Integration test. DONE (Dec 8).**
   `test_live_analyze_runs_cluster_without_mixing_bugs` (integration, about
   50 s) reruns `waveroot analyze --json` through the CLI on 3 schedules per
   case, including FIFO `held_out_01` (rank-1 at line 40). It asserts:
   - every run is localized;
   - no cluster mixes two bugs;
   - cases 2–4 get one cluster each, and the FIFO gets 1 or 2;
   - the opt-in same-driver rule gives one cluster per bug.

   Local result: FIFO 2, others 1. Regenerating the committed fixtures uses
   the same CLI (`waveroot analyze <manifest> --variant mutant --schedule <s>
   --json`, waveform window dropped).
6. **P1-T6 Representative confidence. DEFERRED (depends on Track B).**
   Track B reports carry no localization confidence score, so the
   representative stays "not truncated, then smallest graph, then key". After
   P1-T3, truncated reports never reach a root-cause cluster by default, so
   "not truncated" matters only with `localize_truncated=True`. Revisit if
   Track B's 0.3.0 ranking work adds a score.

## Interfaces for Parts 2 and 3

- **Part 2 (batch):** call `sign_report(report, test_name=…, artifact_path=…,
  report_path=…, anchor_source=…, sources=SourceIndex(analysis_root),
  artifacts_root=…)` per artifact, in the worker. Use `sign_without_report`
  for compile errors and timeouts. Return `SignedArtifact`s (picklable; no
  pyslang objects) to the parent, which calls `group(...)`. Then set
  `drift_status` and `first_seen_commit` with `model_copy`, and assemble
  `ClusterReport` counts from the members.
- **Part 3 (CLI):** `--fuzzy-threshold` maps to `group(fuzzy_threshold=…)`,
  with `None` meaning off. Expose `merge_same_driver` as an opt-in
  `--merge-same-driver`, and show `related_by_driver` links in the table.
