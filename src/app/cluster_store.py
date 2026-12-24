"""Where ``waveroot cluster`` saves its reports, and where ``serve`` reads them.

Layout agreed with Dev 2 (#94). This module owns the report files; Part 2's
``history.db`` in the same state directory keeps only lightweight history
(spec §18.4.4). Every storage decision is in this module::

    <state dir>/clusters/<run_id>.json             one ClusterReport per run, as written
    <state dir>/clusters/latest-<branch>.json      the latest run of one branch
    <state dir>/clusters/latest.json               the latest run recorded without a branch

``<branch>`` is the report's ``branch``, URL-quoted with no safe characters, so
``feature/x`` is ``latest-feature%2Fx.json``. Each branch keeps its own latest,
so a feature-branch run never replaces main's. A pointer holds
``{"store_version", "branch", "run_id", "created_at_utc", "artifacts_root"}``.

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
from urllib.parse import quote, unquote
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from src.cluster.contracts import ClusterReport
from src.private_output import protect_state_dir

DEFAULT_STATE_DIR: Final = Path(".waveroot")
STORE_VERSION: Final = 1
LATEST: Final = "latest.json"
LATEST_PREFIX: Final = "latest-"
MAX_REPORT_BYTES: Final = 32 * 1024 * 1024
MAX_NAME_BYTES: Final = 200  # well under the 255-byte file-name limit of common file systems
_POINTER_FIELDS: Final = frozenset({"store_version", "branch", "run_id", "created_at_utc", "artifacts_root"})

__all__ = [
    "DEFAULT_STATE_DIR",
    "MAX_REPORT_BYTES",
    "BranchHead",
    "ClusterStoreError",
    "StoredRun",
    "cluster_dir",
    "list_branches",
    "load_latest",
    "pointer_file",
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


@dataclass(frozen=True)
class BranchHead:
    """One branch's latest run, as its pointer records it (no report is read)."""

    branch: str | None  # None: runs recorded without a branch
    run_id: str
    created_at_utc: str


def cluster_dir(state_dir: Path) -> Path:
    return state_dir / "clusters"


def report_file(state_dir: Path, run_id: str) -> Path:
    """The report's file. ``run_id`` is an Identifier (``[A-Za-z0-9_.:-]+``);
    ids that cannot be a portable file name, or that could be read as a
    pointer, are refused, not rewritten."""
    if (
        run_id.startswith(".")
        or ":" in run_id
        or run_id == LATEST.removesuffix(".json")
        or run_id.startswith(LATEST_PREFIX)
        or len(run_id.encode()) > MAX_NAME_BYTES
    ):
        raise ClusterStoreError(
            f"run id {run_id!r} cannot name a stored report "
            f"(no leading '.', no ':', not 'latest' or 'latest-...', at most {MAX_NAME_BYTES} bytes)"
        )
    return cluster_dir(state_dir) / f"{run_id}.json"


def pointer_file(state_dir: Path, branch: str | None) -> Path:
    """The latest-run pointer of ``branch`` (None: runs without a branch)."""
    if branch is None:
        return cluster_dir(state_dir) / LATEST
    name = f"{LATEST_PREFIX}{quote(branch, safe='')}.json"
    if not branch or len(name.encode()) > MAX_NAME_BYTES:
        raise ClusterStoreError(f"branch {branch!r} cannot name a pointer file (empty, or too long once quoted)")
    return cluster_dir(state_dir) / name


def _branch_of(name: str) -> str | None:
    """Inverse of ``pointer_file``'s naming; raises for anything else."""
    if name == LATEST:
        return None
    if not (name.startswith(LATEST_PREFIX) and name.endswith(".json")):
        raise ValueError(name)
    branch = unquote(name[len(LATEST_PREFIX):-len(".json")], errors="strict")
    if not branch or f"{LATEST_PREFIX}{quote(branch, safe='')}.json" != name:
        raise ValueError(name)  # only the canonical spelling names a branch
    return branch


