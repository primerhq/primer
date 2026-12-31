"""What people and agents do with pages, once for the API and the tools: both give the same answers and refuse with the same words."""

from __future__ import annotations

import contextlib
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from primer.access.person import Person
from primer.access.policy import level_of
from primer.access.service import AccessUpdate, set_access
from primer.access.tools import toolset_use
from primer.access.workspaces import require_workspace
from primer.artifacts.access import MISSING, artifact_level, require_page
from primer.artifacts.never import never_tool
from primer.artifacts.service import Artifacts
from primer.artifacts.source import from_disk, from_stored_files
from primer.artifacts.tool_calls import CALL_TOOL
from primer.common.toolset_ids import canonical_toolset_id
from primer.model.access import AccessLevel, LEVEL_RANK
from primer.model.agent import Agent
from primer.model.collection import Collection
from primer.model.except_ import BadRequestError, ConfigError, NotFoundError
from primer.model.graph import Graph
from primer.model.page_artifact import (
    MAX_NEEDS,
    Need,
    NeedAgent,
    NeedCollection,
    NeedGraph,
    NeedTool,
    PageArtifact,
    PageFile,
    PublicRequest,
    Snapshot,
    Visibility,
)
from primer.model.user import User
from primer.object_store.stored_files import StoredFiles
from primer.toolset.tool_catalog import SESSION_TOOLSET_ID, session_tool_descriptors

if TYPE_CHECKING:
    from primer.api.registries.object_store_registry import ObjectStoreRegistry
    from primer.api.registries.provider_registry import ProviderRegistry
    from primer.api.registries.workspace_registry import WorkspaceRegistry
    from primer.int.storage_provider import StorageProvider

#: How the shared code for sharing calls a page in its answers.
THIS = "This page"

Source = Literal["stored", "disk"]


class From(BaseModel):
    """Where the files of a page are taken from."""

    model_config = ConfigDict(extra="forbid")

    source: Source = Field(description="`stored`: the stored files of the workspace. `disk`: the files on its disk.")
    path: str = Field(description="The folder with the page, or one HTML file.")
    entry: str | None = Field(default=None, description="The HTML file that opens, by its path in the folder; `index.html` when left out.")


class NewDraft(From):
    """The files of the next draft."""

    needs: list[Need] | None = Field(
        default=None, max_length=MAX_NEEDS, description="What the page asks its viewer for; what it asked for before when left out.",
    )


class NewArtifact(From):
    """A page to make."""

    title: str = Field(description="What the page is called.")
    slug: str | None = Field(default=None, description="Its address after /a/; made from the title when left out.")
    description: str = Field(default="", description="A short line about the page.")
    needs: list[Need] = Field(default_factory=list, max_length=MAX_NEEDS, description="What the page asks its viewer for.")


class DraftInfo(BaseModel):
    """The working draft, for people who may change the page."""

    entry: str
    files: int = Field(description="How many files it has.")
    size: int = Field(description="Their size together, in bytes.")
    needs: list[Need]
    taken_at: datetime


class ArtifactInfo(BaseModel):
    """A page, as far as the person asking may know it."""

    id: str
    title: str
    description: str
    slug: str
    url: str | None = Field(default=None, description="Where the page opens, as a path on this server; empty while nothing is published.")
    visibility: Visibility = Field(description="Who may open it.")
    may: Literal["read", "full", "owner"] = Field(description="What the person asking may do with it.")
    workspace_id: str | None = Field(default=None, description="The workspace it was made in; empty once that is deleted.")
    live: int | None = Field(default=None, description="Number of the version people see; empty while nothing is published.")
    created_at: datetime
    updated_at: datetime
    preview_url: str | None = Field(default=None, description="Where the draft opens, for people who may change the page.")
    draft: DraftInfo | None = Field(default=None, description="The working draft.")
    versions: list[int] | None = Field(default=None, description="Numbers of the versions that are kept, oldest first.")
    asks_public: PublicRequest | None = Field(default=None, description="Set while the page waits for its owner's yes to go public.")


