"""Phase 3 Part 2: discovery, the batch runner and the history store (spec §18).

Run records are built around Part 1's committed **real** Track B reports
(``tests/fixtures/cluster/real``, signed against ``benchmarks/<case>``). Anchor
captures use a mocked resolver: these tests cover the batch's handling of
outcomes, not Track C's resolver or Track B. No test here runs a simulator.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from src.app.anchor import AnchorInputError, AnchorOutcome, Evidence
from src.app.service import EXIT_CODES, RECORD_NAME, RECORD_VERSION
from src.cluster import batch
from src.cluster.batch import build_cluster_report
from src.cluster.contracts import ClusterMember, ClusterReport, DriftStatus, MemberStatus, SignatureKind
from src.cluster import discovery, store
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
    write(tmp_path, ".waveroot/clusters/reports/old/x.json", causal("case_02_axi_skid__directed"))  # our output
    write(tmp_path, ".waveroot/clusters/latest-main.json", {"run_id": "x"})  # Track C's store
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
    assert {"runs/case_02_axi_skid/directed/mutant", "t_fails"} <= names


def test_duplicates_are_one_file_or_one_test_never_two_tests(tmp_path: Path) -> None:
    """Same file (hard link) or same bytes for the same test: one artifact.
    Identical bytes for two different tests: two artifacts (§18.1.1)."""
    first = put(tmp_path, "case_02_axi_skid__directed")
    (tmp_path / "z").mkdir()
    os.link(first, tmp_path / "z" / "report.json")  # the same file again
    write(tmp_path, "saved/t1.json", causal("case_03_mac_overflow__directed"))
    write(tmp_path, "saved/t2.json", causal("case_03_mac_overflow__directed"))  # another test, same bytes
    capture = {"test_name": "t_same", "source": "cocotb_hook"}
    write(tmp_path, "a/anchors/t_same.json", capture)
    write(tmp_path, "b/anchors/t_same.json", capture)  # the same test's capture, copied
    found = discover(tmp_path)
    assert [a.rel_path for a in found.artifacts] == [
        "a/anchors/t_same.json",
        "runs/case_02_axi_skid/directed/mutant/report.json",
        "saved/t1.json",
        "saved/t2.json",
    ]
    assert found.duplicates == (
        ("b/anchors/t_same.json", "a/anchors/t_same.json"),
        ("z/report.json", "runs/case_02_axi_skid/directed/mutant/report.json"),
    )


def test_a_run_record_keeps_its_test_identity_when_it_cannot_be_read(tmp_path: Path) -> None:
    good = put(tmp_path, "case_02_axi_skid__directed")
    readable = {a.rel_path: a.test_name for a in discover(tmp_path).artifacts}
    good.write_bytes(good.read_bytes()[:200])  # truncated mid-write
    (bad,) = discover(tmp_path).artifacts
    assert bad.problem == "UNREADABLE"
    assert bad.test_name == readable[bad.rel_path] == "runs/case_02_axi_skid/directed/mutant"


def test_a_record_that_fails_validation_is_a_failing_artifact(tmp_path: Path) -> None:
    data = record("case_02_axi_skid__directed")
    del data["exit_code"]
    write(tmp_path, "runs/x/report.json", data)
    (artifact,) = discover(tmp_path).artifacts
    assert (artifact.kind, artifact.failing, artifact.problem) == (ArtifactKind.RUN_RECORD, True, "INVALID_RECORD")
    (cluster,) = build_cluster_report(tmp_path, opts()).clusters
    assert cluster.signature.fallback_key == "discovery:INVALID_RECORD"


def test_files_that_cannot_be_parsed_or_are_too_large_never_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deep = b"[" * 50_000 + b"]" * 50_000  # RecursionError in json.loads
    (tmp_path / "deep").mkdir()
    (tmp_path / "deep" / "report.json").write_bytes(deep)
    (tmp_path / "other.json").write_bytes(deep)  # not recognizably an artifact
    put(tmp_path, "case_02_axi_skid__directed")
    monkeypatch.setattr(discovery, "MAX_ARTIFACT_BYTES", 300_000)
    write(tmp_path, "big/report.json", {"padding": "x" * 400_000})
    found = discover(tmp_path)
    problems = {a.rel_path: (a.problem, a.detail) for a in found.artifacts}
    assert problems["deep/report.json"][0] == "UNREADABLE" and "RecursionError" in str(problems["deep/report.json"][1])
    assert problems["big/report.json"][0] == "UNREADABLE" and "larger than" in str(problems["big/report.json"][1])
    assert problems["runs/case_02_axi_skid/directed/mutant/report.json"] == (None, None)
    assert "other.json" in found.ignored
    report = build_cluster_report(tmp_path, opts())
    assert (report.scanned_artifacts, report.localized_count) == (3, 1)


@pytest.mark.parametrize("content", [b"{}", b"[]", b"null", b'"x"', b'{"record": "something-else"}'])
def test_a_report_json_that_is_not_a_run_record_is_never_dropped(tmp_path: Path, content: bytes) -> None:
    """A corrupt record must not shrink the batch to 'nothing failed'."""
    put(tmp_path, "case_02_axi_skid__held_out_01", status="pass", with_causal=False)
    (tmp_path / "runs" / "x").mkdir(parents=True)
    (tmp_path / "runs" / "x" / "report.json").write_bytes(content)
    found = discover(tmp_path)
    bad = next(a for a in found.artifacts if a.rel_path == "runs/x/report.json")
    assert (bad.kind, bad.failing, bad.problem, bad.test_name) == (ArtifactKind.RUN_RECORD, True, "UNREADABLE", "runs/x")
    assert "runs/x/report.json" not in found.ignored
    report = build_cluster_report(tmp_path, opts())
    assert (report.scanned_artifacts, report.total_artifacts) == (2, 1)
    (cluster,) = report.clusters
    assert cluster.signature.fallback_key == "discovery:UNREADABLE"


def test_running_out_of_memory_reading_one_file_never_aborts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    put(tmp_path, "case_02_axi_skid__directed")
    put(tmp_path, "case_02_axi_skid__held_out_01")
    write(tmp_path, "other.json", {"x": 1})
    real = discovery._read_capped

    def read(path: Path) -> bytes:
        if "held_out_01" in str(path) or path.name == "other.json":
            raise MemoryError
        return real(path)

    monkeypatch.setattr(discovery, "_read_capped", read)
    found = discover(tmp_path)
    problems = {a.rel_path: (a.problem, a.detail) for a in found.artifacts}
    assert problems["runs/case_02_axi_skid/held_out_01/mutant/report.json"] == (
        "UNREADABLE", "cannot be read: MemoryError"
    )
    assert problems["runs/case_02_axi_skid/directed/mutant/report.json"] == (None, None)
    assert "other.json" in found.ignored
    report = build_cluster_report(tmp_path, opts())
    assert (report.scanned_artifacts, report.localized_count) == (2, 1)


def test_a_symlink_out_of_the_root_is_not_followed(tmp_path: Path) -> None:
    outside = put(tmp_path / "elsewhere", "case_02_axi_skid__directed")
    root = tmp_path / "artifacts"
    (root / "runs" / "x").mkdir(parents=True)
    try:
        (root / "runs" / "x" / "report.json").symlink_to(outside)
    except OSError:
        pytest.skip("this account cannot create symlinks (Windows without developer mode)")
    found = discover(root)
    assert found.artifacts == () and found.ignored == ("runs/x/report.json",)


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
    assert by_name["runs/case_03_mac_overflow/directed/mutant"].status is MemberStatus.COMPILE_ERROR
    assert by_name["runs/case_03_mac_overflow/held_out_03/mutant"].status is MemberStatus.TIMEOUT
    assert by_name["runs/case_03_mac_overflow/held_out_04/mutant"].status is MemberStatus.TIMEOUT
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


@pytest.mark.parametrize("case_id", ["../case_02_axi_skid", "case_02_axi_skid/../case_02_axi_skid", "..", ""])
def test_a_case_id_cannot_leave_the_case_directories(tmp_path: Path, case_id: str) -> None:
    data = record("case_02_axi_skid__directed")
    data["case_id"] = case_id
    write(tmp_path, "runs/x/report.json", data)
    # BENCH/cases does not exist; "../case_02_axi_skid" from it would reach BENCH/case_02_axi_skid.
    (cluster,) = build_cluster_report(tmp_path, opts(case_dirs=(BENCH / "cases",))).clusters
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
    bad = members(report)["runs/case_02_axi_skid/held_out_01/mutant"]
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
            cases = {m.test_name.split("/")[1] for m in cluster.members}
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


def test_the_default_run_id_is_derived_from_the_inputs(tmp_path: Path) -> None:
    """Same inputs, same report (spec §18.5.4): no random run id."""
    put(tmp_path, "case_02_axi_skid__directed")
    a = build_cluster_report(tmp_path, opts(run_id=None, workers=1))
    b = build_cluster_report(tmp_path, opts(run_id=None, workers=4))
    assert a.model_dump_json() == b.model_dump_json()
    assert a.run_id.startswith("20261208T120000Z-") and len(a.run_id) == len("20261208T120000Z-") + 8
    put(tmp_path, "case_02_axi_skid__held_out_01")
    assert build_cluster_report(tmp_path, opts(run_id=None)).run_id != a.run_id
    assert build_cluster_report(tmp_path, opts(run_id=None, branch="x")).run_id != a.run_id


# --------------------------------------------------------------------------
# Anchors (mocked resolver)
# --------------------------------------------------------------------------


def _evidence(path: Path, test: str) -> Evidence:
    return Evidence(path=str(path), sha256="0" * 64, kind="raw_event", test_name=test,
                    waveform_path="dump.fst", failure_time_ps=55_000)


def test_anchor_outcomes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for test in ("t_report", "t_timeout", "t_refused", "t_bad"):
        write(tmp_path, f".waveroot/runs/r1/anchors/{test}.json", {"test_name": test})
    # Two captures whose old flattened report names collided ("/" -> "__").
    write(tmp_path, "x/anchors/c__anchors__d.json", {"test_name": "t_report2"})
    write(tmp_path, "x/anchors__c/anchors/d.json", {"test_name": "t_report3"})
    report = CausalReport.model_validate(causal("case_01_fifo_wrap__directed"))

    def resolver(path: Path, inputs: object) -> AnchorOutcome:
        test = json.loads(path.read_text())["test_name"]
        ev = _evidence(path, test)
        if test.startswith("t_report"):
            return AnchorOutcome(AnalysisStatus.FAIL, ev, report.failure, report)
        if test == "t_timeout":
            return AnchorOutcome(AnalysisStatus.FAIL, ev, report.failure, None, (("CAUSAL_TIMEOUT", "stopped"),))
        if test == "t_refused":
            return AnchorOutcome(AnalysisStatus.INCONCLUSIVE, ev, None, None, (("NO_SAMPLE", "no edge"),))
        raise AnchorInputError("no valid context")

    monkeypatch.setattr(batch, "ANCHOR_RESOLVER", resolver)
    case = BENCH / "case_01_fifo_wrap"
    options = opts(rtl=(case / "rtl" / "mutant" / "fifo.sv",), rtl_root=case, trace_scope="tb.dut", workers=3)
    result = build_cluster_report(tmp_path, options)
    by_name = members(result)
    assert by_name["t_report"].status is MemberStatus.LOCALIZED
    assert by_name["t_timeout"].status is MemberStatus.TIMEOUT
    assert by_name["t_timeout"].fail_time_ps == 55_000
    keys = {c.signature.fallback_key for c in result.clusters}
    assert {"causal", "anchor:inconclusive:NO_SAMPLE", "anchor:INVALID_INPUT"} <= keys
    root = next(c for c in result.clusters if c.signature.kind is SignatureKind.ROOT_CAUSE)
    assert root.blast_radius == 3
    ctx = batch._Context(tmp_path.resolve(), options, "run-1")
    planned = {s.report_path for s in batch.signed_batch(discover(tmp_path), ctx) if s.report_path}
    assert planned == {  # one report path per capture, mirroring it: never shared
        ".waveroot/clusters/reports/run-1/.waveroot/runs/r1/anchors/t_report.json",
        ".waveroot/clusters/reports/run-1/x/anchors/c__anchors__d.json",
        ".waveroot/clusters/reports/run-1/x/anchors__c/anchors/d.json",
    }
    path = root.representative_report_path
    assert path is not None and path.startswith(".waveroot/clusters/reports/run-1/")
    written = tmp_path / path
    assert CausalReport.model_validate_json(written.read_text()) == report
    # Private and kept out of the user's git (#109); no temporary file left behind.
    assert (tmp_path / ".waveroot" / ".gitignore").read_text().strip().endswith("*")
    if os.name == "posix":
        assert written.stat().st_mode & 0o777 == 0o600
    assert [f.name for f in written.parent.iterdir()] == [written.name]
    # Written under .waveroot/clusters/, so the next batch does not re-discover it.
    assert all(not a.rel_path.startswith(".waveroot/clusters/") for a in discover(tmp_path).artifacts)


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


AXI2 = next(n for n in real_names("case_02_axi_skid") if n != AXI)  # same signature as AXI, another test


def nightly(root: Path, db: Path, run: str, sha: str, *, failing: tuple[str, ...] = (),
            passing: tuple[str, ...] = ()) -> ClusterReport:
    """One run on main: ``failing`` and ``passing`` tests; every other test is not run."""
    target = root / run
    put(target, "case_03_mac_overflow__directed", status="pass", with_causal=False)
    for name in failing:
        put(target, name)
    for name in passing:
        put(target, name, status="pass", with_causal=False)
    return build_cluster_report(target, opts(db=db, run_id=run, commit_sha=sha, branch="main"))


def test_failed_then_not_run_then_passed_is_resolved_once(tmp_path: Path) -> None:
    db = tmp_path / "history.db"
    first = nightly(tmp_path, db, "n1", SHA1, failing=(AXI,))
    assert nightly(tmp_path, db, "n2", SHA2).resolved == ()  # not run: not resolved
    (gone,) = nightly(tmp_path, db, "n3", SHA3, passing=(AXI,)).resolved
    assert gone.signature_id == first.clusters[0].signature.signature_id
    assert (gone.last_seen_commit, gone.last_blast_radius) == (SHA1, 1)
    assert nightly(tmp_path, db, "n4", SHA4, passing=(AXI,)).resolved == ()  # reported once


def test_first_seen_is_the_earliest_occurrence(tmp_path: Path) -> None:
    db = tmp_path / "history.db"
    for run, sha in (("n1", SHA1), ("n2", SHA2)):
        nightly(tmp_path, db, run, sha, failing=(AXI,))
    third = nightly(tmp_path, db, "n3", SHA3, failing=(AXI,))
    assert (third.clusters[0].drift_status, third.clusters[0].first_seen_commit) == (DriftStatus.PERSISTENT, SHA1)


def test_last_blast_radius_counts_every_failing_test(tmp_path: Path) -> None:
    db = tmp_path / "history.db"
    first = nightly(tmp_path, db, "n1", SHA1, failing=(AXI, AXI2))
    assert first.clusters[0].blast_radius == 2
    (gone,) = nightly(tmp_path, db, "n2", SHA2, passing=(AXI, AXI2)).resolved
    assert gone.last_blast_radius == 2


def test_a_signature_that_moves_to_another_test_is_current_not_resolved(tmp_path: Path) -> None:
    db = tmp_path / "history.db"
    nightly(tmp_path, db, "n1", SHA1, failing=(AXI,))
    moved = nightly(tmp_path, db, "n2", SHA2, failing=(AXI2,), passing=(AXI,))
    assert moved.clusters[0].drift_status is DriftStatus.PERSISTENT
    assert moved.resolved == ()  # never both current and resolved


def test_a_clear_before_the_latest_occurrence_is_not_flaky(tmp_path: Path) -> None:
    db = tmp_path / "history.db"
    nightly(tmp_path, db, "n1", SHA1, passing=(AXI,))
    nightly(tmp_path, db, "n2", SHA2, failing=(AXI,))
    nightly(tmp_path, db, "n3", SHA3)  # not run
    again = nightly(tmp_path, db, "n4", SHA4, failing=(AXI,))
    assert again.clusters[0].drift_status is DriftStatus.PERSISTENT


def test_the_window_is_one_cluster_schema_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "history.db"
    with monkeypatch.context() as patch:
        patch.setattr(store, "CLUSTER_SCHEMA_VERSION", 99)  # a run recorded by another schema version
        nightly(tmp_path, db, "n1", SHA1, failing=(AXI,))
    now = nightly(tmp_path, db, "n2", SHA2, failing=(AXI,))
    assert (now.clusters[0].drift_status, now.clusters[0].first_seen_commit) == (DriftStatus.NEW, SHA2)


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


def test_the_database_is_private_and_out_of_git(tmp_path: Path) -> None:
    db = tmp_path / "project" / ".waveroot" / "history.db"
    night(tmp_path, db, "n1", SHA1, fail=True)
    assert (db.parent / ".gitignore").read_text().strip().endswith("*")
    if os.name == "posix":
        for path in (db, db.with_name("history.db-wal"), db.with_name("history.db-shm")):
            if path.exists():
                assert path.stat().st_mode & 0o777 == 0o600, path
        assert db.parent.stat().st_mode & 0o777 == 0o700


def test_a_newer_or_foreign_database_is_refused_untouched(tmp_path: Path) -> None:
    def make(name: str, *statements: str) -> Path:
        path = tmp_path / name / "history.db"
        path.parent.mkdir()
        connection = sqlite3.connect(path)
        for statement in statements:
            connection.execute(statement)
        connection.commit()
        connection.close()
        return path

    def state(path: Path) -> tuple[bytes, list[str], str, set[str]]:
        files = sorted(p.name for p in path.parent.iterdir())  # no -wal / -shm appeared
        data = path.read_bytes()
        connection = sqlite3.connect(path)
        try:
            mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
            tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        finally:
            connection.close()
        return data, files, mode, tables

    newer = make(
        "newer",
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        "INSERT INTO meta VALUES ('store_version', '99'), ('history_without_source', '0')",
    )
    foreign = make("foreign", "CREATE TABLE notes (x)", "INSERT INTO notes VALUES (1)")
    for path, message, tables in ((newer, "version '99'", {"meta"}), (foreign, "not a WaveRoot history", {"notes"})):
        before = state(path)
        assert before[2] == "delete"
        with pytest.raises(HistoryStoreError, match=message):
            HistoryStore.open(path).__enter__()
        assert state(path) == before  # same bytes, files and journal mode: never switched to WAL
        assert before[3] == tables


def test_opening_waits_for_a_new_database_another_run_holds(tmp_path: Path) -> None:
    """A new database another run is still creating: opening waits for it
    (the busy timeout, then the WAL switch) rather than failing. Linux's
    first-open race itself is covered by the two tests below."""
    db = tmp_path / "history.db"
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN EXCLUSIVE")  # another run, mid-way through creating it
    release = threading.Timer(0.5, lambda: (holder.execute("COMMIT"), holder.close()))
    release.start()
    started = time.monotonic()
    try:
        with HistoryStore.open(db) as opened:
            assert opened.run_count() == 0
    finally:
        release.join()
    assert time.monotonic() - started >= 0.4


class _Locked:
    """A connection whose WAL switch reports "database is locked" ``busy`` times
    (what Linux SQLite does to the loser of a first-open race, without waiting)."""

    def __init__(self, busy: int, mode: str = "wal", error: str = "database is locked") -> None:
        self.busy, self.mode, self.error, self.calls = busy, mode, error, 0

    def execute(self, sql: str) -> _Locked:
        assert sql == "PRAGMA journal_mode = WAL"
        self.calls += 1
        if self.calls <= self.busy:
            raise sqlite3.OperationalError(self.error)
        return self

    def fetchone(self) -> tuple[str]:
        return (self.mode,)


def test_the_wal_switch_is_retried_only_while_busy() -> None:
    far = time.monotonic() + 30
    locked = _Locked(busy=2)
    store._enable_wal(locked, far)  # type: ignore[arg-type]
    assert locked.calls == 3
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        store._enable_wal(_Locked(busy=10**6), time.monotonic() + 0.2)  # type: ignore[arg-type]
    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
        store._enable_wal(_Locked(busy=1, error="disk I/O error"), far)  # type: ignore[arg-type]
    with pytest.raises(sqlite3.OperationalError, match="cannot use WAL"):
        store._enable_wal(_Locked(busy=0, mode="delete"), far)  # type: ignore[arg-type]


_CHILD = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from src.cluster.batch import build_cluster_report
from src.cluster.options import BuildOptions
root, tag, trials = Path(sys.argv[2]), sys.argv[3], int(sys.argv[4])
(root / f"ready-{tag}").touch()
while not (root / "go").exists():
    time.sleep(0.001)
start = float((root / "go").read_text())
for i in range(trials):
    while time.time() < start + 0.5 * i:
        time.sleep(0.0005)
    build_cluster_report(root / tag, BuildOptions(
        case_dirs=(Path(sys.argv[1]) / "benchmarks",), run_id=f"{tag}-{i}", created_at_utc="2026-12-08T12:00:00Z",
        db=root / f"db{i}" / "history.db", commit_sha="a" * 7, branch="main"))
"""


