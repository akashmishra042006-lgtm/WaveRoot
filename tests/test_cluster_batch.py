"""Phase 3 Part 2: discovery, the batch runner and the history store (spec §18).

Run records are built around Part 1's committed **real** Track B reports
(``tests/fixtures/cluster/real``, signed against ``benchmarks/<case>``). Anchor
captures use a mocked resolver: these tests cover the batch's handling of
outcomes, not Track C's resolver or Track B. No test here runs a simulator.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

import pytest

from src.app.anchor import AnchorInputError, AnchorOutcome, Evidence
from src.app.service import EXIT_CODES, RECORD_NAME, RECORD_VERSION
from src.cluster import batch
from src.cluster.batch import build_cluster_report
from src.cluster.contracts import ClusterMember, ClusterReport, DriftStatus, MemberStatus, SignatureKind
from src.cluster.discovery import ArtifactKind, contract_path, discover
from src.cluster.options import BatchUnusableError, BuildOptions, HistoryStoreError
from src.cluster.store import HistoryStore
from src.contracts import AnalysisStatus, CausalReport

REPO = Path(__file__).resolve().parents[1]
REAL = REPO / "tests" / "fixtures" / "cluster" / "real"
BENCH = REPO / "benchmarks"
CREATED = "2026-12-08T12:00:00Z"
SHA1, SHA2, SHA3, SHA4 = "a" * 7, "b" * 7, "c" * 7, "d" * 7


def real_names(case: str | None = None) -> list[str]:
    return sorted(p.stem for p in REAL.glob("*.json") if case is None or p.stem.startswith(case))


def causal(name: str) -> dict[str, object]:
    data = json.loads((REAL / f"{name}.json").read_text(encoding="utf-8"))
    return dict(data["causal"])


def record(
    name: str,
    *,
    status: str = "fail",
    with_causal: bool = True,
    run_status: str = "ok",
    diagnostics: tuple[dict[str, str], ...] = (),
    prefix: str = "",
) -> dict[str, object]:
    case_id, schedule = name.split("__")
    report: dict[str, object] | None = causal(name) if with_causal else None
    if report is not None and prefix:
        report = json.loads(json.dumps(report))
        assert report is not None
        for node in report["nodes"]:  # type: ignore[attr-defined]
            node["signal_path"] = prefix + node["signal_path"]
        for key in ("signal_path", "clock_path"):
            report["failure"][key] = prefix + report["failure"][key]  # type: ignore[index]
    return {
        "record": RECORD_NAME,
        "record_version": RECORD_VERSION,
        "status": status,
        "exit_code": EXIT_CODES[AnalysisStatus(status)],
        "case_id": case_id,
        "variant": "mutant",
        "schedule": schedule,
        "fixture_mode": False,
        "comparison_adapter": {"name": "waveform_comparison", "kind": "analysis"},
        "causal_adapter": {"name": "track_b_causal", "kind": "analysis"},
        "primary_mode": None,
        "comparisons": {},
        "causal": report,
        "diagnostics": list(diagnostics),
        "run": {
            "status": run_status, "message": f"run {run_status}", "simulator": "verilator", "tool_version": None,
            "run_dir": None, "steps": [], "inputs_sha256": {}, "trace": None, "trace_sha256": None,
            "trace_scope_prefix": prefix,
        },
    }


def write(root: Path, rel: str, data: object) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(data, indent=2) + "\n").encode())
    return path


def put(root: Path, name: str, **kwargs: object) -> Path:
    case_id, schedule = name.split("__")
    return write(root, f"runs/{case_id}/{schedule}/mutant/report.json", record(name, **kwargs))  # type: ignore[arg-type]


def opts(**kwargs: object) -> BuildOptions:
    base: dict[str, object] = {"case_dirs": (BENCH,), "run_id": "run-1", "created_at_utc": CREATED}
    base.update(kwargs)
    return BuildOptions(**base)  # type: ignore[arg-type]


def members(report: ClusterReport) -> dict[str, ClusterMember]:
    return {m.test_name: m for c in report.clusters for m in c.members}


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------


def test_discovery_classifies_scans_passing_and_ignores_the_rest(tmp_path: Path) -> None:
    put(tmp_path, "case_02_axi_skid__directed")
    put(tmp_path, "case_02_axi_skid__held_out_01", status="pass", with_causal=False)
    write(tmp_path, "saved/fail.json", causal("case_03_mac_overflow__directed"))
    invalid = causal("case_04_alu_xprop__directed") | {"suspects": "not a list"}
    write(tmp_path, "saved/invalid.json", invalid)
    write(tmp_path, "cases/case_02_axi_skid/manifest.json", {"case_id": "x"})  # not an artifact
    write(tmp_path, "regress/.waveroot/runs/r1/anchors/t_fails.json", {"test_name": "t_fails", "source": "cocotb_hook"})
    write(tmp_path, "regress/.waveroot/runs/r1/anchors/contexts/t_fails.json", {"sidecar": True})
    write(tmp_path, ".waveroot/cluster/reports/old/x.json", causal("case_02_axi_skid__directed"))  # our output
    write(tmp_path, ".git/report.json", record("case_02_axi_skid__directed"))  # hidden

    found = discover(tmp_path)
    kinds = {a.rel_path: (a.kind, a.failing) for a in found.artifacts}
    assert kinds == {
        "runs/case_02_axi_skid/directed/mutant/report.json": (ArtifactKind.RUN_RECORD, True),
        "runs/case_02_axi_skid/held_out_01/mutant/report.json": (ArtifactKind.RUN_RECORD, False),
        "saved/fail.json": (ArtifactKind.CAUSAL_REPORT, True),
        "saved/invalid.json": (ArtifactKind.CAUSAL_REPORT, True),
        "regress/.waveroot/runs/r1/anchors/t_fails.json": (ArtifactKind.ANCHOR, True),
    }
    assert found.scanned == 5 and len(found.failing) == 4
    assert {a.rel_path: a.problem for a in found.artifacts}["saved/invalid.json"] == "INVALID_REPORT"
    assert found.ignored == ("cases/case_02_axi_skid/manifest.json",)
    names = {a.test_name for a in found.artifacts}
    assert {"case_02_axi_skid/directed/mutant", "t_fails"} <= names


def test_discovery_keeps_one_of_byte_identical_copies(tmp_path: Path) -> None:
    first = put(tmp_path, "case_02_axi_skid__directed")
    copy = tmp_path / "copy" / "report.json"
    copy.parent.mkdir()
    copy.write_bytes(first.read_bytes())
    found = discover(tmp_path)
    assert [a.rel_path for a in found.artifacts] == ["copy/report.json"]
    assert found.duplicates == (("runs/case_02_axi_skid/directed/mutant/report.json", "copy/report.json"),)


def test_contract_path_encodes_what_the_contract_rejects() -> None:
    assert contract_path("a/b:c\\d%e.json") == "a/b%3Ac%5Cd%25e.json"


# --------------------------------------------------------------------------
# Batch: isolation, fallback buckets, unusable batches
# --------------------------------------------------------------------------


def test_bad_artifacts_become_fallback_members_and_never_abort_the_batch(tmp_path: Path) -> None:
    for name in real_names("case_02_axi_skid")[:3]:
        put(tmp_path, name)
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "report.json").write_bytes(b"")  # 0-byte artifact
    put(tmp_path, "case_03_mac_overflow__directed", run_status="build_failed", with_causal=False, status="error")
    put(tmp_path, "case_03_mac_overflow__held_out_03", run_status="timeout", with_causal=False, status="error")
    put(tmp_path, "case_03_mac_overflow__held_out_04", with_causal=False,
        diagnostics=({"code": "CAUSAL_TIMEOUT", "message": "stopped at 60 s"},))
    put(tmp_path, "case_04_alu_xprop__directed", with_causal=False,
        diagnostics=({"code": "CAUSAL_FAILED", "message": "boom"},))

    report = build_cluster_report(tmp_path, opts())
    assert report.scanned_artifacts == report.total_artifacts == 8
    by_name = members(report)
    broken = by_name["broken"]
    assert broken.status is MemberStatus.UNLOCALIZED and "0 bytes" in (broken.detail or "")
    assert by_name["case_03_mac_overflow/directed/mutant"].status is MemberStatus.COMPILE_ERROR
    assert by_name["case_03_mac_overflow/held_out_03/mutant"].status is MemberStatus.TIMEOUT
    assert by_name["case_03_mac_overflow/held_out_04/mutant"].status is MemberStatus.TIMEOUT
    keys = {c.signature.fallback_key for c in report.clusters if c.signature.kind is not SignatureKind.ROOT_CAUSE}
    assert keys == {"discovery:UNREADABLE", "record:build_failed", "simulation", "causal", "record:fail:CAUSAL_FAILED"}
    roots = [c for c in report.clusters if c.signature.kind is SignatureKind.ROOT_CAUSE]
    assert len(roots) == 1 and roots[0].blast_radius == 3
    assert (report.localized_count, report.compile_error_count, report.timeout_count) == (3, 1, 2)


def test_unusable_batches_raise(tmp_path: Path) -> None:
    with pytest.raises(BatchUnusableError, match="does not exist"):
        build_cluster_report(tmp_path / "missing", opts())
    with pytest.raises(BatchUnusableError, match="no artifacts"):
        build_cluster_report(tmp_path, opts())
    put(tmp_path, "case_02_axi_skid__directed")
    with pytest.raises(BatchUnusableError, match="commit SHA"):
        build_cluster_report(tmp_path, opts(commit_sha="not-a-sha"))


def test_passing_only_regression_is_scanned_with_no_members(tmp_path: Path) -> None:
    put(tmp_path, "case_02_axi_skid__directed", status="pass", with_causal=False)
    report = build_cluster_report(tmp_path, opts())
    assert (report.scanned_artifacts, report.total_artifacts, report.clusters) == (1, 0, ())


def test_unknown_case_is_unlocalized_not_guessed(tmp_path: Path) -> None:
    put(tmp_path, "case_02_axi_skid__directed")
    report = build_cluster_report(tmp_path, opts(case_dirs=()))
    (cluster,) = report.clusters
    assert cluster.signature.fallback_key == "record:CASE_NOT_FOUND"


def test_internal_error_is_isolated_to_its_artifact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    put(tmp_path, "case_02_axi_skid__directed")
    put(tmp_path, "case_02_axi_skid__held_out_01")
    real = batch._sign_run_record

    def flaky(artifact: batch.Artifact, ctx: batch._Context) -> batch.SignedArtifact:
        if "held_out_01" in artifact.rel_path:
            raise RuntimeError("bug in a signer")
        return real(artifact, ctx)

    monkeypatch.setitem(batch._SIGNERS, ArtifactKind.RUN_RECORD, flaky)
    report = build_cluster_report(tmp_path, opts())
    bad = members(report)["case_02_axi_skid/held_out_01/mutant"]
    assert bad.status is MemberStatus.UNLOCALIZED
    assert "RuntimeError: bug in a signer" in (bad.detail or "")
    assert report.localized_count == 1


# --------------------------------------------------------------------------
# Batch: real reports, scope, determinism
# --------------------------------------------------------------------------


def test_real_reports_cluster_without_mixing_cases(tmp_path: Path) -> None:
    names = real_names()
    for name in names:
        put(tmp_path, name)
    report = build_cluster_report(tmp_path, opts())
    assert report.scanned_artifacts == report.total_artifacts == len(names)
    for cluster in report.clusters:
        if cluster.signature.kind is SignatureKind.ROOT_CAUSE:
            cases = {m.test_name.split("/")[0] for m in cluster.members}
            assert len(cases) == 1, (cluster.signature.human_label, cases)
    assert sum(c.blast_radius for c in report.clusters) == len(names)


def test_verilator_top_prefix_signs_like_no_prefix(tmp_path: Path) -> None:
    """The scope comes from the record's own trace prefix (Verilator 5.020: ``TOP.``)."""
    plain, prefixed = tmp_path / "plain", tmp_path / "prefixed"
    put(plain, "case_02_axi_skid__directed")
    put(prefixed, "case_02_axi_skid__directed", prefix="TOP.")
    a = build_cluster_report(plain, opts())
    b = build_cluster_report(prefixed, opts())
    assert a.clusters[0].signature.kind is SignatureKind.ROOT_CAUSE
    assert a.clusters[0].signature.signature_id == b.clusters[0].signature.signature_id


