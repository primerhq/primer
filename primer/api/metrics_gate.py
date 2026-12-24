"""Authentication gate for the ``/metrics`` mount, which sits outside every router.

:class:`MetricsGate` requires the user :class:`~primer.api.middleware.auth.AuthMiddleware` put on the scope to be an
admin (401 ``auth_required``, 403 ``forbidden_role``) and refuses websockets; ``lifespan`` passes so startup does not
stall. With auth off or ``observability.metrics_public``, everyone gets through.
"""

from __future__ import annotations

from starlette.requests import Request

from primer.api.errors import _problem_for_status, _problem_response
from primer.model.user import User


class MetricsGate:
    """ASGI wrapper that lets only an authenticated admin through to the metrics app."""

    def __init__(self, app, *, public: bool = False) -> None:
        self._app = app
        self._public = public

    async def __call__(self, scope, receive, send) -> None:
        kind = scope["type"]
        if self._public or kind not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return
        if kind == "websocket":
            await receive()  # the connect message the server sends first; closing before accepting makes the server answer 403
            await send({"type": "websocket.close", "code": 1008})
            return
        user = getattr(scope.get("state"), "user", None)
        if isinstance(user, User) and user.role == "admin":
            await self._app(scope, receive, send)
            return
        if not isinstance(user, User):
            status, code, detail, headers = (
                401,
                "auth_required",
                "Reading /metrics needs a signed-in admin: send the session cookie, or an admin's API token as a bearer token.",
                {"WWW-Authenticate": 'Bearer realm="primer"'},
            )
        else:
            status, code, detail, headers = 403, "forbidden_role", "Reading /metrics needs the admin role.", None
        type_uri, title = _problem_for_status(status)
        response = _problem_response(
            request=Request(scope), status=status, type_uri=type_uri, title=title, detail=detail,
            extensions={"error": code}, headers=headers,
        )
        await response(scope, receive, send)


__all__ = ["MetricsGate"]
