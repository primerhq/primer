"""The .md file doc's Text | Preview switch and mermaid diagrams.

A local workspace holds one markdown file with a heading, a table and a
```mermaid fence. Opening it in the console must show the switch beside Save,
default to Preview, render the heading and the table through the house
markdown renderer, turn the mermaid block into a real SVG (the vendored
mermaid loading lazily), and Text must bring the textarea back with the file's
content in it.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import httpx
from playwright.sync_api import expect

from tests.ui_e2e._studio_helpers import open_doc

MD_CONTENT = """# Preview Journey

A table:

| key | value |
|-----|-------|
| a   | 1     |

```mermaid
graph TD;
  A-->B;
```
"""


def _seed_workspace(base_url: str, suffix: str, tmp_path: Path) -> str:
    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        r = c.post("/v1/workspace_providers", json={
            "id": f"mdp-wp-{suffix}", "provider": "local",
            "config": {"kind": "local", "root_path": str(tmp_path)},
        })
        assert r.status_code == 201, f"seed wp failed: {r.status_code} {r.text}"
        r = c.post("/v1/workspace_templates", json={
            "id": f"mdp-tpl-{suffix}", "description": "markdown preview journey",
            "provider_id": f"mdp-wp-{suffix}", "backend": {"kind": "local"},
        })
        assert r.status_code == 201, f"seed tpl failed: {r.status_code} {r.text}"
        r = c.post("/v1/workspaces", json={"template_id": f"mdp-tpl-{suffix}"})
        assert r.status_code == 201, f"seed workspace failed: {r.status_code} {r.text}"
        wid = r.json()["id"]
        r = c.put(
            f"/v1/workspaces/{wid}/files?path=notes.md",
            json={"content": MD_CONTENT, "encoding": "text"},
        )
        assert r.status_code in (200, 201, 204), f"seed file failed: {r.status_code} {r.text}"
    return wid


def test_a_markdown_file_opens_in_a_rendered_preview_with_mermaid(
    page, base_url: str, console_url: str, unique_suffix: str, tmp_path: Path,
) -> None:
    wid = _seed_workspace(base_url, unique_suffix, tmp_path)
    open_doc(page, console_url, wid, "file", "notes.md")
    doc = page.get_by_test_id("nv-file-doc:notes.md")
    expect(doc).to_be_visible(timeout=30_000)

    # The switch is there, beside Save, and the file opens in Preview.
    switch = doc.get_by_test_id("nv-file-md-switch")
    expect(switch).to_be_visible()
    preview_btn = doc.get_by_test_id("nv-file-md-preview")
    expect(preview_btn).to_have_attribute("aria-pressed", "true")
    expect(doc.get_by_test_id("nv-md-preview")).to_be_visible()
    expect(doc.get_by_test_id("nv-file-edit")).to_have_count(0)

    # The house renderer drew the heading and the table.
    view = doc.get_by_test_id("nv-md-preview")
    expect(view.locator("h1.md-h1")).to_contain_text("Preview Journey")
    # The house renderer draws the table's header row as <th> cells and the
    # data rows as <td> cells (ui/vendor/markdown.jsx); "value" is a header
    # string, so the journey addresses the header through th and a data cell
    # through td (the unit test checks the same markup).
    expect(view.locator("table.md-table th", has_text="value")).to_be_visible()
    expect(view.locator("table.md-table td", has_text="1")).to_be_visible()

    # The mermaid fence became a real diagram: the lazy load lands and the
    # block swaps from its source placeholder to mermaid's SVG.
    block = view.get_by_test_id("nv-mermaid-block")
    expect(block).to_have_attribute("data-state", "ready", timeout=30_000)
    expect(block.locator("svg")).to_be_visible()

    # Text brings the textarea back, with the file's content in it.
    doc.get_by_test_id("nv-file-md-text").click()
    editor = doc.get_by_test_id("nv-file-edit")
    expect(editor).to_be_visible()
    expect(editor).to_have_value(MD_CONTENT)
    # The draft survives the switch back to Preview.
    doc.get_by_test_id("nv-file-md-preview").click()
    expect(doc.get_by_test_id("nv-md-preview")).to_contain_text("Preview Journey")