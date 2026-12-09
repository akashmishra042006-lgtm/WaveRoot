# Phase 4 proposal: localization on real designs, CI integration, first pilot

Proposed by Dev 3 (Track C), December 9, 2026. **For team review; nothing here
is agreed.** `spec.md` and `src/contracts.py` stay the source of truth; any
contract change below starts as a spec proposal.

## Summary

Phase 4 should make WaveRoot useful on a design nobody tuned it for, and put
it where engineers already look: the pull request. In priority order:

1. **Localization on realistic designs (Track B).** On PicoRV32, the Phase 2
   path ranks none of the three injected bugs in its top 3.
2. **A GitHub Action (Track C)** that runs `waveroot cluster` and posts its
   `--markdown` summary on the pull request.
3. **Smaller items:** the multi-signal assertion contract (spec §17.1), a
   Windows hashing CI job, and suite seeds carried over from #96.
4. **A design-partner pilot** inside the spec §1.1 scope, once 1 and 2 have
   results to show.

Phase 4 is not a general rollout; it ends with a go/no-go decision on wider
use (see "Rollout readiness").

Phase 4 does **not** add clustering features. Clustering gets its first
independent grade at the end of Phase 3, and changes before that grade would
turn the suite into a development set.

## Entry gate

Phase 4 starts when Phase 3 exits:

