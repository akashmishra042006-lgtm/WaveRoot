"""Phase 3 regression-clustering contracts, cluster schema version 1 (spec §18).

These models are additive: they live outside ``src/contracts.py`` so the
schema-1 and Phase 2 models never churn. They reuse schema-1 types where the
meaning is the same (``AnchorSource``, ``CandidateAssertion``, ``Provenance``).

Conventions (normative text is in ``spec.md`` §18):

* A ``RootCauseSignature``'s ``signature_id`` is the first 16 hex digits of the
  SHA-256 of the signature's *identity*, serialized as canonical JSON
  (``canonical_json``). The identity is the cluster schema version, the
  signature kind, the cone's hashed part (``NormalizedCone.identity``: no line
  numbers) and the fallback key, and nothing else: no timestamps, data values,
  seeds, line numbers, absolute paths or labels. The models
  recompute the digest and reject a ``signature_id`` that does not match.
* Every path is a normalized relative POSIX path. Absolute paths, backslashes
  and drive letters are rejected here, so OS-specific spellings cannot reach a
  hash; normalizing them is the producer's job.
* Collections whose order is not meaningful are required to be sorted and
  unique, so a serialized report is byte-identical across runs and platforms.
* Enum values are lowercase in JSON, as in schema 1. Displays may upper-case.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Final, Literal, Protocol, Self

from pydantic import AfterValidator, Field, model_validator

from src.contracts import (
    AnchorSource,
    CandidateAssertion,
    ContractModel,
    Count,
    Identifier,
    PositiveInt,
    Provenance,
    SignalPath,
    Text,
    TimePs,
)

CLUSTER_SCHEMA_VERSION: Final = 1
SIGNATURE_ID_LENGTH: Final = 16

__all__ = [
    "CLUSTER_SCHEMA_VERSION",
    "SIGNATURE_ID_LENGTH",
    "ClusterMember",
    "ClusterReport",
    "DriftStatus",
    "FailureArchetype",
    "FailureCluster",
    "MemberStatus",
    "NormalizedCone",
    "ResolvedSignature",
    "RootCauseSignature",
    "SignatureKind",
    "ActivePredicate",
    "normalize_source_text",
    "statement_occurrence",
    "canonical_json",
    "compute_signature_id",
    "kind_for_status",
    "signature_identity",
]

# --------------------------------------------------------------------------
# Enums
# --------------------------------------------------------------------------


class DriftStatus(StrEnum):
    """History classification of a signature against earlier runs (spec §18.4).

    ``RESOLVED`` never labels a ``FailureCluster``: a resolved signature has no
    current members, so it is listed in ``ClusterReport.resolved`` instead.
    ``UNKNOWN`` means no history was consulted.
    """

    NEW = "new"
    PERSISTENT = "persistent"
    FLAKY = "flaky"
    RESOLVED = "resolved"
    UNKNOWN = "unknown"


class MemberStatus(StrEnum):
    """What the analysis of one failing artifact produced."""

    LOCALIZED = "localized"
    UNLOCALIZED = "unlocalized"
    COMPILE_ERROR = "compile_error"
    TIMEOUT = "timeout"


class SignatureKind(StrEnum):
    """An RTL root cause, or one of the fallback buckets for unlocalized runs."""

    ROOT_CAUSE = "root_cause"
    UNLOCALIZED = "unlocalized"
    COMPILE_ERROR = "compile_error"
    TIMEOUT = "timeout"


class FailureArchetype(StrEnum):
    """Coarse failure class; part of the signature identity.

    A producer must derive it only from seed-invariant facts (RTL structure and
    the failure kind), never from one seed's data values; when it cannot, it
    uses ``UNKNOWN`` rather than risk splitting one bug into two clusters.
    """

    X_PROPAGATION = "x_propagation"
    HANDSHAKE_DROP = "handshake_drop"
    COUNTER_OR_PTR_WRAP = "counter_or_ptr_wrap"
    ARITHMETIC_OVERFLOW = "arithmetic_overflow"
    CONTROL_BRANCH = "control_branch"
    UNKNOWN = "unknown"


_KIND_FOR_STATUS: Final[dict[MemberStatus, SignatureKind]] = {
    MemberStatus.LOCALIZED: SignatureKind.ROOT_CAUSE,
    MemberStatus.UNLOCALIZED: SignatureKind.UNLOCALIZED,
    MemberStatus.COMPILE_ERROR: SignatureKind.COMPILE_ERROR,
    MemberStatus.TIMEOUT: SignatureKind.TIMEOUT,
}


def kind_for_status(status: MemberStatus) -> SignatureKind:
    """The only signature kind a member with ``status`` may be grouped under."""
    return _KIND_FOR_STATUS[status]


# --------------------------------------------------------------------------
# Field types
# --------------------------------------------------------------------------


def _check_relative_posix(value: str) -> str:
    parts = value.split("/")
    if (
        not value
        or value.startswith("/")
        or "\\" in value
        or ":" in value
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise ValueError("path must be a normalized relative POSIX path")
    return value


_UTC_RE: Final = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z")


def _check_utc(value: str) -> str:
    if not _UTC_RE.fullmatch(value):
        raise ValueError("timestamp must be ISO 8601 UTC ending in 'Z'")
    datetime.fromisoformat(value.removesuffix("Z") + "+00:00")  # rejects month 13 etc.
    return value


RelPath = Annotated[str, AfterValidator(_check_relative_posix)]
SignatureId = Annotated[str, Field(pattern=rf"^[0-9a-f]{{{SIGNATURE_ID_LENGTH}}}$")]
CommitSha = Annotated[str, Field(pattern=r"^[0-9a-f]{7,64}$")]
ModuleName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_$]*$")]
UtcTimestamp = Annotated[str, AfterValidator(_check_utc)]


class _Ordered(Protocol):
    def __lt__(self, other: Any, /) -> bool: ...


def _require_sorted_unique[T: _Ordered](values: Sequence[T], what: str) -> None:
    if any(not (a < b) for a, b in zip(values, values[1:], strict=False)):
        raise ValueError(f"{what} must be sorted and unique")


# --------------------------------------------------------------------------
# Signature identity
# --------------------------------------------------------------------------


_LINE_COMMENT: Final = re.compile(r"//[^\n]*")
_BLOCK_COMMENT: Final = re.compile(r"/\*.*?\*/", re.DOTALL)


def normalize_source_text(text: str) -> str:
    """Source text as hashed: comments removed, whitespace runs collapsed to one
    space, trimmed. ``//`` and ``/* */`` inside string literals are also removed
    (rare in RTL; deterministic either way)."""
    text = _BLOCK_COMMENT.sub(" ", text)
    text = _LINE_COMMENT.sub(" ", text)
    return " ".join(text.split())


def statement_occurrence(file_text: str, line_start: int, statement_text: str) -> int:
    """How many times ``statement_text`` already occurs, starting at a token
    boundary, in the normalized text of the file before ``line_start``.

    Separates identical statements in one file without hashing line numbers.
    """
    prefix = normalize_source_text("\n".join(file_text.splitlines()[: line_start - 1]))
    return len(re.findall(rf"(?<![A-Za-z0-9_$]){re.escape(statement_text)}", prefix))


def _check_normalized(value: str) -> str:
    if not value or normalize_source_text(value) != value:
        raise ValueError("source text must be non-empty and normalized (normalize_source_text)")
    return value


SourceText = Annotated[str, AfterValidator(_check_normalized)]


class ActivePredicate(ContractModel):
    """An enclosing condition: its line (for display) and normalized text (hashed)."""

    line: PositiveInt
    text: SourceText


class NormalizedCone(ContractModel):
    """Seed-invariant identity of a localized failure's cause (spec §18.2).

    ``rtl_file`` is the top suspect's file, relative to the analysis source root
    (spec decision 13), and ``line_start``/``line_end`` its span. **Line numbers
    are for display and are not hashed**, so an unrelated edit above the bug
    keeps the id; the statement is identified by ``statement_text`` (the span's
    normalized source) and ``statement_occurrence`` (identical statements
    earlier in the file). ``signal_stem`` is the top suspect's signal path (the
    signal its node drives, not the observed failing signal, which varies by
    seed) with the testbench or simulator root removed (``TOP.``, ``tb.``,
    ``tb_top.``, an unnamed root). ``module_name`` is the defining module of
    the top suspect. ``active_predicates`` are the ``if``/``case``/generate
    conditions that enclose it in the same file, ordered by line.
    """

    rtl_file: RelPath
    line_start: PositiveInt
    line_end: PositiveInt
    module_name: ModuleName
    signal_stem: SignalPath
    statement_text: SourceText
    statement_occurrence: Count
    active_predicates: tuple[ActivePredicate, ...] = ()
    archetype: FailureArchetype

    @model_validator(mode="after")
    def _check_cone(self) -> Self:
        if self.line_end < self.line_start:
            raise ValueError("line_end must not precede line_start")
        _require_sorted_unique([p.line for p in self.active_predicates], "active_predicates (by line)")
        return self

    def driver_key(self) -> tuple[str, str, str, str]:
        """The register this cone's statement drives: file, module, signal and
        archetype. Two clusters with equal keys are "same register" (§18.3.6):
        one bug that Track B ranked differently by seed, or two bugs."""
        return (self.rtl_file, self.module_name, self.signal_stem, self.archetype.value)

    def identity(self) -> dict[str, object]:
        """The hashed part of the cone: everything except line numbers."""
        return {
            "rtl_file": self.rtl_file,
            "module_name": self.module_name,
            "signal_stem": self.signal_stem,
            "statement_text": self.statement_text,
            "statement_occurrence": self.statement_occurrence,
            "predicate_texts": [p.text for p in self.active_predicates],
            "archetype": self.archetype.value,
        }


def canonical_json(value: object) -> str:
    """Canonical JSON for hashing: sorted keys, no whitespace, ASCII only."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def signature_identity(
    kind: SignatureKind, cone: NormalizedCone | None, fallback_key: str | None
) -> dict[str, object]:
    """The hashed content of a signature (spec §18.2). Labels are never part of it."""
    return {
        "cluster_schema_version": CLUSTER_SCHEMA_VERSION,
        "kind": kind.value,
        "normalized_cone": None if cone is None else cone.identity(),
        "fallback_key": fallback_key,
    }


