"""Playwright helpers for the console: journeys drive it through this layer, so a shell change is one edit here.

Test ids: nv-root, nv-topbar, nv-actbar, nv-center, nv-tg-tab:<kind>:<ref>, nv-overlay:<name>, nv-palette,
nv-rail-inbox(-row:<sid>), nv-rail-ws:<wid>, nv-rail-ws-session:<sid> (the workspace tree starts collapsed).
"""

from __future__ import annotations

import re

from playwright.sync_api import Page, expect

from tests._support.default_workspace import default_workspace_id_sync

SHELL_CONSOLE_IGNORES = [
    r"net::ERR_ABORTED",
    r"favicon",
    r"status of 404",
]


def shell_state(page) -> str:
    """The page's url, hash and counts of the shell, overlay and setup-wizard elements, for a failure message.

    It tells a shell that never mounted from a setup wizard or a lost hash. It never raises: it runs on a failing path,
    where a second exception would bury the first.
    """
    try:
        hash_now = repr(page.evaluate("window.location.hash"))
    except Exception as exc:  # noqa: BLE001 - a closed page must not hide the failure being described
        hash_now = f"<unreadable: {type(exc).__name__}>"
    counts = {}
    for name, locator in (("nv-root", lambda: page.get_by_test_id("nv-root")), ("nv-overlay-body", lambda: page.get_by_test_id("nv-overlay-body")),
                          ("setup-wizard", lambda: page.get_by_text("Configure this install"))):
        try:
            counts[name] = locator().count()
        except Exception:  # noqa: BLE001 - see above
            counts[name] = "?"
    try:
        url = repr(page.url)
    except Exception:  # noqa: BLE001 - see above
        url = "<unreadable>"
    return f"url={url} hash={hash_now} " + " ".join(f"{k}={v}" for k, v in counts.items())


def default_wid(console_url: str) -> str:
    """The default workspace's id, asked of the server behind ``console_url`` and cached per server.

    Do not name it: it is ``primer`` on an older install and ``prime`` on a fresh one.
    """
    return default_workspace_id_sync(console_url.removesuffix("/").removesuffix("/console"))


def shell_url(console_url: str, wid: str) -> str:
    return f"{console_url}#/w/{wid}"


def open_shell(page: Page, console_url: str, wid: str, *, timeout: int = 20_000) -> None:
    page.goto(shell_url(console_url, wid))
    expect(page.get_by_test_id("nv-root")).to_be_visible(timeout=timeout)


def open_doc(page: Page, console_url: str, wid: str, kind: str, ref: str,
             *, anchor: str | None = None, timeout: int = 45_000) -> None:
    """Deep-link a document open and wait for its tab.

    The budget is generous: the console boots on its first workspace, then follows the url to the target one.
    """
    url = f"{console_url}#/w/{wid}?doc={kind}:{ref}"
    if anchor:
        url += f"#{anchor}"
    page.goto(url)
    # RETARGET (uiv2 R2): the tab-group host's tabs carry the nv-tg-
    # prefix (nv-tab-groups.jsx); the doc= grammar and restore are
    # unchanged.
    expect(page.get_by_test_id(f"nv-tg-tab:{kind}:{ref}")).to_be_visible(
        timeout=timeout)


def open_overlay(page: Page, console_url: str, wid: str, name: str,
                 *, timeout: int = 20_000) -> None:
    """Navigate to a workspace-scoped ``?overlay=`` route and wait for it to render; see ``open_view`` for the hash."""
    fragment = f"#/w/{wid}?overlay={name}"
    current_origin = page.url.split("#", 1)[0].rstrip("/")
    console_origin = console_url.rstrip("/")
    if current_origin == console_origin:
        page.evaluate("(h) => { window.location.hash = h; }", fragment)
    else:
        page.goto(f"{console_url}{fragment}")
    expect(page.get_by_test_id(f"nv-overlay:{name}")).to_be_visible(timeout=timeout)


