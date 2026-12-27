"""Phase 3 Part 1: canonicalization, signatures and grouping (spec §18).

Real Track B reports (``tests/fixtures/cluster/real/``, produced by
``waveroot analyze`` on the mutant variants) are the primary evidence for seed
invariance; synthetic SystemVerilog covers the source-fact rules.
"""

from __future__ import annotations

import hashlib
import json
import pickle
import random
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from src.cluster.canonicalize import (
    DEFAULT_TESTBENCH_ROOTS,
    CanonicalizationError,
    SourceIndex,
    canonicalize,
    classify_archetype,
    declared_trace_scope,
    normalize_rtl_path,
    relative_to_scope,
    strip_testbench_root,
)
from src.cluster.contracts import (
    ClusterReport,
    FailureArchetype,
    MemberStatus,
    SignatureKind,
)
from src.cluster.grouper import group, jaccard, related_by_driver
from src.cluster.signature import SignedArtifact, sign_report, sign_without_report
from src.contracts import AnchorSource, CausalReport
from src.repair_order import order_batch

REPO = Path(__file__).resolve().parents[1]
REAL = REPO / "tests/fixtures/cluster/real"


def real(name: str) -> tuple[CausalReport, Path]:
    """A real report and its analysis source root (the case directory, decision 13)."""
    data = json.loads((REAL / f"{name}.json").read_text())
    return CausalReport.model_validate(data["causal"]), REPO / "benchmarks" / data["case_id"]


# The scope `waveroot analyze` declared for every committed V1 report: they were
# recorded with trace_scope_prefix "" (Verilator 5.054), and the manifests
# declare top "tb" and DUT instance "dut". A live run reads its own prefix.
V1_SCOPE = declared_trace_scope("", "tb", "dut")


def sign(name: str, *, test: str | None = None, sources: SourceIndex | None = None) -> SignedArtifact:
    report, root = real(name)
    return sign_report(
        report,
        test_name=test or name,
        artifact_path=f"runs/{name}",
        anchor_source=AnchorSource.GOLDEN_DIFF,
        report_path=f"runs/{name}/report.json",
        sources=sources or SourceIndex(root),
        trace_scope=V1_SCOPE,
    )


def all_real() -> list[str]:
    return sorted(p.stem for p in REAL.glob("*.json"))


# --------------------------------------------------------------------------
# Paths and names
# --------------------------------------------------------------------------


def test_windows_and_wsl_spellings_normalize_identically() -> None:
    spellings = [
        ("C:\\work\\repo\\rtl\\fifo.sv", "C:\\work\\repo"),
        ("c:/Work/Repo/rtl/fifo.sv", "C:\\work\\repo"),  # drive paths compare case-insensitively
        ("/mnt/c/work/repo/rtl/fifo.sv", "/mnt/c/work/repo"),
        ("/mnt/c/work/repo/rtl/fifo.sv", "C:\\work\\repo"),  # WSL mount of the Windows drive
        ("C:\\work\\repo\\rtl\\fifo.sv", "/mnt/c/work/repo"),
        ("/home/u/repo/rtl/./fifo.sv", "/home/u/repo"),
        ("rtl\\fifo.sv", None),
        ("./rtl/x/../fifo.sv", None),
    ]
    assert {normalize_rtl_path(raw, root) for raw, root in spellings} == {"rtl/fifo.sv"}


@pytest.mark.parametrize(
    ("raw", "root", "code"),
    [
        ("/other/rtl/fifo.sv", "/home/u/repo", "PATH_OUTSIDE_ROOT"),
        ("D:\\repo\\fifo.sv", "C:\\repo", "PATH_OUTSIDE_ROOT"),
        ("/home/u/repo/fifo.sv", None, "PATH_OUTSIDE_ROOT"),
        ("../fifo.sv", None, "PATH_OUTSIDE_ROOT"),
        ("C:fifo.sv", None, "PATH_UNSUPPORTED"),
        ("/home/u/repo", "/home/u/repo", "PATH_OUTSIDE_ROOT"),
    ],
)
def test_paths_outside_the_root_are_refused(raw: str, root: str | None, code: str) -> None:
    with pytest.raises(CanonicalizationError) as error:
        normalize_rtl_path(raw, root)
    assert error.value.code == code


def test_stem_is_relative_to_the_declared_trace_scope() -> None:
    """Akash on #91: the declared scope decides, not instance names. A design
    instance named ``tb`` keeps its level; a testbench top named ``top`` loses it."""
    assert relative_to_scope("top.u_core.tb.q", "top.u_core") == "tb.q"
    assert relative_to_scope("TOP.tb.dut.full", "TOP.tb.dut") == "full"
    for outside in ("tb.other.q", "tb.dutx.q", "tb.dut", "tb.dut."):
        with pytest.raises(CanonicalizationError) as err:
            relative_to_scope(outside, "tb.dut")
        assert err.value.code == "SIGNAL_OUTSIDE_SCOPE"


def test_name_stripping_happens_only_when_asked() -> None:
    report, root = real("case_01_fifo_wrap__directed")
    def stem(**scope: object) -> str | None:
        a = sign_report(report, test_name="t", artifact_path="a", anchor_source=None, report_path="a/r.json",
                        sources=SourceIndex(root), **scope)  # type: ignore[arg-type]
        return a.signature.normalized_cone.signal_stem if a.signature.normalized_cone else None

    assert [stem(), stem(testbench_roots=DEFAULT_TESTBENCH_ROOTS), stem(trace_scope=V1_SCOPE)] == [
        "tb.dut.wptr", "dut.wptr", "wptr"]


