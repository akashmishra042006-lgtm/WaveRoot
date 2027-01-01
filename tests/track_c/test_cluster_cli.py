"""``waveroot cluster`` (src/app/cluster_cli.py): rendering, exit codes, markdown.

Reports here are the hand-authored mock (tests/fixtures/cluster) and reports
built from the cluster contract models in the tests. None is analysis output;
building a report from an artifacts directory is Phase 3 Part 2's, and the
command refuses it until that exists.
"""

from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

import pytest

from src.app import cli, cluster_cli
from src.app.cluster_store import load_latest
from src.cluster.contracts import (
    ClusterMember,
    ClusterReport,
    DriftStatus,
    FailureArchetype,
    FailureCluster,
    MemberStatus,
    NormalizedCone,
    RootCauseSignature,
    SignatureKind,
)
from src.contracts import Provenance, ProvenanceKind
from tests.test_cluster_elaborate import captures, in_process, rtl

MOCK = Path(__file__).parents[1] / "fixtures" / "cluster" / "mock_cluster_report.json"


@pytest.fixture(autouse=True)
def _own_working_directory(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """A built report is stored under ./.waveroot; keep it out of the repository."""
    monkeypatch.chdir(tmp_path_factory.mktemp("cwd"))


def run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cli.sys, "stdout", out)
        patch.setattr(cli.sys, "stderr", err)
        code = cli.main(["cluster", *argv])
    return code, out.getvalue(), err.getvalue()


def root_cause(i: int, runs: int = 1, drift: DriftStatus = DriftStatus.UNKNOWN, label: str = "",
               stem: str | None = None) -> FailureCluster:
    cone = NormalizedCone(
        rtl_file="rtl/top.sv", line_start=i, line_end=i, module_name="top", signal_stem=stem or f"dut.s{i}",
        statement_text=f"assign s{i} = a;", statement_occurrence=0, archetype=FailureArchetype.UNKNOWN,
    )
    signature = RootCauseSignature.build(SignatureKind.ROOT_CAUSE, label or f"cause {i} (top.sv:{i})", cone=cone)
    members = tuple(
        ClusterMember(
            test_name=f"test_{i:04d}_{j}", artifact_path=f"runs/{i:04d}/{j}", anchor_source=None, fail_time_ps=None,
            status=MemberStatus.LOCALIZED, signature_id=signature.signature_id,
            top_suspect_file="rtl/top.sv", top_suspect_line=i,
        )
        for j in range(runs)
    )
    return FailureCluster(
        signature=signature, blast_radius=runs, affected_modules=("top",), drift_status=drift,
        representative_member=members[0], representative_report_path=f"runs/{i:04d}/0/report.json", members=members,
    )


def report(clusters: list[FailureCluster], scanned: int) -> ClusterReport:
    clusters = sorted(clusters, key=lambda c: (-c.blast_radius, c.signature.signature_id))
    total = sum(c.blast_radius for c in clusters)
    return ClusterReport(
        schema_version=1, provenance=Provenance(kind=ProvenanceKind.ANALYSIS, note="built in a test"),
        run_id="nightly", commit_sha=None, created_at_utc="2026-12-08T06:00:00Z", scanned_artifacts=scanned,
        total_artifacts=total, localized_count=total, unlocalized_count=0, compile_error_count=0, timeout_count=0,
        clusters=tuple(clusters),
    )


def same_register_split() -> ClusterReport:
    """Causes ranked #1 and #3 drive one register (dut.wptr) at two lines;
    #2 drives another. Links as §18.3.6 requires, both ways."""
    first, middle, last = root_cause(1, runs=4, stem="dut.wptr"), root_cause(2, runs=3), root_cause(3, runs=2, stem="dut.wptr")
    a, c = first.signature.signature_id, last.signature.signature_id

    def link(cluster: FailureCluster, other: str) -> FailureCluster:
        return FailureCluster.model_validate({**cluster.model_dump(), "same_register_as": (other,)})

    return report([link(first, c), middle, link(last, a)], scanned=9)