def test_malformed_trace_prefix_is_a_fallback_not_a_guessed_scope(tmp_path: Path) -> None:
    """A prefix without its trailing dot would glue onto the top module name
    (``TOPtb``); Part 1's ``declared_trace_scope`` refuses it, and so does the batch."""
    put(tmp_path, "case_02_axi_skid__directed", prefix="TOP")
    (cluster,) = build_cluster_report(tmp_path, opts()).clusters
    assert cluster.signature.kind is SignatureKind.UNLOCALIZED
    assert cluster.signature.fallback_key == "record:NO_TRACE_SCOPE"
    assert cluster.members[0].detail and "invalid trace scope prefix" in cluster.members[0].detail


def test_workers_do_not_change_the_report(tmp_path: Path) -> None:
    for name in real_names():
        put(tmp_path, name)
    one = build_cluster_report(tmp_path, opts(workers=1)).model_dump_json()
    many = build_cluster_report(tmp_path, opts(workers=6)).model_dump_json()
    again = build_cluster_report(tmp_path, opts(workers=6)).model_dump_json()
    assert one == many == again


# --------------------------------------------------------------------------
# Anchors (mocked resolver)
# --------------------------------------------------------------------------


def _evidence(path: Path, test: str) -> Evidence:
    return Evidence(path=str(path), sha256="0" * 64, kind="raw_event", test_name=test,
                    waveform_path="dump.fst", failure_time_ps=55_000)