def test_testbench_roots_are_stripped_only_at_the_front() -> None:
    assert strip_testbench_root("TOP.tb.dut.full") == "dut.full"
    assert strip_testbench_root("tb_top.u_fifo.wptr") == "u_fifo.wptr"
    # Verilator 5.020 maps the unnamed root to TOP; 5.054 writes no wrapper.
    assert strip_testbench_root("TOP.picorv32_axi.reg_out") == strip_testbench_root("picorv32_axi.reg_out")
    assert strip_testbench_root("harness.dut.q", unnamed_root="harness") == "dut.q"
    assert strip_testbench_root("dut.tb.q") == "dut.tb.q"  # not leading
    assert strip_testbench_root("TOP.tb") == "tb"  # never empty


# --------------------------------------------------------------------------
# Source facts and archetypes
# --------------------------------------------------------------------------

SV = """module outer (input logic clk, input logic a, input logic b, output logic [3:0] q);
  logic [3:0] cnt_q;
  always_ff @(posedge clk) begin
    if (a) begin
      if (b)
        cnt_q <= cnt_q + 4'd1;
      else if (q == 4'd3)
        cnt_q <= 'x;
    end
    case (q)
      4'd0: q <= cnt_q;
      default: q <= 4'd0;
    endcase
  end
endmodule

module inner (input logic s, output logic y);
  assign y = s;
endmodule
"""


def facts(tmp_path: Path, line: int, end: int | None = None) -> Any:
    (tmp_path / "x.sv").write_bytes(SV.encode())
    digest = hashlib.sha256(SV.encode()).hexdigest()
    return SourceIndex(tmp_path).facts("x.sv", digest, line, end or line)


def test_source_facts_find_module_and_enclosing_conditions(tmp_path: Path) -> None:
    f = facts(tmp_path, 6)
    assert (f.module_name, f.predicates, f.is_condition) == ("outer", ((4, "a"), (5, "b")), False)
    assert (f.statement_text, f.statement_occurrence) == ("cnt_q <= cnt_q + 4'd1;", 0)
    f = facts(tmp_path, 8)  # else-if: both the outer if (false) and the else-if hold
    assert f.predicates == ((4, "a"), (5, "b"), (7, "q == 4'd3"))
    assert facts(tmp_path, 11).predicates == ((10, "q"),)
    assert facts(tmp_path, 7).is_condition  # the else-if line itself is a condition
    f = facts(tmp_path, 18)
    assert (f.module_name, f.predicates) == ("inner", ())


def test_source_facts_refuse_changed_or_missing_sources(tmp_path: Path) -> None:
    (tmp_path / "x.sv").write_bytes(SV.encode())
    with pytest.raises(CanonicalizationError) as error:
        SourceIndex(tmp_path).facts("x.sv", "0" * 64, 6, 6)
    assert error.value.code == "SOURCE_CHANGED"
    with pytest.raises(CanonicalizationError) as error:
        SourceIndex(tmp_path).facts("missing.sv", "0" * 64, 6, 6)
    assert error.value.code == "SOURCE_UNAVAILABLE"
    with pytest.raises(CanonicalizationError) as error:
        facts(tmp_path, 400)
    assert error.value.code == "SOURCE_CHANGED"


@pytest.mark.parametrize(
    ("leaf", "text", "cond", "want"),
    [
        ("sel_q", "sel_q <= 'x;", False, FailureArchetype.X_PROPAGATION),
        ("d", "d = 4'b1x0z;", False, FailureArchetype.X_PROPAGATION),
        ("go", "if (state == IDLE)", True, FailureArchetype.CONTROL_BRANCH),
        ("wptr", "wptr <= {wptr[2], 2'b00};", False, FailureArchetype.COUNTER_OR_PTR_WRAP),
        ("level", "level <= level + 1;", False, FailureArchetype.COUNTER_OR_PTR_WRAP),
        ("full_q", "full_q <= 1'b0;", False, FailureArchetype.HANDSHAKE_DROP),
        ("acc", "acc <= a * b + acc_d;", False, FailureArchetype.ARITHMETIC_OVERFLOW),
        ("y", "y = x[7-1:0];", False, FailureArchetype.UNKNOWN),  # '-' inside a range only
        ("y", "y = a ? b : c;", False, FailureArchetype.UNKNOWN),
        ("y", "y <= a == b;", False, FailureArchetype.UNKNOWN),
    ],
)
def test_archetype_rule(leaf: str, text: str, cond: bool, want: FailureArchetype) -> None:
    assert classify_archetype(leaf, text, is_condition=cond) is want


# --------------------------------------------------------------------------
# Signatures on real reports
# --------------------------------------------------------------------------


def test_real_fifo_cone() -> None:
    report, root = real("case_01_fifo_wrap__directed")
    cone = canonicalize(report, SourceIndex(root), trace_scope=V1_SCOPE)
    assert (cone.rtl_file, cone.line_start, cone.module_name, cone.signal_stem) == (
        "rtl/mutant/fifo.sv", 38, "fifo", "wptr",
    )
    assert [p.line for p in cone.active_predicates] == [31, 35, 37]
    assert cone.archetype is FailureArchetype.COUNTER_OR_PTR_WRAP


