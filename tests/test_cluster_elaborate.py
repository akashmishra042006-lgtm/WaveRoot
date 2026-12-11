"""Phase 3 gate G2b (P2-T1): a batch elaborates its design once.

Synthetic monitor captures over a real VCD and a small real RTL file; Track B
really elaborates and slices here. Track B's one ``compile_design`` is counted
(every elaboration goes through it: ``analyze_failure`` and the batch's own
build), in process (``trace_timeout_s=None``), so the count is every elaboration.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from src.app.anchor import AnalysisInputs, resolve_anchor
from src.causal import elaboration, load_design_graph
from src.cluster import batch
from src.cluster.batch import build_cluster_report
from src.cluster.contracts import ClusterReport, MemberStatus, SignatureKind
from src.cluster.elaborate import build_shared_graph
from src.cluster.options import BuildOptions
from src.contracts import AnalysisStatus
from src.hooks.cocotb_plugin import capture
from src.hooks.monitor_transport import write_monitor_context
from tests.test_monitor_resolver import BASE, context, evidence
from tests.track_c.test_explain_anchor import vcd

RTL = """module top(input logic clk, input logic rst_n, output logic [3:0] q);
  always_ff @(posedge clk) if (!rst_n) q <= 4'd1; else q <= q + 4'd1;
endmodule
"""
BROKEN = "module top(input logic clk;\nendmodule\n"


def rtl(base: Path, text: str = RTL) -> Path:
    path = base / "rtl" / "top.sv"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def captures(root: Path, count: int) -> list[Path]:
    root.mkdir(parents=True, exist_ok=True)
    wave = vcd(root / "dump.vcd", BASE)
    paths = []
    for n in range(count):
        name = f"tb.monitor_{n:02d}"
        path = capture.write_event(evidence(test_name=name, waveform_path=str(wave)), root / "anchors")
        write_monitor_context(path, context(test_name=name))
        paths.append(path)
    return paths


def opts(source: Path, **kwargs: object) -> BuildOptions:
    base: dict[str, object] = {
        "rtl": (source,), "trace_scope": "top", "top": "top", "trace_timeout_s": 120.0,
        "case_dirs": (), "run_id": "run-1", "created_at_utc": "2026-12-10T00:00:00Z",
        # Track B's report on this synthetic trace is truncated; sign its rank-1
        # suspect anyway, so the comparisons cover cones built from the reports.
        "localize_truncated": True,
    }
    base.update(kwargs)
    return BuildOptions(**base)  # type: ignore[arg-type]


@pytest.fixture
def elaborations(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Every elaboration (``compile_design`` call), by its sources.

    A batch runs each elaboration in a killable child, where a counter cannot
    see it, so this runs both the shared build and each capture's analysis in
    this process instead (``timeout_s``/``causal_timeout_s`` of ``None``, the
    in-process paths of the same code). ``test_children_give_the_same_report``
    shows the child path gives the same report.
    """
    calls: list[str] = []
    real = elaboration.compile_design

    def counting(files, **kwargs):  # type: ignore[no-untyped-def]
        calls.append(",".join(sorted(Path(f).name for f in files)))
        return real(files, **kwargs)

    monkeypatch.setattr(elaboration, "compile_design", counting)
    in_process(monkeypatch)
    yield calls


def in_process(monkeypatch: pytest.MonkeyPatch) -> None:
    build, resolve = batch.build_shared_graph, batch.ANCHOR_RESOLVER
    monkeypatch.setattr(batch, "build_shared_graph", lambda *a, **k: build(*a, **{**k, "timeout_s": None}))
    monkeypatch.setattr(batch, "ANCHOR_RESOLVER", lambda path, inputs: resolve(path, replace(inputs, causal_timeout_s=None)))


def per_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    """The behaviour before P2-T1: no shared graph, each capture elaborates."""
    monkeypatch.setattr(batch._Context, "shared_graph", lambda self: None)


def same(a: ClusterReport, b: ClusterReport) -> bool:
    return a.model_dump_json() == b.model_dump_json()


