"""Parent-side resolution of captured monitor equality evidence (spec §17.3, §17.5).

The resolver returns a schema-1 single-signal anchor only when the closed
waveform reproduces the monitor's sample, the target is the first recorded
rising edge after that sample, and the value, clock and reset are stable and
available in between. Any other case raises a typed refusal. Nothing is
inferred from the Python message, and no phase is tried until it matches.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from src.contracts import (
    AnchorSource,
    ComparisonMode,
    ContractError,
    ContractModel,
    FailureAnchor,
    FailureKind,
    LogicValue,
    MonitorFailureEvidence,
    RawFailureEvent,
    SamplingPhase,
    SignalPath,
    WaveformProvider,
)
from src.hooks.cocotb_plugin.capture import in_simulator
from src.hooks.cocotb_resolver import _check_root
from src.waveform import observation_at_edge


class MonitorRefusal(StrEnum):
    """Stable refusal codes for Track C's text and JSON output."""

    IN_SIMULATOR = "in_simulator"
    INVALID_EVIDENCE = "invalid_evidence"
    EVENT_MISMATCH = "event_mismatch"
    TEST_MISMATCH = "test_mismatch"
    HINT_MISMATCH = "hint_mismatch"
    PHASE_POLICY_MISMATCH = "phase_policy_mismatch"
    COMPETING_PREDICATE = "competing_predicate"
    NO_WAVEFORM = "no_waveform"
    WIDTH_MISMATCH = "width_mismatch"
    OUTSIDE_COVERAGE = "outside_coverage"
    SAMPLE_NOT_REPRODUCED = "sample_not_reproduced"
    EDGE_NOT_RECORDED = "edge_not_recorded"
    EDGE_NOT_FIRST = "edge_not_first"
    DATA_UNAVAILABLE = "data_unavailable"
    SIGNAL_CHANGED = "signal_changed"
    CLOCK_UNKNOWN = "clock_unknown"
    RESET_BETWEEN = "reset_between"
    TARGET_NOT_REPRODUCED = "target_not_reproduced"
    MATCHES_EXPECTED = "matches_expected"


# Combined ruling (§17.5 item 8): the resolver's own refusals carry a stable
# code for Track C (Dev 3 seat); Track A's typed errors propagate unchanged with
# their diagnostics (Dev 2 seat).
class MonitorResolutionError(ContractError):
    """The monitor evidence, consumer context and waveform do not agree."""

    def __init__(self, code: MonitorRefusal, message: str) -> None:
        self.code = code
        super().__init__(f"{code.value}: {message}")


# Reconciled decision 2 (§17.5 item 2): check_id is NOT pinned here. Dev 2's
# seat wanted it pinned; Dev 3's seat noted it names one occurrence
# (e.g. store[17].data), which runner-level config keyed by test name cannot
# know, and exception-identity binding already makes the check unique. It is
# reported verbatim in the anchor detail instead.
class MonitorContext(ContractModel):
    """Consumer configuration for one test's monitor checks (spec §17.5 item 2).

    Hint-to-path mappings, reset polarity and the phase policy are declared,
    never inferred. ``check_id`` and the expectation are per-occurrence
    evidence, so they are reported rather than pinned here.
    """

    test_name: Annotated[str, Field(min_length=1, pattern=r"\S")]
    signal_hint: SignalPath
    signal_path: SignalPath
    clock_hint: SignalPath
    clock_path: SignalPath
    reset_path: SignalPath
    reset_active: Literal["0", "1"]
    sample_phase: SamplingPhase
    edge_phase: SamplingPhase
    # Track A's explicit unnamed-root name, recorded with the paths it qualifies
    # (spec §17.5 item 9); replay loads the trace with it. Never implicit.
    unnamed_root: Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_$]*$")] | None = None

    @model_validator(mode="after")
    def _check_context(self) -> Self:
        if self.signal_path in (self.clock_path, self.reset_path):
            raise ValueError("the checked signal must differ from the clock and reset")
        if self.clock_path == self.reset_path:
            raise ValueError("clock and reset paths must differ")
        _check_root(self.unnamed_root, self.signal_path, self.clock_path, self.reset_path)
        return self


