"""App-wide request-body size limit, needed because FastAPI reads the whole body before any dependency, auth included.

:class:`BodySizeLimitMiddleware` refuses an over-cap ``Content-Length`` before the route runs and counts received bytes,
so chunked bodies are cut too (a Starlette 413, which FastAPI re-raises). An anonymous caller also gets
``anonymous_max_body_bytes``; with no auth layer the route caps apply.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Sequence

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from primer.api.config import RequestLimitsConfig
from primer.api.errors import payload_too_large_response
from primer.api.version import API_VERSION
from primer.model.canvas import MAX_EVENT_BODY_BYTES, MAX_OPS_BODY_BYTES


class _BodyTooLarge(HTTPException):
    def __init__(self, limit: int) -> None:
        super().__init__(
            status_code=413,
            detail={
                "code": "payload_too_large",
                "message": f"request body exceeds the {limit}-byte limit for this route",
                "limit_bytes": limit,
            },
        )
        self.limit = limit


# (method, path pattern, config field) for big-body routes; the trailing slash is optional, as this runs before routing.
_OVERRIDES: tuple[tuple[str, str, str], ...] = (
    ("PUT", rf"^/{API_VERSION}/workspaces/[^/]+/files/?$", "workspace_file_max_body_bytes"),
)


# (method, path pattern, cap) for routes small by contract; never above ``max_body_bytes``.
_FIXED_CAPS: tuple[tuple[str, str, int], ...] = (
    ("POST", rf"^/{API_VERSION}/workspaces/[^/]+/sessions/[^/]+/canvas/events/?$", MAX_EVENT_BODY_BYTES),
    ("POST", rf"^/{API_VERSION}/workspaces/[^/]+/sessions/[^/]+/canvas/ops/?$", MAX_OPS_BODY_BYTES),
)


# (method, path pattern) for routes that pass the body on as it arrives, never holding it: no cap for a signed-in caller.
_STREAMED: tuple[tuple[str, str], ...] = (
    ("PUT", rf"^/{API_VERSION}/workspaces/[^/]+/stored_files/content/?$"),
)


# No auth layer published state (the route caps apply), distinct from None = auth ran and the caller is anonymous.
_NO_AUTH_LAYER = object()


def body_limit_options(limits: RequestLimitsConfig) -> dict[str, object]:
    """The keyword arguments ``BodySizeLimitMiddleware`` is installed with, from the config."""
    return {
        "max_body_bytes": limits.max_body_bytes,
        "anonymous_max_body_bytes": limits.anonymous_max_body_bytes,
        "overrides": tuple(
            (method, pattern, getattr(limits, field)) for method, pattern, field in _OVERRIDES
        ) + tuple(
            (method, pattern, min(cap, limits.max_body_bytes)) for method, pattern, cap in _FIXED_CAPS
        ) + tuple((method, pattern, sys.maxsize) for method, pattern in _STREAMED),
    }


class BodySizeLimitMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        max_body_bytes: int,
        anonymous_max_body_bytes: int | None = None,
        overrides: Sequence[tuple[str, str, int]] = (),
    ) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes
        # None = no cap for anonymous callers (used when an app installs the
        # middleware without an auth layer in front of it).
        self.anonymous_max_body_bytes = anonymous_max_body_bytes
        self._overrides = [(m, re.compile(p), limit) for m, p, limit in overrides]

    def _limit_for(self, method: str, path: str, user) -> int:
        limit = self.max_body_bytes
        for m, pattern, route_limit in self._overrides:
            if m == method and pattern.match(path):
                limit = route_limit
                break
        # ``user is None``: auth ran and nobody is signed in, so the small anonymous cap applies too.
        if (
            user is None
            and self.anonymous_max_body_bytes is not None
            and self.anonymous_max_body_bytes < limit
        ):
            limit = self.anonymous_max_body_bytes
        return limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        state = scope.get("state")
        # AuthMiddleware publishes a Starlette State; a plain dict is tolerated for hand-rolled chains.
        if isinstance(state, dict):
            user = state.get("user", _NO_AUTH_LAYER)
        elif state is None:
            user = _NO_AUTH_LAYER
        else:
            user = getattr(state, "user", _NO_AUTH_LAYER)
        limit = self._limit_for(scope["method"], scope["path"], user)

        declared = None
        for name, value in scope.get("headers") or ():
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = None
                break
        if declared is not None and declared > limit:
            await payload_too_large_response(Request(scope), limit_bytes=limit)(scope, receive, send)
            return

        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _BodyTooLarge(limit)
            return message

        started = False

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _BodyTooLarge:
            # A route that read the stream outside FastAPI's body parsing let the refusal escape the
            # exception handlers; answer it here unless a response is already under way.
            if started:
                raise
            await payload_too_large_response(Request(scope), limit_bytes=limit)(scope, receive, send)


__all__ = ["BodySizeLimitMiddleware", "body_limit_options"]