def test_two_processes_create_and_share_one_database(tmp_path: Path) -> None:
    """P2-T8 / gate G5: two OS processes open each of several **new** databases
    at the same instant (the first-open race), and both runs are recorded."""
    trials, tags = 6, ("p1", "p2")
    for tag in tags:
        put(tmp_path / tag, AXI)
    children = [
        subprocess.Popen([sys.executable, "-c", _CHILD, str(REPO), str(tmp_path), tag, str(trials)],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for tag in tags
    ]
    try:
        deadline = time.monotonic() + 120
        while not all((tmp_path / f"ready-{tag}").exists() for tag in tags):
            assert time.monotonic() < deadline and all(c.poll() is None for c in children), [
                c.communicate() for c in children if c.poll() is not None
            ]
            time.sleep(0.01)
        # Written whole, then renamed: a child polling for "go" never reads it half-written.
        (tmp_path / "go.tmp").write_text(repr(time.time() + 0.2))
        os.replace(tmp_path / "go.tmp", tmp_path / "go")
        results = [c.communicate(timeout=120) for c in children]
    finally:
        for c in children:
            if c.poll() is None:
                c.kill()
    assert [c.returncode for c in children] == [0, 0], results
    for i in range(trials):
        with HistoryStore.open(tmp_path / f"db{i}" / "history.db") as opened:
            assert opened.run_count("main") == 2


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
    db = tmp_path / "cli" / "history.db"  # never the CLI's default, which is relative to the cwd
    report = build_cluster_report(tmp_path, CliOptions(workers=2, db=db, commit_sha=SHA1, branch="main"))
    assert (report.commit_sha, report.branch, report.scanned_artifacts) == (SHA1, "main", 1)
    assert db.is_file() and not (Path.cwd() / ".waveroot" / "history.db").exists()
    # No case_dirs from the CLI yet (P2-T2): an unknown case is unlocalized, never a crash.
    assert report.clusters[0].signature.fallback_key == "record:CASE_NOT_FOUND"
    assert batch.as_build_options(opts()) == opts()
    with pytest.raises(TypeError, match="expected BuildOptions"):
        batch.as_build_options({"workers": 2})
