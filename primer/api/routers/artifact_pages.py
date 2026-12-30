"""An artifact in the browser. Two documents: the shell, which is ours and knows who is looking, and the page itself in a
frame without an origin, whose files come from an address that is its own credential. All of it is outside /v1: a visitor may
have no session, and the frame sends no cookie.
"""

from __future__ import annotations

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, Field

from primer.access.person import Person, person_from_request
from primer.api.deps import get_storage_provider, require_auth
from primer.api.return_to import sign_in_url
from primer.api.stored_file_response import answer_bytes
from primer.artifacts.access import MISSING, artifact_level, require_page
from primer.artifacts.content import (
    CONTENT_PATH,
    REFUSED_HEADERS,
    ContentToken,
    content_headers,
    content_type,
    content_url,
    mint_content_token,
    own_hosts,
    read_artifact_sites,
    read_content_token,
)
from primer.artifacts.service import Artifacts
from primer.canvas.files import canvas_file_secret
from primer.model.access import LEVEL_RANK, AccessLevel
from primer.model.except_ import NotFoundError
from primer.model.page_artifact import Need, PageArtifact, Snapshot
from primer.model.user import User
from primer.object_store.stored_files import open_object

artifact_pages_router = APIRouter(include_in_schema=False)


class OpenedArtifact(BaseModel):
    """What the shell is told about the page it is about to frame."""

    id: str = Field(..., description="The page's id.")
    title: str = Field(..., description="What the page is called.")
    author: str | None = Field(
        ..., description="The user name of who made what is shown, empty for a visitor who is not signed in."
    )
    version: int | None = Field(..., description="The version shown, empty for the draft.")
    content_url: str = Field(..., description="Where the frame starts.")
    needs: list[Need] = Field(..., description="What the page needs when it runs.")
    viewer: str | None = Field(..., description="The user name of who is looking.")
    level: AccessLevel = Field(..., description="What this viewer may do with the page.")


def _viewer(request: Request) -> Person | None:
    """The person behind a live session, or None for a visitor with none."""
    user = getattr(request.state, "user", None)
    return person_from_request(request) if isinstance(user, User) else None


def _hosts(request: Request) -> list[str]:
    """The names this server is reached by, as the policies of the shell and the page write them."""
    return own_hosts(request.headers.get("host"), request.app.state.config.public_url)


def _shell(request: Request) -> Response:
    """The shell document, or 503 when the console build is not here."""
    # Imported inside so a test can point the console build elsewhere.
    from primer.api import _app_middleware

    try:
        html = (_app_middleware._resolve_console_dist_dir() / "artifact.html").read_text(encoding="utf-8")
    except OSError:
        return PlainTextResponse("The console is not built on this server.", status_code=503)
    # The page cannot take its frame to another site.
    frame = " ".join(f"{host}{CONTENT_PATH}" for host in _hosts(request)) or "'none'"
    policy = (
        "default-src 'none'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "font-src 'self'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        f"frame-src {frame}; "
        "base-uri 'none'; "
        "form-action 'none'; "
        "frame-ancestors 'none'"
    )
    return HTMLResponse(html, headers={"Cache-Control": "no-store", "Content-Security-Policy": policy})


def _to_sign_in(request: Request) -> Response:
    """Send the visitor to sign in, then back to the page they asked for."""
    return RedirectResponse(sign_in_url(request), status_code=302, headers={"Cache-Control": "no-store"})


@artifact_pages_router.get("/a/_client/primer.js")
async def primer_client() -> FileResponse:
    """The script a page loads to talk to the shell. The frame has no origin, so it is open to every one."""
    from primer.api import _app_middleware

    return FileResponse(
        _app_middleware._UI_DIR / "artifacts" / "primer.js",
        media_type="text/javascript",
        headers={"Access-Control-Allow-Origin": "*", "Cross-Origin-Resource-Policy": "cross-origin", "Cache-Control": "no-cache"},
    )


@artifact_pages_router.get("/a/_content/{token}/{path:path}")
async def page_file(request: Request, token: str, path: str) -> Response:
    """One file of a page. The address is the credential; a session sent along changes nothing.

    It is for the frame and for the page in it, which is another site to this one. In a tab of its own the page would be free of the
    shell's policy and could take what it knows to any site, and as a script of the console it would run with a session. Browsers say
    which it is over HTTPS and on this machine only.
    """
    wanted_as = request.headers.get("sec-fetch-dest")
    if wanted_as == "document" or (wanted_as not in (None, "iframe") and request.headers.get("sec-fetch-site") == "same-origin"):
        return _refused()
    snapshot = await _files_behind(request, token)
    if snapshot is None:
        return _refused()
    sp = get_storage_provider(request)
    stores = request.app.state.object_store_registry
    headers = content_headers(_hosts(request), token, await read_artifact_sites(sp))
    file = snapshot.files.get(path)
    if file is None:
        return PlainTextResponse("The page has no such file.", status_code=404, headers=headers)
    return answer_bytes(
        request,
        lambda start, end: open_object(stores, file.object_id, path, start=start, end=end),
        size=file.size,
        etag=f'"{file.sha256}-{file.mime_type}"',
        headers=headers,
        content={"Content-Type": content_type(file.mime_type)},
    )


