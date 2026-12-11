"""``waveroot explain --log``: resolve a simulator log's failure, then analyze it.

The pipeline is Dev 2's log ingestion followed by the same bounded Track B step
as ``explain --anchor``:

1. ``scan_log`` reads the Verilator or Icarus Verilog log (built-in rules, plus
   the rules of an explicitly given ``.waveroot.yml``).
2. ``LogAnchorResolver`` locates the failing assertion in the elaborated RTL and
   anchors it at an exact recorded clock edge of the trace (spec §17).
3. Track B runs in a child process, killed on its time limit or a cancel.

Everything the log does not say is declared by the caller and never guessed:
the simulator, the trace, the clock, reset and its active level, the sampling
phase (checked by the resolver against the assertion, not chosen), the trace
scope, and the unit of bare tick counts. The trace's ``$timescale`` is read from
the trace, and the resolver refuses a tick unit that differs from it.

Results map onto spec §8.4:

| Case | Status |
| --- | --- |
| Unreadable log, trace or config; a failed build; unclassified error lines; no run-time failure; RTL that does not elaborate | ``invalid_input`` |
| A resolver or Track A refusal | ``inconclusive``, with the refusal code |
| A resolved failure | ``fail``, followed by Track B's report |
| Track B over its time limit | ``fail``, unlocalized, with ``CAUSAL_TIMEOUT`` |
| A cancel (Ctrl-C) | ``error`` with ``CANCELLED`` |

The log is the evidence: its path and SHA-256 accompany the result.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from src.app.anchor import (
    AnalysisInputs,
    AnchorInputError,
    AnchorOutcome,
    Evidence,
    _coverage_hint,
    _load_wave_path,
    _refusal,
    _sha,
    analyze_resolved,
    rtl_sources,
)
from src.contracts import ContractError, OutOfRangeError, SamplingPhase, WaveformProvider

if TYPE_CHECKING:  # Track B stays lazily imported
    from src.causal.anchor_lookup import AssertionIndex

SIMULATORS = ("verilator", "icarus")
VERILATOR_LIMIT = "+verilator+error+limit"


@dataclass(frozen=True)
class LogInputs:
    """What the log does not say; every field is declared by the caller."""

    log: Path
    wave: Path
    simulator: str
    clock_path: str
    reset_path: str
    reset_active: str
    phase: SamplingPhase = SamplingPhase.BEFORE
    test_name: str | None = None  # default: the log's file name without its suffix
    time_unit: str | None = None  # unit of bare tick counts; else the config's log_parser.time_unit
    config: Path | None = None  # a .waveroot.yml; never looked up implicitly
    include_dirs: tuple[Path, ...] = ()
    defines: tuple[str, ...] = ()
    simulator_roots: tuple[str, ...] = ()
    event_number: int = 1  # 1-based, in log order
    allow_unclassified: bool = False
    # An AssertionIndex already built from exactly these RTL files, include
    # directories, defines and top, so a batch indexes the RTL once (gate G2b).
    # None builds it here, as before.
    assertion_index: AssertionIndex | None = None


def _trace_timescale(wave: WaveformProvider) -> str | None:
    trace = getattr(wave, "trace", None)
    if trace is None:
        return None
    return f"{trace.timescale_magnitude}{trace.timescale_unit.value}"


def _verilator_abort_hint(error: ContractError, simulator: str, text: str) -> tuple[str, ...]:
    if not isinstance(error, OutOfRangeError) or simulator != "verilator" or VERILATOR_LIMIT in text:
        return ()
    return (
        "By default a Verilator simulation stops on the first failed assertion, before the failing "
        f"edge is written to the trace. Rerun the simulation with {VERILATOR_LIMIT}+N (N above the "
        "number of expected failures) so it continues past the failure, then explain the new log and trace.",
    )


def resolve_log(log_inputs: LogInputs, inputs: AnalysisInputs) -> AnchorOutcome:
    """Raises AnchorInputError for unusable input; otherwise returns an outcome."""
    from src.causal.anchor_lookup import AnchorLookupError, AssertionIndex
    from src.hooks.log_parser import (
        BuildFailedError,
        LogConfigError,
        LogContext,
        LogParseError,
        LogParserConfig,
        UnclassifiedLinesError,
        load_config,
    )
    from src.hooks.log_parser.parser import scan_log
    from src.hooks.log_parser.resolver import AnchorResolutionError, LogAnchorResolver, ResolverConfig

    li = log_inputs
    if li.simulator not in SIMULATORS:
        raise AnchorInputError(f"--simulator must be one of {', '.join(SIMULATORS)}, not {li.simulator!r}")
    if not inputs.rtl or inputs.trace_scope is None:
        raise AnchorInputError(
            "--log needs --rtl and --trace-scope: the failing assertion is located in the RTL, "
            "and the trace scope maps it onto the trace"
        )
    try:
        raw = li.log.read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise AnchorInputError(f"cannot read log {li.log}: {error}") from None
    config: LogParserConfig | None = None
    if li.config is not None:
        try:
            config = load_config(li.config).log_parser
        except (OSError, LogConfigError) as error:
            raise AnchorInputError(f"cannot use config {li.config}: {error}") from None

    test_name = li.test_name or li.log.stem
    context = LogContext(test_name, li.simulator, str(li.wave), li.time_unit)
    try:
        scan = scan_log(text, context, config)
    except LogParseError as error:
        raise AnchorInputError(f"cannot parse log {li.log}: {error}") from None
    try:
        if scan.build_failed:
            raise BuildFailedError(tuple(d for d in scan.compile_diagnostics if d.error))
        if scan.unclassified and not li.allow_unclassified:
            raise UnclassifiedLinesError(scan.unclassified)
    except LogParseError as error:
        raise AnchorInputError(f"{li.log}: {error}") from None
    if not scan.matches:
        raise AnchorInputError(
            f"{li.log} reports no run-time failure, so there is nothing to explain "
            "(a log without failures is not evidence that the run passed)"
        )
    if not 1 <= li.event_number <= len(scan.matches):
        raise AnchorInputError(f"--event {li.event_number}: the log has {len(scan.matches)} failure event(s)")
    match = scan.matches[li.event_number - 1]
    event = match.event

    evidence = Evidence(
        path=str(li.log),
        sha256=hashlib.sha256(raw).hexdigest(),
        kind="sim_log",
        test_name=test_name,
        waveform_path=str(li.wave),
        failure_time_ps=event.sim_time_ps,
        context_path=str(li.config) if li.config is not None else None,
        context_sha256=_sha(li.config) if li.config is not None else None,
        resolver="log_anchor",
    )
    notes: tuple[str, ...] = (
        f"Failure event {li.event_number} of {len(scan.matches)} in the log "
        f"(log line {match.line}, rule {match.rule}).",
        *scan.notes,
    )
    if li.allow_unclassified and scan.unclassified:
        notes += (f"{len(scan.unclassified)} error-looking log line(s) matched no rule and were not analyzed.",)

    wave = _load_wave_path(li.wave, inputs.unnamed_root)
    files, root = rtl_sources(inputs.rtl)
    try:
        index = li.assertion_index if li.assertion_index is not None else AssertionIndex.build(
            files, root=root, top=inputs.top,
            include_dirs=li.include_dirs, defines=li.defines,
        )
        resolver_config = ResolverConfig(
            clock_path=li.clock_path,
            reset_path=li.reset_path,
            reset_active=li.reset_active,
            phase=li.phase,
            trace_scope=inputs.trace_scope,
            trace_timescale=_trace_timescale(wave),
            simulator_roots=li.simulator_roots,
        )
    except AnchorLookupError as error:
        raise AnchorInputError(f"cannot index the RTL: {error}") from None
    except AnchorResolutionError as error:
        raise AnchorInputError(str(error)) from None
    except ContractError as error:  # a malformed declared path (HierarchyError)
        raise AnchorInputError(str(error)) from None
    resolver = LogAnchorResolver(index, resolver_config, log_config=config)
    try:
        failure = resolver.resolve(event, wave)
    except ContractError as error:
        status, code, message = _refusal(error)
        hints = _verilator_abort_hint(error, li.simulator, text) or _coverage_hint(error, event, wave)
        return AnchorOutcome(status, evidence, None, None, ((code, message),), notes + hints)
    notes = (f"Resolution: {failure.detail}",) + notes
    if inputs.unnamed_root is not None:
        notes += (f"Trace loaded with its unnamed root scope named {inputs.unnamed_root!r} (from --unnamed-root).",)
    # Track B elaborates with the same preprocessor settings the index used.
    inputs = replace(inputs, include_dirs=tuple(li.include_dirs), defines=tuple(li.defines))
    return analyze_resolved(
        failure, evidence, notes, inputs,
        waveform_path=str(li.wave), unnamed_root=inputs.unnamed_root, case_id=test_name,
        reset_path=li.reset_path, reset_active=li.reset_active, origin="simulator log (explain --log)",
    )


__all__ = ["LogInputs", "SIMULATORS", "resolve_log"]
