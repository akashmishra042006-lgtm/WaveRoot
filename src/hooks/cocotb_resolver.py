"""Parent-side resolution of explicitly configured cocotb equality failures.

RawFailureEvent does not encode Python predicate semantics or value radix.
EqualityContext is the caller's declaration of the check, not an inference
from the exception message. Arbitrary assertions remain unsupported.
"""

from __future__ import annotations

import re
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
    RawFailureEvent,
    SamplingPhase,
    SignalPath,
    WaveformProvider,
)
from src.hooks.cocotb_plugin.capture import in_simulator
from src.waveform import observation_at_edge


class CocotbResolutionError(ContractError):
    """The declared check, captured evidence and waveform do not agree."""


class ValueEncoding(StrEnum):
    BITS = "bits"
    UNSIGNED_DECIMAL = "unsigned_decimal"
    SIGNED_DECIMAL = "signed_decimal"
    BOOLEAN = "boolean"


def _check_root(root: str | None, *paths: str) -> None:
    """Paths declared under an unnamed-root mapping must name that root."""
    if root is not None and not all(p.startswith(f"{root}.") for p in paths):
        raise ValueError(f"with unnamed_root {root!r}, every declared trace path must start with {root + '.'!r}")


class EqualityContext(ContractModel):
    """Caller-declared single-signal equality, bound to an exact test name.

    The caller must establish that this test checks the declared signal against
    expected at the given phase. Neither signal mapping nor radix is guessed.
    Keep this declaration outside simulator callbacks; load the closed waveform
    named by the event before calling resolve.
    """

    test_name: Annotated[str, Field(min_length=1)]
    signal_hint: SignalPath
    signal_path: SignalPath
    clock_path: SignalPath
    reset_path: SignalPath
    reset_active: Literal["0", "1"]
    phase: SamplingPhase
    expected: LogicValue
    expected_encoding: ValueEncoding
    actual_encoding: ValueEncoding
    # Track A's explicit name for the trace's unnamed root scope (for example
    # "TOP" for cocotb + Verilator), recorded with the paths it qualifies so a
    # replay loads the trace the same way without a flag or working-directory
    # config. Never applied implicitly.
    unnamed_root: Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_$]*$")] | None = None

    @model_validator(mode="after")
    def _known_expected(self) -> Self:
        _check_root(self.unnamed_root, self.signal_path, self.clock_path, self.reset_path)
        if not self.expected.is_fully_known:
            raise ValueError("schema-1 equality expectations must be fully known")
        if (
            ValueEncoding.BOOLEAN in (self.expected_encoding, self.actual_encoding)
            and self.expected.width != 1
        ):
            raise ValueError("boolean encoding requires a one-bit signal")
        return self


def _value(
    text: str | None, encoding: ValueEncoding, width: int, role: str
) -> LogicValue:
    if text is None:
        raise CocotbResolutionError(f"captured {role} value is missing")
    try:
        if encoding is ValueEncoding.BITS:
            # Exact-width bits only: no padding, radix guessing or X/Z coercion.
            return LogicValue(width=width, bits=text)
        if encoding is ValueEncoding.BOOLEAN:
            if width != 1 or text not in ("True", "False"):
                raise ValueError("boolean values must be True or False on one bit")
            return LogicValue(width=1, bits="1" if text == "True" else "0")
        signed = encoding is ValueEncoding.SIGNED_DECIMAL
        pattern = r"(?:0|[1-9][0-9]*|-[1-9][0-9]*)" if signed else r"(?:0|[1-9][0-9]*)"
        if re.fullmatch(pattern, text) is None:
            raise ValueError("expected a canonical decimal integer")
        number = int(text)
        low, high = (
            (-(1 << (width - 1)), 1 << (width - 1)) if signed else (0, 1 << width)
        )
        if not low <= number < high:
            raise ValueError(f"value does not fit the declared {width}-bit encoding")
        return LogicValue.from_unsigned(number % (1 << width), width)
    except ValueError as error:
        raise CocotbResolutionError(
            f"invalid captured {role} ({encoding.value}): {error}"
        ) from error


class CocotbAnchorResolver:
    """AnchorResolver for a caller-declared, single-signal equality check.

    Does not load files, shift timestamps, infer phase, or parse raw_message.
    The caller supplies the provider loaded from the event's current-run
    waveform after its synchronous simulator invocation has returned.
    """

    def __init__(self, context: EqualityContext) -> None:
        self.context = context

    def resolve(self, event: RawFailureEvent, wave: WaveformProvider) -> FailureAnchor:
        if in_simulator():
            raise CocotbResolutionError(
                "resolution belongs to the parent after simulator exit"
            )
        context = self.context
        if event.source is not AnchorSource.COCOTB_HOOK:
            raise CocotbResolutionError(
                "this resolver accepts cocotb_hook evidence only"
            )
        if event.test_name != context.test_name:
            raise CocotbResolutionError(
                "event test_name does not match the declared equality check"
            )
        if not event.waveform_path:
            raise CocotbResolutionError("event has no unique current-run waveform")
        if event.sim_time_ps is None:
            raise CocotbResolutionError("event has no exact failure timestamp")
        hints = set(event.dut_signal_hints)
        if context.signal_hint not in hints:
            raise CocotbResolutionError(
                "declared signal hint is absent from captured evidence"
            )
        # Capture also records enclosing handles such as dut. They do not name
        # additional operands. Any unrelated hint makes this evidence ambiguous.
        unrelated = {
            hint
            for hint in hints
            if hint != context.signal_hint
            and not context.signal_hint.startswith(hint + ".")
        }
        if unrelated:
            raise CocotbResolutionError(
                f"captured hints include unrelated operands: {sorted(unrelated)}"
            )
        width = wave.get_signal_decl(context.signal_path).width
        if width != context.expected.width:
            raise CocotbResolutionError(
                "declared expectation width disagrees with the trace signal"
            )
        expected = _value(
            event.expected_val, context.expected_encoding, width, "expected"
        )
        if expected != context.expected:
            raise CocotbResolutionError(
                "captured expectation disagrees with the declared equality check"
            )
        captured = _value(event.actual_val, context.actual_encoding, width, "actual")
        observation = observation_at_edge(
            wave,
            clock_path=context.clock_path,
            reset_path=context.reset_path,
            reset_active=context.reset_active,
            time_ps=event.sim_time_ps,
            phase=context.phase,
        )
        actual = wave.get_value_at(
            context.signal_path, event.sim_time_ps, phase=context.phase
        )
        if actual != captured:
            raise CocotbResolutionError(
                "waveform does not reproduce the captured actual value at the declared phase"
            )
        if actual == expected:
            raise CocotbResolutionError(
                "waveform matches the expectation; it does not reproduce a failure"
            )
        return FailureAnchor(
            kind=FailureKind.VALUE_MISMATCH
            if actual.is_fully_known
            else FailureKind.UNKNOWN_VALUE,
            mode=ComparisonMode.CYCLE,
            signal_path=context.signal_path,
            clock_path=context.clock_path,
            observation=observation,
            expected=expected,
            actual=actual,
            detail=(
                f"Caller-declared equality for {context.test_name}: {context.signal_hint} maps explicitly to "
                f"{context.signal_path}; expected {expected.bits}, captured and reproduced {actual.bits} "
                f"at {event.sim_time_ps} ps ({context.phase.value}, caller-supplied phase). "
                "Python predicate semantics and phase are declared by the caller, not inferred from the message."
            ),
        )
