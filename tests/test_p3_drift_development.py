"""E2 preparation through the real CLI, using development fixtures only.

The causal reports are committed real Track B output. Run-record envelopes
and passing outcomes are synthetic: this tests discovery, grouping, history,
and CLI exit codes, not simulation, analysis, or the reserved suite E2 gate.
No regression-suite generator, grader, fixture, or test is imported or run.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from src.app.service import EXIT_CODES, RECORD_NAME, RECORD_VERSION
from src.cluster.contracts import ClusterReport, DriftStatus, SignatureKind
from src.contracts import AnalysisStatus

REPO = Path(__file__).resolve().parents[1]
REAL = REPO / "tests" / "fixtures" / "cluster" / "real"
AXI = "case_02_axi_skid"
MAC = "case_03_mac_overflow"


def _record(root: Path, case: str, *, passing: bool = False, slot: str = "mutant") -> Path:
    """Keep path identity independent of the record's variant metadata."""
    fixture = json.loads((REAL / f"{case}__directed.json").read_text())
    status = AnalysisStatus.PASS if passing else AnalysisStatus.FAIL
    data = {
        "record": RECORD_NAME,
        "record_version": RECORD_VERSION,
        "case_id": case,
        "schedule": "directed",
        "variant": "correct" if passing else "mutant",
        "status": status.value,
        "exit_code": EXIT_CODES[status],
        "fixture_mode": True,
        "comparison_adapter": {"name": "synthetic_drift_outcome", "kind": "synthetic_fixture"},
        "causal_adapter": {"name": "committed_development_report", "kind": "synthetic_fixture"},
        "primary_mode": None,
        "comparisons": {},
        "causal": None if passing else fixture["causal"],
        "diagnostics": [],
        "run": {"status": "ok", "trace_scope_prefix": ""},
    }
    path = root / "runs" / case / "directed" / slot / "report.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _cluster(root: Path, state: Path, commit: str, *, failing: int, scanned: int) -> ClusterReport:
    proc = subprocess.run(
        [sys.executable, "-m", "src.app.cli", "cluster", str(root),
         "--json", "--workers", "4", "--db", str(state / "history.db"),
         "--state-dir", str(state), "--commit-sha", commit,
         "--branch", "development-drift", "--color", "never"],
        cwd=REPO, capture_output=True, text=True, timeout=60, check=False,
    )
    assert proc.returncode == (1 if failing else 0), proc.stderr + proc.stdout
    report = ClusterReport.model_validate_json(proc.stdout)
    assert report.commit_sha == commit
    assert report.branch == "development-drift"
    assert report.scanned_artifacts == scanned
    assert report.total_artifacts == report.localized_count == failing
    assert all(c.signature.kind is SignatureKind.ROOT_CAUSE for c in report.clusters)
    return report


def test_cli_drift_resolves_only_a_pass_at_the_original_test_path(tmp_path: Path) -> None:
    root, state = tmp_path / "artifacts", tmp_path / ".waveroot"
    for case in (AXI, MAC):
        shutil.copytree(
            REPO / "benchmarks" / case, root / "cases" / case,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    axi_path = _record(root, AXI)
    _record(root, MAC)
    commits = [f"{n:040x}" for n in range(1, 7)]

    first = _cluster(root, state, commits[0], failing=2, scanned=2)
    assert len(first.clusters) == 2
    assert first.resolved == ()
    ids = {
        c.members[0].test_name: c.signature.signature_id for c in first.clusters
    }
    axi_id = ids[f"runs/{AXI}/directed/mutant"]
    mac_id = ids[f"runs/{MAC}/directed/mutant"]
    assert all(c.drift_status is DriftStatus.NEW for c in first.clusters)
    assert all(c.first_seen_commit == commits[0] for c in first.clusters)

    second = _cluster(root, state, commits[1], failing=2, scanned=2)
    assert {c.signature.signature_id for c in second.clusters} == {axi_id, mac_id}
    assert all(c.drift_status is DriftStatus.PERSISTENT for c in second.clusters)
    assert all(c.first_seen_commit == commits[0] for c in second.clusters)
    assert second.resolved == ()

    # Missing is not passed. Even a passing record for the same case and
    # schedule at a different path must not clear the missing test.
    axi_path.unlink()
    other_path = _record(root, AXI, passing=True, slot="correct")
    missing = _cluster(root, state, commits[2], failing=1, scanned=2)
    assert missing.resolved == ()
    assert [c.signature.signature_id for c in missing.clusters] == [mac_id]
    assert missing.clusters[0].drift_status is DriftStatus.PERSISTENT

    # A synthetic passing outcome now occupies the original failing path.
    # Its variant metadata changes, but discovery must keep the test name.
    other_path.unlink()
    assert _record(root, AXI, passing=True) == axi_path
    fixed = _cluster(root, state, commits[3], failing=1, scanned=2)
    assert [c.signature.signature_id for c in fixed.clusters] == [mac_id]
    assert fixed.clusters[0].drift_status is DriftStatus.PERSISTENT
    assert fixed.clusters[0].first_seen_commit == commits[0]
    (resolved,) = fixed.resolved
    assert resolved.signature_id == axi_id
    assert resolved.kind is SignatureKind.ROOT_CAUSE
    assert (resolved.last_seen_commit, resolved.last_blast_radius) == (commits[1], 1)
    assert resolved.signature == next(c.signature for c in first.clusters if c.signature.signature_id == axi_id)

    repeated = _cluster(root, state, commits[4], failing=1, scanned=2)
    assert repeated.resolved == ()  # resolution is reported once
    assert repeated.clusters[0].signature.signature_id == mac_id
    assert repeated.clusters[0].drift_status is DriftStatus.PERSISTENT

    _record(root, MAC, passing=True)
    clean = _cluster(root, state, commits[5], failing=0, scanned=2)
    assert clean.clusters == ()
    (last,) = clean.resolved
    assert last.signature_id == mac_id
    assert (last.last_seen_commit, last.last_blast_radius) == (commits[4], 1)


def test_two_cluster_commands_share_one_history_database(tmp_path: Path) -> None:
    """G5. Both CLI processes must persist their run, in either order."""
    root, state = tmp_path / "artifacts", tmp_path / ".waveroot"
    shutil.copytree(REPO / "benchmarks" / AXI, root / "cases" / AXI)
    _record(root, AXI)
    commits = ("a" * 40, "b" * 40)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(_cluster, root, state, sha, failing=1, scanned=1) for sha in commits]
        reports = [job.result() for job in jobs]

    assert {r.clusters[0].drift_status for r in reports} == {DriftStatus.NEW, DriftStatus.PERSISTENT}
    db = sqlite3.connect(state / "history.db")
    try:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("SELECT commit_sha FROM runs ORDER BY commit_sha").fetchall() == [
            (sha,) for sha in commits
        ]
    finally:
        db.close()
