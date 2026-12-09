"""Sign one failing artifact: its ``ClusterMember`` and ``RootCauseSignature`` (spec §18).

This is the per-artifact seam Part 2's batch workers call. It is a pure
function of the report, the artifact's identity and the RTL sources; it never
reads clocks, history or other artifacts.

* A ``fail`` report whose rank-1 suspect canonicalizes becomes a ``localized``
  member under a ``root_cause`` signature.
* Any other report becomes an ``unlocalized`` member in a fallback bucket keyed
  ``<status>:<code>``. The code is the smallest diagnostic code (or the
  canonicalization refusal code), so the bucket does not depend on diagnostic
  order.
* A **truncated** ``fail`` report is ``unlocalized`` by default, keyed
  ``fail:truncated``, with Track B's rank-1 line kept in ``detail``. A
  truncated slice's missing nodes are not evidence of irrelevance (spec §12),
  so its rank-1 is only the nearest site to the failure. On PicoRV32, bugs 1
  and 3 both rank ``picorv32.v:1961`` (a downstream store path) first in
  5,000-node truncated slices, and clustering them as one root cause merged two
  bugs (P1-T3). ``localize_truncated=True`` keeps such reports localized.
* ``compile_error`` and ``timeout`` artifacts have no report
  (:func:`sign_without_report`).

A ``pass`` report is not a failure and is refused.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from src.cluster.canonicalize import (
    CanonicalizationError,
    SourceIndex,
    canonicalize,
    normalize_rtl_path,
    suspect_profile,
    top_suspect,
)
from src.cluster.contracts import (
    ClusterMember,
    MemberStatus,
    NormalizedCone,
    RootCauseSignature,
    SignatureKind,
    kind_for_status,
)
from src.contracts import AnalysisStatus, AnchorSource, AssertionValidation, CandidateAssertion, CausalReport

__all__ = [
    "SignedArtifact",
    "fallback_signature",
    "root_cause_signature",
    "sign_report",
    "sign_without_report",
]


@dataclass(frozen=True)
class SignedArtifact:
    """One artifact, ready for grouping.

    ``profile`` is the top-5 ``(file, line)`` suspect set used only for
    near-duplicate merging; ``cone_size`` (nodes plus edges) and ``truncated``
    rank representatives. None of them enter the signature.
    """

    member: ClusterMember
    signature: RootCauseSignature
    report_path: str | None
    profile: frozenset[tuple[str, int]] = frozenset()
    cone_size: int = 0
    truncated: bool = False
    assertion: CandidateAssertion | None = None


def root_cause_signature(cone: NormalizedCone) -> RootCauseSignature:
    span = f"{cone.line_start}" if cone.line_start == cone.line_end else f"{cone.line_start}-{cone.line_end}"
    file = cone.rtl_file.rsplit("/", 1)[-1]
    label = f"{cone.archetype.value}: {cone.module_name}.{cone.signal_stem.rsplit('.', 1)[-1]} at {file}:{span}"
    return RootCauseSignature.build(SignatureKind.ROOT_CAUSE, label, cone=cone)


def fallback_signature(status: MemberStatus, fallback_key: str | None = None) -> RootCauseSignature:
    kind = kind_for_status(status)
    if kind is SignatureKind.ROOT_CAUSE:
        raise ValueError("a localized member has a root_cause signature, not a fallback bucket")
    label = kind.value.replace("_", " ") + (f" ({fallback_key})" if fallback_key else "")
    return RootCauseSignature.build(kind, label, fallback_key=fallback_key)


def _best_assertion(report: CausalReport) -> CandidateAssertion | None:
    order = {AssertionValidation.VALIDATED: 0, AssertionValidation.CANDIDATE: 1}
    usable = [a for a in report.assertions if a.validation in order]
    return min(usable, key=lambda a: (order[a.validation], a.id)) if usable else None


def _fallback_key(report: CausalReport) -> str:
    codes = sorted(d.code for d in report.diagnostics)
    return f"{report.status.value}:{codes[0]}" if codes else report.status.value


def sign_report(
    report: CausalReport,
    *,
    test_name: str,
    artifact_path: str,
    anchor_source: AnchorSource | None,
    report_path: str,
    sources: SourceIndex,
    artifacts_root: str | None = None,
    trace_scope: str | None = None,
    testbench_roots: Iterable[str] = (),
    unnamed_root: str | None = None,
    localize_truncated: bool = False,
) -> SignedArtifact:
    """Sign an artifact that has a ``CausalReport``.

    ``artifact_path`` and ``report_path`` may be absolute (any OS spelling) when
    ``artifacts_root`` is given; they are stored relative to it.

    Pass the analysis's declared ``trace_scope`` (the DUT instance's trace
    path) so the signal stem is DUT-relative. Without it, only
    ``unnamed_root`` and explicitly passed ``testbench_roots`` (for example
    ``DEFAULT_TESTBENCH_ROOTS``) are stripped. ``declared_trace_scope`` builds
    the scope from a run record.

    Every problem with the report's *content* becomes an ``unlocalized``
    member, never an exception. Only caller errors raise:

    - ``ValueError`` for a ``pass`` report (never a member; count it toward
      ``scanned_artifacts`` instead);
    - ``CanonicalizationError`` (``PATH_OUTSIDE_ROOT`` or ``PATH_UNSUPPORTED``)
      when ``artifact_path`` or ``report_path`` is not a usable path under
      ``artifacts_root``. Part 2 turns that into a
      ``sign_without_report(UNLOCALIZED, fallback_key="discovery:<CODE>")``
      member for that one artifact (#91 review).
    """
    if report.status is AnalysisStatus.PASS:
        raise ValueError("a passing report is not a cluster member")
    artifact_rel = normalize_rtl_path(artifact_path, artifacts_root)
    report_rel = normalize_rtl_path(report_path, artifacts_root)
    fail_time = report.failure.observation.time_ps if report.failure is not None else None

    def member(status: MemberStatus, sig: RootCauseSignature, **extra: str | int | None) -> ClusterMember:
        return ClusterMember.model_validate(
            dict(
                test_name=test_name,
                artifact_path=artifact_rel,
                anchor_source=anchor_source,
                fail_time_ps=fail_time,
                status=status,
                signature_id=sig.signature_id,
                **extra,
            )
        )

    if report.truncated and not localize_truncated:
        # One bucket per status for every truncated report, with or without
        # suspects, so one test's truncated runs never split two ways.
        sig = fallback_signature(MemberStatus.UNLOCALIZED, f"{report.status.value}:truncated")
        codes = ", ".join(sorted({d.code for d in report.diagnostics})) or "no diagnostic"
        if report.suspects:
            top = min(report.suspects, key=lambda s: s.rank)
            paths = {s.id: s.path for s in report.sources}
            where = f"{paths[top.location.source_id]}:{top.location.line}" if top.location else "no location"
            detail = f"slice truncated ({codes}); Track B's rank-1 suspect {where} is not used as a root cause"
        else:
            detail = f"slice truncated ({codes}); no suspects"
        return SignedArtifact(
            member(MemberStatus.UNLOCALIZED, sig, detail=detail), sig, report_rel, truncated=True
        )
    try:
        cone = canonicalize(
            report, sources, trace_scope=trace_scope, testbench_roots=testbench_roots, unnamed_root=unnamed_root
        )
    except CanonicalizationError as error:
        if error.code == "NOT_LOCALIZED":
            key = _fallback_key(report)
            detail = "; ".join(f"{d.code}: {d.message}" for d in report.diagnostics) or f"{report.status.value}"
        else:
            key = f"canonicalize:{error.code}"
            detail = f"{error.code}: {error}"
        sig = fallback_signature(MemberStatus.UNLOCALIZED, key)
        return SignedArtifact(
            member(MemberStatus.UNLOCALIZED, sig, detail=detail), sig, report_rel, truncated=report.truncated
        )
    sig = root_cause_signature(cone)
    suspect = top_suspect(report)
    return SignedArtifact(
        member(
            MemberStatus.LOCALIZED,
            sig,
            top_suspect_file=cone.rtl_file,
            top_suspect_line=suspect.location.line if suspect.location else None,
        ),
        sig,
        report_rel,
        profile=suspect_profile(report),
        cone_size=len(report.nodes) + len(report.edges),
        truncated=report.truncated,
        assertion=_best_assertion(report),
    )


def sign_without_report(
    status: MemberStatus,
    *,
    test_name: str,
    artifact_path: str,
    detail: str,
    anchor_source: AnchorSource | None = None,
    fail_time_ps: int | None = None,
    fallback_key: str | None = None,
    artifacts_root: str | None = None,
) -> SignedArtifact:
    """Sign a ``compile_error``, ``timeout`` or report-less ``unlocalized`` artifact.

    Raises the same ``CanonicalizationError`` as ``sign_report`` when
    ``artifact_path`` is not a usable path under ``artifacts_root``, so a
    caller bucketing a *path* problem must pass a path that is valid (for
    example the artifact's directory as discovery found it, relative).
    """
    if status is MemberStatus.LOCALIZED:
        raise ValueError("a localized member needs its CausalReport (sign_report)")
    sig = fallback_signature(status, fallback_key)
    member = ClusterMember(
        test_name=test_name,
        artifact_path=normalize_rtl_path(artifact_path, artifacts_root),
        anchor_source=anchor_source,
        fail_time_ps=fail_time_ps,
        status=status,
        signature_id=sig.signature_id,
        detail=detail,
    )
    return SignedArtifact(member, sig, None)