def saved(tmp_path: Path, value: ClusterReport, name: str = "report.json") -> Path:
    path = tmp_path / name
    path.write_text(value.model_dump_json())
    return path


# -- rendering the mock report ----------------------------------------------


def test_mock_report_text() -> None:
    code, out, err = run("--report", str(MOCK), "--color", "never")
    assert code == 1 and not err  # §18.5.5: failing artifacts
    assert "NOTE: fixture report — hand-authored, not analysis" in out
    assert "12 failing run(s) of 40 scanned collapsed into 2 root cause(s); 2 run(s) not localized." in out
    assert "1 new root cause(s) since the last comparable run." in out
    lines = out.splitlines()
    first = next(i for i, line in enumerate(lines) if "6d7b64f593559025" in line and "PERSISTENT" in line)
    second = next(i for i, line in enumerate(lines) if "295e18c41382e6da" in line and "NEW" in line)
    assert first < second  # ranked by blast radius
    assert "tests/fixtures/mock_fifo_wrap.sv:37-38" in lines[first]
    assert "merged    22fc53b24c6f625d (near-duplicate signatures, listed)" in out
    assert "case_02_axi_skid/seed_2003 (merged)" in out
    assert "... and 2 more (--json lists every member)" in out  # 7 members, 5 shown
    assert "suggested assertion  (candidate, not validated)" in out
    # Fallback buckets are apart from root causes, with each member's reason.
    not_localized = out.index("Not localized")
    assert out.index("timeout: 2 run(s)") > not_localized
    assert "backward slice exceeded the 120 s per-trace limit" in out
    assert "8b03862f9ac8bd66 MAC wide sum overflow (mac.sv:21)" in out
    # §18.4.3: absent is not enough, so the text must not say so.
    assert "Resolved  (failed in an earlier run; every test that failed with it passes now)" in out
    assert "absent now" not in out
    assert "\033[" not in out


def test_colour_follows_the_flag_and_no_color(monkeypatch: pytest.MonkeyPatch) -> None:
    code, out, _ = run("--report", str(MOCK), "--color", "always")
    assert code == 1 and "\033[31m" in out  # NEW in red
    monkeypatch.setenv("NO_COLOR", "1")
    _, auto, _ = run("--report", str(MOCK))
    assert "\033[" not in auto


def test_json_is_the_validated_report(tmp_path: Path) -> None:
    code, out, _ = run("--report", str(MOCK), "--json")
    assert code == 1
    assert ClusterReport.model_validate_json(out) == ClusterReport.model_validate_json(MOCK.read_text())


def test_resolved_entry_without_its_signature_is_shown_by_id_and_label(tmp_path: Path) -> None:
    """#93: the history store may keep no source text."""
    data = json.loads(MOCK.read_text())
    data["resolved"][0]["signature"] = None
    path = tmp_path / "report.json"
    path.write_text(json.dumps(data))
    code, out, _ = run("--report", str(path), "--color", "never")
    assert code == 1
    assert "8b03862f9ac8bd66 MAC wide sum overflow (mac.sv:21) (root_cause; 4 run(s), last seen at a1b2c3d4e5f6)" in out
    _ = run("--report", str(path), "--markdown", str(tmp_path / "c.md"))
    assert "| `8b03862f9ac8bd66` | MAC wide sum overflow (mac.sv:21) | 4 |" in (tmp_path / "c.md").read_text()


# -- exit codes (spec §18.5.5) ---------------------------------------------


def test_scanned_and_none_failed_is_exit_0(tmp_path: Path) -> None:
    code, out, _ = run("--report", str(saved(tmp_path, report([], scanned=240))), "--color", "never")
    assert code == 0 and "0 of 240 scanned runs failed." in out


