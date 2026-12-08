"""History of cluster runs, drift classification, and saved reports (spec §18.4).

``HistoryStore`` keeps ``.waveroot/history.db`` (stdlib ``sqlite3``, WAL mode,
busy timeout). Per spec §18.4.4 it holds **no RTL files, waveforms or logs**:

* ``runs``: run id, branch, commit, time, cluster schema version, scanned count;
* ``signatures``: per ``(cluster_schema_version, signature_id)`` the kind, the
  latest ``human_label`` and the full ``RootCauseSignature`` JSON (its identity
  plus the latest line numbers), or no JSON under ``history_without_source``.
  Loading a row re-validates it, which recomputes the id and rejects a
  mismatch;
* ``occurrences``: how many failing artifacts carried each exact signature id
  in each run;
* ``outcomes``: each scanned test of each run, passing or failing (and with
  which signature), so that "absent" can be told apart from "passed".

Drift rules (spec §18.4.3, proposed here). Only earlier runs of the **same
branch and cluster schema version** count. The window is the last
``lookback_runs`` of them; the previous run is the newest. A cluster's ids are
its own signature id plus its merged ones.

* ``new``: none of the cluster's ids occurred in the window.
* ``persistent``: an id occurred in the previous run; or it occurred earlier
  in the window and no later run **cleared** it.
* ``flaky``: an id occurred earlier in the window, not in the previous run,
  and some run after that occurrence cleared it.
* ``resolved`` (listed in ``ClusterReport.resolved``, never a cluster): an id
  that occurred in the previous run, occurs in no current cluster, and the
  current run clears it.

A run **clears** an id when every test that failed with it at its occurrence
was scanned in that run and passed, and none of those tests failed. A test
that was not run (a shorter regression, a dead shard) clears nothing: a
signature that is merely missing stays in history without being reported
resolved. Aborted runs are never recorded (a run is recorded in the same
transaction that classifies it, after the report is built), so they cannot
create gaps. ``first_seen_commit`` is the commit of the earliest stored
occurrence on the branch (this run's commit for ``new``).

Classification and recording happen in one ``BEGIN IMMEDIATE`` transaction,
so two concurrent ``waveroot cluster --db`` runs serialize instead of both
reading the same "previous run".

``save_report``/``load_latest`` keep ``ClusterReport`` files beside the
database: ``<dir>/<run_id>.json`` and a per-branch ``latest`` pointer, each
written to a temporary file and moved into place with ``os.replace``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import quote

from src.cluster.contracts import (
    CLUSTER_SCHEMA_VERSION,
    ClusterReport,
    DriftStatus,
    FailureCluster,
    ResolvedSignature,
    RootCauseSignature,
    SignatureKind,
)
from src.cluster.options import DEFAULT_LOOKBACK_RUNS, HistoryStoreError

STORE_VERSION: Final = 1
BUSY_TIMEOUT_MS: Final = 30_000

__all__ = [
    "BUSY_TIMEOUT_MS",
    "STORE_VERSION",
    "DriftResult",
    "HistoryStore",
    "TestOutcome",
    "load_latest",
    "save_report",
]

_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL UNIQUE,
    branch TEXT NOT NULL,
    commit_sha TEXT,
    created_at_utc TEXT NOT NULL,
    cluster_schema_version INTEGER NOT NULL,
    scanned INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS signatures (
    cluster_schema_version INTEGER NOT NULL,
    signature_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    human_label TEXT NOT NULL,
    signature_json TEXT,
    PRIMARY KEY (cluster_schema_version, signature_id)
);
CREATE TABLE IF NOT EXISTS occurrences (
    seq INTEGER NOT NULL REFERENCES runs (seq),
    signature_id TEXT NOT NULL,
    failures INTEGER NOT NULL,
    PRIMARY KEY (seq, signature_id)
);
CREATE TABLE IF NOT EXISTS outcomes (
    seq INTEGER NOT NULL REFERENCES runs (seq),
    test_name TEXT NOT NULL,
    signature_id TEXT
);
CREATE INDEX IF NOT EXISTS outcomes_by_run ON outcomes (seq, test_name);
CREATE INDEX IF NOT EXISTS runs_by_branch ON runs (branch, cluster_schema_version, seq);
"""


@dataclass(frozen=True)
class TestOutcome:
    """One scanned test of the current run: ``signature_id`` is ``None`` when it passed."""

    test_name: str
    signature_id: str | None


