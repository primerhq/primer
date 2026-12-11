"""Journey: the new-session form's "Report back to" select (report-back follow-up).

The owner asked for report_back beyond the agent's tools and the REST route:
the console's Create session overlay gained an optional "Report back to"
select. This journey opens the overlay on a seeded workspace, chooses the
seeded session as the report target, creates the session, and checks the
created session's row carries the target as its parent_session_id (the row
the create route wrote from the two fields the form sends: report_back true
and parent_session_id). Everything it seeds it takes away again.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests.ui_e2e._session_seed import delete_seeded, seed_session
from tests.ui_e2e._shell_helpers import open_overlay, open_shell


@pytest.mark.ui_e2e
def test_the_new_session_form_creates_a_session_that_reports_to_its_target(
    page: Page, base_url: str, console_url: str, tmp_path,
) -> None:
    seeded = seed_session(
        base_url, tmp_path, f"nsrb-{uuid.uuid4().hex[:8]}",
        description="report back journey",
    )
    try:
        open_shell(page, console_url, seeded.wid)
        open_overlay(page, console_url, seeded.wid, "new-session")

        panel = page.get_by_test_id("nv-overlay:new-session")
        # The select is there, defaults to nobody, and offers the seeded
        # session (the workspace's session that has not ended).
        select = panel.get_by_test_id("nv-ns-report-back")
        expect(select).to_be_visible()
        expect(select.locator("option").first).to_contain_text("No one")
        select.select_option(seeded.sid)

        panel.get_by_test_id("nv-ns-create").click()

        # The new session tab opens; the created row carries the target as
        # its parent (the form sent report_back true and the chosen id).
        page.wait_for_url("**doc=session:*", timeout=45_000)
        sid = page.url.rsplit("doc=session:", 1)[1].split("&")[0].split("#")[0]
        # The child's delete ends it, and the end fires its report-back, which
        # wakes the target into a turn: the target must be deleted BEFORE the
        # child (its report then finds a gone target and is consumed, and the
        # cleanup does not race a woken target's turn for its own delete), so
        # the child's path goes in ahead of the target's - delete_seeded walks
        # the list newest first.
        seeded.delete_paths.insert(
            len(seeded.delete_paths) - 1,
            f"/v1/workspaces/{seeded.wid}/sessions/{sid}",
        )

        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            row = c.get(f"/v1/sessions/{sid}")
            assert row.status_code == 200, row.text
            assert row.json().get("parent_session_id") == seeded.sid, row.json()
    finally:
        left = delete_seeded(base_url, seeded)
        assert not left, f"seeded rows that could not be deleted: {left}"