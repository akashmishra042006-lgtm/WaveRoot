"""History of cluster runs, drift classification, and saved reports (spec §18.4).

``HistoryStore`` keeps ``.waveroot/history.db`` (stdlib ``sqlite3``, WAL mode,
busy timeout). Per spec §18.4.4 it holds **no RTL files, waveforms or logs**,
and since it does hold design names and (by default) normalized statement
text, the file is created 0600 and ``.waveroot/`` gets a ``.gitignore``
(``src.private_output``):

* ``runs``: run id, branch, commit, time, cluster schema version, scanned count;
* ``signatures``: per ``(cluster_schema_version, signature_id)`` the kind, the
  latest ``human_label`` and the full ``RootCauseSignature`` JSON (its identity
  plus the latest line numbers), or no JSON under ``history_without_source``.
  Loading a row re-validates it, which recomputes the id and rejects a
  mismatch;
* ``occurrences``: how many failing artifacts carried each exact signature id
  in each run;
* ``outcomes``: each scanned test of each run, passing or failing (and with
  which signature), so that "absent" can be told apart from "passed";
* ``shown_as``: where ranking the failures of one RTL together changed a
  failure's first suspect, its own signature id, the id it was shown under, and
  how many failures did so. Everywhere else the two ids are the same.

Drift rules (spec §18.4.3, proposed here). Only earlier runs of the **same
branch and cluster schema version** count. The window is the last
``lookback_runs`` of them; the previous run is the newest. A cluster's ids are
its own signature id plus its merged ones, and the own ids of failures shown
under them.

``occurrences`` and ``outcomes`` hold each failure's **own** id, the one it gets
without its peers, so history does not depend on what else failed that day. The
ids that ``shown_as`` links in one run were one bug in that run's report. They are
followed together: none of them is resolved while any of them still occurs.

* ``new``: none of the cluster's ids occurred in the window.
* ``persistent``: an id occurred in the previous run; or it occurred earlier
  in the window and no later run **cleared** it.
* ``flaky``: an id occurred earlier in the window, not in the previous run,
  and some run after that occurrence cleared it.
* ``resolved`` (listed in ``ClusterReport.resolved``, never a cluster): an id
  that occurred anywhere in the window, occurs in no current cluster, has no
  linked id that occurs now or occurred later, was not cleared by any stored
  run after its latest occurrence (so it is reported resolved once), and the
  current run clears it and its linked ids. ``last_seen_commit`` and
  ``last_blast_radius`` describe that latest occurrence, under the id it was
  shown with. So "failed, then not run, then passed" reports ``resolved`` on
  the run that passed.

A run **clears** an id when every test that failed with it at its occurrence
was scanned in that run and passed, and none of those tests failed. A test
that was not run (a shorter regression, a dead shard) clears nothing: a
signature that is merely missing stays in history without being reported
resolved. Aborted runs are never recorded (a run is recorded in the same
transaction that classifies it, after the report is built), so they cannot
create gaps. ``first_seen_commit`` is the commit of the earliest stored
occurrence on the branch (this run's commit for ``new``).

Test identity is ``TestOutcome.test_name``, which discovery derives one way per
artifact kind whether or not the file could be read (``src.cluster.discovery``:
a run record's location under the artifacts root, an anchor capture's cocotb
test name).

Classification and recording happen in one ``BEGIN IMMEDIATE`` transaction,
so two concurrent ``waveroot cluster --db`` runs serialize instead of both
reading the same "previous run". Opening retries the switch to WAL mode while
another process holds the new database (SQLite's busy handler does not cover
that pragma), up to ``BUSY_TIMEOUT_MS``. The store's version and source mode
are checked with a read before the switch to WAL or any schema statement, and
again inside the creating transaction, so an older build never alters a newer
database, and a SQLite file that is not a WaveRoot history database is refused
untouched: same bytes, same journal mode.

Full ``ClusterReport`` files are not kept here: Track C's
``src/app/cluster_store.py`` owns them (``.waveroot/clusters/``), agreed on #94.
"""

