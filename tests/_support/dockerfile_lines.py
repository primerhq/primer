"""Reading a Dockerfile."""

from __future__ import annotations

from pathlib import Path


def logical_lines(path: Path) -> list[str]:
    """The Dockerfile's instructions, backslash continuations joined, comments and blank lines dropped."""
    lines: list[str] = []
    pending = ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not pending and (not stripped or stripped.startswith("#")):
            continue
        if stripped.startswith("#"):
            continue                                   # a comment inside a continued instruction
        pending += (" " if pending else "") + stripped.rstrip("\\").strip()
        if not stripped.endswith("\\"):
            lines.append(pending)
            pending = ""
    return lines
