"""``waveroot explain`` (src/app/explain.py): terminal triage of saved results.

Uses the real run records in ``ui/fixtures/`` (Verilator/Icarus runs with
Track B's causal reports) and the benchmark RTL they were analyzed against. No
simulator is needed: explain never re-runs anything.
"""

from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

import pytest

from src.app import cli
from src.app.explain import causal_chain, load, run
from src.contracts import BranchStatus, CausalReport, load_mock_fixture

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "ui" / "fixtures"
FIFO_FAIL = FIXTURES / "real_fifo_fail.json"
FIFO_ROOT = REPO / "benchmarks" / "case_01_fifo_wrap"
MOCK = REPO / "tests" / "fixtures" / "mock_fifo_failure.json"


def explain(path: Path, *args: str, cwd: Path = REPO) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    parsed = dict(rtl_root=None, steps=5, as_json=False, color="never")
    flags = list(args)
    if "--json" in flags:
        parsed["as_json"] = True
    if "--color=always" in flags:
        parsed["color"] = "always"
    for flag in flags:
        if flag.startswith("--rtl-root="):
            parsed["rtl_root"] = Path(flag.split("=", 1)[1])
        if flag.startswith("--steps="):
            parsed["steps"] = int(flag.split("=", 1)[1])
    code = run(path, stdout=out, stderr=err, cwd=cwd, **parsed)  # type: ignore[arg-type]
    return code, out.getvalue(), err.getvalue()


def test_failure_is_explained_and_still_exits_1() -> None:
    code, out, _ = explain(FIFO_FAIL)
    assert code == 1  # spec 8.4: a localized failure is still a failure
    assert "TOP.tb.dut.full" in out and "55000 ps" in out
    assert "expected  1" in out and "actual    0" in out
    # The chain runs from suspect #1 to the failing signal, cause first.
    chain = out.split("Causal chain")[1].split("Top suspects")[0]
    assert chain.index("TOP.tb.dut.wptr") < chain.index("→ TOP.tb.dut.full")
    assert "rtl/mutant/fifo.sv:38" in chain


def test_source_is_shown_only_when_its_hash_matches(tmp_path: Path) -> None:
    code, out, _ = explain(FIFO_FAIL)  # default root: benchmarks/<case_id>
    assert "SHA-256 matches the report" in out
    assert ">   38 |           wptr <= {wptr[2], 2'b00};" in out

    edited = tmp_path / "case"
    shutil.copytree(FIFO_ROOT, edited)
    rtl = edited / "rtl" / "mutant" / "fifo.sv"
    rtl.write_text(rtl.read_text().replace("2'b00}", "2'b01}"))
    code, out, _ = explain(FIFO_FAIL, f"--rtl-root={edited}")
    assert "does not match the analyzed revision" in out
    assert "SHA-256 matches" not in out and " | " not in out  # no source block at all


def test_missing_root_says_how_to_show_source(tmp_path: Path) -> None:
    code, out, _ = explain(FIFO_FAIL, cwd=tmp_path)  # no benchmarks/ here
    assert code == 1
    assert "pass --rtl-root to show the source" in out


def test_candidate_assertion_is_labelled_not_validated() -> None:
    _, out, _ = explain(FIFO_FAIL)
    assert "Candidate assertion  (candidate, not validated)" in out


@pytest.mark.parametrize(
    ("name", "exit_code", "text"),
    [
        ("real_fifo_pass.json", 0, "PASS"),
        ("real_fifo_timeout.json", 2, "TIMEOUT"),
        ("real_alu_x_unlocalized.json", 1, "Not localized"),
    ],
)
def test_exit_codes_follow_spec_8_4(name: str, exit_code: int, text: str) -> None:
    code, out, _ = explain(FIXTURES / name)
    assert code == exit_code
    assert text in out


def test_unlocalized_failure_shows_its_reason() -> None:
    _, out, _ = explain(FIXTURES / "real_alu_x_unlocalized.json")
    assert "CAUSAL_UNAVAILABLE" in out
    assert "Causal chain" not in out


def test_unknown_bits_are_never_numbers() -> None:
    _, out, _ = explain(FIXTURES / "real_alu_x.json")
    assert "unknown bits" in out
    assert "0x" not in out.split("First failure")[1].split("Causal chain")[0].split("actual")[1].splitlines()[0]


def test_json_mode_for_ci() -> None:
    code, out, _ = explain(FIFO_FAIL, "--json")
    data = json.loads(out)
    assert code == 1 and data["exit_code"] == 1 and data["status"] == "fail"
    assert data["chain"][-1]["node"]["id"] == data["causal"]["anchor_node_id"]
    assert data["source"]["state"] == "verified"
    CausalReport.model_validate(data["causal"])  # the report itself, unchanged
    assert data["causal"] == json.loads(FIFO_FAIL.read_text())["causal"]


