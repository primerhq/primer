"""The single ``McpExposure`` row (id ``"singleton"``): whether the MCP endpoint is live and which scoped tool ids it
allows.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field

from primer.model.common import Identifiable


class McpExposure(Identifiable):
    """Singleton row -- ``id`` is always ``"singleton"``.

    Fields:

    * ``enabled`` -- master switch. When ``False`` the MCP server endpoint
      refuses every request regardless of the allowlist contents.
    * ``allowed_tools`` -- the operator-managed allowlist of scoped tool
      ids (``toolset_id__tool_id``). Defaults to empty so a freshly
      bootstrapped install exposes nothing until the operator opts in.
    * ``updated_at`` / ``updated_by`` -- audit stamps written on every
      mutation by :func:`primer.mcp.exposure.update_exposure`.
    """

    id: Literal["singleton"] = "singleton"
    enabled: bool = False
    # ``allowlist`` stays the model default: a row without the field is old and keeps its narrow set. New rows are
    # created as ``rbac``.
    mode: Literal["allowlist", "rbac"] = "allowlist"
    allowed_tools: list[str] = Field(default_factory=list)
    updated_at: datetime
    updated_by: str | None = None


__all__ = ["McpExposure"]
