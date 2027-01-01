"""Cluster a regression's artifacts into a ``ClusterReport`` (spec §18; Phase 3 Part 2).

``build_cluster_report(artifacts_dir, options)`` is the seam ``waveroot cluster
ARTIFACTS_DIR`` calls (#94):

1. **Discover** every artifact (``src.cluster.discovery``). Nothing scanned is
   ``BatchUnusableError`` (exit 2).
2. **Sign** each failing artifact through Part 1's seam (``sign_report`` /
   ``sign_without_report``), ``options.workers`` at a time:

   * a run record carries its own ``CausalReport``; it is signed against its
     case directory (``ARTIFACTS_DIR/cases/<case_id>`` or ``options.case_dirs``)
     with the trace scope the analysis declared (the record's trace prefix,
     the manifest's top and DUT instance, as ``src/app/adapters.py`` built it);
   * a saved bare ``CausalReport`` is signed against ``options.rtl``'s source
     root and ``options.trace_scope``;
   * an anchor capture is resolved and analyzed with Track C's
     ``resolve_anchor``, which runs Track B in a killable child process bounded
     by ``options.trace_timeout_s`` (``src/app/bounded.py``). Its report is
     written to ``ARTIFACTS_DIR/.waveroot/clusters/reports/<run_id>/<the
     capture's own relative path>`` when it is a cluster's representative, so
     ``representative_report_path`` names a file inside the artifacts root. The
     file is written 0600 and atomically, and ``.waveroot/`` gets a
     ``.gitignore`` (``src.private_output``): it holds the design's names and
     statements. A read-only artifacts folder therefore makes a batch with
     anchor representatives unusable (exit 2).

   One artifact that is unreadable, fails to build, times out or raises
   becomes a member of its fallback bucket with a ``detail``; it never aborts
   the batch (spec §18.5.5).
3. **Group** with Part 1's ``group``.
4. **Drift**: with ``options.db``, classify against and record into the
   history store in one transaction (``src.cluster.store``); without it every
   cluster's drift is ``unknown``. History uses each report's individual
   signature. A cluster whose member identity changed under joint ranking
   has unknown drift because its displayed identity depends on its peers.

``run_id`` defaults to ``<created_at_utc, compact>-<8 hex>``, the hex being a
hash of the creation time, branch, commit, the options that change the result
and every scanned artifact's path and bytes: the same inputs give the same
report (spec §18.5.4). Recording the same run twice in one history database is
refused as a duplicate ``run_id``.

Workers are threads. Track B's expensive work already runs in a separate,
killable interpreter per artifact (the ``src/app/bounded.py`` convention:
``subprocess``, never ``fork`` or ``multiprocessing``), so no pyslang object
crosses a process boundary and a stuck analysis is killed at its deadline
rather than leaving a zombie pool worker. Signing (a syntax-only parse of each
source file, cached per source root) is cheap and runs under a lock.

The design is elaborated once per batch (gate G2b, P2-T1): every anchor
capture shares ``BuildOptions.rtl``/``top``, so the first capture to need it
builds the design graph (``src/cluster/elaborate.py``, bounded by
``trace_timeout_s``) and each capture's Track B child loads that graph through
``AnalysisInputs.design_graph`` instead of elaborating. A failed elaboration
is reported for every capture, as before, without being repeated. Run records
and saved reports need no elaboration.

Simulator log runs (P2-T4; only with ``--config`` declaring ``log_runs``) go
through Track C's ``resolve_log`` with the same shared graph, and with the
``AssertionIndex`` built from the same one compilation, with the configured
include directories and defines (``LogInputs.assertion_index``). A failed
build is a ``compile_error`` member; a missing or unloadable trace is
``log:NO_WAVEFORM``, ``log:AMBIGUOUS_WAVEFORM`` or ``log:INVALID_INPUT``, and
one reached through a link out of the artifacts directory is
``log:WAVEFORM_OUTSIDE_ROOT``; a resolver refusal is ``log:<status>:<code>``,
as for anchors.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from src.app.anchor import AnalysisInputs, AnchorInputError, AnchorOutcome, resolve_anchor, rtl_sources
from src.app.log_anchor import LogInputs, resolve_log
from src.app.service import CaseManifest, ManifestError, load_manifest
from src.cluster.canonicalize import CanonicalizationError, SourceFacts, SourceIndex, declared_trace_scope
from src.cluster.contracts import (
    CLUSTER_SCHEMA_VERSION,
    ClusterMember,
    ClusterReport,
    FailureCluster,
    MemberStatus,
    ResolvedSignature,
    RootCauseSignature,
)
from src.cluster.discovery import OUTPUT_DIR, Artifact, ArtifactKind, Discovery, LogRuns, discover
from src.cluster.elaborate import SharedGraph, build_shared_graph
from src.cluster.grouper import group
from src.cluster.options import BatchUnusableError, BuildOptions
from src.cluster.signature import SignedArtifact, sign_report, sign_without_report
from src.cluster.store import HistoryStore, TestOutcome
from src.contracts import AnalysisStatus, AnchorSource, CausalReport, Provenance, ProvenanceKind, SamplingPhase
from src.hooks.log_parser import LogConfigError, LogRunsConfig, WaverootConfig, load_config
from src.private_output import protect_state_dir, write_private
from src.repair_order import order_batch

if TYPE_CHECKING:  # Track B stays lazily imported
    from src.causal.anchor_lookup import AssertionIndex

__all__ = ["BuildOptions", "as_build_options", "build_cluster_report", "sign_artifact", "signed_batch"]

_COMMIT_CHARS: Final = frozenset("0123456789abcdef")
# Track C's analysis diagnostic for a Track B run stopped at its time limit.
CAUSAL_TIMEOUT: Final = "CAUSAL_TIMEOUT"


class _LockedSourceIndex(SourceIndex):
    """Part 1's ``SourceIndex``, safe to share between worker threads."""

    def __init__(self, source_root: Path) -> None:
        super().__init__(source_root)
        self._lock = threading.Lock()

    def facts(self, path: str, sha256: str, line_start: int, line_end: int) -> SourceFacts:
        with self._lock:
            return super().facts(path, sha256, line_start, line_end)