def test_same_bug_different_seeds_same_signature() -> None:
    """Schedules with the same rank-1 suspect share one id even though their
    failure times, cycles and node ids differ."""
    a, b = sign("case_01_fifo_wrap__directed"), sign("case_01_fifo_wrap__held_out_05")
    ra, _ = real("case_01_fifo_wrap__directed")
    rb, _ = real("case_01_fifo_wrap__held_out_05")
    assert ra.failure and rb.failure
    assert ra.failure.observation.time_ps != rb.failure.observation.time_ps
    assert a.member.signature_id == b.member.signature_id


def test_times_values_and_node_ids_never_enter_the_signature() -> None:
    report, root = real("case_01_fifo_wrap__directed")
    shift = 1_000_000
    data = report.model_dump(mode="json")
    rename = {n["id"]: f"n{i}" for i, n in enumerate(data["nodes"])}
    for n in data["nodes"]:
        n["id"] = rename[n["id"]]
        n["observation"]["time_ps"] = str(int(n["observation"]["time_ps"]) + shift)
        n["observation"]["cycle"] += 7
    for e in data["edges"]:
        e["source"], e["target"] = rename[e["source"]], rename[e["target"]]
    for s in data["suspects"]:
        s["node_id"] = rename[s["node_id"]]
        s["evidence_node_ids"] = [rename[i] for i in s["evidence_node_ids"]]
    data["anchor_node_id"] = rename[data["anchor_node_id"]]
    data["failure"]["observation"]["time_ps"] = str(int(data["failure"]["observation"]["time_ps"]) + shift)
    data["failure"]["observation"]["cycle"] += 7
    if data.get("waveform"):
        data["waveform"] = None
    moved = CausalReport.model_validate(data)
    assert canonicalize(moved, SourceIndex(root)) == canonicalize(report, SourceIndex(root))


def test_an_unrelated_line_shift_keeps_every_signature() -> None:
    """P1-T2 on real reports: one comment line inserted above the bug moves
    every rank-1 line (38->39, 40->41), but no signature changes."""
    shifted_root = REPO / "tests/fixtures/cluster/line_shift"
    pairs = sorted((shifted_root / "reports").glob("*.json"))
    assert len(pairs) == 9
    for f in pairs:
        after = CausalReport.model_validate(json.loads(f.read_text())["causal"])
        moved = sign_report(after, test_name="t", artifact_path="a", anchor_source=None, report_path="a/r.json",
                            sources=SourceIndex(shifted_root), trace_scope=V1_SCOPE)
        before = sign(f.stem)
        assert moved.member.top_suspect_line == (before.member.top_suspect_line or 0) + 1
        assert moved.member.signature_id == before.member.signature_id, f.stem


def test_two_bugs_in_one_file_at_different_lines_never_collide() -> None:
    report, root = real("case_01_fifo_wrap__directed")
    ids = set()
    for target_line in (38, 40, 44, 46):
        data = report.model_dump(mode="json")
        top = min(data["suspects"], key=lambda s: s["rank"])
        top["location"] = {**top["location"], "line": target_line, "end_line": target_line}
        ids.add(sign_report(
            CausalReport.model_validate(data), test_name="t", artifact_path="a", anchor_source=None,
            report_path="a/r.json", sources=SourceIndex(root), trace_scope=V1_SCOPE,
        ).member.signature_id)
    assert len(ids) == 4


def test_unlocalized_and_changed_sources_go_to_fallback_buckets(tmp_path: Path) -> None:
    report, root = real("case_01_fifo_wrap__directed")
    changed = tmp_path / "rtl/mutant"
    changed.mkdir(parents=True)
    (changed / "fifo.sv").write_bytes((root / "rtl/mutant/fifo.sv").read_bytes() + b"// edited\n")
    a = sign("case_01_fifo_wrap__directed", sources=SourceIndex(tmp_path))
    assert a.member.status is MemberStatus.UNLOCALIZED
    assert a.signature.fallback_key == "canonicalize:SOURCE_CHANGED"
    assert a.member.detail and "SOURCE_CHANGED" in a.member.detail

    data = report.model_dump(mode="json")
    data.update(nodes=[], edges=[], suspects=[], assertions=[], anchor_node_id=None, truncated=False,
                diagnostics=[{"code": "SLICE_LIMIT", "message": "x"}, {"code": "A_FIRST", "message": "y"}])
    b = sign_report(CausalReport.model_validate(data), test_name="t", artifact_path="a", anchor_source=None,
                    report_path="a/r.json", sources=SourceIndex(root), trace_scope=V1_SCOPE)
    assert (b.member.status, b.signature.fallback_key) == (MemberStatus.UNLOCALIZED, "fail:A_FIRST")


PICO = REPO / "tests/fixtures/cluster/picorv32"
PICO_BUGS = ("bug_01_branch_bgeu_signed", "bug_03_alu_slt_unsigned")


