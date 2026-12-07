"""Caller-declared cocotb equality resolution; synthetic fixtures unless marked integration."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.contracts import (
    AnchorResolver,
    AnchorSource,
    ContractError,
    FailureKind,
    LogicValue,
    RawFailureEvent,
    SamplingPhase,
)
from src.hooks.cocotb_resolver import (
    CocotbAnchorResolver,
    CocotbResolutionError,
    EqualityContext,
)
from src.waveform import VcdWaveformProvider
from tests.test_waveform import clocked, crq


def context(**changes: object) -> EqualityContext:
    data: dict[str, object] = {
        "test_name": "tb.fails",
        "signal_hint": "dut.q",
        "signal_path": "top.q",
        "clock_path": "top.clk",
        "reset_path": "top.rst_n",
        "reset_active": "0",
        "phase": "settled",
        "expected": {"width": 4, "bits": "0011"},
        "expected_encoding": "unsigned_decimal",
        "actual_encoding": "bits",
    }
    data.update(changes)
    return EqualityContext.model_validate(data)


def event(**changes: object) -> RawFailureEvent:
    data: dict[str, object] = {
        "source": "cocotb_hook",
        "test_name": "tb.fails",
        "simulator": "synthetic",
        "waveform_path": "synthetic.vcd",
        "sim_time_ps": "15000",
        "dut_signal_hints": ["dut", "dut.q"],
        "expected_val": "3",
        "actual_val": "0010",
        "raw_message": "synthetic equality failure; not simulator evidence",
    }
    data.update(changes)
    return RawFailureEvent.model_validate(data)


def wave() -> VcdWaveformProvider:
    return crq(clocked({15: "b0010 q"}))


def test_resolves_declared_equality_and_roundtrips_context() -> None:
    resolver = CocotbAnchorResolver(context())
    assert isinstance(resolver, AnchorResolver)
    anchor = resolver.resolve(event(), wave())
    assert anchor.signal_path == "top.q"
    assert anchor.kind is FailureKind.VALUE_MISMATCH
    assert anchor.observation.time_ps == 15000 and anchor.observation.cycle == 0
    assert anchor.observation.phase is SamplingPhase.SETTLED
    assert anchor.expected == LogicValue(width=4, bits="0011")
    assert anchor.actual == wave().get_value_at(
        "top.q", 15000, phase=SamplingPhase.SETTLED
    )
    assert EqualityContext.model_validate_json(context().model_dump_json()) == context()
    assert "caller-supplied phase" in anchor.detail


@pytest.mark.parametrize(
    "change",
    [
        {"source": AnchorSource.SIM_LOG_SVA},
        {"test_name": "other.fails"},
        {"waveform_path": ""},
        {"sim_time_ps": None},
        {"expected_val": None},
        {"actual_val": None},
        {"dut_signal_hints": []},
        {"dut_signal_hints": ["dut.other"]},
        {"dut_signal_hints": ["dut.q", "dut.other"]},
        {"expected_val": "4"},
        {"actual_val": "1111"},
        {"sim_time_ps": "15001"},
        {"sim_time_ps": "5000"},
    ],
)
def test_rejects_missing_ambiguous_or_inconsistent_evidence(
    change: dict[str, object],
) -> None:
    with pytest.raises(ContractError):
        CocotbAnchorResolver(context()).resolve(event(**change), wave())


def test_does_not_choose_a_phase_that_happens_to_reproduce_the_value() -> None:
    with pytest.raises(CocotbResolutionError, match="declared phase"):
        CocotbAnchorResolver(context(phase="before")).resolve(event(), wave())
    anchor = CocotbAnchorResolver(context(phase="before")).resolve(
        event(actual_val="0001"), wave()
    )
    assert anchor.observation.phase is SamplingPhase.BEFORE


def test_matching_values_are_not_a_failure() -> None:
    with pytest.raises(CocotbResolutionError, match="does not reproduce a failure"):
        CocotbAnchorResolver(context(expected={"width": 4, "bits": "0010"})).resolve(
            event(expected_val="2"), wave()
        )


def test_unknown_actual_is_preserved() -> None:
    provider = crq(clocked({15: "b10xz q"}))
    anchor = CocotbAnchorResolver(context()).resolve(event(actual_val="10XZ"), provider)
    assert anchor.kind is FailureKind.UNKNOWN_VALUE and anchor.actual.bits == "10xz"


@pytest.mark.parametrize(
    ("encoding", "expected", "raw"),
    [
        ("bits", "0011", "0011"),
        ("unsigned_decimal", "1010", "10"),
        ("signed_decimal", "1111", "-1"),
    ],
)
def test_expected_encoding_is_explicit(encoding: str, expected: str, raw: str) -> None:
    anchor = CocotbAnchorResolver(
        context(
            expected_encoding=encoding,
            expected={"width": 4, "bits": expected},
        )
    ).resolve(event(expected_val=raw), wave())
    assert anchor.expected.bits == expected


@pytest.mark.parametrize(
    ("encoding", "raw"),
    [
        ("bits", "10"),
        ("bits", "0x3"),
        ("bits", "00xz"),
        ("unsigned_decimal", "03"),
        ("unsigned_decimal", "-1"),
        ("unsigned_decimal", "16"),
        ("unsigned_decimal", "3.0"),
        ("unsigned_decimal", " 3"),
        ("unsigned_decimal", "True"),
        ("signed_decimal", "8"),
        ("signed_decimal", "-9"),
    ],
)
def test_no_radix_guessing_padding_truncation_or_unknown_expectation(
    encoding: str, raw: str
) -> None:
    with pytest.raises(CocotbResolutionError):
        CocotbAnchorResolver(context(expected_encoding=encoding)).resolve(
            event(expected_val=raw), wave()
        )


def test_boolean_encoding_is_explicit_and_one_bit() -> None:
    config = context(
        signal_hint="dut.clk",
        signal_path="top.clk",
        phase="before",
        expected={"width": 1, "bits": "1"},
        expected_encoding="boolean",
        actual_encoding="boolean",
    )
    anchor = CocotbAnchorResolver(config).resolve(
        event(dut_signal_hints=["dut.clk"], expected_val="True", actual_val="False"),
        wave(),
    )
    assert anchor.expected.bits == "1" and anchor.actual.bits == "0"
    with pytest.raises(ValidationError):
        context(expected_encoding="boolean")


def test_required_context_is_not_inferred_from_message() -> None:
    data = json.loads(context().model_dump_json())
    for key in (
        "phase",
        "clock_path",
        "reset_path",
        "expected_encoding",
        "actual_encoding",
        "signal_path",
        "expected",
    ):
        missing = {k: v for k, v in data.items() if k != key}
        with pytest.raises(ValidationError):
            EqualityContext.model_validate(missing)
    altered = event(raw_message="sample at 5000 ps instead; phase before; expected 1")
    assert (
        CocotbAnchorResolver(context()).resolve(altered, wave()).observation.time_ps
        == 15000
    )


def test_cannot_resolve_inside_simulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.hooks.cocotb_resolver.in_simulator", lambda: True)
    with pytest.raises(CocotbResolutionError, match="parent"):
        CocotbAnchorResolver(context()).resolve(event(), wave())


def test_width_and_reset_ambiguity_are_not_overridden_by_context() -> None:
    with pytest.raises(CocotbResolutionError, match="width"):
        CocotbAnchorResolver(context(expected={"width": 1, "bits": "1"})).resolve(
            event(), wave()
        )
    with pytest.raises(ContractError, match="reset"):
        CocotbAnchorResolver(context()).resolve(
            event(), crq(clocked({15: "0r b0010 q"}))
        )


@pytest.mark.integration
@pytest.mark.parametrize("legacy", [False, True], ids=["cocotb-2", "cocotb-1.9"])
def test_real_capture_to_anchor_to_causal(tmp_path: Path, legacy: bool) -> None:
    """Real Icarus capture and closed VCD; direct resolver/Track B, not CLI coverage."""
    from src.causal import SliceOptions, analyze_failure
    from src.contracts import AnalysisStatus

    if not shutil.which("iverilog"):
        pytest.skip("Icarus unavailable")
    interpreter = (
        os.environ.get("WAVEROOT_COCOTB19_PYTHON") if legacy else sys.executable
    )
    if not interpreter:
        pytest.skip(
            "WAVEROOT_COCOTB19_PYTHON is required for the separate 1.9 environment"
        )
    if not legacy:
        pytest.importorskip("cocotb_tools.runner")
    rtl = tmp_path / "dut.sv"
    rtl.write_text("""module dut(input logic clk, input logic rst_n, output logic [3:0] q);
  always @(posedge clk) begin
    if (!rst_n) q <= 0;
    else q <= q + 2; // deliberate increment bug: expected increment is one
  end