def test_anchor_outcomes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for test in ("t_report", "t_timeout", "t_refused", "t_bad"):
        write(tmp_path, f".waveroot/runs/r1/anchors/{test}.json", {"test_name": test})
    report = CausalReport.model_validate(causal("case_01_fifo_wrap__directed"))

    def resolver(path: Path, inputs: object) -> AnchorOutcome:
        test = path.stem
        ev = _evidence(path, test)
        if test == "t_report":
            return AnchorOutcome(AnalysisStatus.FAIL, ev, report.failure, report)
        if test == "t_timeout":
            return AnchorOutcome(AnalysisStatus.FAIL, ev, report.failure, None, (("CAUSAL_TIMEOUT", "stopped"),))
        if test == "t_refused":
            return AnchorOutcome(AnalysisStatus.INCONCLUSIVE, ev, None, None, (("NO_SAMPLE", "no edge"),))
        raise AnchorInputError("no valid context")

    monkeypatch.setattr(batch, "ANCHOR_RESOLVER", resolver)
    case = BENCH / "case_01_fifo_wrap"
    result = build_cluster_report(tmp_path, opts(rtl=(case / "rtl" / "mutant" / "fifo.sv",), rtl_root=case,
                                                 trace_scope="tb.dut", workers=3))
    by_name = members(result)
    assert by_name["t_report"].status is MemberStatus.LOCALIZED
    assert by_name["t_timeout"].status is MemberStatus.TIMEOUT
    assert by_name["t_timeout"].fail_time_ps == 55_000
    keys = {c.signature.fallback_key for c in result.clusters}
    assert {"causal", "anchor:inconclusive:NO_SAMPLE", "anchor:INVALID_INPUT"} <= keys
    root = next(c for c in result.clusters if c.signature.kind is SignatureKind.ROOT_CAUSE)
    path = root.representative_report_path
    assert path is not None and path.startswith(".waveroot/cluster/reports/run-1/")
    assert CausalReport.model_validate_json((tmp_path / path).read_text()) == report
    # The written report is under .waveroot/cluster/, so the next batch does not re-discover it.
    assert all(not a.rel_path.startswith(".waveroot/cluster/") for a in discover(tmp_path).artifacts)


