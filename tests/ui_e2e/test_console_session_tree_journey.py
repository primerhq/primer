"""A tree of sessions four levels deep in the Studio: counts in the sidebar, "Started by" and the panel on the session
page, and a delete that keeps the sessions below, then one that takes them too."""

from __future__ import annotations

import re

import httpx
from playwright.sync_api import Page, expect

from tests.ui_e2e._session_seed import delete_paths, delete_seeded, seed_session

_TIMEOUT_MS = 30_000


def _child(c: httpx.Client, wid: str, binding: dict, parent: str, name: str) -> str:
    r = c.post(f"/v1/workspaces/{wid}/sessions", json={
        "binding": binding, "name": name, "parent_session_id": parent, "auto_start": False,
    })
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_console_draws_a_session_tree_and_deletes_with_a_choice(
    page: Page,
    base_url: str,
    console_root_url: str,
    tmp_path,
    unique_suffix: str,
    console_messages: list[dict],
    assert_no_console_errors_fn,
) -> None:
    console_messages.clear()
    seeded = seed_session(base_url, tmp_path, unique_suffix, description="session tree journey")
    wid, plan = seeded.wid, seeded.sid
    children: list[str] = []
    try:
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            r = c.patch(f"/v1/workspaces/{wid}/sessions/{plan}", json={"name": "Plan the release"})
            assert r.status_code == 200, r.text
            binding = {"kind": "agent", "agent_id": c.get(f"/v1/sessions/{plan}").json()["binding"]["agent_id"]}
            workspace = c.get(f"/v1/workspaces/{wid}").json()

            def child(parent: str, name: str) -> str:
                sid = _child(c, wid, binding, parent, name)
                children.append(f"/v1/workspaces/{wid}/sessions/{sid}")
                return sid

            imported = child(plan, "Import the data")
            reader = child(imported, "Reader")
            check = child(reader, "Check the numbers")
            child(imported, "Writer")
            child(plan, "Write the notes")

        page.goto(f"{console_root_url}/studio/w/{wid}", wait_until="domcontentloaded")
        rail = page.get_by_role("complementary", name="Workspace sidebar")
        label = workspace.get("name") or wid
        rail.get_by_role("button", name=f"Expand workspace {label}").click(timeout=_TIMEOUT_MS)

        def row(name: str):
            return rail.get_by_role("treeitem", name=name)

        # Only the root starts open; counts are of everything below, open or not.
        expect(row("Plan the release")).to_contain_text("5 sessions", timeout=_TIMEOUT_MS)
        expect(row("Import the data")).to_contain_text("3 sessions")
        expect(row("Reader")).to_have_count(0)
        row("Import the data").get_by_test_id("tree-toggle").click()
        row("Reader").get_by_test_id("tree-toggle").click()
        expect(row("Check the numbers")).to_have_attribute("aria-level", "4")

        row("Import the data").click()
        expect(page.get_by_role("link", name="Plan the release")).to_be_visible(timeout=_TIMEOUT_MS)
        page.get_by_role("button", name="3 sessions below").click()
        panel = page.get_by_role("dialog")
        expect(panel.get_by_role("treeitem", name="Check the numbers")).to_be_visible(timeout=_TIMEOUT_MS)
        expect(panel.get_by_role("button", name="Stop all")).to_be_enabled()
        page.keyboard.press("Escape")
        expect(panel).to_have_count(0)

        # Keep: the one below moves up a level.
        row("Reader").click(button="right")
        page.get_by_role("menuitem", name="Delete session").click()
        dialog = page.get_by_role("dialog")
        expect(dialog.get_by_text("There is 1 session below it.")).to_be_visible(timeout=_TIMEOUT_MS)
        dialog.get_by_role("radio", name=re.compile('They move up to "Import the data"')).check()
        confirm = dialog.get_by_role("button", name="Delete session")
        expect(confirm).to_be_enabled(timeout=_TIMEOUT_MS)
        confirm.click()
        expect(page.get_by_text("Session deleted")).to_be_visible(timeout=_TIMEOUT_MS)
        expect(row("Reader")).to_have_count(0, timeout=_TIMEOUT_MS)
        expect(row("Check the numbers")).to_have_attribute("aria-level", "3")

        # Delete them too, which is what the dialog offers first.
        page.get_by_test_id("overflow-menu").click()
        page.get_by_role("menuitem", name="Delete session").click()
        expect(dialog.get_by_role("radio", name=re.compile("Delete them too"))).to_be_checked(timeout=_TIMEOUT_MS)
        confirm = dialog.get_by_role("button", name="Delete 3 sessions")
        expect(confirm).to_be_enabled(timeout=_TIMEOUT_MS)
        confirm.click()
        expect(page.get_by_text("3 sessions deleted")).to_be_visible(timeout=_TIMEOUT_MS)
        expect(page).to_have_url(re.compile(rf"/studio/w/{wid}$"))
        expect(row("Import the data")).to_have_count(0, timeout=_TIMEOUT_MS)
        expect(row("Plan the release")).to_contain_text("1 session")

        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            for gone in (imported, reader, check):
                assert c.get(f"/v1/sessions/{gone}").status_code == 404

        assert_no_console_errors_fn(console_messages, ignore_patterns=[r"status of 404"])
    finally:
        # Children first: a session with children is not deleted without a choice.
        left_over = delete_paths(base_url, children) + delete_seeded(base_url, seeded)
        assert not left_over, f"seeded rows that could not be deleted: {left_over}"
