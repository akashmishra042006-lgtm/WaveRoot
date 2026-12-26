"""P2-T5: cocotb's ``results.xml`` names the passing tests of a cocotb regression.

A cocotb regression writes captures only for failures, so without its results
file a fixed test is merely absent, which never clears a signature. The drift
test analyzes a real capture (real VCD, real RTL, Track B) in the first run and
reads only ``results.xml`` in the second.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from src.cluster.batch import build_cluster_report
from src.cluster.contracts import MemberStatus, SignatureKind
from src.cluster.discovery import ArtifactKind, discover
from src.cluster.options import BuildOptions
from tests.test_cluster_elaborate import captures, in_process, opts, rtl


def case(name: str, body: str = "", *, module: str = "tb", cocotb: bool = True) -> str:
    sim = ' sim_time_ns="1250.0"' if cocotb else ""
    return f'<testcase name="{name}" classname="{module}" file="tb.py" lineno="10" time="0.1"{sim}>{body}</testcase>'


def results(*cases: str) -> str:
    """cocotb's layout: one ``testsuite`` named ``all`` inside ``testsuites``."""
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<testsuites name="results"><testsuite name="all" '
            'package="all"><property name="random_seed" value="1" />' + "".join(cases) + "</testsuite></testsuites>\n")


FAIL = '<failure message="Test failed with RANDOM_SEED=1" />'


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_a_fixed_cocotb_test_clears_its_signature_from_results_xml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    in_process(monkeypatch)
    root = tmp_path / "artifacts"
    captures(root, 1)  # tb.monitor_00 fails and is captured
    write(root / "sim_build" / "results.xml", results(case("monitor_00", FAIL), case("other")))
    source = rtl(tmp_path)
    db = tmp_path / "history.db"
    first = build_cluster_report(root, opts(source, db=db, commit_sha="a" * 7))
    (cause,) = (c for c in first.clusters if c.signature.kind is SignatureKind.ROOT_CAUSE)
    assert [m.test_name for m in cause.members] == ["tb.monitor_00"]  # the capture, not counted twice
    assert first.scanned_artifacts == 2  # the capture and tb.other's pass

    # The fix: the next run has no capture; results.xml says the test passed.
    shutil.rmtree(root / "anchors")
    write(root / "sim_build" / "results.xml", results(case("monitor_00"), case("other")))
    second = build_cluster_report(root, opts(source, db=db, commit_sha="b" * 7, run_id="run-2"))
    assert (second.scanned_artifacts, second.total_artifacts) == (2, 0)
    assert [r.signature_id for r in second.resolved] == [cause.signature.signature_id]


