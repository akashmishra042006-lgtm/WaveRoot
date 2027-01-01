"""Find a regression's artifacts (spec §18.1; Phase 3 Part 2).

``discover(root)`` walks an artifacts directory and classifies every JSON file
it can recognize:

* **run records**: ``waveroot analyze --json`` output (Track C's
  ``waveroot-track-c-run`` record, re-validated with ``load_report``). A passing
  record is scanned but is not a failure.
* **causal reports**: a saved bare ``CausalReport``. A ``pass`` report is
  scanned but is not a failure.
* **anchor captures**: cocotb hook captures (a ``RawFailureEvent`` or a
  ``MonitorFailureEvidence``) in a directory named ``anchors``. A capture only
  exists for a failure. Their sidecar contexts live in ``anchors/contexts/``
  and are not artifacts.
* **simulator logs** (P2-T4), only when ``--config`` declares ``log_runs``: a
  file named ``log_runs.log_file`` (``sim.log`` by default) is one run, named
  by its directory, and its trace is the directory's one ``.vcd``/``.fst``.
  The log is scanned with the configured rules: a failed build is a
  ``compile_error`` member, a log with failure events (or error-looking lines
  no rule matched) is a failure, and an empty or non-UTF-8 log is unreadable.
  A log that reports no failure is scanned but is **not** a pass, because a
  run that died early also prints none; it never clears a drift signature. A
  directory that also holds a ``report.json`` is that run record's, so its log
  is ignored.
* **cocotb results** (P2-T5): a ``results.xml`` (or the cocotb plugin's
  ``<test>.result.xml``) whose every ``testcase`` carries cocotb's
  ``sim_time_ns`` attribute. Each test case is one artifact, named
  ``classname.name`` (cocotb's module and test, the name a capture carries):
  a passing case is a **pass**, the evidence a cocotb regression needs to
  clear a drift signature; a skipped case is not scanned; a failing case is
  already the capture of that test, so it is added only when no capture
  names that test, as a failing ``cocotb:NO_CAPTURE`` member. Any other JUnit
  file (pytest's has no ``sim_time_ns``), a malformed one, or one with a
  ``DOCTYPE`` is ignored: a results file that cannot be read shows no test
  passed, and is not itself a failure.

What counts, and what does not:

* Every recognized artifact is **scanned** (``ClusterReport.scanned_artifacts``),
  passing ones included, so "0 of 240 failed" differs from "nothing found".
* A file that is recognizably an artifact but cannot be read (a 0-byte or
  truncated ``report.json``, a ``report.json`` holding ``{}``, ``[]``, ``null``
  or anything else that is neither a run record nor a causal report, a run
  record that fails validation, a capture that is not valid JSON) is a
  **failing** artifact with a ``problem``. The name ``report.json`` is
  reserved for run records under the artifacts root. It becomes a
  fallback-bucket member and never aborts the batch (spec §18.5.5), because a
  broken artifact is not evidence that its run passed.
* Any other JSON (manifests, goldens, ``expected_clusters.json``) is ignored
  and listed in ``Discovery.ignored``.
* WaveRoot's own cluster output under ``.waveroot/clusters/`` (the batch's
  representative reports and Track C's stored cluster reports) and every other
  hidden directory except ``.waveroot`` are skipped.
* A file larger than ``MAX_ARTIFACT_BYTES``, one whose read runs out of
  memory, or JSON nested too deeply to parse, never fails the batch. One whose location makes it an artifact (a
  ``report.json``, a file in ``anchors/``) is a failing artifact with
  ``problem`` ``UNREADABLE``; any other is ignored like any unparseable JSON.
* A file symlink that resolves outside ``root`` is not followed (it is listed
  in ``Discovery.ignored``); directory symlinks are never followed.

**Test identity** (the ``test_name`` drift compares across runs, spec §18.4.3)
is one rule per kind, the same whether or not the file can be read:

* a run record: its location relative to ``root``, without ``/report.json``
  (or ``.json``), e.g. ``runs/case_02_axi_skid/directed/mutant``. A regression
  that writes each test's record to the same path every run keeps its
  identity; to show a fix, the passing record goes where the failing one was;
* a saved ``CausalReport``: its relative path without ``.json``;
* an anchor capture: the capture's own ``test_name`` (the cocotb test), so
  cocotb's ``results.xml`` can later name the passing tests (P2-T5). A capture
  that cannot be read is named by its path, so it never clears an earlier
  failure of a test it cannot be shown to be.

Duplicates are removed deterministically, keeping the first path in sorted
order and listing the rest in ``Discovery.duplicates``: a symlink or hard link
to a file already seen, or a byte-identical copy **with the same test
identity** (two tests that happen to save identical reports are both kept).

Paths are POSIX and relative to ``root``. A ``:`` or ``\\`` in a file name,
which the cluster contract's paths cannot hold, is percent-encoded
(``%3A``/``%5C``, and ``%`` itself as ``%25``) instead of dropping the artifact.
"""

