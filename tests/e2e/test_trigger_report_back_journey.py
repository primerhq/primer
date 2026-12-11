"""A trigger whose fresh-session subscription names a report-back target.

The owner's follow-up to the report-back feature: a subscription's config may
name the session the fired session reports to (``report_to_session_id``). This
journey saves such a subscription, fires the trigger, and follows the whole
chain: the fired session runs and ends, its ``session.ended`` lands, the
platform messages the report (how it ended and its final answer) to the target
session, and the target - idle, waiting - runs a turn on it.

Deterministic like the other journeys: scripted mock-LLM agents, the real
engine path. The target session completes its launch turn and rests; the
report wakes it, and the scripted rule for the report's marker answers it.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_completed,
)

CHILD_TEXT = "The triggered work is done."
TARGET_ANSWER = "Report received."
REPORT_MARKER = "ended: completed."


async def _wait_for_text_in_transcript(
    client, sid: str, kind: str, text: str, timeout_s: float = 90.0,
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
async def test_a_fired_session_reports_to_its_subscription_target(
    client, mock_llm, unique_suffix: str, tmp_path: Path,
) -> None:
    registry, base_url = mock_llm
    wid = await make_local_workspace(client, suffix=unique_suffix, root=tmp_path)

    # The fired session: one answer, then its turn ends (autonomous fires end
    # on a clean turn) and the report goes out.
    child = await make_scripted_agent(
        client, registry, base_url,
        suffix=f"trb-chil-{unique_suffix}", scenario=f"trbchild:{unique_suffix}",
        rules=[Rule(emit_text=CHILD_TEXT)],
    )
    # The target: it answers the report's marker; its launch turn rests first,
    # so the report finds it idle and wakes it.
    target = await make_scripted_agent(
        client, registry, base_url,
        suffix=f"trb-targ-{unique_suffix}", scenario=f"trbtarget:{unique_suffix}",
        rules=[Rule(when_last_user_contains=REPORT_MARKER, emit_text=TARGET_ANSWER)],
    )
    target_sid = await start_agent_session(
        client, workspace_id=wid, agent_id=target["agent_id"],
        instructions="wait for the report",
    )
    await wait_completed(client, target_sid)

    # The trigger and its subscription: the fired session reports to the
    # target session.
    fire_at = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    r = await client.post("/v1/triggers", json={
        "slug": f"trb-{unique_suffix}", "name": "Report back trigger",
        "config": {"kind": "delayed", "fire_at": fire_at},
    })
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    try:
        sub = await client.post(f"/v1/triggers/{tid}/subscriptions", json={
            "config": {
                "kind": "agent_fresh_session", "workspace_id": wid,
                "agent_id": child["agent_id"], "report_to_session_id": target_sid,
            },
        })
        assert sub.status_code == 201, sub.text

        fired = await client.post(f"/v1/triggers/{tid}/fire_now")
        assert fired.status_code in (200, 201, 202), fired.text

        # The chain: the fired session ends, and its report - how it ended and
        # its final answer - lands on the target's transcript.
        report = await _wait_for_text_in_transcript(
            client, target_sid, "user_input", REPORT_MARKER,
        )
        assert CHILD_TEXT in report, f"the report carries the final answer: {report!r}"
        # The target runs a turn on the report.
        await _wait_for_text_in_transcript(client, target_sid, "assistant_token", TARGET_ANSWER)
    finally:
        await client.delete(f"/v1/triggers/{tid}")