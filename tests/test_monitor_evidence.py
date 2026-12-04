"""Synthetic contract checks only; no monitor or resolver implementation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.contracts import MonitorFailureEvidence, RawFailureEvent

FIXTURE = Path(__file__).parent / "fixtures" / "monitor_equality_synthetic.json"


def data() -> dict:
    return json.loads(FIXTURE.read_text())


def test_distinct_sample_edge_and_failure_times_roundtrip_without_rewriting() -> None:
    evidence = MonitorFailureEvidence.model_validate(data())
    assert (
        evidence.check.sample_time_ps,
        evidence.check.edge_time_ps,
        evidence.failure.sim_time_ps,
    ) == (14000, 15000, 20000)
    assert (
        MonitorFailureEvidence.model_validate_json(evidence.model_dump_json())
        == evidence
    )
    wire = json.loads(evidence.model_dump_json())
    assert wire["check"]["sample_time_ps"] == "14000"
    assert wire["check"]["edge_time_ps"] == "15000"
    assert wire["failure"]["sim_time_ps"] == "20000"


def test_old_consumers_fail_closed_and_raw_event_remains_unchanged() -> None:
    payload = data()
    with pytest.raises(ValidationError):
        RawFailureEvent.model_validate(payload)
    original = RawFailureEvent.model_validate(payload["failure"])
    assert MonitorFailureEvidence.model_validate(payload).failure == original
    assert "check" not in original.model_dump()


@pytest.mark.parametrize("phase", ["before", "settled"])
def test_direct_edge_samples_require_no_historical_time_substitution(
    phase: str,
) -> None:
    payload = data()
    payload["check"].update(
        sample_time_ps="15000", sample_phase=phase, edge_phase=phase
    )
    assert MonitorFailureEvidence.model_validate(payload).check.sample_time_ps == 15000


def test_large_exact_times_and_unknown_actual_are_preserved() -> None:
    payload = data()
    start = 2**70 + 1
    payload["check"].update(
        sample_time_ps=str(start),
        edge_time_ps=str(start + 7),
        actual={"width": 4, "bits": "10XZ"},
    )
    payload["failure"]["sim_time_ps"] = str(start + 13)
    evidence = MonitorFailureEvidence.model_validate(payload)
    assert evidence.check.actual.bits == "10xz"
    assert evidence.failure.sim_time_ps == start + 13
    assert json.loads(evidence.model_dump_json())["check"]["edge_time_ps"] == str(
        start + 7
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"sample_time_ps": "15001"},
        {"edge_time_ps": "20001"},
        {"sample_time_ps": "15000", "sample_phase": "settled", "edge_phase": "before"},
        {"sample_phase": "before"},
        {"edge_phase": "settled"},
        {"actual": {"width": 1, "bits": "0"}},
        {"actual": {"width": 4, "bits": "0011"}},
        {"expected": {"width": 4, "bits": "x011"}},
        {"expected": {"width": 4, "bits": "101"}},
        {"signal_hint": "dut..wdata"},
        {"clock_hint": ""},
        {"check_id": " "},
        {"expectation_origin": ""},
        {"predicate": "valid && ready"},
    ],
)
def test_refuses_inconsistent_or_out_of_scope_checks(changes: dict) -> None:
    payload = data()
    payload["check"].update(changes)
    with pytest.raises(ValidationError):
        MonitorFailureEvidence.model_validate(payload)


@pytest.mark.parametrize("field", ["sample_time_ps", "edge_time_ps"])
@pytest.mark.parametrize("value", [True, 15.0, "1.5", "015000", "-1", -1])
def test_never_coerces_monitor_times(field: str, value: object) -> None:
    payload = data()
    payload["check"][field] = value
    with pytest.raises(ValidationError):
        MonitorFailureEvidence.model_validate(payload)


@pytest.mark.parametrize(
    "changes",
    [
        {"source": "sim_log_sva"},
        {"sim_time_ps": None},
        {"sim_time_ps": "14999"},
        {"test_name": " "},
    ],
)
def test_requires_known_ordered_failure_binding(changes: dict) -> None:
    payload = data()
    payload["failure"].update(changes)
    with pytest.raises(ValidationError):
        MonitorFailureEvidence.model_validate(payload)


@pytest.mark.parametrize("version", [True, "1", 1.0, 0, 2])
def test_unknown_or_coerced_envelope_version_is_rejected(version: object) -> None:
    payload = data()
    payload["evidence_version"] = version
    with pytest.raises(ValidationError):
        MonitorFailureEvidence.model_validate(payload)


@pytest.mark.parametrize(
    "field",
    [
        "check_id",
        "expectation_origin",
        "signal_hint",
        "clock_hint",
        "sample_time_ps",
        "sample_phase",
        "edge_time_ps",
        "edge_phase",
        "expected",
        "actual",
    ],
)
def test_monitor_context_cannot_be_omitted(field: str) -> None:
    payload = data()
    del payload["check"][field]
    with pytest.raises(ValidationError):
        MonitorFailureEvidence.model_validate(payload)