def test_bare_causal_report_is_accepted(tmp_path: Path) -> None:
    report = load_mock_fixture(MOCK).report
    path = tmp_path / "report.json"
    path.write_text(report.model_dump_json())
    code, out, _ = explain(path, f"--rtl-root={REPO}")
    assert code == 1
    assert "causal report" in out and "tests/fixtures/mock_fifo_wrap.sv" in out


@pytest.mark.parametrize("content", ["not json", "[]", '{"record": "waveroot-track-c-run", "record_version": 99}'])
def test_invalid_input_exits_2(tmp_path: Path, content: str) -> None:
    path = tmp_path / "bad.json"
    path.write_text(content)
    code, out, err = explain(path)
    assert code == 2 and out == "" and "waveroot explain:" in err


def test_colour_only_when_asked_or_on_a_terminal() -> None:
    _, plain, _ = explain(FIFO_FAIL)
    _, coloured, _ = explain(FIFO_FAIL, "--color=always")
    assert "\033[" not in plain and "\033[" in coloured


def test_chain_never_follows_pruned_edges() -> None:
    report = load_mock_fixture(MOCK).report
    assert any(e.branch is BranchStatus.PRUNED for e in report.edges)  # the fixture has some
    steps, _, _ = causal_chain(report, max_steps=50)
    pruned = {e.id for e in report.edges if e.branch is BranchStatus.PRUNED}
    assert steps and all(s.edge_from_previous is None or s.edge_from_previous.id not in pruned for s in steps)
    assert steps[-1].node.id == report.anchor_node_id


def test_long_chains_keep_the_suspect_and_the_end() -> None:
    # Suspect #9 of the real FIFO report is 5 steps from the failure.
    report = CausalReport.model_validate(json.loads(FIFO_FAIL.read_text())["causal"])
    report = report.model_copy(update={"suspects": tuple(s for s in report.suspects if s.rank == 9)})
    full, omitted, _ = causal_chain(report, max_steps=50)
    assert len(full) == 5 and omitted == 0
    short, omitted, _ = causal_chain(report, max_steps=3)
    assert [s.node.id for s in short] == [full[0].node.id, full[-2].node.id, full[-1].node.id]
    assert omitted == 2
    tiny, omitted, _ = causal_chain(report, max_steps=1)  # never the suspect alone
    assert [s.node.id for s in tiny] == [full[0].node.id, full[-1].node.id] and omitted == 3
    for before, after in zip(full, full[1:]):  # every step is joined by the edge it names
        assert after.edge_from_previous is not None
        assert (after.edge_from_previous.source, after.edge_from_previous.target) == (before.node.id, after.node.id)


def test_cli_wiring(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["explain", str(FIFO_FAIL), "--json", "--rtl-root", str(FIFO_ROOT)]) == 1
    assert json.loads(capsys.readouterr().out)["source"]["state"] == "verified"
    with pytest.raises(SystemExit):
        cli.main(["explain", str(FIFO_FAIL), "--steps", "0"])


def test_load_revalidates_records(tmp_path: Path) -> None:
    data = json.loads(FIFO_FAIL.read_text())
    data["causal"]["suspects"][0]["rank"] = 0  # invalid: ranks are positive
    path = tmp_path / "r.json"
    path.write_text(json.dumps(data))
    with pytest.raises(Exception, match="not a valid WaveRoot result"):
        load(path)


def test_a_pruned_shortcut_is_not_taken() -> None:
    """A pruned edge straight from the suspect to the failure must be ignored,
    even though it would give a shorter chain."""
    report = CausalReport.model_validate(json.loads(FIFO_FAIL.read_text())["causal"])
    report = report.model_copy(update={"suspects": tuple(s for s in report.suspects if s.rank == 9)})
    full, _, _ = causal_chain(report, max_steps=50)
    template = next(e for e in report.edges if e.branch is not BranchStatus.PRUNED)
    shortcut = template.model_copy(update={
        "id": "shortcut", "source": full[0].node.id, "target": report.anchor_node_id,
        "branch": BranchStatus.PRUNED,
    })
    with_shortcut = report.model_copy(update={"edges": (*report.edges, shortcut)})
    steps, _, _ = causal_chain(with_shortcut, max_steps=50)
    assert [s.node.id for s in steps] == [s.node.id for s in full]
    assert all(s.edge_from_previous is None or s.edge_from_previous.id != "shortcut" for s in steps)
