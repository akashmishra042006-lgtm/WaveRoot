"""Where ``waveroot cluster`` saves its reports, and where ``serve`` reads them.

PROPOSED LAYOUT, pending Dev 2's confirmation (Phase 3 Part 2 owns the history
store). Every storage decision is in this module, so a different layout
changes only this file and its tests::

    <state dir>/clusters/<run_id>.json   one ClusterReport per run, as written
    <state dir>/clusters/latest.json     {"store_version", "run_id", "artifacts_root"}

The state directory defaults to ``.waveroot`` in the working directory.
``artifacts_root`` is the absolute directory the run's relative artifact paths
(``representative_report_path``) resolve against; it stays on this machine
and is never served.

Writes go to a temporary file in the same directory and are then renamed, so
a reader sees the old or the new file, never half of one. The report is
written before the pointer.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from src.cluster.contracts import ClusterReport

DEFAULT_STATE_DIR: Final = Path(".waveroot")
STORE_VERSION: Final = 1
LATEST: Final = "latest.json"
MAX_REPORT_BYTES: Final = 32 * 1024 * 1024

__all__ = [
    "DEFAULT_STATE_DIR",
    "MAX_REPORT_BYTES",
    "ClusterStoreError",
    "StoredRun",
    "cluster_dir",
    "load_latest",
    "report_file",
    "save_cluster_report",
]


class ClusterStoreError(Exception):
    """The store cannot be written, or what it holds cannot be used."""


@dataclass(frozen=True)
class StoredRun:
    report: ClusterReport
    raw: bytes  # the file exactly as stored
    artifacts_root: Path


def cluster_dir(state_dir: Path) -> Path:
    return state_dir / "clusters"


def report_file(state_dir: Path, run_id: str) -> Path:
    """The report's file. ``run_id`` is an Identifier (``[A-Za-z0-9_.:-]+``);
    ids that cannot be a portable file name are refused, not rewritten."""
    if run_id.startswith(".") or ":" in run_id or run_id == LATEST.removesuffix(".json"):
        raise ClusterStoreError(
            f"run id {run_id!r} cannot name a stored report (no leading '.', no ':', not 'latest')"
        )
    return cluster_dir(state_dir) / f"{run_id}.json"


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def save_cluster_report(state_dir: Path, report: ClusterReport, artifacts_root: Path) -> Path:
    """Store ``report`` and make it the latest. Returns the report's path."""
    target = report_file(state_dir, report.run_id)
    root = artifacts_root.resolve(strict=True)
    try:
        _write_atomic(target, (report.model_dump_json(indent=2) + "\n").encode())
        pointer = {"store_version": STORE_VERSION, "run_id": report.run_id, "artifacts_root": str(root)}
        _write_atomic(cluster_dir(state_dir) / LATEST, (json.dumps(pointer, indent=2) + "\n").encode())
    except OSError as error:
        raise ClusterStoreError(f"cannot write the cluster store: {error}") from None
    return target


def _read_limited(path: Path) -> bytes:
    with path.open("rb") as handle:
        data = handle.read(MAX_REPORT_BYTES + 1)
    if len(data) > MAX_REPORT_BYTES:
        raise ClusterStoreError(f"{path.name} is larger than {MAX_REPORT_BYTES} bytes")
    return data


def load_latest(state_dir: Path) -> StoredRun | None:
    """The latest stored run, or None when nothing has been stored.

    Raises ClusterStoreError when the pointer or the report it names is
    missing, malformed, or fails the ClusterReport contract.
    """
    pointer_path = cluster_dir(state_dir) / LATEST
    try:
        pointer_bytes = _read_limited(pointer_path)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ClusterStoreError(f"cannot read {LATEST}: {error.strerror}") from None
    try:
        pointer = json.loads(pointer_bytes)
    except (ValueError, UnicodeDecodeError):
        raise ClusterStoreError(f"{LATEST} is not valid JSON") from None
    if (
        not isinstance(pointer, dict)
        or set(pointer) != {"store_version", "run_id", "artifacts_root"}
        or pointer["store_version"] != STORE_VERSION
        or not isinstance(pointer["run_id"], str)
        or not isinstance(pointer["artifacts_root"], str)
        or not Path(pointer["artifacts_root"]).is_absolute()
    ):
        raise ClusterStoreError(f"{LATEST} does not have store version {STORE_VERSION}'s fields")
    path = report_file(state_dir, pointer["run_id"])
    try:
        raw = _read_limited(path)
    except OSError as error:
        raise ClusterStoreError(f"cannot read the latest report {path.name}: {error.strerror}") from None
    try:
        report = ClusterReport.model_validate_json(raw)
    except ValidationError as error:
        raise ClusterStoreError(
            f"the latest report {path.name} fails the ClusterReport contract ({error.error_count()} error(s))"
        ) from None
    if report.run_id != pointer["run_id"]:
        raise ClusterStoreError(f"{path.name} holds run {report.run_id!r}, not {pointer['run_id']!r}")
    return StoredRun(report, raw, Path(pointer["artifacts_root"]))
