"""docs_url must reach the browser via GET /console/config.json.

The console SPA is served as a static index.html (no template seam), so
server-side config reaches the page from the config route the server
registers before the static mount: ``GET /console/config.json`` answers
``{"docs_url": ..., "version": ...}`` with ``no-cache``. This test
asserts docs_url rides that seam.
"""

from __future__ import annotations

from fastapi import FastAPI
from starlette.testclient import TestClient

from primer.api.app import _mount_console
from primer.api.version import APP_VERSION


def test_docs_url_is_served_by_the_console_config_route(tmp_path) -> None:
    docs_url = "https://docs.example.test/"
    app = FastAPI()
    # console_dir points at an empty directory (no index.html) so the test
    # pins the config route alone (the static mount is irrelevant here).
    _mount_console(app, console_dir=tmp_path, docs_url=docs_url)

    client = TestClient(app)
    resp = client.get("/console/config.json")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-cache"
    body = resp.json()
    assert body["docs_url"] == docs_url
    assert body["version"] == APP_VERSION