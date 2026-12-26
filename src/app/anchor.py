"""``waveroot explain --anchor``: resolve one captured failure, then analyze it.

The anchor file is a capture written by the cocotb hook: either a raw
``RawFailureEvent`` with an ``equality_context`` sidecar, or a
``MonitorFailureEvidence`` envelope with a ``monitor_context`` sidecar
(spec §17.4, §17.5). The sidecar is the only source of configuration.
Nothing is read from the working directory, and nothing is guessed from the
Python failure message.

Results map onto spec §8.4:

| Case | Status |
| --- | --- |
| Unreadable evidence, missing or stale context, missing waveform | ``invalid_input`` |
| A source this command cannot resolve | ``unsupported`` |
| A resolver refusal | ``inconclusive``, with the refusal code |
| A resolved failure | ``fail``, followed by Track B's report when the RTL sources and trace scope are given |
| Track B over its time limit | ``fail``, unlocalized, with ``CAUSAL_TIMEOUT`` (the verdict is unaffected) |
| Track B not run (``AnalysisInputs.causal=False``) | ``fail``, unlocalized, with ``CAUSAL_NOT_RUN`` |
| A cancel (Ctrl-C) | ``error`` with ``CANCELLED``; no verdict is reported |

Track B runs in a child process (``src.app.bounded``) that is killed on the
time limit or a cancel, as for ``waveroot analyze --causal-timeout``. The child
reloads the capture's waveform with the same unnamed-root mapping. A caller
analyzing many captures of one design (``waveroot cluster``) can pass a graph
it built once (``AnalysisInputs.design_graph``); the child then slices with it
instead of elaborating, after checking it was built from these RTL files.

The evidence path and SHA-256 always accompany the result, so the report
stays linked to the evidence it came from (spec §17.3 obligation 4).
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from src.app.adapters import AdapterError, AdapterKind, CausalContext
from src.app.runner import RunRecord, RunStatus

from src.contracts import (
    AnalysisStatus,
    AnchorResolver,
    AnchorSource,
    CausalReport,
    ContractError,
    FailureAnchor,
    MonitorFailureEvidence,
    RawFailureEvent,
    WaveformProvider,
)

if TYPE_CHECKING:  # Track B stays lazily imported
    from src.causal import DesignGraph

RTL_SUFFIXES = (".sv", ".v")
DESIGN_ERROR = "the design could not be analyzed: "


class AnchorInputError(Exception):
    """The anchor, its context or its waveform cannot be used as evidence."""


@dataclass(frozen=True)
class Evidence:
    """Links the explanation to the exact capture it explains."""

    path: str
    sha256: str
    kind: str  # raw_event | monitor_equality
    test_name: str
    waveform_path: str
    failure_time_ps: int | None
    context_path: str | None = None
    context_sha256: str | None = None
    check_id: str | None = None
    expectation_origin: str | None = None
    resolver: str | None = None

    def to_json(self) -> dict[str, object]:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "kind": self.kind,
            "test_name": self.test_name,
            "waveform_path": self.waveform_path,
            "failure_time_ps": None
            if self.failure_time_ps is None
            else str(self.failure_time_ps),
            "context_path": self.context_path,
            "context_sha256": self.context_sha256,
            "check_id": self.check_id,
            "expectation_origin": self.expectation_origin,
            "resolver": self.resolver,
        }


@dataclass(frozen=True)
class AnchorOutcome:
    status: AnalysisStatus
    evidence: Evidence
    failure: FailureAnchor | None
    report: object | None  # CausalReport; typed loosely to keep Track B lazy
    diagnostics: tuple[tuple[str, str], ...] = ()
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class AnalysisInputs:
    """Track B inputs. Without ``rtl`` and ``trace_scope`` only resolution runs."""

    rtl: tuple[Path, ...] = ()
    rtl_root: Path | None = None
    trace_scope: str | None = None
    top: str | None = None
    # Track A's explicit name for an unnamed root scope (e.g. older Verilator's).
    unnamed_root: str | None = None
    # Wall-clock limit for Track B in a killable child process; None runs it in-process, unbounded.
    causal_timeout_s: float | None = None
    # Set by the caller (Ctrl-C) to stop the analysis; nothing it computed is used.
    cancel: threading.Event | None = None
    # A design graph (Track B's dump_design_graph JSON) already built from exactly
    # these RTL files and top, so a batch elaborates once (gate G2b). It is checked
    # against the RTL before use; None elaborates the RTL, as before.
    design_graph: Path | None = None
    # False resolves the failure but runs no Track B analysis (a batch whose one
    # elaboration failed reports that failure for every artifact instead).
    causal: bool = True
    # The simulator's preprocessor settings, for Track B's elaboration (set by
    # resolve_log from its LogInputs; a cocotb capture has none).
    include_dirs: tuple[Path, ...] = ()
    defines: tuple[str, ...] = ()


def _sha(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def rtl_sources(paths: tuple[Path, ...]) -> tuple[tuple[Path, ...], Path]:
    """Expand ``--rtl`` arguments and choose the source root (spec decision 13).

    A directory contributes its own ``*.sv`` and ``*.v`` files (not recursive).
    Name the files explicitly when the directory also holds testbench sources.
    """
    files: list[Path] = []
    for path in paths:
        if path.is_dir():
            found = sorted(p for p in path.iterdir() if p.suffix in RTL_SUFFIXES)
            if not found:
                raise AnchorInputError(f"no .sv or .v files in {path}")
            files += [p.resolve() for p in found]
        elif path.is_file():
            files.append(path.resolve())
        else:
            raise AnchorInputError(f"RTL path {path} does not exist")
    if len(paths) == 1 and paths[0].is_dir():
        root = paths[0].resolve()
    else:
        root = Path(os.path.commonpath([str(f.parent) for f in files]))
    return tuple(files), root


def _read_evidence(
    path: Path,
) -> tuple[bytes, RawFailureEvent | MonitorFailureEvidence]:
    try:
        raw = path.read_bytes()
        payload = json.loads(raw)
    except (OSError, ValueError) as error:
        raise AnchorInputError(f"cannot read {path}: {error}") from None
    if not isinstance(payload, dict):
        raise AnchorInputError(f"{path} is not a WaveRoot failure capture")
    try:
        if "evidence_kind" in payload:
            return raw, MonitorFailureEvidence.model_validate(payload)
        return raw, RawFailureEvent.model_validate(payload)
    except ValueError as error:
        raise AnchorInputError(
            f"{path} is not a valid failure capture: {error}"
        ) from None


def _load_wave(event: RawFailureEvent, unnamed_root: str | None = None) -> WaveformProvider:
    if not event.waveform_path:
        raise AnchorInputError("the capture names no current-run waveform")
    return _load_wave_path(Path(event.waveform_path), unnamed_root)


def _load_wave_path(wave: Path, unnamed_root: str | None) -> WaveformProvider:
    from src.waveform.fst import load_trace

    if not wave.is_file():
        raise AnchorInputError(f"waveform {wave} does not exist")
    try:
        return load_trace(wave, unnamed_root=unnamed_root)
    except (OSError, UnicodeDecodeError, ValueError, ContractError) as error:
        hint = ""
        if unnamed_root is None and "invalid $scope" in str(error):
            # Track A refuses an unnamed root scope unless it is explicitly named.
            hint = (
                "; the trace may have an unnamed root scope (cocotb + Verilator): record unnamed_root "
                "in the capture's context, or pass --unnamed-root (e.g. TOP)"
            )
        raise AnchorInputError(f"cannot load waveform {wave}: {error}{hint}") from None


class AnchorCausal:
    """Track B over a captured failure's own waveform, as a ``CausalAdapter``.

    Picklable (paths and strings only), so ``analyze_bounded`` can run it in a
    child process; the child reloads the trace with the same unnamed-root
    mapping the resolver used. The run record is not consulted.
    """

    name = "track_b_causal"
    kind: AdapterKind = "analysis"

    def __init__(
        self, waveform_path: str, unnamed_root: str | None, trace_scope: str, top: str | None,
        design_graph: str | None = None, include_dirs: tuple[str, ...] = (), defines: tuple[str, ...] = (),
    ) -> None:
        self.waveform_path = waveform_path
        self.unnamed_root = unnamed_root
        self.trace_scope = trace_scope
        self.top = top
        self.design_graph = design_graph
        self.include_dirs = include_dirs
        self.defines = defines

    def analyze(
        self, failure: FailureAnchor, run: RunRecord, sources: Sequence[Path], context: CausalContext,
    ) -> CausalReport:
        from src.causal import DesignError, SliceOptions, analyze_failure, slice_failure

        try:
            wave = _load_wave_path(Path(self.waveform_path), self.unnamed_root)
        except AnchorInputError as error:
            raise AdapterError(str(error)) from None
        options = SliceOptions(
            trace_scope=self.trace_scope,
            reset_path=context.reset_path,
            reset_active=context.reset_active,
        )
        if self.design_graph is not None:
            return slice_failure(failure, wave, self._prebuilt(sources, context.root), options)
        try:
            return analyze_failure(
                failure, wave, list(sources), root=context.root, top=self.top, options=options,
                include_dirs=self.include_dirs, defines=self.defines,
            )
        except DesignError as error:
            raise AdapterError(f"{DESIGN_ERROR}{error}") from None

    def _prebuilt(self, sources: Sequence[Path], root: Path) -> DesignGraph:
        """The prebuilt graph, refused unless Track B confirms it was built from
        exactly these sources, every file they include, and this top, as they are now."""
        from src.causal import DesignError, GraphFormatError, check_design_graph, load_design_graph

        assert self.design_graph is not None
        try:
            graph = load_design_graph(Path(self.design_graph).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, GraphFormatError) as error:
            raise AdapterError(f"cannot use the design graph {self.design_graph}: {error}") from None
        try:
            check_design_graph(
                graph, sources, root=root, top=self.top, include_dirs=self.include_dirs, defines=self.defines
            )
        except DesignError as error:
            raise AdapterError(
                f"the design graph {self.design_graph} was not built from these RTL files, includes "
                f"and top; it is not used ({error})"
            ) from None
        return graph


def _refusal(error: ContractError) -> tuple[AnalysisStatus, str, str]:
    """Map a resolver or Track A refusal to a status and diagnostic."""
    from src.hooks.cocotb_resolver import CocotbResolutionError
    from src.hooks.monitor_resolver import MonitorResolutionError
    from src.waveform import TimelineError

    if isinstance(error, MonitorResolutionError):
        return AnalysisStatus.INCONCLUSIVE, f"MONITOR_{error.code.name}", str(error)
    if isinstance(error, CocotbResolutionError):
        return AnalysisStatus.INCONCLUSIVE, "EQUALITY_NOT_RESOLVED", str(error)
    if isinstance(error, TimelineError):
        return error.status, error.diagnostic.code, error.diagnostic.message
    name = type(error).__name__
    code = "".join(f"_{c}" if c.isupper() else c.upper() for c in name).lstrip("_")
    return AnalysisStatus.INCONCLUSIVE, code, str(error)


def _coverage_hint(
    error: ContractError, event: RawFailureEvent, wave: WaveformProvider
) -> tuple[str, ...]:
    """Say what to do when the failure lies past the trace's readable end.

    The refusal itself is Track A's, reported unchanged. The common cause is a
    run that stopped at the failure (the failing test ran last), so the failing
    instant is the trace's final timestamp, which is never read.
    """
    from src.contracts import OutOfRangeError

    if not isinstance(error, OutOfRangeError) or event.sim_time_ps is None:
        return ()
    try:
        end = wave.get_coverage().end_ps
    except ContractError:
        return ()
    if event.sim_time_ps <= end:
        return ()
    hint = (
        f"The failure at {event.sim_time_ps} ps is past the trace's last readable instant "
        f"({end} ps); a trace's final timestamp is never read, because it may be incomplete. "
        "This usually means the simulation stopped at the failure, for example because the "
        "failing test ran last. Let the simulation run past it, e.g. with a short test after "
        "the failing one, and capture again."
    )
    return (hint,)


def resolve_anchor(path: Path, inputs: AnalysisInputs) -> AnchorOutcome:
    """Raises AnchorInputError for unusable input; otherwise returns an outcome."""
    from src.hooks.equality_transport import context_path

    raw, capture = _read_evidence(path)
    monitor = isinstance(capture, MonitorFailureEvidence)
    event = capture.failure if isinstance(capture, MonitorFailureEvidence) else capture
    sidecar = context_path(path)
    evidence = Evidence(
        path=str(path),
        sha256=hashlib.sha256(raw).hexdigest(),
        kind="monitor_equality" if monitor else "raw_event",
        test_name=event.test_name,
        waveform_path=event.waveform_path,
        failure_time_ps=event.sim_time_ps,
        context_path=str(sidecar) if sidecar.is_file() else None,
        context_sha256=_sha(sidecar) if sidecar.is_file() else None,
        check_id=capture.check.check_id
        if isinstance(capture, MonitorFailureEvidence)
        else None,
        expectation_origin=capture.check.expectation_origin
        if isinstance(capture, MonitorFailureEvidence)
        else None,
        resolver="monitor_equality" if monitor else "cocotb_equality",
    )
    if event.source is not AnchorSource.COCOTB_HOOK:
        return AnchorOutcome(
            AnalysisStatus.UNSUPPORTED,
            evidence,
            None,
            None,
            (
                (
                    "ANCHOR_SOURCE_UNSUPPORTED",
                    f"explain --anchor resolves cocotb_hook captures, not {event.source.value}",
                ),
            ),
        )
    resolver: AnchorResolver
    try:
        if isinstance(capture, MonitorFailureEvidence):
            from src.hooks.monitor_resolver import MonitorAnchorResolver
            from src.hooks.monitor_transport import load_monitor_context

            context, envelope = load_monitor_context(path)
            resolver = MonitorAnchorResolver(context, envelope)
            reset_path, reset_active = context.reset_path, context.reset_active
            recorded = context.unnamed_root
        else:
            from src.hooks.cocotb_resolver import CocotbAnchorResolver
            from src.hooks.equality_transport import load_equality_context

            equality = load_equality_context(path)
            resolver = CocotbAnchorResolver(equality)
            reset_path, reset_active = equality.reset_path, equality.reset_active
            recorded = equality.unnamed_root
    except (OSError, ValueError, ContractError) as error:
        raise AnchorInputError(f"no valid context for {path}: {error}") from None
    # The context's recorded mapping (spec §17.5 item 9) is what its paths mean;
    # a flag may restate it but never override it.
    if recorded is not None and inputs.unnamed_root not in (None, recorded):
        raise AnchorInputError(
            f"--unnamed-root {inputs.unnamed_root!r} conflicts with the mapping {recorded!r} "
            "recorded in the capture's context"
        )
    unnamed_root = recorded or inputs.unnamed_root
    wave = _load_wave(event, unnamed_root)
    try:
        failure = resolver.resolve(event, wave)
    except ContractError as error:
        status, code, message = _refusal(error)
        return AnchorOutcome(
            status, evidence, None, None, ((code, message),), _coverage_hint(error, event, wave)
        )
    notes: tuple[str, ...] = (f"Resolution: {failure.detail}",)
    if unnamed_root is not None:
        origin = "recorded in the capture's context" if recorded is not None else "from --unnamed-root"
        notes += (f"Trace loaded with its unnamed root scope named {unnamed_root!r} ({origin}).",)
    if not inputs.rtl or inputs.trace_scope is None:
        return AnchorOutcome(
            AnalysisStatus.FAIL,
            evidence,
            failure,
            None,
            notes=notes
            + (
                "Causal analysis not run: pass --rtl and --trace-scope to localize the failure.",
            ),
        )
    return analyze_resolved(
        failure, evidence, notes, inputs,
        waveform_path=event.waveform_path, unnamed_root=unnamed_root, case_id=event.test_name,
        reset_path=reset_path, reset_active=reset_active, origin="captured failure (explain --anchor)",
    )


def analyze_resolved(
    failure: FailureAnchor,
    evidence: Evidence,
    notes: tuple[str, ...],
    inputs: AnalysisInputs,
    *,
    waveform_path: str,
    unnamed_root: str | None,
    case_id: str,
    reset_path: str,
    reset_active: str,
    origin: str,
) -> AnchorOutcome:
    """Track B over a resolved failure, bounded by ``inputs.causal_timeout_s`` and ``inputs.cancel``.

    Requires ``inputs.rtl`` and ``inputs.trace_scope``. A timeout or a Track B
    error keeps the resolved failure (the verdict is unaffected); a cancel
    reports no verdict.
    """
    from src.app.bounded import CausalCancelled, CausalTimeout, analyze_bounded

    if not inputs.causal:
        return AnchorOutcome(
            AnalysisStatus.FAIL, evidence, failure, None,
            (("CAUSAL_NOT_RUN", "causal analysis was not run, by request"),),
            notes + ("Causal analysis not run by request.",),
        )
    assert inputs.trace_scope is not None
    files, root = rtl_sources(inputs.rtl)
    graph = str(inputs.design_graph) if inputs.design_graph is not None else None
    adapter = AnchorCausal(
        waveform_path, unnamed_root, inputs.trace_scope, inputs.top, graph,
        tuple(str(d) for d in inputs.include_dirs), inputs.defines,
    )
    run = RunRecord(RunStatus.OK, None, origin, trace=Path(waveform_path))
    causal_context = CausalContext(
        case_id=case_id,
        root=inputs.rtl_root.resolve() if inputs.rtl_root else root,
        top=inputs.top,
        dut_instance=None,
        reset_path=reset_path,
        reset_active=reset_active,
    )
    try:
        if inputs.cancel is not None and inputs.cancel.is_set():
            raise CausalCancelled("cancelled before causal analysis")
        if inputs.causal_timeout_s is None:
            report = adapter.analyze(failure, run, files, causal_context)
        else:
            report = analyze_bounded(
                adapter, failure, run, files, causal_context,
                timeout_s=inputs.causal_timeout_s, cancel=inputs.cancel,
            )
    except CausalCancelled as error:
        return AnchorOutcome(AnalysisStatus.ERROR, evidence, None, None, (("CANCELLED", str(error)),))
    except CausalTimeout as error:
        message = f"{error}; the failure is unlocalized and the verdict is unaffected"
        return AnchorOutcome(AnalysisStatus.FAIL, evidence, failure, None, (("CAUSAL_TIMEOUT", message),), notes)
    except AdapterError as error:
        text = str(error)
        code = "CAUSAL_DESIGN_ERROR" if text.startswith(DESIGN_ERROR) else "CAUSAL_FAILED"
        return AnchorOutcome(AnalysisStatus.FAIL, evidence, failure, None, ((code, text.removeprefix(DESIGN_ERROR)),), notes)
    return AnchorOutcome(report.status, evidence, failure, report, (), notes)


__all__ = [
    "AnalysisInputs",
    "AnchorCausal",
    "AnchorInputError",
    "AnchorOutcome",
    "Evidence",
    "analyze_resolved",
    "resolve_anchor",
    "rtl_sources",
]
