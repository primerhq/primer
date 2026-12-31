"""What a viewer allows a page, and the pass the page's calls carry. The shell asks for both with the viewer's session; the page can ask
for neither.
"""

from __future__ import annotations

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field

from primer.access.person import Person, person_from_request
from primer.api.deps import get_storage_provider, require_auth
from primer.api.middleware.artifact_gate import page_refusal
from primer.api.routers._api_tokens_shared import is_bearer_origin
from primer.artifacts.access import MISSING, may_see
from primer.artifacts.needs import more_than
from primer.artifacts.passes import PASS_TTL_S, Pass, allow, mint_pass, permission_of, take_back
from primer.artifacts.service import Artifacts
from primer.canvas.files import canvas_file_secret
from primer.model.except_ import AccessDeniedError, ConflictError, NotFoundError
from primer.model.page_artifact import Need, PageArtifact

artifact_passes_router = APIRouter(include_in_schema=False)


class ShownVersion(BaseModel):
    """What the viewer has on the screen."""

    version: int | None = Field(..., description="The version shown, empty for the draft.")


class Allowed(ShownVersion):
    """What the viewer said yes to."""

    needs: list[Need] = Field(..., description="What the viewer was asked: all that stood on the screen, and nothing else.")


class PagePass(BaseModel):
    """What the shell sends along with each call of the page."""

    token: str = Field(..., description="The bearer token.")
    expires_in: int = Field(..., description="Seconds it is good for. Not a time of day: the viewer's clock may be wrong.")
    live: int | None = Field(..., description="The version people see now. Another one than is shown: there is a newer one to load.")


def viewer_of(request: Request) -> Person:
    """The person with a session at the shell: never a token, never a page, and no other site that has them signed in."""
    require_auth(request)
    if is_bearer_origin(request) or request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
        raise AccessDeniedError("Only the viewer can do this, where the page is open.")
    return person_from_request(request)


async def _asked(request: Request, viewer: Person, page_id: str, version: int | None) -> tuple[PageArtifact, list[Need]]:
    """The page the viewer has open, and what that version asks for."""
    sp = get_storage_provider(request)
    page = await sp.get_storage(PageArtifact).get(page_id)
    if page is None or not await may_see(sp, viewer, page, version):
        raise NotFoundError(MISSING)
    return page, (await Artifacts(sp).snapshot(page, version)).needs


@artifact_passes_router.post("/a/_permission/{page_id}", status_code=204)
async def allow_page(request: Request, page_id: str, body: Allowed) -> None:
    """The viewer allows the page what they were asked. That is no longer what is missing when the draft changed or another tab took a
    permission back meanwhile: then nothing is allowed, and the shell asks again.
    """
    viewer = viewer_of(request)
    page, needs = await _asked(request, viewer, page_id, body.version)
    sp = get_storage_provider(request)
    given = await permission_of(sp, page.id, viewer.user_id)
    missing = more_than(needs, given.items if given is not None else [])
    if not missing:     # another tab was first
        return
    if missing != body.needs:
        raise ConflictError("The page asks for something else now.")
    await allow(sp, page.id, missing, viewer.user_id)


@artifact_passes_router.get("/a/_permission/{page_id}", response_model=list[Need])
async def allowed_so_far(request: Request, response: Response, page_id: str) -> list[Need]:
    """What the viewer allows the page now."""
    response.headers["Cache-Control"] = "no-store"
    given = await permission_of(get_storage_provider(request), page_id, viewer_of(request).user_id)
    return given.items if given is not None else []


@artifact_passes_router.delete("/a/_permission/{page_id}", status_code=204)
async def take_permission_back(request: Request, page_id: str) -> None:
    """The viewer allows the page nothing any more, also when they cannot open it any longer."""
    await take_back(get_storage_provider(request), page_id, viewer_of(request).user_id)


@artifact_passes_router.post("/a/_pass/{page_id}", response_model=PagePass)
async def page_pass(request: Request, response: Response, page_id: str, body: ShownVersion) -> PagePass | Response:
    """A pass for the page's next calls, or what the viewer has to be asked first."""
    viewer = viewer_of(request)
    page, needs = await _asked(request, viewer, page_id, body.version)
    given = await permission_of(get_storage_provider(request), page.id, viewer.user_id)
    missing = more_than(needs, given.items if given is not None else [])
    if given is None or missing:
        return page_refusal(
            request.scope, "permission-needed", "The viewer has not allowed this page to use primer.",
            missing=[need.model_dump(mode="json") for need in missing],
        )
    claim = Pass(
        page_id=page.id, version=body.version, viewer=viewer.user_id, given_at=given.given_at.isoformat(),
        epoch=request.state.user.session_epoch,
    )
    response.headers["Cache-Control"] = "no-store"
    return PagePass(
        token=mint_pass(canvas_file_secret(request.app.state), claim),
        expires_in=PASS_TTL_S,
        live=page.live,
    )


__all__ = ["artifact_passes_router", "viewer_of"]