# --------------------------------------------------------------------------
# History store and drift
# --------------------------------------------------------------------------


AXI = "case_02_axi_skid__directed"


def night(root: Path, db: Path, run: str, sha: str, *, fail: bool | None, branch: str | None = "main",
          **kwargs: object) -> ClusterReport:
    """One nightly regression: AXI fails, passes, or is not run (``fail=None``); a MAC test always passes."""
    target = root / run
    put(target, "case_03_mac_overflow__directed", status="pass", with_causal=False)
    if fail is True:
        put(target, AXI)
    elif fail is False:
        put(target, AXI, status="pass", with_causal=False)
    return build_cluster_report(target, opts(db=db, run_id=run, commit_sha=sha, branch=branch, **kwargs))


def test_new_then_persistent_then_resolved(tmp_path: Path) -> None:
    db = tmp_path / "history.db"
    first = night(tmp_path, db, "n1", SHA1, fail=True)
    assert first.clusters[0].drift_status is DriftStatus.NEW and first.clusters[0].first_seen_commit == SHA1
    second = night(tmp_path, db, "n2", SHA2, fail=True)
    assert second.clusters[0].drift_status is DriftStatus.PERSISTENT
    assert second.clusters[0].first_seen_commit == SHA1
    third = night(tmp_path, db, "n3", SHA3, fail=False)
    assert third.clusters == ()
    (gone,) = third.resolved
    assert gone.signature_id == first.clusters[0].signature.signature_id
    assert (gone.last_seen_commit, gone.last_blast_radius) == (SHA2, 1)
    assert gone.signature == first.clusters[0].signature  # source kept (§18.4.4 default)


