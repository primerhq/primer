"""Multiplexed Chat over a parent and two children, one in another workspace: the children's answers appear with the view
open, each child has its own shade, a press on one dims the rest, and what is typed goes to the parent alone."""

from __future__ import annotations

import re

import httpx
from playwright.sync_api import Locator, Page, expect

from tests._support.mock_llm import Rule
from tests._support.model_profiles import profile_id_for
from tests._support.session_records import user_inputs
from tests.ui_e2e._scripted_session import seed_scripted_agent, start_session
from tests.ui_e2e._session_seed import delete_paths

_TIMEOUT_MS = 60_000


def test_multiplexed_chat_shows_a_tree_live_and_types_to_the_top(
    page: Page,
    base_url: str,
    console_root_url: str,
    mock_llm_lan,
    tmp_path,
    unique_suffix: str,
    console_messages: list[dict],
    failed_requests: list[dict],
    assert_no_console_errors_fn,
) -> None:
    console_messages.clear()
    failed_requests.clear()
    # The list mounts only what is near the view: tall enough for every row.
    page.set_viewport_size({"width": 1366, "height": 2000})
    registry, mock_url = mock_llm_lan
    question = "Is the release on track?"
    plan_said, import_said, check_said, then_said = (
        f"{said} {unique_suffix}"
        for said in ("The plan is ready", "The data is imported", "The numbers add up", "The release is on track")
    )
    created: list[str] = []
    try:
        ids = seed_scripted_agent(base_url, mock_url, unique_suffix, tmp_path, prefix="mc")
        wid = ids["workspace"]
        # Deleted newest first: sessions, then workspaces, then the rest.
        created += [
            f"/v1/llm_providers/{ids['llm']}",
            f"/v1/model_profiles/{profile_id_for(ids['llm'], ids['model_name'])}",
            f"/v1/workspace_providers/{ids['wp']}",
            f"/v1/workspace_templates/{ids['tpl']}",
            f"/v1/agents/{ids['agent']}",
            f"/v1/workspaces/{wid}",
        ]
        registry.register(ids["model_name"], [
            Rule(when_last_user_contains=question, emit_text=then_said),
            Rule(when_last_user_contains="Plan the release.", emit_text=plan_said),
            Rule(when_last_user_contains="Import the data.", emit_text=import_said),
            Rule(when_last_user_contains="Check the numbers.", emit_text=check_said),
        ])
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            r = c.post("/v1/workspaces", json={"template_id": ids["tpl"]})
            assert r.status_code == 201, r.text
            other = r.json()["id"]
            created.append(f"/v1/workspaces/{other}")

            def session(ws: str, name: str, parent: str | None = None) -> str:
                sid = start_session(
                    c, ids, f"{name}.", auto_start=parent is None, name=name, parent=parent, workspace=ws,
                )
                created.append(f"/v1/workspaces/{ws}/sessions/{sid}?force=true")
                return sid

            plan = session(wid, "Plan the release")
            imported = session(wid, "Import the data", plan)
            checked = session(other, "Check the numbers", plan)
            label = c.get(f"/v1/workspaces/{wid}").json().get("name") or wid

        page.goto(f"{console_root_url}/studio/w/{wid}", wait_until="domcontentloaded")
        rail = page.get_by_role("complementary", name="Workspace sidebar")
        rail.get_by_role("button", name=f"Expand workspace {label}").click(timeout=_TIMEOUT_MS)
        rail.get_by_role("treeitem", name="Plan the release").click(button="right", timeout=_TIMEOUT_MS)
        page.get_by_role("menuitem", name="Multiplexed Chat").click(timeout=_TIMEOUT_MS)
        expect(page).to_have_url(re.compile(rf"/studio/w/{wid}/m/{plan}$"), timeout=_TIMEOUT_MS)

        chat = page.get_by_test_id("multiplexed-chat")

        def said_by(sid: str, text: str) -> Locator:
            return chat.locator(f'article[data-session="{sid}"]').filter(has_text=text).first

        expect(said_by(plan, plan_said)).to_be_visible(timeout=_TIMEOUT_MS)
        bar = chat.get_by_role("group", name="Sessions in this chat")
        for name in ("Plan the release", "Import the data", "Check the numbers"):
            expect(bar.get_by_role("button", name=re.compile(rf"^{name}"))).to_have_count(1, timeout=_TIMEOUT_MS)

        # The children start with the view open: what they answer arrives without a reload.
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            for ws, sid in ((wid, imported), (other, checked)):
                r = c.post(f"/v1/workspaces/{ws}/sessions/{sid}/resume")
                assert r.status_code == 200, r.text
        shades = []
        for sid, name, said in ((imported, "Import the data", import_said), (checked, "Check the numbers", check_said)):
            row = said_by(sid, said)
            expect(row).to_contain_text(name, timeout=_TIMEOUT_MS)
            expect(row).to_contain_text(sid[-6:])
            shades.append(row.evaluate("el => getComputedStyle(el).backgroundColor"))
        assert shades[0] != shades[1], shades

        pick = bar.get_by_role("button", name=re.compile(r"^Import the data"))
        pick.click()
        expect(pick).to_have_attribute("aria-pressed", "true")
        expect(said_by(imported, import_said)).to_have_css("opacity", "1", timeout=_TIMEOUT_MS)
        for sid, said in ((plan, plan_said), (checked, check_said)):
            expect(said_by(sid, said)).to_have_css("opacity", "0.35", timeout=_TIMEOUT_MS)

        # The box is the parent's, whoever is picked out.
        box = chat.get_by_role("textbox", name="Message")
        expect(box).to_have_attribute("placeholder", "Message Plan the release")
        box.fill(question)
        box.press("Enter")
        expect(said_by(plan, then_said)).to_be_visible(timeout=_TIMEOUT_MS)
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            told = {
                sid: user_inputs(c.get(f"/v1/sessions/{sid}/messages").json()["items"])
                for sid in (plan, imported, checked)
            }
        assert [told[sid].count(question) for sid in (plan, imported, checked)] == [1, 0, 0], told

        # A 404 resource line is the shell's known noise; a request the page made shows in failed_requests.
        assert_no_console_errors_fn(console_messages, ignore_patterns=[r"status of 404"])
        refused = [r for r in failed_requests if r.get("status") is not None and r["status"] >= 400]
        assert not refused, f"unexpected failed requests: {refused}"
    finally:
        left = delete_paths(base_url, created)
        assert not left, f"seeded rows that could not be deleted: {left}"
