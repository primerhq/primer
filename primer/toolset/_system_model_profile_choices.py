"""``system::list_model_profile_choices``, the tool twin of ``GET /v1/model_profiles/choices``: the profiles
the calling person may use.

User tier, because a user-role agent must name a profile to create an agent while the profile tools are admin only.
It lists what a use grant or "public" admits (an admin: all) by id, description, kind and context length, sorted by
id and paged, never the provider, model name, members or config. Storage is resolved in the handler (tests build
the toolset over fakes).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, ValidationError

from primer.access.person import person_for_tool
from primer.model.chat import Tool
from primer.model.except_ import PrimerError
from primer.model.model_profile import ModelProfile
from primer.model.storage import CursorPage, OffsetPage
from primer.model.yield_ import ToolContext
from primer.model_profile.choices import list_model_profile_choices
from primer.toolset._describe import make_tool
from primer.toolset._helpers import err as _err, ok as _ok
from primer.toolset._system_common import SYSTEM_TOOLSET_ID, _err_from_primer, _err_from_validation

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider
    from primer.toolset.internal import ToolHandler


class _ListModelProfileChoicesArgs(BaseModel):
    """A page of the choices: ``offset`` or ``cursor``, never both. There is no ``order_by``: the choices are sorted by id."""

    limit: int = Field(default=200, ge=1, le=200, description="Maximum number of profiles returned (1-200, default 200).")
    offset: int | None = Field(
        default=None, ge=0,
        description="Number of profiles to skip. Mutually exclusive with ``cursor``; with neither, the list starts at the first profile.",
    )
    cursor: str | None = Field(
        default=None, description="The ``next_cursor`` a previous call returned. Mutually exclusive with ``offset``.",
    )


def _handler(storage_provider: StorageProvider) -> ToolHandler:
    async def handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> Any:
        try:
            args = _ListModelProfileChoicesArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        if args.offset is not None and args.cursor is not None:
            return _err("supply either ``offset`` or ``cursor``, not both", error_type="validation-error")
        page = CursorPage(cursor=args.cursor, length=args.limit) if args.cursor is not None else OffsetPage(
            offset=args.offset or 0, length=args.limit,
        )
        try:
            return _ok(await list_model_profile_choices(storage_provider.get_storage(ModelProfile), page, person_for_tool(ctx)))
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")

    return handler


def model_profile_choices_tools(*, storage_provider: StorageProvider) -> dict[str, tuple[Tool, ToolHandler]]:
    """The one tool, keyed by id, for ``build_system_toolset`` to add to the ``system`` registry."""
    tool = make_tool(
        id="list_model_profile_choices",
        toolset_id=SYSTEM_TOOLSET_ID,
        args_schema=_ListModelProfileChoicesArgs.model_json_schema(),
        required_role="user",
    )
    return {tool.id: (tool, _handler(storage_provider))}


__all__ = ["model_profile_choices_tools"]
