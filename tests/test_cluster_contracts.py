"""Phase 3 cluster contracts (spec §18) and the hand-authored mock fixture.

These cover the shared models only. They are not evidence that clustering,
discovery or drift tracking work: no producer exists yet.
"""

from __future__ import annotations

import ast
import copy
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from src.cluster.contracts import (
    ClusterMember,
    ClusterReport,
    FailureArchetype,
    MemberStatus,
    NormalizedCone,
    RootCauseSignature,
    SignatureKind,
    ActivePredicate,
    normalize_source_text,
    statement_occurrence,
    canonical_json,
    compute_signature_id,
    kind_for_status,
    signature_identity,
)

REPO = Path(__file__).resolve().parents[1]
FIXTURE = REPO / "tests/fixtures/cluster/mock_cluster_report.json"


def raw() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(FIXTURE.read_text())
    return data


def cone(**overrides: Any) -> NormalizedCone:
    fields: dict[str, Any] = dict(
        rtl_file="rtl/fifo.sv",
        line_start=37,
        line_end=38,
        module_name="fifo",
        signal_stem="dut.wptr",
        statement_text="wptr <= {wptr[2], 2'b00};",
        statement_occurrence=0,
        active_predicates=(ActivePredicate(line=35, text="push"),),
        archetype=FailureArchetype.COUNTER_OR_PTR_WRAP,
    )
    fields.update(overrides)
    return NormalizedCone(**fields)