def _refuse(code: MonitorRefusal, message: str) -> MonitorResolutionError:
    return MonitorResolutionError(code, message)


# Reconciled decision 1 (§17.5 item 1): conform to the existing AnchorResolver
# protocol with the envelope required at construction (Dev 2's seat) rather
# than a separate envelope-typed method (Dev 3's seat). Both block a stripped
# failure; this keeps §17.3's "no new AnchorResolver signature".
class MonitorAnchorResolver:
    """AnchorResolver for one captured monitor equality envelope.

    The envelope is required at construction. ``resolve`` refuses any event
    other than the envelope's own failure, so a stripped failure cannot be
    resolved here without its check. Load the provider from
    ``evidence.failure.waveform_path`` after the simulator has returned. That
    binding is the caller's obligation, since a provider does not carry its path.
    Track A's typed errors (TimelineError, DataUnavailableError,
    SignalNotFoundError, OutOfRangeError) propagate unchanged.
    """

    def __init__(
        self, context: MonitorContext, evidence: MonitorFailureEvidence
    ) -> None:
        if not isinstance(evidence, MonitorFailureEvidence):
            raise _refuse(
                MonitorRefusal.INVALID_EVIDENCE,
                "a MonitorFailureEvidence envelope is required",
            )
        self.context = context
        self.evidence = evidence

    def _check_binding(self, event: RawFailureEvent) -> None:
        context, evidence = self.context, self.evidence
        failure, check = evidence.failure, evidence.check
        if event != failure:
            raise _refuse(
                MonitorRefusal.EVENT_MISMATCH,
                "event is not this envelope's failure",
            )
        if failure.source is not AnchorSource.COCOTB_HOOK:
            raise _refuse(
                MonitorRefusal.INVALID_EVIDENCE, "monitor evidence requires cocotb_hook"
            )
        if failure.test_name != context.test_name:
            raise _refuse(
                MonitorRefusal.TEST_MISMATCH,
                f"evidence test {failure.test_name!r} is not {context.test_name!r}",
            )
        if (check.signal_hint, check.clock_hint) != (
            context.signal_hint,
            context.clock_hint,
        ):
            raise _refuse(
                MonitorRefusal.HINT_MISMATCH,
                "check hints do not exactly match the declared signal and clock hints",
            )
        if (check.sample_phase, check.edge_phase) != (
            context.sample_phase,
            context.edge_phase,
        ):
            raise _refuse(
                MonitorRefusal.PHASE_POLICY_MISMATCH,
                "check phases do not match the declared phase policy",
            )
        # Reconciled decision 3 (§17.5 item 3): refuse (Dev 2's seat) rather than
        # ignore (Dev 3's seat). Parsed values mean a second, assertion-derived
        # predicate competes with the typed check; refusing is the safer side.
        if failure.expected_val is not None or failure.actual_val is not None:
            raise _refuse(
                MonitorRefusal.COMPETING_PREDICATE,
                "a parsed assertion comparison competes with the typed check",
            )
        if not failure.waveform_path:
            raise _refuse(
                MonitorRefusal.NO_WAVEFORM,
                "evidence has no unique current-run waveform",
            )

    def _check_interval(self, wave: WaveformProvider) -> None:
        """Historical transfer from an earlier settled sample to the edge."""
        context, check = self.context, self.evidence.check
        sample, edge = check.sample_time_ps, check.edge_time_ps
        edges = wave.get_clock_edges(context.clock_path, sample + 1, edge + 1)
        if edge not in edges:
            raise _refuse(
                MonitorRefusal.EDGE_NOT_RECORDED,
                f"{edge} ps is not a recorded rising edge of {context.clock_path}",
            )
        if edges != (edge,):
            raise _refuse(
                MonitorRefusal.EDGE_NOT_FIRST,
                f"rising edges {list(edges)} follow the sample; "
                f"{edge} ps is not the first",
            )
        window = wave.get_window_slice(
            [context.signal_path, context.clock_path, context.reset_path], sample, edge
        )
        if window.unavailable:
            raise _refuse(
                MonitorRefusal.DATA_UNAVAILABLE,
                "a dump gap lies between the sample and the edge",
            )
        signal, clock, reset = window.signals
        if signal.initial != check.actual or signal.samples:
            raise _refuse(
                MonitorRefusal.SIGNAL_CHANGED,
                "the signal did not hold the sampled value until the edge",
            )
        clock_values = [clock.initial, *(s.value for s in clock.samples)]
        if any(value is None or not value.is_fully_known for value in clock_values):
            raise _refuse(
                MonitorRefusal.CLOCK_UNKNOWN,
                "the clock is unknown between the sample and the edge",
            )
        inactive = LogicValue(width=1, bits="1" if context.reset_active == "0" else "0")
        if reset.initial != inactive or reset.samples:
            raise _refuse(
                MonitorRefusal.RESET_BETWEEN,
                "reset was not known-inactive throughout the sample-to-edge interval",
            )

    def resolve(self, event: RawFailureEvent, wave: WaveformProvider) -> FailureAnchor:
        if in_simulator():
            raise _refuse(
                MonitorRefusal.IN_SIMULATOR,
                "resolution belongs to the parent after simulator exit",
            )
        self._check_binding(event)
        context, failure, check = (
            self.context,
            self.evidence.failure,
            self.evidence.check,
        )
        width = wave.get_signal_decl(context.signal_path).width
        if width != check.actual.width:
            raise _refuse(
                MonitorRefusal.WIDTH_MISMATCH,
                f"trace width {width} disagrees with the {check.actual.width}-bit check",
            )
        coverage = wave.get_coverage()
        sample, edge = check.sample_time_ps, check.edge_time_ps
        if not coverage.start_ps <= sample <= edge <= coverage.end_ps:
            raise _refuse(
                MonitorRefusal.OUTSIDE_COVERAGE,
                "the sample or edge lies outside trace coverage",
            )
        sampled = wave.get_value_at(
            context.signal_path, sample, phase=check.sample_phase
        )
        if sampled != check.actual:
            raise _refuse(
                MonitorRefusal.SAMPLE_NOT_REPRODUCED,
                f"waveform has {sampled.bits} at the sample, monitor captured "
                f"{check.actual.bits}",
            )
        if sample < edge:
            self._check_interval(wave)
        observation = observation_at_edge(
            wave,
            clock_path=context.clock_path,
            reset_path=context.reset_path,
            reset_active=context.reset_active,
            time_ps=edge,
            phase=check.edge_phase,
        )
        actual = wave.get_value_at(context.signal_path, edge, phase=check.edge_phase)
        if actual != check.actual:
            raise _refuse(
                MonitorRefusal.TARGET_NOT_REPRODUCED,
                f"waveform has {actual.bits} at the edge, monitor captured "
                f"{check.actual.bits}",
            )
        if actual == check.expected:
            raise _refuse(
                MonitorRefusal.MATCHES_EXPECTED,
                "the reproduced value matches the expectation",
            )
        return FailureAnchor(
            kind=FailureKind.VALUE_MISMATCH
            if actual.is_fully_known
            else FailureKind.UNKNOWN_VALUE,
            mode=ComparisonMode.CYCLE,
            signal_path=context.signal_path,
            clock_path=context.clock_path,
            observation=observation,
            expected=check.expected,
            actual=actual,
            detail=(
                f"Monitor check {check.check_id!r} in {failure.test_name} "
                f"(monitor-declared, unauthenticated; expectation origin: "
                f"{check.expectation_origin!r}). {context.signal_hint} maps to "
                f"{context.signal_path} and {context.clock_hint} to "
                f"{context.clock_path} by consumer declaration. Sampled "
                f"{actual.bits} at {sample} ps ({check.sample_phase.value}); "
                f"rising edge at {edge} ps ({check.edge_phase.value}); Python "
                f"failure at {failure.sim_time_ps} ps. Expected {check.expected.bits}. "
                "The waveform reproduces the sample and edge values, and the "
                "value, clock and reset were stable and available in between."
            ),
        )


__all__ = [
    "MonitorAnchorResolver",
    "MonitorContext",
    "MonitorRefusal",
    "MonitorResolutionError",
]