@dataclass(frozen=True)
class _CaseContext:
    directory: Path
    manifest: CaseManifest


class _Context:
    """Shared, thread-safe state for one batch."""

    def __init__(
        self, root: Path, options: BuildOptions, run_id: str, *,
        graphs: Path | None = None, log_runs: LogRunsConfig | None = None,
    ) -> None:
        self.root = root
        self.options = options
        self.run_id = run_id
        self.log_runs = log_runs
        self._graphs = graphs
        self._graph_lock = threading.Lock()
        self._graph: SharedGraph | None = None
        self._lock = threading.Lock()
        self._indexes: dict[Path, _LockedSourceIndex] = {}
        self._cases: dict[str, _CaseContext | None] = {}
        self.analyzed: dict[str, CausalReport] = {}  # planned report path -> report (anchors)
        # artifact path -> its report and how to sign it again with another order
        # Original signatures only for artifacts whose ID changes in joint ranking.
        self.individual: dict[str, RootCauseSignature] = {}
        self.localized: dict[str, tuple[CausalReport, Callable[[CausalReport], SignedArtifact]]] = {}

    def shared_graph(self) -> SharedGraph | None:
        """The batch's one compilation, built on first use (gate G2b): the
        design graph for every artifact and, in a batch with simulator logs,
        the assertion index from the same compilation.

        ``None`` (each artifact elaborates, as before) when there is no
        directory for it or the RTL arguments themselves are unusable, which
        every artifact then reports as its own input error.
        """
        options, runs = self.options, self.log_runs
        if self._graphs is None or not options.rtl or (options.trace_scope is None and runs is None):
            return None
        with self._graph_lock:  # other workers wait for the one build
            if self._graph is None:
                try:
                    files, root = rtl_sources(options.rtl)
                except AnchorInputError:
                    return None
                # The same files, roots and preprocessor settings analyze_resolved
                # and resolve_log give Track B.
                source_root = options.rtl_root.resolve() if options.rtl_root else root
                self._graph = build_shared_graph(
                    files, source_root, options.top, self._graphs, timeout_s=options.trace_timeout_s,
                    include_dirs=self.include_dirs(), defines=self.defines(),
                    index_root=root if runs is not None else None,
                )
            return self._graph

    def include_dirs(self) -> tuple[Path, ...]:
        """``log_runs.include_dirs``, relative to the config file."""
        config, runs = self.options.config, self.log_runs
        if config is None or runs is None:
            return ()
        return tuple((config.parent / d).resolve() for d in runs.include_dirs)

    def defines(self) -> tuple[str, ...]:
        """``log_runs.defines``. With ``include_dirs``, the batch's one set of
        compile settings: every artifact that uses the shared graph needs both."""
        return self.log_runs.defines if self.log_runs is not None else ()

    def assertion_index(self) -> AssertionIndex | SharedGraph | str:
        """The logs' assertion index, from the batch's one compilation, or why
        there is none: the build itself when it timed out, else the message
        ``resolve_log`` would give."""
        try:
            rtl_sources(self.options.rtl)
        except AnchorInputError as error:
            return str(error)
        shared = self.shared_graph()
        if shared is None:
            return "the batch has no working directory for its shared compilation"
        if shared.index is not None:
            return cast("AssertionIndex", shared.index)
        if shared.code == CAUSAL_TIMEOUT:
            return shared
        return shared.index_error or "cannot index the RTL"

    def remember(self, report_path: str, report: CausalReport) -> None:
        with self._lock:
            self.analyzed[report_path] = report

    def remember_localized(
        self, rel_path: str, report: CausalReport, sign: Callable[[CausalReport], SignedArtifact]
    ) -> None:
        with self._lock:
            self.localized[rel_path] = (report, sign)

    def index(self, source_root: Path) -> _LockedSourceIndex:
        key = source_root.resolve()
        with self._lock:
            if key not in self._indexes:
                self._indexes[key] = _LockedSourceIndex(key)
            return self._indexes[key]

    def case(self, case_id: str) -> _CaseContext | None:
        """The case directory named ``case_id`` under ``cases/`` or a case
        directory; ``None`` for a name that is not one plain path component or
        that resolves outside its base (a record cannot point elsewhere)."""
        with self._lock:
            if case_id in self._cases:
                return self._cases[case_id]
        found: _CaseContext | None = None
        plain = case_id not in ("", ".", "..") and not any(c in case_id for c in "/\\:\0")
        for base in (self.root / "cases", *self.options.case_dirs) if plain else ():
            manifest_path = base / case_id / "manifest.json"
            if not manifest_path.resolve().is_relative_to(base.resolve()):
                continue
            if manifest_path.is_file():
                try:
                    found = _CaseContext(manifest_path.parent.resolve(), load_manifest(manifest_path))
                except (OSError, ValueError, ManifestError):
                    found = None
                break
        with self._lock:
            self._cases[case_id] = found
        return found


