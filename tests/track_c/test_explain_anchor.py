"""``waveroot explain --anchor``: status mapping and evidence linkage.

Synthetic captures and VCD files only. Causal analysis through the CLI on a
real Icarus capture is covered by test_real_capture_to_anchor_to_causal in
tests/test_cocotb_resolver.py.
"""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.app import cli
from src.app.anchor import AnchorInputError, rtl_sources
from src.hooks.cocotb_plugin import capture, lifecycle
from src.hooks.equality_transport import write_equality_context
from src.hooks.monitor_transport import write_monitor_context
from tests.test_cocotb_resolver import context as equality_context
from tests.test_cocotb_resolver import event as raw_event
from tests.test_monitor_resolver import BASE, context, evidence
from tests.test_waveform import CRQ_HEADER, clocked


def vcd(path: Path, extra: dict[int, str]) -> Path:
    events = clocked(extra)
    lines = [CRQ_HEADER.rstrip("\n")]
    for time_ns in sorted(events):
        lines.append(f"#{time_ns}")
        lines += events[time_ns].split()
    path.write_text("\n".join(lines) + "\n")
    return path


def monitor_capture(tmp_path: Path, trace: dict[int, str] = BASE) -> Path:
    wave = vcd(tmp_path / "dump.vcd", trace)
    path = capture.write_event(evidence(waveform_path=str(wave)), tmp_path / "anchors")
    write_monitor_context(path, context())
    return path


def explain(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cli.sys, "stdout", out)
        patch.setattr(cli.sys, "stderr", err)
        code = cli.main(["explain", *argv])
    return code, out.getvalue(), err.getvalue()


def test_resolves_monitor_capture_and_links_its_evidence(tmp_path: Path) -> None:
    path = monitor_capture(tmp_path)
    code, out, _ = explain("--anchor", str(path), "--json")
    data = json.loads(out)
    assert code == 1 and data["status"] == "fail"
    assert data["failure"]["signal_path"] == "top.q"
    assert data["failure"]["observation"]["time_ps"] == "25000"
    proof = data["evidence"]
    assert proof["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert proof["kind"] == "monitor_equality" and proof["check_id"] == "store[1].data"
    assert proof["context_path"] and proof["failure_time_ps"] == "27000"
    assert any("Causal analysis not run" in note for note in data["notes"])
    assert data["causal"] is None


def test_text_output_shows_the_evidence(tmp_path: Path) -> None:
    path = monitor_capture(tmp_path)
    code, out, _ = explain("--anchor", str(path), "--color", "never")
    assert code == 1
    assert "Evidence" in out and hashlib.sha256(path.read_bytes()).hexdigest() in out
    assert "store[1].data (monitor-declared, unauthenticated)" in out


def test_equality_capture_resolves_with_its_sidecar(tmp_path: Path) -> None:
    wave = vcd(tmp_path / "dump.vcd", {15: "b0010 q"})
    path = capture.write_event(raw_event(waveform_path=str(wave)), tmp_path / "anchors")
    write_equality_context(path, equality_context())
    code, out, _ = explain("--anchor", str(path), "--json")
    data = json.loads(out)
    assert code == 1 and data["evidence"]["kind"] == "raw_event"
    assert data["evidence"]["resolver"] == "cocotb_equality"


def test_monitor_refusal_is_inconclusive_with_its_code(tmp_path: Path) -> None:
    path = monitor_capture(tmp_path, {**BASE, 22: "b0110 q", 23: "b0010 q"})
    code, out, _ = explain("--anchor", str(path), "--json")
    data = json.loads(out)
    assert code == 3 and data["status"] == "inconclusive" and data["failure"] is None
    assert [d["code"] for d in data["diagnostics"]] == ["MONITOR_SIGNAL_CHANGED"]
    assert data["evidence"]["sha256"]  # the refusal still names its evidence


def test_track_a_refusal_keeps_its_diagnostic(tmp_path: Path) -> None:
    path = monitor_capture(tmp_path, {**BASE, 25: "b0011 q 0r"})
    code, out, _ = explain("--anchor", str(path), "--json")
    data = json.loads(out)
    assert code == 3
    assert [d["code"] for d in data["diagnostics"]] == ["RESET_AT_EDGE"]


@pytest.mark.parametrize(
    "damage", ["no sidecar", "stale sidecar", "no waveform", "not json"]
)
def test_unusable_input_is_invalid(tmp_path: Path, damage: str) -> None:
    path = monitor_capture(tmp_path)
    if damage == "no sidecar":
        (path.parent / "contexts" / path.name).unlink()
    elif damage == "stale sidecar":
        capture.write_event(
            capture.with_waveform(evidence(), str(tmp_path / "dump.vcd")), path.parent
        )
        path.write_text(path.read_text().replace("store[1].data", "store[2].data"))
    elif damage == "no waveform":
        (tmp_path / "dump.vcd").unlink()
    else:
        path.write_text("{")
    code, out, err = explain("--anchor", str(path))
    assert code == 2 and out == "" and err.startswith("waveroot explain:")


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["record.json", "--anchor", "a.json"],
        ["record.json", "--rtl", "dut.sv"],
        ["record.json", "--trace-scope", "tb.dut"],
        ["record.json", "--unnamed-root", "TOP"],
    ],
)
def test_argument_combinations_are_checked(argv: list[str]) -> None:
    code, _, err = explain(*argv)
    assert code == 2 and "waveroot explain" in err


