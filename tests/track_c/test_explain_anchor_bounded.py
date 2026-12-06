"""``waveroot explain --anchor``: Track B in a child process with a time limit
and a cancel (src/app/anchor.py ``AnchorCausal`` through src/app/bounded.py).

Synthetic monitor captures and a small RTL file whose driver of ``q`` matches
the trace's top scope; Track B really runs in the child here.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from src.app import bounded
from src.app.anchor import AnalysisInputs, resolve_anchor
from src.app.bounded import CausalCancelled
from src.contracts import AnalysisStatus
from tests.track_c.test_explain_anchor import MAPPED, explain, monitor_capture, unnamed_root_capture

RTL = """module top(input logic clk, input logic rst_n, output logic [3:0] q);
  always_ff @(posedge clk) if (!rst_n) q <= 4'd1; else q <= q + 4'd1;
endmodule
"""


def rtl(tmp_path: Path, text: str = RTL) -> Path:
    path = tmp_path / "rtl" / "top.sv"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return path


def codes(data: dict[str, object]) -> list[str]:
    return [d["code"] for d in data["diagnostics"]]  # type: ignore[index, union-attr]


def test_causal_runs_in_the_child_and_reports(tmp_path: Path) -> None:
    path = monitor_capture(tmp_path)
    code, out, _ = explain("--anchor", str(path), "--rtl", str(rtl(tmp_path)), "--trace-scope", "top",
                           "--top", "top", "--json")
    data = json.loads(out)
    assert code == 1 and data["status"] == "fail"
    causal = data["causal"]
    assert causal is not None and causal["suspects"], data
    # Track B's report for this very failure, re-validated by the parent; where it
    # localizes is Track B's result and is not asserted here.
    assert causal["failure"] == data["failure"]
    anchor = next(n for n in causal["nodes"] if n["id"] == causal["anchor_node_id"])
    assert anchor["signal_path"] == "top.q"
    assert "CAUSAL_TIMEOUT" not in codes(data)


def test_child_reloads_the_trace_with_the_recorded_unnamed_root(tmp_path: Path) -> None:
    path = unnamed_root_capture(tmp_path, **MAPPED, unnamed_root="TOP")
    code, out, _ = explain("--anchor", str(path), "--rtl", str(rtl(tmp_path)), "--trace-scope", "TOP",
                           "--top", "top", "--json")
    data = json.loads(out)
    assert code == 1 and data["causal"] is not None and data["causal"]["suspects"], data


def test_time_limit_keeps_the_failure_unlocalized(tmp_path: Path) -> None:
    path = monitor_capture(tmp_path)
    # Far below the child's start-up time, so the limit always fires.
    code, out, _ = explain("--anchor", str(path), "--rtl", str(rtl(tmp_path)), "--trace-scope", "top",
                           "--top", "top", "--causal-timeout", "0.001", "--json")
    data = json.loads(out)
    assert code == 1 and data["status"] == "fail"  # spec 8.4: the failure verdict is unaffected
    assert data["failure"]["signal_path"] == "top.q" and data["causal"] is None
    assert codes(data) == ["CAUSAL_TIMEOUT"]
    assert data["evidence"]["sha256"]  # still linked to its capture


def test_design_error_in_the_child_keeps_the_failure(tmp_path: Path) -> None:
    path = monitor_capture(tmp_path)
    broken = rtl(tmp_path, "module top(input logic clk;\nendmodule\n")
    code, out, _ = explain("--anchor", str(path), "--rtl", str(broken), "--trace-scope", "top",
                           "--top", "top", "--json")
    data = json.loads(out)
    assert code == 1 and data["failure"]["signal_path"] == "top.q" and data["causal"] is None
    assert codes(data) == ["CAUSAL_DESIGN_ERROR"]


def test_cancel_reports_no_verdict(tmp_path: Path) -> None:
    path = monitor_capture(tmp_path)
    cancel = threading.Event()
    cancel.set()
    outcome = resolve_anchor(path, AnalysisInputs(
        (rtl(tmp_path),), None, "top", "top", causal_timeout_s=60.0, cancel=cancel))
    assert outcome.status is AnalysisStatus.ERROR
    assert outcome.failure is None and outcome.report is None
    assert [c for c, _ in outcome.diagnostics] == ["CANCELLED"]


def test_cli_passes_its_limit_and_cancel_to_the_bounded_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, object] = {}

    def cancelled(*args: object, timeout_s: float, cancel: threading.Event | None) -> None:
        seen.update(timeout_s=timeout_s, cancel=cancel)
        raise CausalCancelled("cancelled during causal analysis")

    monkeypatch.setattr(bounded, "analyze_bounded", cancelled)
    path = monitor_capture(tmp_path)
    code, out, _ = explain("--anchor", str(path), "--rtl", str(rtl(tmp_path)), "--trace-scope", "top",
                           "--causal-timeout", "7.5", "--json")
    data = json.loads(out)
    assert code == 2 and data["status"] == "error" and codes(data) == ["CANCELLED"]
    assert seen["timeout_s"] == 7.5 and isinstance(seen["cancel"], threading.Event)
    seen.clear()
    explain("--anchor", str(path), "--rtl", str(rtl(tmp_path)), "--trace-scope", "top", "--json")
    assert seen["timeout_s"] == 120.0  # the same default as analyze --causal-timeout


@pytest.mark.parametrize("value", ["0", "-1", "nan"])
def test_limit_must_be_positive(value: str) -> None:
    with pytest.raises(SystemExit):
        explain("--anchor", "a.json", "--causal-timeout", value)


def test_limit_applies_only_with_anchor() -> None:
    code, _, err = explain("record.json", "--causal-timeout", "5")
    assert code == 2 and "--causal-timeout" in err
