"""An answer with parts: the console draws them, a table sorts, a chart shows its table, and a suggested reply only fills
the message box."""

from __future__ import annotations

import httpx
from playwright.sync_api import Page, expect

from tests._support.mock_llm import Rule
from tests._support.model_profiles import profile_id_for
from tests._support.session_records import user_inputs
from tests.ui_e2e._scripted_session import seed_scripted_agent, start_session
from tests.ui_e2e._session_seed import delete_paths

_TIMEOUT_MS = 60_000

_TASK = "How did the tests go?"
_REPLY = "Merge it"
_ANSWER = f"""The run is <Badge tone="good">green</Badge>.

<Stat label="Tests passed" value="412 of 415" tone="good" />

<Chart type="bar" title="Runs per day" x="day" data={{[
  {{"day": "Mon", "ok": 12}},
  {{"day": "Tue", "ok": 15}}
]}} />

<Table title="Slowest pages" data={{[
  {{"page": "/search", "seconds": 4.2}},
  {{"page": "/home", "seconds": 1.9}}
]}} />

A <Widget /> is no part.

<Reply>{_REPLY}</Reply> <Reply>Show me the changes first</Reply>"""


def test_an_answer_draws_its_parts_and_a_suggested_reply_waits_for_the_person(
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
    page.set_viewport_size({"width": 1366, "height": 1600})
    registry, mock_url = mock_llm_lan
    created: list[str] = []
    try:
        ids = seed_scripted_agent(base_url, mock_url, unique_suffix, tmp_path, prefix="ra")
        wid = ids["workspace"]
        created += [
            f"/v1/llm_providers/{ids['llm']}",
            f"/v1/model_profiles/{profile_id_for(ids['llm'], ids['model_name'])}",
            f"/v1/workspace_providers/{ids['wp']}",
            f"/v1/workspace_templates/{ids['tpl']}",
            f"/v1/agents/{ids['agent']}",
            f"/v1/workspaces/{wid}",
        ]
        registry.register(ids["model_name"], [Rule(when_last_user_contains=_TASK, emit_text=_ANSWER)])
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            sid = start_session(c, ids, _TASK, auto_start=True)
        created.append(f"/v1/workspaces/{wid}/sessions/{sid}?force=true")

        page.goto(f"{console_root_url}/studio/w/{wid}/s/{sid}", wait_until="domcontentloaded")
        # A tone is also said in a word, for who cannot see the colour.
        expect(page.get_by_text("Good: 412 of 415", exact=True)).to_be_visible(timeout=_TIMEOUT_MS)
        expect(page.get_by_text("Good: green", exact=True)).to_be_visible()
        expect(page.get_by_text("<Stat")).to_have_count(0)
        expect(page.get_by_text("A <Widget /> is no part.")).to_be_visible()

        # The chart's numbers can be read as a table.
        chart = page.locator("figure").filter(has_text="Runs per day")
        expect(chart.get_by_role("img", name="Runs per day")).to_be_visible()
        chart.get_by_role("button", name="Show table").click()
        expect(page.get_by_role("table", name="Runs per day").get_by_role("cell", name="15")).to_be_visible()

        table = page.get_by_role("table", name="Slowest pages")
        first = table.get_by_role("row").nth(1)
        expect(first).to_contain_text("/search")
        table.get_by_role("button", name="seconds").click()
        expect(first).to_contain_text("/home")

        page.get_by_role("button", name=_REPLY, exact=True).click()
        expect(page.get_by_role("textbox", name="Message")).to_have_value(_REPLY)
        with httpx.Client(base_url=base_url, timeout=30.0) as c:
            sent = user_inputs(c.get(f"/v1/sessions/{sid}/messages").json()["items"])
        assert sent == [_TASK], sent

        assert_no_console_errors_fn(console_messages, ignore_patterns=[r"status of 404"])
    finally:
        left = delete_paths(base_url, created)
        assert not left, f"seeded rows that could not be deleted: {left}"