def pico(bug: str, tmp_path: Path, *, top_prefix: str = "", localize_truncated: bool = False) -> SignedArtifact:
    """A real (slimmed) PicoRV32 Phase 2 report, signed against the patched core
    rebuilt with the benchmark's own ``prepare`` (byte-identical to the analyzed one)."""
    from benchmarks.picorv32 import run

    rtl = run.prepare(bug, tmp_path / bug)
    data = json.loads((PICO / f"{bug}__0.json").read_text())["causal"]
    if top_prefix:  # Verilator 5.020 maps the unnamed root to TOP; 5.054 writes none
        for node in data["nodes"]:
            node["signal_path"] = top_prefix + node["signal_path"]
        for key in ("signal_path", "clock_path"):
            data["failure"][key] = top_prefix + data["failure"][key]
    return sign_report(
        CausalReport.model_validate(data), test_name=bug, artifact_path=bug, report_path=f"{bug}/r.json",
        anchor_source=AnchorSource.COCOTB_HOOK, sources=SourceIndex(rtl.parent),
        trace_scope=f"{top_prefix}picorv32_axi",  # the harness's declared scope (run.py)
        localize_truncated=localize_truncated,
    )


def test_truncated_picorv32_reports_are_not_root_causes(tmp_path: Path) -> None:
    """P1-T3: both bugs' truncated slices (SLICE_NODE_LIMIT) rank the same
    downstream line first; treating that as a root cause merges two bugs."""
    signed = [pico(b, tmp_path) for b in PICO_BUGS]
    for a in signed:
        assert a.member.status is MemberStatus.UNLOCALIZED
        assert a.signature.fallback_key == "fail:truncated"
        assert a.member.detail and "SLICE_NODE_LIMIT" in a.member.detail and "picorv32.v:1961" in a.member.detail
    (bucket,) = group(signed)
    assert bucket.signature.kind is SignatureKind.UNLOCALIZED

    forced = [pico(b, tmp_path, localize_truncated=True) for b in PICO_BUGS]
    assert forced[0].member.signature_id == forced[1].member.signature_id  # the false merge, characterized
    assert forced[0].member.top_suspect_line == 1961


def test_verilator_5020_and_5054_naming_sign_identically(tmp_path: Path) -> None:
    for bug in PICO_BUGS:
        a = pico(bug, tmp_path, localize_truncated=True)
        b = pico(bug, tmp_path, top_prefix="TOP.", localize_truncated=True)
        assert a.signature == b.signature
        assert a.signature.normalized_cone and a.signature.normalized_cone.module_name == "picorv32"


def test_truncation_policy_on_a_v1_report() -> None:
    report, root = real("case_01_fifo_wrap__directed")
    data = report.model_dump(mode="json")
    data.update(truncated=True, diagnostics=[{"code": "SLICE_DEPTH_LIMIT", "message": "depth"}])
    truncated = CausalReport.model_validate(data)
    kwargs: dict[str, Any] = dict(test_name="t", artifact_path="a", anchor_source=None, report_path="a/r.json",
                                  sources=SourceIndex(root), trace_scope=V1_SCOPE)
    assert sign_report(truncated, **kwargs).member.status is MemberStatus.UNLOCALIZED
    kept = sign_report(truncated, localize_truncated=True, **kwargs)
    assert kept.member.signature_id == sign("case_01_fifo_wrap__directed").member.signature_id


def test_failure_kind_is_seed_dependent_so_archetype_ignores_it() -> None:
    """P1-T4: the X-propagation bug fails as unknown_value on most schedules but
    value_mismatch on one; an archetype read from it would split the bug."""
    names = [n for n in all_real() if n.startswith("case_04")]
    kinds = {real(n)[0].failure.kind.value for n in names}  # type: ignore[union-attr]
    assert kinds == {"unknown_value", "value_mismatch"}
    assert len({sign(n).member.signature_id for n in names}) == 1


def test_pass_reports_are_not_members() -> None:
    report, root = real("case_01_fifo_wrap__directed")
    passing = CausalReport.model_validate({"schema_version": 1, "provenance": report.provenance.model_dump(),
                                           "status": "pass", "failure": None})
    with pytest.raises(ValueError, match="passing"):
        sign_report(passing, test_name="t", artifact_path="a", anchor_source=None, report_path="a/r.json",
                    sources=SourceIndex(root))


def test_artifact_paths_are_stored_relative_to_the_artifacts_root() -> None:
    report, root = real("case_01_fifo_wrap__directed")
    a = sign_report(report, test_name="t", artifact_path="C:\\nightly\\runs\\t\\seed_1",
                    report_path="C:\\nightly\\runs\\t\\seed_1\\report.json", artifacts_root="C:\\nightly",
                    anchor_source=None, sources=SourceIndex(root))
    assert (a.member.artifact_path, a.report_path) == ("runs/t/seed_1", "runs/t/seed_1/report.json")


# --------------------------------------------------------------------------
# Grouping
# --------------------------------------------------------------------------


def timeout(test: str, seed: int) -> SignedArtifact:
    return sign_without_report(MemberStatus.TIMEOUT, test_name=test, artifact_path=f"{test}/{seed}",
                               detail="worker exceeded 120 s")


def clusters_by_case(clusters: Any) -> dict[str, int]:
    """Clusters per benchmark case; asserts no cluster mixes two cases."""
    per_case: dict[str, int] = {}
    for c in clusters:
        cases = {m.test_name for m in c.members}
        assert len(cases) == 1, f"false merge: {cases}"
        case = cases.pop()
        per_case[case] = per_case.get(case, 0) + 1
    return per_case


def test_all_real_reports_never_mix_bugs() -> None:
    """Every real failing schedule of the four benchmarks. Default grouping
    never mixes two bugs; it splits the FIFO bug in two because Track B's
    rank-1 line varies by seed (P1-T1). The opt-in same-driver rule gives one
    cluster per bug on this suite."""
    names = all_real()
    signed = [sign(n, test=n.split("__")[0]) for n in names]
    assert clusters_by_case(group(signed)) == {
        "case_01_fifo_wrap": 2, "case_02_axi_skid": 1, "case_03_mac_overflow": 1, "case_04_alu_xprop": 1,
    }
    assert set(clusters_by_case(group(signed, merge_same_driver=True)).values()) == {1}


