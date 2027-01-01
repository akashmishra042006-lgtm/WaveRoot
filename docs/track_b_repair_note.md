# Track B ranking: use the whole golden run (#125, follow-up to #132)

Neil (Dev 2), December 26, 2026. Experiment and proposal only: `src/` and
`spec.md` are unchanged. `regression_suite/v1` was not generated, run or graded.

> **Correction, December 27.** The results table below was labelled "fresh", and it
> wasn't. The schedule generator ignored its namespace (#139), so those schedules
> were largely the development ones, and the same ones as `regression_suite/v1`.
> The results that count are in "Second rule" below, on schedules checked to share
> nothing with any earlier set.

## Why today's ranking fails

1. **It sees one wrong value.** From one failing output, "`wptr` missed a toggle"
   and "`rptr` made an extra one" look the same. #132 showed that reordering
   suspects cannot fix this. But `waveroot analyze` already has every expected
   output of the run, and drops all but the first mismatch before ranking.
2. **It can't name a condition.** Suspects are statements that ran, so a wrong
   `if (...)` is not in the list at all.

## The rule

1. Replay the design in Track B's own evaluator, from the trace's inputs.
2. For each statement and condition, change it the same way every time it runs:
   invert one bit of the value written, or negate the condition.
3. Keep the change if every expected output of the run then matches.
4. In a batch, use a line only if **one same change explains every failing run of
   that RTL**, and there are at least two. Those lines go first, added to the
   suspects if missing. Otherwise today's order stands.

If the unchanged replay does not reproduce the trace exactly, nothing is claimed.

## Results

The rule was committed (`79956d0`) before this set was generated. See the correction above.

| First set, **not fresh** (`track_b_ranking/confirm1`) | Bugs | C4 today | C4 new | True line first, today | New |
| --- | --- | --- | --- | --- | --- |
| Shipped FIFO bug | 1 | 0 | 1 | 4/26 | 26/26 |
| Same bug, restyled | 1 | 0 | 1 | 4/26 | 26/26 |
| Opposite FIFO bug | 1 | 0 | 0 | 20/28 | 20/28 |
| Two-bug fixture's bug B | 1 | 0 | 0 | 7/30 | 7/30 |
| AXI skid | 1 | 1 | 1 | 26/26 | 26/26 |
| MAC overflow | 1 | 1 | 1 | 0/14 | 0/14 |
| ALU X-propagation | 1 | 1 | 1 | 0/25 | 0/25 |
| Mechanical mutants the rule can undo | 36 | 23 | 32 | 36/278 | 204/278 |
| Mechanical mutants it cannot undo | 46 | 34 | 34 | 87/340 | 95/340 |
| Two bugs in one design | 29 | 19 | 20 | 54/230 | 43/230 |
| **All** | **118** | **79** | **91** | | |

Mutants are applied mechanically to the four Phase 1 designs. PicoRV32 and
`fpu_adder` were not used, because of the sealed bugs (#88).

## What it doesn't do

- **It only fixes bugs that one inverted bit or condition can undo.** "Can undo"
  mutants are favourable by construction. For `+ 2` instead of `+ 1` (bug B), the
  MAC and the ALU it stays silent and today's order is kept.
- **Ties are real.** Three designs rank the true line first less often. One is a
  negated `if (s_ready)`, equally well fixed where `s_ready` is assigned; it
  appears again in one two-bug design. In the third, one other change repairs
  both bugs. Outputs alone cannot separate these.
- **It needs a golden run and an open-loop testbench.** A testbench that reacts to
  outputs would have driven other inputs after the failure. cocotb captures and
  simulator logs have no golden, so they keep today's order.
- **Golden values only up to the failure are not enough:** on the first mutant set
  that version made 12 runs worse, so it was dropped.
- **Not measured on a large design.** Extra time is a median of 10 to 76 ms per
  run here, and grows with statements times cycles. It needs a budget before
  PicoRV32.
- Passing runs of the same RTL are not used yet; they could only rule lines out.

## Second rule: change the line for one execution

The first rule can't help when a line is usually right and only sometimes wrong,
which is the case for PicoRV32 bugs 1 and 3, the MAC, and most real bugs. So:

1. Change a statement (one result bit) or condition for **one execution**: one clock
   cycle, or one unbroken run of up to 40 cycles in which it is active.
2. It is a candidate if every expected output is then right up to and including the
   first failure. That needs no open-loop testbench.
3. Rank candidates by how few cycles they were active in, fewest first.
4. In a batch, use only candidates that work in **every** failing run of that RTL.

The first rule still goes first when it applies; otherwise today's order stands.

**New schedules, run once after freezing the code** (`one_execution/frozen.sha`; no
schedule shared with any earlier set; 54 of the 117 bugs were also new):

| | Today | First rule | Both rules |
| --- | --- | --- | --- |
| Bugs passing C4 | 86 of 117 | 97 | **108**, none lost |
| True line first | 172 of 746 runs | 353 | **437** |
| Shipped FIFO bug, true line first | 2 of 17 | 17 | **17** |
| MAC overflow | 0 of 10 | 0 | **10** |
| Opposite FIFO bug | 13 of 17 | 13 | **17** |
| Bug B | 7 of 20, fails C4 | same | same |
| ALU X-propagation | 0 of 17 | 0 | 0 |
| Only the 54 new bugs: C4 | 39 | 44 | **47** |

**PicoRV32's three public bugs** (golden path, single run). These are development
bugs: the rule was adjusted while looking at them, so they prove nothing yet.

| Bug | Today | New |
| --- | --- | --- |
| 1, line 1260 | 34 | **1** |
| 2, line 2781 | 1 | 1 |
| 3, line 1262 | 153 | **2** |

It took 2.5 to 4 minutes per bug on 5 to 10 processes, so the product needs a time
limit. Bug 1 also needed values assigned with `=` and read later in the same clocked
process (B-06, #67), evaluated as of the line that reads them. That model
reproduced the trace on every cycle checked.

## The #125 fallback (C4-B), measured on the first set

C4-B allows two rank-1 registers per bug if the second feeds the failed check.

- With today's ranking it passes 105 of 118 bugs, against 79 for C4. In 71 of
  those 105, no run ranks the true line first (57 of 79 for C4).
- It passes the shipped FIFO bug with the true line first in 4 of 26 runs.

So it would turn the gate green without fixing anything. **I recommend not
adopting it.** C4 also passes bugs that are consistently ranked wrong, which is
why the true-line share agreed on #125 should be recorded beside it.

## Decisions needed (all three tracks)

1. **Pursue this instead of the C4-B fallback?** C1-C5 and v1 stay as they are.
2. **Contract:** a cluster batch can only apply step 4 if each report carries the
   changes that explain it. That is a new optional report field (line, end line,
   signal, change), so it should ship in C-A's version-2 reports (#121). It also
   changes signature ids, which C-A's analyzer version already covers.
3. **Open-loop declaration:** the manifest has to say so; it must not be guessed.
4. **Order:** agree here, spec change, implementation with tests, freeze, then
   Track C generates `v2` and grades it once.

Reproduce it with the steps in [`track_b_ranking/README.md`](track_b_ranking/README.md).