@dataclass(frozen=True)
class DriftResult:
    clusters: tuple[FailureCluster, ...]
    resolved: tuple[ResolvedSignature, ...]


@dataclass(frozen=True)
class _Run:
    seq: int
    commit_sha: str | None


def _branch_key(branch: str | None) -> str:
    return branch or ""


class HistoryStore:
    """One open history database. Use :meth:`open` as a context manager."""

    def __init__(self, connection: sqlite3.Connection, *, without_source: bool) -> None:
        self._db = connection
        self.without_source = without_source

    @classmethod
    @contextmanager
    def open(cls, path: Path, *, without_source: bool = False) -> Iterator[HistoryStore]:
        """Open (creating if needed) the database at ``path``.

        Raises ``HistoryStoreError`` when the file is not a WaveRoot history
        database of a version this code reads, or was created with the other
        ``history_without_source`` setting (spec §18.4.4: modes never mix).
        """
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
        except (OSError, sqlite3.Error) as error:
            raise HistoryStoreError(f"cannot open history database {path}: {error}") from None
        try:
            try:
                connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA foreign_keys = ON")
                connection.execute("BEGIN IMMEDIATE")
                for statement in filter(str.strip, _SCHEMA.split(";")):
                    connection.execute(statement)
                meta = dict(connection.execute("SELECT key, value FROM meta").fetchall())
                mode = "1" if without_source else "0"
                if not meta:
                    connection.executemany(
                        "INSERT INTO meta (key, value) VALUES (?, ?)",
                        [("store_version", str(STORE_VERSION)), ("history_without_source", mode)],
                    )
                connection.execute("COMMIT")
            except sqlite3.Error as error:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise HistoryStoreError(f"{path} is not a usable WaveRoot history database: {error}") from None
            if meta and meta.get("store_version") != str(STORE_VERSION):
                raise HistoryStoreError(
                    f"{path} has history store version {meta.get('store_version')!r}; this code reads {STORE_VERSION}"
                )
            if meta and meta.get("history_without_source") != mode:
                stored = "without" if meta.get("history_without_source") == "1" else "with"
                raise HistoryStoreError(
                    f"{path} keeps history {stored} source text; a run with the other setting would mix modes "
                    "(spec §18.4.4). Use the same --history-without-source setting, or another database."
                )
            yield cls(connection, without_source=without_source)
        finally:
            connection.close()

    # -- reading -----------------------------------------------------------

    def _window(self, branch: str, lookback: int) -> list[_Run]:
        rows = self._db.execute(
            "SELECT seq, commit_sha FROM runs WHERE branch = ? AND cluster_schema_version = ? "
            "ORDER BY seq DESC LIMIT ?",
            (branch, CLUSTER_SCHEMA_VERSION, lookback),
        ).fetchall()
        return [_Run(seq, sha) for seq, sha in rows]

    def _occurrences(self, seqs: Sequence[int]) -> dict[int, dict[str, int]]:
        found: dict[int, dict[str, int]] = {seq: {} for seq in seqs}
        if not seqs:
            return found
        marks = ",".join("?" * len(seqs))
        for seq, sid, failures in self._db.execute(
            f"SELECT seq, signature_id, failures FROM occurrences WHERE seq IN ({marks})", tuple(seqs)
        ):
            found[seq][sid] = failures
        return found

    def _outcomes(self, seq: int) -> list[TestOutcome]:
        return [
            TestOutcome(name, sid)
            for name, sid in self._db.execute(
                "SELECT test_name, signature_id FROM outcomes WHERE seq = ?", (seq,)
            )
        ]

    def _first_seen(self, branch: str, ids: Iterable[str]) -> str | None:
        ids = list(ids)
        marks = ",".join("?" * len(ids))
        row = self._db.execute(
            f"SELECT r.commit_sha FROM occurrences o JOIN runs r ON r.seq = o.seq "
            f"WHERE r.branch = ? AND r.cluster_schema_version = ? AND o.signature_id IN ({marks}) "
            "ORDER BY r.seq LIMIT 1",
            (branch, CLUSTER_SCHEMA_VERSION, *ids),
        ).fetchone()
        return None if row is None else row[0]

    def _signature(self, signature_id: str) -> tuple[SignatureKind, str, RootCauseSignature | None]:
        row = self._db.execute(
            "SELECT kind, human_label, signature_json FROM signatures "
            "WHERE cluster_schema_version = ? AND signature_id = ?",
            (CLUSTER_SCHEMA_VERSION, signature_id),
        ).fetchone()
        if row is None:
            raise HistoryStoreError(f"history has an occurrence of {signature_id} but no signature row")
        kind, label, text = row
        signature = None
        if text is not None:
            try:
                signature = RootCauseSignature.model_validate_json(text)
            except ValueError as error:
                raise HistoryStoreError(f"stored signature {signature_id} does not validate: {error}") from None
            if signature.signature_id != signature_id:
                raise HistoryStoreError(f"stored signature row {signature_id} holds {signature.signature_id}")
        try:
            return SignatureKind(kind), label, signature
        except ValueError:
            raise HistoryStoreError(f"stored signature {signature_id} has unknown kind {kind!r}") from None

    # -- drift -------------------------------------------------------------

    @staticmethod
    def _clears(ids: set[str], before: Sequence[TestOutcome], after: Sequence[TestOutcome]) -> bool:
        """Whether ``after`` clears ``ids``: every test that failed with them in
        ``before`` was scanned in ``after``, passed, and did not also fail."""
        hit = {o.test_name for o in before if o.signature_id in ids}
        if not hit:
            return False
        passed = {o.test_name for o in after if o.signature_id is None}
        failed = {o.test_name for o in after if o.signature_id is not None}
        return hit <= passed and not (hit & failed)

    def classify_drift(
        self,
        clusters: Sequence[FailureCluster],
        outcomes: Sequence[TestOutcome],
        *,
        branch: str | None,
        commit_sha: str | None,
        lookback_runs: int = DEFAULT_LOOKBACK_RUNS,
    ) -> DriftResult:
        """Drift for ``clusters`` and the resolved list, against stored history only.

        ``outcomes`` are the current run's scanned tests. Nothing is written.
        """
        key = _branch_key(branch)
        try:
            window = self._window(key, lookback_runs)
            occurrences = self._occurrences([r.seq for r in window])
            outcome_cache: dict[int, list[TestOutcome]] = {}

            def outcomes_of(seq: int) -> list[TestOutcome]:
                if seq not in outcome_cache:
                    outcome_cache[seq] = self._outcomes(seq)
                return outcome_cache[seq]

            labelled: list[FailureCluster] = []
            current_ids: set[str] = set()
            for cluster in clusters:
                ids = {cluster.signature.signature_id, *cluster.merged_signature_ids}
                current_ids |= ids
                seen = [r for r in window if ids & occurrences[r.seq].keys()]
                if not seen:
                    status, first = DriftStatus.NEW, commit_sha
                else:
                    if seen[0] is window[0]:
                        status = DriftStatus.PERSISTENT
                    else:
                        latest = seen[0]
                        later = [r for r in window if r.seq > latest.seq]
                        cleared = any(
                            self._clears(ids, outcomes_of(latest.seq), outcomes_of(r.seq)) for r in later
                        )
                        status = DriftStatus.FLAKY if cleared else DriftStatus.PERSISTENT
                    first = self._first_seen(key, ids)
                labelled.append(
                    FailureCluster.model_validate(
                        {**dict(cluster), "drift_status": status, "first_seen_commit": first}
                    )
                )

            resolved: list[ResolvedSignature] = []
            if window:
                previous = window[0]
                for sid, failures in sorted(occurrences[previous.seq].items()):
                    if sid in current_ids:
                        continue
                    if not self._clears({sid}, outcomes_of(previous.seq), outcomes):
                        continue
                    kind, label, signature = self._signature(sid)
                    resolved.append(
                        ResolvedSignature(
                            signature_id=sid,
                            kind=kind,
                            human_label=label if signature is None else signature.human_label,
                            signature=signature,
                            last_seen_commit=previous.commit_sha,
                            last_blast_radius=failures,
                        )
                    )
        except sqlite3.Error as error:
            raise HistoryStoreError(f"cannot read history: {error}") from None
        return DriftResult(tuple(labelled), tuple(resolved))

    # -- writing -----------------------------------------------------------

    def _record(
        self,
        *,
        run_id: str,
        branch: str,
        commit_sha: str | None,
        created_at_utc: str,
        scanned: int,
        signatures: Iterable[RootCauseSignature],
        outcomes: Sequence[TestOutcome],
    ) -> None:
        cursor = self._db.execute(
            "INSERT INTO runs (run_id, branch, commit_sha, created_at_utc, cluster_schema_version, scanned) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, branch, commit_sha, created_at_utc, CLUSTER_SCHEMA_VERSION, scanned),
        )
        seq = cursor.lastrowid
        for signature in signatures:
            text = None if self.without_source else signature.model_dump_json()
            self._db.execute(
                "INSERT INTO signatures (cluster_schema_version, signature_id, kind, human_label, signature_json) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (cluster_schema_version, signature_id) DO UPDATE SET "
                "kind = excluded.kind, human_label = excluded.human_label, signature_json = excluded.signature_json",
                (CLUSTER_SCHEMA_VERSION, signature.signature_id, signature.kind.value, signature.human_label, text),
            )
        counts = Counter(o.signature_id for o in outcomes if o.signature_id is not None)
        self._db.executemany(
            "INSERT INTO occurrences (seq, signature_id, failures) VALUES (?, ?, ?)",
            [(seq, sid, n) for sid, n in sorted(counts.items())],
        )
        self._db.executemany(
            "INSERT INTO outcomes (seq, test_name, signature_id) VALUES (?, ?, ?)",
            [(seq, o.test_name, o.signature_id) for o in outcomes],
        )

    def classify_and_record(
        self,
        clusters: Sequence[FailureCluster],
        outcomes: Sequence[TestOutcome],
        signatures: Mapping[str, RootCauseSignature],
        *,
        run_id: str,
        branch: str | None,
        commit_sha: str | None,
        created_at_utc: str,
        scanned: int,
        lookback_runs: int = DEFAULT_LOOKBACK_RUNS,
    ) -> DriftResult:
        """Classify against history, then record this run, in one transaction.

        ``signatures`` maps every failing outcome's signature id to its
        signature. Raises ``HistoryStoreError`` (and records nothing) on any
        database error or a duplicate ``run_id``.
        """
        missing = {o.signature_id for o in outcomes if o.signature_id is not None} - signatures.keys()
        if missing:
            raise ValueError(f"outcomes name signatures that were not given: {sorted(missing)}")
        try:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                result = self.classify_drift(
                    clusters, outcomes, branch=branch, commit_sha=commit_sha, lookback_runs=lookback_runs
                )
                self._record(
                    run_id=run_id,
                    branch=_branch_key(branch),
                    commit_sha=commit_sha,
                    created_at_utc=created_at_utc,
                    scanned=scanned,
                    signatures=[signatures[sid] for sid in sorted(signatures)],
                    outcomes=outcomes,
                )
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")
        except sqlite3.IntegrityError as error:
            raise HistoryStoreError(f"cannot record run {run_id}: {error}") from None
        except sqlite3.Error as error:
            raise HistoryStoreError(f"cannot record run {run_id}: {error}") from None
        return result

    def run_count(self, branch: str | None = None) -> int:
        row = self._db.execute("SELECT COUNT(*) FROM runs WHERE branch = ?", (_branch_key(branch),)).fetchone()
        return int(row[0])