def open_view(page: Page, console_url: str, wid: str, view: str,
              *, timeout: int = 20_000) -> None:
    """Navigate to a workspace-scoped ``?view=`` route and wait for it to render.

    It assigns ``location.hash`` in the page: a ``page.goto`` that differs only by hash is a same-document navigation,
    and Playwright does not promise it fires the ``hashchange`` the console listens for.
    """
    fragment = f"#/w/{wid}?view={view}"
    current_origin = page.url.split("#", 1)[0].rstrip("/")
    console_origin = console_url.rstrip("/")
    if current_origin == console_origin:
        page.evaluate("(h) => { window.location.hash = h; }", fragment)
    else:
        page.goto(f"{console_url}{fragment}")


# A stand-in for a Workspace templates page not yet built: install it before the bundle runs so
# ``view=platform:templates`` mounts its frame. A real page replaces it. Assert the frame and sidebar row, not the
# stand-in.
TEMPLATES_PAGE_STAND_IN = """
window.WT_TemplatesPage = function () {
  return window.React.createElement("div", { "data-testid": "wt-stand-in" }, "Workspace templates");
};
"""


def install_templates_page_stand_in(page: Page) -> None:
    """Make ``window.WT_TemplatesPage`` a function on every load of this page from now on, and reload so the document that is open has it too."""
    page.add_init_script(TEMPLATES_PAGE_STAND_IN)
    page.reload()


def open_root(page: Page, console_url: str) -> None:
    """Navigate back to the bare console root; see ``open_view`` for the hash.

    No assertion after it: the shell is ``nv-root`` on desktop and ``nv-mobile-shell`` on mobile, so the caller waits.
    """
    fragment = "#/"
    current_origin = page.url.split("#", 1)[0].rstrip("/")
    console_origin = console_url.rstrip("/")
    if current_origin == console_origin:
        page.evaluate("(h) => { window.location.hash = h; }", fragment)
    else:
        page.goto(f"{console_url}{fragment}")


def open_console_with_query(page: Page, console_url: str, query: str) -> None:
    """Load the console root with a query string (``?sso_error=<code>`` after a failed browser sign-in).

    A full navigation on purpose: the query is read only when the page loads, and the login screen renders instead of
    the shell, so there is no ``nv-root`` to wait for.
    """
    page.goto(f"{console_url}{query}", wait_until="domcontentloaded")


def open_gate(page: Page, console_url: str) -> None:
    """Load the console root without waiting for the shell, for what the gate shows instead of it (login, wizard,
    error).
    """
    page.goto(console_url, wait_until="domcontentloaded")


def open_setup_wizard(page: Page, console_url: str, *, timeout: int = 15_000) -> None:
    """Load the console root while the first-boot gate shows and wait for the wizard card.

    The gate renders instead of the shell; the caller has already made the setup API answer "not set up".
    """
    page.goto(console_url, wait_until="domcontentloaded")
    expect(page.get_by_text("Configure this install")).to_be_visible(timeout=timeout)
    # The card shows "Checking this install..." while the wizard reads what is already saved; wait for the step label itself.
    expect(page.locator(".setup-progress")).to_contain_text(re.compile(r"of 2", re.I), timeout=timeout)


def open_palette(page: Page) -> None:
    """Open the command palette from the topbar search field, the visible way in."""
    expect(page.get_by_test_id("nv-root")).to_be_visible(timeout=20_000)
    chip = page.get_by_test_id("nv-search-btn")
    expect(chip).to_be_visible(timeout=20_000)
    chip.click()
    expect(page.get_by_test_id("nv-palette")).to_be_visible(timeout=10_000)


def run_verb(page: Page, label: str, *, row_key: str | None = None) -> None:
    """Fill the palette and click the narrowed row.

    ``row_key`` clicks the exact row by ``data-row-key``: the rows can reorder while the palette polls, which ``.first``
    races. Without it the first row is clicked.
    """
    open_palette(page)
    page.get_by_test_id("nv-palette-input").fill(label)
    if row_key is not None:
        row = page.locator(f'button.nv-palette-row[data-row-key="{row_key}"]')
        # A verb's availability is read when the palette opens, and the session context can land late after a reload:
        # reopen, a bounded number of times, until the row is listed.
        for _ in range(2):
            try:
                expect(row).to_be_visible(timeout=8_000)
                break
            except AssertionError:
                page.keyboard.press("Escape")
                open_palette(page)
                page.get_by_test_id("nv-palette-input").fill(label)
        row.click()
    else:
        page.get_by_test_id("nv-palette-row").first.click()


