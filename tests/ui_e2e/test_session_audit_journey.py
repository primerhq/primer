"""Journeys: the session audit doc, by its URL and by the Audit tab's panel
(session audit view, task 5).

A deep link (``#/w/<wid>?doc=audit:<sid>``) opens the session's audit doc:
every record the session wrote, raw, in order. The tool's row carries the
tool's name, the compaction marker's row carries its summary, a search
for the tool name lands on its row, and a reload from the URL restores
the same tab.

The record SCROLLS in its own container and loads its next page as you
scroll it: a session with more than one page of records renders the first
page at once, scrolling the record's scroll div changes its scrollTop (the
record is not a clipped, unscrollable table), and the next page's rows join
as the sentinel comes into view.

The panel flow (the task 4 surface): the right panel's Audit tab lists
the workspace's sessions, and ONE click on a session's row opens its audit
doc (an agent session's own log, a graph session's Run); a graph session's
node threads wait behind the row's chevron.

The session is seeded the sanctioned way (a local workspace on the
shared filesystem, the session log written straight into the workspace's
state), and the docs are then read through the console only.
PRIMER_RUN_UI_E2E=1 lifts the default skip.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from tests.ui_e2e._session_seed import delete_seeded, seed_session
from tests.ui_e2e._shell_helpers import open_doc

TOOL = "audit_probe"
SUMMARY = "the audit journey so far"


def _audit_log_lines() -> list[str]:
    """The seq/kind records of a turn that ran a tool, then the hard-compaction
    and the agent switch. The executor dual-writes such a log (a history line
    beside each record), but this seed carries the records alone; the default
    view has history off, so the two render identically there."""
    rec = lambda seq, kind, **payload: json.dumps(  # noqa: E731
        {"seq": seq, "kind": kind, "payload": payload,
         "created_at": "2026-12-09T00:00:00+00:00"})
    return [
        rec(1, "user_input", text="run the probe"),
        rec(2, "tool_call", id="call-audit-1", name=TOOL,
            arguments={"target": "audit"}),
        rec(3, "tool_result", call_id="call-audit-1", output="probe says ok",
            error=False),
        rec(4, "assistant_token", text="the probe says ok"),
        rec(5, "done"),
        rec(6, "compaction_marker", summary=SUMMARY,
            replaced_from_seq=1, replaced_to_seq=5, model="audit-model",
            tokens_before=10_000, tokens_after=10),
        rec(7, "agent_marker",
            from_binding={"agent_id": "ag-audit-a"},
            to_binding={"agent_id": "ag-audit-b"},
            actor="operator", binding_epoch=1),
    ]


@pytest.mark.ui_e2e
def test_the_audit_doc_opens_by_url_shows_its_rows_and_survives_a_reload(
    page: Page, base_url: str, console_url: str,
    tmp_path: Path, unique_suffix: str,
    console_messages, assert_no_console_errors_fn,
) -> None:
    seeded = seed_session(
        base_url, tmp_path, unique_suffix, description="audit journey probe",
    )
    try:
        log_dir = tmp_path / seeded.wid / ".state" / "sessions" / seeded.sid
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "messages.jsonl").write_text(
            "\n".join(_audit_log_lines()) + "\n", encoding="utf-8",
        )

        # The deep link opens the audit doc's tab.
        open_doc(page, console_url, seeded.wid, "audit", seeded.sid)

        # The doc reads as a table: the two column headers, and the tool
        # row's Type cell the human label (not the raw type id).
        expect(page.get_by_test_id("nv-auditdoc-type-header")).to_have_text("Type")
        expect(page.get_by_test_id("nv-auditdoc-message-header")).to_have_text("Message")
        # The tool's row carries the tool's name in its Message cell, and
        # its result in the result block.
        tool_row = page.get_by_test_id("nv-auditdoc-row-tool")
        expect(tool_row).to_be_visible(timeout=30_000)
        expect(tool_row.locator(".nv-auditdoc-typecell")).to_contain_text("Tool call")
        expect(tool_row.locator(".nv-auditdoc-toolname")).to_contain_text(TOOL)
        expect(tool_row.locator(".nv-auditdoc-result")).to_contain_text(
            "probe says ok")
        # The compaction marker's row carries its summary.
        compaction_row = page.get_by_test_id("nv-auditdoc-row-compaction")
        expect(compaction_row).to_be_visible()
        expect(compaction_row.locator(".nv-auditdoc-body")).to_contain_text(
            SUMMARY)
        # Every record made it into the doc: the agent switch renders too.
        expect(page.get_by_test_id("nv-auditdoc-row-agent_switch")).to_be_visible()

        # A search for the tool name lands on its row, and only its row.
        page.get_by_test_id("nv-auditdoc-search").fill(TOOL)
        expect(page.get_by_test_id("nv-auditdoc-hitcount")).to_contain_text(
            "1 match")
        expect(tool_row).to_have_class(re.compile(r"nv-auditdoc-hit\b"))

        # A reload from the URL restores the same tab with the same rows.
        page.reload()
        expect(page.get_by_test_id(f"nv-tg-tab:audit:{seeded.sid}")).to_be_visible(timeout=45_000)
        expect(compaction_row).to_be_visible(timeout=30_000)
        expect(compaction_row.locator(".nv-auditdoc-body")).to_contain_text(
            SUMMARY)

        assert_no_console_errors_fn(console_messages)
    finally:
        left = delete_seeded(base_url, seeded)
        assert not left, f"seeded rows that could not be deleted: {left}"


@pytest.mark.ui_e2e
def test_the_audit_tab_lists_the_session_and_one_click_opens_its_doc(
    page: Page, base_url: str, console_url: str,
    tmp_path: Path, unique_suffix: str,
    console_messages, assert_no_console_errors_fn,
) -> None:
    """The panel flow: the Audit tab of the right panel lists the
    workspace's sessions, and ONE click on a session's row opens its
    audit doc (no expand step, no "Full log" row)."""
    seeded = seed_session(
        base_url, tmp_path, unique_suffix, description="audit journey probe",
    )
    try:
        log_dir = tmp_path / seeded.wid / ".state" / "sessions" / seeded.sid
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "messages.jsonl").write_text(
            "\n".join(_audit_log_lines()) + "\n", encoding="utf-8",
        )

        # The workspace shell with no doc open: the right panel carries
        # the Files|Audit tab bar.
        page.goto(f"{console_url}#/w/{seeded.wid}")
        tab = page.get_by_test_id("nv-right-tab-audit")
        expect(tab).to_be_visible(timeout=45_000)
        tab.click()

        # The seeded session is in the list (its row names it).
        row = page.get_by_test_id(f"nv-audit-session:{seeded.sid}")
        expect(row).to_be_visible(timeout=30_000)

        # The row is a styled list row, not a default button: a transparent
        # background (no grey chrome) and the full width of the audit body
        # (a default button shrinks-wraps). The row's wrap is the full-width
        # surface now (the chevron sits beside the row button, not inside it).
        assert row.evaluate(
            "el => getComputedStyle(el).backgroundColor") == "rgba(0, 0, 0, 0)", \
            "the session row keeps the default button's grey background"
        body = page.get_by_test_id("nv-audit-body")
        assert row.evaluate("el => el.parentElement.getBoundingClientRect().width") == \
            body.bounding_box()["width"], \
            "the session row is not full width"

        # ONE click on the row opens the audit doc (no expand step): the
        # doc's tab appears and the seeded log's rows render in it.
        row.click()
        expect(page.get_by_test_id(
            f"nv-tg-tab:audit:{seeded.sid}")).to_be_visible(timeout=45_000)
        tool_row = page.get_by_test_id("nv-auditdoc-row-tool")
        expect(tool_row).to_be_visible(timeout=30_000)
        expect(tool_row.locator(".nv-auditdoc-toolname")).to_contain_text(TOOL)
        compaction_row = page.get_by_test_id("nv-auditdoc-row-compaction")
        expect(compaction_row.locator(".nv-auditdoc-body")).to_contain_text(
            SUMMARY)

        assert_no_console_errors_fn(console_messages)
    finally:
        left = delete_seeded(base_url, seeded)
        assert not left, f"seeded rows that could not be deleted: {left}"


def _long_log_lines(n: int) -> list[str]:
    """n records whose rows stand alone (no joining): the log of a session
    with more than one page of audit records."""
    rec = lambda seq, kind, **payload: json.dumps(  # noqa: E731
        {"seq": seq, "kind": kind, "payload": payload,
         "created_at": "2026-12-09T00:00:00+00:00"})
    lines = [rec(1, "user_input", text="run the long probe")]
    for i in range(2, n):
        lines.append(rec(i, "llm_call", model="audit-model",
                         input_tokens=1, output_tokens=1))
    lines.append(rec(n, "done", stop_reason="end_turn"))
    return lines


@pytest.mark.ui_e2e
def test_the_audit_record_scrolls_and_loads_its_next_page(
    page: Page, base_url: str, console_url: str,
    tmp_path: Path, unique_suffix: str,
    console_messages, assert_no_console_errors_fn,
) -> None:
    """A session with more than one page of records: the record scrolls in
    its own container (the table box ignored overflow before the fix), the
    first page renders at once, and scrolling brings the next page in as
    the sentinel comes into view."""
    seeded = seed_session(
        base_url, tmp_path, unique_suffix, description="audit journey probe",
    )
    try:
        log_dir = tmp_path / seeded.wid / ".state" / "sessions" / seeded.sid
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "messages.jsonl").write_text(
            "\n".join(_long_log_lines(450)) + "\n", encoding="utf-8",
        )

        open_doc(page, console_url, seeded.wid, "audit", seeded.sid)
        scroll = page.get_by_test_id("nv-auditdoc-scroll")
        expect(scroll).to_be_visible(timeout=30_000)

        # The first page renders at once: the doc holds the first page's
        # rows, not all of them.
        rows = page.get_by_test_id("nv-auditdoc-row-model_call")
        first_page = rows.count()
        assert 0 < first_page < 448, \
            f"the first page alone rendered ({first_page} rows)"

        # The record SCROLLS: its scroll container's scrollTop moves (the
        # pre-fix table ignored overflow and nothing scrolled).
        assert scroll.evaluate("el => el.scrollHeight") > \
            scroll.evaluate("el => el.clientHeight"), \
            "the record overflows its scroll container"
        scroll.evaluate("el => { el.scrollTop = el.scrollHeight; }")
        assert scroll.evaluate("el => el.scrollTop") > 0, \
            "scrolling the record's scroll div changes its scrollTop"

        # The sentinel came into view: the next page's rows join, and the
        # row count grows past the first page's; keep scrolling until every
        # page is in.
        deadline = time.monotonic() + 15
        while rows.count() < 448 and time.monotonic() < deadline:
            scroll.evaluate("el => { el.scrollTop = el.scrollHeight; }")
            page.wait_for_timeout(300)
        assert rows.count() > first_page, "the next page's rows joined"
        assert rows.count() == 448, "every record renders once every page loaded"

        assert_no_console_errors_fn(console_messages)
    finally:
        left = delete_seeded(base_url, seeded)
        assert not left, f"seeded rows that could not be deleted: {left}"
