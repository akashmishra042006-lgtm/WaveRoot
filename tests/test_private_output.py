"""WaveRoot's state folder stays out of git, and design-bearing files are private."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from src.private_output import (
    STATE_GITIGNORE,
    create_private,
    create_private_run_dir,
    protect_state_dir,
    write_private,
)


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_write_private_is_0600_and_replaces_a_loose_file(tmp_path: Path) -> None:
    path = tmp_path / "report.json"
    path.write_text("old")
    path.chmod(0o644)
    write_private(path, "new\n")
    assert path.read_text() == "new\n"
    if os.name == "posix":
        assert _mode(path) == 0o600


def test_create_private_makes_an_empty_0600_file(tmp_path: Path) -> None:
    path = tmp_path / "history.db"
    assert create_private(path) is True
    assert path.read_bytes() == b""
    if os.name == "posix":
        assert _mode(path) == 0o600


def test_create_private_never_touches_an_existing_file(tmp_path: Path) -> None:
    """Two runs opening one new history.db at once: the second must not
    delete or empty the database the first just created (#108 review)."""
    path = tmp_path / "history.db"
    path.write_bytes(b"SQLite format 3\x00 live data")
    assert create_private(path) is False
    assert path.read_bytes() == b"SQLite format 3\x00 live data"


def test_new_state_dir_is_0700_with_an_ignore_all_gitignore(tmp_path: Path) -> None:
    anchors = tmp_path / "project" / ".waveroot" / "runs" / "abc" / "anchors"
    state = protect_state_dir(anchors)
    assert state == (tmp_path / "project" / ".waveroot").resolve()
    if os.name == "posix":
        assert _mode(state) == 0o700
    assert (state / ".gitignore").read_text() == STATE_GITIGNORE


def test_existing_gitignore_is_never_rewritten(tmp_path: Path) -> None:
    state = tmp_path / ".waveroot"
    state.mkdir()
    (state / ".gitignore").write_text("custom\n")
    protect_state_dir(state / "anchors")
    assert (state / ".gitignore").read_text() == "custom\n"


def test_existing_state_dir_mode_is_left_alone(tmp_path: Path) -> None:
    state = tmp_path / ".waveroot"
    state.mkdir(mode=0o755)
    state.chmod(0o755)
    protect_state_dir(state)
    if os.name == "posix":
        assert _mode(state) == 0o755
    assert (state / ".gitignore").exists()


def test_paths_outside_a_state_dir_are_untouched(tmp_path: Path) -> None:
    assert protect_state_dir(tmp_path / "artifacts" / "runs") is None
    assert not (tmp_path / "artifacts").exists()
    assert not list(tmp_path.rglob(".gitignore"))


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_git_does_not_see_anything_in_the_state_dir(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    anchors = tmp_path / ".waveroot" / "runs" / "r1" / "anchors"
    protect_state_dir(anchors)
    anchors.mkdir(parents=True)
    (anchors / "capture.json").write_text("{}")
    (tmp_path / ".waveroot" / "history.db").write_text("")
    status = subprocess.run(
        ["git", "-C", str(tmp_path), "status", "--porcelain", "--untracked-files=all"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert status == ""


def test_run_directory_never_reuses_an_existing_path(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    (run / ".gitignore").write_text("custom\n")
    with pytest.raises(FileExistsError):
        create_private_run_dir(run)
    assert (run / ".gitignore").read_text() == "custom\n"
