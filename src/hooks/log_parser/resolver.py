"""Resolve a log ``RawFailureEvent`` into a schema-1 ``FailureAnchor`` (spec 17).

``LogAnchorResolver`` implements the ``AnchorResolver`` protocol for events that
name an RTL location. Each step raises ``AnchorResolutionError`` (a
``ContractError``) instead of guessing:

1. The event must name a waveform, an RTL file and line, and a time.
2. ``AssertionIndex.find`` locates the site at ``rtl_file:rtl_line``. Several
   sites (one module, several instances) are narrowed by the scope and label
   the simulator printed, which must also agree when there is only one site.
   They come from the event's ``scope`` / ``label`` fields (spec 17.1) or from
   its raw message; if both are present they must be equal, and a reported
   label never falls back to a site with another label.
3. The site's expression must reduce to one signal and one required value
   (``AssertionSite.check``): ``s``, ``!s``, ``s == C``, as a boolean or as the
   consequent of ``|->`` / ``|=>``. Other expressions are not representable as
   a schema-1 anchor; their sites are still returned by ``locate``.
4. Time is never snapped, rounded, or derived from a period. ``sim_time_ps``
   must be a rising edge of ``clock_path`` in the trace; the site's own clock,
   when the trace declares it, must have a rising edge there too.
5. Epoch and cycle come from Track A's shared ``observation_at_edge`` (spec
   17.1 item 3), the same numbering the comparison engine uses (spec 6.1 and
   7). Its ``TimelineError`` refusals (``NOT_CLOCK_EDGE``, ``RESET_AT_EDGE``,
   ``TRACE_GAP``, ...) propagate unchanged, with their diagnostic codes.
6. The trace must reproduce the failure (spec 5.1): the signal's value at the
   edge, in the configured phase, is not the required value.

The configured phase is checked, not chosen: a concurrent assertion samples
preponed values (IEEE 1800-2017 16.5.1), so it requires ``before``. The
resolver does not re-evaluate an implication's antecedent or a ``disable iff``
condition; the anchor's ``detail`` says so.
"""

from __future__ import annotations

from dataclasses import dataclass

from src.causal.anchor_lookup import AnchorLookupError, AssertionIndex, AssertionSite, EdgeKind, SiteKind
from src.contracts import (
    ComparisonMode,
    ContractError,
    FailureAnchor,
    FailureKind,
    LogicValue,
    RawFailureEvent,
    SamplingPhase,
    SignalNotFoundError,
    WaveformProvider,
)
from src.hooks.log_parser.config import LogParserConfig
from src.hooks.log_parser.hierarchy import DEFAULT_SIMULATOR_ROOTS, scope_matches, split_path
from src.hooks.log_parser.parser import match_record
from src.waveform.timeline import TimelineError, observation_at_edge


class AnchorResolutionError(ContractError):
    """The event, the RTL, and the trace do not determine one failure anchor."""


@dataclass(frozen=True, slots=True)
class ResolverConfig:
    """Context the event does not carry; supplied by the caller, never inferred.

    ``trace_scope`` is the trace path of the analyzed top instance (for example
    ``tb.dut`` when the analyzed top is the DUT module, or ``tb`` when it is the
    testbench). ``clock_path`` and ``reset_path`` are trace paths;
    ``reset_active`` is ``"0"`` or ``"1"``.
    """

    clock_path: str
    reset_path: str
    reset_active: str
    phase: SamplingPhase
    trace_scope: str
    simulator_roots: tuple[str, ...] = DEFAULT_SIMULATOR_ROOTS

    def __post_init__(self) -> None:
        if self.reset_active not in ("0", "1"):
            raise AnchorResolutionError("reset_active must be '0' or '1'")
        if not isinstance(self.phase, SamplingPhase):
            raise AnchorResolutionError("phase must be a SamplingPhase")
        for path in (self.clock_path, self.reset_path, self.trace_scope):
            split_path(path)


