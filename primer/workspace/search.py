"""The ``retention`` and ``q`` filters ``GET /v1/workspaces`` and ``list_workspaces`` both take (workspaces-as-pets 3.2).

One predicate builder for both doors, so a SQL/regex metacharacter in ``q`` matches literally on either (review focus 3).
"""

from __future__ import annotations

from typing import Literal

from primer.model.storage import FieldRef, Op, Predicate, Value


def _escape_like(value: str) -> str:
    """Escape LIKE/ILIKE metacharacters so ``q`` matches literally (mirrors ``primer.api.routers._crud._escape_like``)."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def workspace_search_predicate(
    retention: "Literal['kept', 'throwaway'] | None", q: str | None,
) -> Predicate | None:
    """``retention`` ANDed with a case-insensitive substring match of ``q`` over ``name`` OR ``purpose``; ``None`` when neither is given."""
    parts: list[Predicate] = []
    if retention is not None:
        parts.append(Predicate(left=FieldRef(name="retention"), op=Op.EQ, right=Value(value=retention)))
    if q is not None and q.strip():
        pattern = f"%{_escape_like(q)}%"
        name_match = Predicate(left=FieldRef(name="name"), op=Op.ILIKE, right=Value(value=pattern))
        purpose_match = Predicate(left=FieldRef(name="purpose"), op=Op.ILIKE, right=Value(value=pattern))
        parts.append(Predicate(left=name_match, op=Op.OR, right=purpose_match))
    if not parts:
        return None
    combined = parts[0]
    for part in parts[1:]:
        combined = Predicate(left=combined, op=Op.AND, right=part)
    return combined


__all__ = ["workspace_search_predicate"]