from __future__ import annotations

import hashlib
import json
import os
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

from src.app.service import RECORD_NAME, load_report
from src.contracts import AnalysisStatus, AnchorSource, CausalReport
from src.hooks.log_parser import LogContext, LogParserConfig
from src.hooks.log_parser.parser import LogParseError, scan_log

OUTPUT_DIR: Final = ".waveroot/clusters/reports"  # beside Track C's .waveroot/clusters/ store
SKIPPED_DIR: Final = ".waveroot/clusters"
RUN_RECORD_FILE: Final = "report.json"
MAX_ARTIFACT_BYTES: Final = 256 * 1024 * 1024
_CAUSAL_KEYS: Final = frozenset({"schema_version", "status", "provenance", "suspects", "nodes"})

__all__ = [
    "MAX_ARTIFACT_BYTES",
    "OUTPUT_DIR",
    "Artifact",
    "ArtifactKind",
    "Discovery",
    "LogRuns",
    "contract_path",
    "discover",
]


class ArtifactKind(StrEnum):
    RUN_RECORD = "run_record"
    CAUSAL_REPORT = "causal_report"
    ANCHOR = "anchor"
    SIM_LOG = "sim_log"
    COCOTB_RESULT = "cocotb_result"  # one test case of a cocotb results.xml


@dataclass(frozen=True)
class Artifact:
    """One scanned artifact.

    ``problem`` is a stable upper-case code when the file was recognized but
    could not be read or validated (``detail`` says why); such an artifact is
    always ``failing``.
    """

    kind: ArtifactKind
    path: Path
    rel_path: str
    test_name: str
    failing: bool
    problem: str | None = None
    detail: str | None = None
    sha256: str | None = None  # of the file's bytes; None when it could not be read
    # False: scanned, but neither a failure nor evidence of a pass (a log that
    # reports no failure). Such an artifact never clears a drift signature.
    verdict: bool = True
    compile_error: bool = False  # a simulator log that shows a failed build
    anchor_source: AnchorSource | None = None  # a log's first failure event's source


@dataclass(frozen=True)
class LogRuns:
    """How to recognize run directories holding a simulator log (``--config``'s ``log_runs``)."""

    log_file: str
    simulator: str
    parser: LogParserConfig | None = None


@dataclass(frozen=True)
class Discovery:
    root: Path
    artifacts: tuple[Artifact, ...]
    ignored: tuple[str, ...] = ()
    duplicates: tuple[tuple[str, str], ...] = ()  # (skipped path, path kept)

    @property
    def scanned(self) -> int:
        return len(self.artifacts)

    @property
    def failing(self) -> tuple[Artifact, ...]:
        return tuple(a for a in self.artifacts if a.failing)

    @property
    def passing(self) -> tuple[Artifact, ...]:
        """Artifacts that show their test passed; a log without failures is not one."""
        return tuple(a for a in self.artifacts if not a.failing and a.verdict)


def contract_path(rel_posix: str) -> str:
    """``rel_posix`` with the characters the contract's paths reject percent-encoded."""
    return rel_posix.replace("%", "%25").replace(":", "%3A").replace("\\", "%5C")


def _walk(root: Path, log_file: str | None = None) -> Iterator[Path]:
    output = tuple(SKIPPED_DIR.split("/"))
    for current, dirs, files in os.walk(root):
        here = Path(current)
        rel_parts = here.relative_to(root).parts
        kept = []
        for name in sorted(dirs):
            if name.startswith(".") and name != ".waveroot":
                continue
            if (*rel_parts, name) == output:
                continue
            if name == "contexts" and here.name == "anchors":
                continue  # anchor sidecars, not captures
            kept.append(name)
        dirs[:] = kept
        for name in sorted(files):
            if name.endswith(".json") or name == log_file or _is_results_xml(name):
                yield here / name