def compute_signature_id(
    kind: SignatureKind, cone: NormalizedCone | None, fallback_key: str | None = None
) -> str:
    digest = hashlib.sha256(canonical_json(signature_identity(kind, cone, fallback_key)).encode("ascii"))
    return digest.hexdigest()[:SIGNATURE_ID_LENGTH]


class RootCauseSignature(ContractModel):
    """A cluster key. ``ROOT_CAUSE`` signatures carry a cone; fallback buckets do not.

    ``fallback_key`` optionally splits a fallback bucket deterministically (for
    example by diagnostic code); it is forbidden on ``ROOT_CAUSE`` signatures.
    """

    schema_version: Literal[1]
    kind: SignatureKind
    signature_id: SignatureId
    normalized_cone: NormalizedCone | None = None
    fallback_key: Identifier | None = None
    human_label: Text

    @classmethod
    def build(
        cls,
        kind: SignatureKind,
        human_label: str,
        *,
        cone: NormalizedCone | None = None,
        fallback_key: str | None = None,
    ) -> RootCauseSignature:
        return cls(
            schema_version=CLUSTER_SCHEMA_VERSION,
            kind=kind,
            signature_id=compute_signature_id(kind, cone, fallback_key),
            normalized_cone=cone,
            fallback_key=fallback_key,
            human_label=human_label,
        )

    @model_validator(mode="after")
    def _check_signature(self) -> Self:
        if self.kind is SignatureKind.ROOT_CAUSE:
            if self.normalized_cone is None:
                raise ValueError("a root_cause signature requires a normalized_cone")
            if self.fallback_key is not None:
                raise ValueError("a root_cause signature carries no fallback_key")
        elif self.normalized_cone is not None:
            raise ValueError(f"a {self.kind.value} bucket carries no normalized_cone")
        expected = compute_signature_id(self.kind, self.normalized_cone, self.fallback_key)
        if self.signature_id != expected:
            raise ValueError(f"signature_id {self.signature_id} does not match its identity ({expected})")
        return self