def test_same_driver_rule_joins_the_fifo_split_only_when_asked() -> None:
    names = [n for n in all_real() if n.startswith("case_01")]
    signed = [sign(n, test=n.split("__")[0]) for n in names]
    assert len({a.member.signature_id for a in signed}) == 2  # Track B's rank-1 varies by seed
    exact = group(signed, fuzzy_threshold=None)
    assert len(exact) == len(group(signed)) == 2
    related = related_by_driver(exact)
    assert related[exact[0].signature.signature_id] == (exact[1].signature.signature_id,)  # linked, not merged
    merged = group(signed, merge_same_driver=True)
    assert len(merged) == 1 and len(merged[0].merged_signature_ids) == 1
    rep = merged[0].representative_member
    assert (rep.top_suspect_file, rep.top_suspect_line) == ("rtl/mutant/fifo.sv", 38)  # the larger group


TWO_BUG = REPO / "tests/fixtures/cluster/two_bug"


def test_two_bugs_in_one_register_characterization() -> None:
    """P1-T1, measured: bug A (shipped, line 38) and bug B (line 40, fixture).
    Track B ranks line 40 first for 4 of A's runs. Here A and B are two
    versions of the file, so line 40's text differs (``+ 3'd1`` vs ``+ 3'd2``)
    and the text identity keeps those runs apart: 4 pure clusters. If both
    bugs were in one commit's file, line 40 would have one text and A's
    misranked runs would share B's signature. The same-driver rule mixes all
    of A with B either way, which is why it is off by default."""
    signed, truth = [], {}
    for n in [n for n in all_real() if n.startswith("case_01")]:
        a = sign(n, test="A")
        signed.append(a)
        truth[a.member.key()] = "A"
    for f in sorted((TWO_BUG / "reports").glob("*.json")):
        report = CausalReport.model_validate(json.loads(f.read_text())["causal"])
        a = sign_report(report, test_name="B", artifact_path=f"B/{f.stem}", report_path=f"B/{f.stem}/r.json",
                        anchor_source=None, sources=SourceIndex(TWO_BUG), trace_scope=V1_SCOPE)
        assert a.member.status is MemberStatus.LOCALIZED
        signed.append(a)
        truth[a.member.key()] = "B"

    def mix(clusters: Any) -> list[tuple[int, int]]:
        return sorted(
            (sum(truth[m.key()] == "A" for m in c.members), sum(truth[m.key()] == "B" for m in c.members))
            for c in clusters
        )

    # rptr:46 (B), wptr:40 +3'd2 (B), wptr:40 +3'd1 (A, misranked), wptr:38 (A)
    assert mix(group(signed)) == [(0, 4), (0, 8), (4, 0), (5, 0)]
    assert mix(group(signed, merge_same_driver=True)) == [(0, 4), (9, 8)]


def test_grouping_is_independent_of_input_order() -> None:
    signed = [sign(n, test=n.split("__")[0]) for n in all_real()]
    signed += [timeout("case_01_fifo_wrap", 9), timeout("case_02_axi_skid", 9)]
    first = group(signed)
    for seed in range(5):
        shuffled = signed[:]
        random.Random(seed).shuffle(shuffled)
        assert group(shuffled) == first


def test_fallback_buckets_stay_apart_and_report_validates() -> None:
    signed = [sign(n, test=n.split("__")[0]) for n in all_real()]
    signed += [timeout("case_01_fifo_wrap", 9), timeout("case_02_axi_skid", 9)]
    clusters = group(signed)
    buckets = [c for c in clusters if c.signature.kind is SignatureKind.TIMEOUT]
    assert len(buckets) == 1 and buckets[0].blast_radius == 2 and not buckets[0].merged_signature_ids
    counts = {s: sum(m.status is s for c in clusters for m in c.members) for s in MemberStatus}
    ClusterReport.model_validate(dict(
        schema_version=1, provenance={"kind": "analysis", "note": "test"}, run_id="r1", commit_sha=None,
        created_at_utc="2026-12-07T00:00:00Z", scanned_artifacts=len(signed), total_artifacts=len(signed),
        localized_count=counts[MemberStatus.LOCALIZED], unlocalized_count=counts[MemberStatus.UNLOCALIZED],
        compile_error_count=counts[MemberStatus.COMPILE_ERROR], timeout_count=counts[MemberStatus.TIMEOUT],
        clusters=[c.model_dump(mode="json") for c in clusters],
    ))