def test_absent_is_not_resolved_and_comes_back_persistent(tmp_path: Path) -> None:
    db = tmp_path / "history.db"
    night(tmp_path, db, "n1", SHA1, fail=True)
    skipped = night(tmp_path, db, "n2", SHA2, fail=None)  # the AXI test was not run
    assert skipped.resolved == ()
    back = night(tmp_path, db, "n3", SHA3, fail=True)
    assert back.clusters[0].drift_status is DriftStatus.PERSISTENT


def test_flaky_needs_a_passing_gap(tmp_path: Path) -> None:
    db = tmp_path / "history.db"
    night(tmp_path, db, "n1", SHA1, fail=True)
    night(tmp_path, db, "n2", SHA2, fail=False)
    back = night(tmp_path, db, "n3", SHA3, fail=True)
    assert back.clusters[0].drift_status is DriftStatus.FLAKY
    assert back.clusters[0].first_seen_commit == SHA1


def test_lookback_window_and_branch_isolation(tmp_path: Path) -> None:
    db = tmp_path / "history.db"
    night(tmp_path, db, "n1", SHA1, fail=True, lookback_runs=2)
    night(tmp_path, db, "n2", SHA2, fail=False, lookback_runs=2)
    night(tmp_path, db, "n3", SHA3, fail=False, lookback_runs=2)
    late = night(tmp_path, db, "n4", SHA4, fail=True, lookback_runs=2)
    assert late.clusters[0].drift_status is DriftStatus.NEW
    other = night(tmp_path, db, "f1", SHA1, fail=True, branch="feature/x")
    assert other.clusters[0].drift_status is DriftStatus.NEW