# --------------------------------------------------------------------------
# Signing one artifact
# --------------------------------------------------------------------------


def _fallback(
    artifact: Artifact,
    status: MemberStatus,
    key: str,
    detail: str,
    *,
    anchor_source: AnchorSource | None = None,
    fail_time_ps: int | None = None,
) -> SignedArtifact:
    return sign_without_report(
        status,
        test_name=artifact.test_name,
        artifact_path=artifact.rel_path,
        detail=detail,
        anchor_source=anchor_source,
        fail_time_ps=fail_time_ps,
        fallback_key=key,
    )


def _sign_causal(
    artifact: Artifact,
    report: CausalReport,
    ctx: _Context,
    *,
    source_root: Path,
    trace_scope: str | None,
    report_path: str,
    anchor_source: AnchorSource | None,
    key_prefix: str,
) -> SignedArtifact:
    if report.status is AnalysisStatus.PASS:  # a passing report under a failing artifact
        return _fallback(artifact, MemberStatus.UNLOCALIZED, f"{key_prefix}:causal_pass",
                         "the artifact failed but its causal report says pass", anchor_source=anchor_source)

    def sign(ordered: CausalReport) -> SignedArtifact:
        return sign_report(
            ordered,
            test_name=artifact.test_name,
            artifact_path=artifact.rel_path,
            anchor_source=anchor_source,
            report_path=report_path,
            sources=ctx.index(source_root),
            trace_scope=trace_scope,
            unnamed_root=ctx.options.unnamed_root if trace_scope is None else None,
            localize_truncated=ctx.options.localize_truncated,
        )

    signed = sign(report)
    if signed.member.status is MemberStatus.LOCALIZED:
        ctx.remember_localized(artifact.rel_path, report, sign)
    return signed


def _diagnostic_codes(data: Mapping[str, Any]) -> list[tuple[str, str]]:
    found = []
    for item in data.get("diagnostics") or []:
        if isinstance(item, dict) and isinstance(item.get("code"), str):
            found.append((item["code"], str(item.get("message", ""))))
    return found


