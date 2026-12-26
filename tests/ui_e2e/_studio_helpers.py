"""Playwright helpers for driving one workspace's console; the names predate the current shell.

Bodies delegate to ``_shell_helpers``. A workspace has one URL (``#/w/<wid>``), a session is a tab with one document for
every binding kind (so ``kind`` is ignored), and attention is the always-mounted Inbox. No server is started here.
"""

from __future__ import annotations

from playwright.sync_api import Page, expect

from tests.ui_e2e._shell_helpers import (
    SHELL_CONSOLE_IGNORES,
    open_doc,
    open_overlay,
    open_palette,
    open_shell,
    run_verb,
    session_row,
    shell_state,
    shell_url,
)

__all__ = [
    "STUDIO_CONSOLE_IGNORES",
    "action_item_for_session",
    "expand_debug_sidebar",
    "files_list",
    "is_studio_v2",
    "kind_text",
    "open_palette",
    "open_provider_catalog",
    "open_session_in_studio",
    "open_session_via_sidebar",
    "open_studio",
    "open_workspace_settings",
    "run_verb",
    "session_row",
    "sessions_list",
    "studio_url",
]

# The shell polls GET /v1/internal_collections/config, which 404s while Internal Collections are inactive: allow it
# where a test asserts a clean console.
STUDIO_CONSOLE_IGNORES = [
    *SHELL_CONSOLE_IGNORES,
    r"/v1/internal_collections/config",
    r"internal_collections/config",
    r"Failed to load resource:.*status of 404",
]


def studio_url(console_url: str, wid: str) -> str:
    """The console URL for a workspace (``#/w/<wid>``)."""
    return shell_url(console_url, wid)


def is_studio_v2(page: Page) -> bool:
    """True once the shell has mounted."""
    page.get_by_test_id("nv-root").wait_for(state="attached", timeout=20_000)
    return True


# The shell's words for a waiting item ("Question" for ask_user, "Approve <tool>" for an approval); journeys ask here.
_SHELL_KIND_COPY = {
    "ask_user": "Question",
    "approval": "Approve",
    "ask_approval": "Approve",
}


def kind_text(page: Page, kind: str) -> str:
    """The text an attention item renders for a park ``kind``."""
    return _SHELL_KIND_COPY.get(kind, kind)


def sessions_list(page: Page):
    """The rail's session area (Inbox and workspace tree)."""
    return page.get_by_test_id("nv-rail-sections")


def files_list(page: Page, *, timeout: int = 10_000):
    """The file tree in the right-side panel."""
    files = page.get_by_test_id("nv-files")
    expect(files).to_be_visible(timeout=timeout)
    return files


def open_studio(page: Page, console_url: str, wid: str, *, timeout: int = 20_000) -> None:
    """Navigate to a workspace and wait for the console's regions to mount."""
    open_shell(page, console_url, wid, timeout=timeout)
    for region in ("nv-rail", "nv-center"):
        expect(page.get_by_test_id(region)).to_be_visible(timeout=10_000)


def open_session_in_studio(
    page: Page,
    console_url: str,
    wid: str,
    sid: str,
    *,
    kind: str = "agent",
    timeout: int = 20_000,
) -> None:
    """Deep-link a session open as a tab and wait for the tab; ``kind`` is ignored."""
    del kind
    open_doc(page, console_url, wid, "session", sid, timeout=timeout)
    expect(page.get_by_test_id(f"nv-session-doc:{sid}")).to_be_visible(timeout=timeout)


def open_session_via_sidebar(
    page: Page,
    console_url: str,
    wid: str,
    *,
    kind: str = "agent",
    timeout: int = 20_000,
):
    """Open a session by clicking its tree row (for journeys about that click) and return the row. The tree starts
    collapsed: ``wid``'s row is expanded only when no session row shows.
    """
    del kind
    open_studio(page, console_url, wid, timeout=timeout)
    ws_row = page.get_by_test_id(f"nv-rail-ws:{wid}")
    expect(ws_row).to_be_visible(timeout=timeout)
    rows = page.locator('[data-testid^="nv-rail-ws-session:"]')
    if rows.count() == 0:
        ws_row.click()
    row = rows.first
    expect(row).to_be_visible(timeout=timeout)
    row.click()
    expect(
        page.locator('[data-testid^="nv-tg-tab:session:"]').first
    ).to_be_visible(timeout=timeout)
    return row