def test_nothing_scanned_is_exit_2_not_a_pass(tmp_path: Path) -> None:
    code, out, _ = run("--report", str(saved(tmp_path, report([], scanned=0))), "--color", "never")
    assert code == 2
    assert "No artifacts were found, so nothing is known about this regression." in out


def test_unusable_inputs_are_exit_2(tmp_path: Path) -> None:
    code, out, err = run("--report", str(tmp_path / "missing.json"))
    assert code == 2 and not out and "cannot read" in err
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({**json.loads(MOCK.read_text()), "total_artifacts": 11}))
    code, _, err = run("--report", str(bad))
    assert code == 2 and "not a valid cluster report" in err
    code, _, err = run()
    assert code == 2 and "exactly one of ARTIFACTS or --report" in err
    code, _, err = run("--report", str(MOCK), "--top", "tb", "--workers", "4")
    assert code == 2 and "--top, --workers apply only when clustering ARTIFACTS" in err
    code, _, err = run("--report", str(MOCK), "--trace-scope", "tb", "--unnamed-root", "TOP",
                       "--config", "ci.waveroot.yml")
    assert code == 2 and "--trace-scope, --unnamed-root, --config apply only when clustering ARTIFACTS" in err
    code, _, err = run("--report", str(MOCK), "--rtl-root", "rtl", "--history-without-source",
                       "--lookback", "5", "--trace-timeout", "60", "--case-dir", "cases",
                       "--localize-truncated", "--no-fuzzy", "--merge-same-driver")
    assert code == 2
    for flag in ("--rtl-root", "--history-without-source", "--lookback", "--trace-timeout",
                 "--case-dir", "--localize-truncated", "--no-fuzzy", "--merge-same-driver"):
        assert flag in err
    assert "apply only when clustering ARTIFACTS" in err


def test_empty_artifacts_directory_is_unusable(tmp_path: Path) -> None:
    """Exit 2 either way: without Part 2 the command says it needs the batch
    runner; with it, Part 2 finds no artifacts (BatchUnusableError)."""
    code, out, err = run(str(tmp_path), "--color", "never")
    assert code == 2 and not out
    if cluster_cli.report_builder() is None:
        assert "needs Phase 3 Part 2's batch runner" in err and "--report" in err
    else:
        assert "no artifacts found" in err and "Traceback" not in err
    code, _, err = run(str(tmp_path / "nowhere"))
    assert code == 2 and "does not exist" in err


class FakeUnusable(Exception):
    """Stands in for Part 2's src.cluster.options.BatchUnusableError."""


class FakeHistoryStoreError(FakeUnusable):
    """Stands in for its subclass HistoryStoreError."""


def raising(error: BaseException) -> object:
    def builder(artifacts: Path, options: cluster_cli.BuildOptions) -> ClusterReport:
        raise error
    return lambda: builder


@pytest.mark.parametrize("error", [
    FakeUnusable("no artifacts found under regression/"),
    FakeHistoryStoreError("cannot open history database .waveroot/history.db: file is not a database"),
])
def test_part_2_unusable_batch_exits_2_with_its_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    monkeypatch.setattr(cluster_cli, "unusable_errors", lambda: (FakeUnusable,))
    monkeypatch.setattr(cluster_cli, "report_builder", raising(error))
    code, out, err = run(str(tmp_path), "--json")
    assert code == 2 and not out  # not 1: §18.5.5 keeps 1 for failing artifacts
    assert err == f"waveroot cluster: {error}\n"


def test_any_other_runner_exception_exits_2_with_its_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cluster_cli, "unusable_errors", lambda: (FakeUnusable,))
    monkeypatch.setattr(cluster_cli, "report_builder", raising(KeyError("signature")))
    code, out, err = run(str(tmp_path))
    assert code == 2 and not out
    assert "Traceback (most recent call last)" in err and "KeyError: 'signature'" in err
    assert "the batch runner failed unexpectedly (KeyError: 'signature'); this is a bug" in err


