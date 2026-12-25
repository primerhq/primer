"""Local git repositories for tests."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


_GIT_ENV = {
    "PATH": os.environ["PATH"],
    "HOME": os.devnull,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_AUTHOR_NAME": "tester",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "tester",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True, capture_output=True, text=True, env=_GIT_ENV,
    )
    return proc.stdout.strip()


def make_bare(tmp_path: Path) -> tuple[Path, Path]:
    """A working repo pushed to a bare 'origin'; returns (work, bare)."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    work = tmp_path / "work"
    bare = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", str(work))
    git(work, "checkout", "-q", "-b", "main")
    (work / "readme.md").write_text("readme v1\n")
    (work / "docs").mkdir()
    (work / "docs" / "guide.md").write_text("# guide v1\n")
    (work / "notes.txt").write_text("plain text\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "initial")
    git(tmp_path, "init", "--bare", "-q", "--initial-branch=main", str(bare))
    git(work, "remote", "add", "origin", str(bare))
    git(work, "push", "-q", "origin", "main")
    return work, bare


def git_available() -> bool:
    return shutil.which("git") is not None
