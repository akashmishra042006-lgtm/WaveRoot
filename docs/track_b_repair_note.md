# Track B ranking: use the whole golden run (#125, follow-up to #132)

Neil (Dev 2), December 26, 2026. Experiment and proposal only: `src/` and
`spec.md` are unchanged. `regression_suite/v1` was not generated, run or graded.

**Result: on fresh schedules the shipped FIFO bug goes from 4 of 26 runs with the
true line first to 26 of 26, and passes C4.** The same bug in the other coding
style, where the #132 approach stayed at 2 of 10, also goes from 4 to 26 of 26.
No bug that passes C4 today stops passing.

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

The rule was committed (`79956d0`) before the fresh data was generated, and the
fresh set was run once.

| Fresh set (`track_b_ranking/confirm1`) | Bugs | C4 today | C4 new | True line first, today | New |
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
- The replay ignores one-off edges the evaluator can't model by staying silent.
  Passing runs of the same RTL are not used yet; they could only rule lines out.

## The #125 fallback (C4-B), measured on the same fresh runs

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