# --------------------------------------------------------------------------
# Saved reports
# --------------------------------------------------------------------------


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _latest_name(branch: str | None) -> str:
    return "latest.json" if not branch else f"latest-{quote(branch, safe='')}.json"


def save_report(report: ClusterReport, directory: Path) -> Path:
    """Write ``<directory>/<run_id>.json`` and point the report's branch's ``latest`` at it."""
    path = directory / f"{report.run_id}.json"
    _atomic_write(path, report.model_dump_json(indent=2) + "\n")
    pointer = {"branch": report.branch, "run_id": report.run_id}
    _atomic_write(directory / _latest_name(report.branch), json.dumps(pointer, sort_keys=True) + "\n")
    return path


def load_latest(directory: Path, branch: str | None = None) -> ClusterReport | None:
    """The latest saved report for ``branch``, or ``None`` when there is none.

    Raises ``ValueError`` when the pointer or the report it names is invalid.
    """
    pointer_path = directory / _latest_name(branch)
    try:
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    run_id = pointer.get("run_id") if isinstance(pointer, dict) else None
    if not isinstance(run_id, str) or "/" in run_id or "\\" in run_id or run_id in ("", ".", ".."):
        raise ValueError(f"{pointer_path} does not name a run")
    return ClusterReport.model_validate_json((directory / f"{run_id}.json").read_text(encoding="utf-8"))