def _sign_run_record(artifact: Artifact, ctx: _Context) -> SignedArtifact:
    data = json.loads(artifact.path.read_text(encoding="utf-8"))
    status = str(data.get("status"))
    run = data.get("run") if isinstance(data.get("run"), dict) else None
    run_status = run.get("status") if run else None
    message = str(run.get("message")) if run else ""
    diagnostics = _diagnostic_codes(data)
    detail = "; ".join(f"{c}: {m}" for c, m in diagnostics) or message or f"run record status {status}"
    src = AnchorSource.GOLDEN_DIFF
    if run_status == "build_failed":
        return _fallback(artifact, MemberStatus.COMPILE_ERROR, "record:build_failed", message or detail,
                         anchor_source=src)
    if run_status == "timeout":
        return _fallback(artifact, MemberStatus.TIMEOUT, "simulation", message or detail, anchor_source=src)
    causal = data.get("causal")
    if causal is None:
        codes = sorted(c for c, _ in diagnostics)
        if CAUSAL_TIMEOUT in codes:
            return _fallback(artifact, MemberStatus.TIMEOUT, "causal", detail, anchor_source=src)
        key = f"record:{status}:{codes[0]}" if codes else f"record:{status}"
        return _fallback(artifact, MemberStatus.UNLOCALIZED, key, detail, anchor_source=src)
    report = CausalReport.model_validate(causal)
    case_id = data.get("case_id")
    case = ctx.case(case_id) if isinstance(case_id, str) else None
    if case is None:
        return _fallback(artifact, MemberStatus.UNLOCALIZED, "record:CASE_NOT_FOUND",
                         f"no manifest for case {case_id!r} under cases/ or the given case directories",
                         anchor_source=src)
    prefix = run.get("trace_scope_prefix") if run else None
    manifest = case.manifest
    if not isinstance(prefix, str) or not manifest.top or not manifest.dut_instance:
        return _fallback(artifact, MemberStatus.UNLOCALIZED, "record:NO_TRACE_SCOPE",
                         "the record's trace prefix or the manifest's top/dut_instance is missing",
                         anchor_source=src)
    try:  # Part 1's one rule for the declared scope (src/app/adapters.py's)
        scope = declared_trace_scope(prefix, manifest.top, manifest.dut_instance)
    except CanonicalizationError as error:
        return _fallback(artifact, MemberStatus.UNLOCALIZED, "record:NO_TRACE_SCOPE", str(error), anchor_source=src)
    return _sign_causal(artifact, report, ctx, source_root=case.directory, trace_scope=scope,
                        report_path=artifact.rel_path, anchor_source=src, key_prefix="record")


def _rtl_root(options: BuildOptions) -> Path | None:
    if options.rtl_root is not None:
        return options.rtl_root
    if not options.rtl:
        return None
    try:
        return rtl_sources(options.rtl)[1]
    except AnchorInputError:
        return None


def _sign_causal_report(artifact: Artifact, ctx: _Context) -> SignedArtifact:
    report = CausalReport.model_validate_json(artifact.path.read_text(encoding="utf-8"))
    root = _rtl_root(ctx.options)
    if root is None:
        return _fallback(artifact, MemberStatus.UNLOCALIZED, "report:NO_RTL",
                         "a saved causal report needs --rtl to read its sources")
    return _sign_causal(artifact, report, ctx, source_root=root, trace_scope=ctx.options.trace_scope,
                        report_path=artifact.rel_path, anchor_source=None, key_prefix="report")


def _planned_report_path(ctx: _Context, artifact: Artifact) -> str:
    """Mirrors the capture's own relative path, so two captures never share one."""
    return f"{OUTPUT_DIR}/{ctx.run_id}/{artifact.rel_path}"


def _resolve(path: Path, inputs: AnalysisInputs) -> AnchorOutcome:
    return resolve_anchor(path, inputs)


# Swappable in tests (mocked workers); production uses Track C's resolver.
ANCHOR_RESOLVER: Callable[[Path, AnalysisInputs], AnchorOutcome] = _resolve


def _resolve_log(log_inputs: LogInputs, inputs: AnalysisInputs) -> AnchorOutcome:
    return resolve_log(log_inputs, inputs)


LOG_RESOLVER: Callable[[LogInputs, AnalysisInputs], AnchorOutcome] = _resolve_log