# --------------------------------------------------------------------------
# Members, clusters, report
# --------------------------------------------------------------------------


class ClusterMember(ContractModel):
    """One failing artifact. ``artifact_path`` is relative to the artifacts root.

    ``signature_id`` is the member's own exact signature; it differs from its
    cluster's only when a near-duplicate merge put it there (spec §18.3).
    """

    test_name: Text
    artifact_path: RelPath
    anchor_source: AnchorSource | None
    fail_time_ps: TimePs | None
    status: MemberStatus
    signature_id: SignatureId
    top_suspect_file: RelPath | None = None
    top_suspect_line: PositiveInt | None = None
    detail: Text | None = None

    def key(self) -> tuple[str, str]:
        return (self.test_name, self.artifact_path)

    @model_validator(mode="after")
    def _check_member(self) -> Self:
        has_suspect = (self.top_suspect_file is not None, self.top_suspect_line is not None)
        if self.status is MemberStatus.LOCALIZED:
            if has_suspect != (True, True):
                raise ValueError("a localized member names its top suspect file and line")
        else:
            if has_suspect != (False, False):
                raise ValueError(f"a {self.status.value} member has no top suspect")
            if self.detail is None:
                raise ValueError(f"a {self.status.value} member must explain itself in detail")
        return self


class FailureCluster(ContractModel):
    signature: RootCauseSignature
    blast_radius: PositiveInt
    affected_modules: tuple[ModuleName, ...] = ()
    drift_status: DriftStatus
    first_seen_commit: CommitSha | None = None
    representative_member: ClusterMember
    representative_report_path: RelPath | None = None
    members: tuple[ClusterMember, ...]
    merged_signature_ids: tuple[SignatureId, ...] = ()
    same_register_as: tuple[SignatureId, ...] = ()
    suggested_sva: CandidateAssertion | None = None

    @model_validator(mode="after")
    def _check_cluster(self) -> Self:
        sig = self.signature
        if self.blast_radius != len(self.members):
            raise ValueError("blast_radius must equal the number of members")
        if self.drift_status is DriftStatus.RESOLVED:
            raise ValueError("a resolved signature is listed in ClusterReport.resolved, not as a cluster")
        _require_sorted_unique(list(self.affected_modules), "affected_modules")
        _require_sorted_unique([m.key() for m in self.members], "members (by test_name, artifact_path)")
        _require_sorted_unique(list(self.merged_signature_ids), "merged_signature_ids")
        _require_sorted_unique(list(self.same_register_as), "same_register_as")
        if self.same_register_as and sig.kind is not SignatureKind.ROOT_CAUSE:
            raise ValueError("only root_cause clusters drive a register")
        for member in self.members:
            if kind_for_status(member.status) is not sig.kind:
                raise ValueError(f"a {member.status.value} member cannot join a {sig.kind.value} cluster")
        merged = sorted({m.signature_id for m in self.members} - {sig.signature_id})
        if list(self.merged_signature_ids) != merged:
            raise ValueError("merged_signature_ids must list exactly the members' other signature ids")
        if merged and sig.kind is not SignatureKind.ROOT_CAUSE:
            raise ValueError("fallback buckets are never merged")
        if self.representative_member not in self.members:
            raise ValueError("representative_member must be one of the members")
        if self.representative_member.signature_id != sig.signature_id:
            raise ValueError("the representative carries the cluster's own signature, not a merged one")
        if sig.kind is SignatureKind.ROOT_CAUSE:
            cone = sig.normalized_cone
            assert cone is not None  # enforced by RootCauseSignature
            # Only the file is checked, not the line span: line numbers are not
            # part of the identity (§18.2.3), so one batch may hold the same bug
            # before and after a line shift, at different lines.
            for member in self.members:
                if member.signature_id == sig.signature_id and not (
                    member.top_suspect_file == cone.rtl_file and member.top_suspect_line is not None
                ):
                    raise ValueError("a member with the cluster's signature has its top suspect in the cone's file")
            if self.representative_report_path is None:
                raise ValueError("a root_cause cluster links its representative report")
            if not self.affected_modules:
                raise ValueError("a root_cause cluster names its affected modules")
        if self.drift_status is DriftStatus.UNKNOWN and self.first_seen_commit is not None:
            raise ValueError("an unknown-drift cluster has no history, so no first_seen_commit")
        return self


