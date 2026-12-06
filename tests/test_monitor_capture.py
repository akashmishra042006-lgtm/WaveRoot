"""Monitor capture helpers: synthetic clock readings, not waveform analysis."""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from src.contracts import LogicValue, SamplingPhase
from src.hooks import monitor_capture as capture


class Vector:
    _path = "tb.q"
    value = "10XZ"

    def __len__(self) -> int:
        return 4


def test_keeps_actual_sample_time_and_bits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(capture, "in_simulator", lambda: True)
    times = iter([2**70 + 1, 2**70 + 7])
    monkeypatch.setattr(capture, "simulation_time_ps", lambda: next(times))
    signal = Vector()
    sample = capture.sample_monitor_value(
        signal, clock=SimpleNamespace(_path="tb.clk"), phase=SamplingPhase.SETTLED
    )
    signal.value = "0000"  # The helper must retain the earlier read.
    check = capture.record_monitor_equality_edge(
        sample,
        expected=LogicValue(width=4, bits="1010"),
        check_id="check[1]",
        expectation_origin="external oracle",
        phase=SamplingPhase.BEFORE,
    )
    assert check.sample_time_ps == 2**70 + 1
    assert check.edge_time_ps == 2**70 + 7
    assert check.actual.bits == "10xz"


def test_no_sampling_outside_simulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(capture, "in_simulator", lambda: False)
    with pytest.raises(RuntimeError, match="active simulator"):
        capture.sample_monitor_value(
            Vector(), clock=SimpleNamespace(_path="tb.clk"), phase=SamplingPhase.SETTLED
        )


def test_earlier_edge_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(capture, "in_simulator", lambda: True)
    times = iter([15000, 14000])
    monkeypatch.setattr(capture, "simulation_time_ps", lambda: next(times))
    sample = capture.sample_monitor_value(
        Vector(), clock=SimpleNamespace(_path="tb.clk"), phase=SamplingPhase.SETTLED
    )
    with pytest.raises(ValidationError, match="sample time"):
        capture.record_monitor_equality_edge(
            sample,
            expected=LogicValue(width=4, bits="1010"),
            check_id="check",
            expectation_origin="external oracle",
            phase=SamplingPhase.BEFORE,
        )
