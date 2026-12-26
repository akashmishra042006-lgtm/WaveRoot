# Proposal: show the register writes that failing runs share

Status: **draft** by Dev 2, December 25, 2026, for the January 8 slot of the
ranking fix (#125, #132); revised December 26 with Dev 1's review
([#137](https://github.com/akashmishra042006-lgtm/WaveRoot/pull/137)). Not an amendment to `spec.md` and not approval to
implement. All three tracks must agree under spec §2 first.

| Track | Position on option 1 of the [ranking note](track_b_ranking_note.md) |
| --- | --- |
| Dev 1 (Hasan) | Supports it as optional display context in C-A's version-2 reports, with conditions (#132, December 24; #137, December 26). The conditions are written in below. |
| Dev 2 (Neil) | Author. |
| Dev 3 (Akash) | **Not confirmed by Akash directly.** Agreement was posted through Neil's account only (#132, December 24). Drafting went ahead without waiting; `spec.md` must not change until Akash confirms from their own account. |

## Problem and recommendation

One bug can become several clusters, because Track B's first suspect moves from
run to run. On the shipped FIFO bug, 25 failing runs form four clusters, and
the same-register link (§18.3.6) joins only two of the six pairs.

Record which register writes each run's failure was traced through, and show
the writes that several clusters have in common. This is context for a person
reading the report. Ranking, signatures, cluster membership, merging and drift
do not change.

**This does not fix C4.** The clusters stay split, so the Phase 3 gate stays
red. C1-C5, the v1 result and the hold on v2 are unchanged.

## What the evidence supports

A run's *trail* is found as in steps 1 and 2 of the note: find single bits
whose flip would have given the expected value, and follow them back through
logic and registers. Every register write passed on the way is on the trail,
except writes during reset.

Measured on 115 failing development runs with the product's own signing and
grouping. "Linked" means the clusters have at least one write that is on every
trail of both.

| Batch | Cluster pairs | Linked by register today | Linked by shared writes |
| --- | --- | --- | --- |
| Shipped FIFO bug, 25 runs | 6, one bug | 2 | 6 |
| Same bug, RTL restyled, 10 runs | 6, one bug | 2 | 6 |
| Opposite FIFO bug, 10 runs | 1, one bug | 0 | 1 |
| Bug B alone, 24 runs | 1, one bug | 0 | **0** (no trails in one cluster) |
| Shipped bug and bug B, 49 runs | 3, one bug | 1 | 3 |
| | 3, **different bugs** | 2 | **3** |
| | 4, involving a cluster that already mixes both | 1 | 4 |
| Restyled and opposite bugs, 20 runs | 3, one bug | 1 | 3 |
| | 3, **different bugs** | 2 | **3** |
| | 4, involving a cluster that already mixes both | 1 | 4 |
| The four benchmark cases, 71 runs | 6, one bug | 2 | 6 |
| | 15, different designs | 0 | 0 |

What this means for the design:

- **It finds more of one bug's split than the register link.** On the shipped
  bug, `wptr` lines 38 and 40 are on all 25 trails.
- **It does not tell two bugs in one block apart.** Every pair of different FIFO
  bugs is linked too. A link must never be read as "same bug", and must never
  drive a merge.
- **A shared write need not be the bug.** All MAC overflow trails share line
  38, the output register. The bug is at line 22. A write that every failure
  must pass through is shared whatever the cause.
- **Trails are often missing.**

| Set | Runs with a trail | Why the others have none |
| --- | --- | --- |
| FIFO: shipped, restyled and opposite bugs | 45 of 45 | |
| AXI skid | 17 of 17 | |
| MAC overflow | 12 of 12 | |
| Bug B | 10 of 24 | No single bit flip gives the expected value (14) |
| ALU X-propagation | 1 of 17 | X/Z or no expected value at the failure (16) |

- **Low coverage can mislead.** With the shipped bug and bug B together, one
  cluster has 18 runs and 4 trails. All 4 are the shipped bug's; the other 14
  runs are bug B's. The count must be shown wherever the writes are.

Limits of the evidence: these are four small designs, and all of it is
development data. The two-bug batches combine runs from two versions of the
FIFO and match writes by line number, which stands in for both bugs being in one
version. No trail here was cut short by a limit, so the `partial` status below
has not been seen on real data. Nothing was measured on PicoRV32. v1 was not
generated or run.

## Naming

The discussion on #132 calls these "candidate writes". This proposal uses **trail
writes** instead. "Candidate" already means an unvalidated assertion (§12) and a
ranked suspect, and the MAC case shows a shared write may be nowhere near the
bug. *(Dev 1 agreed on #137. Dev 3's agreement was posted through Neil's
account, so it is pending like the rest.)*

## Causal report (Track B)

Schema-1 readers reject unknown fields, so this goes into the version-2 causal
report that C-A (#121) already proposes, not a second version bump.

`CausalReport.trail`, null unless Track B computed it:

| Field | Meaning |
| --- | --- |
| `status` | `complete`: at least one write, and the search ended on its own. `partial`: at least one write, but the search had to stop somewhere. `none`: no write found. |
| `reasons` | Sorted, unique codes. Required for `partial` and `none`, empty for `complete`. |
| `writes` | Each write's `SourceSpan` and `signal_path`, sorted and unique. Empty exactly when `status` is `none`. |

Reason codes: `FAILURE_VALUE` (X/Z, or no expected value), `NO_SINGLE_BIT`,
`DRIVER` (several drivers or unsupported RTL), `UNOBSERVED`, `OPERAND_VALUE`
(X/Z or wider than the limit), `REPLAY_MISMATCH`, `STEP_LIMIT`,
`OUTSIDE_SLICE`.

- Null and `none` are different: "not computed" and "looked and found nothing".
  A report from an older producer is null, never `none`.
- Only a `fail` report with a graph may have a trail. A span must name a file in
  `sources`.
- X/Z is never converted to 0 or 1 to make a trail.
- The trail does not affect `suspects`, `nodes`, `edges` or `truncated`.
- Whether trails are computed, and their step limit, are recorded in the report
  but stay **outside** both C-A digests (`analyzer_version` and
  `clustering_settings`, #121). They change only what is displayed, so changing
  them must not start a new baseline. So they must not become `SliceOptions`
  fields that C-A's `slice` settings pick up. Changing the trail code still
  changes the analyzer identity, like any other code in `src/causal/`.

## Cluster report (Track C displays, Dev 1 owns the model)

Also in the version-2 cluster report from C-A. `same_register_as` keeps its
exact meaning and validation.

A `TrailWrite` has the identity fields a cone uses (`rtl_file`, `module_name`,
`signal_stem`, `statement_text`, `statement_occurrence`), so a comment added
above a line does not split it, plus a line span for display only.

- **Matching** uses the whole identity. Two files that both have a `count`
  register give two different writes, never one.
- **Source:** the identity is built from the text of the file the write's own
  span names, never from the top suspect's file or the first source listed.
- **Display span:** members can see the same write on different lines. Show the
  smallest `(line_start, line_end)` among the cluster's traced members, and in
  `shared_trail_writes` the smallest among the clusters listed. A span is never
  put together from two members.
- **Order:** every list of writes is sorted by the full identity, in the field
  order above, before it is serialized. The display span is not part of the key.

`FailureCluster.trail_writes`, for `root_cause` clusters, null otherwise:

| Field | Meaning |
| --- | --- |
| `runs_with_trail` | Members whose trail is `complete` or `partial`. The total is `blast_radius`. |
| `runs_with_partial_trail` | How many of those are `partial`. |
| `on_every_trail` | Writes on every one of those trails. **Null when no run has a trail** (missing evidence). **Empty when trails exist but share nothing** (no overlap). |

`ClusterReport.shared_trail_writes` lists each write in the `on_every_trail` of
two or more clusters, with those clusters' sorted signature ids. Listing by
write rather than by pair keeps it short and does not suggest that two clusters
are linked because each is linked to a third.

- Validation recomputes `shared_trail_writes` from the clusters, as it does for
  `same_register_as`.
- A run without a trail removes nothing from `on_every_trail`; it only lowers
  the count. Once one run has a trail, further trails, partial ones included,
  can only shorten the list.
- Members merged into a cluster count like any other member.
- The result does not depend on input order.
- None of this enters `signature_id`, the grouper's input, drift, or
  `history.db`. It carries the same kind of source excerpt a cone already does.

## Display (Track C)

Suggested wording, for the CLI, Markdown and UI:

```text
Register writes shared across clusters
  wptr  fifo.sv:38  on every traced run of #1 (11 of 11 runs traced), #2 (8 of 8), #3 (4 of 4), #4 (2 of 2)
  Not merged: this can be one bug or several, and the write itself may be correct.
```

- Always show "traced of total" beside a cluster's writes, and the partial count
  when it is not zero: "4 of 18 runs traced, 1 partial".
- Say "no trace available" for null and "no write in common" for empty.
- Never call the writes a cause, or the clusters the same bug.
- Keep it separate from "same register as".

## Acceptance checks

| Check | Required result |
| --- | --- |
| Shipped FIFO bug | Lines 38 and 40 shared by all of its root-cause clusters. |
| Shipped bug and bug B (**negative**) | Shared line 40 is listed, nothing is merged, and the wording claims no common cause. |
| Mixed cluster, 4 trails in 18 runs (**negative**) | "4 of 18" is shown with the writes. |
| Bug B's cluster with no trail (**negative**) | Null, shown as missing, never as "no write in common"; no shared entry. |
| Trails that share nothing | Empty, not null; no shared entry. |
| MAC overflow (**negative**) | Line 38 may be listed for its cluster; suspects keep today's order. |
| X/Z at the failure | `none` with `FAILURE_VALUE`. |
| Trail turned on or off, or its step limit changed, against one existing history | Suspects, signature ids, clusters, both C-A digests and drift are identical; no new baseline. |
| Two unrelated designs in one batch | No shared entry between them. |
| Comment line added above a write | Same write identity, new display line. |
| Members of one cluster see a write on different lines | One write, shown at the smallest span, whatever the input order. |
| Two files with the same leaf signal name | Two writes, each with its own file's text; neither is shared unless its own identity is. |
| Some trails are partial | The partial count is shown beside "traced of total". |
| Two bugs in one real FIFO version, not combined batches (**negative**) | Shared writes may be listed, nothing is merged, and the wording claims no common cause. |
| Version-1 report read by a version-2 reader | `trail` is null and counts as a run without a trail. |
| Shuffled input, Linux and Windows | Byte-identical report. |
| Missing or altered shared entry | Report rejected. |
| PicoRV32 | Trail time and reason counts reported before the feature is on by default. |

## Cost

Over two timed runs of the prototype, a trail took 2-4 ms (median) and at most
93 ms, against 22-30 ms (median) for a whole analysis. These are small designs,
so this says nothing about PicoRV32; hence the check above.

## Decisions needed

1. Akash confirms option 1 from their own account. *(Dev 3)*
2. The name "trail writes": Dev 1 agreed (#137); Akash to confirm. *(Dev 3)*
3. Settled with Dev 1 (#137): ship in C-A's version-2 reports. If C-A slips,
   this waits rather than adding its own version.
4. How Phase 3 closes while C4 is red. This proposal does not settle it. The #125
   fallback would be evaluated separately, as agreed on #132. *(all)*

Is it still worth building, given that it links different bugs as readily as
one bug's clusters? I think so, as labeled context: today a user sees four
unrelated-looking clusters for one FIFO bug. But it is a display aid, and a
reviewer who finds the negative cases too confusing should say so now.

## Ownership and evidence

Dev 1 owns the shared models and spec text, Dev 2 the trail and the cluster
evidence, and Dev 3 the CLI, API, Markdown and UI. No code in `src/` changes
until all three agree.

The numbers come from `python -m docs.track_b_ranking.links`; the steps are in
[`track_b_ranking/README.md`](track_b_ranking/README.md). The rule is written
out in `track_b_ranking/shared.py` with tests beside it. The script also
checks that all 115 causal reports are identical with and without the trail.
That covers the prototype only: the models, validation and display above are
not implemented, so the acceptance checks have not been run.
