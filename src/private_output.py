"""Files and folders WaveRoot writes that can carry design information.

Run records, failure captures and, from Phase 3, cluster reports and the drift
history name source files, modules and signals; cluster output also carries
normalized RTL statement text. Treat all of it as sensitive as the source tree:

* ``write_private`` writes a file only the user can read. Use it for run
  records, cluster ``--json``/``--markdown`` reports and anything else that
  holds source text or design names. SQLite stores (``history.db``) should be
  created through ``create_private`` first: SQLite gives its ``-wal`` and
  ``-shm`` files the database file's mode.
* ``protect_state_dir`` keeps WaveRoot's own ``.waveroot/`` folder out of the
  user's version control by giving it a ``.gitignore`` of ``*``, the way
  ``.pytest_cache`` and ``.mypy_cache`` do. Folders the user names outside
  ``.waveroot/`` (``--artifacts``, ``WAVEROOT_ANCHOR_DIR``) are left alone.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final

STATE_DIR_NAME: Final = ".waveroot"
STATE_GITIGNORE: Final = (
    "# Created by WaveRoot. Its contents can name design files, modules and\n"
    "# signals and can include RTL text: keep them out of version control.\n"
    "*\n"
)


def create_private(path: Path) -> bool:
    """Create ``path`` empty with mode 0600 if it does not exist yet; return
    whether this call created it. An existing file is never touched: a
    database another run just created must not be deleted, so call this
    before every ``sqlite3.connect``, not behind an ``exists()`` check (#108)."""
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        return False
    return True


def write_private(path: Path, text: str) -> None:
    """Write ``text`` to a file only the user can read. An existing file is
    removed first, so a looser mode or another owner is never inherited."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)


def protect_state_dir(path: Path) -> Path | None:
    """If ``path`` is, or lies under, a ``.waveroot`` folder, make sure that
    folder exists (0700 when this call creates it) and holds a ``.gitignore``
    of ``*``. Returns the state folder, or None when ``path`` is outside one.

    An existing ``.gitignore`` is never rewritten: the user may have edited it.
    """
    resolved = path.resolve()
    state = next(
        (p for p in (resolved, *resolved.parents) if p.name == STATE_DIR_NAME), None
    )
    if state is None:
        return None
    if not state.exists():
        state.parent.mkdir(parents=True, exist_ok=True)
        try:
            state.mkdir(mode=0o700)
        except FileExistsError:
            pass  # created concurrently by another run
    try:
        fd = os.open(state / ".gitignore", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return state
    with os.fdopen(fd, "w") as handle:
        handle.write(STATE_GITIGNORE)
    return state


__all__ = [
    "STATE_DIR_NAME",
    "STATE_GITIGNORE",
    "create_private",
    "protect_state_dir",
    "write_private",
]