def test_rtl_sources_and_root(tmp_path: Path) -> None:
    (tmp_path / "rtl").mkdir()
    for name in ("b.sv", "a.v", "notes.txt"):
        (tmp_path / "rtl" / name).write_text("")
    files, root = rtl_sources((tmp_path / "rtl",))
    assert [f.name for f in files] == ["a.v", "b.sv"] and root == (
        tmp_path / "rtl"
    ).resolve()
    files, root = rtl_sources((tmp_path / "rtl" / "a.v", tmp_path / "rtl" / "b.sv"))
    assert root == (tmp_path / "rtl").resolve()
    with pytest.raises(AnchorInputError):
        rtl_sources((tmp_path / "missing.sv",))


def test_dispatch_forwards_analysis_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lifecycle, "in_simulator", lambda: False)
    path = monitor_capture(tmp_path)
    run = lifecycle.Run(anchors=path.parent, started_ns=0)
    run.completed = run.ready = True
    invoked = Mock(return_value=Mock(returncode=1, stdout="", stderr=""))
    monkeypatch.setattr(lifecycle.subprocess, "run", invoked)
    lifecycle.dispatch(run, "rtl", trace_scope="tb.dut", top="dut")
    assert invoked.call_args.args[0] == [
        "waveroot",
        "explain",
        "--anchor",
        str(path),
        "--rtl",
        "rtl",
        "--trace-scope",
        "tb.dut",
        "--top",
        "dut",
    ]


def unnamed_root_capture(tmp_path: Path, **context_changes: object) -> Path:
    """A monitor capture whose trace has an unnamed root scope (as Verilator 5.020 writes)."""
    wave = vcd(tmp_path / "dump.vcd", BASE)
    wave.write_text(wave.read_text().replace("$scope module top $end", "$scope module $end", 1))
    path = capture.write_event(evidence(waveform_path=str(wave)), tmp_path / "anchors")
    write_monitor_context(path, context(**context_changes))
    return path


MAPPED = {"signal_path": "TOP.q", "clock_path": "TOP.clk", "reset_path": "TOP.rst_n"}


def test_recorded_unnamed_root_needs_no_flag(tmp_path: Path) -> None:
    path = unnamed_root_capture(tmp_path, **MAPPED, unnamed_root="TOP")
    code, out, _ = explain("--anchor", str(path), "--json")
    data = json.loads(out)
    assert code == 1 and data["failure"]["signal_path"] == "TOP.q"
    assert any("recorded in the capture's context" in note for note in data["notes"])
    # restating the same mapping is fine; a different one is refused
    assert explain("--anchor", str(path), "--unnamed-root", "TOP")[0] == 1
    code, out, err = explain("--anchor", str(path), "--unnamed-root", "ROOT")
    assert code == 2 and out == "" and "conflicts with the mapping 'TOP'" in err


def test_unmapped_unnamed_root_says_how_to_map_it(tmp_path: Path) -> None:
    path = unnamed_root_capture(tmp_path, **MAPPED)
    code, out, err = explain("--anchor", str(path))
    assert code == 2 and out == ""
    assert "invalid $scope" in err and "--unnamed-root" in err
    code, out, _ = explain("--anchor", str(path), "--unnamed-root", "TOP", "--json")
    assert code == 1 and any("from --unnamed-root" in n for n in json.loads(out)["notes"])


def test_failure_at_the_traces_final_instant_says_what_to_do(tmp_path: Path) -> None:
    """A run that stops at the failure: Track A's refusal is kept, with a hint."""
    wave = vcd(tmp_path / "dump.vcd", {15: "b0010 q"})
    text = wave.read_text()
    wave.write_text(text[: text.index("\n#15\n")] + "\n#15\nb0010 q\n")  # the run ends at the failure
    path = capture.write_event(raw_event(waveform_path=str(wave)), tmp_path / "anchors")
    write_equality_context(path, equality_context())
    code, out, _ = explain("--anchor", str(path), "--json")
    data = json.loads(out)
    assert code == 3 and data["status"] == "inconclusive"
    assert [d["code"] for d in data["diagnostics"]] == ["OUT_OF_RANGE_ERROR"]  # unchanged
    assert any("past the trace's last readable instant" in n and "short test after" in n for n in data["notes"])


def test_no_coverage_hint_for_other_refusals(tmp_path: Path) -> None:
    path = monitor_capture(tmp_path, {**BASE, 22: "b0110 q", 23: "b0010 q"})
    data = json.loads(explain("--anchor", str(path), "--json")[1])
    assert not any("last readable instant" in n for n in data["notes"])
