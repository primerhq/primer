"""The ``/v1/mcp`` mount and its auth gate; re-exported from ``primer.api.app``."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from fastapi import FastAPI

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


async def _mcp_send_simple_response(send, status, body, extra_headers=None):
    """Emit a minimal JSON response from the MCP auth gate, which runs before FastAPI's exception handling."""
    import json
    body_bytes = json.dumps(body).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body_bytes)).encode("ascii")),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": headers,
    })
    await send({"type": "http.response.body", "body": body_bytes})


def _make_mcp_auth_gate(app: FastAPI):
    """The ASGI gate in front of ``StreamableHTTPSessionManager``: 401 an anonymous caller, nothing else at connect.

    The ``mcp`` scope and the ``restricted`` floor are enforced per call in :func:`primer.mcp.dispatch.invoke_exposed`,
    so a denial is an in-band ``isError`` result. The identity ContextVars are reset in a ``finally``.
    """
    from primer.mcp.server import (
        current_actor as _current_actor,
        current_api_token_id as _current_api_token_id,
        current_api_token_scopes as _current_api_token_scopes,
        current_principal as _current_principal,
    )
    from starlette.datastructures import State

    # The SDK binds a session to a credential only when ``scope["user"]`` is its ``AuthenticatedUser``. The class is
    # internal to the SDK, so a failed import fails CLOSED (503) rather than serve a session unbound.
    try:
        from mcp.server.auth.middleware.bearer_auth import (
            AccessToken,
            AuthenticatedUser,
        )
    except ImportError:
        AccessToken = None  # type: ignore[assignment]
        AuthenticatedUser = None  # type: ignore[assignment,misc]
        logger.error(
            "mcp session owner classes unavailable; MCP requests will be "
            "refused (503) until the installed mcp SDK exposes them again",
        )

    async def _mcp_auth_gate(scope, receive, send):
        if scope["type"] != "http":
            # WebSocket / lifespan scopes are not part of the MCP
            # surface; reject quietly so a stray probe doesn't crash.
            await _mcp_send_simple_response(
                send, 400, {"detail": {"code": "unsupported_scope"}},
            )
            return

        state = scope.get("state")
        # AuthMiddleware sets ``state`` to a Starlette ``State`` object;
        # support both that and a plain dict for defensive callers.
        if isinstance(state, State):
            user = getattr(state, "user", None)
            principal = getattr(state, "principal", None)
            api_token = getattr(state, "api_token", None)
            actor = getattr(state, "actor", None)
        elif isinstance(state, dict):
            user = state.get("user")
            principal = state.get("principal")
            api_token = state.get("api_token")
            actor = state.get("actor")
        else:
            user = principal = api_token = actor = None

        if user is None:
            await _mcp_send_simple_response(
                send, 401,
                {"detail": {"code": "auth_required"}},
                extra_headers=[
                    (b"www-authenticate", b'Bearer realm="primer"'),
                ],
            )
            return

        session_manager = getattr(app.state, "mcp_session_manager", None)
        if session_manager is None:
            # Should never happen in a well-configured app — surface a
            # 503 rather than crash, so the failure is visible to ops.
            await _mcp_send_simple_response(
                send, 503,
                {"detail": {"code": "mcp_unavailable"}},
            )
            return

        # Bind the session to the credential that opens it: a cookie session by user id, a bearer token by its row id
        # (distinct credentials must not share sessions). Mandatory: a missing SDK class refuses the session (503),
        # before any identity is stashed.
        if AuthenticatedUser is None or AccessToken is None:
            await _mcp_send_simple_response(
                send, 503,
                {"detail": {"code": "mcp_session_owner_unavailable"}},
            )
            return
        try:
            scope["user"] = AuthenticatedUser(
                AccessToken(
                    token="primer-session-owner",
                    client_id=(
                        f"token:{api_token.id}"
                        if api_token is not None
                        else f"user:{user.id}"
                    ),
                    scopes=[],
                ),
            )
        except Exception as exc:  # noqa: BLE001 - SDK drift: refuse, do not crash
            logger.error(
                "mcp session owner binding failed (%s); refusing the session",
                exc,
            )
            await _mcp_send_simple_response(
                send, 503,
                {"detail": {"code": "mcp_session_owner_unavailable"}},
            )
            return

        actor_tok = _current_actor.set(actor)
        principal_tok = _current_principal.set(principal)
        api_token_id_tok = _current_api_token_id.set(
            api_token.id if api_token is not None else None
        )
        # None means a cookie session (no scope check); a bearer token stashes its (possibly empty) scope list.
        api_token_scopes_tok = _current_api_token_scopes.set(
            api_token.scopes if api_token is not None else None
        )

        try:
            await session_manager.handle_request(scope, receive, send)
        finally:
            _current_principal.reset(principal_tok)
            _current_api_token_id.reset(api_token_id_tok)
            _current_actor.reset(actor_tok)
            _current_api_token_scopes.reset(api_token_scopes_tok)

    return _mcp_auth_gate