RESULTS_XML: Final = "results.xml"
RESULT_XML_SUFFIX: Final = ".result.xml"  # the cocotb plugin's name for a test run under pytest


def _is_results_xml(name: str) -> bool:
    return name == RESULTS_XML or (name.endswith(RESULT_XML_SUFFIX) and len(name) > len(RESULT_XML_SUFFIX))


@dataclass(frozen=True)
class _Case:
    name: str  # classname.name, as the cocotb hook names a capture
    failed: bool
    message: str


class _NoDoctype(ET.TreeBuilder):
    """Refuses a DOCTYPE as the parser reaches it, so whatever the file's encoding
    and before any entity it declares: a results file has no use for one."""

    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise ValueError("a results file may not have a DOCTYPE")


def _cocotb_cases(raw: bytes) -> tuple[_Case, ...] | None:
    """The test cases of a cocotb results file, skipped ones left out; ``None``
    when it is not one (not readable XML, a DOCTYPE, no test case, or any test case
    without cocotb's ``sim_time_ns``)."""
    try:
        root = ET.fromstring(raw, parser=ET.XMLParser(target=_NoDoctype()))
    except (ET.ParseError, ValueError, LookupError):  # ValueError: a DOCTYPE; LookupError: an unknown encoding
        return None
    elements = list(root.iter("testcase"))
    if not elements or any(case.get("sim_time_ns") is None for case in elements):
        return None
    cases = []
    for case in elements:
        if any(child.tag == "skipped" for child in case):
            continue
        name = ".".join(filter(None, [case.get("classname"), case.get("name")]))
        if not name:
            return None
        problems = [child for child in case if child.tag in ("failure", "error")]
        message = "; ".join(filter(None, (c.get("message") or (c.text or "").strip()[:200] for c in problems)))
        cases.append(_Case(name, bool(problems), message))
    return tuple(cases)


def _test_name_of_record(rel: str) -> str:
    """A run record's test identity: where it lives, readable or not."""
    return rel.removesuffix("/" + RUN_RECORD_FILE).removesuffix(".json")


def _test_name_of_capture(data: object) -> str | None:
    if not isinstance(data, dict):
        return None
    event = data.get("failure") if "evidence_kind" in data else data
    name = event.get("test_name") if isinstance(event, dict) else None
    return name if isinstance(name, str) and name else None


def _test_name_of_log(rel: str) -> str:
    """A log run's test identity: its directory (the log's name at the root)."""
    return rel.rsplit("/", 1)[0] if "/" in rel else rel.removesuffix(".log")


def _recognized_kind(path: Path, logs: LogRuns | None = None) -> ArtifactKind | None:
    """The kind a file is by its location alone, before reading it."""
    if logs is not None and path.name == logs.log_file:
        return ArtifactKind.SIM_LOG
    if path.parent.name == "anchors":
        return ArtifactKind.ANCHOR
    if path.name == RUN_RECORD_FILE:
        return ArtifactKind.RUN_RECORD
    return None


def _unreadable(kind: ArtifactKind, path: Path, rel: str, detail: str, digest: str | None = None) -> Artifact:
    if kind is ArtifactKind.RUN_RECORD:
        name = _test_name_of_record(rel)
    elif kind is ArtifactKind.SIM_LOG:
        name = _test_name_of_log(rel)
    else:
        name = rel.removesuffix(".json")
    return Artifact(kind, path, rel, name, True, "UNREADABLE", detail, digest)


def _classify_log(path: Path, rel: str, raw: bytes, digest: str, logs: LogRuns) -> Artifact:
    name = _test_name_of_log(rel)
    if not raw.strip():  # a run that wrote nothing did not pass
        return _unreadable(ArtifactKind.SIM_LOG, path, rel, "the log is empty", digest)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        return _unreadable(ArtifactKind.SIM_LOG, path, rel, f"the log is not UTF-8: {error}", digest)
    try:
        scan = scan_log(text, LogContext(name, logs.simulator), logs.parser)
    except LogParseError as error:
        return Artifact(ArtifactKind.SIM_LOG, path, rel, name, True, "INVALID_LOG", str(error), digest)
    if scan.build_failed:
        errors = [f"line {d.line}: {d.text}" for d in scan.compile_diagnostics if d.error]
        detail = "the log shows a failed build: " + "; ".join(errors[:3]) + ("; ..." if len(errors) > 3 else "")
        return Artifact(ArtifactKind.SIM_LOG, path, rel, name, True, None, detail, digest, compile_error=True)
    if scan.matches or scan.unclassified:
        source = scan.matches[0].event.source if scan.matches else None
        return Artifact(ArtifactKind.SIM_LOG, path, rel, name, True, sha256=digest, anchor_source=source)
    return Artifact(ArtifactKind.SIM_LOG, path, rel, name, False, None,
                    "the log reports no failure, which is not evidence that the run passed",
                    digest, verdict=False)


