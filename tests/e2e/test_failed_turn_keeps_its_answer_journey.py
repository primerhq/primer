"""Journey: a model that dies mid-answer does not fail the turn. A Stop during the wait keeps the half answer, and without
one the next call finishes it. A real server and the real OpenChatLLM client against a scripted mock that streams text and
then sends an in-stream error event."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import make_local_workspace, make_scripted_agent, start_agent_session, wait_completed

_ANSWER = "Here is the start of an answer that the model never finished"


async def _row_when(client: httpx.AsyncClient, session_id: str, ready) -> dict:
    row: dict = {}
    for _ in range(120):
        row = (await client.get(f"/v1/sessions/{session_id}")).json()
        if ready(row):
            return row
        await asyncio.sleep(0.5)
    raise AssertionError(f"the session never got there: {row}")


@pytest.mark.asyncio
async def test_a_stop_during_the_wait_keeps_the_half_answer(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path,
) -> None:
    registry, base_url = mock_llm
    # Without quick retries the turn goes straight to its long wait.
    agent = await make_scripted_agent(
        client, registry, base_url, suffix=unique_suffix, scenario=f"scripted:dies-mid-answer-{unique_suffix}",
        rules=[Rule(emit_text=_ANSWER, fail_mid_stream="upstream melted down")], max_retries=0,
    )
    workspace_id = await make_local_workspace(client, suffix=unique_suffix, root=tmp_path)
    session_id = await start_agent_session(client, workspace_id=workspace_id, agent_id=agent["agent_id"], instructions="answer me")

    await _row_when(client, session_id, lambda r: r.get("agent_phase") == "retrying")
    stop = await client.post(f"/v1/workspaces/{workspace_id}/sessions/{session_id}/interrupt")
    assert stop.status_code < 300, stop.text
    row = await _row_when(client, session_id, lambda r: r.get("status") == "waiting" and r.get("turn_status") == "idle")
    assert row["ended_reason"] is None and row["last_turn_error"] is None, row

    records = (await client.get(f"/v1/sessions/{session_id}/messages")).json()["items"]
    assert "error" not in [r.get("kind") for r in records]
    text = "".join(r["payload"]["text"] for r in records if r.get("kind") == "assistant_token")
    assert text == _ANSWER


@pytest.mark.asyncio
async def test_a_reply_that_breaks_is_finished_by_the_next_call(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path,
) -> None:
    registry, base_url = mock_llm
    agent = await make_scripted_agent(
        client, registry, base_url, suffix=unique_suffix, scenario=f"scripted:recovers-{unique_suffix}",
        rules=[
            Rule(when_last_user_contains="The connection broke while", emit_text=", and here is the rest"),
            Rule(emit_text=_ANSWER, fail_mid_stream="upstream melted down"),
        ],
    )
    workspace_id = await make_local_workspace(client, suffix=unique_suffix, root=tmp_path)
    session_id = await start_agent_session(client, workspace_id=workspace_id, agent_id=agent["agent_id"], instructions="answer me")

    row = await wait_completed(client, session_id)
    assert row["last_turn_error"] is None, row
    records = (await client.get(f"/v1/sessions/{session_id}/messages")).json()["items"]
    assert "error" not in [r.get("kind") for r in records]
    text = "".join(r["payload"]["text"] for r in records if r.get("kind") == "assistant_token")
    assert text == _ANSWER + ", and here is the rest"