def _build_semantic_search(app: FastAPI) -> "Callable[[str, int], Awaitable[list[str]]] | None":
    """The semantic seam of ``find_tools`` (system-wiki reference pages only); None without a semantic registry.

    Every failure degrades to ``[]``: MCP never depends on the index, and lexical matching always runs.
    """
    registry = getattr(app.state, "semantic_search_registry", None)
    if registry is None:
        return None

    async def search(query: str, limit: int) -> list[str]:
        from primer.knowledge.collection_query import query_collection
        from primer.knowledge.system_collection import SYSTEM_COLLECTION_ID
        from primer.knowledge.wiki.reference import REFERENCE_TOOLS
        from primer.mcp.exposure import _person_for_actor
        from primer.mcp.server import current_actor
        from primer.model.collection import Collection

        try:
            sp = app.state.storage_provider
            collection = await sp.get_storage(Collection).get(SYSTEM_COLLECTION_ID)
            if collection is None:
                return []
            outcome = await query_collection(
                sp=sp,
                provider_registry=app.state.provider_registry,
                semantic_search_registry=registry,
                collection=collection,
                query=query,
                limit=limit,
                path_prefix=REFERENCE_TOOLS,
                mode="auto",
                person=_person_for_actor(current_actor.get()),
            )
        except Exception:  # noqa: BLE001 - an optional seam must never take MCP down
            return []
        return [h["path"] for h in outcome.hits if isinstance(h, dict) and h.get("path")]

    return search


async def _start_mcp_mount(
    app: FastAPI,
    *,
    storage_provider,
    provider_registry,
    approval_resolver=None,
):
    """Build the MCP session manager, mount ``/v1/mcp``, and return a teardown the caller must await at shutdown."""
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from primer.mcp.exposure import ExposureDeps
    from primer.mcp.server import build_mcp_server

    # Set by the lifespan and the test factory before this mount; absent, find_tools stays lexical-only.
    semantic_search = _build_semantic_search(app)

    def _deps_factory():
        return ExposureDeps(
            storage_provider=storage_provider,
            provider_registry=provider_registry,
            approval_resolver=approval_resolver,
            semantic_search=semantic_search,
            # The middleware's own body cap: what it admits must not be refused by the meta-tool argument validation.
            max_body_bytes=app.state.config.limits.max_body_bytes,
        )

    mcp_server = build_mcp_server(_deps_factory)
    mcp_session_manager = StreamableHTTPSessionManager(
        app=mcp_server,
        json_response=False,
        stateless=False,
    )
    _ctx = mcp_session_manager.run()
    await _ctx.__aenter__()
    app.state.mcp_session_manager = mcp_session_manager
    # Mount once: the gate reads the session manager off ``app.state`` per request, so a rebuilt one needs no re-mount.
    app.mount("/v1/mcp", _make_mcp_auth_gate(app))

    async def _teardown() -> None:
        try:
            await _ctx.__aexit__(None, None, None)
        finally:
            app.state.mcp_session_manager = None

    return _teardown