- Part 1 (#91) and Part 2 (Dev 2) are merged.
- P3C-07 (end to end) passes on `main`.
- The regression suite has been graded once, with the result reported as
  found (ARI, false merges, split bugs), whether or not it meets the target.
- The #96 decisions are made or explicitly deferred to Phase 4 (item 3c).

## Why: the evidence

From `benchmarks/picorv32/README.md` and `docs/release-notes.md`:

| Bug | Phase 2 path | Golden path | Full-list rank (with #85) |
| --- | --- | --- | ---: |
| `bug_01_branch_bgeu_signed` | Resolved; mutated line not in the top 10 | Not ranked | 116 (line 1260) |
| `bug_02_axi_wvalid_held` | Both captures refused: protocol check (spec §17.3) | **Rank 1**, line 2781 | — |
| `bug_03_alu_slt_unsigned` | Resolved; mutated line not in the top 10 | Not ranked | 153 (line 1262) |

- **Phase 2 path:** top-1 0/3, top-3 0/3. **Golden path:** top-1 1/3, top-3 1/3.
- **Phase 1 benchmarks:** 12/12 ranked, top-2 12/12. These designs are small
  and were the development set.
- **Cause:** raising the slice limit from 5,000 to 50,000 nodes does not help.
  The slice stops at blocking assignments inside clocked processes (B-06, #67)
  and at generate blocks (B-05). The ranking puts the fewest storage
  boundaries first, so the memory state machine next to the failing store
  outranks the ALU, which is 4 to 5 boundaries away.
- **Consequence for clustering:** clusters are keyed on top suspects. On a
  design where localization misses, two different bugs can share one wrong top
  suspect and look like a false merge (#96 item 2). Clustering quality is
  capped by localization quality.

## 1. Localization on realistic designs (Track B, Dev 2)

**Work:**
- Finish B-06: versioned values per statement, so reads of a blocking-written
  value inside a clocked process are no longer left unknown.
- B-05: traverse generate blocks.
- Revisit the ranking only after the slice reaches the bug, and only against
  the development set below.

**Evaluation, set up before the work starts:**
- **Development set:** the three existing PicoRV32 bugs and the four Phase 1
  cases. Track B may tune on these freely.
- **Held-out set:** new injected bugs, written by someone who hasn't seen the
  ranking code or its results (as planned in the 0.2.0 release notes), on
  PicoRV32 and on at least one more open-source design inside spec §1.1 (one
  clock, synchronous reset, synthesizable RTL). Proposed: 10 bugs, at least 3
  on the second design. Bug authors commit them sealed (hash first, content
  after grading) so nobody can tune on them.
- **Graded once**, at the end of the work, and reported as found.

**Proposed target** (for discussion): on the Phase 2 path, the injected line
in the top 3 for at least half of the held-out bugs that capture and resolve,
with run errors and refusals reported separately, never dropped from the
denominator.

**Dependencies:** none outside Track B. The second design needs a testbench and
runner (Track C can do this, as for PicoRV32).

**Effect on the suite:** a PicoRV32 bug joins the regression suite once it
meets the bar agreed in #96 item 2, as its own row.

## 2. GitHub Action for `waveroot cluster` (Track C, Dev 3)

**What it does:** after a project's simulation job, it runs `waveroot cluster`
over the run's artifacts and posts or updates one pull-request comment with
the `--markdown` summary (already capped at 15,000 bytes, with no external
URLs). The cluster report is uploaded as a workflow artifact for the UI.

**Design points:**
- **Drift baseline:** compare against the base branch's latest report from the
  cluster store (`.waveroot/clusters/latest-<branch>.json`), restored from a
  workflow artifact or cache. No server.
- **Fork pull requests:** the job that reads untrusted traces has a read-only
  token. A separate `workflow_run` job posts the comment and never checks out
  or runs pull-request code.
- **Exit codes** follow spec §18.5.5. The comment is posted on exit 1 (failures
  found), and a short "batch unusable" note on exit 2. Whether exit 1 fails
  the check is the project's choice.
- **No trace data leaves the runner** except through the project's own
  workflow artifacts.

**Success:** runs in WaveRoot's own CI on the regression suite. A test pull
request with a known mutant gets a comment naming the right cause. Documented
well enough for a pilot partner to adopt in under an hour.

**Dependencies:** Part 2 merged (batch runner and history), P3C-07.

## 3. Smaller items

**a. Multi-signal assertion contract (Dev 1, spec §17.1).** Monitor evidence
today covers one predicate: one HDL vector against an expected value. Partial
or byte-masked writes, address-only errors, extra or missing transactions and
protocol-history checks (bug 2's duplicate W beat) are excluded, so bug 2's
captures are refused. Start with a spec proposal, then the fixture, then
engines. This is the largest of the small items and may move to Phase 5 if the
proposal grows.

**b. Windows hashing CI job (Track C, shared CI config).** #96 item 3(b): a
`windows-latest` job that runs only the cluster contract and signature tests,
with no simulators. Native Windows simulation stays unsupported (WSL2 ruling);
this job only proves the same failure gets the same `signature_id`.

**c. Suite seeds (Track C).** #96 item 1 (at least 24 failing runs, at least 5
per bug, starting at 10 seeds per case), if it isn't settled in Phase 3.

## 4. Design-partner pilot (all tracks; Dev 1 coordinates)

**Scope:** one or two teams whose designs fit spec §1.1: Verilator or Icarus,
one clock domain, synchronous reset, synthesizable RTL, VCD or FST traces.
Everything runs on their machines or their CI runners.

**Starts when:** item 2 works in our own CI and item 1 has its held-out result.
Partners are told that result as it is, including the misses.

**We measure:**
- Did the top cause point at the line they fixed? (They confirm; we don't
  infer it.)
- Clusters they would split or merge by hand.
- Setup problems: configuration they had to declare, scope errors, refusals.
- Which simulators, trace formats and design features they hit that we don't
  support. This decides Phase 5.

**We don't collect:** their RTL or traces, unless a partner chooses to share a
reduced case.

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

**Go/no-go at the end of Phase 4.** Widen to more teams only if:
1. The held-out localization target (item 1) is met, as graded once.
2. Pilot partners confirm the top cause matched their fix on most failures
   they reviewed, and report no false merge they couldn't explain.
3. A pilot partner set up the Action without our help.

If these hold, the first wider audience is teams already inside spec §1.1
(Verilator or Icarus, single clock, synchronous reset): open-source cores,
startups and university groups. Commercial-simulator teams wait for Phase 5
support chosen by the pilot. If they don't hold, Phase 5 is more localization
work, and the pilot stays small.

## Not in Phase 4

- **New clustering features** (signature or merge-rule changes) before the
  Phase 3 grade. After the grade, changes need a new held-out suite.
- **Ranking tuning on the three existing PicoRV32 bugs as evidence.** They are
  the development set now; only the held-out bugs count.
- **Commercial simulators** (VCS, Xcelium, Questa): their log formats and FSDB
  traces. FST is already read through `fst2vcd`. Candidates for Phase 5, picked
  by what pilot partners run.
- **Spec §1.2 exclusions** (multiple clock domains, asynchronous reset,
  latches, gate level, escaped identifiers), unless the pilot shows one blocks
  most real use. Each would need its own contract work.

## Decisions needed

1. Whether Phase 4 is gated on the Phase 3 exit as described.
2. Item 1's target (top 3 on at least half of the held-out bugs), the held-out
   set size (10 bugs, at least 3 on a second design), and who writes the bugs.
3. Which second open-source design to use.
4. Whether item 3a is in Phase 4 or deferred.
5. Whether a pilot is in scope at all for this phase, and who contacts
   partners.
6. The go/no-go criteria under "Rollout readiness", and what "most failures"
   means in number.
