# Phase 4 proposal: localization on real designs, CI integration, first pilot

Proposed by Dev 3 (Track C), December 9, 2026. Revised December 10 after the
reviews on #100 by Dev 2 and Dev 1. **For team review; nothing here is
agreed.** `spec.md` and `src/contracts.py` stay the source of truth; every
contract change below starts as a spec §2 PR.

## Summary

Phase 4 should make WaveRoot useful on a design nobody tuned it for, and put
it where engineers already look: the pull request. In priority order:

1. **Localization on realistic designs (Track B).** On PicoRV32, the Phase 2
   path ranks none of the three injected bugs in its top 3.
2. **A GitHub Action (Track C)** that runs `waveroot cluster` and posts its
   `--markdown` summary on the pull request.
3. **Smaller items:** a Windows hashing CI job and suite seeds carried over
   from #96. The multi-signal assertion contract (spec §17.1) is a spec
   proposal only.
4. **A pilot with one design-partner team** inside the spec §1.1 scope, once 1
   and 2 have results to show.

Phase 4 is not a general rollout: it ends with a go/no-go decision on wider use
(see "Rollout readiness"). It adds no clustering features: clustering gets its
first independent grade at the end of Phase 3, and changes before that grade
would turn the suite into a development set.

## Entry gate

Phase 4 starts when **every Phase 3 gate item in `docs/phase3_gate.md` (#102),
G1-G7 and E1-E4, is met, or waived in writing by Dev 1.** A grade that fails
its criterion does not open the gate by being reported. Pilot partners never
see cluster summaries before the gate is passed.

**Prep that may start now**, because it doesn't use Part 2's output:
- the sealed held-out bugs (#88, item 1);
- choosing the second design and building its testbench (item 1).

The Action's drift handling waits for the drift contract below: built
earlier, it would be designed around a baseline nobody has defined. A skeleton
built against fixtures may start early, since drift stays `unknown` until C-B.

## Critical path

```
Part 2 (#108) -> P3C-07 / #102 gate -> Phase 4 entry
                                        |
   #88 sealed bugs + second design ----+--> item 1: P1-T6, B-06, ranking (B-05 optional)
   (prep, now)                         |     -> held-out grade (once)
                                        |
   contracts C-A, C-B (Dev 1) ---------+--> item 2: Action (needs #105, #109, P2-T5)
                                        |
                                        +--> pilot (one team) -> go/no-go
```

- **The Phase 3 gate includes Part 2's follow-ups.** P2-T1 closes G2b and
  P2-T4 closes G3, so Phase 3 doesn't sign off without them (Dev 1's ruling on
  #108, recorded in `docs/phase3_gate.md` in #102). With the #108 fixes and P2-T8, they
  come before Phase 4 starts and are not Phase 4 work.
- **Dev 2 carries the most** in Phase 4: P1-T6, B-06 and the ranking, with
  P2-T5 before the pilot. B-05 is optional, done only if the ranking work needs
  it. Dev 3 takes the second-design scouting to lighten that load.
- **Dev 1:** the two contract changes (C-A, C-B), the gate, and the pilot's data
  terms.
- **Dev 3:** running the mechanical bug selection (#88), scouting the second
  design and building its testbench and runner, the Action, and the pilot.

## Contract prerequisites (Dev 1, spec §2 PRs)

- **C-A. Analyzer version in history.** B-05, B-06 and ranking changes move top
  suspects, and B-05 also changes `active_predicates`, so they change signature
  ids. History would then show unchanged bugs as resolved plus new. Nothing
  records the analyzer version today: `Provenance` has none, and history rows
  store only the schema version. C-A records it and scopes drift comparisons
  to one analyzer version.
- **C-B. A baseline across branches.** Drift comes from `history.db`, not from
  `.waveroot/clusters/latest-<branch>.json`, which exists for `waveroot serve`
  and holds a machine-local `artifacts_root`. Comparing a pull request with its
  base branch isn't defined: §18.4.3 leaves lookback to Part 2, and history
  rows have no cross-branch rule.

Until C-A and C-B land, the Action reports drift as `unknown`, and the pilot
doesn't rely on drift.

## Why: the evidence

From `benchmarks/picorv32/README.md` and `docs/release-notes.md`. Two eras,
kept apart:

**Phase 2 rerun (top 10 suspects, before #85):**

| Bug | Phase 2 path | Golden path |
| --- | --- | --- |
| `bug_01_branch_bgeu_signed` | Resolved; mutated line not in the top 10 | Not ranked |
| `bug_02_axi_wvalid_held` | Both captures refused: protocol check (spec §17.3) | **Rank 1**, line 2781 |
| `bug_03_alu_slt_unsigned` | Resolved; mutated line not in the top 10 | Not ranked |

- **Phase 2 path:** top-1 0/3, top-3 0/3. **Golden path:** top-1 1/3, top-3 1/3.
- Raising the slice limit from 5,000 to 50,000 nodes did not help: the slice
  stopped at blocking assignments inside clocked processes (B-06, #67) and at
  generate blocks (B-05).

**Since #85 (B-06 step 1, full suspect list):** the slice reaches the mutated
lines. Bug 1's line 1260 ranks 116, and bug 3's line 1262 ranks 153. The ranking
puts the fewest storage boundaries first, so the memory state machine next to
the failing store outranks the ALU, 4 to 5 boundaries away. **Ranking is now
the bottleneck, not reach**: finishing B-06 alone is not expected to fix the
0/3.

**Also:**
- **Truncation:** PicoRV32 slices still stop at `SLICE_NODE_LIMIT`, and Part 1
  signs them as `fail:truncated` fallbacks, never root causes.
- **Phase 1 benchmarks:** 12/12 ranked, top-2 12/12. These designs are small
  and were the development set.
- **Consequence for clustering:** clusters are keyed on top suspects. Where
  localization misses, two different bugs can share one wrong top suspect and
  look like a false merge (#96 item 2). Clustering quality is capped by
  localization quality.

## 1. Localization on realistic designs (Track B, Dev 2)

**Work:**
- **P1-T6: rank-1 stability across seeds.** The FIFO bug splits 5/4 between
  lines 38 and 40 because Track B's top suspect varies by seed, and "zero split
  bugs" (#102 D1) waits on this. After P1-T6, the suite's C4 criterion is
  re-graded once, and that re-grade is reported as found. It is a separate
  record: the Phase 3 result stays as graded, and v1 is not re-run (see 3c).
- **Ranking**, the main gap (see "Why"), tuned only on the development set.
- **Complete slices** on PicoRV32-sized designs, so reports aren't truncated.
- **B-06** (versioned values per statement) and, optionally, **B-05** (generate blocks), as
  far as the ranking work needs them.

**Evaluation, pre-registered before the work starts:**
- **Development set:** the three existing PicoRV32 bugs and the four Phase 1
  cases. The four Phase 1 cases are the regression suite's RTL, so **Track B
  never tunes on suite v1 runs**, only on the cases' own benchmark schedules.
- **Held-out set:** 10 new injected bugs, at least 3 of them on a second
  design.
  - **PicoRV32 half:** the sealed bugs of #88, under #88's rules: hashed
    first, no WaveRoot runs, and Dev 1 not told the lines.
  - **Sites chosen mechanically**, since all three of us have seen the
    PicoRV32 results: a fixed list of mutation operators, sites drawn from a
    seed committed by hash first, and a site kept only if the unchanged
    testbench detects it. Dev 3 runs this without `--waveroot`, as in #88.
  - Content is revealed after grading.
- **Second design:** it must pass spec §1.1 first: one clock, synchronous
  reset, synthesizable RTL, and no input or reset change at a clock edge
  (PicoRV32 hit `RESET_AT_EDGE`). Many open cores are out because they use an
  asynchronous active-low reset. A non-CPU design with a deep datapath (a
  peripheral or DSP block) tests generality better than a second RISC-V core.
  Dev 3 scouts and proposes it after checking reset style, clocking and
  pyslang elaboration, and builds its testbench and runner. Dev 2 reviews the
  choice for what it exercises in Track B.
- **Graded once**, at the end of the work, and reported as found. Adding
  PicoRV32 rows to the suite later does not re-grade Phase 3.

**Target** (pre-registered, for agreement): on the Phase 2 path, the injected
line in the **top 3 for at least 5 of the 10 held-out bugs**, with complete
(untruncated) slices.
- **One denominator: all 10 bugs.** A bug that isn't captured, doesn't
  resolve, is refused, truncates or errors counts as a miss.
- **Reported beside it, never instead of it:**
  - the conditional rate over bugs that were captured, resolved and complete;
  - top-1, because clusters are keyed on the top suspect;
  - capture, resolve, refusal, truncation and run-error counts.
- **Uncertainty:** with 10 bugs, 5/10 has a 95% interval of roughly 24% to 76%
  (Wilson). The result shows whether the ranking reaches real designs at all,
  not a precise rate.
- **Top 3 vs "ranked first":** the target is top 3. "Ranked first" (#96 item
  2) is a different bar, for a bug joining the regression suite as its own
  row, because a bug clusters on its top suspect.

**Dependencies:** the second design, its testbench and runner (Dev 3); the
mechanical bug selection (Dev 3, #88); Dev 2's capacity for the sequence above.

## 2. GitHub Action for `waveroot cluster` (Track C, Dev 3)

**What it does:** after a project's simulation job, it runs `waveroot cluster`
over the run's artifacts and posts or updates one pull-request comment with
the `--markdown` summary (capped at 15,000 bytes, no external URLs). The
cluster report is uploaded as a workflow artifact for the UI. It is
**comment-only by default**: it never fails the project's checks unless the
project opts in.

**Design points:**
- **Drift:** reported as `unknown` until contracts C-A and C-B land. After
  that, the baseline is restored only from runs on pushes to the base branch,
  never from pull-request runs.
- **Two jobs:**
  - The job that reads traces runs with a read-only token and never posts.
  - A separate `workflow_run` job posts the comment. It never checks out or
    runs pull-request code.
- **The posting job treats the uploaded artifact as untrusted data:**
  - it takes the pull-request number from the event, never from the artifact;
  - it re-sanitizes the Markdown: no HTML, no `@` mentions, size cap
    re-checked.
- **Permissions:** least-privilege `permissions:` per job, with
  `pull-requests: write` in the posting job only.
- **Pinning:** the Action is pinned by commit SHA in every example.
- **Exit codes** follow spec §18.5.5.
  - On exit 1 the comment lists the clusters.
  - On exit 2 it posts a short "batch unusable" note.
  - On exit 0 it updates a stale comment instead of leaving old failures
    showing.
- **Resolved entries:** handles `ResolvedSignature.signature` being `None`
  (#93).
- **Same-register splits** are shown as "same register as …" (#105).

**Privacy:**
- Cluster reports and the Markdown carry `statement_text` and predicate texts:
  excerpts of the RTL. They end up in PR comments and in workflow caches,
  which matters for confidential RTL.
- The Action defaults to `--history-without-source`.
- Its documentation says plainly what the comment contains. A comment mode
  without source text is part of this item.

**Success:**
- It runs in WaveRoot's own CI on the regression suite.
- It's documented well enough for the pilot partner to adopt in under an hour.
- A test pull request with a suite mutant gets a comment naming the cause.
  That is a **demo, not evidence**: the suite's bugs are our own.
- A test shows the Action makes no network call other than posting its
  comment to the repository it runs in (the pilot's no-telemetry term, item 4).

**Dependencies:**
- Part 2 (#108), P3C-07, #105, and contracts C-A and C-B (for drift).
- **#109 (Dev 1): private output.** The Action's caches and workflow
  artifacts would hold `history.db` and the cluster reports, which carry RTL
  excerpts. They must be written private and kept out of git first.
- **P2-T4 (Dev 2): log and waveform pairs,** already required by the Phase 3
  gate (G3). A partner running plain Verilator or Icarus produces a log and an
  FST or VCD, which `waveroot cluster` finds nothing in until P2-T4 discovers
  those pairs (clock and reset declared in `.waveroot.yml`). It lands before
  Phase 4, so it is listed here only as a reminder.
- **P2-T5 (Dev 2): cocotb `results.xml`.** Captures exist only for failures,
  so until P2-T5 reads the passing tests, drift can never report `resolved` or
  `flaky`.

P2-T4 and P2-T5 are in `docs/plan_p3_part2.md` (#108). Only P2-T5 is Phase 4 work.

## 3. Smaller items

**a. Multi-signal assertion contract (Dev 1, spec §17.1): a spec proposal
only.** Monitor evidence today covers one predicate: one HDL vector against an
expected value. Partial or byte-masked writes, address-only errors, extra or
missing transactions and protocol-history checks (bug 2's duplicate W beat)
are excluded, so bug 2's captures are refused. Phase 4 writes the proposal;
fixtures and engine work wait for Phase 5, so it doesn't compete with Dev 2's
time. Bug 2's refusal is honest today, and item 1's target counts it as a miss.

**b. Windows hashing CI job (Track C, shared CI config).** #96 item 3(b): a
`windows-latest` job that runs only the cluster contract and signature tests,
with no simulators. Native Windows simulation stays unsupported (WSL2 ruling);
this job only proves the same failure gets the same `signature_id`. #106 is
the kind of difference it catches.

**c. Suite seeds (Track C).** #96 item 1 is settled before the Phase 3
end-to-end run. If the seed count changes after that run, the new schedules
are a new namespace (`v2`) with their own single grade, never a re-run of v1.

## 4. Pilot with one design-partner team (owner: Dev 3)

**Owner:** Dev 3 handles partner contact and support. Dev 1 approved the data
terms below on #100, with the four additions marked "(Dev 1)". Before the first
install, the partner's lead accepts these terms by email. Their employer's or
university's rules decide whether they may take part. (Dev 1)

**Scope:** one team whose designs fit spec §1.1, using Verilator or Icarus
with VCD or FST traces. Their designs must have:
- one clock domain and a synchronous reset;
- synthesizable RTL;
- no input or reset change at a clock edge.

Protocol-history checks are out (spec §17.3). Everything runs on their
machines or their CI runners.

**Starts when:**
- the entry gate is passed;
- the Action works in our own CI;
- item 1 has its held-out result **and meets its target**, or Dev 1 waives the
  target in writing.

Partners are told that result as it is, including the misses.

**What may leave the partner's environment:**
- yes/no answers ("did the top cause point at the line you fixed?");
- counts;
- the names of unsupported features they hit (simulator, trace format,
  design construct).

Nothing else.
- **No telemetry** (Dev 1): WaveRoot sends no telemetry. The CLI makes no
  network calls, and the Action's only call is posting its comment to the
  partner's own repository through GitHub's API. (Checked for the CLI: nothing
  in `src/` makes an outbound call; the UI talks only to the local `serve` on
  loopback.) The Action must have a test that it makes no other calls (item 2).
- **Reduced cases:** only with the partner's written consent for that case.
  They're stored in a private repository readable only by Dev 1, Dev 2 and
  Dev 3, named to the partner before consent, and never committed to WaveRoot
  or used as a CI fixture. (Dev 1) They're deleted at the partner's request or
  at the end of Phase 4, whichever comes first. When a case is deleted, Dev 3
  confirms it to the partner in writing, local copies included. (Dev 1)
- **Never:** their full RTL, traces, or Action comments copied out of their
  repository.
  - If a partner sends us such content by any route (an issue, a PR, Slack,
    email or a screenshot), we delete it wherever it landed, tell the partner
    what it was, and ask for feature names only. Support runs in one named
    private channel, never a public WaveRoot issue. (Dev 1)

**We measure (pre-registered):**
- Top cause correct: at least 2 of 3 of the failures they review, with **at
  least 6 reviewed failures** before the result counts. Reported as raw k/n:
  at this size it supports a go/no-go call, not an accuracy claim.
- Clusters they would split or merge by hand.
- Setup problems: configuration they had to declare, scope errors, refusals.
- Unsupported simulators, trace formats and design features. This decides
  Phase 5.

**Stop and roll back** (the partner removes the workflow; nothing else to
undo, since the Action is comment-only) if any of these happens:
- a false merge the partner can't explain;
- any request or need to move RTL out of their environment;
- the Action fails or blocks their CI;
- the partner asks to stop.

## Rollout readiness

Phase 4 is **not** a general rollout. It ends with a go/no-go decision on
widening use, made on the evidence it produces.

**Why not yet:**
- Localization has not worked on a realistic design: 0/3 in the top 3 on
  PicoRV32's Phase 2 path. Clusters keyed on wrong suspects aren't trustworthy.
- Most industrial verification uses VCS, Xcelium or Questa, often with FSDB
  traces, on designs with several clock domains and asynchronous resets. All
  are outside spec §1.1 and outside Phase 4.
- No team outside this one has used WaveRoot, so how often the top cause is
  right, and how much setup a project needs, are unknown.
- Install and upgrade, compatibility promises for the report format, support,
  and a security review for teams with confidential RTL are not planned yet.

**Go/no-go at the end of Phase 4.** Widen to more teams only if all of these
hold:
1. The held-out localization target (item 1) is met, as graded once.
2. The pilot meets its pre-registered measure: the top cause is right on at
   least 2 of 3 reviewed failures, over at least 6. No false merge goes
   unexplained.
3. The pilot partner set up the Action without our help.

If these hold, the first wider audience is teams already inside spec §1.1:
open-source cores, startups and university groups. Commercial-simulator teams
wait for Phase 5 support chosen by the pilot. If they don't hold, Phase 5 is
more localization work, and the pilot stays at one team.

## Owned paths and milestones

| Item | Owner | Paths |
| --- | --- | --- |
| Contracts C-A, C-B; §17.1 proposal | Dev 1 | `spec.md`, `src/cluster/contracts.py`, `src/contracts.py` |
| Contract C-A in the drift store | Dev 1, shared with Dev 2 | `src/cluster/store.py` |
| Item 1: P1-T6, ranking, B-06, B-05 (optional) | Dev 2 | `src/causal/`, `tests/test_causal.py` |
| P2-T5 | Dev 2 | `src/cluster/discovery.py`, `src/cluster/batch.py` |
| Held-out bugs (#88), second design (scouting, harness) | Dev 3 | `benchmarks/` |
| Action, Windows CI job, suite seeds | Dev 3 | `.github/` (each change in its own focused PR), `benchmarks/regression_suite/`, `src/app/cluster_cli.py` |
| Pilot | Dev 3 (data terms approved by Dev 1) | `docs/` |

Grouping (`src/cluster/grouper.py`) is Part 1, owned by Dev 1, and frozen until
the Phase 3 grade; no Phase 4 item changes it before then.

**Milestones, in order** (dates set once Part 2 merges, when Dev 2's capacity
is known):
1. Phase 3 gate passed, including P2-T1 and P2-T4; prep done (sealed bugs,
   second design and testbench).
2. C-A and C-B merged; P1-T6 merged and C4 re-graded.
3. Ranking and slice work done; held-out grade, once.
4. Action in our own CI; pilot starts.
5. Pilot measured; go/no-go.

## Not in Phase 4

- **Multi-signal assertion engines** (spec §17.1): only the spec proposal is in
  Phase 4.
- **New clustering features** (signature or merge-rule changes) before the
  Phase 3 grade. After the grade, changes need a new held-out suite.
- **Ranking tuning on the three existing PicoRV32 bugs as evidence.** They are
  the development set; only the held-out bugs count.
- **Commercial simulators** (VCS, Xcelium, Questa): their log formats and FSDB
  traces. Candidates for Phase 5, picked by what pilot partners run. FST is
  read through `fst2vcd` today, although spec §1.2 still lists it as excluded
  (a spec follow-up for Dev 1).
- **Spec §1.2 exclusions** (multiple clock domains, asynchronous reset,
  latches, gate level, escaped identifiers), unless the pilot shows one blocks
  most real use. Each would need its own contract work.

## Decisions

Answers from Dev 3 (Track C) to Dev 1's questions on #100:

1. **Entry gate:** accepted: every #102 item met or waived by Dev 1. Prep that
   starts now: the sealed bugs (#88), scouting the second design and building
   its testbench, and an Action skeleton against fixtures. The Action's drift
   handling waits for C-A and C-B.
2. **Held-out bug authors:** sites are chosen mechanically (Dev 2's method)
   and Dev 3 runs the selection without `--waveroot`, under #88's rules.
   Part 2's follow-ups (the #108 fixes, P2-T1, P2-T4, P2-T8) belong to the
   Phase 3 gate. In Phase 4, Dev 2 has P1-T6, B-06 and the ranking, with
   B-05 optional; Dev 3 takes the second-design scouting (Dev 1's suggestion
   on #100, accepted).
3. **Pilot:** Dev 3 owns contact and support. Only yes/no answers, counts and
   unsupported-feature names leave a partner. Stop rules as above. Dev 1
   approved the data terms on #100 with four additions, now in item 4:
   inbound data, the reduced-case repository, email acceptance, and no
   telemetry.

Still open:
- The second design (Dev 3 proposes it after checking it against §1.1; Dev 2
  reviews).
- Agreement on item 1's pre-registered target and on the pilot measure
  (Dev 1, Dev 2).
- Contracts C-A and C-B (Dev 1).
