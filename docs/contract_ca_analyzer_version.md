# C-A proposal: analyzer provenance and compatible history

Status: proposed by Dev 1; not an amendment to `spec.md` yet. All three tracks
must agree under spec §2 before models, producers, consumers, or the store
change. This is Phase 4 preparation and does not change the Phase 3 criterion,
signature rules, or reserved first grade.

## Problem and recommendation

An analyzer update can change the top suspect for unchanged RTL. History must
not compare that result with a previous analyzer's result as though both were
produced under the same rules. Importing an old report with a new executable
must not give it the new executable's analyzer version.

Record an analysis identity at production time and compare history only within
that identity. Preserve unknown provenance as unknown. Start a separate
baseline for a known new identity, and make that baseline boundary visible.
Do not change root-cause signature hashing merely to isolate history.

## Evidence and scope

Reviewed against Part 2 #108 at `7cb4be7`, with its discovery/store changes
through `9fada66` checked for impact, and the Phase 4 proposal at `4f012fb`:

- `src/contracts.py:Provenance` has kind, case ID, and note, but no analyzer
  identity. `CausalReport` is schema 1 and rejects unknown fields.
- `src/cluster/batch.py` consumes already analyzed run records and causal
  reports, as well as captures that it analyzes now. Those are different
  provenance sources; the batch executable's version cannot describe all of
  them. Passing records enter history as outcomes too.
- `store.py` filters `_window` and `_first_seen` by branch and cluster schema.
  Signature rows are shared by `(cluster_schema_version, signature_id)`, and
  `_record` can overwrite their labels/source with a later run's values.
- An absent test is not resolved under #108's rules. A changed top suspect
  does not automatically make the old signature resolved: `_clears` requires
  its tests to pass. C-A must preserve that distinction.

C-A isolates analyzer versions. It does not define C-B's cross-branch baseline,
P2-T10's historical same-register links, or a migration of old results into
new evidence. C-B must retain C-A's compatibility checks when it later selects
a baseline from another branch.

## Producer identity

Propose `analyzer_version` as a lowercase SHA-256 identifier for an immutable
analysis manifest. It describes the production pipeline, not the user's RTL
commit or the package's display version (`0.1.0` is insufficient).

The manifest includes a format version, a fingerprint of the deployed WaveRoot
analysis code, dependency identities, and normalized result-affecting settings.
It covers comparison and causal analysis, since passing comparisons can clear
failures, not just the ranker. Ranking, elaboration, sampling, comparison, and
slice-limit changes must produce a different identity. Paths to installations,
timestamps, worker count, history paths, and the analyzed RTL commit are not
identity fields. Design inputs such as top-module names, clock/reset paths,
hierarchy mappings, schedules, and golden data are not algorithm settings;
otherwise different designs could never share a batch identity. RTL and
waveform fingerprints remain input evidence.

Before implementation, Dev 1, Dev 2, and Dev 3 must freeze the exact manifest
serialization, code/dependency fingerprint inputs, and settings list in the
spec with a pinned digest fixture. Conservative separation is preferable to
claiming compatibility between different implementations. A build that cannot
identify its running code must emit unknown, not reuse a release label.

Producer rules:

1. The pipeline records the identity when producing both failing and passing
   run records. A producer that analyzed a capture records its identity with
   the resulting report.
2. Saved reports retain their original identity. Discovery never substitutes
   the current process's version for absent provenance.
3. Standalone causal reports carry the identity too; it must survive export,
   import, representative-report storage, and JSON round trips.
4. A run record and its embedded causal report must agree when both name a
   known identity. A mismatch is an invalid artifact and remains a visible
   fallback member under spec §18.5.5; it is not silently dropped or relabeled.
5. Legacy or unreadable artifacts have unknown identity. Synthetic fixtures
   use explicit fixture identities; they cannot impersonate production builds.

## Model and schema proposal

Do not add an optional field to schema-1 `Provenance` and assume old strict
readers accept it. Propose version-2 causal reports and run-record envelopes,
with a versioned analysis provenance type. Leave comparison and raw-event
models at their existing versions unless their own wire shape changes.

Propose cluster report version 2 with:

| Field | Meaning |
| --- | --- |
| `analyzer_version` | One known producer identity shared by every scanned artifact, otherwise null. Passing artifacts count. |
| `history_context` | `not_requested`, `unknown_analyzer`, `mixed_analyzers`, `first_run`, or `comparable`, as below. |

