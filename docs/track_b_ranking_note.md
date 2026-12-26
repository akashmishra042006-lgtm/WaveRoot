# Track B ranking for the FIFO split: design note (#125)

Neil (Dev 2), December 24, 2026. This was due December 18.

**Result: the approach proposed on #125 does not hold up, so I don't recommend
shipping it.** Its last step, the tie-break, depends on how the RTL is written.
On the shipped FIFO it looks like a fix. On the same bug in another coding
style it does no better than today. A decision on the fallback is needed
before `v2` is generated (see "Decision needed").

## What was tested

A prototype that replaces only the ranking step. It starts from the failing
output and its expected value:

1. **Flip.** Find each single bit whose flip would have given the expected
   value, and follow it back through logic and registers.
2. **Skip copies.** A register write that passes the followed bit through
   unchanged is not where the value was set. A write that computes it is.
3. **Tie-break.** If no write computed the bit, prefer an executed write that
   states it by position (`{wptr[2], 2'b00}`) over arithmetic (`wptr + 3'd1`).

Variants of how steps 2 and 3 combine:

- **A:** computing writes first; the tie-break applies only if there are none.
  This is the #125 proposal.
- **C:** writes that state the bit first, then computing writes.
- **D:** steps 1 and 2 only.

(B, computing writes and then stated ones, gave the same first-place counts as
A on every set.)

## Data

Each schedule was simulated once and every variant ranked the same saved
trace. v1 was not generated, run or graded.

- **Development:** the committed schedules of the four cases, and the P1-T1
  two-bug fixture (`wptr + 3'd2` at line 40).
- **New schedules:** drawn as the regression suite draws them, in a separate
  namespace, `track_b_ranking/dev1`.
- **Two new FIFO mutants**, written to test step 3. Both use concatenation for
  the ordinary increment (`wptr <= {wptr[2], winc}`):
  - *restyled*: the shipped bug, unchanged (line 38 doesn't toggle the wrap
    bit);
  - *opposite*: line 38 is correct, and line 46 toggles `rptr[2]` when it
    should not.

These are all development data now, including the new schedules.

The prototype and the steps to reproduce the table are in
[`track_b_ranking/`](track_b_ranking/README.md).

## Results

Failing runs whose first suspect is the mutated line:

| Set | Runs | Today | A | C | D |
| --- | --- | --- | --- | --- | --- |
| FIFO, committed schedules | 9 | 5 | 9 | 9 | 5 |
| FIFO, new schedules | 16 | 3 | 9 | 13 | 3 |
| FIFO restyled, same bug | 10 | 2 | **2** | 4 | 2 |
| FIFO opposite bug | 10 | 7 | 10 | **2** | 10 |
| Two-bug fixture (bug B), committed | 12 | 8 | 8 | 8 | 8 |
| Two-bug fixture (bug B), new | 12 | 2 | 2 | 2 | 2 |
| AXI skid, all | 17 | 17 | 17 | 17 | 17 |
| MAC overflow, all | 12 | 0 | 0 | 0 | 0 |
| ALU X-propagation, all | 17 | 0 | 0 | 0 | 0 |

For MAC and ALU the mutated line is second in every run, before and after.

Three findings:

- **Today's ranking is weaker than the committed schedules suggest:** 3 of 16
  on new FIFO schedules, against 5 of 9.
- **A would probably still fail C4.** On the new schedules its first suspects
  are lines 38 (9 runs), 46 (4) and 44 (3): three lines, where C4 allows two
  clusters. It also moves the mutated line lower than today in 4 of the 16
  runs, and in 2 of 10 on the restyled FIFO. #125 called a regression a
  blocker.
- **C fits this one bug.** It drops the opposite bug from 7 of 10 to 2 of 10.

## Why ranking one run can't settle it

The shipped bug is an omission: `wptr[2]` should toggle and doesn't. When the
failure is a false `full`, the trace shows the two wrap bits differing when
they should match. A missing toggle of `wptr[2]` and an extra toggle of
`rptr[2]` both explain that. The trace and the RTL alone don't say which one
was intended, and there is no golden value for either pointer.

## What does hold: evidence across runs

Take every register write on a run's trails, copies included. For the shipped
bug, **lines 38 and 40 are on the trails of all 35 failing runs** (25 original,
10 restyled), and no other line is on all of them. The first suspect moves
between four lines, but this pair doesn't.

Limits:

- It narrows the bug to two lines, not one.
- It can't separate two bugs in one register. Bug B's trails contain line 40
  too, so merging on overlap would repeat the false merge P1-T1 found.
- There is no trail in 14 of the 24 bug B runs or in 16 of the 17 ALU runs. It
  has to be optional evidence, not a requirement.
- Trails list register writes only. In the MAC case they contain line 38, not
  the mutated line 22.

## Decision needed

1. **Report it, don't rank by it (recommended).** Keep today's order. Record
   the trail lines in Track B's report, and let clusters show "these clusters
   share candidate writes 38 and 40" beside the same-register link (§18.3.6).
   Nothing is merged. **C4 would stay red**, because the split remains.
2. **Ship A anyway.** The FIFO score improves, but the gain comes from that
   file's coding style, and C4 probably still fails.
3. **Change C4.** Under D2 this needs Dev 2's and Dev 3's approval. I don't
   propose it here.

Option 1 changes the report contract, so it needs a spec proposal first. If it
is agreed, that proposal replaces the ranking fix PR due January 8.

The draft of that proposal is [`contract_shared_trail_writes.md`](contract_shared_trail_writes.md).
