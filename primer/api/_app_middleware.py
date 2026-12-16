"""Middleware, static-asset mounts, and route-installer helpers.

Extracted verbatim from :mod:`primer.api.app` as part of the app.py
decomposition. Holds the gzip middleware, security/CSP/request-id
middleware installers, the operator-console JSX bundle + static mount,
the Prometheus metrics mount, the root redirect, and the cookie-auth
middleware installer. Both ``create_app`` and ``create_test_app``
consume these via re-exports from ``primer.api.app``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re as _re
import sys
import uuid as _uuid
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import Response

from primer.api._jsx_bundle import build_jsx_bundle
from primer.api.config import AppConfig
from primer.api.version import APP_VERSION


logger = logging.getLogger(__name__)


class _GZipExceptMcp(GZipMiddleware):
    """Bypass gzip for the MCP and event-stream paths.

    The global :class:`GZipMiddleware` buffers + compresses response
    bodies, which breaks the chunked SSE stream the MCP
    StreamableHTTP transport relies on (no flush boundaries; the
    client never sees an event until the body completes). Other
    endpoints continue to benefit from compression unchanged.

    ``/v1/events/stream`` is the console's SSE invalidation tail; it is
    skipped here by path as well (Starlette also excludes the
    ``text/event-stream`` content type, so this is belt-and-braces):
    an SSE frame must reach the client the instant it is generated.
    """

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope.get("path", "")
            if path.startswith("/v1/mcp") or path.startswith("/v1/events/stream"):
                await self.app(scope, receive, send)
                return
        await super().__call__(scope, receive, send)


async def _next_unless_the_client_left(request, call_next):
    """``call_next``, except that "no response" from a client that has gone away is not an error (console review C-010).

    A stream whose first chunk is late (the workspace tap) can lose its client before the app has sent anything. The app then finishes without a response, and
    Starlette's ``BaseHTTPMiddleware`` raises ``RuntimeError("No response returned.")`` in every layer, which reached the unhandled-exception handler and was
    logged at ERROR with a traceback once per closed tap connection. When the client really is gone nobody receives the answer, so an empty 499 (the
    "client closed request" status) stands in for it, quietly; when the client is still there the error is raised as before, so a real bug stays loud.
    """
    try:
        return await call_next(request)
    except RuntimeError as exc:
        if str(exc) != "No response returned." or not await request.is_disconnected():
            raise
        return Response(status_code=499)


def _mount_metrics(app: FastAPI, config: AppConfig) -> None:
    """Mount the Prometheus ``/metrics`` endpoint when metrics are enabled.

    The endpoint is mounted via :func:`prometheus_client.make_asgi_app`
    which returns a bare ASGI application wrapping the Primer-specific
    :data:`primer.observability.metrics.registry`.  Mounting happens
    *before* error handlers so the mount does not go through FastAPI's
    exception machinery.

    When ``config.observability.metrics_enabled`` is *False* or
    ``config.observability.enabled`` is *False* the mount is skipped
    entirely and ``GET /metrics`` returns a 404.

    The mount sits outside every router, so no auth dependency ran on it; :class:`~primer.api.metrics_gate.MetricsGate` wraps it and
    requires an authenticated admin unless ``observability.metrics_public`` is true.
    """
    if not config.observability.enabled or not config.observability.metrics_enabled:
        return

    from prometheus_client import make_asgi_app as _make_metrics_asgi
    from primer.api.metrics_gate import MetricsGate
    from primer.observability.metrics import registry as _metrics_registry

    metrics_app = _make_metrics_asgi(registry=_metrics_registry)
    # Behind the same authentication as /v1 and the admin role, unless the deployment says it is public (A-11).
    app.mount("/metrics", MetricsGate(metrics_app, public=config.observability.metrics_public))


def _install_root_redirect(app: FastAPI) -> None:
    """GET / -> 307 redirect to /console/.

    Operators land at the host root expecting the console; without this
    they get a bare 404 from FastAPI. The console mount handles its own
    trailing-slash redirect from /console -> /console/.
    """
    from starlette.responses import RedirectResponse

    @app.get("/", include_in_schema=False)
    async def _root_redirect() -> RedirectResponse:
        return RedirectResponse(url="/console/", status_code=307)


def _install_auth_middleware(app: FastAPI) -> None:
    """Install the cookie-auth middleware.

    Populates ``request.state.user`` / ``.principal`` from a signed
    ``primer_session`` cookie. Does not itself 401; routers do that
    via :func:`primer.api.deps.require_auth`.
    """
    from primer.api.middleware.auth import AuthMiddleware

    app.add_middleware(AuthMiddleware)


def _install_security_headers(app: FastAPI) -> None:
    """Set conservative defensive headers on every response.

    The API is JSON-only, so a strict ``no-sniff`` + deny-frame policy
    is safe by default. ``Cross-Origin-Resource-Policy: same-origin``
    blocks no-CORS embeds from other origins. CSP for the JSON surface
    is handled by ``_install_console_csp`` which scopes the policy to
    the ``/console/*`` mount only — JSON responses never carry one.
    """
    @app.middleware("http")
    async def _security_headers(request, call_next):  # noqa: ARG001
        response = await _next_unless_the_client_left(request, call_next)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Referrer-Policy", "strict-origin-when-cross-origin",
        )
        response.headers.setdefault(
            "Cross-Origin-Resource-Policy", "same-origin",
        )
        return response


# CSP header for the /console/* static mount.
#
# Why 'unsafe-inline' is on script-src: the only inline <script> in
# ui/index.html is the theme bootstrap (it resolves data-theme before first
# paint), and script-src carries no sha-* hashes or nonces: per the CSP spec
# any hash/nonce in the directive would silently disable 'unsafe-inline', so
# the bootstrap must be vendored or hashed before the keyword can go.
#
# Why 'unsafe-eval' is still on script-src: the page itself needs no eval
# (the JSX is pre-transpiled at server startup inside the embedded V8
# isolate, primer/api/_jsx_bundle.py, and no console code calls eval or
# new Function), but the vendored ui/vendor/html2canvas.min.js evaluates
# CSS colour literals through new Function("return ...") at render time
# (the embed-preview snapshot path).
#
# While both keywords are present the CSP provides no XSS containment for
# the console origin (connect-src 'self' and escaping at every current sink
# bound the accepted risk); the full trade-off and the recorded removal path
# are in docs/dev/subsystems/ui-foundation.md (the "unsafe-eval /
# unsafe-inline trade-off, stated" note).
# Documented in docs/superpowers/specs/2026-05-15-web-console-implementation-design.md §2.2.
_CONSOLE_CSP = (
    "default-src 'none'; "
    "script-src 'self' 'unsafe-eval' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "font-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    # frame-src + frame-ancestors 'self' (not 'none'): the Studio2 trial
    # shell hosts un-migrated console pages in SAME-ORIGIN iframes (the
    # legacy-document bridge). frame-src lets the console EMBED itself
    # (default-src 'none' otherwise blocks all frames); frame-ancestors
    # lets it BE embedded. Cross-origin stays blocked in both directions,
    # which is the clickjacking threat model.
    "frame-src 'self'; "
    "frame-ancestors 'self'; "
    "base-uri 'none'; "
    "form-action 'self'"
)


# CSP header for the /console-next/* static mount (the Vite-built SPA).
#
# This is the STRICT policy: script-src carries neither 'unsafe-eval' nor
# 'unsafe-inline', so the SPA gets full XSS containment for its scripts. The
# legacy /console policy above keeps its two keywords (a vendored inline theme
# bootstrap and html2canvas's new Function); the console-next bundle needs
# neither, so it drops them. The remaining allowances are all non-script:
#   * style-src 'unsafe-inline': Vite injects runtime style tags; styles are
#     not a script-execution vector.
#   * connect-src 'self' ws: wss:: the terminal/voice WebSocket endpoints.
#   * img-src / media-src data: blob:: image previews and voice recording.
#   * worker-src 'self' blob:: Web Worker syntax highlighting.
#   * frame-src / frame-ancestors 'self': same-origin embedding only.
_CONSOLE_NEXT_CSP = (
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
    """Apply a strict CSP only to ``/console/*`` responses.

    JSON responses on ``/v1/*`` are not browser-renderable so CSP has no
    effect on them. Scoping the policy to the static UI mount keeps the
    JSON surface unchanged and avoids any unintended interaction with
    OpenAPI / Swagger / ReDoc when log_level=debug is set.
    """
    @app.middleware("http")
    async def _console_csp(request, call_next):
        response = await _next_unless_the_client_left(request, call_next)
        path = request.url.path
        # /console-next must be tested FIRST: a bare startswith("/console")
        # also matches "/console-next", which would hand the legacy policy
        # (with its 'unsafe-eval'/'unsafe-inline') to the strict SPA.
        if path == "/console-next" or path.startswith("/console-next/"):
            # Direct assignment, not setdefault -- the policy is strict
            # by intent; no downstream handler should be loosening it.
            response.headers["Content-Security-Policy"] = _CONSOLE_NEXT_CSP
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
        elif path.startswith("/console"):
            # Direct assignment, not setdefault — the policy is strict
            # by intent; no downstream handler should be loosening it.
            response.headers["Content-Security-Policy"] = _CONSOLE_CSP
            # Pair with frame-ancestors 'self': the legacy X-Frame-Options
            # header must agree, or browsers honoring it would still
            # refuse the Studio2 trial's same-origin legacy iframes.
            # Direct assignment wins over the security-headers
            # middleware's setdefault regardless of middleware order.
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            # Cache-Control is set per-file inside _CachingStaticFiles
            # (immutable for ui/vendor/*, no-cache for index.html,
            # short-lived public for everything else). Don't blanket
            # it here or the StaticFiles values get clobbered.
        return response


# Directory containing the operator console. Computed once at import
# time; the production factory guards on .is_dir() so a deployment that
# strips the directory still boots without the console mount.
def _resolve_ui_dir() -> Path:
    """Locate the operator-console source tree.

    Installed layout: ``ui/`` is force-included into the wheel at
    ``primer/_ui`` (one dir above the ``primer/api`` package). Dev
    layout: the repo-root ``ui/`` sits two dirs above the package.
    Prefer the packaged copy so a ``pip install primer`` serves the
    console.

    The base path is read from the ``primer.api.app`` module's
    ``__file__`` when available (it re-exports this helper and the
    resolution tests monkeypatch it there); both that module and this
    one live in ``primer/api`` so the path math is identical, and we
    fall back to this module's location when ``app`` is not yet loaded.
    """
    app_mod = sys.modules.get("primer.api.app")
    base_file = getattr(app_mod, "__file__", None) if app_mod else None
    here = Path(base_file if base_file else __file__).resolve()
    packaged = here.parent.parent / "_ui"
    if packaged.is_dir():
        return packaged
    return here.parent.parent.parent / "ui"


_UI_DIR = _resolve_ui_dir()


# Request-id propagation. Honour an incoming X-Request-Id when it
# parses as a safe token; otherwise mint a fresh one. Stashed on
# request.state.request_id so error handlers can embed it into the
# RFC 7807 envelope (extensions.request_id) and the UI's "Copy
# request id" action has something to surface.
#
# Defensive guard on the incoming value: cap length + restrict to a
# conservative character set so a malicious client cannot smuggle
# control characters / log-injection payloads through the header
# (the value is echoed on the response and logged structurally).
_VALID_REQUEST_ID = _re.compile(r"^[A-Za-z0-9._:-]{1,100}$")


def _install_request_id(app: FastAPI) -> None:
    """Stamp X-Request-Id on every response; expose it via request.state.

    Incoming X-Request-Id values are honoured when they match the
    conservative regex above; otherwise a fresh ``req-<uuid hex[:12]>``
    is generated. The id is set on the response header and stashed at
    ``request.state.request_id`` for downstream consumers (the error
    mapper threads it into ``extensions.request_id``).
    """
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


def _install_jsx_bundle(app: FastAPI, *, docs_url: str = "") -> None:
    """Precompile every text/babel script at startup, register a route
    that serves the concatenated bundle at ``/console/_app.js``.

    Why a Route instead of writing the bundle to disk: keeps the
    repo's ``ui/`` tree clean (no build artefacts), and the in-memory
    body is what every subsequent request reads anyway.

    Cache strategy: short max-age + strong ETag, so reloads after a
    backend redeploy revalidate quickly (304 when nothing changed,
    fresh bytes when bundle hash flipped) without needing the URL
    to embed the hash.

    Server config surfaced to the browser: the console is served as a
    static ``index.html`` (no template seam), so server-side flags reach
    the page by being prepended to this server-built bundle as
    ``window.__PRIMER_*__`` globals. ``docs_url`` rides this seam so the
    console's external "Docs" link can read it.
    """
    from starlette.responses import Response

    etag, body = build_jsx_bundle(_UI_DIR)
    if body and docs_url:
        # Prepend the server-config preamble so the global is defined
        # before any console script runs, then re-derive the ETag so a
        # docs_url change invalidates caches.
        preamble = (
            "window.__PRIMER_DOCS_URL__ = "
            + json.dumps(docs_url)
            + ";\n"
        ).encode("utf-8")
        body = preamble + body
        etag = '"' + hashlib.sha256(body).hexdigest()[:16] + '"'
    if not body:
        # No UI dir or no Babel — leave route unregistered; the
        # console will 404 on /_app.js and the static mount handles
        # the rest as before.
        return

    @app.get("/console/_app.js", include_in_schema=False)
    async def _serve_jsx_bundle(request: Request) -> Response:
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={
                "ETag": etag,
                "Cache-Control": "public, max-age=300, must-revalidate",
            })
        return Response(
            content=body,
            media_type="application/javascript",
            headers={
                "ETag": etag,
                "Cache-Control": "public, max-age=300, must-revalidate",
            },
        )


class _CachingStaticFiles(StaticFiles):
    """StaticFiles + path-aware Cache-Control.

    Caching strategy:

    * ``index.html``  → ``no-cache`` so any deploy is picked up on
      next navigation. Sub-resources it references are still subject
      to their own per-file policy below.
    * ``vendor/*``    → ``public, max-age=1y, immutable``. These are
      pinned third-party builds (see ui/vendor/MANIFEST.md); when we
      bump a version the filename will change anyway.
    * everything else → ``public, max-age=300, must-revalidate``.
      Short enough that an edited .jsx/.css shows up in the browser
      within five minutes without a hard refresh, long enough that
      asset-heavy panels don't hit the network on every navigation.

    Starlette's StaticFiles already emits Last-Modified, so the
    must-revalidate path is a cheap 304 round-trip rather than a
    full re-download.
    """

    async def get_response(self, path: str, scope):  # type: ignore[override]
        # The canvas frame's source (ui/canvas/*) is served ONLY via GET /canvas/frame,
        # which sets the frame's CSP - the canvas's only script control. The raw static
        # copy under the console origin must not be reachable, so /console/canvas/*
        # answers 404 (the lead's ruling 3 on S8).
        if path == "canvas" or path.startswith("canvas/") or path.startswith("canvas" + os.sep):
            return Response(status_code=404)
        response = await super().get_response(path, scope)
        if response.status_code != 200:
            return response
        # Starlette normalises bare ``/console/`` to ``"."`` via
        # os.path.normpath(""), and html=True maps that to
        # ``index.html`` internally — so cover both spellings.
        if path in ("", ".", "index.html"):
            response.headers["Cache-Control"] = "no-cache"
        elif path.startswith("vendor/") or path.startswith("vendor" + os.sep):
            response.headers["Cache-Control"] = (
                "public, max-age=31536000, immutable"
            )
        else:
            response.headers["Cache-Control"] = (
                "public, max-age=300, must-revalidate"
            )
        return response


def _mount_console(app: FastAPI) -> None:
    """Mount the operator console at ``/console`` if the ui/ dir is present.

    ``html=True`` makes StaticFiles serve ``index.html`` for the bare
    ``/console/`` prefix. Only invoked from :func:`create_app` (the
    production factory); tests intentionally do not get the static
    mount.
    """
    if _UI_DIR.is_dir():
        app.mount(
            "/console",
            _CachingStaticFiles(directory=str(_UI_DIR), html=True),
            name="console",
        )
    else:
        logger.info(
            "ui/ directory not found at %s; /console mount skipped",
            _UI_DIR,
        )


# Directory containing the console-next SPA build. Resolved at mount time
# (not import time) because the Vite build may not exist yet in a dev tree.
def _resolve_ui_next_dir() -> Path:
    """Locate the console-next SPA build output.

    Installed layout: the Vite build is force-included into the wheel at
    ``primer/_ui_next`` (one dir above the ``primer/api`` package). Dev
    layout: the ``web/dist`` build sits at the repo root (three dirs above
    the package). Prefer the packaged copy so a ``pip install primer`` serves
    the SPA. The base path is read from the ``primer.api.app`` module's
    ``__file__`` when available, mirroring :func:`_resolve_ui_dir`.
    """
    app_mod = sys.modules.get("primer.api.app")
    base_file = getattr(app_mod, "__file__", None) if app_mod else None
    here = Path(base_file if base_file else __file__).resolve()
    packaged = here.parent.parent / "_ui_next"
    if packaged.is_dir():
        return packaged
    return here.parent.parent.parent / "web" / "dist"


# File extensions that mark a /console-next path as a static asset rather than
# an SPA history route. A missing path with one of these extensions (or under
# ``assets/``) is a real 404; any other missing path is a client-side route
# and falls back to index.html.
_CONSOLE_NEXT_ASSET_EXTS = frozenset({".js", ".css", ".png", ".svg", ".woff2", ".map", ".json", ".ico"})


def _console_next_looks_like_asset(path: str) -> bool:
    """Whether a /console-next path names a static asset (vs an SPA route)."""
    if path.startswith("assets/") or path.startswith("assets" + os.sep):
        return True
    _, ext = os.path.splitext(path)
    return ext.lower() in _CONSOLE_NEXT_ASSET_EXTS


class _ConsoleNextStaticFiles(StaticFiles):
    """StaticFiles for the console-next SPA: immutable hashed assets, a
    no-cache ``index.html``, a short cache for other root files, and SPA
    history fallback so client-side routes survive a page reload.

    Caching strategy:

    * ``assets/*`` (Vite content-hashed files) → ``public, max-age=1y,
      immutable``: the filename changes whenever the bytes do.
    * ``index.html`` / the bare prefix → ``no-cache`` so a deploy is picked
      up on the next navigation.
    * other root files (``theme-init.js``, favicons, fonts) →
      ``public, max-age=3600, must-revalidate``.

    A request for a path that is not a file AND does not look like a static
    asset is an SPA history route (e.g. ``/console-next/platform/agents/x``):
    it is answered with ``index.html`` (``no-cache``) so the client-side
    router renders it. A missing path that DOES look like a static asset
    (``assets/missing.js``) is a real 404. Note: ``StaticFiles.get_response``
    RAISES ``HTTPException(404)`` for a miss rather than returning one, so the
    fallback hangs off the exception, not a status check.
    """

    async def get_response(self, path: str, scope):  # type: ignore[override]
        try:
            response = await super().get_response(path, scope)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            if _console_next_looks_like_asset(path):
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


def _mount_console_next(app: FastAPI, *, ui_next_dir: Path | None = None, docs_url: str = "") -> None:
    """Expose the console-next server config and mount its SPA build.

    ``GET /console-next/config.json`` returns the server-side flags (``docs_url``
    and the running ``APP_VERSION``) as JSON with ``no-cache``; the Vite SPA
    reads it instead of needing an inline script or a mutated JS bundle. It is
    registered BEFORE the static mount so it wins the route match for that
    exact path. The static mount itself is skipped (config.json still served)
    when the build output is absent, so a dev tree without ``web/dist`` boots
    cleanly.
    """

    @app.get("/console-next/config.json", include_in_schema=False)
    async def _console_next_config() -> Response:
        body = json.dumps({"docs_url": docs_url, "version": APP_VERSION})
        return Response(
            content=body,
            media_type="application/json",
            headers={"Cache-Control": "no-cache"},
        )

    target_dir = ui_next_dir if ui_next_dir is not None else _resolve_ui_next_dir()
    if target_dir.is_dir() and (target_dir / "index.html").is_file():
        app.mount(
            "/console-next",
            _ConsoleNextStaticFiles(directory=str(target_dir), html=True),
            name="console-next",
        )
    else:
        logger.info(
            "console-next build not found at %s; /console-next static mount skipped",
            target_dir,
        )
