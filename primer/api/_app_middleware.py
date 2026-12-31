"""Middleware installers and the console and metrics mounts; re-exported from ``primer.api.app``."""

from __future__ import annotations

import json
import logging
import os
import re as _re
import sys
import uuid as _uuid
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import Response

from primer.api.config import AppConfig
from primer.api.version import APP_VERSION
from primer.artifacts.content import CONTENT_PATH
from primer.canvas.live_answer import live_frame_url


logger = logging.getLogger(__name__)


class _GZipExceptMcp(GZipMiddleware):
    """Bypass gzip for MCP and the event streams: compression buffers chunked SSE, so events never arrive. Of one that it leaves alone
    it still holds the head back until something happens, and the page's shell waits for that head to know that its stream is open.

    A stored file or an artifact's file goes out as it is, or its length would be lost and its byte ranges wrong.
    """

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope.get("path", "")
            if path.startswith(("/v1/mcp", "/v1/events/stream", "/v1/page/runs/events", "/files/", "/a/_content/")) or path.endswith(
                "/stored_files/content"
            ):
                await self.app(scope, receive, send)
                return
        await super().__call__(scope, receive, send)


async def _next_unless_the_client_left(request, call_next):
    """``call_next``, but "no response" from a client that has gone away is an empty 499, not a logged ERROR.

    A client that is still there gets the error raised as before, so a real bug stays loud.
    """
    try:
        return await call_next(request)
    except RuntimeError as exc:
        if str(exc) != "No response returned." or not await request.is_disconnected():
            raise
        return Response(status_code=499)


def _mount_metrics(app: FastAPI, config: AppConfig) -> None:
    """Mount ``/metrics`` when metrics and observability are enabled (else 404).

    The mount is outside every router, so no auth dependency runs on it: :class:`~primer.api.metrics_gate.MetricsGate`
    requires an admin unless ``observability.metrics_public``. Mounted before the error handlers.
    """
    if not config.observability.enabled or not config.observability.metrics_enabled:
        return

    from prometheus_client import make_asgi_app as _make_metrics_asgi
    from primer.api.metrics_gate import MetricsGate
    from primer.observability.metrics import registry as _metrics_registry

    metrics_app = _make_metrics_asgi(registry=_metrics_registry)
    # Behind the same authentication as /v1 and the admin role, unless the deployment says it is public.
    app.mount("/metrics", MetricsGate(metrics_app, public=config.observability.metrics_public))


def _install_root_redirect(app: FastAPI) -> None:
    """GET / -> 307 to /console/."""
    from starlette.responses import RedirectResponse

    @app.get("/", include_in_schema=False)
    async def _root_redirect() -> RedirectResponse:
        return RedirectResponse(url="/console/", status_code=307)


def _install_auth_middleware(app: FastAPI) -> None:
    """Populate ``request.state.user`` / ``.principal`` from the session cookie; it does not 401, routers do."""
    from primer.api.middleware.auth import AuthMiddleware

    app.add_middleware(AuthMiddleware)


def _install_artifact_gate(app: FastAPI) -> None:
    """Hold what a page calls to what its viewer allowed. Inside auth, which says whether a page is calling."""
    from primer.api.middleware.artifact_gate import ArtifactGate

    app.add_middleware(ArtifactGate)


def _install_security_headers(app: FastAPI) -> None:
    """Set defensive headers on every response; the console's CSP is separate (:func:`_install_console_csp`)."""
    @app.middleware("http")
    async def _security_headers(request, call_next):  # noqa: ARG001
        response = await _next_unless_the_client_left(request, call_next)
        if request.url.path.startswith(CONTENT_PATH):
            # A page's own files bring their policy; a refusal below that path has none of its own.
            response.headers.setdefault("Content-Security-Policy", "sandbox; default-src 'none'")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Referrer-Policy", "strict-origin-when-cross-origin",
        )
        response.headers.setdefault(
            "Cross-Origin-Resource-Policy", "same-origin",
        )
        return response


# The console's STRICT CSP: script-src has neither 'unsafe-eval' nor 'unsafe-inline' (theme-init.js is a real file). The
# other allowances are non-script: Vite's style tags, ws/wss for terminal and voice, data/blob media, blob workers.
_CONSOLE_CSP = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "font-src 'self'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' blob:; "
    "connect-src 'self' ws: wss:; "
    "frame-src 'self'; "
    "frame-ancestors 'self'; "
    "worker-src 'self' blob:; "
    "base-uri 'none'; "
    "form-action 'self'"
)


def _install_console_csp(app: FastAPI) -> None:
    """Apply the strict CSP to ``/console/*`` only: JSON responses are not browser-renderable."""
    @app.middleware("http")
    async def _console_csp(request, call_next):
        response = await _next_unless_the_client_left(request, call_next)
        path = request.url.path
        if path == "/console" or path.startswith("/console/"):
            # Direct assignment, not setdefault: the policy is strict
            # by intent; no downstream handler should be loosening it.
            response.headers["Content-Security-Policy"] = _CONSOLE_CSP
            # X-Frame-Options must agree with frame-ancestors 'self'; assigning beats the headers middleware's
            # setdefault.
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            # Cache-Control is set per file in _ConsoleStaticFiles; do not blanket it here.
        return response


