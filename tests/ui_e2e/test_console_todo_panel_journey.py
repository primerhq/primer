"""The to-do lists appear above the message box while the agent writes them, without a reload, and a list's title opens
its file. The session is not started when the page opens: the scripted agent writes both lists on the message sent here."""

from __future__ import annotations

import httpx
from playwright.sync_api import Page, expect

from tests._support.mock_llm import Rule, ToolEmit
from tests._support.model_profiles import profile_id_for
from tests.ui_e2e._scripted_session import seed_scripted_agent, start_session
from tests.ui_e2e._session_seed import delete_paths

_TIMEOUT_MS = 30_000
# Asked before there is a gate, these answer 404 by design.
_EXPECTED_GATE_404 = ("/tool_approval/pending", "/ask_user/pending")


def test_the_lists_appear_while_the_agent_works(
    page: Page,
    base_url: str,
    console_root_url: str,
    mock_llm_lan,
    tmp_path,
    unique_suffix: str,
    failed_requests: list[dict],
    console_messages: list[dict],
    assert_no_console_errors_fn,
) -> None:
    console_messages.clear()
    failed_requests.clear()
    registry, mock_url = mock_llm_lan
    shared, own = f"shared-item-{unique_suffix}", f"own-item-{unique_suffix}"
    created: list[str] = []
    try:
        ids = seed_scripted_agent(base_url, mock_url, unique_suffix, tmp_path, prefix="td")
        wid = ids["workspace"]
        created += [
            f"/v1/llm_providers/{ids['llm']}",
            f"/v1/model_profiles/{profile_id_for(ids['llm'], ids['model_name'])}",
            f"/v1/workspace_providers/{ids['wp']}",
            f"/v1/workspace_templates/{ids['tpl']}",
            f"/v1/workspaces/{wid}",
            f"/v1/agents/{ids['agent']}",
        ]
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            sid = start_session(c, ids, "", auto_start=False)
        created.append(f"/v1/workspaces/{wid}/sessions/{sid}?force=true")
        registry.register(ids["model_name"], [
            Rule(when_tool_result=True, emit_text="Both lists are written."),
            Rule(emit_tools=[
                ToolEmit("workspace__write", {"path": "workspace.todo", "content": f"- [ ] T-1 {shared}\n"}, "call_shared"),
                ToolEmit("workspace__write", {"path": f"todos/{sid}.todo", "content": f"- [~] T-1 {own}\n"}, "call_own"),
            ]),
        ])

        # The panel has asked and been told there is nothing, so it draws nothing.
        with page.expect_response(lambda r: f"/workspaces/{wid}/todos" in r.url, timeout=_TIMEOUT_MS) as first:
            page.goto(f"{console_root_url}/studio/w/{wid}/s/{sid}", wait_until="domcontentloaded")
        assert first.value.json() == {"workspace": None, "session": None}
        composer = page.get_by_test_id("composer-input")
        composer.wait_for(state="visible", timeout=_TIMEOUT_MS)
        expect(page.get_by_test_id("todo-panel")).to_have_count(0)

        composer.fill("Write the two lists.")
        composer.press("Enter")

        # After the answer the lists must be there at once: the panel's 30-second read alone would come too late.
        expect(page.get_by_text("Both lists are written.").first).to_be_visible(timeout=60_000)
        for kind, item in (("workspace", shared), ("session", own)):
            card = page.get_by_test_id(f"todo-card:{kind}")
            expect(card).to_be_visible(timeout=10_000)
            fold = card.locator("button[aria-expanded]").first
            if fold.get_attribute("aria-expanded") == "false":  # a narrow panel starts folded
                fold.click()
            expect(card).to_contain_text(item, timeout=_TIMEOUT_MS)

        page.get_by_test_id("todo-card:workspace").get_by_text("Workspace", exact=True).click()
        expect(page.get_by_test_id("todo-view")).to_contain_text(shared, timeout=_TIMEOUT_MS)

        assert_no_console_errors_fn(console_messages, ignore_patterns=[r"status of 404"])
        unexpected = [
            r for r in failed_requests
            if not (r.get("status") == 404 and any(path in r["url"] for path in _EXPECTED_GATE_404))
        ]
        assert not unexpected, f"the console made failing requests: {unexpected}"
    finally:
        left = delete_paths(base_url, created)
        assert not left, f"seeded rows that could not be deleted: {left}"