def session_row(page: Page, sid: str, wid: str, *, timeout: int = 10_000):
    """The workspace tree row for a session; the tree starts collapsed, so ``wid``'s row is expanded first (once)."""
    ws_row = page.get_by_test_id(f"nv-rail-ws:{wid}")
    expect(ws_row).to_be_visible(timeout=timeout)
    row = page.get_by_test_id(f"nv-rail-ws-session:{sid}")
    if row.count() == 0:
        ws_row.click()
    return row


def attention_item(page: Page, sid: str):
    """The Inbox row that leads a session waiting on a person; opening it shows the decision card."""
    return page.get_by_test_id(f"nv-rail-inbox-row:{sid}")


# Legacy #/<page> routes open as overlays: the key is the path, the value the target, {id} the caller's last segment.

LEGACY_ROUTE_OVERLAYS = {
    "agents": "agents",
    "graphs": "graphs",
    "triggers": "triggers",
    "toolsets": "toolsets",
    "tools": "tools",
    "approvals": "approvals",
    "workspaces": "workspaces",
    "workspaces/templates": "workspaces:templates",
    "workspaces/providers": "providers:workspace",
    "channels": "channels",
    "channels/channels": "channels",
    "channels/associations": "channels:rules",
    "channels/rules": "channels:rules",
    "channels/providers": "providers:channel",
    "knowledge/collections": "collections",
    "subsystems/internal-collections": "internal-collections",
    "ssp": "providers:ssp",
    "providers": "providers",
    "providers/llm": "providers:llm",
    "providers/agent_runtime": "providers:agent_runtime",
    "providers/embedding": "providers:embedding",
    "providers/cross_encoder": "providers:cross_encoder",
    "providers/stt": "providers:stt",
    "providers/tts": "providers:tts",
    "providers/web_search": "providers:web_search",
    "providers/web_fetch": "providers:web_fetch",
    "providers/artifact_storage": "providers:artifact_storage",
    "providers/model_profile": "providers:model_profile",
}


def overlay_target(route: str) -> str:
    """Translate a legacy console route (a trailing record id is allowed) into an overlay target.

    Raises on an unknown route, so a lost surface is not a silent no-op.
    """
    path = route.lstrip("#").lstrip("/").rstrip("/")
    if path in LEGACY_ROUTE_OVERLAYS:
        return LEGACY_ROUTE_OVERLAYS[path]
    head, _, tail = path.rpartition("/")
    if head in LEGACY_ROUTE_OVERLAYS and tail:
        target = LEGACY_ROUTE_OVERLAYS[head]
        # The grammar is name[:section[:id]]: a target without a section leaves that slot empty before the id.
        return f"{target}:{tail}" if ":" in target else f"{target}::{tail}"
    raise AssertionError(
        f"no console overlay for legacy route {route!r}; add it to "
        "LEGACY_ROUTE_OVERLAYS or drive the surface it moved to"
    )


