"""Result helpers shared by the internal toolsets: :func:`err`, and two ``ok`` variants, :func:`ok_json` and the
model-aware :func:`to_json` / :func:`ok`.

Both ``ok`` variants are kept as each module had inlined them, so no tool's wire output changes.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel

from primer.model.chat import ToolCallResult


def err(message: str, *, error_type: str = "tool-error") -> ToolCallResult:
    """Build the uniform ``{"type", "message"}`` error result."""
    return ToolCallResult(
        output=json.dumps({"type": error_type, "message": message}),
        is_error=True,
    )


def ok_json(payload: Any) -> ToolCallResult:
    """Build a success result from a plain JSON-compatible payload."""
    return ToolCallResult(output=json.dumps(payload, default=str), is_error=False)


def to_json(payload: Any) -> str:
    """Serialise a payload: a :class:`BaseModel`, or a list holding some, in its JSON form; anything else with
    ``json.dumps(..., default=str)``.
    """
    if isinstance(payload, BaseModel):
        return payload.model_dump_json()
    if isinstance(payload, list):
        return json.dumps(
            [
                p.model_dump(mode="json") if isinstance(p, BaseModel) else p
                for p in payload
            ],
            default=str,
        )
    return json.dumps(payload, default=str)


def ok(payload: Any) -> ToolCallResult:
    """Build a model-aware success result (see :func:`to_json`)."""
    return ToolCallResult(output=to_json(payload), is_error=False)


__all__ = ["err", "ok", "ok_json", "to_json"]
