"""The /console-next static mount: strict CSP, asset caching, SPA fallback, config.json.

Builds a minimal FastAPI app with the production installers
(:func:`_install_console_csp` + :func:`_mount_console_next`) against a tmp_path
"build output", and checks the mount contract:

* ``/console-next/`` serves ``index.html`` under ``_CONSOLE_NEXT_CSP``, and the
  policy carries neither 'unsafe-eval' nor 'unsafe-inline' in ``script-src``;
* ``/console/*`` still gets the LEGACY ``_CONSOLE_CSP``: the ``/console-next``
  branch is tested FIRST, because a bare ``startswith("/console")`` also matches
  ``/console-next`` and would hand the weaker legacy policy to the strict SPA;
* content-hashed ``assets/*`` files get the immutable year-long cache header;
* an unknown path that does not look like a static asset falls back to
  ``index.html`` (SPA history routes survive a page reload), while a missing
  asset is a real 404;
* ``/console-next/config.json`` serves the server config with ``no-cache``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI, Response
from httpx import ASGITransport, AsyncClient

from primer.api._app_middleware import (
    _CONSOLE_CSP,
    _CONSOLE_NEXT_CSP,
    _install_console_csp,
    _mount_console_next,
)
from primer.api.version import APP_VERSION

# The real Vite build output of web/, resolved the way the dev layout does
# (the packaged primer/_ui_next copy does not exist in a source checkout).
WEB_DIST = Path(__file__).resolve().parents[2] / "web" / "dist"


@pytest.fixture
def spa_dir(tmp_path):
    """A minimal Vite-style build output: an index.html and one hashed asset."""
    (tmp_path / "index.html").write_text("<!doctype html><title>console-next</title>")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app-1234.js").write_text("console.log('app')")
    return tmp_path


@pytest.fixture
async def app(spa_dir) -> FastAPI:
    _app = FastAPI()
    _install_console_csp(_app)
    _mount_console_next(_app, ui_next_dir=spa_dir, docs_url="https://docs.example")

    @_app.get("/console/probe")
    async def legacy_console_probe():
        return Response(content="legacy", media_type="text/html")

    return _app


def _csp_directive(csp: str, name: str) -> str:
    return next(d for d in csp.split("; ") if d.startswith(name))


async def test_console_next_serves_index_under_the_strict_csp(app) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/console-next/")
        assert resp.status_code == 200, resp.text
        assert "console-next" in resp.text  # index.html served
        assert resp.headers["cache-control"] == "no-cache"
        assert resp.headers["x-frame-options"] == "SAMEORIGIN"
        csp = resp.headers["content-security-policy"]
        assert csp == _CONSOLE_NEXT_CSP
        script_src = _csp_directive(csp, "script-src")
        assert "'unsafe-eval'" not in script_src
        assert "'unsafe-inline'" not in script_src


async def test_legacy_console_keeps_its_own_csp(app) -> None:
    # The prefix-ordering guard: /console must NOT receive the strict
    # /console-next policy, and /console-next must NOT receive the legacy one.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/console/probe")
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-security-policy"] == _CONSOLE_CSP
        assert resp.headers["content-security-policy"] != _CONSOLE_NEXT_CSP


async def test_hashed_assets_are_immutable(app) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/console-next/assets/app-1234.js")
        assert resp.status_code == 200, resp.text
        assert resp.headers["cache-control"] == "public, max-age=31536000, immutable"


async def test_spa_history_fallback_serves_index_html(app) -> None:
    # A client-side route (e.g. /console-next/platform/agents/abc) is not a
    # file and does not look like an asset: a page reload must still get the
    # SPA shell, so the client-side router can render the route.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/console-next/platform/agents/abc")
        assert resp.status_code == 200, resp.text
        assert "console-next" in resp.text  # index.html served
        assert resp.headers["cache-control"] == "no-cache"


async def test_missing_asset_is_a_real_404(app) -> None:
    # The fallback must not swallow a genuinely missing static asset: the
    # browser gets a 404 it can log, not a bogus 200 of HTML.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/console-next/assets/does-not-exist.js")
        assert resp.status_code == 404


async def test_config_json_serves_the_server_config(app) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/console-next/config.json")
        assert resp.status_code == 200, resp.text
        assert resp.headers["cache-control"] == "no-cache"
        assert resp.json() == {"docs_url": "https://docs.example", "version": APP_VERSION}


# ---- the REAL build output --------------------------------------------------
#
# The fixtures above pin the mount contract against a synthetic directory.
# These tests mount whatever web/dist actually contains (default resolution,
# the same path the dev server serves) so a stale or mis-built SPA fails the
# suite, not just a synthetic one. They skip cleanly while web/dist does not
# exist yet: a Python-only checkout has no Node toolchain.


@pytest.fixture
async def built_app() -> FastAPI:
    if not (WEB_DIST / "index.html").is_file():
        pytest.skip("web/dist is not built; run pnpm build inside web/")
    _app = FastAPI()
    _install_console_csp(_app)
    _mount_console_next(_app)
    return _app


async def test_built_spa_serves_its_real_index_under_the_strict_csp(built_app) -> None:
    async with AsyncClient(transport=ASGITransport(app=built_app), base_url="http://test") as c:
        resp = await c.get("/console-next/")
        assert resp.status_code == 200, resp.text
        # The bytes served are the bytes built, verbatim.
        assert resp.text == (WEB_DIST / "index.html").read_text(encoding="utf-8")
        assert resp.headers["cache-control"] == "no-cache"
        csp = resp.headers["content-security-policy"]
        assert csp == _CONSOLE_NEXT_CSP
        script_src = _csp_directive(csp, "script-src")
        assert script_src == "script-src 'self'"


async def test_built_assets_carry_the_immutable_header(built_app) -> None:
    assets = sorted((WEB_DIST / "assets").glob("*.js"))
    if not assets:
        pytest.skip("web/dist has no built JS assets")
    name = assets[0].name
    async with AsyncClient(transport=ASGITransport(app=built_app), base_url="http://test") as c:
        resp = await c.get(f"/console-next/assets/{name}")
        assert resp.status_code == 200, resp.text
        assert resp.headers["cache-control"] == "public, max-age=31536000, immutable"