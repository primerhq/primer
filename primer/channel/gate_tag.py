"""How a platform keeps a gate's id with the button it posts.

It rides after the tool_call_id as ``#<token>`` (32 hex characters, or the first 12 where the limit is tight). A
tool_call_id may itself hold ``#``: only exactly 12 or 32 lowercase hex characters at the end are a token.
"""

from __future__ import annotations

import re


_SUFFIX = re.compile(r"^(.*)#([0-9a-f]{12}|[0-9a-f]{32})$", re.DOTALL)


def attach_gate_suffix(tool_call_id: str, token: str | None, *, max_len: int | None = None, base_len: int = 0) -> str:
    """``tool_call_id`` plus ``#token``; unchanged without a token or past ``max_len`` (``base_len``: what precedes it)."""
    if not token:
        return tool_call_id
    if max_len is not None and base_len + len(tool_call_id) + 1 + len(token) > max_len:
        return tool_call_id
    return f"{tool_call_id}#{token}"


def split_gate_suffix(tail: str) -> tuple[str, str | None]:
    """``(tool_call_id, token)``; the token is ``None`` for a tail with no gate suffix."""
    match = _SUFFIX.match(tail)
    if match is None:
        return tail, None
    return match.group(1), match.group(2)


__all__ = ["attach_gate_suffix", "split_gate_suffix"]
