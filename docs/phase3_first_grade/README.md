# Phase 3 first graded run (E1), as found

The files in `outputs/` and `log/` are the `p3-e2e-outputs` artifact of the
first graded run, committed byte for byte in their own commit before this
note (D2, `docs/phase3_gate.md`). Do not edit them. The suite is not
re-graded to change this result.

- Workflow run: [48686110694](https://github.com/akashmishra042006-lgtm/WaveRoot/actions/runs/48686110694),
  job 149649274169 (`E2E · Phase 3 gate`), December 11, 2026 01:04 UTC.
- Commit: `84a7bbd3488fb00d6d615b179862ea3b1371c3b1` on `main` (after #108
  and #117).
- Classifier: "Phase 3 gate attempted (3 of 3 gate tests ran)".

| File | SHA-256 |
| --- | --- |
| `outputs/cluster_report.json` | `8be0ef82beba130f87f54b205ffd7b2ab28c843e990c4a98288cd6069f5e5698` |
| `outputs/grade.json` | `374977c8080f52040d1c410959d0696db7d0c0e92c3eabac735235ee9409bb56` |
| `outputs/gate_rules.json` | `45c6f74861fd84cd2ce388ad83f23cf377c724207acacab59cfcf6206593b4fe` |
| `log/pytest.log` | `1fa8eff34f2ad53a6cda499d97983d718138063db70d6713ac733e1d4e7b5f43` |
| `log/junit.xml` | `a2f42274a1de3830795679b6e02edf0365f8a4e9f1984e27c8d5bb9b6251ac11` |

## Result

`tests/test_p3_e2e.py`: 1 failed, 2 passed.

- **Failed:** `test_every_failing_run_is_clustered_and_no_bugs_are_merged`,
  on one criterion violation:
  `C4 case_01_fifo_wrap: localized runs in 3 root_cause clusters (1-2 allowed)`.
- **Passed:** `test_counts_and_exit_code_match_the_suite` (E4) and
  `test_markdown_comment_fits_and_links_nothing_external` (E3).

From `grade.json`: 33 scored members, 0 missing, 0 unexpected, 0 false
merges, 0 false positives in bug clusters, no unlocalized runs, ARI 0.888,
6 `root_cause` clusters against 4 expected root causes. `gate_rules.json`
records no Track B findings (G7).

The FIFO bug's 8 localized runs, from `cluster_report.json`:

| Cluster | Runs | Label | `same_register_as` |
| --- | --- | --- | --- |
| `48843290af43ef96` | 4 | `counter_or_ptr_wrap: fifo.wptr at fifo.sv:40` | `86fecad21077dd5a` |
| `86fecad21077dd5a` | 2 | `counter_or_ptr_wrap: fifo.wptr at fifo.sv:38` | `48843290af43ef96` |
| `a569692828c95f6b` | 2 | `counter_or_ptr_wrap: fifo.rptr at fifo.sv:46` | none |

The two `fifo.wptr` clusters alone would satisfy C4 (two clusters, same
register). The third, on `fifo.rptr`, is a different register, so C4 fails.
C5 (the largest cluster holds at least half of `L`) holds at exactly 4 of 8.
The other three bugs each form one cluster.

This is the seed-dependent rank-1 split Part 1 found on the development set
(D1), now with a third suspect. Under D2, the criterion changes only with
Dev 2's and Dev 3's approval, and any change applies to later runs, not to
this one.
