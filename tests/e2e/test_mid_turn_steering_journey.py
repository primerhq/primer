"""End-to-end: a message sent mid-turn steers the running turn (plan Task 6).

A scripted agent whose round 1 runs a deliberately slow ``workspace__exec``;
the test sends a message through the steer route while the tool runs. The
queued row reaches the turn at its next round boundary instead of starting a
turn of its own: round 2's scripted rule keys on the slow call's tool call id
(the soft-note trap: near the soft-compaction trigger the runtime appends its
note as the last user message, so a rule that matches the last message is
fragile by the time a steer's follow-up call is answered). The assertions are
one turn (two model calls for the scenario, ``turn_no`` 1), one STEER record
between the rounds in the session log with the steer text in round 2's
prompt, and no queued row left.

Deterministic like the other journeys: the scripted mock LLM (rules) is the
model, the backend is local, and the only tool the agent calls is the
workspace-injected ``workspace__exec`` (a ``sleep`` the steer rides in on).
"""

from __future__ import annotations

import asyncio
import json

import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_completed,
)


class _AfterTool(Rule):
    """Select the next scripted answer by the actual preceding call id.

    The steer is deliberately not part of the match: near the soft-compaction
    trigger the runtime appends its note as the last user message, so a rule
    that keys on the last message is no longer the steer by the time a later
    call in the turn is answered (the soft-note trap, plan Task 6).
    """

    def __init__(self, after: str, **kwargs):
        super().__init__(**kwargs)
        self.after = after

    def matches(self, request: dict) -> bool:
        last = next((m for m in reversed(request.get("messages", [])) if m.get("role") == "tool"), {})
        return super().matches(request) and last.get("tool_call_id") == self.after


async def _wait_round1_request(registry, model: str, timeout_s: float = 60.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        if any(r.get("model") == model for r in registry.requests):
            return
        await asyncio.sleep(0.2)
    pytest.fail(f"round 1 never reached the mock LLM for {model}")


async def _wait_turn_no(client, sid: str, timeout_s: float = 30.0) -> dict:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    last: dict = {}
    while loop.time() < deadline:
        resp = await client.get(f"/v1/sessions/{sid}")
        assert resp.status_code == 200, resp.text
        last = resp.json()
        if last.get("turn_no", 0) >= 1:
            return last
        await asyncio.sleep(0.25)
    return last


@pytest.mark.asyncio
async def test_a_message_sent_mid_turn_steers_the_running_turn(
    authed_client, mock_llm, unique_suffix, tmp_path,
) -> None:
    registry, base_url = mock_llm
    suffix = unique_suffix
    scenario = f"scripted:mid-turn-steer-{suffix}"
    steer_text = f"STEER-{suffix}: answer with the marker instead"
    marker = f"STEERED-{suffix}"
    slow_call = "mts-slow-call"
    agent: dict | None = None
    wid: str | None = None
    try:
        # 1. The scripted agent: round 1 calls a deliberately slow exec (the
        #    window the steer rides in on); round 2's rule keys on the call id.
        agent = await make_scripted_agent(
            authed_client, registry, base_url,
            suffix=f"mts-{suffix}",
            scenario=scenario,
            rules=[
                _AfterTool(slow_call, emit_text=f"done {marker}"),
                Rule(
                    when_tool_result=False,
                    emit_tool="workspace__exec",
                    emit_args={
                        "command": f"sleep 8 && echo {marker}",
                        "description": "a deliberately slow command",
                    },
                    emit_tool_call_id=slow_call,
                ),
            ],
        )

        # 2. A local workspace, one session.
        wid = await make_local_workspace(authed_client, suffix=f"mts-{suffix}", root=tmp_path)
        sid = await start_agent_session(
            authed_client, workspace_id=wid, agent_id=agent["agent_id"],
            instructions="run the slow command, then answer",
        )

        # 3. Once round 1's answer (the tool call) is in flight, the tool runs
        #    for ~8s: send the steer while the turn runs.
        await _wait_round1_request(registry, scenario)
        resp = await authed_client.post(
            f"/v1/workspaces/{wid}/sessions/{sid}/steer",
            json={"instruction": steer_text},
        )
        assert resp.status_code in (200, 201, 202), resp.text

        # 4. The turn finishes: the queued row was delivered at the boundary
        #    (round 2 answered on the call id) and the session rests.
        final = await wait_completed(authed_client, sid, timeout_s=90.0)
        assert final.get("session_state") == "parked", f"the session did not complete cleanly: {final}"

        # 5. One turn: the scenario made exactly two model calls (round 1 and
        #    the steered round 2), and the session row says one turn ran.
        calls = [r for r in registry.requests if r.get("model") == scenario]
        assert len(calls) == 2, f"the turn made {len(calls)} model calls, expected 2 (a follow-up turn would add more)"
        row = await _wait_turn_no(authed_client, sid)
        assert row.get("turn_no") == 1, f"expected one turn, the row says {row.get('turn_no')}"

        # 6. Round 2's prompt carries the steer after the tool result (the
        #    delivery the boundary made), and the turn's own log holds one
        #    STEER record between the rounds.
        round2 = calls[1]
        user_texts = [
            str(m.get("content", "")) for m in round2["messages"] if m.get("role") == "user"
        ]
        assert any(steer_text in t for t in user_texts), "round 2's prompt does not carry the steer"
        tool_idx = next(
            i for i, m in enumerate(round2["messages"])
            if m.get("role") == "tool" and m.get("tool_call_id") == slow_call
        )
        steer_idx = next(
            i for i, m in enumerate(round2["messages"])
            if m.get("role") == "user" and steer_text in str(m.get("content", ""))
        )
        assert steer_idx == tool_idx + 1, "the steer must sit right after the tool result"

        log = await authed_client.get(f"/v1/sessions/{sid}/messages", params={"limit": 500})
        assert log.status_code == 200, log.text
        items = log.json()["items"]
        steers = [m for m in items if m.get("kind") == "steer"]
        assert len(steers) == 1, f"expected one STEER record between the rounds: {json.dumps(items)[:800]}"
        assert steers[0]["payload"]["text"] == steer_text
        result_idx = next(i for i, m in enumerate(items) if m.get("kind") == "tool_result")
        steer_log_idx = next(i for i, m in enumerate(items) if m.get("kind") == "steer")
        assert steer_log_idx > result_idx, "the STEER record sits after the round it followed"

        # 7. No queued row left: the boundary's delivery settled it.
        assert row.get("pending_messages") == [], f"a queued row is left: {row.get('pending_messages')}"
    finally:
        if wid is not None:
            await authed_client.delete(f"/v1/workspaces/{wid}")
        if agent is not None:
            await authed_client.delete(f"/v1/agents/{agent['agent_id']}")
            await authed_client.delete(f"/v1/llm_providers/{agent['provider_id']}")