def test_jaccard_merge_is_disclosed_and_not_chained() -> None:
    def fake(test: str, line: int, profile: set[int]) -> SignedArtifact:
        base = sign("case_01_fifo_wrap__directed", test=test)
        cone = base.signature.normalized_cone
        assert cone is not None
        cone = cone.model_copy(update={"line_start": line, "line_end": line, "signal_stem": f"dut.s{line}"})
        from src.cluster.signature import root_cause_signature

        sig = root_cause_signature(cone)
        member = base.member.model_copy(update={"signature_id": sig.signature_id, "top_suspect_line": line})
        return SignedArtifact(member, sig, base.report_path, frozenset(("f", x) for x in profile), 10)

    a = [fake("a1", 10, {1, 2, 3, 4, 5}), fake("a2", 10, {1, 2, 3, 4, 5})]
    b = [fake("b1", 20, {1, 2, 3, 4, 5, 6})]  # J = 5/6 with a: merges
    c = [fake("c1", 30, {2, 3, 4, 5, 6, 7})]  # J = 4/7 with a, 5/7 with b: no chaining through b
    clusters = group(a + b + c)
    assert [c.blast_radius for c in clusters] == [3, 1]
    assert clusters[0].merged_signature_ids == (b[0].member.signature_id,)
    assert jaccard(frozenset(), frozenset()) == 0.0
    with pytest.raises(ValueError):
        group(a, fuzzy_threshold=0.0)
    with pytest.raises(ValueError, match="only once"):
        group(a + a)


# --------------------------------------------------------------------------
# Live pipeline (P1-T5): Track B ranking changes show up here, not only in
# the committed fixtures.
# --------------------------------------------------------------------------

LIVE = {
    "case_01_fifo_wrap": ("directed", "held_out_01", "held_out_05"),  # held_out_01: rank-1 at line 40
    "case_02_axi_skid": ("directed", "held_out_01", "long_stall"),
    "case_03_mac_overflow": ("directed", "held_out_03", "neg_boundary"),
    "case_04_alu_xprop": ("directed", "held_out_01", "reset_midway"),
}


@pytest.mark.integration
def test_live_analyze_runs_cluster_without_mixing_bugs(tmp_path: Path) -> None:
    for tool in ("verilator", "iverilog"):
        if shutil.which(tool) is None:
            pytest.fail(f"{tool} is required (hard gate, not a skip)")
    signed = []
    for case, schedules in LIVE.items():
        reports, scopes = [], []
        for schedule in schedules:
            proc = subprocess.run(
                [sys.executable, "-m", "src.app.cli", "analyze", f"benchmarks/{case}/manifest.json",
                 "--variant", "mutant", "--schedule", schedule, "--json", "--artifacts", str(tmp_path)],
                cwd=REPO, capture_output=True, text=True, timeout=600, check=False,
            )
            assert proc.returncode == 1, (case, schedule, proc.stderr[-2000:])
            out = json.loads(proc.stdout)
            report = CausalReport.model_validate(out["causal"])
            manifest = json.loads((REPO / "benchmarks" / case / "manifest.json").read_text())
            # Verilator 5.020 (CI) records "TOP.", 5.054 records "": read it, never assume it.
            scopes.append(declared_trace_scope(out["run"]["trace_scope_prefix"], manifest["top"], manifest["dut_instance"]))
            reports.append(report)
        # Runs of one RTL are ranked together before signing, as src/cluster/batch.py does (spec 18.2).
        for schedule, scope, report in zip(schedules, scopes, order_batch(reports)):
            a = sign_report(report, test_name=case, artifact_path=f"{case}/{schedule}",
                            report_path=f"{case}/{schedule}/report.json", anchor_source=AnchorSource.GOLDEN_DIFF,
                            sources=SourceIndex(REPO / "benchmarks" / case), trace_scope=scope)
            assert a.member.status is MemberStatus.LOCALIZED, (case, schedule, a.member.detail)
            signed.append(a)
    per_case = clusters_by_case(group(signed))
    print("clusters per case (default):", per_case)
    assert per_case["case_01_fifo_wrap"] in (1, 2)  # 2 when Track B's rank-1 splits it (P1-T1)
    assert all(per_case[c] == 1 for c in LIVE if c != "case_01_fifo_wrap"), per_case
    assert set(clusters_by_case(group(signed, merge_same_driver=True)).values()) == {1}


# --------------------------------------------------------------------------
# #91 review fixes
# --------------------------------------------------------------------------


def test_declared_trace_scope_matches_analyze() -> None:
    """One rule for the scope (src/app/adapters.py): prefix + top + DUT instance."""
    assert declared_trace_scope("", "tb", "dut") == "tb.dut"
    assert declared_trace_scope("TOP.", "tb", "dut") == "TOP.tb.dut"
    report, root = real("case_01_fifo_wrap__directed")
    data = report.model_dump(mode="json")
    for node in data["nodes"]:  # the same run as Verilator 5.020 names it
        node["signal_path"] = "TOP." + node["signal_path"]
    for key in ("signal_path", "clock_path"):
        data["failure"][key] = "TOP." + data["failure"][key]
    top = CausalReport.model_validate(data)
    assert canonicalize(top, SourceIndex(root), trace_scope=declared_trace_scope("TOP.", "tb", "dut")) == canonicalize(
        report, SourceIndex(root), trace_scope=V1_SCOPE
    )
    for bad in (("TOP", "tb", "dut"), (".TOP.", "tb", "dut"), ("", "", "dut"), ("", "tb", "")):
        with pytest.raises(CanonicalizationError) as err:
            declared_trace_scope(*bad)
        assert err.value.code == "SCOPE_UNDECLARED"