def _analyze(
    artifact: Artifact, ctx: _Context, resolve: Callable[[AnalysisInputs], AnchorOutcome],
    *, prefix: str, src: AnchorSource | None,
) -> SignedArtifact:
    """Resolve and analyze one captured or logged failure; map the outcome to a member."""
    options = ctx.options
    inputs = AnalysisInputs(
        rtl=options.rtl,
        rtl_root=options.rtl_root,
        trace_scope=options.trace_scope,
        top=options.top,
        unnamed_root=options.unnamed_root,
        causal_timeout_s=options.trace_timeout_s,
        # Captures too: Track B refuses the shared graph under other settings.
        include_dirs=ctx.include_dirs(),
        defines=ctx.defines(),
    )
    graph = ctx.shared_graph()
    if graph is not None and graph.path is not None:
        inputs = replace(inputs, design_graph=graph.path)
    elif graph is not None:  # the one elaboration failed: resolve only, and report why for each artifact
        inputs = replace(inputs, causal=False)
    try:
        outcome = resolve(inputs)
    except AnchorInputError as error:
        return _fallback(artifact, MemberStatus.UNLOCALIZED, f"{prefix}:INVALID_INPUT", str(error), anchor_source=src)
    if graph is not None and graph.code is not None and outcome.failure is not None and outcome.report is None:
        # What per-artifact elaboration reported for the same failure (analyze_resolved).
        outcome = replace(outcome, diagnostics=((graph.code, graph.message or graph.code),))
    fail_time = outcome.evidence.failure_time_ps
    report = outcome.report if isinstance(outcome.report, CausalReport) else None
    if report is not None:
        root = _rtl_root(options)
        if root is None:
            return _fallback(artifact, MemberStatus.UNLOCALIZED, f"{prefix}:NO_RTL_ROOT",
                             "the analysis's source root cannot be determined from --rtl", anchor_source=src,
                             fail_time_ps=fail_time)
        planned = _planned_report_path(ctx, artifact)
        signed = _sign_causal(artifact, report, ctx, source_root=root, trace_scope=options.trace_scope,
                              report_path=planned, anchor_source=src, key_prefix=prefix)
        ctx.remember(planned, report)
        return signed
    codes = sorted(code for code, _ in outcome.diagnostics)
    detail = "; ".join(f"{c}: {m}" for c, m in outcome.diagnostics) or " ".join(outcome.notes) or (
        f"{prefix} outcome {outcome.status.value}"
    )
    if CAUSAL_TIMEOUT in codes:
        return _fallback(artifact, MemberStatus.TIMEOUT, "causal", detail, anchor_source=src, fail_time_ps=fail_time)
    key = f"{prefix}:{outcome.status.value}:{codes[0]}" if codes else f"{prefix}:{outcome.status.value}"
    return _fallback(artifact, MemberStatus.UNLOCALIZED, key, detail, anchor_source=src, fail_time_ps=fail_time)


def _sign_anchor(artifact: Artifact, ctx: _Context) -> SignedArtifact:
    return _analyze(artifact, ctx, lambda inputs: ANCHOR_RESOLVER(artifact.path, inputs),
                    prefix="anchor", src=AnchorSource.COCOTB_HOOK)


TRACE_SUFFIXES: Final = (".vcd", ".fst")