def test_24_captures_of_one_design_elaborate_once(
    tmp_path: Path, elaborations: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "artifacts"
    captures(root, 24)
    source = rtl(tmp_path)
    shared = build_cluster_report(root, opts(source, workers=4))
    assert elaborations == ["top.sv"]  # gate G2b: once per design in the batch

    members = [m for c in shared.clusters for m in c.members]
    assert len(members) == 24
    assert all(c.signature.kind is SignatureKind.ROOT_CAUSE for c in shared.clusters)

    # The same batch elaborating per capture (the old path) elaborates 24 times
    # and reports exactly the same clusters: sharing changes the cost, not the result.
    elaborations.clear()
    per_capture(monkeypatch)
    alone = build_cluster_report(root, opts(source, workers=4))
    assert len(elaborations) == 24
    assert same(shared, alone)


def test_a_failed_elaboration_is_reported_for_every_capture_without_repeating_it(
    tmp_path: Path, elaborations: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "artifacts"
    captures(root, 3)
    source = rtl(tmp_path, BROKEN)
    shared = build_cluster_report(root, opts(source))
    assert elaborations == ["top.sv"]
    (cluster,) = shared.clusters
    assert cluster.signature.fallback_key == "anchor:fail:CAUSAL_DESIGN_ERROR"
    assert {m.status for m in cluster.members} == {MemberStatus.UNLOCALIZED} and len(cluster.members) == 3

    elaborations.clear()
    per_capture(monkeypatch)
    alone = build_cluster_report(root, opts(source))
    assert len(elaborations) == 3
    assert same(shared, alone)  # the same members, keys and details as elaborating per capture


def test_children_give_the_same_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Production: the graph is built in one child and each capture's child loads it."""
    root = tmp_path / "artifacts"
    captures(root, 3)
    source = rtl(tmp_path)
    children = build_cluster_report(root, opts(source, workers=3))
    assert len(children.clusters) == 1 and children.clusters[0].signature.kind is SignatureKind.ROOT_CAUSE
    in_process(monkeypatch)
    assert same(children, build_cluster_report(root, opts(source, workers=3)))


def test_the_bounded_build_matches_the_in_process_one(tmp_path: Path) -> None:
    source = rtl(tmp_path)
    (tmp_path / "child").mkdir()
    (tmp_path / "here").mkdir()
    child = build_shared_graph([source], source.parent, "top", tmp_path / "child", timeout_s=120)
    here = build_shared_graph([source], source.parent, "top", tmp_path / "here", timeout_s=None)
    assert child.path is not None and here.path is not None, (child, here)
    assert child.path.read_text(encoding="utf-8") == here.path.read_text(encoding="utf-8")
    assert load_design_graph(child.path.read_text(encoding="utf-8")).top_module == "top"
    if os.name == "posix":
        assert child.path.stat().st_mode & 0o777 == 0o600

    broken = rtl(tmp_path / "broken", BROKEN)
    failed = build_shared_graph([broken], broken.parent, "top", tmp_path / "child", timeout_s=120)
    assert (failed.path, failed.code) == (None, "CAUSAL_DESIGN_ERROR") and failed.message


def test_an_elaboration_over_the_limit_is_stopped(tmp_path: Path) -> None:
    source = rtl(tmp_path)
    # Far below an interpreter's start-up time, so the limit always fires.
    stopped = build_shared_graph([source], source.parent, "top", tmp_path, timeout_s=0.001)
    assert (stopped.path, stopped.code) == (None, "CAUSAL_TIMEOUT")
    assert "exceeded" in str(stopped.message)
    assert not (tmp_path / "design_graph.json").exists()


@pytest.mark.parametrize("change", ["edited", "other_top"])
def test_a_graph_not_built_from_this_rtl_is_never_sliced(tmp_path: Path, change: str) -> None:
    (path,) = captures(tmp_path, 1)
    source = rtl(tmp_path)
    graph = build_shared_graph([source], source.parent, "top", tmp_path, timeout_s=None)
    assert graph.path is not None
    top = "top"
    if change == "edited":
        source.write_text(RTL.replace("4'd1;", "4'd2;", 1))  # the RTL changed after the build
    else:
        top = "other"
    inputs = AnalysisInputs(rtl=(source,), trace_scope="top", top=top, design_graph=graph.path)
    outcome = resolve_anchor(path, inputs)
    assert outcome.report is None and outcome.failure is not None
    ((code, message),) = outcome.diagnostics
    assert code == "CAUSAL_FAILED" and "was not built from these RTL files" in message



def test_a_graph_is_never_sliced_after_an_included_header_changes(tmp_path: Path) -> None:
    """Dev 1's case on #119: top.sv includes step.svh; the header turns invalid after the build."""
    (path,) = captures(tmp_path, 1)
    header = tmp_path / "rtl" / "step.svh"
    header.parent.mkdir(parents=True)
    header.write_text("`define STEP 4'd1\n")
    source = rtl(tmp_path, '`include "step.svh"\n' + RTL.replace("q + 4'd1", "q + `STEP"))
    graph = build_shared_graph([source], source.parent, "top", tmp_path, timeout_s=None)
    assert graph.path is not None
    inputs = AnalysisInputs(rtl=(source,), trace_scope="top", top="top", design_graph=graph.path)
    assert resolve_anchor(path, inputs).report is not None  # the graph is used while it is current

    header.write_text("`define STEP 4'd1 +\n")  # now invalid syntax
    outcome = resolve_anchor(path, inputs)
    assert outcome.report is None
    ((code, message),) = outcome.diagnostics
    assert code == "CAUSAL_FAILED" and "step.svh has changed" in message
    # A fresh build of the edited design really fails, so the old graph would have hidden it.
    fresh = build_shared_graph([source], source.parent, "top", tmp_path / "rtl", timeout_s=120)
    assert fresh.code == "CAUSAL_DESIGN_ERROR"


def test_a_failure_resolved_without_track_b_says_why_in_a_diagnostic(tmp_path: Path) -> None:
    """Akash's point on #120: ``causal=False`` carries ``CAUSAL_NOT_RUN``, as every
    other no-report ``fail`` carries a code, because consumers key on codes."""
    (path,) = captures(tmp_path, 1)
    inputs = AnalysisInputs(rtl=(rtl(tmp_path),), trace_scope="top", top="top", causal=False)
    outcome = resolve_anchor(path, inputs)
    assert outcome.status is AnalysisStatus.FAIL and outcome.failure is not None and outcome.report is None
    assert [code for code, _ in outcome.diagnostics] == ["CAUSAL_NOT_RUN"]

def test_the_shared_graph_lives_only_as_long_as_the_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "artifacts"
    captures(root, 2)
    seen: list[Path | None] = []
    real = batch.build_shared_graph

    def spy(*args, **kwargs):  # type: ignore[no-untyped-def]
        result = real(*args, **kwargs)
        seen.append(result.path)
        return result

    monkeypatch.setattr(batch, "build_shared_graph", spy)
    build_cluster_report(root, opts(rtl(tmp_path)))
    (path,) = seen
    assert path is not None and not path.exists() and not path.parent.exists()
    assert not path.is_relative_to(root)  # nothing written into the artifacts directory