def test_a_warm_source_index_pickles_for_worker_processes() -> None:
    """Neil, #91 A: Part 2 ships indexes to ProcessPoolExecutor workers; no
    pyslang object may be inside one, and a round trip gives the same facts."""
    report, root = real("case_01_fifo_wrap__directed")
    index = SourceIndex(root)
    a = sign_report(report, test_name="t", artifact_path="a", anchor_source=None, report_path="a/r.json",
                    sources=index, trace_scope=V1_SCOPE)
    assert a.member.status is MemberStatus.LOCALIZED
    clone = pickle.loads(pickle.dumps(index))
    b = sign_report(report, test_name="t", artifact_path="a", anchor_source=None, report_path="a/r.json",
                    sources=clone, trace_scope=V1_SCOPE)
    assert b == a
    assert clone._parsed  # the clone arrives warm: nothing is reparsed in the worker
    assert pickle.loads(pickle.dumps(a)) == a


def test_runs_of_one_bug_at_two_line_positions_group_together() -> None:
    """Line numbers are not hashed, so one batch may hold the same bug before
    and after a line shift (lines 38 and 39); grouping must not reject it."""
    shifted_root = REPO / "tests/fixtures/cluster/line_shift"
    before = sign("case_01_fifo_wrap__directed")
    data = json.loads((shifted_root / "reports/case_01_fifo_wrap__directed.json").read_text())["causal"]
    after = sign_report(CausalReport.model_validate(data), test_name="shifted", artifact_path="shifted",
                        anchor_source=None, report_path="shifted/r.json", sources=SourceIndex(shifted_root),
                        trace_scope=V1_SCOPE)
    assert (before.member.top_suspect_line, after.member.top_suspect_line) == (38, 39)
    clusters = group([before, after])
    assert [c.blast_radius for c in clusters] == [2]


def test_end_else_if_lines_are_conditions(tmp_path: Path) -> None:
    src = (
        "module m(input a, input b, output reg q);\n"
        "always @* begin\n"
        "  if (a) begin\n"
        "    q = 0;\n"
        "  end else if (b) begin\n"
        "    q = 1;\n"
        "  end : blk else if (a) q = 0;\n"
        "end\n"
        "endmodule\n"
    ).encode()
    (tmp_path / "m.sv").write_bytes(src)
    index = SourceIndex(tmp_path)
    sha = hashlib.sha256(src).hexdigest()
    assert index.facts("m.sv", sha, 5, 5).is_condition
    assert not index.facts("m.sv", sha, 6, 6).is_condition
    assert index.facts("m.sv", sha, 7, 7).is_condition  # `end : blk else if`


def test_identical_statements_get_their_occurrence_index(tmp_path: Path) -> None:
    """Two identical statements in one module are told apart by occurrence,
    end to end through SourceIndex (not only the contract helper)."""
    src = (
        "module m(input clk, output reg q, output reg r);\n"
        "always @(posedge clk) q <= 0;\n"
        "always @(posedge clk) q <= 0;\n"
        "endmodule\n"
    ).encode()
    (tmp_path / "m.sv").write_bytes(src)
    index = SourceIndex(tmp_path)
    sha = hashlib.sha256(src).hexdigest()
    facts_by_line = [index.facts("m.sv", sha, line, line) for line in (2, 3)]
    assert [f.statement_text for f in facts_by_line] == ["always @(posedge clk) q <= 0;"] * 2
    assert [f.statement_occurrence for f in facts_by_line] == [0, 1]


def test_non_utf8_bytes_do_not_shift_predicates(tmp_path: Path) -> None:
    """A Latin-1 byte (0xA9) in a header comment must not move later offsets."""
    body = b"module m(input a, output reg q);\nalways @* begin\n  if (a == 1'b1)\n    q = 1;\nend\nendmodule\n"
    clean, latin = b"// (c) acme\n" + body, b"// \xa9 acme\n" + body
    for name, data in (("c.sv", clean), ("l.sv", latin)):
        (tmp_path / name).write_bytes(data)
    index = SourceIndex(tmp_path)
    f_clean = index.facts("c.sv", hashlib.sha256(clean).hexdigest(), 5, 5)
    f_latin = index.facts("l.sv", hashlib.sha256(latin).hexdigest(), 5, 5)
    assert f_clean.predicates == f_latin.predicates == ((4, "a == 1'b1"),)
    assert f_clean.module_name == f_latin.module_name == "m"


@pytest.mark.parametrize(
    ("leaf", "text", "expected"),
    [
        ("q", "4'b1???: q <= a + b;", FailureArchetype.ARITHMETIC_OVERFLOW),  # casez wildcard, not X
        ("q", "q <= s ? 2'b11?a:b;", FailureArchetype.UNKNOWN),
        ("q", "q <= 4'bx1z0;", FailureArchetype.X_PROPAGATION),
        ("q", "q <= 'x;", FailureArchetype.X_PROPAGATION),
        ("freq_div", "freq_div <= 0;", FailureArchetype.UNKNOWN),
        ("audio_feedback", "audio_feedback <= a + b;", FailureArchetype.ARITHMETIC_OVERFLOW),
        ("account", "account <= 0;", FailureArchetype.UNKNOWN),
        ("detail", "detail <= 0;", FailureArchetype.UNKNOWN),
        ("wptr", "wptr <= 0;", FailureArchetype.COUNTER_OR_PTR_WRAP),
        ("rd_cnt_q", "rd_cnt_q <= 0;", FailureArchetype.COUNTER_OR_PTR_WRAP),
        ("s_ready", "s_ready <= 0;", FailureArchetype.HANDSHAKE_DROP),
        ("full_q", "full_q <= 1'b0;", FailureArchetype.HANDSHAKE_DROP),
        ("request_q", "request_q <= 0;", FailureArchetype.UNKNOWN),  # trailing boundary
        ("headroom", "headroom <= 0;", FailureArchetype.UNKNOWN),
        ("wptr0", "wptr0 <= 0;", FailureArchetype.COUNTER_OR_PTR_WRAP),  # digit suffix
        ("WPTR", "WPTR <= 0;", FailureArchetype.COUNTER_OR_PTR_WRAP),  # case-insensitive
        ("S_READY", "S_READY <= 0;", FailureArchetype.HANDSHAKE_DROP),
    ],
)
def test_archetype_names_match_whole_segments(leaf: str, text: str, expected: FailureArchetype) -> None:
    assert classify_archetype(leaf, text, is_condition=False) is expected


