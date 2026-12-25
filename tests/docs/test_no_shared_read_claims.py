"""No doc, comment or docstring says that sessions are a shared read for every signed-in user.

A session and its transcript are read through the access of the session's workspace, so the old wording misleads.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

_CLAIMS = re.compile(r"shared read|G7-02 decision", re.IGNORECASE)


def _claim_lines() -> list[str]:
    found: list[str] = []
    for sub in ("docs", "primer"):
        for path in sorted((ROOT / sub).rglob("*")):
            if not path.is_file() or path.suffix not in {".md", ".py"}:
                continue
            rel = path.relative_to(ROOT).as_posix()
            for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if _CLAIMS.search(line):
                    found.append(f"{rel}:{i}: {line.strip()[:120]}")
    return found


def test_no_doc_or_comment_still_states_the_shared_read_rule():
    assert _claim_lines() == []