def _sign_log(artifact: Artifact, ctx: _Context) -> SignedArtifact:
    """A simulator log run (P2-T4): its directory's one trace, Track C's ``resolve_log``."""
    runs, config = ctx.log_runs, ctx.options.config
    assert runs is not None and config is not None  # discovery finds logs only with them
    src = artifact.anchor_source
    if artifact.compile_error:
        return _fallback(artifact, MemberStatus.COMPILE_ERROR, "log:build_failed",
                         artifact.detail or "the log shows a failed build", anchor_source=src)
    waves = sorted(p for p in artifact.path.parent.iterdir() if p.is_file() and p.suffix.lower() in TRACE_SUFFIXES)
    # Discovery's boundary: a trace reached through a link out of the artifacts
    # directory is never read, and the run says so instead of quietly losing it.
    outside = [p.name for p in waves if not p.resolve().is_relative_to(ctx.root.resolve())]
    if outside:
        return _fallback(artifact, MemberStatus.UNLOCALIZED, "log:WAVEFORM_OUTSIDE_ROOT",
                         f"{', '.join(outside)} resolves outside the artifacts directory and is not read",
                         anchor_source=src)
    if len(waves) != 1:
        found = ", ".join(p.name for p in waves) or "none"
        key = "log:NO_WAVEFORM" if not waves else "log:AMBIGUOUS_WAVEFORM"
        return _fallback(artifact, MemberStatus.UNLOCALIZED, key,
                         f"a log run needs exactly one .vcd or .fst beside its log; found {found}", anchor_source=src)
    index = ctx.assertion_index()
    if isinstance(index, SharedGraph):  # the one compilation timed out: kept for every log
        return _fallback(artifact, MemberStatus.TIMEOUT, "causal", f"{CAUSAL_TIMEOUT}: {index.message}",
                         anchor_source=src)
    if isinstance(index, str):  # the one indexing failed, as resolve_log would have said for each log
        return _fallback(artifact, MemberStatus.UNLOCALIZED, "log:INVALID_INPUT", index, anchor_source=src)
    log_inputs = LogInputs(
        log=artifact.path, wave=waves[0], simulator=runs.simulator, clock_path=runs.clock,
        reset_path=runs.reset, reset_active=runs.reset_active, phase=SamplingPhase(runs.phase),
        test_name=artifact.test_name, config=config, include_dirs=ctx.include_dirs(),
        defines=ctx.defines(), simulator_roots=runs.simulator_roots,
        allow_unclassified=runs.allow_unclassified, assertion_index=index,
    )
    return _analyze(artifact, ctx, lambda inputs: LOG_RESOLVER(log_inputs, inputs), prefix="log", src=src)


_SIGNERS: Final[dict[ArtifactKind, Callable[[Artifact, _Context], SignedArtifact]]] = {
    ArtifactKind.RUN_RECORD: _sign_run_record,
    ArtifactKind.CAUSAL_REPORT: _sign_causal_report,
    ArtifactKind.ANCHOR: _sign_anchor,
    ArtifactKind.SIM_LOG: _sign_log,
}


def sign_artifact(artifact: Artifact, ctx: _Context) -> SignedArtifact:
    """Sign one failing artifact; never raises for a bad artifact (spec §18.5.5)."""
    if artifact.problem is not None:
        return _fallback(artifact, MemberStatus.UNLOCALIZED, f"discovery:{artifact.problem}",
                         artifact.detail or artifact.problem)
    try:
        return _SIGNERS[artifact.kind](artifact, ctx)
    except Exception as error:  # noqa: BLE001 - isolated to this artifact and reported in its detail
        return _fallback(artifact, MemberStatus.UNLOCALIZED, "batch:INTERNAL_ERROR",
                         f"{type(error).__name__}: {error}")


def signed_batch(found: Discovery, ctx: _Context) -> list[SignedArtifact]:
    """Sign every failing artifact, ``ctx.options.workers`` at a time, in discovery order."""
    failing = found.failing
    if ctx.options.workers == 1 or len(failing) <= 1:
        signed = [sign_artifact(a, ctx) for a in failing]
    else:
        with ThreadPoolExecutor(max_workers=ctx.options.workers, thread_name_prefix="waveroot-cluster") as pool:
            signed = list(pool.map(lambda a: sign_artifact(a, ctx), failing))
    return _reorder_together(signed, ctx)


def _reorder_together(signed: list[SignedArtifact], ctx: _Context) -> list[SignedArtifact]:
    """Rank the localized failures of one RTL together, and sign those that change.

    A shared repair can change the first suspect (spec 18). Without a
    completed repair search in every such run, each keeps its own order. The
    saved reports are not changed. If ranking or signing one of them again fails,
    the whole group keeps its first signatures and says so (spec 18.5.5).
    """
    first = {s.member.artifact_path: s for s in signed}
    groups: dict[frozenset[tuple[str, str]], list[str]] = {}
    for rel_path, (report, _) in sorted(ctx.localized.items()):
        groups.setdefault(frozenset((s.path, s.sha256) for s in report.sources), []).append(rel_path)
    again: dict[str, SignedArtifact] = {}
    for rel_paths in groups.values():
        reports = [ctx.localized[path][0] for path in rel_paths]
        if len(reports) < 2 or all(report.repairs is None for report in reports):
            continue
        try:
            new = {
                path: ctx.localized[path][1](after)
                for path, before, after in zip(rel_paths, reports, order_batch(reports)) if after is not before
            }
            problem = next((s.member.detail for s in new.values() if s.member.status is not MemberStatus.LOCALIZED), None)
        except Exception as error:  # noqa: BLE001 - isolated to this group and reported in its members' detail
            new, problem = {}, f"{type(error).__name__}: {error}"
        if problem is not None:
            note = f"not ranked together with the other runs of this RTL: {problem}"
            new = {
                path: replace(first[path], member=first[path].member.model_copy(update={
                    "detail": f"{first[path].member.detail}; {note}" if first[path].member.detail else note}))
                for path in rel_paths
            }
        for path, result in new.items():
            original = first[path].signature
            if result.signature.signature_id != original.signature_id:
                ctx.individual[path] = original
                if ctx.options.db is not None:
                    note = f"joint ranking changed the individual signature {original.signature_id}; cluster drift unknown"
                    detail = result.member.detail
                    member = result.member.model_copy(update={"detail": f"{detail}; {note}" if detail else note})
                    new[path] = replace(result, member=member)
        again.update(new)
    return [again.get(s.member.artifact_path, s) for s in signed]