def _classify(path: Path, rel: str, raw: bytes, digest: str, logs: LogRuns | None = None) -> Artifact | None:
    try:
        if logs is not None and path.name == logs.log_file:
            return _classify_log(path, rel, raw, digest, logs)
        return _classify_parsed(path, rel, raw, digest)
    except (RecursionError, MemoryError) as error:  # nested too deeply to parse: never a batch failure
        kind = _recognized_kind(path, logs)
        if kind is None:
            return None  # like any other .json that cannot be parsed
        return _unreadable(kind, path, rel, f"cannot be parsed: {type(error).__name__}", digest)


def _classify_parsed(path: Path, rel: str, raw: bytes, digest: str) -> Artifact | None:
    stem = rel.removesuffix(".json")
    if path.parent.name == "anchors":
        try:
            data = json.loads(raw)
        except ValueError as error:
            return _unreadable(ArtifactKind.ANCHOR, path, rel, f"not JSON: {error}", digest)
        name = _test_name_of_capture(data)
        if name is None:
            return _unreadable(ArtifactKind.ANCHOR, path, rel, "not a WaveRoot failure capture (no test_name)", digest)
        return Artifact(ArtifactKind.ANCHOR, path, rel, name, True, sha256=digest)
    try:
        data = json.loads(raw)
    except ValueError as error:
        if path.name == RUN_RECORD_FILE:
            return _unreadable(ArtifactKind.RUN_RECORD, path, rel,
                               f"{RUN_RECORD_FILE} is not JSON ({len(raw)} bytes): {error}", digest)
        return None
    if not isinstance(data, dict):
        if path.name == RUN_RECORD_FILE:
            return _unreadable(ArtifactKind.RUN_RECORD, path, rel,
                               f"{RUN_RECORD_FILE} holds a JSON {_JSON_TYPES.get(type(data), 'value')}, "
                               "not a WaveRoot run record", digest)
        return None
    if data.get("record") == RECORD_NAME:
        name = _test_name_of_record(rel)
        try:
            load_report(path)
        except (OSError, ValueError, KeyError, TypeError) as error:
            return Artifact(ArtifactKind.RUN_RECORD, path, rel, name, True, "INVALID_RECORD", str(error), digest)
        failing = data.get("status") != AnalysisStatus.PASS.value
        return Artifact(ArtifactKind.RUN_RECORD, path, rel, name, failing, sha256=digest)
    if _CAUSAL_KEYS <= data.keys():
        try:
            report = CausalReport.model_validate(data)
        except ValueError as error:
            return Artifact(ArtifactKind.CAUSAL_REPORT, path, rel, stem, True, "INVALID_REPORT", str(error), digest)
        failing = report.status is not AnalysisStatus.PASS
        return Artifact(ArtifactKind.CAUSAL_REPORT, path, rel, stem, failing, sha256=digest)
    if path.name == RUN_RECORD_FILE:  # recognized by location, so never silently ignored
        record = data.get("record")
        found = f"record {record!r}" if "record" in data else "no 'record' key"
        return _unreadable(ArtifactKind.RUN_RECORD, path, rel,
                           f"{RUN_RECORD_FILE} is not a WaveRoot run record ({found})", digest)
    return None


_JSON_TYPES: dict[type, str] = {
    list: "array", str: "string", int: "number", float: "number", bool: "boolean", type(None): "null",
}


def _read_capped(path: Path) -> bytes:
    with path.open("rb") as handle:
        return handle.read(MAX_ARTIFACT_BYTES + 1)


