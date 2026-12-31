"""What a person allowed pages, for them to look at and take back, and the other sites an admin lets every page use."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Body, Path, Request
from pydantic import BaseModel, ConfigDict, Field

from primer.api.deps import get_storage_provider
from primer.api.errors import common_responses
from primer.api.route_tools import route_tool
from primer.api.routers.artifact_passes import viewer_of
from primer.artifacts.access import artifact_level
from primer.artifacts.content import read_artifact_sites, write_artifact_sites
from primer.artifacts.passes import NO_SIGN_IN, take_back
from primer.model.page_artifact import (
    ARTIFACT_SITES_ID,
    ArtifactPermission,
    ArtifactSites,
    Need,
    PageArtifact,
)
from primer.storage.migrations._rows import iter_rows
from primer.storage.q import Q

artifact_permissions_router = APIRouter(tags=["artifact-settings"])
artifact_sites_router = APIRouter(tags=["artifact-settings"])


class AllowedPage(BaseModel):
    """A page a person allowed to use primer as them."""

    artifact_id: str = Field(description="The page that may.")
    title: str | None = Field(
        default=None,
        description="What the page is called; empty when they cannot open it any more, or it is gone.",
    )
    url: str | None = Field(
        default=None,
        description="Where it opens, as a path on this server; empty as well while nothing is published.",
    )
    items: list[Need] = Field(description="What they allowed.")
    given_at: datetime = Field(description="When they allowed it.")


@artifact_permissions_router.get(
    "/artifact_permissions",
    response_model=list[AllowedPage],
    summary="List the pages you allowed to use primer as you",
    responses=common_responses(403, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def list_artifact_permissions(request: Request) -> list[AllowedPage]:
    """Every page a person allowed, newest first, with the name and the address only while they may open it."""
    sp = get_storage_provider(request)
    person = viewer_of(request)
    storage = sp.get_storage(ArtifactPermission)
    predicate = Q(ArtifactPermission).where("viewer", person.user_id or NO_SIGN_IN).build()
    allowed: list[AllowedPage] = []
    async for row in iter_rows(storage, predicate=predicate):
        page = await sp.get_storage(PageArtifact).get(row.artifact_id)
        if page is not None and await artifact_level(sp, person, page) is not None:
            title, url = page.title, f"/a/{page.slug}" if page.live is not None else None
        else:
            title, url = None, None
        allowed.append(AllowedPage(artifact_id=row.artifact_id, title=title, url=url, items=row.items, given_at=row.given_at))
    allowed.sort(key=lambda shown: shown.given_at, reverse=True)
    return allowed


@artifact_permissions_router.delete(
    "/artifact_permissions/{artifact_id}",
    status_code=204,
    summary="Take back what you allowed a page",
    responses=common_responses(403, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def delete_artifact_permission(request: Request, artifact_id: str = Path(...)) -> None:
    """The page may do nothing as this person any more, from its next call on. Nothing allowed is an answer too."""
    await take_back(get_storage_provider(request), artifact_id, viewer_of(request).user_id)


class ArtifactSitesBody(ArtifactSites):
    """``PUT /v1/artifact_sites``: every list. One that is left out is emptied."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = Field(default=ARTIFACT_SITES_ID, description="Ignored: there is one row.")


@artifact_sites_router.get(
    "/artifact_sites",
    response_model=ArtifactSites,
    summary="Read the other sites pages may use",
    responses=common_responses(403, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def get_artifact_sites(request: Request) -> ArtifactSites:
    return await read_artifact_sites(get_storage_provider(request))


@artifact_sites_router.put(
    "/artifact_sites",
    response_model=ArtifactSites,
    summary="Set the other sites pages may use",
    responses=common_responses(403, 409, 422, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def put_artifact_sites(request: Request, body: ArtifactSitesBody = Body(...)) -> ArtifactSites:
    stored = ArtifactSites.model_validate({**body.model_dump(exclude={"id"}), "id": ARTIFACT_SITES_ID})
    return await write_artifact_sites(get_storage_provider(request), stored)


__all__ = ["artifact_permissions_router", "artifact_sites_router"]
