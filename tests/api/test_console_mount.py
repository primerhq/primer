"""The /console static mount: strict CSP, asset caching, SPA fallback, config.json.

Builds a minimal FastAPI app with the production installers against a tmp_path "build output", and checks the mount
contract.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from primer.api._app_middleware import (
    _CONSOLE_CSP,
    _install_console_csp,
    _mount_console,
)
from primer.api.version import APP_VERSION

# The real Vite build output of web/, resolved the way the dev layout does
# (the packaged primer/_ui_dist copy does not exist in a source checkout).
WEB_DIST = Path(__file__).resolve().parents[2] / "web" / "dist"


@pytest.fixture
def spa_dir(tmp_path):
    """A minimal Vite-style build output: an index.html, one hashed asset,
    one root static file, and a canvas/ subtree (the console build never
    carries one; the 404 guard must refuse it even if it exists)."""
    (tmp_path / "index.html").write_text("<!doctype html><title>console</title>")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app-1234.js").write_text("console.log('app')")
    (tmp_path / "theme-init.js").write_text("// theme")
    (tmp_path / "canvas").mkdir()
    (tmp_path / "canvas" / "renderer.js").write_text("// renderer")
    return tmp_path


@pytest.fixture
async def app(spa_dir) -> FastAPI:
    _app = FastAPI()
    _install_console_csp(_app)
    _mount_console(_app, console_dir=spa_dir, docs_url="https://docs.example")
    return _app


def _csp_directive(csp: str, name: str) -> str:
    return next(d for d in csp.split("; ") if d.startswith(name))


async def test_console_serves_index_under_the_strict_csp(app) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/console/")
        assert resp.status_code == 200, resp.text
        assert "console" in resp.text  # index.html served
        assert resp.headers["cache-control"] == "no-cache"
        assert resp.headers["x-frame-options"] == "SAMEORIGIN"
        csp = resp.headers["content-security-policy"]
        assert csp == _CONSOLE_CSP
        script_src = _csp_directive(csp, "script-src")
        assert "'unsafe-eval'" not in script_src
        assert "'unsafe-inline'" not in script_src
        # A frame of a live answer block could navigate itself away: this stops it.
        assert _csp_directive(csp, "frame-src") == "frame-src 'self'"


async def test_hashed_assets_are_immutable(app) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/console/assets/app-1234.js")
        assert resp.status_code == 200, resp.text
        assert resp.headers["cache-control"] == "public, max-age=31536000, immutable"


async def test_root_static_files_get_a_short_cache(app) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/console/theme-init.js")
        assert resp.status_code == 200, resp.text
        assert resp.headers["cache-control"] == "public, max-age=3600, must-revalidate"
        resp = await c.get("/console/index.html")
        assert resp.status_code == 200, resp.text
        assert resp.headers["cache-control"] == "no-cache"


async def test_spa_history_fallback_serves_index_html(app) -> None:
    # A client-side route (e.g. /console/platform/agents/abc) is not a
    # file and does not look like an asset: a page reload must still get the
    # SPA shell, so the client-side router can render the route.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/console/platform/agents/abc")
        assert resp.status_code == 200, resp.text
        assert "console" in resp.text  # index.html served
        assert resp.headers["cache-control"] == "no-cache"


@pytest.mark.parametrize("path", [
    "platform/files/ws-1/node.js", "platform/files/ws-1/pics.png/may", "studio/w/ws-1/files/src/app.js",
])
async def test_a_page_whose_address_ends_like_an_asset_is_a_page(app, path) -> None:
    """A folder or an open file can be called ``node.js``: reloading its page gives the console, not a 404."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get(f"/console/{path}")
        assert resp.status_code == 200, resp.text
        assert "console" in resp.text


async def test_missing_asset_is_a_real_404(app) -> None:
    # The fallback must not swallow a genuinely missing static asset: the
    # browser gets a 404 it can log, not a bogus 200 of HTML.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/console/assets/does-not-exist.js")
        assert resp.status_code == 404


async def test_config_json_serves_the_server_config(app) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/console/config.json")
        assert resp.status_code == 200, resp.text
        assert resp.headers["cache-control"] == "no-cache"
        assert resp.json() == {"docs_url": "https://docs.example", "version": APP_VERSION}


async def test_old_console_next_bookmarks_redirect(app) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.get("/console-next", follow_redirects=False)
        assert resp.status_code == 307
        assert resp.headers["location"] == "/console/"
        resp = await c.get("/console-next/platform/agents", follow_redirects=False)
        assert resp.status_code == 307
        assert resp.headers["location"] == "/console/platform/agents"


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
    _mount_console(_app)
    return _app


async def test_built_spa_serves_its_real_index_under_the_strict_csp(built_app) -> None:
    async with AsyncClient(transport=ASGITransport(app=built_app), base_url="http://test") as c:
        resp = await c.get("/console/")
        assert resp.status_code == 200, resp.text
        # The bytes served are the bytes built, verbatim.
        assert resp.text == (WEB_DIST / "index.html").read_text(encoding="utf-8")
        assert resp.headers["cache-control"] == "no-cache"
        csp = resp.headers["content-security-policy"]
        assert csp == _CONSOLE_CSP
        script_src = _csp_directive(csp, "script-src")
        assert script_src == "script-src 'self'"


async def test_built_assets_carry_the_immutable_header(built_app) -> None:
    assets = sorted((WEB_DIST / "assets").glob("*.js"))
    if not assets:
        pytest.skip("web/dist has no built JS assets")
    name = assets[0].name
    async with AsyncClient(transport=ASGITransport(app=built_app), base_url="http://test") as c:
        resp = await c.get(f"/console/assets/{name}")
        assert resp.status_code == 200, resp.text
        assert resp.headers["cache-control"] == "public, max-age=31536000, immutable"