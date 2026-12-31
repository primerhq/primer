"""What a page may call, asked before the request's body is read.

A call with a page's pass has to be for something its viewer allowed and the version they see asks for. That and every call of a run
that a page started is held to what no page ever does (:mod:`primer.artifacts.never`). The run needs no item: it acts as the person who
allowed the page to start it, as any run does. Who is asking, :mod:`primer.api.middleware.auth` has found out by now, and what that person may do the routes check themselves.
"""

from __future__ import annotations

import re
from typing import NamedTuple

from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import compile_path, get_route_path
from starlette.types import ASGIApp, Receive, Scope, Send

from primer.api.errors import _problem_response
from primer.api.route_tools import _walk_api_routes
from primer.artifacts.needs import allows, item_for
from primer.artifacts.never import never_route
from primer.artifacts.passes import Holder


#: What only a page calls. Each of these looks for the item itself, because it stands in the body.
PAGE_CALLS = "/v1/page/"


class _Route(NamedTuple):
    regex: re.Pattern[str]
    methods: frozenset[str]
    template: str
    #: The tags by method, for the methods the API's description has. A route it leaves out is no page's.
    tags: dict[str, frozenset[str]]


class ArtifactGate:
    """Refuses a page's call that is not for a page, or that its viewer did not allow. Every other request passes untouched."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        state = scope.get("state") if scope["type"] in ("http", "websocket") else None
        holder: Holder | None = getattr(state, "page_pass", None)
        bad = getattr(state, "bad_page_pass", False)
        if holder is None and not bad and getattr(getattr(state, "actor", None), "artifact_id", None) is None:
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.close", "code": 4403, "reason": "forbidden"})
            return
        if bad:     # nothing ran, so the shell can fetch a new pass and send the call again
            refusal = page_refusal(scope, "pass-not-good", "The page's pass is too old, or what it stood for changed.", status=401)
        else:
            refusal = _refusal(scope, holder)
        await (refusal or self.app)(scope, receive, send)


def _refusal(scope: Scope, holder: Holder | None) -> Response | None:
    method, path = scope["method"], get_route_path(scope)
    route = next((r for r in _routes(scope["app"]) if method in r.methods and r.regex.match(path)), None)
    if route is not None and holder is not None and route.template.startswith(PAGE_CALLS):
        return None
    if route is None or method not in route.tags or never_route(method, route.template, route.tags[method]):
        return page_refusal(scope, "not-allowed", "A page may not do this, whatever its viewer allowed.")
    if holder is None or all(
        allows(items, method=method, template=route.template, path=path) for items in (holder.items, holder.needs)
    ):
        return None
    missing = item_for(method, route.template, path).model_dump(mode="json")
    return page_refusal(scope, "missing-item", "The page did not ask its viewer for this.", missing=[missing])


def page_refusal(scope: Scope, code: str, detail: str, *, status: int = 403, **more: object) -> Response:
    """A refusal the shell can act on: what is wrong stands in ``code``."""
    kind, title = ("authentication-failed", "Authentication Failed") if status == 401 else ("forbidden", "Forbidden")
    return _problem_response(
        request=Request(scope), status=status, type_uri=f"/errors/{kind}", title=title, detail=detail,
        extensions={"code": code, **more}, headers={"Cache-Control": "no-store"},
    )


def _routes(app: FastAPI) -> list[_Route]:
    """The API's routes in the order they are matched in, made once for each description of the API."""
    schema = app.openapi()
    made = getattr(app.state, "artifact_gate_routes", None)
    if made is not None and made[0] is schema:
        return made[1]
    routes = []
    for full_path, route, _ in _walk_api_routes(app.routes):
        regex, template, _ = compile_path(full_path)
        described = schema["paths"].get(template, {})
        methods = frozenset(route.methods or ())
        tags = {m: frozenset(described[m.lower()].get("tags", ())) for m in methods if m.lower() in described}
        routes.append(_Route(regex, methods, template, tags))
    app.state.artifact_gate_routes = (schema, routes)
    return routes


__all__ = ["ArtifactGate", "page_refusal"]
