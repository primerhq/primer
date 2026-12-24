"""The error of the pre-write checks the REST routers and the system tools share.

A leaf module (it imports nothing from primer), so any layer may raise or catch it.
"""

from __future__ import annotations

from typing import Any, Literal

CheckKind = Literal["conflict", "validation", "forbidden"]


class EntityCheckError(Exception):
    """A pre-write check refused an entity.

    ``kind``: "conflict" (409), "validation" (422) or "forbidden" (403, a platform-owned field). ``code``, ``field`` and
    ``extra`` go into the REST body.
    """

    def __init__(
        self,
        kind: CheckKind,
        message: str,
        *,
        code: str | None = None,
        field: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.code = code
        self.field = field
        self.extra: dict[str, Any] = dict(extra or {})

    def tool_message(self) -> str:
        """The message a tool answers with: the field path first when there is one, so an agent can find what to fix."""
        return f"{self.field}: {self.message}" if self.field else self.message

    @property
    def tool_error_type(self) -> str:
        if self.kind == "forbidden":
            return "forbidden"
        return "conflict" if self.kind == "conflict" else "validation-error"


__all__ = ["CheckKind", "EntityCheckError"]