def test_unusable_errors_without_part_2_and_with_a_broken_one(monkeypatch: pytest.MonkeyPatch) -> None:
    real = cluster_cli.importlib.import_module
    if cluster_cli.unusable_errors():
        pytest.skip("Part 2 is on this branch")
    assert cluster_cli.unusable_errors() == ()

    def broken(name: str) -> object:
        if name == "src.cluster.options":
            raise ModuleNotFoundError("No module named 'yaml'", name="yaml")
        return real(name)

    monkeypatch.setattr(cluster_cli.importlib, "import_module", broken)
    with pytest.raises(ModuleNotFoundError):
        cluster_cli.unusable_errors()


def test_history_db_defaults_under_waveroot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[cluster_cli.BuildOptions] = []

    def builder(artifacts: Path, options: cluster_cli.BuildOptions) -> ClusterReport:
        seen.append(options)
        return report([root_cause(3, runs=2)], scanned=5)

    monkeypatch.setattr(cluster_cli, "report_builder", lambda: builder)
    assert run(str(tmp_path), "--json")[0] == 1
    assert seen[-1].db == Path(".waveroot/history.db")
    assert cluster_cli.BuildOptions().db == Path(".waveroot/history.db")
    assert run("--report", str(MOCK), "--json")[0] == 1  # the default is not a stray build flag


