"""Helpers shared by the workspace tools.

Path resolution keeps the agent's paths inside the workspace root. It is advisory (the container or chroot is the real
boundary) and gives the model a clean :class:`BadRequestError`.
"""

from __future__ import annotations

import os
from pathlib import Path

from primer.model.except_ import BadRequestError

#: The most one tool result keeps of an unbounded source (the runtime's outer truncation is 2000 lines / 50 KiB); the
#: rest is discarded at the source instead of buffered in the API process.
TOOL_RESULT_CAP_BYTES = 50 * 1024


def resolve_workspace_path(root: Path, rel: str) -> Path:
    """``rel`` resolved against ``root`` (it need not exist); a path that escapes is refused."""
    if not rel:
        raise BadRequestError("path must be non-empty")
    if "\x00" in rel:
        raise BadRequestError("path contains a null byte")
    root_resolved = root.resolve()
    candidate = (root_resolved / rel).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise BadRequestError(
            f"path resolves outside workspace: {rel!r}"
        ) from exc
    return candidate


def inside_tree(root: Path, tree_rel: str, target: Path) -> bool:
    """Whether ``target`` is the root-relative folder ``tree_rel`` or inside it.

    Behind the reserved trees and the write and edit tools' refusal of ``.state/.git``. It compares the REAL folder
    (``os.path.samefile`` over ``target`` and every ancestor), not a string prefix; a missing folder is checked by path.
    """
    git_dir = root / tree_rel
    try:
        target.resolve().relative_to(git_dir.resolve())
        return True
    except (ValueError, OSError):
        pass
    if not git_dir.is_dir():
        return False
    probe = target
    root_resolved = root.resolve()
    while probe != probe.parent:
        try:
            if probe.resolve().samefile(git_dir):
                return True
        except OSError:
            pass
        probe = probe.parent
        if probe == root_resolved:
            break
    return False


def workspace_relative(root: Path, absolute: Path) -> str | None:
    """Return ``absolute``, resolved, as a forward-slash path relative to ``root``;
    ``None`` when it resolves outside the root (a symlink or ``..`` leading out)."""
    try:
        return absolute.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return None


# Only these parent variables reach a subprocess; API keys, database credentials and other secrets are dropped.
_ENV_PASSTHROUGH = frozenset({
    "PATH",
    "HOME",
    "USER",
    "USERNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TMPDIR",
    "TEMP",
    "TMP",
    "PWD",
    "SHELL",
    "TERM",
    # Windows-specific essentials.
    "SystemRoot",
    "SYSTEMROOT",
    "ComSpec",
    "COMSPEC",
    "PATHEXT",
    "WINDIR",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "ProgramFiles",
    "ProgramFiles(x86)",
})


def _curated_subprocess_env() -> dict[str, str]:
    """The safelisted parent variables: no command, and no git hook, may see the API process's credentials."""
    return {k: v for k, v in os.environ.items() if k in _ENV_PASSTHROUGH}


__all__ = [
    "TOOL_RESULT_CAP_BYTES",
    "_curated_subprocess_env",
    "inside_tree",
    "resolve_workspace_path",
    "workspace_relative",
]
