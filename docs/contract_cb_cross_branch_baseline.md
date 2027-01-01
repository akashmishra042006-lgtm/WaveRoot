# C-B proposal: explicit cross-branch drift baselines

Status: proposed by Dev 1; not a spec amendment or implementation approval.
Requires all three tracks' agreement under spec §2, coordinated with C-A
(PR #121). Phase 3 drift and the reserved first grade remain unchanged.

Review status on January 1, 2027. Dev 1 provisionally accepts Neil's
Track C feedback while he covers Tracks B and C ([#125](https://github.com/akashmishra042006-lgtm/WaveRoot/issues/125#issuecomment-8273638773)).
This records one person's review across two roles. Akash has not confirmed
directly. The revised joint proposal still needs final review under §2.

## Problem and recommendation

A pull request needs to answer “what differs from this base revision?”
Part 2 currently compares a branch with its own recent SQLite history. A UI
`latest-<branch>.json` is not a portable baseline: it names a machine-local
artifacts root and does not contain the test outcomes needed to prove resolution.

Add an explicit, read-only comparison against one identified base-branch run
in `history.db`. Require the exact base commit selected for the comparison;
never silently substitute the latest available run or seed the base history
with a pull-request result. Missing or incompatible evidence means unknown
drift, not “all failures are new.”

## Evidence and scope

Inspected `docs/PHASE4_PROPOSAL.md` at `9eb6bf3`, spec §18.4–18.5, and Part 2
#108 at `9fada66`:

- `_window` selects by branch/schema and insertion order; it has no base-run
  selector or repository identity.
- `_clears` requires every previously failing test to be explicitly passing
  now, with no simultaneous failure. Missing tests cannot clear a signature.
- Signature payloads can be overwritten by later runs. Looking up an old
  occurrence does not by itself recover that occurrence's display metadata.
- `classify_and_record` compares and writes in one transaction. Cross-branch
  comparison must not call it with the base branch as the current branch.

C-A supplies analyzer compatibility and separates report format from signature
identity versioning. C-B adds baseline selection and provenance. It does not
define historical same-register matching (P2-T10), change signature hashing,
or implement the GitHub Action, cache transport, or posting job.

## Baseline selection

Propose an explicit selector containing repository identity, full base ref,
full base commit SHA, and baseline run ID. Branch names alone are insufficient
because different repositories can both have `main` and forks can reuse names.

For the Action, Track C resolves the PR's target repository, target ref, and
base SHA from trusted event metadata at comparison setup, and records them.
This means comparison with that base tip, not the merge base or an implicit
latest branch tip. The report must also name the actual analyzed commit: a
synthetic PR merge revision must not be labeled as the PR head revision.

Eligible baselines are completed analysis runs produced by pushes to that
target repository and base ref at the selected SHA. They must contain valid
outcomes and signature evidence for the selected analyzer/signature versions.
A run with real failures (cluster exit 1) can be a valid baseline; an aborted
or unusable batch (exit 2) cannot. An all-passing baseline is valid.

Track C verifies workflow/run provenance through trusted workflow metadata;
an artifact's self-declared branch, event type, or checksum is not proof of
eligibility. PR runs, including same-repository PRs, never populate the trusted
base baseline. The baseline artifact is data, not executable code.

*(Agreed with Dev 2, pending joint review.)* Repository identity comes from the
caller (the Action's trusted metadata) and is recorded per run; the store has
none today. A database without it is never guessed: cross-branch mode reports
`baseline_unavailable` for it.

Test identity across checkouts: test names are paths relative to the artifacts
folder (a record's folder, a log run's directory, or a capture's cocotb
`test_name`). A baseline only lines up if base and PR runs lay out their
artifacts the same way, so the Action must produce both from the same workflow
step with the same layout. Renamed paths are different tests.

Resolve an eligible run ID once before analysis and keep it pinned for the
comparison. If multiple eligible runs exist at that SHA, require an explicit
run ID or a documented deterministic selection by trusted workflow run/attempt
ordering. The chosen ID is always exposed. A newer upload or moving base ref
must not change an in-flight comparison.

If there is no eligible run at the exact SHA, report `baseline_unavailable`.
Do not search older ancestors, another branch, or the PR's own history as a
fallback. A future ancestor-baseline mode would need its own explicit contract.

## Compatibility and comparison

Before using any baseline outcomes, require:

- Matching repository identity and the exact requested ref, SHA, and run ID.
- Matching known analyzer identity and signature identity version under C-A.
- A supported store/report format and matching source-retention mode.
- Valid run-scoped signature metadata and outcomes; reject dangling or
  mismatched records. Apply C-A's unknown/mixed-provenance rules first.

Cross-branch mode compares one baseline run with the current batch, not a
window of PR runs. For each current cluster, use its own and merged signature
IDs, consistently with Part 2's member identities:

| Evidence | Result |
| --- | --- |
| At least one current ID occurs in the baseline run | `persistent` relative to this baseline. |
| No current ID occurs in the baseline run | `new` relative to this baseline; not proof of when the RTL bug originated. |
| Baseline ID is absent now and every test that carried it explicitly passes now, with no simultaneous failure | A `resolved` entry relative to this baseline. |
| Baseline ID is absent now but any affected test is missing, unclassified, failed, or timed out | No resolved entry. |
| Baseline unavailable or incompatible, or current provenance unknown/mixed | All drift unknown, null first-seen commits, no resolved entries; explain the reason. |

An absent ID is tested against all current own/merged IDs before resolution.
The same signature cannot be both current and resolved. Renamed test paths
are different identities until a separate explicit mapping contract exists.
Logs without evidence of a pass cannot clear failures.

Do not infer `flaky` from a two-run comparison. Same-branch history retains
its existing lookback/flaky rules. Cross-branch reports explain that their
statuses are relative to the named baseline. Repeating the same comparison
produces the same resolved list; unlike a longitudinal history event, a PR's
fixed-baseline diff must not lose its resolved entries on the second run.

For persistent clusters, `first_seen_commit` may use verified compatible
base-history evidence through the selected baseline run, never rows after it:
base-branch rows up to the selected run, by insertion order, within the
compatible partition *(Dev 2 confirmed this is computable)*.
When such evidence is unavailable, leave it null rather than claim the base
SHA is the actual first occurrence. New clusters use the current analyzed
commit under the existing contract, with the baseline-relative explanation.
Resolved entries take their label, payload, last-seen commit, and blast radius
from the selected baseline occurrence, never another branch or a newer row.

## Model and store coordination

Coordinate additions in C-A's proposed version-2 cluster report; do not add
wire fields to strict schema-1 readers. Propose a `baseline` descriptor with:

- requested repository identity, base ref, base SHA, and selected run ID;
- selected analyzer/signature identity versions when available;
- a status: `comparable`, `baseline_unavailable`, `incompatible`, or `invalid`;
- a bounded diagnostic code/message when the comparison cannot be used;
- a note whenever cocotb passing evidence is missing, including old
  captures after #128 lands. Absence alone cannot resolve a failure.

### January 1 proposed field names for joint sign-off

Omit `baseline` in ordinary same-branch mode. For cross-branch requests use
`baseline.repo`, `base_ref`, `base_sha`, `run_id`, `analyzer_version`,
`signature_identity_version`, `clustering_settings`, `status`, `reason_code`
and `message` inside the descriptor. The first three identify the requested
target. Selection fields are null when unverified. A comparable descriptor
has all selection fields and null diagnostics. Failure diagnostics use a
stable code and a short explanation without source text or local paths.
Compare the clustering fingerprint in addition to the analyzer and
signature versions, using the same encoding as #121.

| `baseline.status` | Report `history_context` | Meaning |
| --- | --- | --- |
| `comparable` | `comparable` | Eligible exact run with matching identities and source mode |
| `baseline_unavailable` | `baseline_unavailable` | No eligible run for the requested target |
| `incompatible` | `baseline_incompatible` | Verified run with a different compatibility key or source mode |
| `invalid` | `baseline_invalid` | Damaged, inconsistent or unverifiable supplied evidence |

First check the current batch. Unknown provenance takes precedence over
mixed provenance. Either prevents comparison. Use `unknown_analyzer` or
`mixed_analyzers` as the report context and `baseline.status=incompatible`
with the current reason when comparison stops at this step. Do not claim
the target was examined. Never use `first_run` for cross-branch requests.
Only `comparable` permits resolution. An empty batch never resolves.
The same-branch statuses and neutral-only rule are in #121. The joint §2
change still needs all three owners' agreement.

Dev 2's store needs an exact run selector and immutable per-run signature
metadata. *(Agreed with Dev 2, pending joint review.)* The mechanism is C-A's
content-addressed payload table (#121): payloads keyed by their SHA-256, each
occurrence pointing at the payload it was recorded with, so a later run can
never rewrite a baseline's labels or lines. C-A's analyzer partition alone does not
prevent later runs of the same analyzer overwriting an old baseline's labels.
Add repository identity to the compatibility scope; never guess it for legacy
databases. Freeze this with C-A's store-v2 design instead of two migrations.

Read baseline state from a consistent snapshot without writes, schema changes,
or journal-mode changes. Produce the PR report separately. Any optional PR
history recording uses its own namespace and cannot enter eligible base history.
Comparison must work from a read-only, self-contained snapshot; copying only a
live SQLite main file while committed data remains in WAL is not an export.
Track C owns transport, Dev 2 owns snapshot creation and validation.

*(Agreed with Dev 2, pending joint review.)* The snapshot is written with
`VACUUM INTO` (or SQLite's backup API) inside a read transaction, giving one
consistent file that includes data still in the WAL. The comparison opens it
with `mode=ro&immutable=1`. `HistoryStore.open` today always opens read-write
(WAL mode, `BEGIN IMMEDIATE`), so the baseline needs a separate read-only open
path that never writes or changes the journal mode; Dev 2 owns it.

Unknown comparison context does not change artifact-based CLI exit codes.
Invalid baseline evidence must be visible in the report and summary; do not
silently present it as a successful comparison. A failure preventing the batch
or report from being produced remains exit 2. No source snippets are added to
baseline metadata. Reject mixed source modes. PR #136 proposes exposing
the store's `history_without_source` option as `--history-without-source`
in the CLI alongside C-A.

## Proposed CLI and display contract

Track C supplies `--repo` on every run intended for cross-branch selection.
Existing local same-branch runs remain usable without it and cannot serve as
a trusted base. A comparison additionally requires all four flags together:
`--baseline-db`, `--baseline-ref`, `--baseline-sha` and `--baseline-run-id`.
Reject incomplete selectors as input errors before opening a database.
The Action pins the values from trusted metadata. CLI arguments alone never
establish trust. Compare against exactly that snapshot and never substitute
a different run.

Name the base ref and SHA in the CLI, Markdown and UI. Display unknown
first occurrence as “first commit not known”. Explain missing, invalid or
incompatible evidence beside drift. “Resolved” requires explicit passes for
all affected tests in the selected base occurrence, with no matching live
signature. Never infer a fix from absent results. Where ranking depends on
batch composition, explain that “new” can reflect a different first suspect.
Keep a stable identity for comparison or withhold ambiguous resolution.
See the [#140 counterexample](https://github.com/akashmishra042006-lgtm/WaveRoot/pull/140#pullrequestreview-6581244111).

## Acceptance checks and ownership

| Check | Required result |
| --- | --- |
| Base failure remains in PR | Persistent relative to the pinned base run. |
| Base failure's tests all pass in PR | Resolved with baseline metadata. |
| One affected test is absent, renamed, or fails differently | Not resolved. |
| All-passing compatible baseline | Current failures are new relative to that baseline. |
| Baseline missing, wrong repository/SHA, or analyzer mismatch | Unknown drift, no guessed new/resolved entries. |
| Base advances while PR analysis runs | Selected baseline remains pinned and visible. |
| Two base reruns at the same SHA | Explicit deterministic run selection, recorded in the report. |
| Later history overwrites a signature label or changes its line numbers | Selected baseline metadata remains unchanged. |
| Same PR comparison repeated | Identical statuses and resolved entries; base database unchanged. |
| PR artifact claims to be a base push | Not eligible based on self-declared metadata. |
| Baseline snapshot exported while WAL contains commits | Complete consistent snapshot or explicit failure. |
| Source-free baseline | No source excerpts introduced; retention mismatch refused. |
| Snapshot opened for comparison | Snapshot file bytes unchanged afterwards; no journal-mode change. |
| Database without repository identity | `baseline_unavailable`; never guessed. |
| cocotb run without pass evidence | No resolution from silence, even after #128. |
| Five base failures shrink to one surviving failure | Reordering alone cannot mark the bug resolved. Explain any changed signature. |
| Same failure under another test plus a peer timeout | No false resolution when the original test now passes. |
| Incomplete baseline selector | Reject before reading or writing history. |

Dev 1 owns the shared semantics and versioned report proposal. Dev 2 owns
SQLite selection, compatibility, immutable metadata, and comparison. Dev 3
owns trusted Action selection, CLI/API wiring, and baseline labels in UI and
Markdown. All three approve the selection and schema decisions before code.

Validation here is source inspection only. These are proposed acceptance
checks, not implemented tests or proof of end-to-end cross-branch behavior.
