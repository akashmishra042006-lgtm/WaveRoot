"""Opt-in, two-step monitor sampling; never opens a waveform or runs analysis."""

from __future__ import annotations

from typing import Any

from src.contracts import (
    ContractModel,
    LogicValue,
    MonitorEqualitySample,
    SamplingPhase,
    SignalPath,
    TimePs,
)
from src.hooks.cocotb_plugin.capture import (
    MonitorEqualityFailure,
    in_simulator,
    simulation_time_ps,
)

__all__ = [
    "CapturedMonitorValue",
    "MonitorEqualityFailure",
    "record_monitor_equality_edge",
    "sample_monitor_value",
]


class CapturedMonitorValue(ContractModel):
    signal_hint: SignalPath
    clock_hint: SignalPath
    sample_time_ps: TimePs
    sample_phase: SamplingPhase
    actual: LogicValue


def sample_monitor_value(
    handle: Any, *, clock: Any, phase: SamplingPhase
) -> CapturedMonitorValue:
    """Call at the actual read, in a phase the testbench explicitly establishes.

    For settled sampling, await ReadOnly before calling. No trigger or phase is
    inferred here. Four-state vector handles only; invalid representations fail.
    """
    if not in_simulator():
        raise RuntimeError("monitor sampling requires the active simulator")
    time_ps = simulation_time_ps()
    return CapturedMonitorValue(
        signal_hint=handle._path,
        clock_hint=clock._path,
        sample_time_ps=time_ps,
        sample_phase=phase,
        actual=LogicValue(width=len(handle), bits=str(handle.value)),
    )


def record_monitor_equality_edge(
    sample: CapturedMonitorValue,
    *,
    expected: LogicValue,
    check_id: str,
    expectation_origin: str,
    phase: SamplingPhase,
) -> MonitorEqualitySample:
    """Call at the actual target RisingEdge, retaining the earlier sample.

    The caller establishes the trigger and oracle. This captures time rather
    than accepting an estimated edge or relabeling the earlier read. A consumer
    must still reproduce the value, stability and clock/reset context.
    Equal values raise: callers only emit this evidence for an actual mismatch.
    """
    if not in_simulator():
        raise RuntimeError("monitor edge capture requires the active simulator")
    return MonitorEqualitySample(
        check_id=check_id,
        expectation_origin=expectation_origin,
        signal_hint=sample.signal_hint,
        clock_hint=sample.clock_hint,
        sample_time_ps=sample.sample_time_ps,
        sample_phase=sample.sample_phase,
        edge_time_ps=simulation_time_ps(),
        edge_phase=phase,
        expected=expected,
        actual=sample.actual,
    )
