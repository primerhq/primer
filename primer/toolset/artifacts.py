"""``artifacts`` reserved toolset: agents make web pages from files, publish them, and say who may open them.

A page never changes another one: none of the tools that change something runs for a page (:mod:`primer.artifacts.never`).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from primer.access.person import person_for_tool
from primer.artifacts.service import Artifacts
from primer.artifacts.workbench import ArtifactInfo, NewArtifact, NewDraft, Workbench
from primer.model.chat import Tool, ToolCallResult
from primer.model.except_ import BadRequestError, PrimerError
from primer.model.page_artifact import Visibility
from primer.toolset._describe import make_tool
from primer.toolset._system_common import _err, _err_from_validation
from primer.toolset.internal import InternalToolsetProvider, ToolHandler
from primer.toolset.stored_files import told
from primer.workspace.runtime.runtime_client import RuntimeError as RuntimeOpError

if TYPE_CHECKING:
    from primer.access.person import Person
    from primer.api.registries.object_store_registry import ObjectStoreRegistry
    from primer.api.registries.provider_registry import ProviderRegistry
    from primer.api.registries.workspace_registry import WorkspaceRegistry
    from primer.int.storage_provider import StorageProvider
    from primer.model.yield_ import ToolContext

ARTIFACTS_TOOLSET_ID = "artifacts"


class _CreateArgs(NewArtifact):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str | None = Field(
        default=None, description="The workspace of the files, where the page belongs then; the run's own when left out.",
    )


class _UpdateArgs(NewDraft):
    model_config = ConfigDict(extra="forbid")

    artifact_id: str = Field(description="The page.")
    workspace_id: str | None = Field(default=None, description="The workspace of the files; the run's own when left out.")


class _OneArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_id: str = Field(description="The page.")


class _ActivateArgs(_OneArgs):
    number: int = Field(ge=1, description="The version, one of versions.")


class _ListArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str | None = Field(default=None, description="Only pages made in this workspace; all that you may see when left out.")
    cursor: str | None = Field(default=None, description="The next_cursor of the page before.")
    limit: int = Field(default=20, ge=1, le=50, description="Most pages in one answer.")


class _AccessArgs(_OneArgs):
    visibility: Visibility | None = Field(default=None, description="Who may open it; as it is when left out.")
    people: dict[str, Literal["read", "full"]] | None = Field(
        default=None,
        description=(
            "Who else it is shared with, by user id: read opens it, full also changes and publishes it. The whole list; as it is when "
            "left out."
        ),
    )


def _shown(info: ArtifactInfo) -> dict[str, Any]:
    return info.model_dump(mode="json", exclude_none=True)


def _workspace(args: Any, ctx: ToolContext | None) -> str | None:
    return args.workspace_id or (ctx.workspace_id if ctx else None)


class _Tools:
    """What each tool does, for one person. The errors are turned into answers in one place, :meth:`handler`."""

    def __init__(self, bench: Workbench, sp: StorageProvider) -> None:
        self._bench = bench
        self._pages = Artifacts(sp)

    def handler(self, model: type[BaseModel], act: Callable[..., Awaitable[dict[str, Any]]]) -> ToolHandler:
        async def handle(arguments: dict, ctx: ToolContext | None = None) -> ToolCallResult:
            try:
                args = model.model_validate(arguments)
            except ValidationError as exc:
                return _err_from_validation(exc)
            try:
                answer = await act(args, person_for_tool(ctx), ctx)
            except (PrimerError, RuntimeOpError) as exc:
                error_type, message = told(exc)
                return _err(message, error_type=error_type)
            return ToolCallResult(output=json.dumps(answer, ensure_ascii=False), is_error=False)

        return handle

    async def create_artifact(self, args: _CreateArgs, person: Person, ctx: ToolContext | None) -> dict[str, Any]:
        workspace_id = _workspace(args, ctx)
        if not workspace_id:
            raise BadRequestError("this run has no workspace; pass workspace_id")
        return _shown(await self._bench.create(person, workspace_id, args))

    async def update_draft(self, args: _UpdateArgs, person: Person, ctx: ToolContext | None) -> dict[str, Any]:
        return _shown(await self._bench.update_draft(person, args.artifact_id, _workspace(args, ctx), args))

    async def publish_artifact(self, args: _OneArgs, person: Person, ctx: ToolContext | None) -> dict[str, Any]:
        await self._pages.publish(person, args.artifact_id)
        return _shown(await self._bench.get(person, args.artifact_id))

    async def unpublish_artifact(self, args: _OneArgs, person: Person, ctx: ToolContext | None) -> dict[str, Any]:
        await self._pages.unpublish(person, args.artifact_id)
        return _shown(await self._bench.get(person, args.artifact_id))

    async def activate_version(self, args: _ActivateArgs, person: Person, ctx: ToolContext | None) -> dict[str, Any]:
        await self._pages.activate(person, args.artifact_id, args.number)
        return _shown(await self._bench.get(person, args.artifact_id))

    async def list_artifacts(self, args: _ListArgs, person: Person, ctx: ToolContext | None) -> dict[str, Any]:
        found, following = await self._bench.list(person, workspace_id=args.workspace_id, cursor=args.cursor, limit=args.limit)
        return {"next_cursor": following, "artifacts": [_shown(info) for info in found]}

    async def get_artifact(self, args: _OneArgs, person: Person, ctx: ToolContext | None) -> dict[str, Any]:
        return _shown(await self._bench.get(person, args.artifact_id))

    async def set_artifact_access(self, args: _AccessArgs, person: Person, ctx: ToolContext | None) -> dict[str, Any]:
        if args.visibility is None and args.people is None:
            raise BadRequestError("Say who may open it: visibility, people, or both.")
        info = await self._bench.share(person, args.artifact_id, args.visibility, args.people, ctx.session_id if ctx else None)
        note = self._bench.waits(info)
        return {**_shown(info), **({"note": note} if note else {})}

    async def delete_artifact(self, args: _OneArgs, person: Person, ctx: ToolContext | None) -> dict[str, Any]:
        await self._pages.delete(person, args.artifact_id)
        return {"deleted": True}


def build_artifacts_toolset(
    *,
    storage_provider: StorageProvider,
    object_store_registry: ObjectStoreRegistry,
    provider_registry: ProviderRegistry,
    workspace_registry: WorkspaceRegistry | None = None,
) -> InternalToolsetProvider:
    """The ``artifacts`` toolset."""
    bench = Workbench(storage_provider, object_store_registry, workspace_registry, provider_registry)
    tools = _Tools(bench, storage_provider)
    registry: dict[str, tuple[Tool, ToolHandler]] = {}
    for model, act, more in (
        (_CreateArgs, tools.create_artifact, {"preview_args": ("title", "source", "path", "needs")}),
        (_UpdateArgs, tools.update_draft, {"preview_args": ("artifact_id", "source", "path", "needs")}),
        (_OneArgs, tools.publish_artifact, {"preview_args": ("artifact_id",)}),
        (_OneArgs, tools.unpublish_artifact, {"preview_args": ("artifact_id",)}),
        (_ActivateArgs, tools.activate_version, {"preview_args": ("artifact_id", "number")}),
        (_ListArgs, tools.list_artifacts, {"read_only": True}),
        (_OneArgs, tools.get_artifact, {"read_only": True}),
        # People and visibility are two writes.
        (_AccessArgs, tools.set_artifact_access, {"interruptible": False, "preview_args": ("artifact_id", "visibility", "people")}),
        # What viewers allowed the page goes after the page itself.
        (_OneArgs, tools.delete_artifact, {"interruptible": False, "preview_args": ("artifact_id",)}),
    ):
        name = act.__name__
        tool = make_tool(
            id=name, toolset_id=ARTIFACTS_TOOLSET_ID, args_schema=model.model_json_schema(), required_role="user", **more,
        )
        registry[name] = (tool, tools.handler(model, act))
    return InternalToolsetProvider(ARTIFACTS_TOOLSET_ID, registry)


__all__ = ["ARTIFACTS_TOOLSET_ID", "build_artifacts_toolset"]