def test_truncated_reports_share_one_bucket_with_or_without_suspects() -> None:
    report, root = real("case_01_fifo_wrap__directed")
    data = report.model_dump(mode="json")
    data.update(truncated=True, diagnostics=[{"code": "SLICE_DEPTH_LIMIT", "message": "depth"}])
    with_suspects = CausalReport.model_validate(data)
    data.update(suspects=[], assertions=[])
    without = CausalReport.model_validate(data)
    common: dict[str, Any] = dict(test_name="t", artifact_path="a", anchor_source=None, report_path="a/r.json",
                                  sources=SourceIndex(root), trace_scope=V1_SCOPE)
    keys = {sign_report(r, **common).signature.fallback_key for r in (with_suspects, without)}
    assert keys == {"fail:truncated"}


# --------------------------------------------------------------------------
# Phase 3 gate evidence (docs/phase3_gate.md)
# --------------------------------------------------------------------------


def test_each_unique_source_is_parsed_once_per_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Gate "single elaboration": Part 1 never elaborates. It does one
    syntax-only parse per unique (path, SHA-256), however many reports name it.
    41 real reports name 4 files."""
    from src.cluster import canonicalize as canon

    parses: list[str] = []
    original = canon._ParsedSource.__init__

    def counting(self: Any, data: bytes, name: str) -> None:
        parses.append(name)
        original(self, data, name)

    monkeypatch.setattr(canon._ParsedSource, "__init__", counting)
    names = all_real()
    sources: dict[Path, SourceIndex] = {}
    for name in names:
        report, root = real(name)
        sign(name, sources=sources.setdefault(root, SourceIndex(root)))
    assert len(names) == 41
    assert len(parses) == 4 and len(set(parses)) == 4


def _sign_in_worker(job: tuple[str, CausalReport, SourceIndex]) -> SignedArtifact:
    name, report, index = job
    return sign_report(report, test_name=name, artifact_path=name, anchor_source=None,
                       report_path=f"{name}/r.json", sources=index, trace_scope=V1_SCOPE)


@pytest.mark.parametrize("method", ["spawn", "fork"])
def test_warm_indexes_sign_identically_in_worker_processes(method: str) -> None:
    """Gate "ProcessPoolExecutor pickling": warm SourceIndexes and reports go to
    real worker processes (spawn, as on Windows and macOS; fork, as on Linux)
    and the signed results equal the serial ones."""
    import multiprocessing as mp
    from concurrent.futures import ProcessPoolExecutor

    if method not in mp.get_all_start_methods():
        pytest.skip(f"{method} is not available on this platform")
    jobs = []
    serial = []
    sources: dict[Path, SourceIndex] = {}
    for name in all_real()[:12]:
        report, root = real(name)
        index = sources.setdefault(root, SourceIndex(root))
        serial.append(_sign_in_worker((name, report, index)))  # warms the index first
        jobs.append((name, report, index))
    with ProcessPoolExecutor(max_workers=2, mp_context=mp.get_context(method)) as pool:
        pooled = list(pool.map(_sign_in_worker, jobs))
    assert pooled == serial


def test_a_same_register_split_is_linked_both_ways_in_the_report() -> None:
    """§18.3.6 on real data: the FIFO bug's two clusters (lines 38 and 40 of
    `wptr`) each list the other; the other bugs list none; and a report that
    drops the link is rejected."""
    signed = [sign(n) for n in all_real()]
    clusters = group(signed)
    fifo = [c for c in clusters if c.signature.normalized_cone and c.signature.normalized_cone.signal_stem == "wptr"]
    assert len(fifo) == 2
    a, b = fifo
    assert (a.same_register_as, b.same_register_as) == ((b.signature.signature_id,), (a.signature.signature_id,))
    assert all(c.same_register_as == () for c in clusters if c not in fifo)
    counts = {s: sum(m.status is s for c in clusters for m in c.members) for s in MemberStatus}
    data = dict(
        schema_version=1, provenance={"kind": "analysis", "note": "test"}, run_id="r1", commit_sha=None,
        created_at_utc="2026-12-10T00:00:00Z", scanned_artifacts=len(signed), total_artifacts=len(signed),
        localized_count=counts[MemberStatus.LOCALIZED], unlocalized_count=counts[MemberStatus.UNLOCALIZED],
        compile_error_count=counts[MemberStatus.COMPILE_ERROR], timeout_count=counts[MemberStatus.TIMEOUT],
        clusters=[c.model_dump(mode="json") for c in clusters],
    )
    ClusterReport.model_validate(data)
    for cluster in data["clusters"]:  # type: ignore[union-attr]
        cluster["same_register_as"] = []  # type: ignore[index]
    with pytest.raises(ValidationError, match="same_register_as must list exactly"):
        ClusterReport.model_validate(data)
