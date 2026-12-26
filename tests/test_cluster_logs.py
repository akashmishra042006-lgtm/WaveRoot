"""P2-T4: simulator log runs in a batch (Phase 3 gate G3, and G2b for logs).

The logs, traces and RTL are the real Verilator 5.032 captures in
``tests/fixtures/log_anchor`` (see its README). The real log parser, pyslang,
Track A's VCD provider and Track B run here. Only the clean log, the empty
and non-UTF-8 logs, and the 0-byte ``.fst`` are written by the tests.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from src.causal import elaboration
from src.app.anchor import AnalysisInputs
from src.app.log_anchor import LogInputs, resolve_log
from src.cluster import batch
from src.cluster.batch import build_cluster_report
from src.cluster.contracts import ClusterReport, MemberStatus, SignatureKind
from src.cluster.discovery import ArtifactKind, LogRuns, discover
from src.cluster.options import BatchUnusableError, BuildOptions
from src.hooks.cocotb_plugin import capture
from src.hooks.log_parser import LogConfigError, parse_config
from src.hooks.monitor_transport import write_monitor_context
from tests import test_cluster_elaborate as captured
from tests.test_monitor_resolver import context, evidence

FIXTURES = Path(__file__).parent / "fixtures" / "log_anchor"
REAL, RTL = FIXTURES / "real", FIXTURES / "rtl"
CONTINUE = "verilator_case_sva_label_continue"  # reaches $finish, so the trace covers the failure
CONFIG = """version: 1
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


def config(tmp_path: Path, text: str = CONFIG) -> Path:
    """The config beside a copy of the fixture RTL, so ``include_dirs`` is relative to it."""
    shutil.copytree(RTL, tmp_path / "rtl", dirs_exist_ok=True)
    path = tmp_path / "regression.yml"
    path.write_text(text)
    return path


def log_run(root: Path, name: str, log: str = CONTINUE, *, trace: str | None = "vcd") -> Path:
    directory = root / "runs" / name
    directory.mkdir(parents=True)
    shutil.copy(REAL / f"{log}.log", directory / "sim.log")
    if trace == "vcd":
        shutil.copy(REAL / f"{log}.vcd", directory / "dump.vcd")
    elif trace == "empty_fst":
        (directory / "dump.fst").write_bytes(b"")
    return directory


def opts(cfg: Path, **kwargs: object) -> BuildOptions:
    base: dict[str, object] = {
        "rtl": (cfg.parent / "rtl" / "fifo_chk.sv",), "top": "tb", "trace_scope": "tb", "config": cfg,
        "trace_timeout_s": 120.0, "run_id": "run-1", "created_at_utc": "2026-12-10T00:00:00Z",
    }
    base.update(kwargs)
    return BuildOptions(**base)  # type: ignore[arg-type]


def by_test(report: ClusterReport) -> dict[str, tuple[MemberStatus, str | None]]:
    return {m.test_name: (m.status, c.signature.fallback_key) for c in report.clusters for m in c.members}


