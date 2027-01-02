"""MCP toolset OAuth sign-in routes, acting for the caller; a toolset the caller may not use answers like a missing one.

A browser sign-in is the caller's own (use); a client-credentials row is shared and needs FULL to change.
The callback is public, so the sign-in is bound to the starting browser by a ``SameSite=Lax`` nonce cookie (Lax survives
the provider's top-level redirect); only its digest is kept and a wrong cookie is ``invalid_state``.
"""

from __future__ import annotations

from primer.api.route_tools import is_trusted_route_tool_scope, route_tool

import secrets
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from primer.api.deps import get_mcp_oauth, get_storage_provider
from primer.api.errors import _problem_response, common_responses
from primer.api.ws_origin import same_origin
from primer.artifacts.content import own_hosts
from primer.access.person import Person, person_from_request
from primer.access.policy import level_of, require
from primer.access.tools import may_use_toolset
from primer.api.registries.provider_registry import RESERVED_TOOLSET_IDS
from primer.model.access import LEVEL_RANK, AccessLevel
from primer.model.except_ import BadRequestError, NotFoundError
from primer.model.provider import Toolset, ToolsetProviderType
from primer.toolset.oauth.service import (
    PENDING_TTL,
    OAuthTarget,
    SignInError,
    SignInStart,
    ToolsetAuthStatus,
    ToolsetOAuthService,
)


mcp_oauth_public_router = APIRouter(tags=["toolset OAuth"])
mcp_oauth_router = APIRouter(tags=["toolset OAuth"])

def _missing(toolset_id: str) -> NotFoundError:
    return NotFoundError(f"Toolset {toolset_id!r} does not exist")


async def _stored_toolset(toolset_id: str, storage_provider) -> Toolset:
    toolset = await storage_provider.get_storage(Toolset).get(toolset_id)
    if toolset is None:
        raise _missing(toolset_id)
    return toolset


async def _require_use(storage_provider, person: Person, toolset: Toolset) -> None:
    """A toolset the person may not use answers exactly like a missing one."""
    assert toolset.id is not None
    if not await may_use_toolset(storage_provider, person, toolset.id):
        raise _missing(toolset.id)


async def _require_sign_in_rights(storage_provider, person: Person, toolset: Toolset, target: OAuthTarget | None) -> None:
    """Who may connect or disconnect: FULL on the toolset for the shared client-credentials sign-in, use of the toolset for anything else (a
    browser sign-in is the caller's own)."""
    if target is not None and not target.per_user:
        require(person, toolset.access, AccessLevel.FULL, what=f"Toolset {toolset.id!r}")
    else:
        await _require_use(storage_provider, person, toolset)


def _browser_address(request: Request) -> str:
    """Where the person has primer open: what their browser says (``Origin``), which a proxy in between does not change,
    when the request comes from a page of ours. Else the address the request was sent to."""
    page = urlsplit(request.headers.get("origin", ""))
    # No page can write Sec-Fetch-Site (a script can: see start_sign_in), and it beats a Host that a proxy rewrote. A browser
    # leaves it out over plain HTTP, where the host is compared.
    site = request.headers.get("sec-fetch-site")
    ours = site == "same-origin" if site else same_origin(request)
    if ours and page.scheme in ("http", "https") and own_hosts(page.netloc, None):
        return f"{page.scheme}://{page.netloc}"
    return str(request.base_url)


def _redirect_uri(service: ToolsetOAuthService, request: Request, toolset_id: str) -> str:
    return service.redirect_uri(toolset_id, request_base_url=_browser_address(request))


#: The cookie that binds a browser sign-in to the browser that started it (see the module docstring).
SIGN_IN_COOKIE = "primer_mcp_oauth"


def _cookie_options(request: Request, redirect_uri: str) -> dict:
    """The binding cookie: callback path only, HttpOnly, Lax, ``Secure`` when the callback or deployment is https."""
    config = getattr(request.app.state, "config", None)
    cookie_secure = bool(getattr(getattr(config, "auth", None), "cookie_secure", False))
    return {
        "path": urlsplit(redirect_uri).path,
        "httponly": True,
        "samesite": "lax",
        "secure": urlsplit(redirect_uri).scheme == "https" or cookie_secure,
    }


