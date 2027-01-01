"""``GET /live-answer/frame``: the sealed page of a live block in an answer, made from the console build."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from primer.api import _app_middleware
from primer.api._app_middleware import _mount_console
from primer.api.routers import live_answer
from primer.api.routers.live_answer import build_live_shell

DESIGN = (
    "sandbox allow-scripts allow-forms; default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval'; "
    "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; form-action 'none'; "
    "base-uri 'none'; object-src 'none'; frame-ancestors 'self'"
)

#: A script that would end its element and one that would open a comment in it.
SCRIPT = 'var a = "</script><script>alert(1)</script>"; var b = "<!--";'


def _dist(root: Path, *, script: str = SCRIPT, style: str = "body{color:red}") -> Path:
    """What the web build writes, as far as the frame looks."""
    (root / "live").mkdir(parents=True)
    (root / "fonts").mkdir()
    (root / "live" / "frame.js").write_text(script, encoding="utf-8")
    face = "@font-face{src:url(/console/fonts/a.woff2)}"
    (root / "live" / "frame.css").write_text(style + face, encoding="utf-8")
    (root / "fonts" / "a.woff2").write_bytes(b"font")
    return root


@pytest.fixture
def dist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    built = _dist(tmp_path / "dist")
    monkeypatch.setattr(_app_middleware, "_resolve_console_dist_dir", lambda: built)
    return built


async def test_the_frame_is_served_under_the_designs_policy(raw_client, dist):
    shell = build_live_shell(dist)
    r = await raw_client.get(f"/live-answer/frame?v={shell.version}")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert r.headers.get_list("content-security-policy") == [DESIGN]
    assert r.headers.get_list("connection-allowlist") == ["()"]
    assert r.headers["x-frame-options"] == "SAMEORIGIN" and r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert r.content == shell.body
    assert b"allow-same-origin" not in r.content


@pytest.mark.parametrize("query", ["", "?v=0000000000000000"])
async def test_another_version_is_not_cached(raw_client, dist, query):
    r = await raw_client.get(f"/live-answer/frame{query}")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"


async def test_without_a_build_there_is_no_frame(raw_client, tmp_path, monkeypatch):
    monkeypatch.setattr(_app_middleware, "_resolve_console_dist_dir", lambda: tmp_path / "nowhere")
    assert (await raw_client.get("/live-answer/frame")).status_code == 404


def test_the_page_cannot_be_ended_by_what_it_inlines(tmp_path):
    body = build_live_shell(_dist(tmp_path)).body.decode("utf-8")
    assert body.count("</script>") == 1 and "<!--" not in body
    assert f"url(data:font/woff2;base64,{base64.b64encode(b'font').decode()})" in body
    assert "/console/fonts" not in body


async def test_a_stylesheet_that_would_end_its_element_gives_no_frame(raw_client, tmp_path, monkeypatch):
    built = _dist(tmp_path / "bad", style="a{}</style><script>")
    with pytest.raises(ValueError, match="frame.css"):
        build_live_shell(built)
    monkeypatch.setattr(_app_middleware, "_resolve_console_dist_dir", lambda: built)
    assert (await raw_client.get("/live-answer/frame")).status_code == 404


def test_a_changed_build_gives_another_version(tmp_path):
    built = _dist(tmp_path)
    first = build_live_shell(built)
    assert build_live_shell(built) == first
    (built / "live" / "frame.js").write_text("var longer = 'than before';", encoding="utf-8")
    assert build_live_shell(built).version != first.version


def test_a_changed_policy_gives_another_version(tmp_path, monkeypatch):
    first = build_live_shell(_dist(tmp_path / "a"))
    monkeypatch.setattr(live_answer, "LIVE_CSP", "default-src 'none'")
    second = build_live_shell(_dist(tmp_path / "b"))
    assert second.body == first.body and second.version != first.version


@pytest.mark.parametrize("built", [True, False])
async def test_config_json_names_the_frame_when_it_is_built(tmp_path, built):
    console = _dist(tmp_path) if built else tmp_path
    app = FastAPI()
    _mount_console(app, console_dir=console)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        flags = (await c.get("/console/config.json")).json()
    expected = f"/live-answer/frame?v={build_live_shell(console).version}" if built else None
    assert flags.get("live_frame") == expected
