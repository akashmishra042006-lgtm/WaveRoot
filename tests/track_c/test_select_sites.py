"""Mechanical held-out bug-site selection (benchmarks/mutation/select_sites.py, #88)
and the PicoRV32 runner's external ``--patch``.

Everything here runs on a small synthetic Verilog module with a fake detector
(and, for ``--patch``, on the existing development bug's patch). Nothing runs
the selection on PicoRV32: those sites are sealed, chosen only by the person
holding the seed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks.mutation import select_sites as ss
from benchmarks.picorv32 import run as picorv32_run

REPO = Path(__file__).resolve().parents[2]

DESIGN = """\
module top(input clk, input rst, input [7:0] a, input [7:0] b, output reg [7:0] q);
  // a comment with a == b and a + b
  wire eq = (a == b);   /* block: a != b */
  wire [7:0] sum = a + b;
  wire both = eq && (a > b);
`ifdef DEBUG
  wire dbg = a == b;
`endif
  always @(posedge clk) begin
    if (rst) q <= 8'd0;
    else if (both || eq) q <= sum - 8'd1;
    $display("a == b");
  end
  wire s = $signed(a) >= $signed(b);
endmodule
"""


def sites_by_line() -> dict[int, list[str]]:
    out: dict[int, list[str]] = {}
    for site in ss.candidate_sites(DESIGN):
        out.setdefault(site.line, []).append(site.operator)
    return out


def test_candidate_sites_skip_comments_ifdefs_tasks_and_nonblocking_assignments() -> None:
    lines = sites_by_line()
    assert 2 not in lines  # comment
    assert lines[3] == ["eq_to_ne"]  # not the != inside the block comment
    assert lines[4] == ["add_to_sub"]
    assert sorted(lines[5]) == ["and_to_or", "gt_to_ge"]
    assert 7 not in lines  # inside `ifdef DEBUG
    assert 10 not in lines  # "q <= 8'd0" is an assignment, not a comparison
    assert sorted(lines[11]) == ["or_to_and", "sub_to_add"]
    assert 12 not in lines  # $display line
    assert sorted(lines[14]) == ["ge_to_gt", "signed_to_unsigned", "signed_to_unsigned"]


def test_blank_comments_keeps_columns_and_strings() -> None:
    text = 'x = "a//b"; // c\n/* d\n e */ y = 1;'
    assert ss.blank_comments(text) == ['x = "a//b";     ', "    ", "      y = 1;"]


def test_seeded_order_is_fixed_by_the_seed() -> None:
    sites = ss.candidate_sites(DESIGN)
    one = ss.seeded_order(sites, b"seed-one-0123456789")
    assert one == ss.seeded_order(list(reversed(sites)), b"seed-one-0123456789")
    assert one != ss.seeded_order(sites, b"seed-two-0123456789")
    assert sorted(one, key=lambda s: s.key()) == sorted(sites, key=lambda s: s.key())


def applied(patch: Path, rtl_name: str, original: str, work: Path) -> Path:
    """Apply ``patch`` as the benchmark does: git apply in a fresh copy."""
    (work / "rtl").mkdir(parents=True)
    target = work / "rtl" / rtl_name
    target.write_text(original, encoding="utf-8", newline="\n")
    subprocess.run(["git", "-c", "core.autocrlf=false", "apply", str(patch)], cwd=work, check=True)
    return target


def test_select_keeps_only_detected_sites_with_exact_graders(tmp_path: Path) -> None:
    rtl = tmp_path / "top.v"
    rtl.write_text(DESIGN, encoding="utf-8", newline="\n")
    calls: list[str] = []

    def detect(patch: Path, work: Path) -> tuple[int, str]:
        mutated = applied(patch, "top.v", DESIGN, work)
        text = mutated.read_text()
        calls.append(text)
        if "a - b" in text:
            return 2, "build error"  # a site that doesn't build is dropped, not kept
        detected = "(a != b)" in text or "eq || (" in text  # line 3's eq_to_ne, line 5's and_to_or
        return (1, "test failed") if detected else (0, "passed")

    out = tmp_path / "sealed"
    summary = ss.select(rtl, "rtl/top.v", b"0123456789abcdef-seed", 2, out, detect)
    assert summary["kept"] == 2 and summary["detected"] == 2
    assert summary["tried"] == summary["detected"] + summary["not_detected"] + summary["error"]
    assert summary["seed_sha256"] == hashlib.sha256(b"0123456789abcdef-seed").hexdigest()
    assert summary["bundle_sha256"] == ss.bundle_hash(out / "bundle")
    assert not any(key in summary for key in ("trials", "sites"))  # counts only, nothing sealed
    graders = sorted((out / "bundle" / "graders").glob("*.json"))
    assert [g.stem for g in graders] == ["heldout_01", "heldout_02"]
    for grader_path in graders:
        grader = json.loads(grader_path.read_text())
        assert b"\r" not in grader_path.read_bytes()
        (span,) = grader["mutation"]["accepted_spans"]
        patch = out / "bundle" / "patches" / f"{grader['bug']}.patch"
        assert b"\r" not in patch.read_bytes()
        mutated = applied(patch, "top.v", DESIGN, tmp_path / f"check_{grader['bug']}")
        assert hashlib.sha256(mutated.read_bytes()).hexdigest() == span["sha256"]
        changed = [i for i, (x, y) in enumerate(zip(DESIGN.split("\n"), mutated.read_text().split("\n")), 1) if x != y]
        assert changed == [span["start_line"]] == [span["end_line"]]
        assert grader["mutation"]["kind"] in {"eq_to_ne", "and_to_or"}
    log = json.loads((out / "selection.json").read_text())
    assert len(log["trials"]) == summary["tried"]
    with pytest.raises(SystemExit, match="not empty"):
        ss.select(rtl, "rtl/top.v", b"0123456789abcdef-seed", 2, out, detect)


def test_same_seed_same_selection(tmp_path: Path) -> None:
    rtl = tmp_path / "top.v"
    rtl.write_text(DESIGN, encoding="utf-8", newline="\n")

    def detect(patch: Path, work: Path) -> tuple[int, str]:
        return 1, ""

    first = ss.select(rtl, "rtl/top.v", b"0123456789abcdef-seed", 3, tmp_path / "a", detect)
    second = ss.select(rtl, "rtl/top.v", b"0123456789abcdef-seed", 3, tmp_path / "b", detect)
    assert first["bundle_sha256"] == second["bundle_sha256"]
    third = ss.select(rtl, "rtl/top.v", b"another-seed-0123456789", 3, tmp_path / "c", detect)
    assert third["bundle_sha256"] != first["bundle_sha256"]


def _quoted_python() -> str:
    return f'"{sys.executable}"' if os.name == "nt" else shlex.quote(sys.executable)


def test_detect_command_guards() -> None:
    with pytest.raises(SystemExit, match=r"\{patch\}"):
        ss.command_detector("python run.py --bug x", REPO)
    with pytest.raises(SystemExit, match="must not run WaveRoot"):
        ss.command_detector("python run.py --patch {patch} --waveroot", REPO)
    detect = ss.command_detector(f"{_quoted_python()} -c "
                                 "\"import sys; sys.exit(1 if sys.argv[1].endswith('.patch') else 0)\" {patch}", REPO)
    assert detect(Path("x.patch"), Path("w"))[0] == 1


def test_cli_commit_and_out_folder_guard(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed = tmp_path / "seed"
    seed.write_bytes(b"a secret seed of enough length")
    assert ss.main(["commit", "--seed-file", str(seed)]) == 0
    assert capsys.readouterr().out.strip() == hashlib.sha256(seed.read_bytes()).hexdigest()
    with pytest.raises(SystemExit, match="outside the repository"):
        ss.main(["select", "--seed-file", str(seed), "--rtl", str(tmp_path / "x.v"), "--patch-path", "rtl/x.v",
                 "--count", "1", "--out", str(REPO / "sealed"), "--detect", "true {patch}"])
    short = tmp_path / "short"
    short.write_bytes(b"short")
    with pytest.raises(SystemExit, match="16 bytes"):
        ss.main(["commit", "--seed-file", str(short)])


# -- the PicoRV32 runner's --patch ---------------------------------------------


def test_prepare_applies_an_external_patch_like_a_named_bug(tmp_path: Path) -> None:
    bug = "bug_01_branch_bgeu_signed"
    outside = tmp_path / "sealed" / "x.patch"
    outside.parent.mkdir()
    shutil.copy2(picorv32_run.HERE / "patches" / f"{bug}.patch", outside)
    named = picorv32_run.prepare(bug, tmp_path / "named")
    external = picorv32_run.prepare(None, tmp_path / "external", outside)
    assert external.read_bytes() == named.read_bytes() != picorv32_run.RTL.read_bytes()
    with pytest.raises(SystemExit, match="not both"):
        picorv32_run.prepare(bug, tmp_path / "both", outside)


def test_runner_refuses_a_missing_patch_with_exit_2(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    assert picorv32_run.main(["--patch", str(tmp_path / "missing.patch"), "--out", str(tmp_path)]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "error"


def test_runner_exits_2_when_a_patch_does_not_apply(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """Exit 1 means "detected" to the picker, so a patch that fails must be 2."""
    bad = tmp_path / "bad.patch"
    bad.write_text("diff --git a/rtl/picorv32.v b/rtl/picorv32.v\n--- a/rtl/picorv32.v\n+++ b/rtl/picorv32.v\n"
                   "@@ -1,1 +1,1 @@\n-this line is not in the core\n+neither is this one\n",
                   encoding="utf-8", newline="\n")
    assert picorv32_run.main(["--patch", str(bad), "--out", str(tmp_path / "out")]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "error" and "cannot prepare the core" in result["message"]


def test_runner_exits_2_when_cocotb_is_missing(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An uncaught ImportError would exit 1, which the picker would read as a detection."""
    good = tmp_path / "good.patch"
    shutil.copy2(picorv32_run.HERE / "patches" / "bug_01_branch_bgeu_signed.patch", good)
    monkeypatch.setitem(sys.modules, "cocotb", None)
    monkeypatch.setitem(sys.modules, "cocotb.runner", None)
    assert picorv32_run.main(["--patch", str(good), "--out", str(tmp_path / "out")]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "error" and "ModuleNotFoundError" in result["message"] and "cocotb" in result["message"]


def test_select_exits_1_when_fewer_sites_are_detected_than_asked(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    seed = tmp_path / "seed"
    seed.write_bytes(b"a secret seed of enough length")
    rtl = tmp_path / "top.v"
    rtl.write_text(DESIGN, encoding="utf-8", newline="\n")
    never = f"{_quoted_python()} -c \"import sys; sys.exit(0)\" {{patch}}"
    code = ss.main(["select", "--seed-file", str(seed), "--rtl", str(rtl), "--patch-path", "rtl/top.v",
                    "--count", "2", "--out", str(tmp_path / "sealed"), "--detect", never])
    summary = json.loads(capsys.readouterr().out)
    assert code == 1
    assert summary["kept"] == 0 and summary["error"] == 0
    assert summary["not_detected"] == summary["tried"] == len(ss.candidate_sites(DESIGN))