def console_return_url(toolset_id: str, code: str | None = None) -> str:
    """The toolset's page in the console, which shows the state; ``code`` is why a sign-in did not complete."""
    page = f"/console/platform/toolsets/{quote(toolset_id, safe='')}"
    return page if code is None else f"{page}?sign_in_error={quote(code, safe='')}"


@mcp_oauth_router.post(
    "/toolsets/{toolset_id}/oauth/start",
    response_model=SignInStart,
    responses=common_responses(400, 403, 404, 409, 500, 502, 504),
)
@route_tool(scoped_id="toolset_oauth__start_toolset_sign_in")
async def start_toolset_sign_in(
    request: Request,
    response: Response,
    toolset_id: str = Path(...),
    storage_provider=Depends(get_storage_provider),
    service: ToolsetOAuthService = Depends(get_mcp_oauth),
) -> SignInStart:
    """Start the caller's own browser sign-in (any full user who may use the toolset), or connect the shared client-credentials one (FULL on
    the toolset), which connects at once. A browser sign-in answers the authorize URL and sets the ``primer_mcp_oauth`` cookie, which binds the
    sign-in to this browser: the callback refuses one that does not carry it. Without PRIMER_PUBLIC_URL only FULL on the toolset may make or
    replace its client registration: below it, the first start is a 409, and so is one from another address than the registered one (a static
    client registers nothing)."""
    person = person_from_request(request)
    if toolset_id in RESERVED_TOOLSET_IDS:
        toolset = Toolset(id=toolset_id, provider=ToolsetProviderType.INTERNAL)
        target = None
    else:
        toolset = await _stored_toolset(toolset_id, storage_provider)
        target = OAuthTarget.from_toolset(toolset, person)
        await _require_sign_in_rights(storage_provider, person, toolset, target)
    if target is None:
        raise BadRequestError("this toolset has no OAuth settings (its Authentication is None or Header)")
    if target.oauth.grant == "client_credentials":
        status = await service.connect_client_credentials(target, connected_by=person.user_id)
        return SignInStart(authorize_url=None, redirect_uri=None, expires_at=None, status=status)
    if is_trusted_route_tool_scope(request.scope):
        # Only the browser that starts a sign-in can finish it, and a tool's call comes from none.
        raise BadRequestError(
            f"a browser sign-in starts in the person's own browser, not with a tool: write <Connect toolset=\"{toolset_id}\" /> on a "
            f"line of your answer, which the console draws as a Connect button, or send them to Toolsets > {toolset_id} > Connect"
        )
    redirect_uri = _redirect_uri(service, request, toolset_id)
    binding = secrets.token_urlsafe(32)
    level = level_of(person, toolset.access)
    may_register = level is not None and LEVEL_RANK[level] >= LEVEL_RANK[AccessLevel.FULL]
    started = await service.start_sign_in(
        target, redirect_uri=redirect_uri, started_by=person.user_id, browser_binding=binding, may_register=may_register,
    )
    response.set_cookie(SIGN_IN_COOKIE, binding, max_age=int(PENDING_TTL.total_seconds()), **_cookie_options(request, redirect_uri))
    return started


