"""An agent's subscription appears in the Studio's Subscriptions tab without a reload, and is cancelled there by right
click. The agent's turn is scripted; the row's arrival is the console reacting to the server, not to a reload."""

from __future__ import annotations

import httpx
from playwright.sync_api import Page, expect

from tests._support.mock_llm import Rule
from tests._support.model_profiles import profile_id_for
from tests.ui_e2e._scripted_session import seed_scripted_agent, start_session
from tests.ui_e2e._session_seed import delete_paths

_TIMEOUT_MS = 30_000


def test_console_lists_a_subscription_and_cancels_it(
    page: Page,
    base_url: str,
    console_root_url: str,
    mock_llm_lan,
    tmp_path,
    unique_suffix: str,
    console_messages: list[dict],
    assert_no_console_errors_fn,
) -> None:
    console_messages.clear()
    registry, mock_url = mock_llm_lan
    note = f"Every new note {unique_suffix}"
    created: list[str] = []
    try:
        ids = seed_scripted_agent(
            base_url, mock_url, unique_suffix, tmp_path, prefix="sb", tools=["system__wait_for_event"],
        )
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
            Rule(when_tool_result=True, emit_text="Subscribed to new notes."),
            Rule(
                emit_tool="system__wait_for_event",
                emit_args={
                    "event_types": ["collection.document_pushed"],
                    "fields": [{"path": "payload.collection_id", "op": "eq", "value": f"notes-{unique_suffix}"}],
                    "repeat": True,
                    "description": note,
                },
                emit_tool_call_id="call_subscribe",
            ),
        ])

        page.goto(f"{console_root_url}/studio/w/{wid}/s/{sid}", wait_until="domcontentloaded")
        page.get_by_role("tab", name="Subscriptions").click()
        expect(page.get_by_text("No subscriptions", exact=True)).to_be_visible(timeout=_TIMEOUT_MS)

        composer = page.get_by_test_id("composer-input")
        composer.wait_for(state="visible", timeout=_TIMEOUT_MS)
        composer.fill("Subscribe to new notes.")
        composer.press("Enter")

        # The reply first: from here on the row is due at once, and the list's 30-second read alone would come too late.
        expect(page.get_by_text("Subscribed to new notes.").first).to_be_visible(timeout=60_000)
        row = page.locator('[data-testid^="subscription:"]')
        expect(row).to_have_count(1, timeout=10_000)
        expect(row).to_contain_text(note)
        expect(row).to_contain_text("not fired yet")
        expect(page.get_by_role("tab", name="Subscriptions 1")).to_be_visible(timeout=_TIMEOUT_MS)

        row.click(button="right")
        page.get_by_role("menuitem", name="Cancel subscription").click()
        expect(page.get_by_text("Subscription cancelled")).to_be_visible(timeout=_TIMEOUT_MS)
        expect(row).to_have_count(0, timeout=_TIMEOUT_MS)

        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            waits = c.get(f"/v1/sessions/{sid}/waits")
        assert waits.status_code == 200 and waits.json()["items"] == [], waits.text

        assert_no_console_errors_fn(console_messages, ignore_patterns=[r"status of 404"])
    finally:
        left_over = delete_paths(base_url, created)
        assert not left_over, f"seeded rows that could not be deleted: {left_over}"
