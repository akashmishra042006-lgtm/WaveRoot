"""Phase 3 end-to-end gate (docs/phase3_gate.md, playbook §5 Step 3).

``waveroot cluster`` runs on a freshly generated regression suite
(``benchmarks/regression_suite``) through the real CLI. That means Part 2's
batch runner, Part 1's signatures and grouping, and Part 3's rendering. The
result is graded against the suite's own ground truth.

Until Part 2's ``src.cluster.batch.build_cluster_report`` is on ``main``, every
test here **skips with that reason**. A skip is not coverage: the gate
checklist records these items as pending, never as met.

The suite is the independent check of Part 1's grouping rules. Its README says
the first clustering run is reported as found, once, and that the rules are
never tuned on it. These tests only assert properties that hold however the
grouping turns out (no false merges, full coverage, the counts, the exit code,
the Markdown size). They print the measured split bugs and ARI for the gate
report, and assert nothing about them until the split-bug criterion is ruled
(docs/phase3_gate.md, decision D1).

Drift across two commits (NEW -> PERSISTENT -> RESOLVED) is not here yet. It
depends on Part 2's test-identity and lookback rules (spec §18.4.3), which
come with Part 2's PR.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks.regression_suite.grade import grade, placements, truth_labels
from src.app.cluster_cli import EXIT_FAIL, EXIT_PASS, MARKDOWN_LIMIT
from src.cluster.contracts import ClusterReport

REPO = Path(__file__).resolve().parents[1]
COMMIT = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        importlib.util.find_spec("src.cluster.batch") is None,
        reason="Phase 3 Part 2's batch runner (src/cluster/batch.py) is not on this branch: the E2E gate is pending",
    ),
]


@pytest.fixture(scope="module")
def suite(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The default suite (6 seeds x 4 cases, mutant and correct: 48 runs),
    generated through the real simulators."""
    for tool in ("verilator", "iverilog"):
        if shutil.which(tool) is None:
            pytest.fail(f"{tool} is required (hard gate, not a skip)")
    root = tmp_path_factory.mktemp("p3_e2e")
    out = root / "suite"
    proc = subprocess.run(
        [sys.executable, "-m", "benchmarks.regression_suite.generate", "--out", str(out), "--work", str(root / "work")],
        cwd=REPO, capture_output=True, text=True, timeout=3600, check=False,
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    return out


@pytest.fixture(scope="module")
def clustered(suite: Path, tmp_path_factory: pytest.TempPathFactory) -> tuple[int, ClusterReport, Path]:
    """One ``waveroot cluster`` run over the suite with a fresh history
    database: the exit code, the validated report and the Markdown file."""
    state = tmp_path_factory.mktemp("p3_state")
    markdown = state / "comment.md"
    proc = subprocess.run(
        [sys.executable, "-m", "src.app.cli", "cluster", str(suite), "--json", "--workers", "4",
         "--db", str(state / "history.db"), "--state-dir", str(state), "--commit-sha", COMMIT,
         "--branch", "main", "--markdown", str(markdown), "--color", "never"],
        cwd=REPO, capture_output=True, text=True, timeout=3600, check=False,
    )
    assert proc.returncode in (0, 1), proc.stderr[-3000:]
    return proc.returncode, ClusterReport.model_validate_json(proc.stdout), markdown


def truth(suite: Path) -> dict[str, object]:
    data: dict[str, object] = json.loads((suite / "expected_clusters.json").read_text())
    return data


def test_every_failing_run_is_clustered_and_no_bugs_are_merged(
    suite: Path, clustered: tuple[int, ClusterReport, Path]
) -> None:
    _, report, _ = clustered
    result = grade(placements(report), truth_labels(truth(suite)))
    print(  # the gate report records these as found (docs/phase3_gate.md)
        f"clusters={result.clusters} root_cause={result.root_cause_clusters} "
        f"expected_root_causes={result.expected_root_causes} ari_all={result.ari_all} "
        f"ari_root_cause={result.ari_root_cause} split_bugs={result.split_bugs} "
        f"unlocalized_by_bug={result.unlocalized_by_bug}"
    )
    assert result.missing == [], "failing runs missing from the report"
    assert result.unexpected == [], "members the suite did not record as failing"
    assert result.false_merges == [], "a root-cause cluster holds two bugs"
    assert result.false_positives_in_bug_clusters == [], "a false positive joined a bug's cluster"


def test_counts_and_exit_code_match_the_suite(suite: Path, clustered: tuple[int, ClusterReport, Path]) -> None:
    code, report, _ = clustered
    counts = truth(suite)["counts"]
    assert isinstance(counts, dict)
    assert report.scanned_artifacts == counts["scanned"]
    assert report.total_artifacts == counts["failing"]
    assert report.localized_count == counts["localized"]
    assert code == (EXIT_FAIL if counts["failing"] else EXIT_PASS)  # §18.5.5


def test_markdown_comment_fits_and_links_nothing_external(clustered: tuple[int, ClusterReport, Path]) -> None:
    _, _, markdown = clustered
    data = markdown.read_bytes()
    assert 0 < len(data) <= MARKDOWN_LIMIT
    assert b"http://" not in data and b"https://" not in data