def rejects(data: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        ClusterReport.model_validate(data)


# --------------------------------------------------------------------------
# The fixture
# --------------------------------------------------------------------------


def test_fixture_is_twelve_runs_in_three_clusters() -> None:
    report = ClusterReport.model_validate_json(FIXTURE.read_text())
    assert (report.scanned_artifacts, report.total_artifacts) == (40, 12)
    assert [c.blast_radius for c in report.clusters] == [7, 3, 2]
    kinds = [c.signature.kind for c in report.clusters]
    assert kinds == [SignatureKind.ROOT_CAUSE, SignatureKind.ROOT_CAUSE, SignatureKind.TIMEOUT]
    archetypes = [c.signature.normalized_cone.archetype for c in report.clusters[:2] if c.signature.normalized_cone]
    assert archetypes == [FailureArchetype.COUNTER_OR_PTR_WRAP, FailureArchetype.HANDSHAKE_DROP]
    assert (report.localized_count, report.timeout_count) == (10, 2)
    assert len(report.clusters[1].merged_signature_ids) == 1  # one near-duplicate merge, visible
    assert len(report.resolved) == 1
    assert report.provenance.kind.value == "synthetic_fixture"


def test_fixture_round_trips_byte_identically() -> None:
    text = FIXTURE.read_text()
    report = ClusterReport.model_validate_json(text)
    assert json.dumps(report.model_dump(mode="json"), indent=2) + "\n" == text


def test_fixture_signature_ids_are_recomputable() -> None:
    report = ClusterReport.model_validate_json(FIXTURE.read_text())
    for cluster in report.clusters:
        sig = cluster.signature
        assert sig.signature_id == compute_signature_id(sig.kind, sig.normalized_cone, sig.fallback_key)


# --------------------------------------------------------------------------
# Signature identity
# --------------------------------------------------------------------------


def test_signature_hash_is_pinned() -> None:
    """Changing canonicalization changes every stored signature: bump the schema instead."""
    c = cone()
    assert canonical_json(signature_identity(SignatureKind.ROOT_CAUSE, c, None)) == (
        '{"cluster_schema_version":1,"fallback_key":null,"kind":"root_cause",'
        '"normalized_cone":{"archetype":"counter_or_ptr_wrap","module_name":"fifo",'
        '"predicate_texts":["push"],"rtl_file":"rtl/fifo.sv","signal_stem":"dut.wptr",'
        '"statement_occurrence":0,"statement_text":"wptr <= {wptr[2], 2\'b00};"}}'
    )
    assert compute_signature_id(SignatureKind.ROOT_CAUSE, c) == "56103a1d905690c3"
    assert compute_signature_id(SignatureKind.TIMEOUT, None) == "7beb139604852ae8"


def test_label_is_not_part_of_the_identity() -> None:
    a = RootCauseSignature.build(SignatureKind.ROOT_CAUSE, "one label", cone=cone())
    b = RootCauseSignature.build(SignatureKind.ROOT_CAUSE, "another label", cone=cone())
    assert a.signature_id == b.signature_id


@pytest.mark.parametrize(
    "change",
    [
        {"rtl_file": "rtl/fifo2.sv"},
        {"module_name": "fifo2"},
        {"signal_stem": "dut.full"},
        {"statement_text": "wptr <= {~wptr[2], 2'b00};"},
        {"statement_occurrence": 1},
        {"active_predicates": ()},
        {"active_predicates": (ActivePredicate(line=35, text="pop"),)},
        {"archetype": FailureArchetype.UNKNOWN},
    ],
)
def test_every_hashed_cone_field_is_part_of_the_identity(change: dict[str, Any]) -> None:
    assert compute_signature_id(SignatureKind.ROOT_CAUSE, cone(**change)) != compute_signature_id(
        SignatureKind.ROOT_CAUSE, cone()
    )


def test_line_numbers_are_not_part_of_the_identity() -> None:
    """An unrelated edit above the bug moves every line; the id must not change."""
    moved = cone(line_start=52, line_end=53, active_predicates=(ActivePredicate(line=50, text="push"),))
    assert compute_signature_id(SignatureKind.ROOT_CAUSE, moved) == compute_signature_id(
        SignatureKind.ROOT_CAUSE, cone()
    )


def test_source_text_normalization_and_occurrence() -> None:
    assert normalize_source_text("  a  <=\n\tb; // note\n /* x\n y */ ") == "a <= b;"
    with pytest.raises(ValidationError, match="normalized"):
        cone(statement_text="wptr  <= 0;")
    with pytest.raises(ValidationError, match="normalized"):
        ActivePredicate(line=1, text="")
    text = "q <= 0;\nx_q <= 0;\n// q <= 0;\nq <= 0;\nq <= 0;\n"
    assert statement_occurrence(text, 1, "q <= 0;") == 0
    assert statement_occurrence(text, 4, "q <= 0;") == 1  # not x_q (token boundary), not the comment
    assert statement_occurrence(text, 5, "q <= 0;") == 2


def test_fallback_buckets_differ_by_kind_and_key() -> None:
    ids = {
        compute_signature_id(kind, None, key)
        for kind in (SignatureKind.UNLOCALIZED, SignatureKind.TIMEOUT, SignatureKind.COMPILE_ERROR)
        for key in (None, "SLICE_LIMIT")
    }
    assert len(ids) == 6


def test_tampered_signature_id_is_rejected() -> None:
    sig = RootCauseSignature.build(SignatureKind.ROOT_CAUSE, "x", cone=cone())
    data = sig.model_dump(mode="json")
    data["signature_id"] = "0" * 16
    with pytest.raises(ValidationError, match="does not match its identity"):
        RootCauseSignature.model_validate(data)


def test_root_cause_needs_a_cone_and_fallbacks_forbid_one() -> None:
    with pytest.raises(ValidationError, match="requires a normalized_cone"):
        RootCauseSignature.build(SignatureKind.ROOT_CAUSE, "x")
    with pytest.raises(ValidationError, match="carries no normalized_cone"):
        RootCauseSignature.build(SignatureKind.TIMEOUT, "x", cone=cone())
    with pytest.raises(ValidationError, match="carries no fallback_key"):
        RootCauseSignature.build(SignatureKind.ROOT_CAUSE, "x", cone=cone(), fallback_key="K")


@pytest.mark.parametrize(
    "path",
    ["/abs/rtl/fifo.sv", "rtl\\fifo.sv", "C:/rtl/fifo.sv", "rtl/../fifo.sv", "./rtl/fifo.sv", "rtl//fifo.sv", ""],
)
def test_os_specific_paths_cannot_reach_a_hash(path: str) -> None:
    with pytest.raises(ValidationError, match="relative POSIX"):
        cone(rtl_file=path)


def test_cone_rejects_unsorted_predicates_and_inverted_spans() -> None:
    lines = (ActivePredicate(line=35, text="push"), ActivePredicate(line=31, text="!rst_n"))
    with pytest.raises(ValidationError, match="sorted and unique"):
        cone(active_predicates=lines)
    with pytest.raises(ValidationError, match="sorted and unique"):
        cone(active_predicates=(lines[0], lines[0]))
    with pytest.raises(ValidationError, match="must not precede"):
        cone(line_start=40, line_end=38)
    with pytest.raises(ValidationError):
        cone(signal_stem="TOP.dut out")


# --------------------------------------------------------------------------
# Members
# --------------------------------------------------------------------------


def member(**overrides: Any) -> ClusterMember:
    fields: dict[str, Any] = dict(
        test_name="t",
        artifact_path="t/seed_1",
        anchor_source="golden_diff",
        fail_time_ps="1000",
        status="localized",
        signature_id="0123456789abcdef",
        top_suspect_file="rtl/fifo.sv",
        top_suspect_line=37,
    )
    fields.update(overrides)
    return ClusterMember.model_validate(fields)


def test_member_status_rules() -> None:
    assert member().status is MemberStatus.LOCALIZED
    with pytest.raises(ValidationError, match="names its top suspect"):
        member(top_suspect_line=None)
    with pytest.raises(ValidationError, match="has no top suspect"):
        member(status="timeout", detail="slow")
    with pytest.raises(ValidationError, match="explain itself"):
        member(status="unlocalized", top_suspect_file=None, top_suspect_line=None)
    ok = member(status="compile_error", top_suspect_file=None, top_suspect_line=None,
                anchor_source=None, fail_time_ps=None, detail="verilator: syntax error")
    assert kind_for_status(ok.status) is SignatureKind.COMPILE_ERROR
    with pytest.raises(ValidationError):
        member(fail_time_ps=1.5)
    with pytest.raises(ValidationError):
        member(extra_field=1)


# --------------------------------------------------------------------------
# Clusters and the report
# --------------------------------------------------------------------------


def test_blast_radius_must_count_members() -> None:
    data = raw()
    data["clusters"][0]["blast_radius"] = 6
    rejects(data, "blast_radius must equal")


def test_resolved_is_not_a_cluster_drift() -> None:
    data = raw()
    data["clusters"][0]["drift_status"] = "resolved"
    rejects(data, "listed in ClusterReport.resolved")


def test_unknown_drift_has_no_first_seen_commit() -> None:
    data = raw()
    data["clusters"][0]["drift_status"] = "unknown"
    rejects(data, "no first_seen_commit")


def test_members_cannot_join_the_wrong_kind() -> None:
    data = raw()
    timeout_member = data["clusters"][2]["members"][0]
    data["clusters"][0]["members"].append(timeout_member)
    data["clusters"][0]["blast_radius"] += 1
    rejects(data, "cannot join a root_cause cluster")


def test_merged_ids_must_be_disclosed_exactly() -> None:
    data = raw()
    data["clusters"][1]["merged_signature_ids"] = []
    rejects(data, "merged_signature_ids must list exactly")


def test_fallback_buckets_are_never_merged() -> None:
    data = raw()
    bucket = data["clusters"][2]
    other = "f" * 16
    bucket["members"][1]["signature_id"] = other
    bucket["merged_signature_ids"] = [other]
    rejects(data, "never merged")


def test_representative_rules() -> None:
    data = raw()
    data["clusters"][0]["representative_member"] = data["clusters"][1]["members"][0]
    rejects(data, "must be one of the members")
    data = raw()
    merged = next(
        m for m in data["clusters"][1]["members"]
        if m["signature_id"] != data["clusters"][1]["signature"]["signature_id"]
    )
    data["clusters"][1]["representative_member"] = merged
    rejects(data, "not a merged one")
    data = raw()
    data["clusters"][0]["representative_report_path"] = None
    rejects(data, "links its representative report")


def test_members_with_the_cluster_signature_agree_with_its_cone() -> None:
    data = raw()
    first = data["clusters"][0]["members"][0]
    first["top_suspect_file"] = "rtl/other.sv"
    data["clusters"][0]["representative_member"] = first
    rejects(data, "top suspect in the cone's file")


def test_members_of_one_signature_may_sit_at_different_lines() -> None:
    """Line numbers are not hashed: the same bug before and after a line shift
    (one batch spanning two commits) is one cluster, at two lines."""
    data = raw()
    cone = data["clusters"][0]["signature"]["normalized_cone"]
    for member in data["clusters"][0]["members"][1:]:
        member["top_suspect_line"] = cone["line_end"] + 10  # outside the cone's span (Akash, #91)
    assert ClusterReport.model_validate(data).clusters[0].blast_radius == 7


def test_merged_members_may_name_another_file() -> None:
    """The file check binds only members carrying the cluster's own signature;
    a near-duplicate merged in keeps its own top suspect, wherever it is."""
    data = raw()
    own = data["clusters"][1]["signature"]["signature_id"]
    merged = [m for m in data["clusters"][1]["members"] if m["signature_id"] != own]
    assert merged
    merged[0]["top_suspect_file"] = "rtl/other.sv"
    assert ClusterReport.model_validate(data).clusters[1].merged_signature_ids


def test_same_register_links_are_recomputed_from_the_cones() -> None:
    """§18.3.6: the fixture's clusters drive different registers, so none may
    claim a link; a fallback bucket never drives one."""
    assert all(c.same_register_as == () for c in ClusterReport.model_validate_json(FIXTURE.read_text()).clusters)
    data = raw()
    data["clusters"][0]["same_register_as"] = [data["clusters"][1]["signature"]["signature_id"]]
    rejects(data, "same_register_as must list exactly")
    data = raw()
    data["clusters"][2]["same_register_as"] = [data["clusters"][0]["signature"]["signature_id"]]
    rejects(data, "only root_cause clusters drive a register")


def test_members_are_sorted() -> None:
    data = raw()
    data["clusters"][0]["members"].reverse()
    rejects(data, "members .by test_name, artifact_path. must be sorted")


def test_clusters_are_sorted_by_blast_radius_then_id() -> None:
    data = raw()
    data["clusters"].reverse()
    rejects(data, "blast_radius desc")


def test_counts_must_match_members() -> None:
    for field, delta in (("localized_count", 1), ("timeout_count", -1), ("total_artifacts", 1)):
        data = raw()
        data[field] += delta
        rejects(data, "must (match|equal)")


def test_scanned_artifacts_cover_the_failing_ones() -> None:
    data = raw()
    data["scanned_artifacts"] = 11
    rejects(data, "scanned_artifacts must be at least total_artifacts")
    del data["scanned_artifacts"]
    rejects(data, "scanned_artifacts")


def test_an_artifact_belongs_to_one_cluster() -> None:
    data = raw()
    dup = copy.deepcopy(data["clusters"][2]["members"][0])
    data["clusters"][2]["members"][1] = dup
    rejects(data, "sorted and unique")


def test_a_signature_cannot_be_current_and_resolved() -> None:
    data = raw()
    sig = data["clusters"][0]["signature"]
    data["resolved"][0].update(signature=sig, signature_id=sig["signature_id"], kind=sig["kind"],
                               human_label=sig["human_label"])
    rejects(data, "cannot also be a current cluster")


def test_resolved_entry_without_source_text_is_valid() -> None:
    """A history store configured to keep no source text (§18.4.4) still
    reports resolved bugs, by id and label."""
    data = raw()
    data["resolved"][0]["signature"] = None
    entry = ClusterReport.model_validate(data).resolved[0]
    assert entry.signature is None and entry.human_label


def test_resolved_entry_must_agree_with_its_signature() -> None:
    for field, value in (("signature_id", "0" * 16), ("human_label", "other"), ("kind", "timeout")):
        data = raw()
        data["resolved"][0][field] = value
        rejects(data, "must match its signature")


def test_new_cluster_is_first_seen_at_this_commit() -> None:
    data = raw()
    data["clusters"][1]["first_seen_commit"] = "a1b2c3d4e5f6"
    rejects(data, "first seen at this report's commit")


@pytest.mark.parametrize("stamp", ["2026-12-07 06:00:00Z", "2026-12-07T06:00:00+00:00", "2026-13-07T06:00:00Z"])
def test_created_at_is_utc_iso(stamp: str) -> None:
    data = raw()
    data["created_at_utc"] = stamp
    rejects(data, "ISO 8601 UTC|valid date|month")


def test_empty_report_is_valid_and_says_what_was_scanned() -> None:
    """Nothing failed (scanned 40) and nothing found (scanned 0) are different reports."""
    data = raw()
    data.update(clusters=[], resolved=[], total_artifacts=0, localized_count=0, timeout_count=0)
    assert ClusterReport.model_validate(data).scanned_artifacts == 40
    data["scanned_artifacts"] = 0
    assert ClusterReport.model_validate(data).clusters == ()


def test_contracts_import_no_track_package() -> None:
    tree = ast.parse((REPO / "src/cluster/contracts.py").read_text())
    imported = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    } | {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    assert not {m for m in imported if m.startswith(("src.waveform", "src.causal", "src.app", "src.hooks"))}