# --------------------------------------------------------------------------
# The report
# --------------------------------------------------------------------------


def _now_utc() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _commit(sha: str | None) -> str | None:
    if sha is None:
        return None
    value = sha.strip().lower()
    if not 7 <= len(value) <= 64 or not set(value) <= _COMMIT_CHARS:
        raise BatchUnusableError(f"commit SHA {sha!r} must be 7 to 64 hex digits")
    return value


def _write_representatives(root: Path, clusters: tuple[FailureCluster, ...], ctx: _Context) -> None:
    """Write each anchor cluster's representative report: 0600, via a temporary
    file and ``os.replace``, under a ``.waveroot/`` that keeps itself out of git."""
    for cluster in clusters:
        path = cluster.representative_report_path
        if path is None or path not in ctx.analyzed:
            continue
        target = root / path
        temporary = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            # The artifacts root's own .waveroot/ (the mirrored path may hold another).
            protect_state_dir(root / OUTPUT_DIR)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_private(temporary, ctx.analyzed[path].model_dump_json(indent=2) + "\n")
            os.replace(temporary, target)
        except OSError as error:
            temporary.unlink(missing_ok=True)
            raise BatchUnusableError(f"cannot write representative report {target}: {error}") from None


_RUN_ID_OPTIONS: Final = (
    "rtl", "top", "rtl_root", "trace_scope", "unnamed_root", "trace_timeout_s", "case_dirs",
    "localize_truncated", "fuzzy_threshold", "merge_same_driver", "history_without_source", "lookback_runs",
)


def _config(options: BuildOptions) -> WaverootConfig:
    assert options.config is not None
    try:
        return load_config(options.config)
    except (OSError, UnicodeDecodeError, LogConfigError) as error:
        raise BatchUnusableError(f"cannot use config {options.config}: {error}") from None


def _log_runs(options: BuildOptions) -> tuple[WaverootConfig | None, str | None]:
    """``--config`` (which must declare ``log_runs``) and the file's SHA-256."""
    if options.config is None:
        return None, None
    config = _config(options)
    if config.log_runs is None:
        raise BatchUnusableError(
            f"config {options.config} declares no log_runs, which is all waveroot cluster reads from it"
        )
    return config, hashlib.sha256(options.config.read_bytes()).hexdigest()


def _default_run_id(
    created: str, options: BuildOptions, commit_sha: str | None, found: Discovery, config_sha: str | None = None,
) -> str:
    """``<compact created>-<8 hex>``: a hash of everything that decides the report."""
    payload = {
        "config_sha256": config_sha,
        "created_at_utc": created,
        "branch": options.branch,
        "commit_sha": commit_sha,
        "options": {name: str(getattr(options, name)) for name in _RUN_ID_OPTIONS},
        "artifacts": [[a.rel_path, a.sha256, a.problem] for a in found.artifacts],
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:8]
    return f"{created.replace('-', '').replace(':', '')}-{digest}"


def as_build_options(options: object) -> BuildOptions:
    """``options`` as this module's ``BuildOptions``.

    ``waveroot cluster`` (#94) passes its own ``BuildOptions`` dataclass
    (``rtl``, ``top``, ``workers``, ``db``, ``commit_sha``, ``branch``, and
    any later field such as ``trace_scope``). Each of its fields is copied by
    name; every other field takes its default. A field this module's options
    do not have is refused rather than silently dropped.
    """
    if isinstance(options, BuildOptions):
        return options
    names = {f.name for f in fields(BuildOptions)}
    given = {f.name: getattr(options, f.name) for f in fields(options)} if is_dataclass(options) else None
    if given is None:
        raise TypeError(f"expected BuildOptions, got {type(options).__name__}")
    unknown = sorted(given.keys() - names)
    if unknown:
        raise TypeError(f"unknown batch options: {', '.join(unknown)}")
    return BuildOptions(**given)


