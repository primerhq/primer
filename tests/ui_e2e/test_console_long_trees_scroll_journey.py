"""A long folder in the Files panel and a long session tree in the sidebar can be scrolled to their last row.

The mouse wheel does the scrolling: a script can also scroll a box that cuts its content off, which a person cannot.
"""

from __future__ import annotations

import httpx
from playwright.sync_api import Locator, Page, expect

from tests.ui_e2e._session_seed import delete_paths, delete_seeded, seed_session

_TIMEOUT_MS = 30_000
_ROWS = 60   # far more than fit in the 768 pixel high window


def _wheel_to(page: Page, panel: Locator, first: Locator, last: Locator) -> None:
    """Turn the wheel over ``panel`` until ``last``, below the edge at first, is wholly in view."""
    expect(last).to_be_attached(timeout=_TIMEOUT_MS)
    expect(first).to_be_in_viewport()
    expect(last).not_to_be_in_viewport()
    box = panel.bounding_box()
    assert box is not None
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    for _ in range(40):   # in steps, as other tests' rows may follow the last one
        page.mouse.wheel(0, 200)
        try:
            expect(last).to_be_in_viewport(ratio=1, timeout=250)
            break
        except AssertionError:
            continue
    expect(last).to_be_in_viewport(ratio=1)
    expect(first).not_to_be_in_viewport()


def test_long_trees_scroll_to_their_last_row(
    page: Page,
    base_url: str,
    console_root_url: str,
    tmp_path,
    unique_suffix: str,
    console_messages: list[dict],
    assert_no_console_errors_fn,
) -> None:
    console_messages.clear()
    seeded = seed_session(base_url, tmp_path, unique_suffix, description="long trees journey")
    wid, root = seeded.wid, seeded.sid
    children: list[str] = []
    try:
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            for n in range(_ROWS):
                r = c.put(
                    f"/v1/workspaces/{wid}/files", params={"path": f"reports/report-{n:02}.txt"},
                    json={"content": "x", "encoding": "text"},
                )
                assert r.status_code < 300, r.text
            r = c.patch(f"/v1/workspaces/{wid}/sessions/{root}", json={"name": "Root of many"})
            assert r.status_code == 200, r.text
            binding = {"kind": "agent", "agent_id": c.get(f"/v1/sessions/{root}").json()["binding"]["agent_id"]}
            for n in range(_ROWS):
                r = c.post(f"/v1/workspaces/{wid}/sessions", json={
                    "binding": binding, "name": f"Child {n:02}", "parent_session_id": root, "auto_start": False,
                })
                assert r.status_code == 201, r.text
                children.append(f"/v1/workspaces/{wid}/sessions/{r.json()['id']}")
            workspace = c.get(f"/v1/workspaces/{wid}").json()

        page.goto(f"{console_root_url}/studio/w/{wid}", wait_until="domcontentloaded")

        files = page.get_by_role("complementary", name="Files, subscriptions and audit panel")
        files.get_by_role("button", name="reports").click(timeout=_TIMEOUT_MS)
        _wheel_to(
            page, files,
            files.get_by_role("button", name="reports"),
            files.get_by_role("button", name=f"report-{_ROWS - 1:02}.txt"),
        )
        expect(files.get_by_role("tab", name="Files")).to_be_in_viewport()   # the tabs stay put

        rail = page.get_by_role("complementary", name="Workspace sidebar")
        rail.get_by_role("button", name=f"Expand workspace {workspace.get('name') or wid}").click(timeout=_TIMEOUT_MS)
        rows = rail.get_by_role("treeitem", name="Child")
        expect(rows).to_have_count(_ROWS, timeout=_TIMEOUT_MS)
        # Other workspaces may stand above this one, so bring its root to the top first.
        parent = rail.get_by_role("treeitem", name="Root of many")
        parent.evaluate("row => row.scrollIntoView({ block: 'start' })")
        _wheel_to(page, rail, parent, rows.last)

        assert_no_console_errors_fn(console_messages, ignore_patterns=[r"status of 404"])
    finally:
        # Children first: a session with children is not deleted without a choice.
        left_over = delete_paths(base_url, children) + delete_seeded(base_url, seeded)
        assert not left_over, f"seeded rows that could not be deleted: {left_over}"