# The canvas frame source (ui/canvas/) and the script pages load (ui/artifacts/); the router checks .is_dir(), so a deployment without it still boots.
def _resolve_ui_dir() -> Path:
    """The tree that carries ``canvas/``: the packaged ``primer/_ui`` copy first, then the repo's ``ui/``.

    The base path comes from ``primer.api.app.__file__`` when loaded, because the resolution tests monkeypatch it there.
    """
    app_mod = sys.modules.get("primer.api.app")
    base_file = getattr(app_mod, "__file__", None) if app_mod else None
    here = Path(base_file if base_file else __file__).resolve()
    packaged = here.parent.parent / "_ui"
    if packaged.is_dir():
        return packaged
    return here.parent.parent.parent / "ui"


_UI_DIR = _resolve_ui_dir()


# An incoming X-Request-Id is honoured only if it is short and from a safe character set (it is echoed and logged).
_VALID_REQUEST_ID = _re.compile(r"^[A-Za-z0-9._:-]{1,100}$")


def _install_request_id(app: FastAPI) -> None:
    """Echo or mint X-Request-Id, on the response and on ``request.state.request_id``."""
    @app.middleware("http")
    async def _request_id(request, call_next):
        incoming = request.headers.get("X-Request-Id")
        if incoming and _VALID_REQUEST_ID.match(incoming):
            rid = incoming
        else:
            rid = "req-" + _uuid.uuid4().hex[:12]
        request.state.request_id = rid
        response = await _next_unless_the_client_left(request, call_next)
        response.headers["X-Request-Id"] = rid
        return response


# Directory containing the console SPA build. Resolved at mount time
# (not import time) because the Vite build may not exist yet in a dev tree.
def _resolve_console_dist_dir() -> Path:
    """The console build: the packaged ``primer/_ui_dist`` first, then ``web/dist``."""
    app_mod = sys.modules.get("primer.api.app")
    base_file = getattr(app_mod, "__file__", None) if app_mod else None
    here = Path(base_file if base_file else __file__).resolve()
    packaged = here.parent.parent / "_ui_dist"
    if packaged.is_dir():
        return packaged
    return here.parent.parent.parent / "web" / "dist"


# A missing path with one of these extensions (or under assets/) is a real 404; any other is a client-side route.
_CONSOLE_ASSET_EXTS = frozenset({".js", ".css", ".png", ".svg", ".woff2", ".map", ".json", ".ico"})
# The console's own pages (web/src/App.tsx). Their addresses can end in the name of a file or a folder, such as "app.js".
_CONSOLE_PAGES = ("studio/", "platform/", "system/")


def _console_looks_like_asset(path: str) -> bool:
    """Whether a /console path names a static asset (vs an SPA route)."""
    path = path.replace(os.sep, "/")
    if path.startswith("assets/"):
        return True
    if path.startswith(_CONSOLE_PAGES):
        return False
    _, ext = os.path.splitext(path)
    return ext.lower() in _CONSOLE_ASSET_EXTS


class _ConsoleStaticFiles(StaticFiles):
    """The console SPA: immutable ``assets/*``, ``no-cache`` index.html, history fallback, and 404 on ``canvas/``.

    The canvas source is served only by ``GET /canvas/frame``, which sets the frame's CSP (its only script control).
    ``StaticFiles`` RAISES 404 for a miss, so the SPA fallback hangs off the exception.
    """

    async def get_response(self, path: str, scope):  # type: ignore[override]
        # The canvas 404 guard runs BEFORE any lookup: even a canvas file
        # that exists on disk must not be reachable under /console/canvas.
        if path == "canvas" or path.startswith("canvas/") or path.startswith("canvas" + os.sep):
            return Response(status_code=404)
        try:
            response = await super().get_response(path, scope)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            if _console_looks_like_asset(path):
                raise  # a genuinely missing static asset: real 404
            index = await super().get_response("index.html", scope)
            index.headers["Cache-Control"] = "no-cache"
            return index
        if response.status_code == 200:
            # Starlette normalises a bare mount path to ``."``; cover both
            # spellings plus the explicit ``index.html``.
            if path in ("", ".", "index.html"):
                response.headers["Cache-Control"] = "no-cache"
            elif path.startswith("assets/") or path.startswith("assets" + os.sep):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "public, max-age=3600, must-revalidate"
        return response


def _mount_console(app: FastAPI, *, console_dir: Path | None = None, docs_url: str = "") -> None:
    """Serve ``/console/config.json`` (server flags, ``no-cache``), mount the SPA and redirect ``/console-next``.

    config.json is registered before the static mount so it wins that path; without ``web/dist`` the mount is skipped.
    """
    target_dir = console_dir if console_dir is not None else _resolve_console_dist_dir()

    @app.get("/console/config.json", include_in_schema=False)
    async def _console_config() -> Response:
        flags = {"docs_url": docs_url, "version": APP_VERSION}
        if frame := live_frame_url(target_dir):
            flags["live_frame"] = frame
        body = json.dumps(flags)
        return Response(
            content=body,
            media_type="application/json",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/console-next", include_in_schema=False)
    @app.get("/console-next/{rest:path}", include_in_schema=False)
    async def _console_next_redirect(rest: str = "") -> Response:
        from starlette.responses import RedirectResponse

        target = "/console/" + rest if rest else "/console/"
        return RedirectResponse(url=target, status_code=307)

    target_dir = console_dir if console_dir is not None else _resolve_console_dist_dir()
    if target_dir.is_dir() and (target_dir / "index.html").is_file():
        app.mount(
            "/console",
            _ConsoleStaticFiles(directory=str(target_dir), html=True),
            name="console",
        )
    else:
        logger.info(
            "console build not found at %s; /console static mount skipped",
            target_dir,
        )