def test_relative_rtl_is_read_from_the_working_directory_not_rtl_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--rtl-root`` only names the files in the report; it never locates ``--rtl``."""
    in_process(monkeypatch)
    project = tmp_path / "project"
    source = rtl(project)  # project/rtl/top.sv; there is no project/top.sv
    captures(tmp_path / "artifacts", 1)
    monkeypatch.chdir(source.parent)
    code, out, err = run(str(tmp_path / "artifacts"), "--rtl", "top.sv", "--rtl-root", "..", "--top", "top",
                         "--trace-scope", "top", "--localize-truncated", "--json")
    assert code == 1, err
    (cluster,) = ClusterReport.model_validate_json(out).clusters
    assert [m.top_suspect_file for m in cluster.members] == ["rtl/top.sv"]


def test_help_says_what_rtl_root_does_not_do(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["cluster", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "source root for the RTL paths shown in the report" in text
    assert "relative --rtl paths are still read from the working directory" in text


def test_artifacts_directory_uses_part_2s_seam(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}
    built = report([root_cause(3, runs=2)], scanned=5)

    def builder(artifacts: Path, options: cluster_cli.BuildOptions) -> ClusterReport:
        seen.update(artifacts=artifacts, options=options)
        return built

    monkeypatch.setattr(cluster_cli, "report_builder", lambda: builder)
    code, out, _ = run(str(tmp_path), "--rtl", "rtl", "--rtl-root", "root", "--top", "tb", "--workers", "4",
                       "--db", "h.db", "--history-without-source", "--lookback", "5",
                       "--commit-sha", "abc1234", "--branch", "main", "--trace-scope", "tb.dut",
                       "--unnamed-root", "TOP", "--trace-timeout", "45.5",
                       "--case-dir", "cases1", "--case-dir", "cases2", "--localize-truncated",
                       "--fuzzy-threshold", "0.9", "--merge-same-driver",
                       "--config", "ci.waveroot.yml", "--json")
    assert code == 1 and ClusterReport.model_validate_json(out) == built
    assert seen["artifacts"] == tmp_path
    assert seen["options"] == cluster_cli.BuildOptions(
        (Path("rtl"),), "tb", 4, Path("h.db"), "abc1234", "main",
        rtl_root=Path("root"), trace_scope="tb.dut", unnamed_root="TOP",
        trace_timeout_s=45.5, case_dirs=(Path("cases1"), Path("cases2")),
        localize_truncated=True, fuzzy_threshold=0.9, merge_same_driver=True,
        history_without_source=True, lookback_runs=5, config=Path("ci.waveroot.yml"))
    code, _, _ = run(str(tmp_path), "--no-fuzzy", "--json")
    assert code == 1 and isinstance(seen["options"], cluster_cli.BuildOptions)
    assert seen["options"].fuzzy_threshold is None
    assert seen["options"].config is None  # never looked up implicitly
    assert seen["options"].history_without_source is False
    assert seen["options"].localize_truncated is False
    assert seen["options"].merge_same_driver is False
    code, _, err = run(str(tmp_path), "--workers", "0")
    assert code == 2 and "--workers must be at least 1" in err
    code, _, err = run(str(tmp_path), "--trace-timeout", "0")
    assert code == 2 and "--trace-timeout must be a positive finite number" in err
    code, _, err = run(str(tmp_path), "--trace-timeout", "nan")
    assert code == 2 and "--trace-timeout must be a positive finite number" in err
    code, _, err = run(str(tmp_path), "--lookback", "0")
    assert code == 2 and "--lookback must be at least 1" in err
    code, _, err = run(str(tmp_path), "--fuzzy-threshold", "0")
    assert code == 2 and "--fuzzy-threshold must be in (0, 1]" in err
    code, _, err = run(str(tmp_path), "--fuzzy-threshold", "1.1")
    assert code == 2 and "--fuzzy-threshold must be in (0, 1]" in err
    code, _, err = run(str(tmp_path), "--fuzzy-threshold", "0.7", "--no-fuzzy")
    assert code == 2 and "at most one of --fuzzy-threshold and --no-fuzzy" in err


def test_a_broken_part_2_module_is_not_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(name: str) -> object:
        raise ModuleNotFoundError("No module named 'pyslang_extra'", name="pyslang_extra")

    monkeypatch.setattr(cluster_cli.importlib, "import_module", broken)
    with pytest.raises(ModuleNotFoundError):
        cluster_cli.report_builder()


# -- markdown --------------------------------------------------------------


def test_markdown_of_the_mock_report(tmp_path: Path) -> None:
    out_md = tmp_path / "comment.md"
    code, _, _ = run("--report", str(MOCK), "--markdown", str(out_md), "--json")
    assert code == 1
    text = out_md.read_text()
    assert "> **Fixture report:** hand-authored, not analysis." in text
    assert "| 1 | `6d7b64f593559025` | PERSISTENT | 7 | `tests/fixtures/mock_fifo_wrap.sv:37-38` |" in text
    assert "| timeout | 2 | Analysis timed out |" in text
    assert "Suggested assertions are candidates, not validated." in text
    assert "http" not in text


def test_same_register_causes_are_linked_by_rank_and_never_merged(tmp_path: Path) -> None:
    """Spec §18.3.6: the text and the PR comment show the link both ways."""
    path = saved(tmp_path, same_register_split())
    code, out, _ = run("--report", str(path), "--color", "never")
    assert code == 1
    assert "collapsed into 3 root cause(s)" in out  # shown apart, not merged
    blocks = out.split("\n#")
    one = next(b for b in blocks if b.startswith("1 cause 1"))
    two = next(b for b in blocks if b.startswith("2 cause 2"))
    three = next(b for b in blocks if b.startswith("3 cause 3"))
    note = "(not merged: one bug ranked at different lines in different runs, or more than one bug in that register)"
    assert f"same register as #3  {note}" in one
    assert f"same register as #1  {note}" in three
    assert "same register" not in two

    text = cluster_cli.render_markdown(same_register_split())
    rows = {line.split(" | ")[0]: line for line in text.splitlines() if line.startswith("| ") and " | `" in line}
    assert "cause 1 (top.sv:1) (same register as #3)" in rows["| 1"]
    assert "cause 3 (top.sv:3) (same register as #1)" in rows["| 3"]
    assert "same register" not in rows["| 2"]
    assert rows["| 1"].count(" | ") == 6  # still seven columns
    assert 'Root causes marked "same register" drive one register and are shown apart, not merged:' in text


def test_no_same_register_note_without_links() -> None:
    plain = report([root_cause(1), root_cause(2)], scanned=2)
    assert "same register" not in cluster_cli.render_text(plain, color=False)
    assert "same register" not in cluster_cli.render_markdown(plain)


def test_markdown_stays_under_the_limit_and_says_what_it_dropped() -> None:
    long_label = "x" * 300
    big = report([root_cause(i, runs=1, drift=DriftStatus.NEW, label=f"{long_label} {i}") for i in range(1, 121)],
                 scanned=500)
    text = cluster_cli.render_markdown(big)
    assert len(text.encode("utf-8")) <= cluster_cli.MARKDOWN_LIMIT
    shown = text.count("| NEW |")
    assert 0 < shown < 120
    assert f"_{120 - shown} more root cause(s) not shown; see the full report._" in text
    assert "120 failing run(s) of 500 scanned collapsed into 120 root cause(s)." in text


def test_markdown_cells_cannot_break_the_table_or_link_out() -> None:
    hostile = report([root_cause(1, label="a | b\nc https://example.com/x")], scanned=1)
    text = cluster_cli.render_markdown(hostile)
    row = next(line for line in text.splitlines() if line.startswith("| 1 |"))
    assert row.count(" | ") == 6  # seven columns, the label's pipe escaped
    assert "a \\| b c https:&#47;&#47;example.com/x" in row
    assert "https://" not in text


def test_markdown_write_failure_is_exit_2(tmp_path: Path) -> None:
    code, _, err = run("--report", str(MOCK), "--markdown", str(tmp_path / "no" / "such" / "dir.md"))
    assert code == 2 and "cannot write" in err


# -- the cluster store -----------------------------------------------------


def test_a_built_report_is_stored_as_its_branchs_latest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    built = report([root_cause(3, runs=2)], scanned=5).model_copy(update={"branch": "feature/x"})
    monkeypatch.setattr(cluster_cli, "report_builder", lambda: lambda artifacts, options: built)
    state = tmp_path / "state"
    code, out, err = run(str(tmp_path), "--state-dir", str(state), "--json")
    assert code == 1 and not err and ClusterReport.model_validate_json(out) == built
    stored = load_latest(state, "feature/x")
    assert stored is not None and stored.report == built and stored.artifacts_root == tmp_path.resolve()
    assert load_latest(state, None) is None  # another branch's latest is untouched
    assert run(str(tmp_path))[0] == 1
    assert load_latest(Path(".waveroot"), "feature/x") is not None  # the default state directory


def test_a_report_that_cannot_be_stored_is_still_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    built = report([root_cause(3, runs=2)], scanned=5)
    monkeypatch.setattr(cluster_cli, "report_builder", lambda: lambda artifacts, options: built)
    blocked = tmp_path / "state"
    blocked.write_text("a file, not a directory")
    code, out, err = run(str(tmp_path), "--state-dir", str(blocked), "--json")
    assert code == 1 and ClusterReport.model_validate_json(out) == built  # §18.5.5: still the report's code
    assert "warning: the report was not stored for waveroot serve" in err


def test_rendering_a_saved_report_stores_nothing() -> None:
    assert run("--report", str(MOCK), "--json")[0] == 1
    assert not Path(".waveroot").exists()
    code, _, err = run("--report", str(MOCK), "--state-dir", "s")
    assert code == 2 and "--state-dir apply only when clustering ARTIFACTS" in err


def test_config_reaches_the_real_batch(tmp_path: Path) -> None:
    """Part 2 itself, not a stand-in: an unreadable --config, or one without
    log_runs, makes the batch unusable (exit 2) and says which file."""
    missing = tmp_path / "missing.yml"
    code, out, err = run(str(tmp_path), "--config", str(missing), "--color", "never")
    assert code == 2 and not out and f"cannot use config {missing}" in err
    bare = tmp_path / "bare.waveroot.yml"
    bare.write_text("version: 1\n")
    code, out, err = run(str(tmp_path), "--config", str(bare), "--color", "never")
    assert code == 2 and not out and f"config {bare} declares no log_runs" in err


LOG_FIXTURES = Path(__file__).parents[1] / "fixtures" / "log_anchor"
LOG_CONFIG = """version: 1
log_parser:
  time_unit: 1ps