def test_without_source_mode_is_recorded_and_never_mixed(tmp_path: Path) -> None:
    db = tmp_path / "history.db"
    night(tmp_path, db, "n1", SHA1, fail=True, history_without_source=True)
    gone = night(tmp_path, db, "n2", SHA2, fail=False, history_without_source=True).resolved
    assert len(gone) == 1 and gone[0].signature is None and gone[0].human_label
    connection = sqlite3.connect(db)
    try:
        assert connection.execute("SELECT COUNT(*) FROM signatures WHERE signature_json IS NOT NULL").fetchone() == (0,)
    finally:
        connection.close()
    with pytest.raises(HistoryStoreError, match="mix modes"):
        night(tmp_path, db, "n3", SHA3, fail=True)


def test_tampered_signature_row_is_refused(tmp_path: Path) -> None:
    db = tmp_path / "history.db"
    night(tmp_path, db, "n1", SHA1, fail=True)
    connection = sqlite3.connect(db)
    try:
        text = connection.execute("SELECT signature_json FROM signatures").fetchone()[0]
        data = json.loads(text)
        data["normalized_cone"]["statement_text"] += " tampered"  # identity changes, stored id does not
        connection.execute("UPDATE signatures SET signature_json = ?", (json.dumps(data),))
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(HistoryStoreError, match="does not validate|holds"):
        night(tmp_path, db, "n2", SHA2, fail=False)


def test_unusable_databases_are_history_store_errors(tmp_path: Path) -> None:
    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"this is not sqlite" * 100)
    with pytest.raises(HistoryStoreError):
        night(tmp_path, garbage, "n1", SHA1, fail=True)
    db = tmp_path / "history.db"
    night(tmp_path, db, "n1", SHA1, fail=True)
    with pytest.raises(HistoryStoreError, match="cannot record run"):
        night(tmp_path / "again", db, "n1", SHA1, fail=True)
    with HistoryStore.open(db) as store:
        assert store.run_count("main") == 1  # the duplicate recorded nothing


def test_concurrent_runs_share_one_database(tmp_path: Path) -> None:
    db = tmp_path / "history.db"
    runs = ("c1", "c2", "c3", "c4")
    for run in runs:
        put(tmp_path / run, AXI)
    start = threading.Barrier(len(runs))
    errors: list[BaseException] = []

    def go(run: str) -> None:
        start.wait()
        try:
            build_cluster_report(tmp_path / run, opts(db=db, run_id=run, commit_sha=SHA1, branch="main"))
        except BaseException as error:  # noqa: BLE001 - collected for the assertion
            errors.append(error)

    threads = [threading.Thread(target=go, args=(run,)) for run in runs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    with HistoryStore.open(db) as store:
        assert store.run_count("main") == len(runs)
    connection = sqlite3.connect(db)
    try:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    finally:
        connection.close()


def test_the_cli_options_object_is_accepted(tmp_path: Path) -> None:
    """``waveroot cluster`` (#94) passes its own six-field options dataclass."""
    from src.app.cluster_cli import BuildOptions as CliOptions

    put(tmp_path, AXI)
    report = build_cluster_report(tmp_path, CliOptions(workers=2, commit_sha=SHA1, branch="main"))
    assert (report.commit_sha, report.branch, report.scanned_artifacts) == (SHA1, "main", 1)
    # No case_dirs from the CLI yet (P2-T2): an unknown case is unlocalized, never a crash.
    assert report.clusters[0].signature.fallback_key == "record:CASE_NOT_FOUND"
    assert batch.as_build_options(opts()) == opts()
    with pytest.raises(TypeError, match="expected BuildOptions"):
        batch.as_build_options({"workers": 2})
