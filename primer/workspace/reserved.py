"""The reserved trees of a workspace: ``.state`` (session logs, session.json, mounts.json) and ``.tmp`` (truncated
output).

Backends refuse writes there but keep reading; the user-facing readers refuse non-admins (:func:`reserved_tree_for`). A
path is classified the way the backend RESOLVES it; :func:`reserved_tree` is the string-only fallback.
"""

from __future__ import annotations

import posixpath
from typing import Any

_DEFAULT_STATE_PATH = ".state"
_DEFAULT_TMP_PATH = ".tmp"


def _normalise(path: str) -> str:
    """Root-relative normal form; a leading ``/`` is anchored first, so ``..`` cannot climb above the root."""
    return posixpath.normpath("/" + path.replace("\\", "/")).lstrip("/")


def reserved_trees(workspace: Any) -> tuple[str, str]:
    """The workspace's configured ``(state_path, tmp_path)``."""
    template = getattr(workspace, "template", None)
    state = getattr(template, "state_path", None) or _DEFAULT_STATE_PATH
    tmp = getattr(template, "tmp_path", None) or _DEFAULT_TMP_PATH
    return state, tmp


def reserved_tree(path: str, trees: tuple[str, ...]) -> str | None:
    """The reserved tree ``path`` names or falls under, by string, else ``None``."""
    norm = _normalise(path)
    for tree in trees:
        root = _normalise(tree)
        if norm == root or norm.startswith(root + "/"):
            return tree
    return None


def reserved_tree_for(workspace: Any, path: str) -> str | None:
    """The tree ``path`` reaches through the backend's own resolver (so guard and read agree), else the string check.

    Raises what that resolver raises on an escape.
    """
    classify = getattr(workspace, "reserved_tree_of", None)
    if callable(classify):
        return classify(path)
    return reserved_tree(path, reserved_trees(workspace))


async def reserved_tree_for_resolved(workspace: Any, path: str) -> str | None:
    """:func:`reserved_tree_for`, and for a remote filesystem also after the runtime resolves it (links followed)."""
    tree = reserved_tree_for(workspace, path)
    if tree is not None:
        return tree
    resolver = getattr(workspace, "reserved_tree_of_resolved", None)
    if callable(resolver):
        return await resolver(path)
    return None


__all__ = ["reserved_tree", "reserved_tree_for", "reserved_tree_for_resolved", "reserved_trees"]