log_runs:
  simulator: verilator
  clock: tb.clk
  reset: tb.rst_n
  reset_active: 0
  include_dirs: [rtl]
  defines: [CASE_SVA_LABEL]
"""


def test_simulator_logs_are_clustered_only_with_config(tmp_path: Path) -> None:
    """End to end through the real batch, log parser and Track B: run
    directories holding a real Verilator log and trace (tests/fixtures/log_anchor)
    are artifacts only with --config, and reach Track B with --trace-scope."""
    shutil.copytree(LOG_FIXTURES / "rtl", tmp_path / "rtl")
    cfg = tmp_path / "regression.yml"
    cfg.write_text(LOG_CONFIG)
    artifacts = tmp_path / "artifacts"
    for name in ("seed1", "seed2"):
        run_dir = artifacts / "runs" / name
        run_dir.mkdir(parents=True)
        shutil.copy(LOG_FIXTURES / "real" / "verilator_case_sva_label_continue.log", run_dir / "sim.log")
        shutil.copy(LOG_FIXTURES / "real" / "verilator_case_sva_label_continue.vcd", run_dir / "dump.vcd")
    common = (str(artifacts), "--rtl", str(tmp_path / "rtl" / "fifo_chk.sv"), "--top", "tb",
              "--db", str(tmp_path / "history.db"), "--state-dir", str(tmp_path / "state"), "--json")

    code, out, err = run(*common)
    assert code == 2 and not out and "no artifacts found" in err  # never looked up implicitly

    code, out, err = run(*common, "--trace-scope", "tb", "--config", str(cfg))
    assert code == 1, err
    report = ClusterReport.model_validate_json(out)
    assert (report.scanned_artifacts, report.total_artifacts) == (2, 2)
    members = [m for c in report.clusters for m in c.members]
    assert sorted(m.test_name for m in members) == ["runs/seed1", "runs/seed2"]
    # Without --trace-scope the log is refused as input; with it Track B ran on the
    # log's own trace (the default does not localize a truncated slice).
    assert all("--trace-scope" not in (m.detail or "") for m in members)
    assert all("slice truncated" in (m.detail or "") for m in members)

    code, out, err = run(*common, "--config", str(cfg))
    assert code == 1, err
    details = [m.detail or "" for c in ClusterReport.model_validate_json(out).clusters for m in c.members]
    assert details and all("--trace-scope" in d for d in details)


def test_p2t2_options_match_part_2_build_options() -> None:
    """Every field forwarded by cluster_cli.BuildOptions is accepted by Part 2."""
    from src.cluster.batch import as_build_options
    from src.cluster.options import BuildOptions as Part2Options

    cli_opts = cluster_cli.BuildOptions(
        (Path("rtl"),), "tb", 2, Path("h.db"), "abc1234", "main",
        rtl_root=Path("root"), trace_scope="tb.dut", unnamed_root="TOP",
        trace_timeout_s=90.0, case_dirs=(Path("cases"),),
        localize_truncated=True, fuzzy_threshold=None, merge_same_driver=True,
        history_without_source=True, lookback_runs=7, config=Path("ci.yml"),
    )
    converted = as_build_options(cli_opts)
    assert isinstance(converted, Part2Options)
    assert converted == Part2Options(
        (Path("rtl"),), "tb", 2, Path("h.db"), "abc1234", "main",
        rtl_root=Path("root"), trace_scope="tb.dut", unnamed_root="TOP",
        trace_timeout_s=90.0, case_dirs=(Path("cases"),),
        localize_truncated=True, fuzzy_threshold=None, merge_same_driver=True,
        history_without_source=True, lookback_runs=7, config=Path("ci.yml"),
    )
