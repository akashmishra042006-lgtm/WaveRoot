"""Monitor equality resolution and context transport (spec §17.5).

Synthetic VCD traces only. Real Icarus capture-to-causal coverage is
test_real_capture_to_anchor_to_causal in tests/test_cocotb_resolver.py.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.contracts import (
    AnchorResolver,
    ContractError,
    DataUnavailableError,
    FailureKind,
    LogicValue,
    MonitorEqualitySample,
    MonitorFailureEvidence,
    RawFailureEvent,
    SamplingPhase,
)
from src.hooks import monitor_resolver
from src.hooks.cocotb_plugin import capture, lifecycle
from src.hooks.equality_transport import context_path, load_equality_context
from src.hooks.monitor_resolver import (
    MonitorAnchorResolver,
    MonitorContext,
    MonitorRefusal,
    MonitorResolutionError,
)
from src.hooks.monitor_transport import load_monitor_context, write_monitor_context
from src.waveform import TimelineError, VcdWaveformProvider
from tests.test_waveform import clocked, crq

# clocked(): clk rises at 5, 15, 25, ... ns and falls at 10, 20, ...; rst_n
# (active low) is released at 10 ns, so 15 ns is cycle 0 and 25 ns cycle 1.
BASE = {20: "b0010 q", 25: "b0011 q"}


def context(**changes: object) -> MonitorContext:
    data: dict[str, object] = {
        "test_name": "tb.monitor",
        "signal_hint": "dut.q",
        "signal_path": "top.q",
        "clock_hint": "dut.clk",
        "clock_path": "top.clk",
        "reset_path": "top.rst_n",
        "reset_active": "0",
        "sample_phase": "settled",
        "edge_phase": "before",
    }
    data.update(changes)
    return MonitorContext.model_validate(data)


def evidence(
    check: dict[str, object] | None = None, **failure: object
) -> MonitorFailureEvidence:
    checked: dict[str, object] = {
        "check_id": "store[1].data",
        "expectation_origin": "reference model store 1",
        "signal_hint": "dut.q",
        "clock_hint": "dut.clk",
        "sample_time_ps": "20000",
        "sample_phase": "settled",
        "edge_time_ps": "25000",
        "edge_phase": "before",
        "expected": {"width": 4, "bits": "0001"},
        "actual": {"width": 4, "bits": "0010"},
    }
    checked.update(check or {})
    failed: dict[str, object] = {
        "source": "cocotb_hook",
        "test_name": "tb.monitor",
        "simulator": "synthetic",
        "waveform_path": "synthetic.vcd",
        "sim_time_ps": "27000",
        "dut_signal_hints": ["dut", "dut.clk"],
        "raw_message": "store[1].data: expected 0001, got 0010",
    }
    failed.update(failure)
    return MonitorFailureEvidence(
        evidence_kind="monitor_equality",
        failure=RawFailureEvent.model_validate(failed),
        check=MonitorEqualitySample.model_validate(checked),
    )


def resolve(
    wave: VcdWaveformProvider,
    item: MonitorFailureEvidence | None = None,
    configured: MonitorContext | None = None,
):
    item = item or evidence()
    return MonitorAnchorResolver(configured or context(), item).resolve(
        item.failure, wave
    )


def test_resolves_historical_sample_at_the_next_edge() -> None:
    item = evidence()
    resolver = MonitorAnchorResolver(context(), item)
    assert isinstance(resolver, AnchorResolver)
    anchor = resolver.resolve(item.failure, crq(clocked(BASE)))
    assert anchor.kind is FailureKind.VALUE_MISMATCH
    assert anchor.signal_path == "top.q" and anchor.clock_path == "top.clk"
    observation = anchor.observation
    assert (observation.time_ps, observation.phase) == (25000, SamplingPhase.BEFORE)
    assert (observation.epoch, observation.cycle) == (0, 1)
    assert anchor.expected == LogicValue(width=4, bits="0001")
    assert anchor.actual == LogicValue(width=4, bits="0010")
    for text in ("store[1].data", "reference model store 1", "20000", "25000", "27000"):
        assert text in anchor.detail
    assert "unauthenticated" in anchor.detail


def test_same_time_settled_sample() -> None:
    item = evidence(
        {"sample_time_ps": "15000", "edge_time_ps": "15000", "edge_phase": "settled"}
    )
    anchor = resolve(crq(clocked({15: "b0010 q"})), item, context(edge_phase="settled"))
    assert (anchor.observation.time_ps, anchor.observation.cycle) == (15000, 0)


def test_same_time_before_sample() -> None:
    item = evidence(
        {"sample_time_ps": "25000", "sample_phase": "before", "edge_time_ps": "25000"}
    )
    anchor = resolve(crq(clocked(BASE)), item, context(sample_phase="before"))
    assert anchor.observation.time_ps == 25000


def test_settled_sample_on_a_rising_edge_targets_the_next_edge() -> None:
    item = evidence({"sample_time_ps": "15000"})
    anchor = resolve(crq(clocked({15: "b0010 q", 25: "b0011 q"})), item)
    assert anchor.observation.time_ps == 25000


def test_unknown_actual_is_an_unknown_value_anchor() -> None:
    item = evidence({"actual": {"width": 4, "bits": "xx10"}})
    anchor = resolve(crq(clocked({20: "bxx10 q", 25: "b0011 q"})), item)
    assert anchor.kind is FailureKind.UNKNOWN_VALUE


Refusal = tuple[Callable[[], object], MonitorRefusal]


def _with(
    item: MonitorFailureEvidence,
    configured: MonitorContext,
    events: dict[int, str] = BASE,
):
    return lambda: resolve(crq(clocked(events)), item, configured)


REFUSALS: dict[str, Refusal] = {
    "test name": (
        _with(evidence(), context(test_name="tb.other")),
        MonitorRefusal.TEST_MISMATCH,
    ),
    "signal hint": (
        _with(evidence(), context(signal_hint="dut")),
        MonitorRefusal.HINT_MISMATCH,
    ),
    "clock hint": (
        _with(evidence(), context(clock_hint="clk")),
        MonitorRefusal.HINT_MISMATCH,
    ),
    "sample phase": (
        _with(evidence(), context(sample_phase="before")),
        MonitorRefusal.PHASE_POLICY_MISMATCH,
    ),
    "edge phase": (
        _with(evidence(), context(edge_phase="settled")),
        MonitorRefusal.PHASE_POLICY_MISMATCH,
    ),
    "parsed expected": (
        _with(evidence(expected_val="1"), context()),
        MonitorRefusal.COMPETING_PREDICATE,
    ),
    "parsed actual": (
        _with(evidence(actual_val="0010"), context()),
        MonitorRefusal.COMPETING_PREDICATE,
    ),
    "no waveform": (
        _with(evidence(waveform_path=""), context()),
        MonitorRefusal.NO_WAVEFORM,
    ),
    "width": (
        _with(
            evidence(
                {
                    "expected": {"width": 3, "bits": "001"},
                    "actual": {"width": 3, "bits": "010"},
                }
            ),
            context(),
        ),
        MonitorRefusal.WIDTH_MISMATCH,
    ),
    "past coverage": (
        _with(evidence({"edge_time_ps": "95000"}, sim_time_ps="99000"), context()),
        MonitorRefusal.OUTSIDE_COVERAGE,
    ),
    "sample value": (
        _with(evidence({"actual": {"width": 4, "bits": "0100"}}), context()),
        MonitorRefusal.SAMPLE_NOT_REPRODUCED,
    ),
    "edge not recorded": (
        _with(evidence({"edge_time_ps": "24000"}), context()),
        MonitorRefusal.EDGE_NOT_RECORDED,
    ),
    "intermediate edge": (
        _with(
            evidence({"edge_time_ps": "35000"}, sim_time_ps="36000"),
            context(),
            {20: "b0010 q", 40: "b0011 q"},
        ),
        MonitorRefusal.EDGE_NOT_FIRST,
    ),
    "toggle away and back": (
        _with(evidence(), context(), {**BASE, 22: "b0110 q", 23: "b0010 q"}),
        MonitorRefusal.SIGNAL_CHANGED,
    ),
    "clock unknown": (
        _with(evidence(), context(), {**BASE, 21: "xc", 22: "0c"}),
        MonitorRefusal.CLOCK_UNKNOWN,
    ),
    "reset pulse, value unchanged": (
        _with(evidence(), context(), {**BASE, 21: "0r", 22: "1r"}),
        MonitorRefusal.RESET_BETWEEN,
    ),
    "inside reset": (
        _with(
            evidence(
                {"sample_time_ps": "1000", "edge_time_ps": "5000"}, sim_time_ps="6000"
            ),
            context(),
            {1: "b0010 q"},
        ),
        MonitorRefusal.RESET_BETWEEN,
    ),
}


@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_refusals(case: str) -> None:
    attempt, code = REFUSALS[case]
    with pytest.raises(MonitorResolutionError) as raised:
        attempt()
    assert raised.value.code is code
    assert isinstance(raised.value, ContractError)


def test_refuses_any_event_but_the_envelopes_own_failure() -> None:
    item = evidence()
    resolver = MonitorAnchorResolver(context(), item)
    stripped = item.failure.model_copy(update={"waveform_path": "other.vcd"})
    with pytest.raises(MonitorResolutionError) as raised:
        resolver.resolve(stripped, crq(clocked(BASE)))
    assert raised.value.code is MonitorRefusal.EVENT_MISMATCH


def test_requires_an_envelope_at_construction() -> None:
    with pytest.raises(MonitorResolutionError) as raised:
        MonitorAnchorResolver(context(), evidence().failure)  # type: ignore[arg-type]
    assert raised.value.code is MonitorRefusal.INVALID_EVIDENCE


def test_refuses_inside_the_simulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(monitor_resolver, "in_simulator", lambda: True)
    with pytest.raises(MonitorResolutionError) as raised:
        resolve(crq(clocked(BASE)))
    assert raised.value.code is MonitorRefusal.IN_SIMULATOR


def test_reset_change_at_the_edge_propagates_track_a_refusal() -> None:
    with pytest.raises(TimelineError):
        resolve(crq(clocked({**BASE, 25: "b0011 q 0r"})))


def test_dump_gap_between_sample_and_edge_refuses() -> None:
    events = clocked(BASE)
    events[21] = "$dumpoff bxxxx q xc xr $end"
    events[23] = "$dumpon b0010 q 0c 1r $end"
    # Track A refuses edge queries across a gap before the window check runs.
    with pytest.raises(DataUnavailableError, match="dump gap"):
        resolve(crq(events))


@pytest.mark.parametrize(
    "changes",
    [
        {"signal_path": "top.clk"},
        {"signal_path": "top.rst_n"},
        {"reset_path": "top.clk"},
    ],
)
def test_context_rejects_overlapping_paths(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        context(**changes)


# -- transport ----------------------------------------------------------------


def saved(tmp_path: Path, item: MonitorFailureEvidence | None = None) -> Path:
    return capture.write_event(item or evidence(), tmp_path)


def test_context_sidecar_roundtrips_and_replays_outside_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = saved(tmp_path / "anchors")
    write_monitor_context(path, context())
    monkeypatch.chdir(tmp_path)  # replay must not consult the working directory
    loaded, item = load_monitor_context(path)
    assert loaded == context() and item == evidence()
    anchor = MonitorAnchorResolver(loaded, item).resolve(
        item.failure, crq(clocked(BASE))
    )
    assert anchor.observation.time_ps == 25000


def test_rewritten_envelope_invalidates_its_sidecar(tmp_path: Path) -> None:
    path = saved(tmp_path)
    write_monitor_context(path, context())
    capture.write_event(capture.with_waveform(evidence(), "moved.vcd"), tmp_path)
    with pytest.raises(ContractError, match="different evidence bytes"):
        load_monitor_context(path)


def test_missing_or_unknown_sidecar_refuses(tmp_path: Path) -> None:
    path = saved(tmp_path)
    with pytest.raises(ContractError, match="no context sidecar"):
        load_monitor_context(path)
    write_monitor_context(path, context())
    sidecar = context_path(path)
    sidecar.write_text(sidecar.read_text().replace('"version": 1', '"version": 2'))
    with pytest.raises(ContractError, match="invalid monitor context"):
        load_monitor_context(path)


def test_context_must_name_the_evidence_test(tmp_path: Path) -> None:
    with pytest.raises(ContractError, match="test name"):
        write_monitor_context(saved(tmp_path), context(test_name="tb.other"))


def test_raw_events_and_envelopes_use_only_their_own_transport(tmp_path: Path) -> None:
    raw = capture.write_event(
        evidence().failure.model_copy(update={"test_name": "tb.raw"}), tmp_path
    )
    with pytest.raises(ContractError, match="not a monitor evidence envelope"):
        write_monitor_context(raw, context(test_name="tb.raw"))
    envelope = saved(tmp_path)
    write_monitor_context(envelope, context())
    with pytest.raises((ContractError, ValidationError)):
        load_equality_context(envelope)


# -- lifecycle ----------------------------------------------------------------


def test_runner_writes_monitor_context_after_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lifecycle, "in_simulator", lambda: False)
    item = evidence(waveform_path="")
    runs: list[lifecycle.Run] = []

    class Runner:
        build_dir = tmp_path
        test_dir = tmp_path

        def test(
            self, *, test_module: str, extra_env: dict[str, str] | None = None
        ) -> None:
            assert extra_env is not None
            (tmp_path / "dump.vcd").write_text("closed waveform")
            capture.write_event(item, Path(extra_env["WAVEROOT_ANCHOR_DIR"]))

    wrapped = lifecycle.watch_runner(
        Runner().test,
        root=tmp_path / "capture",
        runs=runs,
        monitor_contexts=(context(),),
    )
    wrapped(test_module="tb")
    (path,) = runs[0].anchors.glob("*.json")
    loaded, saved_item = load_monitor_context(path)
    assert loaded == context()
    assert saved_item.check == item.check
    assert Path(saved_item.failure.waveform_path).is_relative_to(runs[0].anchors.parent)


def test_runner_rejects_duplicate_monitor_contexts(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="duplicate monitor"):
        lifecycle.watch_runner(
            lambda: None,
            root=tmp_path,
            runs=[],
            monitor_contexts=(context(), context()),
        )


def test_context_unnamed_root_must_qualify_every_declared_path() -> None:
    assert context().unnamed_root is None  # never applied implicitly
    mapped = context(signal_path="TOP.top.q", clock_path="TOP.top.clk", reset_path="TOP.top.rst_n",
                     unnamed_root="TOP")
    assert mapped.unnamed_root == "TOP"
    with pytest.raises(ValidationError, match="must start with 'TOP.'"):
        context(unnamed_root="TOP")