@pytest.fixture
def elaborations(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Every Track B elaboration (``compile_design``: the design graph and the
    assertion index both start from it), in process, with its defines.

    As in ``tests/test_cluster_elaborate.py``, the batch's children are run
    in this process so a counter sees them; the code paths are the same.
    """
    calls: list[str] = []
    real = elaboration.compile_design

    def counting(files, **kwargs):  # type: ignore[no-untyped-def]
        calls.append(",".join(kwargs.get("defines", ())))
        return real(files, **kwargs)

    monkeypatch.setattr(elaboration, "compile_design", counting)
    build, resolve, anchor = batch.build_shared_graph, batch.LOG_RESOLVER, batch.ANCHOR_RESOLVER
    monkeypatch.setattr(batch, "build_shared_graph", lambda *a, **k: build(*a, **{**k, "timeout_s": None}))
    monkeypatch.setattr(batch, "LOG_RESOLVER",
                        lambda li, inputs: resolve(li, replace(inputs, causal_timeout_s=None)))
    monkeypatch.setattr(batch, "ANCHOR_RESOLVER",
                        lambda path, inputs: anchor(path, replace(inputs, causal_timeout_s=None)))
    yield calls


def test_one_broken_trace_and_one_failed_build_leave_the_other_22_alone(tmp_path: Path) -> None:
    """Gate G3: a 0-byte .fst and a compile-error log in a 24-failure batch."""
    cfg = config(tmp_path)
    root = tmp_path / "artifacts"
    for n in range(22):
        log_run(root, f"t{n:02d}")
    log_run(root, "build", "verilator_case_compile_error", trace=None)
    log_run(root, "fst", trace="empty_fst")
    report = build_cluster_report(root, opts(cfg, workers=4, localize_truncated=True))

    assert (report.scanned_artifacts, report.total_artifacts) == (24, 24)
    members = by_test(report)
    assert members.pop("runs/build") == (MemberStatus.COMPILE_ERROR, "log:build_failed")
    assert members.pop("runs/fst") == (MemberStatus.UNLOCALIZED, "log:INVALID_INPUT")
    # The other 22 were resolved from their logs and analyzed by Track B: one root cause.
    assert set(members.values()) == {(MemberStatus.LOCALIZED, None)} and len(members) == 22
    (cause,) = (c for c in report.clusters if c.signature.kind is SignatureKind.ROOT_CAUSE)
    assert cause.signature.normalized_cone is not None
    assert cause.signature.normalized_cone.rtl_file == "fifo_chk.sv"
    fst = next(m for c in report.clusters for m in c.members if m.test_name == "runs/fst")
    assert "cannot load waveform" in (fst.detail or "")


def test_a_log_batch_elaborates_and_indexes_the_design_once(tmp_path: Path, elaborations: list[str]) -> None:
    cfg = config(tmp_path)
    root = tmp_path / "artifacts"
    for n in range(6):
        log_run(root, f"t{n}")
    report = build_cluster_report(root, opts(cfg, workers=3))
    # Gate G2b: one elaboration of (rtl_files, defines, top) for the whole batch,
    # serving both the assertion index and the design graph.
    assert elaborations == ["CASE_SVA_LABEL"]
    assert len(by_test(report)) == 6


def test_a_failed_index_is_reported_for_every_log_without_repeating_it(
    tmp_path: Path, elaborations: list[str]
) -> None:
    cfg = config(tmp_path)
    root = tmp_path / "artifacts"
    for n in range(3):
        log_run(root, f"t{n}")
    report = build_cluster_report(root, opts(cfg, top="nosuch"))  # the RTL cannot be elaborated
    assert elaborations == ["CASE_SVA_LABEL"]  # tried once; nothing else is elaborated
    (cluster,) = report.clusters
    assert cluster.signature.fallback_key == "log:INVALID_INPUT" and len(cluster.members) == 3
    assert all("cannot index the RTL" in (m.detail or "") for m in cluster.members)



def test_the_configured_defines_reach_track_b_as_well_as_the_index(tmp_path: Path) -> None:
    """Dev 1's case on #120: the RTL needs a define declared only in ``log_runs.defines``."""
    cfg = config(tmp_path, CONFIG.replace("[CASE_SVA_LABEL]", "[CASE_SVA_LABEL, REQUIRED_DEPTH=4]"))
    rtl = tmp_path / "rtl" / "fifo_chk.sv"
    text = rtl.read_text()
    rtl.write_text(text.replace("parameter int DEPTH = 4", "parameter int DEPTH = `REQUIRED_DEPTH", 1))  # same lines
    root = tmp_path / "artifacts"
    for n in range(2):
        log_run(root, f"t{n}")
    report = build_cluster_report(root, opts(cfg, localize_truncated=True))
    assert set(by_test(report).values()) == {(MemberStatus.LOCALIZED, None)}

    # One log on its own, as ``waveroot explain --log`` runs it: Track B gets the defines too.
    run = root / "runs" / "t0"
    li = LogInputs(log=run / "sim.log", wave=run / "dump.vcd", simulator="verilator", clock_path="tb.clk",
                   reset_path="tb.rst_n", reset_active="0", config=cfg, include_dirs=(tmp_path / "rtl",),
                   defines=("CASE_SVA_LABEL", "REQUIRED_DEPTH=4"))
    outcome = resolve_log(li, AnalysisInputs(rtl=(rtl,), trace_scope="tb", top="tb"))
    assert outcome.report is not None, outcome.diagnostics


def test_a_capture_is_analyzed_under_the_log_configs_settings(tmp_path: Path) -> None:
    """Dev 1's case on #120: a config with an unused define, and no logs at all,
    must not change what a capture reports."""
    root = tmp_path / "artifacts"
    captured.captures(root, 1)
    source = captured.rtl(tmp_path)
    alone = build_cluster_report(root, captured.opts(source))
    cfg = tmp_path / "regression.yml"
    cfg.write_text(CONFIG.replace("  include_dirs: [rtl]\n", "").replace("[CASE_SVA_LABEL]", "[UNUSED=1]"))
    configured = build_cluster_report(root, captured.opts(source, config=cfg))
    (cluster,) = alone.clusters
    assert cluster.signature.kind is SignatureKind.ROOT_CAUSE
    assert configured.clusters == alone.clusters


def fifo_capture(root: Path) -> None:
    """A cocotb monitor capture of the fixture's real trace: ``count`` is 4 at the 65 ns edge."""
    directory = root / "cocotb"
    directory.mkdir(parents=True)
    wave = directory / "dump.vcd"
    shutil.copy(REAL / f"{CONTINUE}.vcd", wave)
    check: dict[str, object] = {
        "signal_hint": "dut.count", "sample_time_ps": "60000", "edge_time_ps": "65000",
        "expected": {"width": 3, "bits": "011"}, "actual": {"width": 3, "bits": "100"},
    }
    path = capture.write_event(evidence(check, waveform_path=str(wave), sim_time_ps="67000"), directory / "anchors")
    write_monitor_context(path, context(signal_hint="dut.count", signal_path="tb.dut.count",
                                        clock_path="tb.clk", reset_path="tb.rst_n"))


def test_logs_and_captures_share_one_compilation(tmp_path: Path, elaborations: list[str]) -> None:
    cfg = config(tmp_path)
    (tmp_path / "only").mkdir()
    fifo_capture(tmp_path / "only")
    alone = build_cluster_report(tmp_path / "only", opts(cfg, config=None, localize_truncated=True))
    logs = tmp_path / "logs"
    for n in range(2):
        log_run(logs, f"t{n}")
    logs_alone = build_cluster_report(logs, opts(cfg, localize_truncated=True))
    elaborations.clear()

    root = tmp_path / "mixed"
    shutil.copytree(logs, root, ignore=shutil.ignore_patterns(".waveroot"))
    fifo_capture(root)
    mixed = build_cluster_report(root, opts(cfg, localize_truncated=True, workers=3))
    assert elaborations == ["CASE_SVA_LABEL"]  # gate G2b holds for the mixed batch
    assert set(by_test(mixed).values()) == {(MemberStatus.LOCALIZED, None)} and len(by_test(mixed)) == 3

    def signatures(report: ClusterReport) -> dict[str, str]:
        return {m.test_name: c.signature.signature_id for c in report.clusters for m in c.members}

    assert signatures(mixed) == {**signatures(logs_alone), **signatures(alone)}


def test_a_compilation_over_the_limit_stops_every_log_once(tmp_path: Path) -> None:
    """Dev 1's case on #120: indexing runs in the killable child and its timeout is kept."""
    cfg = config(tmp_path)
    root = tmp_path / "artifacts"
    for n in range(3):
        log_run(root, f"t{n}")
    # Far below an interpreter's start-up time, so the limit always fires.
    report = build_cluster_report(root, opts(cfg, trace_timeout_s=0.001, workers=3))
    (cluster,) = report.clusters
    assert {m.status for m in cluster.members} == {MemberStatus.TIMEOUT} and len(cluster.members) == 3
    assert all("exceeded" in (m.detail or "") for m in cluster.members)


def test_a_trace_linked_from_outside_the_artifacts_is_never_read(tmp_path: Path) -> None:
    """Dev 1's case on #120: discovery's boundary applies to the trace a log run picks."""
    cfg = config(tmp_path)
    root = tmp_path / "artifacts"
    run = log_run(root, "t0", trace=None)
    outside = tmp_path / "elsewhere.vcd"
    shutil.copy(REAL / f"{CONTINUE}.vcd", outside)
    try:
        (run / "dump.vcd").symlink_to(outside)
    except OSError:
        pytest.skip("this platform cannot create symbolic links")
    report = build_cluster_report(root, opts(cfg))
    assert by_test(report) == {"runs/t0": (MemberStatus.UNLOCALIZED, "log:WAVEFORM_OUTSIDE_ROOT")}
    (member,) = report.clusters[0].members
    assert "dump.vcd resolves outside the artifacts directory" in (member.detail or "")

def test_a_log_without_failures_is_scanned_but_never_clears_a_failure(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    root = tmp_path / "artifacts"
    run = log_run(root, "t0")
    db = tmp_path / "history.db"
    first = build_cluster_report(root, opts(cfg, db=db, commit_sha="a" * 7, localize_truncated=True))
    assert first.total_artifacts == 1

    (run / "sim.log").write_text("- V e r i l a t i o n   R e p o r t\n- Verilator: $finish at 100ns\n")
    found = discover(root, LogRuns("sim.log", "verilator"))
    (clean,) = found.artifacts
    assert (clean.kind, clean.failing, clean.verdict) == (ArtifactKind.SIM_LOG, False, False)
    assert found.passing == ()  # not a pass for drift
    second = build_cluster_report(root, opts(cfg, db=db, commit_sha="b" * 7, run_id="run-2",
                                             localize_truncated=True))
    assert (second.scanned_artifacts, second.total_artifacts) == (1, 0)
    assert second.resolved == ()  # a log that died early also reports nothing


@pytest.mark.parametrize("content", [b"", b"\xff\xfe not utf-8\n"])
def test_an_empty_or_undecodable_log_is_an_unreadable_failure(tmp_path: Path, content: bytes) -> None:
    run = tmp_path / "runs" / "t0"
    run.mkdir(parents=True)
    (run / "sim.log").write_bytes(content)
    (artifact,) = discover(tmp_path, LogRuns("sim.log", "verilator")).artifacts
    assert (artifact.failing, artifact.problem, artifact.test_name) == (True, "UNREADABLE", "runs/t0")


def test_a_log_beside_a_run_record_belongs_to_the_record(tmp_path: Path) -> None:
    run = log_run(tmp_path, "t0")
    (run / "report.json").write_text("{}")
    found = discover(tmp_path, LogRuns("sim.log", "verilator"))
    assert [a.kind for a in found.artifacts] == [ArtifactKind.RUN_RECORD]
    assert found.ignored == ("runs/t0/sim.log",)


def test_logs_are_artifacts_only_with_an_explicit_config(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    log_run(root, "t0")
    assert discover(root).artifacts == ()  # never looked up implicitly
    with pytest.raises(BatchUnusableError, match="no artifacts found"):
        build_cluster_report(root, BuildOptions(run_id="r", created_at_utc="2026-12-10T00:00:00Z"))
    bare = tmp_path / "bare.yml"
    bare.write_text("version: 1\n")
    with pytest.raises(BatchUnusableError, match="declares no log_runs"):
        build_cluster_report(root, opts(bare))
    broken = tmp_path / "broken.yml"
    broken.write_text("version: 1\nlog_runs: {simulator: modelsim}\n")
    with pytest.raises(BatchUnusableError, match="cannot use config"):
        build_cluster_report(root, opts(broken))


def with_field(key: str, value: str | None) -> str:
    """CONFIG with ``log_runs.<key>`` set to ``value`` (or removed, for ``None``)."""
    lines = [line for line in CONFIG.splitlines() if not line.startswith(f"  {key}:")]
    if value is not None:
        lines.append(f"  {key}: {value}")
    return "\n".join(lines) + "\n"


def test_the_log_runs_section_is_declared_never_guessed() -> None:
    runs = parse_config(CONFIG).log_runs
    assert runs is not None
    assert (runs.log_file, runs.reset_active, runs.phase) == ("sim.log", "0", "before")  # YAML 0 is the level "0"
    for key, value in [("log_file", "../sim.log"), ("log_file", "sim.txt"), ("reset_active", "2"),
                       ("simulator", "vcs"), ("clock", None), ("reset", None), ("reset_active", None)]:
        with pytest.raises(LogConfigError):  # nothing the log does not say is inferred
            parse_config(with_field(key, value))


def test_the_config_is_part_of_the_default_run_id(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    root = tmp_path / "artifacts"
    log_run(root, "t0", "verilator_case_compile_error", trace=None)  # no analysis needed
    first = build_cluster_report(root, opts(cfg, run_id=None))
    cfg.write_text(CONFIG.replace("[CASE_SVA_LABEL]", "[CASE_OTHER]"))
    second = build_cluster_report(root, opts(cfg, run_id=None))
    assert first.run_id != second.run_id