def test_without_its_pass_a_missing_cocotb_test_is_never_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control: results.xml without the test (or skipping it) proves nothing."""
    in_process(monkeypatch)
    root = tmp_path / "artifacts"
    captures(root, 1)
    source = rtl(tmp_path)
    db = tmp_path / "history.db"
    build_cluster_report(root, opts(source, db=db, commit_sha="a" * 7))
    shutil.rmtree(root / "anchors")
    write(root / "results.xml", results(case("monitor_00", "<skipped />"), case("other")))
    second = build_cluster_report(root, opts(source, db=db, commit_sha="b" * 7, run_id="run-2"))
    assert second.scanned_artifacts == 1 and second.resolved == ()


def test_each_cocotb_test_case_is_classified(tmp_path: Path) -> None:
    write(tmp_path / "anchors" / "b.json", '{"test_name": "tb.b"}')  # tb.b's capture
    write(tmp_path / "sim_build" / "results.xml", results(
        case("a"), case("b", FAIL), case("c", FAIL), case("d", "<skipped />"),
        case("e", '<error message="boom" />'), case("c", FAIL),  # c twice: one member
    ))
    found = discover(tmp_path)
    kinds = [(a.kind, a.test_name, a.failing) for a in found.artifacts]
    assert kinds == [
        (ArtifactKind.ANCHOR, "tb.b", True),  # tb.b's failure is its capture
        (ArtifactKind.COCOTB_RESULT, "tb.a", False),
        (ArtifactKind.COCOTB_RESULT, "tb.c", True),
        (ArtifactKind.COCOTB_RESULT, "tb.e", True),
    ]  # tb.d was skipped: neither a pass nor a failure
    assert [a.test_name for a in found.passing] == ["tb.a"]
    assert "boom" in (found.artifacts[3].detail or "")


def test_only_readable_cocotb_results_count(tmp_path: Path) -> None:
    write(tmp_path / "pytest" / "results.xml", results(case("t", cocotb=False)))  # pytest's JUnit
    write(tmp_path / "broken" / "results.xml", results(case("t"))[:60])
    write(tmp_path / "entity" / "results.xml",
          '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "y">]>' + results(case("t")).split("?>", 1)[1])
    for name in ("unknown-charset", "utf-7"):  # LookupError and ValueError, not ParseError
        write(tmp_path / name / "results.xml", f'<?xml version="1.0" encoding="{name}"?>' + results(case("t")).split("?>", 1)[1])
    write(tmp_path / "other" / ".result.xml", results(case("t")))  # no test name before the suffix
    write(tmp_path / "plugin" / "test_x.result.xml", results(case("x")))  # the plugin's name under pytest
    found = discover(tmp_path)
    assert [(a.rel_path, a.test_name) for a in found.artifacts] == [("plugin/test_x.result.xml", "tb.x")]
    assert sorted(found.ignored) == [
        "broken/results.xml", "entity/results.xml", "pytest/results.xml",
        "unknown-charset/results.xml", "utf-7/results.xml",
    ]


def with_doctype(encoding: str, *cases: str) -> bytes:
    """A results file whose only fault is a DOCTYPE, declared and written in ``encoding``."""
    text = results(*cases).split("?>", 1)[1]
    return f'<?xml version="1.0" encoding="{encoding}"?><!DOCTYPE testsuites>{text}'.encode(encoding)


@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16"])  # UTF-16 is written with its BOM
def test_a_doctype_is_refused_in_any_encoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, encoding: str
) -> None:
    in_process(monkeypatch)
    root = tmp_path / "artifacts"
    captures(root, 1)  # tb.monitor_00 fails and is captured
    source = rtl(tmp_path)
    db = tmp_path / "history.db"
    build_cluster_report(root, opts(source, db=db, commit_sha="a" * 7))

    # The next run "passes" only in the refused file; the valid one beside it still counts.
    shutil.rmtree(root / "anchors")
    write(root / "doctype" / "results.xml", "").write_bytes(with_doctype(encoding, case("monitor_00")))
    write(root / "valid" / "results.xml", results(case("other")))
    found = discover(root)
    assert found.ignored == ("doctype/results.xml",)
    assert [a.test_name for a in found.passing] == ["tb.other"]
    second = build_cluster_report(root, opts(source, db=db, commit_sha="b" * 7, run_id="run-2"))
    assert second.scanned_artifacts == 1 and second.resolved == ()


def test_a_utf_16_results_file_without_a_doctype_counts(tmp_path: Path) -> None:
    """The control: it is the DOCTYPE that is refused, not the encoding."""
    text = results(case("a")).replace("UTF-8", "UTF-16")
    write(tmp_path / "results.xml", "").write_bytes(text.encode("utf-16"))
    assert [a.test_name for a in discover(tmp_path).passing] == ["tb.a"]


def test_a_test_passing_in_two_results_files_is_one_pass(tmp_path: Path) -> None:
    write(tmp_path / "run1" / "results.xml", results(case("a")))
    write(tmp_path / "run2" / "results.xml", results(case("a"), case("b")))
    found = discover(tmp_path)
    assert [a.test_name for a in found.passing] == ["tb.a", "tb.b"]
    assert found.duplicates == (("run2/results.xml#tb.a", "run1/results.xml#tb.a"),)


def test_an_uncaptured_cocotb_failure_is_a_visible_member(tmp_path: Path) -> None:
    write(tmp_path / "results.xml", results(case("a"), case("c", FAIL)))
    report = build_cluster_report(tmp_path, BuildOptions(run_id="r", created_at_utc="2026-12-11T00:00:00Z"))
    assert (report.scanned_artifacts, report.total_artifacts) == (2, 1)
    (cluster,) = report.clusters
    (member,) = cluster.members
    assert cluster.signature.fallback_key == "cocotb:NO_CAPTURE" and member.status is MemberStatus.UNLOCALIZED
    assert member.test_name == "tb.c" and "RANDOM_SEED=1" in (member.detail or "")