def build_cluster_report(artifacts_dir: Path, options: BuildOptions | object) -> ClusterReport:
    """Discover, sign, group and (with ``options.db``) classify drift. Spec §18.

    ``options`` may also be the CLI's own options dataclass (see
    :func:`as_build_options`). Raises ``BatchUnusableError`` (exit 2) for a
    missing artifacts directory, nothing scanned, or a bad commit SHA, and
    ``HistoryStoreError`` (a subclass) for an unusable history database. A
    single bad artifact never raises.
    """
    options = as_build_options(options)
    if not artifacts_dir.is_dir():
        raise BatchUnusableError(f"artifacts directory {artifacts_dir} does not exist")
    root = artifacts_dir.resolve()
    commit_sha = _commit(options.commit_sha)
    created = options.created_at_utc or _now_utc()

    config, config_sha = _log_runs(options)
    log_runs = config.log_runs if config is not None else None
    logs = None
    if config is not None and log_runs is not None:
        logs = LogRuns(log_runs.log_file, log_runs.simulator, config.log_parser)
    found = discover(root, logs)
    if found.scanned == 0:
        raise BatchUnusableError(
            f"no artifacts found under {artifacts_dir} (run records, causal reports or anchor captures)"
        )
    run_id = options.run_id or _default_run_id(created, options, commit_sha, found, config_sha)
    with tempfile.TemporaryDirectory(prefix="waveroot-graph-") as graphs:  # 0700; gone with the batch
        ctx = _Context(root, options, run_id, graphs=Path(graphs), log_runs=log_runs)
        signed = signed_batch(found, ctx)
    clusters = group(signed, fuzzy_threshold=options.fuzzy_threshold, merge_same_driver=options.merge_same_driver)

    _write_representatives(root, clusters, ctx)
    resolved: tuple[ResolvedSignature, ...] = ()
    if options.db is not None:
        # A different set of peers must not create or clear an occurrence.
        outcomes: list[TestOutcome] = []
        signatures: dict[str, RootCauseSignature] = {}
        for artifact in signed:
            signature = ctx.individual.get(artifact.member.artifact_path, artifact.signature)
            signatures[signature.signature_id] = signature
            outcomes.append(TestOutcome(artifact.member.test_name, signature.signature_id))
        outcomes += [TestOutcome(a.test_name, None) for a in found.passing]
        with HistoryStore.open(options.db, without_source=options.history_without_source) as store:
            drift = store.classify_and_record(
                clusters, outcomes, signatures, run_id=run_id, branch=options.branch, commit_sha=commit_sha,
                created_at_utc=created, scanned=found.scanned, lookback_runs=options.lookback_runs,
            )
        # group() starts with unknown drift and no first-seen commit. Retain
        # that state only where a displayed member changed its identity.
        clusters = tuple(
            original if any(m.artifact_path in ctx.individual for m in original.members) else labelled
            for original, labelled in zip(clusters, drift.clusters, strict=True)
        )
        resolved = drift.resolved

    members: list[ClusterMember] = [m for c in clusters for m in c.members]
    count = {status: sum(1 for m in members if m.status is status) for status in MemberStatus}
    report = ClusterReport(
        schema_version=CLUSTER_SCHEMA_VERSION,
        provenance=Provenance(
            kind=ProvenanceKind.ANALYSIS,
            note=f"waveroot cluster over {found.scanned} scanned artifact(s) under the artifacts root",
        ),
        run_id=run_id,
        commit_sha=commit_sha,
        branch=options.branch,
        created_at_utc=created,
        scanned_artifacts=found.scanned,
        total_artifacts=len(members),
        localized_count=count[MemberStatus.LOCALIZED],
        unlocalized_count=count[MemberStatus.UNLOCALIZED],
        compile_error_count=count[MemberStatus.COMPILE_ERROR],
        timeout_count=count[MemberStatus.TIMEOUT],
        clusters=clusters,
        resolved=resolved,
    )
    return report