from __future__ import annotations

import random
import sqlite3
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence, Set
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from src.cluster.contracts import (
    CLUSTER_SCHEMA_VERSION,
    DriftStatus,
    FailureCluster,
    ResolvedSignature,
    RootCauseSignature,
    SignatureKind,
)
from src.cluster.options import DEFAULT_LOOKBACK_RUNS, HistoryStoreError
from src.private_output import create_private, protect_state_dir

STORE_VERSION: Final = 1
BUSY_TIMEOUT_MS: Final = 30_000

__all__ = [
    "BUSY_TIMEOUT_MS",
    "STORE_VERSION",
    "DriftResult",
    "HistoryStore",
    "TestOutcome",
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
# Added to a database that predates it: no row means every failure was shown under its own id.
_SHOWN_AS: Final = """
CREATE TABLE IF NOT EXISTS shown_as (
    seq INTEGER NOT NULL REFERENCES runs (seq),
    signature_id TEXT NOT NULL,
    shown_id TEXT NOT NULL,
    failures INTEGER NOT NULL,
    PRIMARY KEY (seq, signature_id, shown_id)
)
"""


@dataclass(frozen=True)
class TestOutcome:
    """One scanned test of the current run: ``signature_id`` is ``None`` when it passed.

    ``shown_id`` is the id of the failure's cluster member when ranking it with
    its peers changed that, else ``None``.
    """

    test_name: str
    signature_id: str | None
    shown_id: str | None = None


@dataclass(frozen=True)
class DriftResult:
    clusters: tuple[FailureCluster, ...]
    resolved: tuple[ResolvedSignature, ...]


@dataclass(frozen=True)
class _Run:
    seq: int
    commit_sha: str | None


@dataclass(frozen=True)
class _Seen:
    """The signature ids of one run: how many failures have each as their own id,
    and how many failures with one own id were shown under another."""

    own: Mapping[str, int]
    shown_as: Mapping[tuple[str, str], int]

    @classmethod
    def of(cls, outcomes: Iterable[TestOutcome]) -> _Seen:
        failed = [(o.signature_id, o.shown_id) for o in outcomes if o.signature_id is not None]
        return cls(
            Counter(own for own, _ in failed),
            Counter((own, shown) for own, shown in failed if shown is not None and shown != own),
        )

    def ids(self) -> set[str]:
        return {*self.own, *(shown for _, shown in self.shown_as)}

    def linked(self, ids: Set[str]) -> set[str]:
        """``ids`` and every id this run's report counted as the same bug."""
        found = set(ids)
        while more := {i for pair in self.shown_as if found & set(pair) for i in pair} - found:
            found |= more
        return found

    def shown(self, signature_id: str) -> int:
        """How many failures this run's report showed under ``signature_id``."""
        moved = sum(n * ((to == signature_id) - (own == signature_id)) for (own, to), n in self.shown_as.items())
        return self.own.get(signature_id, 0) + moved


def _branch_key(branch: str | None) -> str:
    return branch or ""


def _prepare_private_file(path: Path) -> None:
    """Create the database file 0600 before SQLite opens it, so its ``-wal`` and
    ``-shm`` files (which take its mode) are private too. Under ``.waveroot/``
    the folder also gets its ``.gitignore``. ``create_private`` only ever
    creates, so a database another run just created is left as it is."""
    protect_state_dir(path.parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    create_private(path)


_SQLITE_BUSY: Final = 5
_SQLITE_LOCKED: Final = 6


def _is_busy(error: sqlite3.Error) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    if isinstance(code, int):
        return code & 0xFF in (_SQLITE_BUSY, _SQLITE_LOCKED)
    text = str(error).lower()
    return "locked" in text or "busy" in text


def _enable_wal(connection: sqlite3.Connection, deadline: float) -> None:
    """``PRAGMA journal_mode = WAL``, retried while another connection holds
    the database: the first switch needs an exclusive lock, and SQLite's busy
    handler does not wait for it (two runs opening a new database at once)."""
    while True:
        try:
            row = connection.execute("PRAGMA journal_mode = WAL").fetchone()
        except sqlite3.OperationalError as error:
            if not _is_busy(error) or time.monotonic() >= deadline:
                raise
            time.sleep(random.uniform(0.005, 0.05))
            continue
        mode = str(row[0]).lower() if row else None
        if mode != "wal":
            raise sqlite3.OperationalError(f"the database cannot use WAL journaling (journal mode {mode!r})")
        return


def _check(connection: sqlite3.Connection, path: Path, mode: str) -> bool:
    """Read-only: is this our database (``True``) or empty (``False``)? Raise otherwise.

    It only reads, so a database that is refused is left exactly as it was,
    journal mode included.
    """
    tables = {
        name
        for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    if "meta" in tables:
        meta = dict(connection.execute("SELECT key, value FROM meta").fetchall())
        if meta.get("store_version") != str(STORE_VERSION):
            raise HistoryStoreError(
                f"{path} has history store version {meta.get('store_version')!r}; this code reads {STORE_VERSION}"
            )
        if meta.get("history_without_source") != mode:
            stored = "without" if meta.get("history_without_source") == "1" else "with"
            raise HistoryStoreError(
                f"{path} keeps history {stored} source text; a run with the other setting would mix modes "
                "(spec §18.4.4). Use the same --history-without-source setting, or another database."
            )
        return True
    if tables:
        raise HistoryStoreError(f"{path} is a SQLite database but not a WaveRoot history database")
    return False


def _initialise(connection: sqlite3.Connection, path: Path, mode: str) -> None:
    """Check again, then (for a new database) create, inside the caller's transaction."""
    if _check(connection, path, mode):
        connection.execute(_SHOWN_AS)
        return
    for statement in filter(str.strip, _SCHEMA.split(";")):
        connection.execute(statement)
    connection.execute(_SHOWN_AS)
    connection.executemany(
        "INSERT INTO meta (key, value) VALUES (?, ?)",
        [("store_version", str(STORE_VERSION)), ("history_without_source", mode)],
    )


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
        deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
        try:
            _prepare_private_file(path)
            connection = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
        except (OSError, sqlite3.Error) as error:
            raise HistoryStoreError(f"cannot open history database {path}: {error}") from None
        try:
            try:
                connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
                mode = "1" if without_source else "0"
                _check(connection, path, mode)  # refuse a foreign or newer file before changing anything
                _enable_wal(connection, deadline)
                connection.execute("PRAGMA foreign_keys = ON")
                connection.execute("BEGIN IMMEDIATE")
                _initialise(connection, path, mode)  # checks again: another run may have created it
                connection.execute("COMMIT")
            except (sqlite3.Error, HistoryStoreError) as error:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                if isinstance(error, HistoryStoreError):
                    raise
                raise HistoryStoreError(f"{path} is not a usable WaveRoot history database: {error}") from None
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

    def _seen(self, seqs: Sequence[int]) -> dict[int, _Seen]:
        own: dict[int, dict[str, int]] = {seq: {} for seq in seqs}
        shown_as: dict[int, dict[tuple[str, str], int]] = {seq: {} for seq in seqs}
        marks = ",".join("?" * len(seqs))
        for seq, sid, failures in self._db.execute(
            f"SELECT seq, signature_id, failures FROM occurrences WHERE seq IN ({marks})", tuple(seqs)
        ):
            own[seq][sid] = failures
        for seq, sid, shown, failures in self._db.execute(
            f"SELECT seq, signature_id, shown_id, failures FROM shown_as WHERE seq IN ({marks})", tuple(seqs)
        ):
            shown_as[seq][sid, shown] = failures
        return {seq: _Seen(own[seq], shown_as[seq]) for seq in seqs}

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
            "SELECT commit_sha FROM runs WHERE branch = ? AND cluster_schema_version = ? AND seq IN ("
            f"SELECT seq FROM occurrences WHERE signature_id IN ({marks}) "
            f"UNION SELECT seq FROM shown_as WHERE shown_id IN ({marks})) ORDER BY seq LIMIT 1",
            (branch, CLUSTER_SCHEMA_VERSION, *ids, *ids),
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
            seen_in = self._seen([r.seq for r in window])
            now = _Seen.of(outcomes)
            outcome_cache: dict[int, list[TestOutcome]] = {}

            def outcomes_of(seq: int) -> list[TestOutcome]:
                if seq not in outcome_cache:
                    outcome_cache[seq] = self._outcomes(seq)
                return outcome_cache[seq]

            labelled: list[FailureCluster] = []
            current_ids = now.ids()
            for cluster in clusters:
                ids = now.linked({cluster.signature.signature_id, *cluster.merged_signature_ids})
                current_ids |= ids
                seen = [r for r in window if ids & seen_in[r.seq].ids()]
                if not seen:
                    status, first = DriftStatus.NEW, commit_sha
                else:
                    if seen[0] is window[0]:
                        status = DriftStatus.PERSISTENT
                    else:
                        latest = seen[0]
                        later = [r for r in window if r.seq > latest.seq]
                        then = seen_in[latest.seq].linked(ids)
                        cleared = any(
                            self._clears(then, outcomes_of(latest.seq), outcomes_of(r.seq)) for r in later
                        )
                        status = DriftStatus.FLAKY if cleared else DriftStatus.PERSISTENT
                    first = self._first_seen(key, ids)
                labelled.append(
                    FailureCluster.model_validate(
                        {**dict(cluster), "drift_status": status, "first_seen_commit": first}
                    )
                )

            resolved: list[ResolvedSignature] = []
            latest_of: dict[str, _Run] = {}  # each id in the window -> the newest run it occurred in
            for run in window:
                for sid in seen_in[run.seq].ids():
                    latest_of.setdefault(sid, run)
            for sid, at in sorted(latest_of.items()):
                last = seen_in[at.seq]
                ids = last.linked({sid})
                if ids & current_ids or any(latest_of[i] is not at for i in ids):
                    continue  # the same bug still fails, or failed later and is followed from there
                if not last.shown(sid):
                    continue  # reported under the id it was shown with
                before = outcomes_of(at.seq)
                if any(self._clears(ids, before, outcomes_of(r.seq)) for r in window if r.seq > at.seq):
                    continue  # already cleared, so already reported resolved
                if not self._clears(ids, before, outcomes):
                    continue
                kind, label, signature = self._signature(sid)
                resolved.append(
                    ResolvedSignature(
                        signature_id=sid,
                        kind=kind,
                        human_label=label if signature is None else signature.human_label,
                        signature=signature,
                        last_seen_commit=at.commit_sha,
                        last_blast_radius=last.shown(sid),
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
        seen = _Seen.of(outcomes)
        self._db.executemany(
            "INSERT INTO occurrences (seq, signature_id, failures) VALUES (?, ?, ?)",
            [(seq, sid, n) for sid, n in sorted(seen.own.items())],
        )
        self._db.executemany(
            "INSERT INTO shown_as (seq, signature_id, shown_id, failures) VALUES (?, ?, ?, ?)",
            [(seq, own, shown, n) for (own, shown), n in sorted(seen.shown_as.items())],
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

        ``signatures`` maps every failing outcome's signature id, and the id it
        was shown under, to its signature. Raises ``HistoryStoreError`` (and
        records nothing) on any database error or a duplicate ``run_id``.
        """
        missing = _Seen.of(outcomes).ids() - signatures.keys()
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