@mcp_oauth_public_router.get(
    "/toolsets/{toolset_id}/oauth/callback",
    responses=common_responses(400, 500, 502, 504),
)
@route_tool(scoped_id="toolset_oauth__complete_toolset_sign_in")
async def complete_toolset_sign_in(
    request: Request,
    toolset_id: str = Path(...),
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    error_description: str | None = Query(default=None),
    storage_provider=Depends(get_storage_provider),
    service: ToolsetOAuthService = Depends(get_mcp_oauth),
):
    """Finish a browser sign-in (public: the authorization server sends the browser here). It must come back to the browser that started it: a
    request without that browser's ``primer_mcp_oauth`` cookie is ``invalid_state``, and the sign-in stays open for its own browser. The tokens are
    the sign-in of the person who started it, written only when that person still exists, is enabled and full, and may still use the toolset, and
    when no other person is signed in on this request (Decision 5); otherwise ``invalid_state`` and nothing is written."""
    del error_description
    toolset = await storage_provider.get_storage(Toolset).get(toolset_id)
    wants_html = "text/html" in request.headers.get("accept", "")
    cookie = _cookie_options(request, _redirect_uri(service, request, toolset_id))
    try:
        status = await service.complete_sign_in(
            toolset,
            toolset_id=toolset_id,
            state=state or "",
            code=code,
            error=error,
            browser_binding=request.cookies.get(SIGN_IN_COOKIE),
            caller=person_from_request(request),
        )
    except SignInError as exc:
        spent = exc.code != "invalid_state"             # the binding matched and the sign-in was taken: its cookie has done its job
        if toolset is None:
            exc = SignInError("invalid_state", toolset_id)
        answer: Response
        if wants_html:
            answer = RedirectResponse(console_return_url(toolset_id, exc.code), status_code=303)
        else:
            answer = _problem_response(
                request=request,
                status=400,
                type_uri="/errors/mcp-oauth-sign-in",
                title="MCP OAuth Sign-in Failed",
                detail=str(exc),
                extensions={"code": exc.code},
            )
        if spent:
            answer.delete_cookie(SIGN_IN_COOKIE, **cookie)
        return answer
    if wants_html:
        answer = RedirectResponse(console_return_url(toolset_id), status_code=303)
    else:
        answer = JSONResponse({"ok": True, "toolset_id": toolset_id, "status": status.model_dump(mode="json")})
    answer.delete_cookie(SIGN_IN_COOKIE, **cookie)
    return answer


@mcp_oauth_router.get(
    "/toolsets/{toolset_id}/oauth/status",
    response_model=ToolsetAuthStatus,
    responses=common_responses(403, 404, 500),
)
@route_tool(scoped_id="toolset_oauth__toolset_sign_in_status")
async def toolset_sign_in_status(
    request: Request,
    toolset_id: str = Path(...),
    storage_provider=Depends(get_storage_provider),
    service: ToolsetOAuthService = Depends(get_mcp_oauth),
) -> ToolsetAuthStatus:
    """The caller's own sign-in status (the shared one for client credentials), for anyone who may use the toolset."""
    person = person_from_request(request)
    if toolset_id in RESERVED_TOOLSET_IDS:
        # Built-in toolsets have no storage row: there is no access to check.
        toolset = Toolset(id=toolset_id, provider=ToolsetProviderType.INTERNAL)
    else:
        toolset = await _stored_toolset(toolset_id, storage_provider)
        await _require_use(storage_provider, person, toolset)
    # Any other address is known only at the start: a browser's GET does not say which one it has open.
    shown = _redirect_uri(service, request, toolset_id) if service.has_public_url else None
    return await service.status(toolset, person, redirect_uri=shown)


@mcp_oauth_router.post(
    "/toolsets/{toolset_id}/oauth/disconnect",
    response_model=ToolsetAuthStatus,
    responses=common_responses(403, 404, 500, 502, 504),
)
@route_tool(scoped_id="toolset_oauth__disconnect_toolset_sign_in")
async def disconnect_toolset_sign_in(
    request: Request,
    toolset_id: str = Path(...),
    storage_provider=Depends(get_storage_provider),
    service: ToolsetOAuthService = Depends(get_mcp_oauth),
) -> ToolsetAuthStatus:
    """End the caller's own browser sign-in (other people's stay), or the shared client-credentials one (FULL on the toolset)."""
    person = person_from_request(request)
    toolset = await _stored_toolset(toolset_id, storage_provider)
    await _require_sign_in_rights(storage_provider, person, toolset, OAuthTarget.from_toolset(toolset, person))
    return await service.disconnect(toolset, person)


__all__ = ["SIGN_IN_COOKIE", "console_return_url", "mcp_oauth_public_router", "mcp_oauth_router"]
