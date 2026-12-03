"""Journey: the Platform pages' list filters and the plain create-form inputs have names (console review C-003, found by the runtime sweep of the main surfaces).

A filter box with only a placeholder, and a filter ``<select>`` whose only text is its first option, are unnamed edit fields and combo boxes to a screen reader. This opens, in one browser and one
after the other, each Platform list page that has a filter, the create forms whose inputs had a placeholder and nothing else (collections, the agent form's tool picker), the speech
settings, the New workspace overlay and the Activity overlay, and the Platform view (its nav rows and the trigger card grid, filtered to one seeded trigger by the id the trigger card shows as its name, so the assert
is not a race with the 12-card page size), and fails on any visible input, select, textarea or button without a name (``tests/ui_e2e/_a11y.py``). The create forms are swept
below their header, so the dialog's close button (its own PR) is not this journey's.
"""

from __future__ import annotations

import re

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._support.smk import smk
from tests.ui_e2e._a11y import unnamed_controls
from tests.ui_e2e._a11y_surfaces import overlay_ready
from tests.ui_e2e._shell_helpers import open_legacy_route, open_overlay, open_view

pytestmark = smk("SMK-UI-06", status="partial")

_OVERLAY = '[data-testid^="nv-overlay:"]'
_LIST_PAGES = [
    "agents", "graphs", "toolsets", "triggers", "channels", "channels/providers", "channels/rules", "knowledge/collections",
    "providers/llm", "providers/stt", "providers/tts", "workspaces/providers",
]


def _first_workspace(base_url: str) -> str:
    import httpx

    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        items = c.get("/v1/workspaces").json()["items"]
    assert items, "the install has a default workspace"
    return items[0]["id"]


@pytest.mark.ui_e2e
@pytest.mark.timeout(300)
def test_the_platform_list_filters_and_plain_create_inputs_have_names(base_url: str, console_url: str, page: Page, unique_suffix: str) -> None:
    unnamed: dict[str, list[str]] = {}

    def check(surface: str, root: str) -> None:
        page.wait_for_timeout(250)
        found = unnamed_controls(page, root)
        if found:
            unnamed[surface] = found

    for route in _LIST_PAGES:
        open_legacy_route(page, console_url, route)
        check(f"list page {route}", _OVERLAY)

    # the create forms whose inputs were placeholder-only (swept below the dialog's header)
    # The Workspaces page and its create form are gone (platform revamp 08, Task 14): the new-workspace dialog is swept as an overlay below.
    for route, button in (("knowledge/collections", "New collection"), ("agents", "New agent")):
        open_legacy_route(page, console_url, route)
        new = page.locator(_OVERLAY).get_by_role("button", name=re.compile(rf"^(\+ )?{button}\b")).first
        expect(new).to_be_visible(timeout=15_000)
        new.click()
        expect(page.locator(".modal").first).to_be_visible(timeout=10_000)
        if route == "agents":
            # the tool picker's group headers (a checkbox each) draw once the catalogue has loaded
            expect(page.locator('.modal [data-testid^="tool-picker-group-"]').first).to_be_visible(timeout=15_000)
        check(f"create form {route}", ".modal .modal-b")
        page.keyboard.press("Escape")

    wid = _first_workspace(base_url)
    for name in ("new-workspace", "activity"):
        open_overlay(page, console_url, wid, name)
        # what the overlay draws once it has loaded (the new-workspace dialog's template dropdown, or its empty state), so the sweep reads its controls,
        # not its loading line (the review of #911)
        for marker in overlay_ready(name):
            expect(page.locator(marker).first).to_be_visible(timeout=15_000)
        check(f"overlay {name}", f'[data-testid="nv-overlay:{name}"]')

    # The Platform view: its nav rows and the card grid's buttons are swept for names too. One
    # seeded trigger, filtered to its id (the trigger card shows the id as its name; the
    # name field the operator typed is not drawn on the card), so the assert is not a race
    # with the 12-card page size; the journey removes it in the finally.
    from datetime import UTC, datetime, timedelta

    with httpx.Client(base_url=base_url, timeout=30.0) as c:
        fire_at = (datetime.now(UTC) + timedelta(days=30)).isoformat()
        r = c.post("/v1/triggers", json={"slug": f"named-sweep-{unique_suffix}", "name": f"sweep-{unique_suffix}", "config": {"kind": "delayed", "fire_at": fire_at}})
        assert r.status_code == 201, r.text
        trigger_id = r.json()["id"]
    try:
        open_view(page, console_url, wid, "platform:triggers")
        page.get_by_test_id("nv-plat-filter").fill(trigger_id)
        expect(page.get_by_test_id(f"pk-card:{trigger_id}")).to_be_visible(timeout=15_000)
        check("platform view", '[data-testid="nv-platform"]')
    finally:
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            c.delete(f"/v1/triggers/{trigger_id}")

    report = "\n".join(f"  {surface}\n" + "\n".join(f"      {html}" for html in found) for surface, found in unnamed.items())
    assert not unnamed, f"controls with no name, by surface:\n{report}"