def wait_for_overlay_url(page: Page, route: str, *,
                         timeout: int = 15_000) -> None:
    """Wait until the URL is ``#/w/<wid>?overlay=<name>[:<section>[:<id>]]`` for the overlay that replaced ``route``."""
    target = overlay_target(route)
    try:
        page.wait_for_url(f"**overlay={target}**", timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - re-raised with the URL
        raise AssertionError(
            f"never reached overlay={target!r} for route {route!r}.\n"
            f"  current url: {page.url}"
        ) from exc


def open_legacy_route(page: Page, console_url: str, route: str,
                      *, tab: str | None = None, wid: str | None = None,
                      timeout: int = 45_000):
    """Open the overlay that replaced a legacy console route.

    Without ``wid`` the console picks the first workspace and then opens the overlay, a chain like ``open_doc``'s, so it
    has the same 45 s budget.
    """
    target = overlay_target(route)
    if tab:
        # A tabbed detail page states its tab in the section slot, which
        # is the same slot the router shim reads back as query.tab.
        head, _, rest = target.partition(":")
        record = rest.rpartition(":")[2] if rest else ""
        target = f"{head}:{tab}:{record}" if record else f"{head}:{tab}"
    name = target.split(":")[0]
    prefix = f"#/w/{wid}" if wid else "#/"
    fragment = f"{prefix}?overlay={target}"

    # The console is already loaded, so assign ``location.hash`` (see ``open_view``); ``goto`` only off this origin.
    current_origin = page.url.split("#", 1)[0].rstrip("/")
    console_origin = console_url.rstrip("/")
    if current_origin == console_origin:
        page.evaluate("(h) => { window.location.hash = h; }", fragment)
    else:
        page.goto(f"{console_url}{fragment}")

    body = page.get_by_test_id("nv-overlay-body")
    expect(body).to_be_visible(timeout=timeout)
    expect(page.get_by_test_id(f"nv-overlay:{name}")).to_be_visible(timeout=timeout)
    return body


# ---- Mobile shell (NV_MobileShell) ----
# At 639px and below the console mounts a different root that ignores ?overlay=. A platform overlay named like a mobile
# Platform nav id opens the More tab's read-only fact sheet, so these helpers drive the mobile shell on its own terms.

MOBILE_TABS = ["inbox", "spaces", "files", "more"]


def _mobile_shell_facts(page: Page) -> dict:
    """In-page facts that explain a missing mobile shell: ``innerWidth``, the persisted ``force-desktop`` flag
    (``primer.force-desktop`` in localStorage) and ``data-mobile``. Never raises: it runs on the failure path.
    """
    try:
        return page.evaluate(
            """() => {
                const root = document.querySelector('[data-testid="nv-root"]');
                return {
                    innerWidth: window.innerWidth,
                    forceDesktop: localStorage.getItem('primer.force-desktop'),
                    dataMobile: root ? root.getAttribute('data-mobile') : null,
                    hash: window.location.hash,
                };
            }"""
        )
    except Exception:  # noqa: BLE001 - a page mid-reload must not hide the failure being described
        return {"innerWidth": None, "forceDesktop": None, "dataMobile": None, "hash": None}


def boot_mobile_shell(page: Page, url: str, *, timeout: int = 45_000) -> None:
    """Boot the console at the full URL ``url`` and wait for the mobile shell to mount.

    45 s covers a cold boot on a loaded CI runner. A timeout reports the viewport facts; do not reload or resize after a
    failure, which would hide a boot race.
    """
    shell = page.get_by_test_id("nv-mobile-shell")
    page.goto(url)
    try:
        expect(shell).to_be_visible(timeout=timeout)
        return
    except Exception:  # noqa: BLE001 - replace the timeout with product-state diagnostics
        facts = _mobile_shell_facts(page)
    raise AssertionError(
        "the mobile shell (nv-mobile-shell) never mounted; in-page facts: "
        f"innerWidth={facts.get('innerWidth')} "
        f"force-desktop={facts.get('forceDesktop')!r} "
        f"nv-root[data-mobile]={facts.get('dataMobile')!r} "
        f"hash={facts.get('hash')!r}"
    )


def open_mobile_shell(page: Page, console_url: str, *, timeout: int = 45_000) -> None:
    """``boot_mobile_shell`` at the root url. A deep link that must be consumed calls ``boot_mobile_shell`` itself."""
    boot_mobile_shell(page, f"{console_url}#/", timeout=timeout)


def open_mobile_tab(page: Page, console_url: str, tab_id: str, *, timeout: int = 45_000):
    """Open one of the mobile bottom-nav tabs (Inbox, Spaces, Files, More)."""
    open_mobile_shell(page, console_url, timeout=timeout)
    page.get_by_role("tab", name=tab_id.capitalize()).click()
    panel = page.get_by_test_id(f"nv-mobile-panel:{tab_id}")
    expect(panel).to_be_visible(timeout=timeout)
    return panel


def open_mobile_platform_nav(page: Page, console_url: str, nav_id: str, *,
                              timeout: int = 45_000):
    """Drill into a Platform entity list from the More tab; it renders ``.card`` rows, never a ``<table>``."""
    open_mobile_tab(page, console_url, "more", timeout=timeout)
    page.get_by_test_id(f"nv-mob-plat-nav:{nav_id}").click()
    rows = page.get_by_test_id(f"nv-mob-plat-page:{nav_id}")
    expect(rows).to_be_visible(timeout=timeout)
    return rows
