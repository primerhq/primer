"""The preview of a workspace's .mdx and .html files: an .mdx file draws on its own, and an .html file's page runs in a
sealed frame that fetches nothing and reaches no host."""

from __future__ import annotations

from pathlib import Path

import httpx
from playwright.sync_api import Page, Route, expect

from tests.ui_e2e._session_seed import delete_paths

_TIMEOUT_MS = 60_000

_AWAY = "https://live-answer.invalid/"

_COUNTER = r"""---
owner: nobody
---
import { useState } from "react";

export const title = "Counter";

export function Counter() {
  const [n, setN] = useState(0);
  return <button onClick={() => setN(n + 1)}>Count: {n}</button>;
}

# {title}

<Counter />
"""

_PAGE = f"""<!doctype html>
<html><body>
<p id="ran"></p>
<p id="said">waiting</p>
<img src="{_AWAY}?d=img" alt="x">
<script>
  document.getElementById("ran").textContent = "script ran";
  fetch("{_AWAY}?d=fetch").then(
    () => document.getElementById("said").textContent = "call made",
    () => document.getElementById("said").textContent = "call refused",
  );
</script>
<script src="{_AWAY}?d=src"></script>
</body></html>
"""


def _workspace(base_url: str, root: Path, suffix: str) -> tuple[str, list[str]]:
    """A local provider, a template on it and a workspace made from it; the rows to delete."""
    wp, tpl = f"fp-wp-{suffix}", f"fp-tpl-{suffix}"
    created = [f"/v1/workspace_providers/{wp}", f"/v1/workspace_templates/{tpl}"]
    with httpx.Client(base_url=base_url, timeout=60.0) as c:
        r = c.post("/v1/workspace_providers", json={
            "id": wp, "provider": "local", "config": {"kind": "local", "root_path": str(root)},
        })
        assert r.status_code == 201, r.text
        r = c.post("/v1/workspace_templates", json={
            "id": tpl, "description": "file preview journey", "provider_id": wp, "backend": {"kind": "local"},
        })
        assert r.status_code == 201, r.text
        r = c.post("/v1/workspaces", json={"template_id": tpl})
        assert r.status_code == 201, r.text
        created.append(f"/v1/workspaces/{r.json()['id']}")
        return r.json()["id"], created


def _put(c: httpx.Client, wid: str, path: str, content: str) -> None:
    r = c.put(f"/v1/workspaces/{wid}/files", params={"path": path}, json={"content": content, "encoding": "text"})
    assert r.status_code == 204, r.text


def test_a_file_preview_runs_in_a_frame_that_cannot_fetch(
    page: Page,
    base_url: str,
    console_root_url: str,
    tmp_path,
    unique_suffix: str,
    console_messages: list[dict],
    assert_no_console_errors_fn,
) -> None:
    console_messages.clear()
    reached: list[str] = []

    def away(route: Route) -> None:
        reached.append(route.request.url)
        route.abort()

    page.context.route(f"{_AWAY}**", away)
    wid, created = _workspace(base_url, tmp_path, unique_suffix)
    try:
        with httpx.Client(base_url=base_url, timeout=60.0) as c:
            _put(c, wid, "report.mdx", _COUNTER)
            _put(c, wid, "page.html", _PAGE)

        studio = f"{console_root_url}/studio/w/{wid}/files"

        # The .mdx file opens on its preview: the heading and the counter show without a press.
        page.goto(f"{studio}/report.mdx", wait_until="domcontentloaded")
        frame = page.frame_locator('iframe[title="Preview"]')
        expect(frame.get_by_role("heading", name="Counter")).to_be_visible(timeout=_TIMEOUT_MS)
        expect(frame.get_by_role("button", name="Count: 0")).to_be_visible(timeout=_TIMEOUT_MS)
        frame.get_by_role("button", name="Count: 0").click()
        expect(frame.get_by_role("button", name="Count: 1")).to_be_visible(timeout=_TIMEOUT_MS)

        # The .html file opens on its code; a press on Preview draws the page.
        page.goto(f"{studio}/page.html", wait_until="domcontentloaded")
        expect(page.get_by_role("button", name="Preview")).to_be_visible(timeout=_TIMEOUT_MS)
        page.get_by_role("button", name="Preview").click()
        page_frame = page.frame_locator('iframe[title="Preview"]')
        expect(page_frame.get_by_text("script ran")).to_be_visible(timeout=_TIMEOUT_MS)
        expect(page_frame.get_by_text("call refused")).to_be_visible(timeout=_TIMEOUT_MS)
        page.wait_for_timeout(1_000)
        assert reached == [], reached

        assert_no_console_errors_fn(
            console_messages,
            ignore_patterns=[r"status of 404", r"Content[- ]Security[- ]Policy", r"ERR_FAILED"],
        )
    finally:
        left = delete_paths(base_url, created)
        assert not left, f"seeded rows that could not be deleted: {left}"