"""Journey: a model that dies mid-answer leaves the half answer in the log, ahead of the error. A real server and the
real OpenChatLLM client against a scripted mock that streams text and then sends an in-stream error event."""

from __future__ import annotations

import httpx
import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace, make_scripted_agent, start_agent_session, wait_completed, wait_failed_turn,
)

_ANSWER = "Here is the start of an answer that the model never finished"


@pytest.mark.asyncio
async def test_the_text_streamed_before_a_mid_answer_failure_is_in_the_log_before_the_error(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path,
) -> None:
    registry, base_url = mock_llm
    scenario = f"scripted:dies-mid-answer-{unique_suffix}"
    # With retries off a broken reply still fails the turn; on, the turn would go on from the half answer.
    agent = await make_scripted_agent(
        client, registry, base_url, suffix=unique_suffix, scenario=scenario,
        rules=[Rule(emit_text=_ANSWER, fail_mid_stream="upstream melted down")],
        max_retries=0,
    )
    workspace_id = await make_local_workspace(client, suffix=unique_suffix, root=tmp_path)
    session_id = await start_agent_session(client, workspace_id=workspace_id, agent_id=agent["agent_id"], instructions="answer me")

    # A provider that breaks off rests an interactive session: it is not terminal, so wait for the failure exit to finish.
    row = await wait_failed_turn(client, session_id)
    assert row["status"] == "waiting" and row["ended_reason"] is None, row
    assert row["last_turn_error"]["code"] == "server_error", row

    records = (await client.get(f"/v1/sessions/{session_id}/messages")).json()["items"]
    kinds = [r["kind"] for r in records]
    assert "assistant_token" in kinds, f"the half answer is gone from the log: {kinds}"
    assert kinds.index("assistant_token") < kinds.index("error"), f"the text must land before the first error record: {kinds}"
    text = "".join(r["payload"]["text"] for r in records if r["kind"] == "assistant_token")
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
