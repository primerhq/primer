"""Pages people and agents make: their drafts, their versions, and who may open them."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Body, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from primer.access.person import person_from_request
from primer.access.service import AccessUpdate, AccessView, get_access_view, set_access
from primer.api.deps import get_provider_registry, get_storage_provider, get_workspace_registry
from primer.api.errors import common_responses
from primer.api.route_tools import route_tool
from primer.api.routers.artifact_passes import viewer_of
from primer.artifacts.access import require_page
from primer.artifacts.service import Artifacts
from primer.artifacts.workbench import ArtifactInfo, NewArtifact, NewDraft, VersionInfo, Workbench
from primer.model.access import AccessLevel
from primer.model.page_artifact import NOT_PUBLIC, PageArtifact, Visibility
from primer.model.user import User

artifacts_router = APIRouter(tags=["artifacts"])


def _bench(request: Request) -> Workbench:
    return Workbench(
        get_storage_provider(request),
        request.app.state.object_store_registry,
        get_workspace_registry(request),
        get_provider_registry(request),
    )


def _pages(request: Request) -> Artifacts:
    return Artifacts(get_storage_provider(request))


class CreateArtifact(NewArtifact):
    """Body of ``POST /artifacts``: a page to make, and the workspace it belongs to."""

    workspace_id: str = Field(description="The workspace of the files, where the page belongs then.")


class UpdateDraft(NewDraft):
    """Body of ``PUT /artifacts/{id}/draft``: the files of the next draft."""

    workspace_id: str | None = Field(default=None, description="The workspace of the files; the page's own when left out.")


class ChangeArtifact(BaseModel):
    """Body of ``PATCH /artifacts/{id}``: what a page is called and where it lives."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, description="A new title.")
    slug: str | None = Field(default=None, description="A new address after /a/; only before the page was ever published.")
    description: str | None = Field(default=None, description="A new short line about it.")


class ActivateVersion(BaseModel):
    """Body of ``POST /artifacts/{id}/activate``."""

    model_config = ConfigDict(extra="forbid")

    number: int = Field(..., ge=1, description="The version people see from now on.")


class ShowArtifact(BaseModel):
    """Body of ``PUT /artifacts/{id}/visibility``."""

    model_config = ConfigDict(extra="forbid")

    visibility: Visibility = Field(description="Who may open it; public waits for an owner to confirm.")


class AnswerPublic(BaseModel):
    """Body of ``POST /artifacts/{id}/public``."""

    model_config = ConfigDict(extra="forbid")

    decision: Literal["confirm", "refuse"] = Field(description="Whether the page opens to anybody from now on.")


class ArtifactListing(BaseModel):
    """One page of a person's pages."""

    items: list[ArtifactInfo] = Field(description="The pages, newest first.")
    next_cursor: str | None = Field(default=None, description="Pass it as ``cursor`` for the next page; null on the last.")