class LogAnchorResolver:
    """``AnchorResolver`` for log events, backed by one elaborated design."""

    def __init__(
        self,
        index: AssertionIndex,
        config: ResolverConfig,
        *,
        log_config: LogParserConfig | None = None,
    ) -> None:
        self._index = index
        self._config = config
        self._log_config = log_config

    def locate(self, event: RawFailureEvent) -> AssertionSite:
        """The one RTL site behind ``event``. Needs no waveform."""
        if event.rtl_file is None or event.rtl_line is None:
            raise AnchorResolutionError(
                "the event names no RTL file and line; this resolver handles log events only"
            )
        where = f"{event.rtl_file}:{event.rtl_line}"
        try:
            sites = self._index.find(event.rtl_file, event.rtl_line)
        except AnchorLookupError as error:
            raise AnchorResolutionError(str(error)) from error
        if not sites:
            raise AnchorResolutionError(
                f"no assertion or $error/$fatal call at {where} in the analyzed design "
                f"(top instance {self._index.top_instance})"
            )
        parsed = match_record(event.raw_message, event.simulator, self._log_config) or {}
        scope = _agree("scope", event.scope, parsed.get("scope"))
        label = _agree("label", event.label, parsed.get("label"))
        if scope is not None:
            matching = tuple(site for site in sites if self._scope_matches(scope, site))
            if not matching:
                instances = ", ".join(self._instance_path(site) for site in sites)
                raise AnchorResolutionError(
                    f"the log reports scope {scope!r} for {where}, but the site there is in "
                    f"{instances}; check trace_scope ({self._config.trace_scope!r})"
                )
            sites = matching
        if label is not None:
            # Spec 17.1: a reported label never falls back to a different one.
            labeled = tuple(site for site in sites if site.label == label)
            if not labeled:
                found = ", ".join(sorted({site.label or "(unlabeled)" for site in sites}))
                raise AnchorResolutionError(
                    f"the log reports label {label!r} for {where}, but the site there is "
                    f"labeled {found}"
                )
            sites = labeled
        if len(sites) > 1:
            instances = ", ".join(f"{self._instance_path(site)} ({site.kind.value})" for site in sites)
            raise AnchorResolutionError(
                f"{where} holds {len(sites)} sites ({instances}) and the log reports no scope "
                "that selects one"
            )
        return sites[0]

    def resolve(self, event: RawFailureEvent, wave: WaveformProvider) -> FailureAnchor:
        if not event.waveform_path:
            raise AnchorResolutionError(
                "the event names no waveform; analysis waits until the current run's trace "
                "is identified (spec 17)"
            )
        site = self.locate(event)
        config = self._config
        where = f"{site.file}:{site.line}"
        check = site.check
        if check is None:
            raise AnchorResolutionError(
                f"{where}: {site.check_note}. A schema-1 FailureAnchor names one signal and "
                "one expected value."
            )
        if site.kind is SiteKind.CONCURRENT and config.phase is not SamplingPhase.BEFORE:
            raise AnchorResolutionError(
                f"{where} is a concurrent assertion, which samples preponed values "
                "(IEEE 1800-2017 16.5.1); configure phase 'before'"
            )
        if site.clock is not None and site.clock.edge is not EdgeKind.POSEDGE:
            raise AnchorResolutionError(
                f"{where} is clocked on {site.clock.edge.value} {site.clock.signal}; schema-1 "
                "cycles count rising edges (spec 7)"
            )
        time = event.sim_time_ps
        if time is None:
            raise AnchorResolutionError(
                "the event has no time (set log_parser.time_unit when the log prints bare ticks); "
                "a failure time is never inferred"
            )
        try:
            return self._anchor(site, time, wave)
        except (AnchorResolutionError, TimelineError):
            raise  # TimelineError keeps Track A's diagnostic code (as in spec 17.5 item 8)
        except ContractError as error:
            raise AnchorResolutionError(f"{where} at {time} ps: {error}") from error

    # ---- internals --------------------------------------------------------

    def _anchor(self, site: AssertionSite, time: int, wave: WaveformProvider) -> FailureAnchor:
        config = self._config
        check = site.check
        assert check is not None
        coverage = wave.get_coverage()
        if not coverage.start_ps <= time <= coverage.end_ps:
            raise AnchorResolutionError(
                f"{time} ps lies outside the trace coverage "
                f"[{coverage.start_ps}, {coverage.end_ps}] ps"
            )
        # Track A's shared timeline: exact recorded edge, epoch and cycle (spec 17.1 item 3).
        observation = observation_at_edge(
            wave,
            clock_path=config.clock_path,
            reset_path=config.reset_path,
            reset_active=config.reset_active,
            time_ps=time,
            phase=config.phase,
        )
        checked = [f"{config.clock_path} rises at {time} ps"]
        if site.clock is None:
            checked.append("the assertion's own clock was not read from the source")
        else:
            own = self._trace_path(site.clock.signal)
            if own != config.clock_path:
                try:
                    wave.get_signal_decl(own)
                except SignalNotFoundError:
                    checked.append(f"the assertion clock {own} is not in the trace")
                else:
                    _require_rising_edge(wave, own, time, "the assertion clock")
                    checked.append(f"{own} rises at {time} ps")

        signal_path = self._trace_path(check.signal.path)
        decl = wave.get_signal_decl(signal_path)
        if decl.width != check.signal.width:
            raise AnchorResolutionError(
                f"{signal_path} is {decl.width} bits in the trace but {check.signal.width} in the RTL"
            )
        expected = LogicValue(width=decl.width, bits=check.expected)
        actual = wave.get_value_at(signal_path, time, phase=config.phase)
        if actual == expected:
            raise AnchorResolutionError(
                f"the trace shows {signal_path} = {actual.bits} ({config.phase.value}) at {time} ps, "
                "the value the assertion requires, so it does not reproduce the failure"
            )
        kind = FailureKind.VALUE_MISMATCH if actual.is_fully_known else FailureKind.UNKNOWN_VALUE
        name = site.label or site.task or site.kind.value
        implication = (
            f"; consequent of {site.implication}, antecedent {site.antecedent!r} not re-evaluated"
            if site.implication
            else ""
        )
        disable = f"; disable iff ({site.disable_iff}) not re-evaluated" if site.disable_iff else ""
        detail = (
            f"{site.kind.value} {name} at {site.file}:{site.line} failed: {site.expression}"
            f"{implication}{disable}; checked: {'; '.join(checked)}"
        )
        return FailureAnchor(
            kind=kind,
            mode=ComparisonMode.CYCLE,
            signal_path=signal_path,
            clock_path=config.clock_path,
            observation=observation,
            transaction_index=None,
            expected=expected,
            actual=actual,
            detail=detail,
        )

    def _trace_path(self, relative: str) -> str:
        scope = self._config.trace_scope
        return f"{scope}.{relative}" if relative else scope

    def _instance_path(self, site: AssertionSite) -> str:
        return self._trace_path(site.instance)

    def _scope_matches(self, scope: str, site: AssertionSite) -> bool:
        try:
            return scope_matches(
                scope,
                self._instance_path(site),
                label=site.label,
                trace_scope=self._config.trace_scope,
                simulator_roots=self._config.simulator_roots,
            )
        except ContractError:
            return False


def _agree(field: str, structured: str | None, parsed: str | None) -> str | None:
    """The event's own ``field``, or the one parsed from its raw message; never both differing.

    Spec 17.1: structured and parsed evidence that conflict are rejected, not overwritten.
    """
    if structured is not None and parsed is not None and structured != parsed:
        raise AnchorResolutionError(
            f"the event's {field} {structured!r} conflicts with {parsed!r} in its raw message"
        )
    return structured if structured is not None else parsed


def _require_rising_edge(wave: WaveformProvider, clock: str, time: int, what: str) -> None:
    width = wave.get_signal_decl(clock).width
    if width != 1:
        raise AnchorResolutionError(f"{what} {clock} is {width} bits wide; a clock is one bit")
    if wave.get_clock_edges(clock, time, time + 1) != (time,):
        raise AnchorResolutionError(
            f"{what} {clock} has no rising edge at {time} ps; a failure time is never moved "
            "to a nearby edge"
        )
