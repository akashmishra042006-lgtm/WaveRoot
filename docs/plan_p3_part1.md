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
  - `signal_stem` strips the testbench/simulator root;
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
   | Bugs A + B (21 runs) | 3 clusters (A 5 · A 4 + B 8 · B 4 on `rptr:46`), ARI 0.195 | 2 clusters (A 9 + B 8 · B 4), ARI 0.019 |

   Findings:
   - **No rank-1 identity can separate these bugs.** Track B ranks line 40
     first for 4 of bug A's runs, so they carry the same evidence as bug B's
     runs and share an exact signature.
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
2. **P1-T2 Line-shift robustness across commits. MEASURED (Dec 8);
   decision pending.** A second "commit" of the FIFO mutant adds one comment
   line at line 3. Real `analyze` ran on the same 9 failing schedules.
   - **Today's line-based ids: 0 of 9 stable.** Every run's rank-1 moves by
     one line (38→39, 40→41), so drift would report the still-present bug as
     `resolved` plus `new`.
   - **Prototype text identity: 9 of 9 stable.** It hashes the file, module,
     driven register, archetype, the suspect statement's normalized text
     (comments and whitespace stripped), the normalized texts of its
     enclosing predicates, and an occurrence index among identical statements
     above it in the file. It keeps `fifo.sv:38` and `:40` distinct.
   - **Duplicate statement texts:** none in the V1 benchmarks except 2 lines
     in `elastic.sv`, but **332 of 1,057** assignment lines in `picorv32.v`
     share their text with another line. For those, the predicate texts and
     the occurrence index carry the identity, and inserting a duplicate above
     still shifts the index.
   - A text identity changes when the buggy line itself is edited (for
     example a partial fix). That reads as `resolved` plus `new`, which is
     arguably right.

   **Recommendation:** adopt the text identity **before** #90 merges, so that
   cluster schema 1 never ships with line-number hashing. No stored history
   exists yet, so no schema bump is needed. It changes `NormalizedCone`
   (statement and predicate texts and an occurrence index replace line
   numbers in the hash; spans stay for display), spec §18.2.3, the pinned-hash
   test and the fixture. **Needs the user's go-ahead** as coordinator,
   because #90 is under review. If declined, Part 2's drift docs must state
   the limitation.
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