def _write_atomic(path: Path, data: bytes) -> None:
    protect_state_dir(path.parent)  # a .waveroot/ gets mode 0700 and a `*` .gitignore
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
    """Store ``report`` and make it the latest of its branch. Returns the report's path."""
    target = report_file(state_dir, report.run_id)
    pointer_path = pointer_file(state_dir, report.branch)
    root = artifacts_root.resolve(strict=True)
    pointer = {
        "store_version": STORE_VERSION, "branch": report.branch, "run_id": report.run_id,
        "created_at_utc": report.created_at_utc, "artifacts_root": str(root),
    }
    try:
        _write_atomic(target, (report.model_dump_json(indent=2) + "\n").encode())
        _write_atomic(pointer_path, (json.dumps(pointer, indent=2) + "\n").encode())
    except OSError as error:
        raise ClusterStoreError(f"cannot write the cluster store: {error}") from None
    return target


def _read_limited(path: Path) -> bytes:
    with path.open("rb") as handle:
        data = handle.read(MAX_REPORT_BYTES + 1)
    if len(data) > MAX_REPORT_BYTES:
        raise ClusterStoreError(f"{path.name} is larger than {MAX_REPORT_BYTES} bytes")
    return data


def _read_pointer(path: Path) -> dict[str, str | None]:
    """A pointer's fields, checked against its file name. Raises ClusterStoreError
    (FileNotFoundError passes through)."""
    try:
        expected_branch = _branch_of(path.name)
    except ValueError:
        raise ClusterStoreError(f"{path.name} is not a pointer file name") from None
    try:
        data = _read_limited(path)
    except FileNotFoundError:
        raise
    except OSError as error:
        raise ClusterStoreError(f"cannot read {path.name}: {error.strerror}") from None
    try:
        pointer = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        raise ClusterStoreError(f"{path.name} is not valid JSON") from None
    if (
        not isinstance(pointer, dict)
        or set(pointer) != _POINTER_FIELDS
        or pointer["store_version"] != STORE_VERSION
        or not all(isinstance(pointer[k], str) for k in ("run_id", "created_at_utc", "artifacts_root"))
        or not Path(pointer["artifacts_root"]).is_absolute()
    ):
        raise ClusterStoreError(f"{path.name} does not have store version {STORE_VERSION}'s fields")
    if pointer["branch"] != expected_branch:
        raise ClusterStoreError(f"{path.name} names branch {pointer['branch']!r}")
    return {k: pointer[k] for k in ("branch", "run_id", "created_at_utc", "artifacts_root")}


def list_branches(state_dir: Path) -> list[BranchHead]:
    """Every branch with a stored latest run, runs without a branch first, then by name.

    A damaged pointer raises ClusterStoreError rather than disappear from the list.
    """
    directory = cluster_dir(state_dir)
    try:
        names = sorted(p.name for p in directory.iterdir() if p.name == LATEST or p.name.startswith(LATEST_PREFIX))
    except FileNotFoundError:
        return []
    except OSError as error:
        raise ClusterStoreError(f"cannot list the cluster store: {error.strerror}") from None
    heads = []
    for name in names:
        try:
            pointer = _read_pointer(directory / name)
        except FileNotFoundError:
            continue  # removed while listing
        heads.append(BranchHead(pointer["branch"], str(pointer["run_id"]), str(pointer["created_at_utc"])))
    return sorted(heads, key=lambda h: (h.branch is not None, h.branch or ""))


def load_latest(state_dir: Path, branch: str | None = None) -> StoredRun | None:
    """The latest stored run of ``branch`` (None: runs without a branch), or
    None when that branch has none.

    Raises ClusterStoreError when the pointer or the report it names is
    missing, malformed, or fails the ClusterReport contract.
    """
    try:
        pointer = _read_pointer(pointer_file(state_dir, branch))
    except FileNotFoundError:
        return None
    run_id = str(pointer["run_id"])
    path = report_file(state_dir, run_id)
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
    if report.run_id != run_id or report.branch != branch:
        raise ClusterStoreError(f"{path.name} holds run {report.run_id!r} of branch {report.branch!r}, "
                                f"not what its pointer names")
    return StoredRun(report, raw, Path(str(pointer["artifacts_root"])))
