"""Typed monitor binding and transport; no monitor resolution claim."""

from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from src.contracts import (
    AnchorSource,
    LogicValue,
    MonitorEqualitySample,
    MonitorFailureEvidence,
    RawFailureEvent,
    SamplingPhase,
)
from src.hooks.cocotb_plugin import capture, lifecycle


def evidence():
    check = MonitorEqualitySample(
        check_id="store[1].data",
        expectation_origin="external oracle",
        signal_hint="tb.data",
        clock_hint="tb.clk",
        sample_time_ps=12,
        sample_phase=SamplingPhase.SETTLED,
        edge_time_ps=15,
        edge_phase=SamplingPhase.BEFORE,
        expected=LogicValue(width=2, bits="01"),
        actual=LogicValue(width=2, bits="xz"),
    )
    failure = RawFailureEvent(
        source=AnchorSource.COCOTB_HOOK,
        test_name="tb.fails",
        simulator="fake",
        waveform_path="",
        sim_time_ps=20,
        raw_message="failed",
    )
    return MonitorFailureEvidence(
        evidence_kind="monitor_equality", failure=failure, check=check
    )


def test_binds_only_the_exact_exception(tmp_path, monkeypatch):
    item = evidence()
    monkeypatch.setenv("WAVEROOT_ANCHOR_DIR", str(tmp_path))
    monkeypatch.setattr(capture, "make_event", lambda error, name: item.failure)
    error = capture.MonitorEqualityFailure(item.check)
    path = capture.capture_failure(error, "tb.fails")
    assert capture.read_evidence(path) == item
    unrelated = AssertionError("unrelated")
    unrelated.__cause__ = error
    path = capture.capture_failure(unrelated, "tb.fails")
    assert capture.read_evidence(path) == item.failure


def test_refuses_unknown_envelope_version(tmp_path):
    path = capture.write_event(evidence(), tmp_path)
    path.write_text(
        path.read_text().replace('"evidence_version": 1', '"evidence_version": 2')
    )
    with pytest.raises(ValidationError):
        capture.read_evidence(path)


def test_snapshot_junit_and_dispatch_preserve_envelope(tmp_path, monkeypatch):
    item = evidence()
    monkeypatch.setattr(lifecycle, "in_simulator", lambda: False)
    runs = []

    class Runner:
        build_dir = tmp_path
        test_dir = tmp_path

        def test(self, *, test_module, extra_env=None):
            (tmp_path / "dump.vcd").write_text("closed waveform")
            capture.write_event(item, Path(extra_env["WAVEROOT_ANCHOR_DIR"]))
            (tmp_path / "results.xml").write_text(
                '<testsuite><testcase classname="tb" name="fails"><failure message="failed"/></testcase></testsuite>'
            )

    wrapped = lifecycle.watch_runner(
        Runner().test, root=tmp_path / "capture", runs=runs
    )
    wrapped(test_module="tb")
    run = runs[0]
    assert run.completed and run.ready
    paths = list(run.anchors.glob("*.json"))
    assert len(paths) == 1
    saved = capture.read_evidence(paths[0])
    assert isinstance(saved, MonitorFailureEvidence)
    assert saved.check == item.check
    assert saved.failure.sim_time_ps == 20
    wave = Path(saved.failure.waveform_path)
    assert wave.is_relative_to(run.anchors.parent / "waveforms")
    (tmp_path / "dump.vcd").write_text("next run")
    assert wave.read_text() == "closed waveform"
    invoked = Mock(return_value=Mock(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(lifecycle.subprocess, "run", invoked)
    lifecycle.dispatch(run)
    lifecycle.dispatch(run)
    invoked.assert_called_once()
    assert invoked.call_args.args[0] == [
        "waveroot",
        "explain",
        "--anchor",
        str(paths[0]),
    ]
    assert isinstance(capture.read_evidence(paths[0]), MonitorFailureEvidence)