class ResolvedSignature(ContractModel):
    """A signature seen in the previous comparable run and absent from this one.

    ``signature_id``, ``kind`` and ``human_label`` are always present.
    ``signature`` (with its normalized source text) is present unless the
    history store was configured to keep no source text (spec §18.4.4); then
    the entry is identified by id and label only.
    """

    signature_id: SignatureId
    kind: SignatureKind
    human_label: Text
    signature: RootCauseSignature | None = None
    last_seen_commit: CommitSha | None = None
    last_blast_radius: PositiveInt

    @model_validator(mode="after")
    def _check_resolved(self) -> Self:
        sig = self.signature
        if sig is not None and (sig.signature_id, sig.kind, sig.human_label) != (
            self.signature_id,
            self.kind,
            self.human_label,
        ):
            raise ValueError("a resolved entry's signature_id, kind and human_label must match its signature")
        return self


class ClusterReport(ContractModel):
    """The output of ``waveroot cluster`` (spec §18.5).

    ``scanned_artifacts`` counts every artifact discovery examined, passing
    ones included, so an empty report can say "0 of 240 failed" rather than
    look the same as a wrong artifacts path. ``total_artifacts`` counts
    failing artifacts only; passing tests are not members. ``clusters`` are
    sorted by ``blast_radius`` descending, then ``signature_id`` ascending;
    ``resolved`` by ``signature_id``.
    """

    schema_version: Literal[1]
    provenance: Provenance
    run_id: Identifier
    commit_sha: CommitSha | None
    branch: Text | None = None
    created_at_utc: UtcTimestamp
    scanned_artifacts: Count
    total_artifacts: Count
    localized_count: Count
    unlocalized_count: Count
    compile_error_count: Count
    timeout_count: Count
    clusters: tuple[FailureCluster, ...] = ()
    resolved: tuple[ResolvedSignature, ...] = ()

    @model_validator(mode="after")
    def _check_report(self) -> Self:
        members = [m for c in self.clusters for m in c.members]
        counts = {status: 0 for status in MemberStatus}
        for member in members:
            counts[member.status] += 1
        declared = {
            MemberStatus.LOCALIZED: self.localized_count,
            MemberStatus.UNLOCALIZED: self.unlocalized_count,
            MemberStatus.COMPILE_ERROR: self.compile_error_count,
            MemberStatus.TIMEOUT: self.timeout_count,
        }
        if counts != declared:
            raise ValueError("per-status counts must match the members")
        if self.total_artifacts != len(members):
            raise ValueError("total_artifacts must equal the number of members")
        if self.scanned_artifacts < self.total_artifacts:
            raise ValueError("scanned_artifacts must be at least total_artifacts")
        keys = [m.key() for m in members]
        if len(set(keys)) != len(keys):
            raise ValueError("an artifact belongs to exactly one cluster")
        order = [(-c.blast_radius, c.signature.signature_id) for c in self.clusters]
        _require_sorted_unique(order, "clusters (by blast_radius desc, signature_id asc)")
        _require_sorted_unique([r.signature_id for r in self.resolved], "resolved")
        owned: set[str] = set()
        for cluster in self.clusters:
            ids = {cluster.signature.signature_id, *cluster.merged_signature_ids}
            if owned & ids:
                raise ValueError("a signature id belongs to exactly one cluster")
            owned |= ids
            if (
                cluster.drift_status is DriftStatus.NEW
                and self.commit_sha is not None
                and cluster.first_seen_commit not in (None, self.commit_sha)
            ):
                raise ValueError("a new cluster is first seen at this report's commit")
        if owned & {r.signature_id for r in self.resolved}:
            raise ValueError("a resolved signature cannot also be a current cluster")
        drivers = {
            c.signature.signature_id: c.signature.normalized_cone.driver_key()
            for c in self.clusters
            if c.signature.normalized_cone is not None
        }
        for cluster in self.clusters:
            own = cluster.signature.signature_id
            expected = sorted(o for o, key in drivers.items() if o != own and key == drivers.get(own))
            if list(cluster.same_register_as) != expected:
                raise ValueError("same_register_as must list exactly the other clusters that drive the same register")
        return self