Report-format versioning must be separated explicitly from signature-identity
versioning. Preserve the existing `RootCauseSignature` schema and its canonical
hash payload's `cluster_schema_version: 1`. Introduce a separate report-format
constant instead of incrementing the current shared constant and accidentally
changing every signature ID. If the identity rule itself changes later, spec
§18.2.3 still requires its own version change. This separation is a proposed
contract change, not permission to modify Part 1 before its first grade.

Readers must dispatch explicitly on envelope versions. New readers may accept
old reports for display/grouping with unknown provenance; old readers must
reject version 2 clearly. Never rewrite stored version-1 reports in place or
attach guessed provenance to them.

## Batch and drift behavior

Choose one identity for a batch only when every scanned artifact has the same
known identity, including passing and fallback outcomes. If any identity is
unknown, use `unknown_analyzer`; otherwise multiple identities use
`mixed_analyzers`. Grouping and artifact counts remain available, but these
batches have `drift_status=unknown`, null `first_seen_commit`, and no resolved
entries. They do not enter comparable history. Report storage for display is
still allowed. The report explains why history was not used.

An empty discovery has no producer identity. Preserve the existing no-artifacts
behavior; it must not create a comparable baseline or resolve prior failures.

For a homogeneous known batch:

- Without a history database, context is `not_requested` and drift is unknown.
- With no compatible prior run, context is `first_run`: current clusters are
  `new` in this analyzer's baseline, first seen at this report's commit, and
  no older-version signatures are resolved. Displays must explain that this
  is a new baseline, not evidence that the RTL acquired new bugs.
- With compatible history, context is `comparable` and Part 2's existing
  new/persistent/flaky/resolved rules apply, including absent-is-not-passed.
- An all-passing known batch may resolve only failures from the same identity.
  An all-passing unknown or mixed batch resolves nothing.

Exit codes continue to describe artifact failures and batch usability. Unknown
history alone does not turn a scanned, all-passing batch into an error.

## SQLite coordination with Dev 2

Store format version 2 must record analyzer identity on each comparable run.
The compatibility key is `(branch, signature_identity_version, analyzer_version)`.
Apply it before the lookback limit, and to earliest-seen lookup, resolution,
flaky-gap detection, and every signature payload lookup or update. Filtering
only the previous-run query is insufficient.

Partition signature metadata by `(signature_identity_version, analyzer_version,
signature_id)` so another analyzer cannot overwrite the labels or source used
to display this analyzer's resolved entries. All occurrences and outcomes must
refer to a run in that partition. Include identity in deterministic run-ID
derivation; keep classification and recording in one transaction.

The identity and manifest metadata contain no RTL excerpts. The existing
`--history-without-source` guarantee and source-mode refusal remain intact.

For the first implementation, recommend a fresh version-2 database and explicit
refusal of version-1 databases before writes or journal changes. Keep the old
database and reports intact. An automatic migration that assigns today's
identity to old rows is forbidden. Any later archival migration must preserve
their unknown identity and exclude them from comparable history.

## Acceptance checks and ownership

| Check | Required result |
| --- | --- |
| Same identity over fail, fail, pass | New, persistent, then resolved; metadata retains the correct commits and count. |
| New analyzer, identical signature ID | Separate first baseline; no persistence, first-seen leakage, or cross-version resolution. |
| New analyzer, changed top suspect | No old-version resolved entry; baseline boundary visible. |
| Older report read by a newer executable | Original identity retained; absent provenance remains unknown. |
| Same file/path test passes under a different analyzer | Cannot clear the earlier analyzer's failure. |
| Unknown or mixed batch, including passing-only | Unknown drift, no resolved entries, no comparable history write; artifact counts unchanged. |
| Other analyzer has newer stored runs | Compatible lookback still selects the configured number from this analyzer. |
| Same ID with different labels/source across analyzers | Resolved payload comes from the correct partition. |
| Version-1 database opened by version-2 writer | Refused with bytes and journal mode unchanged. |
| Fixture identity, dirty code, changed settings/dependencies | No accidental production identity reuse. |
| Source-free history | No source excerpts introduced by C-A metadata. |
| Signature digest fixture | Existing signature ID unchanged solely by report-format/provenance changes. |

Dev 1 owns the shared model/spec proposal and signature/report version
separation. Dev 2 owns producer provenance inside analysis and shares the
store/discovery changes with Dev 1. Dev 3 owns run-record/export integration,
CLI/API/UI compatibility, and baseline-context display. Implementation starts
only after all tracks approve the exact manifest and schema decisions.

Validation for this proposal is source inspection against the revisions above.
The acceptance checks are a proposed implementation gate, not tests already
written or passed. No new analyzer behavior, migration, clustering rule, or
reserved-suite run is implemented or authorized by this document.