@artifacts_router.get(
    "/artifacts",
    response_model=ArtifactListing,
    summary="List the pages you may open",
    responses=common_responses(400, 403, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("artifacts__list_artifacts",))
async def list_artifacts(
    request: Request,
    workspace_id: str | None = Query(None, description="Only those made in this workspace."),
    asked_in: str | None = Query(None, description="Only those this session asked to make public, while they wait."),
    cursor: str | None = Query(None, description="The ``next_cursor`` of the previous page."),
    limit: int = Query(50, ge=1, le=50, description="The most pages one page answers."),
) -> ArtifactListing:
    person = person_from_request(request)
    items, next_cursor = await _bench(request).list(person, workspace_id=workspace_id, asked_in=asked_in, cursor=cursor, limit=limit)
    return ArtifactListing(items=items, next_cursor=next_cursor)


@artifacts_router.post(
    "/artifacts",
    response_model=ArtifactInfo,
    status_code=201,
    summary="Make a page from a workspace's files",
    responses=common_responses(400, 403, 404, 409, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("artifacts__create_artifact",))
async def create_artifact(request: Request, body: CreateArtifact = Body(...)) -> ArtifactInfo:
    person = person_from_request(request)
    return await _bench(request).create(person, body.workspace_id, body)


@artifacts_router.get(
    "/artifacts/{artifact_id}",
    response_model=ArtifactInfo,
    summary="Show one page",
    responses=common_responses(403, 404, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("artifacts__get_artifact",))
async def get_artifact(request: Request, artifact_id: str = Path(...)) -> ArtifactInfo:
    person = person_from_request(request)
    return await _bench(request).get(person, artifact_id)


@artifacts_router.delete(
    "/artifacts/{artifact_id}",
    status_code=204,
    summary="Delete a page and all of its versions",
    responses=common_responses(403, 404, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("artifacts__delete_artifact",))
async def delete_artifact(request: Request, artifact_id: str = Path(...)) -> None:
    person = person_from_request(request)
    await _pages(request).delete(person, artifact_id)


@artifacts_router.put(
    "/artifacts/{artifact_id}/draft",
    response_model=ArtifactInfo,
    summary="Set a page's draft",
    responses=common_responses(400, 403, 404, 409, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("artifacts__update_draft",))
async def update_draft(request: Request, artifact_id: str = Path(...), body: UpdateDraft = Body(...)) -> ArtifactInfo:
    person = person_from_request(request)
    return await _bench(request).update_draft(person, artifact_id, body.workspace_id, body)


@artifacts_router.post(
    "/artifacts/{artifact_id}/publish",
    response_model=ArtifactInfo,
    summary="Publish a page's draft as the next version",
    responses=common_responses(400, 403, 404, 409, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("artifacts__publish_artifact",))
async def publish_artifact(request: Request, artifact_id: str = Path(...)) -> ArtifactInfo:
    person = person_from_request(request)
    await _pages(request).publish(person, artifact_id)
    return await _bench(request).get(person, artifact_id)


@artifacts_router.post(
    "/artifacts/{artifact_id}/unpublish",
    response_model=ArtifactInfo,
    summary="Stop showing any published version",
    responses=common_responses(403, 404, 409, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("artifacts__unpublish_artifact",))
async def unpublish_artifact(request: Request, artifact_id: str = Path(...)) -> ArtifactInfo:
    person = person_from_request(request)
    await _pages(request).unpublish(person, artifact_id)
    return await _bench(request).get(person, artifact_id)


@artifacts_router.post(
    "/artifacts/{artifact_id}/activate",
    response_model=ArtifactInfo,
    summary="Make a kept version the one people see",
    responses=common_responses(403, 404, 409, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("artifacts__activate_version",))
async def activate_version(request: Request, artifact_id: str = Path(...), body: ActivateVersion = Body(...)) -> ArtifactInfo:
    person = person_from_request(request)
    await _pages(request).activate(person, artifact_id, body.number)
    return await _bench(request).get(person, artifact_id)


@artifacts_router.put(
    "/artifacts/{artifact_id}/visibility",
    response_model=ArtifactInfo,
    summary="Set who may open a page",
    responses=common_responses(403, 404, 500),
)
@route_tool(mapping_state="curated", curated_tool_ids=("artifacts__set_artifact_access",))
async def set_artifact_access(request: Request, artifact_id: str = Path(...), body: ShowArtifact = Body(...)) -> ArtifactInfo:
    person = person_from_request(request)
    return await _bench(request).share(person, artifact_id, body.visibility, None, None)


@artifacts_router.patch(
    "/artifacts/{artifact_id}",
    response_model=ArtifactInfo,
    summary="Change a page's title, address or description",
    responses=common_responses(400, 403, 404, 409, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def change_artifact(request: Request, artifact_id: str = Path(...), body: ChangeArtifact = Body(...)) -> ArtifactInfo:
    person = person_from_request(request)
    await _pages(request).change(person, artifact_id, slug=body.slug, title=body.title, description=body.description)
    return await _bench(request).get(person, artifact_id)


@artifacts_router.get(
    "/artifacts/{artifact_id}/versions",
    response_model=list[VersionInfo],
    summary="List a page's kept versions",
    responses=common_responses(403, 404, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def list_versions(request: Request, artifact_id: str = Path(...)) -> list[VersionInfo]:
    person = person_from_request(request)
    return await _bench(request).versions(person, artifact_id)


@artifacts_router.get(
    "/artifacts/{artifact_id}/access",
    response_model=AccessView,
    summary="Show who a page is shared with",
    responses=common_responses(403, 404, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def get_artifact_access(request: Request, artifact_id: str = Path(...)) -> AccessView:
    sp = get_storage_provider(request)
    person = person_from_request(request)
    await require_page(sp, person, await sp.get_storage(PageArtifact).get(artifact_id), AccessLevel.OWNER)
    return await get_access_view(sp.get_storage(PageArtifact), sp.get_storage(User), artifact_id, person, what="This page")


@artifacts_router.put(
    "/artifacts/{artifact_id}/access",
    response_model=AccessView,
    summary="Change who a page is shared with",
    responses=common_responses(403, 404, 409, 422, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def set_artifact_sharing(request: Request, artifact_id: str = Path(...), body: AccessUpdate = Body(...)) -> AccessView:
    sp = get_storage_provider(request)
    person = person_from_request(request)
    page = await require_page(sp, person, await sp.get_storage(PageArtifact).get(artifact_id), AccessLevel.OWNER)
    # Taken from everybody signed in, it is taken from everybody else in the same write. One that only waits to go public goes on waiting.
    closed = {name: value for name, value in NOT_PUBLIC.items() if page.access.public or name != "public_request"}
    return await set_access(
        sp.get_storage(PageArtifact),
        sp.get_storage(User),
        artifact_id,
        person,
        body,
        what="This page",
        also=None if body.public else closed,
    )


@artifacts_router.post(
    "/artifacts/{artifact_id}/public",
    response_model=ArtifactInfo,
    summary="Say yes or no to opening a page to anybody",
    responses=common_responses(403, 404, 409, 500),
)
@route_tool(mapping_state="skip", skip_code="human_sign_in")
async def answer_public(request: Request, artifact_id: str = Path(...), body: AnswerPublic = Body(...)) -> ArtifactInfo:
    """An owner's yes or no to a page that asks to open without a sign-in. Only they themselves can give it, in the console."""
    person = viewer_of(request)
    await _pages(request).answer_public(person, artifact_id, body.decision == "confirm")
    return await _bench(request).get(person, artifact_id)


__all__ = ["artifacts_router"]