class VersionInfo(BaseModel):
    """One published version."""

    number: int
    live: bool = Field(description="Whether people see this one.")
    entry: str
    files: int
    size: int
    needs: list[Need]
    published_by: str | None
    published_at: datetime


class Workbench:
    """Make, change and show pages, as one person at a time."""

    def __init__(
        self, sp: StorageProvider, stores: ObjectStoreRegistry, workspaces: WorkspaceRegistry | None, tools: ProviderRegistry,
    ) -> None:
        self._sp = sp
        self._stores = stores
        self._workspaces = workspaces
        self._tools = tools
        self._pages = Artifacts(sp)

    async def create(self, person: Person, workspace_id: str, new: NewArtifact) -> ArtifactInfo:
        await self._check(person, new.needs)
        files, entry = await self._take(person, workspace_id, new)
        page = await self._pages.create(
            person,
            workspace_id=workspace_id,
            files=files,
            entry=entry,
            title=new.title,
            slug=new.slug,
            description=new.description,
            needs=new.needs,
        )
        return await self.info(person, page)

    async def update_draft(self, person: Person, page_id: str, workspace_id: str | None, new: NewDraft) -> ArtifactInfo:
        page = await require_page(self._sp, person, await self._sp.get_storage(PageArtifact).get(page_id), AccessLevel.FULL)
        if new.needs is not None:
            await self._check(person, new.needs)
        where = workspace_id or page.workspace_id
        if where is None:
            raise BadRequestError("Say which workspace the files are in.")
        files, entry = await self._take(person, where, new)
        # Taking them can last, and the page may be in another workspace than its files.
        await require_workspace(self._sp, person, where, AccessLevel.FULL)
        return await self.info(person, await self._pages.update_draft(person, page_id, files=files, entry=entry, needs=new.needs))

    async def info(self, person: Person, page: PageArtifact) -> ArtifactInfo:
        level = await artifact_level(self._sp, person, page)
        if level is None:
            raise NotFoundError(MISSING)
        full = LEVEL_RANK[level] >= LEVEL_RANK[AccessLevel.FULL]
        return ArtifactInfo(
            id=page.id,
            title=page.title,
            description=page.description,
            slug=page.slug,
            url=f"/a/{page.slug}" if page.live is not None else None,
            visibility=page.visibility,
            may=level.value,
            workspace_id=page.workspace_id,
            live=page.live,
            created_at=page.created_at,
            updated_at=page.updated_at,
            preview_url=f"/a/_draft/{page.id}" if full and page.draft is not None else None,
            draft=_draft_info(page.draft) if full else None,
            versions=page.kept if full else None,
            asks_public=page.public_request if full else None,
        )

    async def get(self, person: Person, page_id: str) -> ArtifactInfo:
        return await self.info(person, await self._pages.get(person, page_id))

    async def list(self, person: Person, **filters: Any) -> tuple[list[ArtifactInfo], str | None]:
        found = await self._pages.list(person, **filters)
        infos: list[ArtifactInfo] = []
        for page in found.items:
            with contextlib.suppress(NotFoundError):    # out of reach since the list was read
                infos.append(await self.info(person, page))
        if filters.get("asked_in") is not None:
            # That a page waits for its owner is for who may change it.
            infos = [info for info in infos if info.asks_public is not None]
        return infos, found.next_cursor

    async def versions(self, person: Person, page_id: str) -> list[VersionInfo]:
        page = await require_page(self._sp, person, await self._sp.get_storage(PageArtifact).get(page_id), AccessLevel.FULL)
        rows = await self._pages.versions(person, page_id)
        return [
            VersionInfo(
                number=version.number,
                live=page.live == version.number,
                entry=version.snapshot.entry,
                files=len(version.snapshot.files),
                size=sum(file.size for file in version.snapshot.files.values()),
                needs=version.snapshot.needs,
                published_by=version.published_by,
                published_at=version.published_at,
            )
            for version in rows
        ]

    async def share(
        self,
        person: Person,
        page_id: str,
        visibility: Visibility | None,
        people: dict[str, Literal["read", "full"]] | None,
        session_id: str | None,
    ) -> ArtifactInfo:
        page = await require_page(self._sp, person, await self._sp.get_storage(PageArtifact).get(page_id), AccessLevel.OWNER)
        if people is not None:
            # One made while sign-in was off has no owner. Only an admin gets here then, and it has to have one.
            owners = page.access.owners or [owner for owner in (person.user_id,) if owner is not None]
            await set_access(
                self._sp.get_storage(PageArtifact),
                self._sp.get_storage(User),
                page_id,
                person,
                AccessUpdate(owners=owners, grants=people, public=page.access.public, rev=page.access.rev),
                what=THIS,
            )
        if visibility is not None:
            await self._pages.show_to(person, page_id, visibility, session_id=session_id)
        return await self.get(person, page_id)

    @staticmethod
    def waits(info: ArtifactInfo) -> str | None:
        if info.asks_public is not None:
            return f"Waiting for the owner to confirm. The page stays {info.visibility} until then."
        return None

    async def _take(self, person: Person, workspace_id: str, what: From) -> tuple[dict[str, PageFile], str]:
        await require_workspace(self._sp, person, workspace_id, AccessLevel.FULL)
        if what.source == "stored":
            return await from_stored_files(StoredFiles(self._sp, self._stores), person, workspace_id, what.path, entry=what.entry)
        if self._workspaces is None:
            raise BadRequestError("workspaces are not available here")
        try:
            disk = await self._workspaces.get_workspace(workspace_id)
        except ConfigError as exc:
            raise BadRequestError(exc.message) from exc
        return await from_disk(self._sp, self._stores, disk, what.path, entry=what.entry)

    async def _check(self, person: Person, needs: Sequence[Need]) -> None:
        missing: list[str] = []
        for need in needs:
            match need:
                case NeedAgent(id=aid):
                    agent = await self._sp.get_storage(Agent).get(aid)
                    if agent is None or level_of(person, agent.access) is None:
                        missing.append(f"{need.kind} {aid!r}")
                case NeedGraph(id=gid):
                    graph = await self._sp.get_storage(Graph).get(gid)
                    if graph is None or level_of(person, graph.access) is None:
                        missing.append(f"{need.kind} {gid!r}")
                case NeedCollection(id=cid, change=change):
                    collection = await self._sp.get_storage(Collection).get(cid)
                    if collection is None or level_of(person, collection.access) is None:
                        missing.append(f"{need.kind} {cid!r}")
                    elif change and LEVEL_RANK[level_of(person, collection.access)] < LEVEL_RANK[AccessLevel.FULL]:
                        missing.append(f"changing collection {cid!r}")
                case NeedTool(id=tid):
                    if not await self._has_tool(person, tid):
                        missing.append(f"tool {tid!r}")
        if missing:
            raise BadRequestError("The page asks for what is not there, or not for you: " + ", ".join(missing))

    async def _has_tool(self, person: Person, tool: str) -> bool:
        toolset, _, name = tool.rpartition("__")
        toolset_id = canonical_toolset_id(toolset)
        if not toolset or not name or tool == CALL_TOOL:
            return False
        if never_tool(toolset_id, name):
            return False
        if toolset_id == SESSION_TOOLSET_ID:    # no toolset lists these: a session brings them
            return name in [found.id for found in session_tool_descriptors()]
        use = (await toolset_use(self._sp, person, [toolset_id]))[toolset_id]
        if use is not None and name not in use:
            return False
        try:
            provider = await self._tools.get_toolset(toolset_id)
        except NotFoundError:
            return False
        except ConfigError:     # it is there, and does not work at the moment
            return True
        if provider.lists_remotely or provider.outside:
            # Asking another server for its list could take long, or fail while it is down.
            return True
        return name in [found.id async for found in provider.list_tools()]


def _draft_info(draft: Snapshot | None) -> DraftInfo | None:
    if draft is None:
        return None
    return DraftInfo(
        entry=draft.entry,
        files=len(draft.files),
        size=sum(file.size for file in draft.files.values()),
        needs=draft.needs,
        taken_at=draft.taken_at,
    )


__all__ = [
    "ArtifactInfo",
    "DraftInfo",
    "From",
    "NewArtifact",
    "NewDraft",
    "VersionInfo",
    "Workbench",
]