def discover(root: Path, logs: LogRuns | None = None) -> Discovery:
    """Scan ``root`` (an existing directory) for artifacts, in sorted path order.

    With ``logs``, a file named ``logs.log_file`` is a simulator log run,
    unless its directory holds a ``report.json``: that run record already
    speaks for the run, so the log is listed in ``ignored``.
    """
    root = root.resolve()
    artifacts: list[Artifact | tuple[Path, str, bytes, str]] = []  # a tuple: a results file, read below
    ignored: list[str] = []
    duplicates: list[tuple[str, str]] = []
    seen_files: dict[tuple[int, int], str] = {}
    seen_bytes: dict[tuple[str, str], str] = {}  # (sha256, test identity) -> path kept
    for path in _walk(root, logs.log_file if logs is not None else None):
        rel = contract_path(path.relative_to(root).as_posix())
        kind = _recognized_kind(path, logs)
        if kind is ArtifactKind.SIM_LOG and (path.parent / RUN_RECORD_FILE).is_file():
            ignored.append(rel)
            continue
        try:
            if path.is_symlink() and not path.resolve().is_relative_to(root):
                ignored.append(rel)  # a link out of the artifacts root is not followed
                continue
            stat = path.stat()
            raw = _read_capped(path)
        except (OSError, MemoryError) as error:  # one file never aborts the batch (§18.5.5)
            if kind is not None:
                detail = str(error) if isinstance(error, OSError) else f"cannot be read: {type(error).__name__}"
                artifacts.append(_unreadable(kind, path, rel, detail))
            else:
                ignored.append(rel)
            continue
        if _is_results_xml(path.name):
            file_key = (stat.st_dev, stat.st_ino)
            if stat.st_ino and file_key in seen_files:
                duplicates.append((rel, seen_files[file_key]))
            elif len(raw) <= MAX_ARTIFACT_BYTES:
                if stat.st_ino:
                    seen_files[file_key] = rel
                artifacts.append((path, rel, raw, hashlib.sha256(raw).hexdigest()))
            else:
                ignored.append(rel)
            continue
        if len(raw) > MAX_ARTIFACT_BYTES:
            if kind is not None:
                artifacts.append(_unreadable(kind, path, rel, f"larger than {MAX_ARTIFACT_BYTES} bytes; not read"))
            else:
                ignored.append(rel)
            continue
        file_key = (stat.st_dev, stat.st_ino)
        if stat.st_ino and file_key in seen_files:
            duplicates.append((rel, seen_files[file_key]))
            continue
        digest = hashlib.sha256(raw).hexdigest()
        artifact = _classify(path, rel, raw, digest, logs)
        if artifact is None:
            ignored.append(rel)
            continue
        content_key = (digest, artifact.test_name)
        if raw and content_key in seen_bytes:
            duplicates.append((rel, seen_bytes[content_key]))
            continue
        if stat.st_ino:
            seen_files[file_key] = rel
        if raw:
            seen_bytes[content_key] = rel
        artifacts.append(artifact)
    return Discovery(root, _with_cocotb_results(artifacts, ignored, duplicates), tuple(ignored), tuple(duplicates))


def _with_cocotb_results(
    found: list[Artifact | tuple[Path, str, bytes, str]], ignored: list[str], duplicates: list[tuple[str, str]],
) -> tuple[Artifact, ...]:
    """Expand each results file, in its place, into its test cases (see the
    module docstring). Needs every capture first: a failing case is already
    its test's capture when one exists."""
    captured = {a.test_name for a in found if isinstance(a, Artifact) and a.kind is ArtifactKind.ANCHOR}
    passed: dict[str, str] = {}  # test -> the results file that first showed it passing
    failed: set[tuple[str, str]] = set()  # (test, results file): one member each
    out: list[Artifact] = []
    for item in found:
        if isinstance(item, Artifact):
            out.append(item)
            continue
        path, rel, raw, digest = item
        cases = _cocotb_cases(raw)
        if cases is None:
            ignored.append(rel)
            continue
        for case in cases:
            if not case.failed:
                if case.name in passed:
                    duplicates.append((f"{rel}#{case.name}", f"{passed[case.name]}#{case.name}"))
                    continue
                passed[case.name] = rel
                out.append(Artifact(ArtifactKind.COCOTB_RESULT, path, rel, case.name, False, sha256=digest))
            elif case.name not in captured and (case.name, rel) not in failed:
                failed.add((case.name, rel))
                detail = f"cocotb reports {case.name} failed" + (f": {case.message}" if case.message else "")
                out.append(Artifact(ArtifactKind.COCOTB_RESULT, path, rel, case.name, True, None, detail, digest))
    return tuple(out)
