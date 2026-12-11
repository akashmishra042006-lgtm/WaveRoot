"""Options and errors for Phase 3 Part 2's batch runner (spec §18, §18.5.5).

``BuildOptions`` is the seam ``waveroot cluster ARTIFACTS_DIR`` calls through
(``src.cluster.batch.build_cluster_report(artifacts_dir, options)``). Its first
six fields keep the order Track C's CLI passes them in (#94), so a positional
call stays valid; every later field has a default.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Final

DEFAULT_TRACE_TIMEOUT_S: Final = 300.0
DEFAULT_LOOKBACK_RUNS: Final = 10

__all__ = [
    "DEFAULT_LOOKBACK_RUNS",
    "DEFAULT_TRACE_TIMEOUT_S",
    "BatchUnusableError",
    "BuildOptions",
    "HistoryStoreError",
]


class BatchUnusableError(Exception):
    """The batch as a whole is unusable (``waveroot cluster`` exit 2).

    Raised for a missing artifacts directory or nothing scanned. One bad
    artifact never raises this: it becomes a fallback-bucket member.
    """


class HistoryStoreError(BatchUnusableError):
    """The history database cannot be opened, read or trusted (exit 2)."""


@dataclass(frozen=True)
class BuildOptions:
    """What ``waveroot cluster ARTIFACTS_DIR`` passes to the batch runner.

    * ``rtl``/``rtl_root``/``top``/``trace_scope``/``unnamed_root``: Track B
      inputs (as for ``waveroot explain --anchor``; ``rtl_root`` is the source
      root report paths are relative to, by default chosen from ``rtl``) for
      artifacts that still need analysis (cocotb anchor captures). Run records
      and saved causal reports are already analyzed and do not use them, except
      that a saved bare ``CausalReport`` is signed against the ``rtl`` source
      root and ``trace_scope``.
    * ``workers``: artifacts signed at once, by threads. They share one
      locked ``SourceIndex`` per source root, so each source file is parsed
      once whatever the count; an anchor capture's Track B analysis runs in a
      killable child process the thread waits on (``src.app.bounded``). The
      report is identical for every ``workers`` value (gate G4 as restated on
      #108).
    * ``db``: the history database for drift (spec §18.4); ``None`` leaves
      every cluster's drift ``unknown``.
    * ``case_dirs``: extra directories searched for ``<case_id>/manifest.json``
      when a run record's case is not under ``ARTIFACTS_DIR/cases``.
    * ``config``: a ``.waveroot.yml`` whose ``log_runs`` section declares how
      to read run directories holding a simulator log and its trace (P2-T4).
      It is never looked up implicitly: without it, logs are not artifacts.
    * ``run_id``/``created_at_utc``: by default the current UTC time, and a
      run id derived from it and the inputs (``src.cluster.batch``), so the
      same inputs at the same time give the same report.
    """

    rtl: tuple[Path, ...] = ()
    top: str | None = None
    workers: int = 1
    db: Path | None = None
    commit_sha: str | None = None
    branch: str | None = None
    rtl_root: Path | None = None
    trace_scope: str | None = None
    unnamed_root: str | None = None
    trace_timeout_s: float = DEFAULT_TRACE_TIMEOUT_S
    case_dirs: tuple[Path, ...] = ()
    localize_truncated: bool = False
    fuzzy_threshold: float | None = 0.80
    merge_same_driver: bool = False
    history_without_source: bool = False
    lookback_runs: int = DEFAULT_LOOKBACK_RUNS
    run_id: str | None = None
    created_at_utc: str | None = None
    config: Path | None = None

    def __post_init__(self) -> None:
        if self.workers < 1:
            raise ValueError("workers must be at least 1")
        if self.trace_timeout_s <= 0:
            raise ValueError("trace_timeout_s must be positive")
        if self.lookback_runs < 1:
            raise ValueError("lookback_runs must be at least 1")
