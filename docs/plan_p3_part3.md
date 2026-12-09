# Phase 3, Part 3: `waveroot cluster`, API, UI and regression suite (Dev 3 / Track C)

Part 3 of `docs/PHASE3_PLAYBOOK.md`. Spec §18 and `src/cluster/contracts.py`
are the source of truth; the playbook is background, and where they differ the
spec wins. December 8, 2026.

## Dependencies

| Needs | From | State |
| --- | --- | --- |
| Cluster contracts (§18) | Step 0, Dev 1 | Merged (#90) |
| `scanned_artifacts`, `cluster` exit codes (§18.5.5), optional `ResolvedSignature.signature` | Dev 1 | #93, open; Track C approved |
| `sign_report` / `sign_without_report`, grouping | Part 1, Dev 1 | #91, open |
| Discovery, batch runner, history store, drift | Part 2, Dev 2 | Not started |

Part 3 builds against the contracts and the mock report until Parts 1 and 2
land. It never uses the mock report as evidence: it is hand-authored.

## Deviations from the playbook

- **API:** the routes go in the existing standard-library server
  (`src/app/api.py`), behind the per-start access token, not FastAPI.
- **Benchmark seeds:** the suite does not reuse the held-out `.stim` seeds.
  Part 1's merge rules were designed on held-out 01-08 (#91), so those are its
  development set; the suite draws fresh seeds in its own namespace.
- **PicoRV32 is not in the suite** yet. Its Phase 2 path does not localize the
  injected bugs, so clusters keyed on its top suspects would group by the wrong
  line (§18.1.2 now also makes its truncated reports `unlocalized`).
- **Exit codes** follow §18.5.5 (#93), not the playbook's "compile error -> 2".
- **Rich output** keeps `--color never`, `NO_COLOR`, and `--json` unchanged.
- **PRs** are opened with `gh api` REST (GraphQL is blocked here), not
  `gh pr create`.

## Tickets

### P3C-01 Regression suite generator (done, #92)
`benchmarks/regression_suite/generate.py`: fresh seeded schedules on the four
Phase 1 cases, each run as mutant and correct through Track A and bounded
Track B; one `report.json` per run; `expected_clusters.json` with ground truth by
construction and measured detection and localization (§18.1.2 definition).
First full run (6 seeds, 48 runs, as found): 19 failing runs from 4 bugs, all
19 localized, 0 false positives, 0 errors. Short of the playbook's 24 failures;
raise `--seeds` once the team sets a target.

### P3C-02 Grader (done, in #92)
`benchmarks/regression_suite/grade.py REPORT.json expected_clusters.json`:
coverage (missing failing artifacts, members not failing in the suite), ARI over
all members and over root-cause members only, false merges (root-cause clusters
holding more than one truth group), split bugs, members per bug in fallback
buckets, and false positives sharing a bug's cluster. A measurement; it asserts
nothing. The first grade of a real `waveroot cluster` report on the suite is
reported once, as found (see P3C-07).

### P3C-03 `waveroot cluster` output (next; after #93)
`src/app/cluster_cli.py`, registered in `src/app/cli.py`.
- Input first: `waveroot cluster --report REPORT.json` renders a saved
  `ClusterReport`. `waveroot cluster ARTIFACTS_DIR --rtl ... --top ...
  --workers N --db PATH --commit-sha SHA` calls a seam that Part 2 fills;
  until then it refuses with a clear message (exit 2), never a fake report.
- Text: "N failing runs (of S scanned) collapsed into M root causes"; a table
  ranked as the report orders clusters: signature id, drift, blast radius, top
  suspect `file:line`, representative test; merged sub-signatures listed;
  fallback buckets shown apart from root causes; resolved signatures by id,
  kind and label (their full signature may be absent, #93); suggested SVA marked
  "candidate, not validated".
- `--json`: the validated `ClusterReport`, unchanged.
- `--markdown OUT.md`: a self-contained PR comment under 15 KB with no
  external URLs; truncates the cluster list with a stated count rather than
  exceed the limit.
- Exit codes per §18.5.5: 0 scanned and none failed, 1 any failing artifact,
  2 unusable batch (including `scanned_artifacts` 0).
- Tests: `tests/track_c/test_cluster_cli.py` on the mock report and reports
  derived from it; markdown size bound; `NO_COLOR`; exit codes.

### P3C-04 API routes (after P3C-03; storage location agreed with Dev 2)
`GET /api/clusters/latest`, `GET /api/clusters/{signature_id}/representative`
in `src/app/api.py`, token-protected like every other route. Proposed storage:
`.waveroot/clusters/<run_id>.json` plus a `latest` pointer written by
`waveroot cluster`; to confirm with Dev 2 (Part 2 owns the store). The
representative route serves the member's `CausalReport` from
`representative_report_path`, resolved inside the artifacts root (the contract
already forbids `..` and absolute paths). Tests in `tests/track_c/test_api.py`
style: every route x token cases, path containment.
Status: layout agreed with Dev 2 on #94 (report files in
`src/app/cluster_store.py`; `history.db` beside them). Each branch keeps its
own latest, as Dev 2 asked: `GET /api/clusters/branches`, and `?branch=` on the
other routes, which refuse to guess when several branches have a report.
`waveroot cluster ARTIFACTS_DIR` stores each built report (`--state-dir`).

### P3C-05 UI cluster view (after P3C-04)
`ui/src/model/cluster.ts` (types and runtime validation, as `validate.ts`
does), `ui/src/components/ClusterView.tsx`: summary strip (failing of scanned,
unique causes, new regressions), ranked table with drift labels and blast
radius, affected tests, merged sub-signatures, fallback buckets apart, and
"Inspect representative" opening the existing graph, waveform and evidence
views with a way back. Theme tokens, both themes, axe checks as for the rest of
the UI. Fixture: `ui/fixtures/cluster_demo.json` derived from the mock report.

### P3C-06 Playbook items left to the team
- A failure count target for the suite (seeds per case).
- PicoRV32 in the suite once Track B ranks its bugs, as a separate row.
- Cross-OS hash gate restated (#93): Windows-style input paths hash identically.

### P3C-07 End to end (Step 3; after Parts 1 and 2 merge)
`tests/test_p3_e2e.py`: generate the suite, run `waveroot cluster` on it across
two commits with a temporary history database, grade it (P3C-02), check drift
transitions and the markdown bound. Report the first grade as found, once;
tuning Part 1's rules on the suite afterwards makes it a development set too.
