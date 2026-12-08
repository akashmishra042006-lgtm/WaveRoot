"""Phase 3 Part 1: canonicalization, signatures and grouping (spec §18).

Real Track B reports (``tests/fixtures/cluster/real/``, produced by
``waveroot analyze`` on the mutant variants) are the primary evidence for seed
invariance; synthetic SystemVerilog covers the source-fact rules.
"""

from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path
from typing import Any

import pytest

from src.cluster.canonicalize import (
    CanonicalizationError,
    SourceIndex,
    canonicalize,
    classify_archetype,
    normalize_rtl_path,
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

REPO = Path(__file__).resolve().parents[1]
REAL = REPO / "tests/fixtures/cluster/real"


def real(name: str) -> tuple[CausalReport, Path]:
    """A real report and its analysis source root (the case directory, decision 13)."""
    data = json.loads((REAL / f"{name}.json").read_text())
    return CausalReport.model_validate(data["causal"]), REPO / "benchmarks" / data["case_id"]


def sign(name: str, *, test: str | None = None, sources: SourceIndex | None = None) -> SignedArtifact:
    report, root = real(name)
    return sign_report(
        report,
        test_name=test or name,
        artifact_path=f"runs/{name}",
        anchor_source=AnchorSource.GOLDEN_DIFF,
        report_path=f"runs/{name}/report.json",
        sources=sources or SourceIndex(root),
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


def test_windows_spelling_of_a_real_source_hashes_identically(tmp_path: Path) -> None:
    """A cone built from a Windows-style source path equals the POSIX one."""
    report, root = real("case_01_fifo_wrap__directed")
    posix = canonicalize(report, SourceIndex(root))
    windows_path = normalize_rtl_path("C:\\ci\\case\\rtl\\mutant\\fifo.sv", "C:\\ci\\case")
    windows = posix.model_copy(update={"rtl_file": windows_path})
    assert windows == posix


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
    (tmp_path / "x.sv").write_text(SV)
    digest = hashlib.sha256(SV.encode()).hexdigest()
    return SourceIndex(tmp_path).facts("x.sv", digest, line, end or line)


def test_source_facts_find_module_and_enclosing_conditions(tmp_path: Path) -> None:
    f = facts(tmp_path, 6)
    assert (f.module_name, f.predicate_lines, f.is_condition) == ("outer", (4, 5), False)
    f = facts(tmp_path, 8)  # else-if: both the outer if (false) and the else-if hold
    assert f.predicate_lines == (4, 5, 7)
    assert facts(tmp_path, 11).predicate_lines == (10,)
    assert facts(tmp_path, 7).is_condition  # the else-if line itself is a condition
    f = facts(tmp_path, 18)
    assert (f.module_name, f.predicate_lines) == ("inner", ())


def test_source_facts_refuse_changed_or_missing_sources(tmp_path: Path) -> None:
    (tmp_path / "x.sv").write_text(SV)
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
    cone = canonicalize(report, SourceIndex(root))
    assert (cone.rtl_file, cone.line_start, cone.module_name, cone.signal_stem) == (
        "rtl/mutant/fifo.sv", 38, "fifo", "dut.wptr",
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


def test_two_bugs_in_one_file_at_different_lines_never_collide() -> None:
    report, root = real("case_01_fifo_wrap__directed")
    ids = set()
    for target_line in (38, 40, 44, 46):
        data = report.model_dump(mode="json")
        top = min(data["suspects"], key=lambda s: s["rank"])
        top["location"] = {**top["location"], "line": target_line, "end_line": target_line}
        ids.add(sign_report(
            CausalReport.model_validate(data), test_name="t", artifact_path="a", anchor_source=None,
            report_path="a/r.json", sources=SourceIndex(root),
        ).member.signature_id)
    assert len(ids) == 4


def test_unlocalized_and_changed_sources_go_to_fallback_buckets(tmp_path: Path) -> None:
    report, root = real("case_01_fifo_wrap__directed")
    changed = tmp_path / "rtl/mutant"
    changed.mkdir(parents=True)
    (changed / "fifo.sv").write_text((root / "rtl/mutant/fifo.sv").read_text() + "// edited\n")
    a = sign("case_01_fifo_wrap__directed", sources=SourceIndex(tmp_path))
    assert a.member.status is MemberStatus.UNLOCALIZED
    assert a.signature.fallback_key == "canonicalize:SOURCE_CHANGED"
    assert a.member.detail and "SOURCE_CHANGED" in a.member.detail

    data = report.model_dump(mode="json")
    data.update(nodes=[], edges=[], suspects=[], assertions=[], anchor_node_id=None, truncated=False,
                diagnostics=[{"code": "SLICE_LIMIT", "message": "x"}, {"code": "A_FIRST", "message": "y"}])
    b = sign_report(CausalReport.model_validate(data), test_name="t", artifact_path="a", anchor_source=None,
                    report_path="a/r.json", sources=SourceIndex(root))
    assert (b.member.status, b.signature.fallback_key) == (MemberStatus.UNLOCALIZED, "fail:A_FIRST")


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
    Track B ranks line 40 first for 4 of A's runs, so those runs carry the
    same evidence as B's and share an exact signature: no rank-1 identity can
    separate them. The same-driver rule makes the mix larger, which is why
    it is off by default."""
    signed, truth = [], {}
    for n in [n for n in all_real() if n.startswith("case_01")]:
        a = sign(n, test="A")
        signed.append(a)
        truth[a.member.key()] = "A"
    for f in sorted((TWO_BUG / "reports").glob("*.json")):
        report = CausalReport.model_validate(json.loads(f.read_text())["causal"])
        a = sign_report(report, test_name="B", artifact_path=f"B/{f.stem}", report_path=f"B/{f.stem}/r.json",
                        anchor_source=None, sources=SourceIndex(TWO_BUG))
        assert a.member.status is MemberStatus.LOCALIZED
        signed.append(a)
        truth[a.member.key()] = "B"

    def mix(clusters: Any) -> list[tuple[int, int]]:
        return sorted(
            (sum(truth[m.key()] == "A" for m in c.members), sum(truth[m.key()] == "B" for m in c.members))
            for c in clusters
        )

    assert mix(group(signed)) == [(0, 4), (4, 8), (5, 0)]  # rptr:46 (B), wptr:40 (mixed), wptr:38 (A)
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
        created_at_utc="2026-12-07T00:00:00Z", total_artifacts=len(signed),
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