@artifact_pages_router.get("/a/_open/_draft/{page_id}", response_model=OpenedArtifact)
async def open_draft(request: Request, response: Response, page_id: str) -> OpenedArtifact:
    """The draft of a page, for people who may change it."""
    response.headers["Cache-Control"] = "no-store"   # the answer holds an address that needs no session
    require_auth(request)
    sp = get_storage_provider(request)
    page = await require_page(sp, _viewer(request), await sp.get_storage(PageArtifact).get(page_id), AccessLevel.FULL)
    return await _opened(request, page, None)


@artifact_pages_router.get("/a/_open/{slug}", response_model=OpenedArtifact)
async def open_page(request: Request, response: Response, slug: str) -> OpenedArtifact:
    """The version people see of the page at an address."""
    response.headers["Cache-Control"] = "no-store"   # as above
    sp = get_storage_provider(request)
    viewer = _viewer(request)
    page = await Artifacts(sp).by_slug(slug, anonymous=viewer is None)
    if viewer is None and (page is None or await artifact_level(sp, None, page) is None):
        require_auth(request)  # the same answer for a page that does not exist
    page = await require_page(sp, viewer, page, AccessLevel.READ)
    if page.live is None:
        raise NotFoundError("This page is not published yet.")
    return await _opened(request, page, page.live)


@artifact_pages_router.get("/a/_draft/{page_id}")
async def draft_shell(request: Request, page_id: str) -> Response:
    """The shell for a draft, which is never public."""
    return _shell(request) if _viewer(request) is not None else _to_sign_in(request)


@artifact_pages_router.get("/a/{slug}")
async def page_shell(request: Request, slug: str) -> Response:
    """A signed-in visitor gets the shell for any address, and the shell says what ``_open`` answers. Anybody else gets it for a public page."""
    if _viewer(request) is None:
        sp = get_storage_provider(request)
        page = await Artifacts(sp).by_slug(slug, anonymous=True)
        if page is None or await artifact_level(sp, None, page) is None:
            return _to_sign_in(request)
    return _shell(request)


async def _opened(request: Request, page: PageArtifact, number: int | None) -> OpenedArtifact:
    """The answer for a page the caller may open, with a content address minted for what they see."""
    sp = get_storage_provider(request)
    viewer = _viewer(request)
    snapshot = await Artifacts(sp).snapshot(page, number)

    author = None
    if viewer is not None and snapshot.taken_by is not None:
        author_row = await sp.get_storage(User).get(snapshot.taken_by)
        author = author_row.username if author_row is not None else None

    token = mint_content_token(
        canvas_file_secret(request.app.state),
        page_id=page.id,
        version=number,
        viewer=viewer.user_id if viewer else None,
        epoch=request.state.user.session_epoch if viewer else 0,
    )
    level = await artifact_level(sp, viewer, page)
    return OpenedArtifact(
        id=page.id,
        title=page.title,
        author=author,
        version=number,
        content_url=content_url(token, snapshot.entry),
        needs=snapshot.needs,
        viewer=request.state.user.username if viewer else None,
        level=level,
    )


def _refused() -> Response:
    """The one answer for every refusal of a page's file."""
    return PlainTextResponse(MISSING, status_code=404, headers=REFUSED_HEADERS)


async def _files_behind(request: Request, token: str) -> Snapshot | None:
    """The files a content address opens. Who is looking is asked for again on every file, so a page that is taken back, or a
    viewer who is, stops at the next one.
    """
    sp = get_storage_provider(request)
    named = read_content_token(canvas_file_secret(request.app.state), token)
    page = await sp.get_storage(PageArtifact).get(named.page_id) if named is not None else None
    known, viewer = await _named_viewer(request, named) if named is not None else (False, None)
    if named is None or page is None or not known:
        return None
    level = await artifact_level(sp, viewer, page)
    if named.version is None:
        allowed = page.draft is not None and level is not None and LEVEL_RANK[level] >= LEVEL_RANK[AccessLevel.FULL]
    else:
        allowed = page.live is not None and named.version in page.kept and level is not None
    if not allowed:
        return None
    return await Artifacts(sp).snapshot(page, named.version)


async def _named_viewer(request: Request, named: ContentToken) -> tuple[bool, Person | None]:
    """Whether the viewer a content token names may still look, and who it is: nobody for a visitor. Never the cookie's person: the
    frame's requests may or may not carry one.
    """
    if not request.app.state.config.auth.enabled:
        return True, Person(None, "system")
    if named.viewer is None:
        return True, None
    user = await get_storage_provider(request).get_storage(User).get(named.viewer)
    if user is None or user.disabled or user.session_epoch != named.epoch:
        return False, None
    return True, Person(user.id, user.role)


__all__ = ["OpenedArtifact", "artifact_pages_router"]
