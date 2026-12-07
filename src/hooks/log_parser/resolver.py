"""Resolve a log ``RawFailureEvent`` into a schema-1 ``FailureAnchor`` (spec 17).

``LogAnchorResolver`` implements the ``AnchorResolver`` protocol for events that
name an RTL location. It refuses instead of guessing. Its own refusals raise
``AnchorResolutionError``; errors from the trace and Track A's timeline
(``SignalNotFoundError``, ``OutOfRangeError``, ``DataUnavailableError``,
``IndeterminateClockError``, ``TimelineError``) propagate unchanged, as for the
cocotb resolvers (spec 17.5 item 8).

1. The event must name a waveform, an RTL file and line, and a time. A time
   converted from bare ticks must have been converted in the trace's own
   timescale (``ResolverConfig.trace_timescale``): both Verilator and Icarus
   print run-time times in the global time precision, which is the VCD
   ``$timescale``.
2. ``AssertionIndex.find`` locates the site at ``rtl_file:rtl_line``. Several
   sites (one module, several instances or generate iterations) are narrowed
   by the scope and label the simulator printed, which must also agree when
   there is only one site. They come from the event's ``scope`` / ``label``
   fields (spec 17.1) or from its raw message; if both are present they must
   be equal, and a reported label never falls back to a site with another
   label. Verilator 5 always appends a labeled assertion's label to the scope,
   so for a Verilator event a labeled site requires it. A simulator root such
   as ``TOP.`` is mapped only when configured (``simulator_roots``, spec 17.2),
   and the anchor reports the mapping.
3. The site's expression must reduce to one signal and one required value
   (``AssertionSite.check``): ``s``, ``!s``, ``s == C``, as a boolean or as the
   consequent of ``|->`` / ``|=>``. Other expressions are not representable as
   a schema-1 anchor; their sites are still returned by ``locate``.
4. The configured phase is checked, not chosen. A concurrent assertion samples
   preponed values (IEEE 1800-2017 16.5.1), and an immediate assertion in a
   block triggered by a clock edge reads values before that edge's
   nonblocking updates, so both require ``before``. An immediate assertion
   outside an edge-triggered block is refused: its sampling phase at an edge
   cannot be established.
5. Time is never snapped, rounded, or derived from a period. Track A's shared
   ``observation_at_edge`` (spec 17.1 item 3) requires an exact recorded
   rising edge of ``clock_path`` and numbers the epoch and cycle (spec 6.1 and
   7). The site's own clock, when the trace declares it, must rise there too.
6. The trace must reproduce the failure (spec 5.1): the signal's value at the
   edge, in the configured phase, is not the required value.
7. Evidence the event carries is checked against the anchor, never dropped
   (spec 17.1): every ``dut_signal_hints`` entry must name the anchored
   signal, and ``expected_val`` / ``actual_val``, when present, must be the
   anchor's bits at the signal's width.

The resolver does not re-evaluate an implication's antecedent or a
``disable iff`` condition; the anchor's ``detail`` says so.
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
from src.hooks.log_parser.config import LogConfigError, LogParserConfig, canonical_time_unit
from src.hooks.log_parser.hierarchy import (
    DEFAULT_SIMULATOR_ROOTS,
    canonical_trace_path,
    path_candidates,
    split_path,
)
from src.hooks.log_parser.parser import match_record
from src.waveform.timeline import observation_at_edge


class AnchorResolutionError(ContractError):
    """The event, the RTL, and the trace do not determine one failure anchor."""


@dataclass(frozen=True, slots=True)
class ResolverConfig:
    """Context the event does not carry; supplied by the caller, never inferred.

    ``trace_scope`` is the trace path of the analyzed top instance (for example
    ``tb.dut`` when the analyzed top is the DUT module, or ``tb`` when it is the
    testbench). ``clock_path`` and ``reset_path`` are trace paths;
    ``reset_active`` is ``"0"`` or ``"1"``. ``trace_timescale`` is the trace's
    ``$timescale`` (for example ``"1ps"``); it is required to resolve an event
    whose time was converted from bare ticks. ``simulator_roots`` lists the
    leading scope components (such as ``"TOP"``) the caller has established
    the simulator adds; none are mapped by default (spec 17.2).
    """

    clock_path: str
    reset_path: str
    reset_active: str
    phase: SamplingPhase
    trace_scope: str
    trace_timescale: str | None = None
    simulator_roots: tuple[str, ...] = DEFAULT_SIMULATOR_ROOTS

    def __post_init__(self) -> None:
        if self.reset_active not in ("0", "1"):
            raise AnchorResolutionError("reset_active must be '0' or '1'")
        if not isinstance(self.phase, SamplingPhase):
            raise AnchorResolutionError("phase must be a SamplingPhase")
        for path in (self.clock_path, self.reset_path, self.trace_scope):
            split_path(path)
        if self.trace_timescale is not None:
            try:
                canonical_time_unit(self.trace_timescale)
            except LogConfigError as error:
                raise AnchorResolutionError(f"trace_timescale: {error}") from error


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
        scope, label = self._reported(event)
        if scope is not None:
            candidates = self._candidates(scope)  # raises for an escaped or malformed scope
            verilator = event.simulator == "verilator"
            matching = tuple(site for site in sites if self._scope_matches(candidates, site, verilator))
            if not matching:
                instances = ", ".join(self._instance_path(site) for site in sites)
                raise AnchorResolutionError(
                    f"the log reports scope {scope!r} for {where}, but the site there is in "
                    f"{instances}; check trace_scope ({self._config.trace_scope!r}) and "
                    "simulator_roots"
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
        self._require_phase(site, where)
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
        self._require_trace_timescale(event)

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
        checked.extend(self._check_event_evidence(event, wave, signal_path, expected, actual))
        checked.extend(self._root_mapping(event))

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

    # ---- checks -----------------------------------------------------------

    def _require_phase(self, site: AssertionSite, where: str) -> None:
        phase = self._config.phase
        if site.kind is SiteKind.CONCURRENT and phase is not SamplingPhase.BEFORE:
            raise AnchorResolutionError(
                f"{where} is a concurrent assertion, which samples preponed values "
                "(IEEE 1800-2017 16.5.1); configure phase 'before'"
            )
        if site.kind is SiteKind.IMMEDIATE:
            if site.clock is None:
                raise AnchorResolutionError(
                    f"{where} is an immediate assertion outside a block triggered by a clock edge, "
                    "so the phase it sampled at an edge cannot be established"
                )
            if phase is not SamplingPhase.BEFORE:
                raise AnchorResolutionError(
                    f"{where} is an immediate assertion in a block triggered by "
                    f"{site.clock.edge.value} {site.clock.signal}; it reads values before that "
                    "edge's nonblocking updates, so configure phase 'before'"
                )

    def _require_trace_timescale(self, event: RawFailureEvent) -> None:
        """A time converted from bare ticks must have used the trace's own timescale."""
        if event.timescale_unit is None:
            return
        try:
            unit = canonical_time_unit(event.timescale_unit)
        except LogConfigError as error:
            raise AnchorResolutionError(f"the event's timescale_unit: {error}") from error
        trace = self._config.trace_timescale
        if trace is None:
            raise AnchorResolutionError(
                f"the event's time was converted from ticks of {unit}; supply trace_timescale "
                "so it can be checked against the trace"
            )
        if canonical_time_unit(trace) != unit:
            raise AnchorResolutionError(
                f"the event's time was converted from ticks of {unit}, but the trace's timescale "
                f"is {canonical_time_unit(trace)}; simulators print run-time times in the trace "
                "precision, so log_parser.time_unit is wrong"
            )

    def _check_event_evidence(
        self,
        event: RawFailureEvent,
        wave: WaveformProvider,
        signal_path: str,
        expected: LogicValue,
        actual: LogicValue,
    ) -> list[str]:
        """Spec 17.1: evidence the event carries must agree with the anchor, or it is refused."""
        checked: list[str] = []
        for hint in event.dut_signal_hints:
            named = canonical_trace_path(
                hint,
                wave,
                trace_scope=self._config.trace_scope,
                simulator_roots=self._config.simulator_roots,
            )
            if named != signal_path:
                raise AnchorResolutionError(
                    f"the event's signal hint {hint!r} names {named}, but the assertion's signal "
                    f"is {signal_path}"
                )
            checked.append(f"signal hint {hint!r} names {signal_path}")
        for role, text, value in (
            ("expected_val", event.expected_val, expected),
            ("actual_val", event.actual_val, actual),
        ):
            if text is None:
                continue
            bits = text.strip().lower()
            if len(bits) != value.width or any(bit not in "01xz" for bit in bits):
                raise AnchorResolutionError(
                    f"the event's {role} {text!r} is not a {value.width}-bit binary value, so it "
                    "cannot be compared with the anchor"
                )
            if bits != value.bits:
                raise AnchorResolutionError(
                    f"the event's {role} {text!r} contradicts the anchor's {value.bits}"
                )
            checked.append(f"{role} {text!r} agrees")
        return checked

    def _reported(self, event: RawFailureEvent) -> tuple[str | None, str | None]:
        parsed = match_record(event.raw_message, event.simulator, self._log_config) or {}
        return (
            _agree("scope", event.scope, parsed.get("scope")),
            _agree("label", event.label, parsed.get("label")),
        )

    def _root_mapping(self, event: RawFailureEvent) -> list[str]:
        """Spec 17.2: a mapped simulator root is reported, never silent."""
        scope, _ = self._reported(event)
        if scope is None:
            return []
        return [
            f"simulator root {root!r} in the reported scope {scope!r} mapped by configuration"
            for root in self._config.simulator_roots
            if scope.startswith(f"{root}.")
        ]

    # ---- paths ------------------------------------------------------------

    def _trace_path(self, relative: str) -> str:
        scope = self._config.trace_scope
        return f"{scope}.{relative}" if relative else scope

    def _instance_path(self, site: AssertionSite) -> str:
        return self._trace_path(site.instance)

    def _candidates(self, scope: str) -> frozenset[str]:
        return frozenset(
            path_candidates(
                scope,
                trace_scope=self._config.trace_scope,
                simulator_roots=self._config.simulator_roots,
            )
        )

    def _scope_matches(self, candidates: frozenset[str], site: AssertionSite, verilator: bool) -> bool:
        """Whether a reported scope denotes the site's instance (and label).

        Verilator 5 appends a labeled assertion's label to the scope it prints,
        so for a Verilator event a labeled site requires the labeled form.
        """
        instance = self._instance_path(site)
        if site.label:
            targets = {f"{instance}.{site.label}"} if verilator else {instance, f"{instance}.{site.label}"}
        else:
            targets = {instance}
        return not candidates.isdisjoint(targets)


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
