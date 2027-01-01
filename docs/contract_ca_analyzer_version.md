# C-A proposal: analyzer provenance and compatible history

Status: proposed by Dev 1; not an amendment to `spec.md` yet. All three tracks
must agree under spec §2 before models, producers, consumers, or the store
change. This is Phase 4 preparation and does not change the Phase 3 criterion,
signature rules, or reserved first grade.

Review status on January 1, 2027. Dev 1 provisionally accepts Neil's
Track C feedback while he covers Tracks B and C ([#125](https://github.com/akashmishra042006-lgtm/WaveRoot/issues/125#issuecomment-8273638773)).
This records one person's review across two roles. Akash has not confirmed
directly. The revised joint proposal still needs final review under §2.

## January 1 proposed field names for sign-off

These are proposed wire names for the joint §2 decision with #122. No
implementation or change to the existing spec is implied.

- Keep the envelope field `schema_version`, set to 2 for the new causal,
  run-record and cluster envelopes. Use a distinct report-format constant.
  Keep `RootCauseSignature.schema_version` and the digest input
  `cluster_schema_version` at 1. The store and baseline call this identity
  version `signature_identity_version`.
- Use `analyzer_version` for the lowercase SHA-256 of the canonical manifest.
  Use the existing `src.cluster.contracts.canonical_json` rules (sorted keys,
  compact ASCII, escaped non-ASCII, no NaN or infinities). Hash the ASCII
  bytes with no trailing newline. Expand effective defaults before encoding.
- Manifest keys are `manifest_version` (1), `code_sha256`, `dependencies`,
  `design_graph_format_version` and `settings`. Use a sorted map of
  repository-relative POSIX paths to lowercase SHA-256 of deployed file
  bytes, then hash its canonical JSON to get `code_sha256`. Include Python
  sources under `src/waveform`, `src/causal` and `src/hooks`, plus
  `src/contracts.py`, `src/app/adapters.py`, `src/app/service.py`,
  `src/app/anchor.py`, `src/app/log_anchor.py`, `src/app/runner.py`,
  `src/app/bounded.py`, `src/app/tracepaths.py`, `src/app/selfcheck.py`,
  `src/cluster/discovery.py`, `src/cluster/batch.py` and
  `src/cluster/elaborate.py`. Include `src/repair_order.py` if #140 lands.
  Any additional code
  used to decide outcomes must be enumerated by its owner before sign-off.
- `dependencies` maps normalized package names to exact installed versions
  for `pydantic`, `pyslang` and `pyyaml`. Record active external decoder
  identities when used. An unidentifiable required component makes the
  producer unknown. `settings` has `comparison`, `sampling` and `slice`
  objects. Record the adapter name in `comparison.adapter` and the effective comparison and
  sampling policies, and use the slice fields listed below. Design-specific
  values remain input evidence. Track owners must confirm the complete
  inventory before the spec change.
- Hash `clustering_settings` separately with the same encoding. Its input
  keys are `localize_truncated`, `merge_same_driver` (booleans), and
  `fuzzy_threshold` (null when disabled, otherwise the shortest round-trip
  decimal string from Python's finite float representation). Include
  `log_parser.time_unit` (canonical value or null), `log_parser.rules`
  (validated rules in evaluation order with defaults expanded) and
  `log_runs` (null unless configured, otherwise `phase` and
  `allow_unclassified` with defaults `before` and false). The clock, reset,
  includes, defines and simulator roots remain design inputs. Record the
  display-only trail toggle and trail limit separately from both digests,
  provided the #137 invariance tests pass. Changing the actual analysis
  code can still change the producer identity.
- If #140 lands, put `window` and `max_evaluations` under
  `settings.repair`. The explicit boolean `open_loop` describes the
  testbench and stays with input evidence. Only version-2 reports may carry
  `repairs`. Validate the same claims in Python and the UI. Keep distinct
  report and signature constants in both. The service and CLI `--report`
  must still open stored v1 reports.
- Record trace, causal, FST and repair wall-clock limits and lookback outside
  both fingerprints. Surface any fallback and its reason. A timeout or a
  different set of peers can change ranking. Retain stable per-run identity
  for drift or withhold uncertain resolutions with a diagnostic. A timeout
  itself is never a pass. See [#140 review](https://github.com/akashmishra042006-lgtm/WaveRoot/pull/140#pullrequestreview-6581244111).
- With only neutral verdicts and at least one scanned outcome, use the
  known current batch producer for partition selection only. Never stamp
  those outcomes or infer the identity from previous history. If the batch
  producer is unavailable, use `unknown_analyzer`. A genuinely empty
  discovery still creates no baseline.

Serialization check only, with synthetic values and deliberately empty
settings. This example must never be used as a production identity.

```json
{"code_sha256":"0000000000000000000000000000000000000000000000000000000000000000","dependencies":{"pyslang":"12.0.0"},"design_graph_format_version":2,"manifest_version":1,"settings":{"comparison":{},"sampling":{},"slice":{}}}
```

The line alone hashes to
`7594491c96ad8d202bf438bc470316398a49f9652b7361bf9e7403dd0a34dd2e`.
The canonical default clustering input
`{"fuzzy_threshold":"0.8","localize_truncated":false,"log_parser":{"rules":[],"time_unit":null},"log_runs":null,"merge_same_driver":false}`
hashes to `69a43a8fab77896e6db38b08cda2101677deb386801d5fdf2b1ca1a0927352ad`.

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

*(Agreed with Dev 2, pending joint review.)* The identity is computed by one shared
function (Dev 1), and each track lists its inputs to it. Track B's inputs:

- **Code:** the bytes of `src/causal/**/*.py`, the pyslang version, and the
  design-graph format version (2 since #119).
- **Settings:** every `SliceOptions` field that is not a design input:
  `max_nodes`, `max_cycles_back`, `max_suspects`, `expand_holds`,
  `include_pruned`, `synthesize_assertion`, `include_waveform`. The last three
  change the report but not the signature; they are included to stay
  conservative.
- **Excluded as design inputs:** `trace_scope`, `reset_path`, `reset_active`,
  `case_id`, and the preprocessor `include_dirs`/`defines` (#120).

Hashing source bytes means a comment-only edit in `src/causal/` starts a new
baseline. That is accepted: users pin a release, and fingerprinting "semantic"
changes is not attempted.

Clustering settings are not analyzer identity but decide which reports become
root-cause signatures and which merge (`--localize-truncated`,
`--merge-same-driver`, `--fuzzy-threshold`, and any later result-affecting
option). They form their own `clustering_settings` fingerprint, listed in one
place so a new option cannot be forgotten, so that a settings change reads as
a settings change (see the compatibility key below).

Before implementation, Dev 1, Dev 2, and Dev 3 must freeze the exact manifest
serialization, code/dependency fingerprint inputs, and settings list in the
spec with a pinned digest fixture. Conservative separation is preferable to
claiming compatibility between different implementations. A build that cannot
identify its running code must emit unknown, not reuse a release label.

Producer rules:

1. The pipeline records the identity when producing both failing and passing
   run records. A producer that analyzed a capture records its identity with
   the resulting report. The identity is stamped where reports are produced:
   Track C's `analyze_resolved` and the run pipeline. Track B only fills in the
   v2 provenance field when the caller passes the identity.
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
| `analyzer_version` | One known producer identity shared by every scanned artifact that carries a WaveRoot judgement, otherwise null. Passing artifacts with a WaveRoot judgement count; identity-neutral outcomes (below) do not. |
| `history_context` | `not_requested`, `unknown_analyzer`, `mixed_analyzers`, `first_run`, or `comparable` for same-branch runs. #122 adds `baseline_unavailable`, `baseline_incompatible` and `baseline_invalid` for cross-branch comparisons. |

Report-format versioning must be separated explicitly from signature-identity
versioning. Preserve the existing `RootCauseSignature` schema and its canonical
hash payload's `cluster_schema_version: 1`. Introduce a separate report-format
constant instead of incrementing the current shared constant and accidentally
changing every signature ID. If the identity rule itself changes later, spec
§18.2.3 still requires its own version change. This separation is a proposed
contract change, pending the joint sign-off.

Readers must dispatch explicitly on envelope versions. New readers may accept
old reports for display/grouping with unknown provenance; old readers must
reject version 2 clearly. Never rewrite stored version-1 reports in place or
attach guessed provenance to them.

## Batch and drift behavior

Every scanned outcome falls in one of three classes *(agreed with Dev 2,
pending joint review)*:

| Class | Examples | Identity |
| --- | --- | --- |
| Analyzed in this batch | anchor captures, P2-T4 log runs | the batch's own identity |
| Carries a recorded identity | run records, causal reports | that recorded identity; a run record's pass is a comparison verdict, so it counts |
| No WaveRoot judgement | a cocotb JUnit pass (P2-T5), a simulator's own verdict | identity-neutral |

Choose one identity for a batch only when every non-neutral scanned artifact
has the same known identity, including passing and fallback outcomes. If any
identity is unknown, use `unknown_analyzer`; otherwise multiple identities use
`mixed_analyzers`. Identity-neutral outcomes never take part in that check.
They can clear a failure only within the batch's own compatible partition,
never one recorded under another identity, and the batch manifest records how
many it used. Without this rule every cocotb regression would be permanently
`unknown_analyzer` and drift could never resolve, which P2-T5 exists to fix.

An `unknown_analyzer` or `mixed_analyzers` report says how many artifacts
caused it and lists the first few paths, so the user can find the one legacy
record that turned drift off. Grouping and artifact counts remain available, but these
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
The compatibility key is `(branch, signature_identity_version,
analyzer_version, clustering_settings)` *(clustering settings agreed with
Dev 2, pending joint review)*.
Apply it before the lookback limit, and to earliest-seen lookup, resolution,
flaky-gap detection, and every signature payload lookup or update. Filtering
only the previous-run query is insufficient.

Partition signature metadata by `(signature_identity_version, analyzer_version,
signature_id)` so another analyzer cannot overwrite the labels or source used
to display this analyzer's resolved entries. All occurrences and outcomes must
refer to a run in that partition. Include identity in deterministic run-ID
derivation; keep classification and recording in one transaction.

Proposed mechanism *(Dev 2's suggestion, agreed in principle, to be settled
with C-B #122)*: store signature payloads in their own table keyed by the
SHA-256 of the payload, and have each occurrence point at the payload it was
recorded with. Nothing is overwritten, so every run's display data stays as
recorded. One mechanism then gives C-A's per-analyzer separation and C-B's
frozen per-run metadata, in one store-v2 migration. Dev 2 confirmed that a
version-1 database opened by a version-2 writer is already refused untouched
by the store's version check, pinned by #108's byte/journal test.

The identity and manifest metadata contain no RTL excerpts. Preserve
the store's `history_without_source` mode and refusal to mix modes. As of
`090bcfe`, the option exists in `src/cluster/options.py`. Track C proposes
`--history-without-source` in `src/app/cluster_cli.py` in #136.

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
| cocotb JUnit pass after a same-identity failure | Identity-neutral pass clears it; the batch keeps its identity; manifest counts one neutral outcome. |
| Identity-neutral pass after another identity's failure | Does not clear it. |
| Same analyzer, different clustering settings | Separate baseline; no persistence or resolution across settings. |
| One legacy record in an otherwise known batch | `unknown_analyzer`, with the count and the record's path in the report. |
| Source-free history | No source excerpts introduced by C-A metadata. |
| Only effective log rules, unit, phase or unclassified policy change | Separate clustering fingerprint. |
| Peer times out or composition changes while the same failure survives | No false resolution from a changed display order. |
| CLI, Markdown and UI | Show history context and label first run as a new baseline. |
| Signature digest fixture | Existing signature ID unchanged solely by report-format/provenance changes. |

Dev 1 owns the shared model/spec proposal, signature/report version
separation, and the shared identity function. Dev 2 supplies Track B's
manifest inputs and owns the store side, sharing discovery changes with
Dev 1 *(narrowed with Dev 2's agreement, pending joint review)*. Dev 3 owns run-record/export integration,
CLI/API/UI compatibility, and baseline-context display. Implementation starts
only after all tracks approve the exact manifest and schema decisions.

Validation for this proposal is source inspection against the revisions above.
The acceptance checks are a proposed implementation gate, not tests already
written or passed. No new analyzer behavior, migration, clustering rule, or
reserved-suite run is implemented or authorized by this document.
