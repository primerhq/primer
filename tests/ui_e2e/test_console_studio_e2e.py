"""Studio session surface: composer, tabs, and trace drawer.

These tests exercise the core studio interactions against a live server:
- navigating to a specific session by URL,
- verifying the composer is visible and positioned correctly,
- testing split/close split buttons,
- opening and closing the trace drawer,
- keeping a file tab's unsaved edits, and asking before closing it.

The tests skip when the server does not serve ``/console/``.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from playwright.sync_api import expect

_RENDER_TIMEOUT_MS = 30_000

# These two endpoints intentionally return 404 when no gate is pending.
_EXPECTED_GATE_404 = ("/tool_approval/pending", "/ask_user/pending")


@pytest.fixture(scope="module")
def console_root_url(base_url: str) -> str:
    """The SPA root, or a clean skip when the server has no build to serve."""
    url = f"{base_url}/console/"
    try:
        with httpx.Client(timeout=10.0) as c:
            resp = c.get(url)
    except httpx.HTTPError as exc:
        pytest.skip(f"server at {base_url} not reachable: {exc}")
    if resp.status_code != 200:
        pytest.skip(
            f"{url} answered {resp.status_code}: the server has no "
            "console build (run pnpm build inside web/)"
        )
    return url


def test_studio_session_composer_tabs_and_trace(
    page,
    base_url: str,
    console_root_url: str,
    console_messages: list[dict],
    failed_requests: list[dict],
    assert_no_console_errors_fn,
) -> None:
    console_messages.clear()
    failed_requests.clear()

    from tests._support.default_workspace import default_workspace_id_sync

    wid = default_workspace_id_sync(base_url)
    with httpx.Client(base_url=base_url, timeout=60.0) as c:
        r = c.post(f"/v1/workspaces/{wid}/main_session")
    assert r.status_code in (200, 201), f"could not create main session: {r.status_code} {r.text}"
    sid = r.json()["id"]

    session_url = f"{console_root_url.rstrip('/')}/studio/w/{wid}/s/{sid}"
    resp = page.goto(session_url, wait_until="domcontentloaded")
    assert resp is not None and resp.status == 200

    nav = page.get_by_role("navigation", name="Primary")
    nav.wait_for(state="visible", timeout=_RENDER_TIMEOUT_MS)
    session_header = page.get_by_test_id("session-header")
    session_header.wait_for(state="visible", timeout=_RENDER_TIMEOUT_MS)

    page.get_by_text("Needs you", exact=True).first.wait_for(state="visible", timeout=10_000)

    composer = page.get_by_test_id("composer")
    composer.wait_for(state="visible", timeout=10_000)
    box = composer.bounding_box()
    assert box is not None and box["y"] + box["height"] <= page.viewport_size["height"] + 2

    composer_input = page.get_by_test_id("composer-input")
    composer_input.wait_for(state="visible", timeout=10_000)

    tab_bar = page.get_by_test_id("tab-bar")
    tab_bar.wait_for(state="visible", timeout=10_000)

    split_button = page.get_by_test_id("split-right-button")
    split_button.wait_for(state="visible", timeout=10_000)
    split_button.click()
    close_split = page.get_by_test_id("close-split-button")
    close_split.wait_for(state="visible", timeout=5_000)
    close_split.click()

    trace_toggle = page.get_by_test_id("trace-toggle")
    trace_toggle.click()
    dialog = page.get_by_role("dialog")
    dialog.wait_for(state="visible", timeout=10_000)
    page.keyboard.press("Escape")
    dialog.wait_for(state="hidden", timeout=10_000)

    # Filter out expected 404s for gate polling when no gate is pending.
    unexpected_failures = [
        r for r in failed_requests
        if not (
            r.get("status") == 404
            and any(path in r.get("url", "") for path in _EXPECTED_GATE_404)
        )
    ]

    assert_no_console_errors_fn(console_messages, ignore_patterns=[r"status of 404"])
    assert not unexpected_failures, (
        "the console made failing requests:\n"
        + "\n".join(f"  {r['status'] or r['failure']} {r['url']}" for r in unexpected_failures)
    )


def test_studio_file_tab_keeps_unsaved_edits(
    page,
    base_url: str,
    console_root_url: str,
) -> None:
    from tests._support.default_workspace import default_workspace_id_sync

    wid = default_workspace_id_sync(base_url)
    run = uuid.uuid4().hex[:8]
    kept, other = f"unsaved-{run}-a.txt", f"unsaved-{run}-b.txt"
    files = f"/v1/workspaces/{wid}/files"
    studio = f"{console_root_url.rstrip('/')}/studio/w/{wid}/files"
    editor = page.locator('[data-testid="cm-host"] .cm-content')

    def tab(name: str):
        return page.get_by_test_id("tab").filter(has_text=name)

    with httpx.Client(base_url=base_url, timeout=60.0) as c:
        for name in (kept, other):
            r = c.put(files, params={"path": name}, json={"content": "on disk\n", "encoding": "text"})
            assert r.status_code == 204, f"could not write {name}: {r.status_code} {r.text}"
        try:
            page.goto(f"{studio}/{other}", wait_until="domcontentloaded")
            expect(editor).to_contain_text("on disk", timeout=_RENDER_TIMEOUT_MS)
            page.goto(f"{studio}/{kept}", wait_until="domcontentloaded")
            expect(editor).to_contain_text("on disk", timeout=_RENDER_TIMEOUT_MS)
            editor.click()
            page.keyboard.type("typed ")
            expect(tab(kept).get_by_test_id("dirty-dot")).to_be_visible()

            tab(other).click()
            expect(editor).not_to_contain_text("typed")
            tab(kept).click()
            expect(editor).to_contain_text("typed")

            dialog = page.get_by_role("dialog")
            close = page.get_by_role("button", name=f"Close {kept}")
            close.click()
            expect(dialog).to_contain_text(f"Discard your changes to {kept}?")
            dialog.get_by_role("button", name="Cancel").click()
            expect(editor).to_contain_text("typed")

            close.click()
            dialog.get_by_role("button", name="Discard changes").click()
            expect(tab(kept)).to_have_count(0)
        finally:
            for name in (kept, other):
                c.delete(files, params={"path": name})