def open_workspace_settings(
    page: Page,
    console_url: str,
    wid: str,
    section: str,
    *,
    timeout: int = 20_000,
):
    """Open a workspace's settings and select ``section`` (files, sessions, events, log, channels, config or destroy).

    Returns the overlay body, so queries stay inside it and miss the modals drawn on top. It assigns ``location.hash``
    (see ``open_view``).
    """
    fragment = f"#/w/{wid}?overlay=workspaces:detail:{wid}"
    current_origin = page.url.split("#", 1)[0].rstrip("/")
    console_origin = console_url.rstrip("/")
    if current_origin == console_origin:
        page.evaluate("(h) => { window.location.hash = h; }", fragment)
    else:
        page.goto(f"{console_url}{fragment}")
    body = page.get_by_test_id("nv-overlay-body")
    expect(body).to_be_visible(timeout=timeout)
    tab = page.get_by_test_id(f"workspace-tab:{section}")
    expect(tab).to_be_visible(timeout=timeout)
    tab.click()
    return body


def expand_debug_sidebar(page: Page, *, timeout: int = 10_000) -> None:
    """Assert the Inbox, the always-mounted attention feed, is there."""
    expect(page.get_by_test_id("nv-rail-inbox")).to_be_visible(timeout=timeout)


def action_item_for_session(page: Page, sid: str):
    """The Inbox row of a parked session, keyed by session id so other parks on a shared database do not match."""
    return page.locator(f'[data-testid="nv-rail-inbox-row:{sid}"]').first


def open_provider_catalog(
    page: Page,
    console_url: str,
    *,
    wid: str | None = None,
    cls: str | None = None,
    instance_id: str | None = None,
    via: str = "url",
    timeout: int = 20_000,
):
    """Open the provider catalog, by URL (``via="url"``) or by its palette verb (``via="palette"``, the reachable path).

    Waits for ``nv-root`` first (the shell hears ``hashchange`` only once mounted) and assigns the hash once: a retry
    would hide a first-hash bug. On a miss it reports ``shell_state``. ``wid`` defaults to the open workspace.
    """
    if via == "url":
        target = "providers"
        if cls:
            target += ":" + cls
            if instance_id:
                target += ":" + instance_id
        fragment = (
            f"#/w/{wid}?overlay={target}" if wid else f"#/w/?overlay={target}"
        )
        current_origin = page.url.split("#", 1)[0].rstrip("/")
        console_origin = console_url.rstrip("/")
        if current_origin == console_origin:
            try:
                expect(page.get_by_test_id("nv-root")).to_be_visible(timeout=timeout)
            except AssertionError as exc:
                raise AssertionError(f"the console shell never mounted, so the catalog could not be opened: {shell_state(page)}\n{exc}") from exc
            page.evaluate("(h) => { window.location.hash = h; }", fragment)
        else:
            page.goto(f"{console_url}{fragment}")
        body = page.get_by_test_id("nv-overlay-body")
        try:
            expect(body).to_be_visible(timeout=timeout)
        except AssertionError as exc:
            raise AssertionError(f"the providers overlay did not open after {fragment!r}: {shell_state(page)}\n{exc}") from exc
        return body

    # The pointer path: the Providers nav row renders the catalog inline, so a user can find it without a URL.
    expect(page.get_by_test_id("nv-root")).to_be_visible(timeout=20_000)
    page.get_by_test_id("nv-go-platform").click()
    row = page.get_by_test_id("nv-plat-row:providers")
    expect(row).to_be_visible(timeout=10_000)
    row.click()
    body = page.get_by_test_id("nv-plat-page:providers")
    expect(body).to_be_visible(timeout=timeout)
    return body
