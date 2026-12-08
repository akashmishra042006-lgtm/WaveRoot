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

What counts, and what does not:

* Every recognized artifact is **scanned** (``ClusterReport.scanned_artifacts``),
  passing ones included, so "0 of 240 failed" differs from "nothing found".
* A file that is recognizably an artifact but cannot be read (a 0-byte or
  truncated ``report.json``, a run record that fails validation, a capture that
  is not valid JSON) is a **failing** artifact with a ``problem``. It becomes a
  fallback-bucket member and never aborts the batch (spec §18.5.5), because a
  broken artifact is not evidence that its run passed.
* Any other JSON (manifests, goldens, ``expected_clusters.json``) is ignored
  and listed in ``Discovery.ignored``.
* The batch runner's own outputs under ``.waveroot/cluster/`` and every other
  hidden directory except ``.waveroot`` are skipped.

Duplicates are removed deterministically: a symlink or hard link to a file
already seen, or a byte-identical copy, keeps only the first path in sorted
order and is listed in ``Discovery.duplicates``.

Paths are POSIX and relative to ``root``. A ``:`` or ``\\`` in a file name,
which the cluster contract's paths cannot hold, is percent-encoded
(``%3A``/``%5C``, and ``%`` itself as ``%25``) instead of dropping the artifact.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final, cast

from src.app.service import RECORD_NAME, load_report
from src.contracts import AnalysisStatus, CausalReport

OUTPUT_DIR: Final = ".waveroot/cluster"
RUN_RECORD_FILE: Final = "report.json"
_CAUSAL_KEYS: Final = frozenset({"schema_version", "status", "provenance", "suspects", "nodes"})

__all__ = [
    "OUTPUT_DIR",
    "Artifact",
    "ArtifactKind",
    "Discovery",
    "contract_path",
    "discover",
]


class ArtifactKind(StrEnum):
    RUN_RECORD = "run_record"
    CAUSAL_REPORT = "causal_report"
    ANCHOR = "anchor"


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
        return tuple(a for a in self.artifacts if not a.failing)


def contract_path(rel_posix: str) -> str:
    """``rel_posix`` with the characters the contract's paths reject percent-encoded."""
    return rel_posix.replace("%", "%25").replace(":", "%3A").replace("\\", "%5C")


def _walk(root: Path) -> Iterator[Path]:
    output = tuple(OUTPUT_DIR.split("/"))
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
            if name.endswith(".json"):
                yield here / name


def _test_name_of_record(data: Mapping[str, object], rel: str) -> str:
    parts = [data.get("case_id"), data.get("schedule"), data.get("variant")]
    if all(isinstance(p, str) and p for p in parts):
        return "/".join(cast(list[str], parts))
    return rel.removesuffix("/" + RUN_RECORD_FILE).removesuffix(".json")


def _test_name_of_capture(data: object) -> str | None:
    if not isinstance(data, dict):
        return None
    event = data.get("failure") if "evidence_kind" in data else data
    name = event.get("test_name") if isinstance(event, dict) else None
    return name if isinstance(name, str) and name else None


def _classify(path: Path, rel: str, raw: bytes) -> Artifact | None:
    stem = rel.removesuffix(".json")
    if path.parent.name == "anchors":
        try:
            data = json.loads(raw)
        except ValueError as error:
            return Artifact(ArtifactKind.ANCHOR, path, rel, stem, True, "UNREADABLE", f"not JSON: {error}")
        name = _test_name_of_capture(data)
        if name is None:
            return Artifact(ArtifactKind.ANCHOR, path, rel, stem, True, "UNREADABLE",
                            "not a WaveRoot failure capture (no test_name)")
        return Artifact(ArtifactKind.ANCHOR, path, rel, name, True)
    try:
        data = json.loads(raw)
    except ValueError as error:
        if path.name == RUN_RECORD_FILE:
            name = rel.removesuffix("/" + RUN_RECORD_FILE).removesuffix(".json")
            return Artifact(ArtifactKind.RUN_RECORD, path, rel, name, True, "UNREADABLE",
                            f"{RUN_RECORD_FILE} is not JSON ({len(raw)} bytes): {error}")
        return None
    if not isinstance(data, dict):
        return None
    if data.get("record") == RECORD_NAME:
        name = _test_name_of_record(data, rel)
        try:
            load_report(path)
        except (OSError, ValueError, KeyError, TypeError) as error:
            return Artifact(ArtifactKind.RUN_RECORD, path, rel, name, True, "INVALID_RECORD", str(error))
        return Artifact(ArtifactKind.RUN_RECORD, path, rel, name, data.get("status") != AnalysisStatus.PASS.value)
    if _CAUSAL_KEYS <= data.keys():
        try:
            report = CausalReport.model_validate(data)
        except ValueError as error:
            return Artifact(ArtifactKind.CAUSAL_REPORT, path, rel, stem, True, "INVALID_REPORT", str(error))
        return Artifact(ArtifactKind.CAUSAL_REPORT, path, rel, stem, report.status is not AnalysisStatus.PASS)
    return None


def discover(root: Path) -> Discovery:
    """Scan ``root`` (an existing directory) for artifacts, in sorted path order."""
    root = root.resolve()
    artifacts: list[Artifact] = []
    ignored: list[str] = []
    duplicates: list[tuple[str, str]] = []
    seen_files: dict[tuple[int, int], str] = {}
    seen_bytes: dict[str, str] = {}
    for path in _walk(root):
        rel = contract_path(path.relative_to(root).as_posix())
        try:
            stat = path.stat()
            raw = path.read_bytes()
        except OSError as error:
            if path.name == RUN_RECORD_FILE or path.parent.name == "anchors":
                kind = ArtifactKind.ANCHOR if path.parent.name == "anchors" else ArtifactKind.RUN_RECORD
                artifacts.append(Artifact(kind, path, rel, rel.removesuffix(".json"), True, "UNREADABLE", str(error)))
            else:
                ignored.append(rel)
            continue
        file_key = (stat.st_dev, stat.st_ino)
        if stat.st_ino and file_key in seen_files:
            duplicates.append((rel, seen_files[file_key]))
            continue
        digest = hashlib.sha256(raw).hexdigest()
        artifact = _classify(path, rel, raw)
        if artifact is None:
            ignored.append(rel)
            continue
        if raw and digest in seen_bytes:
            duplicates.append((rel, seen_bytes[digest]))
            continue
        if stat.st_ino:
            seen_files[file_key] = rel
        if raw:
            seen_bytes[digest] = rel
        artifacts.append(artifact)
    return Discovery(root, tuple(artifacts), tuple(ignored), tuple(duplicates))