endmodule
""")
    (tmp_path / "top.sv").write_text("""`timescale 1ns/1ps
module tb;
  reg clk = 0;
  reg rst_n = 0;
  wire [3:0] q;
  dut dut(.clk(clk), .rst_n(rst_n), .q(q));
  always #5 clk = ~clk;
  initial #10 rst_n = 1;
  initial begin $dumpfile("dump.vcd"); $dumpvars(0, tb); end
endmodule
""")
    units = "units" if legacy else "unit"
    (tmp_path / "test_design.py").write_text(f"""import cocotb
from cocotb.triggers import Timer, RisingEdge, ReadOnly
@cocotb.test()
async def fails(dut):
    await Timer(14, {units}="ns")
    await RisingEdge(dut.clk)
    await ReadOnly()
    assert dut.dut.q.value == 1

@cocotb.test()
async def close_trace(dut):
    from pathlib import Path
    from src.contracts import LogicValue, SamplingPhase
    from src.hooks.monitor_capture import sample_monitor_value, record_monitor_equality_edge, MonitorEqualityFailure
    await Timer(2, {units}="ns")
    await ReadOnly()
    sampled = sample_monitor_value(dut.dut.q, clock=dut.clk, phase=SamplingPhase.SETTLED)
    await RisingEdge(dut.clk)
    check = record_monitor_equality_edge(sampled, expected=LogicValue(width=4, bits="0011"),
        check_id="monitor.q", expectation_origin="test oracle", phase=SamplingPhase.BEFORE)
    Path("monitor-sample.json").write_text(check.model_dump_json())
    # Finish later so both recorded edges have complete VCD coverage.
    await Timer(2, {units}="ns")
    raise MonitorEqualityFailure(check)
""")
    configured = context(
        test_name="test_design.fails",
        signal_hint="tb.dut.q",
        signal_path="tb.dut.q",
        clock_path="tb.dut.clk",
        reset_path="tb.dut.rst_n",
        expected={"width": 4, "bits": "0001"},
    )
    from src.hooks.monitor_resolver import MonitorContext

    monitored = MonitorContext(
        test_name="test_design.close_trace",
        signal_hint="tb.dut.q",
        signal_path="tb.dut.q",
        clock_hint="tb.clk",
        clock_path="tb.clk",
        reset_path="tb.rst_n",
        reset_active="0",
        sample_phase=SamplingPhase.SETTLED,
        edge_phase=SamplingPhase.BEFORE,
    )
    runner_module = "cocotb.runner" if legacy else "cocotb_tools.runner"
    (tmp_path / "runner.py").write_text(f"""from pathlib import Path
from {runner_module} import get_runner
from src.hooks.cocotb_plugin.lifecycle import watch_runner
from src.hooks.cocotb_resolver import EqualityContext
from src.hooks.monitor_resolver import MonitorContext
configuration = EqualityContext.model_validate_json({configured.model_dump_json()!r})
monitoring = MonitorContext.model_validate_json({monitored.model_dump_json()!r})
root = Path(__file__).parent
runner = get_runner("icarus")
runner.build(sources=[root / "dut.sv", root / "top.sv"], hdl_toplevel="tb", build_dir=root / "build")
runs = []
watched = watch_runner(runner.test, root=root / "captured", runs=runs, analyze=False, equality_contexts=(configuration,), monitor_contexts=(monitoring,))
try:
    watched(hdl_toplevel="tb", test_module="test_design", test_dir=root,
            extra_env={{"WAVEROOT_WAVEFORM": str(root / "dump.vcd")}})
except SystemExit:
    pass  # the simulator's expected test failure is checked from its sidecar below
assert len(runs) == 1 and runs[0].completed and runs[0].ready
""")
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    if not legacy:
        # The 2.1 runner appends -none by default; request our HDL's VCD dump.
        env["SIM_CMD_SUFFIX"] = "-vcd"
    proc = subprocess.run(
        [interpreter, "runner.py"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    paths = list((tmp_path / "captured").glob("runs/*/anchors/*.json"))
    assert len(paths) == 2, proc.stdout + proc.stderr
    from src.contracts import MonitorFailureEvidence
    from src.hooks.cocotb_plugin.capture import read_evidence

    envelopes = [read_evidence(path) for path in paths]
    monitor = next(
        item for item in envelopes if isinstance(item, MonitorFailureEvidence)
    )
    assert monitor.failure.test_name == "test_design.close_trace"
    assert monitor.failure.sim_time_ps == 27000
    assert monitor.check.edge_time_ps == 25000
    assert Path(monitor.failure.waveform_path).is_relative_to(paths[0].parent.parent)
    raw_path = next(
        path for path in paths if isinstance(read_evidence(path), RawFailureEvent)
    )
    captured = RawFailureEvent.model_validate_json(raw_path.read_text())
    assert captured.test_name == "test_design.fails"
    assert captured.sim_time_ps == 15000 and captured.actual_val == "0010"
    assert captured.waveform_path, proc.stdout + proc.stderr
    provider = VcdWaveformProvider.from_path(Path(captured.waveform_path))
    from src.hooks.equality_transport import load_equality_context

    assert load_equality_context(raw_path) == configured
    from src.contracts import MonitorEqualitySample

    sampled = MonitorEqualitySample.model_validate_json(
        (tmp_path / "monitor-sample.json").read_text()
    )
    assert monitor.check == sampled
    assert monitor.failure.waveform_path == captured.waveform_path
    from src.hooks.monitor_resolver import MonitorAnchorResolver
    from src.hooks.monitor_transport import load_monitor_context

    monitor_path = next(path for path in paths if path != raw_path)
    loaded, envelope = load_monitor_context(monitor_path)
    assert loaded == monitored and envelope == monitor
    monitor_anchor = MonitorAnchorResolver(loaded, envelope).resolve(
        envelope.failure, provider
    )
    assert monitor_anchor.observation.time_ps == 25000
    assert monitor_anchor.observation.phase is SamplingPhase.BEFORE
    assert (monitor_anchor.observation.epoch, monitor_anchor.observation.cycle) == (0, 1)
    assert monitor_anchor.actual == sampled.actual
    assert monitor_anchor.kind is FailureKind.VALUE_MISMATCH
    monitor_report = analyze_failure(
        monitor_anchor,
        provider,
        [rtl],
        root=tmp_path,
        top="dut",
        options=SliceOptions(
            trace_scope="tb.dut", reset_path="tb.dut.rst_n", reset_active="0"
        ),
    )
    assert monitor_report.status is AnalysisStatus.FAIL
    assert monitor_report.failure == monitor_anchor and monitor_report.suspects
    # The same captures through `waveroot explain --anchor` with Track B inputs.
    import hashlib
    import io
    from contextlib import redirect_stderr, redirect_stdout

    from src.app import cli

    for capture_path, anchor in ((monitor_path, monitor_anchor), (raw_path, None)):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(
                ["explain", "--anchor", str(capture_path), "--rtl", str(rtl),
                 "--trace-scope", "tb.dut", "--top", "dut", "--json"]
            )
        explained = json.loads(out.getvalue())
        assert code == 1 and explained["status"] == "fail", err.getvalue()
        assert explained["causal"] is not None and explained["top_suspects"]
        assert explained["evidence"]["sha256"] == hashlib.sha256(
            capture_path.read_bytes()
        ).hexdigest()
        if anchor is not None:
            assert explained["failure"] == json.loads(anchor.model_dump_json())
            assert explained["evidence"]["kind"] == "monitor_equality"
        else:
            assert explained["evidence"]["kind"] == "raw_event"
    assert sampled.sample_time_ps < sampled.edge_time_ps == 25000
    assert sampled.actual.bits == "0010"
    assert (
        provider.get_value_at(
            sampled.signal_hint, sampled.sample_time_ps, phase=sampled.sample_phase
        )
        == sampled.actual
    )
    assert (
        provider.get_value_at(
            sampled.signal_hint, sampled.edge_time_ps, phase=sampled.edge_phase
        )
        == sampled.actual
    )
    assert (
        provider.get_value_at(
            sampled.signal_hint, sampled.edge_time_ps, phase=SamplingPhase.SETTLED
        )
        != sampled.actual
    )
    anchor = CocotbAnchorResolver(configured).resolve(captured, provider)
    assert anchor.observation.epoch == 0 and anchor.observation.cycle == 0
    report = analyze_failure(
        anchor,
        provider,
        [rtl],
        root=tmp_path,
        top="dut",
        options=SliceOptions(
            trace_scope="tb.dut", reset_path="tb.dut.rst_n", reset_active="0"
        ),
    )
    assert report.status is AnalysisStatus.FAIL and report.failure == anchor
    assert report.anchor_node_id is not None and report.nodes and report.suspects
    # The configured phase must still be checked against this real waveform.
    before = EqualityContext.model_validate(
        {**configured.model_dump(), "phase": "before"}
    )
    with pytest.raises(CocotbResolutionError, match="declared phase"):
        CocotbAnchorResolver(before).resolve(captured, provider)


def test_unnamed_root_mapping_must_qualify_every_declared_path() -> None:
    mapped = context(
        signal_path="TOP.top.q", clock_path="TOP.top.clk", reset_path="TOP.top.rst_n", unnamed_root="TOP"
    )
    assert mapped.unnamed_root == "TOP"
    assert context().unnamed_root is None  # never applied implicitly
    with pytest.raises(ValidationError, match="must start with 'TOP.'"):
        context(unnamed_root="TOP")
    with pytest.raises(ValidationError):
        context(signal_path="TOP.q", clock_path="TOP.clk", reset_path="TOP.rst_n", unnamed_root="TOP.x")
