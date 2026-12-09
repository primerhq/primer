"""Journey: choose a session's model at create, see it in the header, change it from the menu, see the change (session model override plan, Task 2).

Seeds its own workspace, agent and a second model profile, creates a session
on the non-default model through the new-session form, checks the header
shows the effective model marked as an override, changes it to the agent
default through the session menu's "Change model...", and checks the header
follows. Everything it seeds it takes away again.
"""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._support.model_profiles import profile_body
from tests.ui_e2e._session_seed import delete_seeded, seed_session
from tests.ui_e2e._shell_helpers import open_overlay, open_shell

SUFFIX = "smo"


@pytest.mark.ui_e2e
def test_create_on_a_model_change_it_from_the_menu_and_see_it(
    page: Page, base_url: str, console_url: str, tmp_path
) -> None:
    seeded = seed_session(base_url, tmp_path, SUFFIX, description="model override journey")
    prov = f"dn-prov-{SUFFIX}"
    agent = f"dn-agent-{SUFFIX}"
    default_label = f"fake-model on {prov}"
    second = profile_body(prov, "second-model")
    second_label = f"second-model on {prov}"
    try:
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            r = c.post("/v1/model_profiles", json=second)
            assert r.status_code in (200, 201), r.text
        # The profile goes away before the sessions that could reference it.
        seeded.delete_paths.insert(
            len(seeded.delete_paths) - 1, f"/v1/model_profiles/{second['id']}"
        )

        open_shell(page, console_url, seeded.wid)
        open_overlay(page, console_url, seeded.wid, "new-session")

        panel = page.get_by_test_id("nv-overlay:new-session")
        # Bind to the seeded agent: the Model select appears for agent bindings.
        panel.get_by_test_id("nv-ns-bind").click()
        search = panel.locator('input[placeholder="Type to search agents & graphs"]')
        search.fill(agent)
        panel.get_by_test_id(f"nv-ns-bind:{agent}").click()
        model = panel.get_by_test_id("nv-ns-model")
        expect(model).to_be_visible()
        # The first option is the agent default, named with its profile.
        first = model.locator("option").first
        expect(first).to_have_attribute("value", "")
        expect(first).to_contain_text("Agent default")
        expect(first).to_contain_text(default_label)
        model.select_option(second["id"])

        panel.get_by_test_id("nv-ns-create").click()

        # The new session tab opens; the header shows the effective model,
        # marked as an override.
        page.wait_for_url("**doc=session:*", timeout=45_000)
        sid = page.url.rsplit("doc=session:", 1)[1].split("&")[0].split("#")[0]
        seeded.delete_paths.append(f"/v1/workspaces/{seeded.wid}/sessions/{sid}")
        header_model = page.get_by_test_id("nv-session-model")
        expect(header_model).to_contain_text(second_label, timeout=45_000)
        expect(header_model).to_have_attribute("data-override", "true")

        # Change it from the menu: back to the agent default.
        page.get_by_test_id("nv-session-overflow").click()
        page.get_by_test_id("nv-session-change-model").click()
        dialog = page.get_by_test_id("nv-session-model-dialog")
        expect(dialog).to_be_visible()
        # The current override preselects.
        sel = page.get_by_test_id("nv-session-model-select")
        expect(sel).to_have_value(second["id"])
        sel.select_option("")  # the agent default
        page.get_by_test_id("nv-session-model-apply").click()

        expect(header_model).to_contain_text(default_label, timeout=45_000)
        expect(header_model).not_to_have_attribute("data-override", "true")
    finally:
        left = delete_seeded(base_url, seeded)
        assert not left, f"journey left rows behind: {left}"