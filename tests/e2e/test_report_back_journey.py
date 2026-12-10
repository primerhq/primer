"""CI-owned journey (report-back design 3.2): a session started with ``report_back`` reports to its parent when it ends.

Modeled on ``test_base_prompt_journey.py``: scripted mock-LLM agents, the real
engine path, no DB injection. The scripted Primer starts a ``report_back``
autonomous child from inside its own turn and ends that turn; the person's
message to the parent is answered while the child still runs (the parent stays
free); the child ends, and the parent runs a turn whose input holds the report
naming the child's end reason.

Auto-ignored unless ``PRIMER_RUN_E2E=1`` (the e2e conftest); CI runs it against
the bringup server.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_completed,
    wait_terminal,
)

CHILD_TEXT = "Child done: the delegated work is finished."
ANSWER_FREE = "The child is still running; I am free to answer."
ANSWER_REPORT = "Received the child's end report."
REPORT_MARKER = "ended: completed."


async def _find_child(client: httpx.AsyncClient, parent_sid: str, timeout_s: float = 30.0) -> str:
    """Poll the top-level session filter for the child the parent created (its ``parent_session_id`` is the parent)."""
    deadline = asyncio.get_event_loop().time() + timeout_s
    while asyncio.get_event_loop().time() < deadline:
        resp = await client.get("/v1/sessions", params={"parent_session_id": parent_sid, "limit": 50})
        assert resp.status_code == 200, resp.text
        ids = [item["id"] for item in resp.json()["items"]]
        if ids:
            return ids[0]
        await asyncio.sleep(0.5)
    raise AssertionError(f"the parent never created a child session: {parent_sid!r}")


async def _wait_for_text_in_transcript(
    client: httpx.AsyncClient, sid: str, kind: str, text: str, timeout_s: float = 90.0,
) -> str:
    """Poll the transcript for a record of ``kind`` whose text holds ``text``; return the record's text."""
    deadline = asyncio.get_event_loop().time() + timeout_s
    while asyncio.get_event_loop().time() < deadline:
        items = (await client.get(f"/v1/sessions/{sid}/messages", params={"limit": 500})).json()["items"]
        for r in items:
            if r.get("kind") != kind:
                continue
            payload = r.get("payload") or {}
            if text in str(payload.get("text", "")):
                return str(payload["text"])
        await asyncio.sleep(0.5)
    raise AssertionError(f"session {sid} never logged a {kind!r} holding {text!r}")


@pytest.mark.asyncio
async def test_a_report_back_child_reports_to_the_parent_that_stays_free(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path: Path,
) -> None:
    registry, base_url = mock_llm
    wid = await make_local_workspace(client, suffix=unique_suffix, root=tmp_path)

    # The child streams its one answer word by word with a delay between the
    # chunks: its turn stays open long enough for the parent's steer round trip
    # to land while the child is still running.
    child = await make_scripted_agent(
        client, registry, base_url,
        suffix=f"chil-{unique_suffix}", scenario=f"child:{unique_suffix}",
        rules=[Rule(emit_text=CHILD_TEXT, chunk_delay_s=1.5, text_chunk_words=1)],
    )
    # The parent offers the create tool on the launch turn (rule 1); after the
    # tool result it ends the turn (rule 4, the generic tool-result answer); a
    # steer and the report each match on their own content (rules 2 and 3).
    parent = await make_scripted_agent(
        client, registry, base_url,
        suffix=f"par-{unique_suffix}", scenario=f"parent:{unique_suffix}",
        tools=["workspaces__create_workspace_session"],
        rules=[
            Rule(
                when_tool_offered="create_workspace_session",
                when_tool_result=False,
                emit_tool="workspaces__create_workspace_session",
                emit_args={
                    "workspace_id": wid,
                    "binding": {"kind": "agent", "agent_id": child["agent_id"]},
                    "name": "Child task",
                    "initial_instructions": "do the delegated work",
                    "auto_start": True,
                    "autonomous": True,
                    "report_back": True,
                },
            ),
            Rule(when_last_user_contains="status?", emit_text=ANSWER_FREE),
            Rule(when_last_user_contains=REPORT_MARKER, emit_text=ANSWER_REPORT),
            Rule(when_tool_result=True, emit_text="Delegated to the child; staying free."),
        ],
    )
    parent_sid = await start_agent_session(
        client, workspace_id=wid, agent_id=parent["agent_id"],
        instructions="delegate the work to a child and stay free",
    )

    # 1. The parent's launch turn: it starts the report_back autonomous child
    #    and ends its turn.
    body = await wait_completed(client, parent_sid)
    assert body.get("ended_reason") != "failed", body
    child_sid = await _find_child(client, parent_sid)

    # 2. The person steers the parent while the child still runs; the parent
    #    answers (it is free, not blocked on the child).
    r = await client.post(
        f"/v1/workspaces/{wid}/sessions/{parent_sid}/steer",
        json={"instruction": "status?"},
    )
    assert r.status_code == 200, r.text
    await wait_completed(client, parent_sid)
    await _wait_for_text_in_transcript(client, parent_sid, "user_input", "status?")
    await _wait_for_text_in_transcript(client, parent_sid, "assistant_token", ANSWER_FREE)

    # 3. The child ends; the report reaches the parent as the input of the
    #    parent's next turn, naming the child's end reason.
    ended = await wait_terminal(client, child_sid)
    assert ended.get("status") == "ended" and ended.get("ended_reason") == "completed", ended
    report = await _wait_for_text_in_transcript(
        client, parent_sid, "user_input",
        f"Session Child task ({child_sid}) in workspace {wid} {REPORT_MARKER}",
    )
    assert report.startswith(f"[from session {child_sid} (agent {child['agent_id']})]"), report
    assert f"Final answer: {CHILD_TEXT}" in report, report
    # The parent's turn ran on the report: its answer is in the transcript.
    await wait_completed(client, parent_sid)
    await _wait_for_text_in_transcript(client, parent_sid, "assistant_token", ANSWER_REPORT)
