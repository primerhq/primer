"""Parks that need more than one answer: several sessions at once, several rounds in one session, a park inside a
subagent, and a resume onto a session that already ended.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from pydantic_core import to_jsonable_python

from tests._support.mock_llm import Rule
from tests._support.parks import (
    ASK, WRITE, call_then_done, gate_writes, read_file, start_scripted, tool_result, wait_parked, wait_row, write_args,
)
from tests._support.runs import (
    enable_gate, make_local_workspace, make_scripted_agent, start_agent_session, wait_completed, wait_terminal,
)
from tests.e2e._postgres import pg_connect

pytestmark = pytest.mark.asyncio


async def _next_gate(client: httpx.AsyncClient, pending_url: str, previous: str, *, timeout_s: float = 60.0) -> dict:
    """The pending entry of the park after ``previous`` (the same call id, a new gate id)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        response = await client.get(pending_url)
        if response.status_code == 200 and response.json()["gate_id"] != previous:
            return response.json()
        assert loop.time() < deadline, f"no new gate at {pending_url}: {response.text}"
        await asyncio.sleep(0.3)


async def test_sessions_parked_at_once_are_each_answered_alone(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path,
) -> None:
    registry, _ = mock_llm
    restore = await gate_writes(client)
    try:
        asks = {
            key: await start_scripted(
                client, mock_llm, suffix=f"{unique_suffix}-{key}", root=tmp_path, tools=[ASK],
                rules=lambda _, key=key: call_then_done(ASK, {"prompt": f"secret-{key}"}, f"call_{key}"),
            )
            for key in ("a", "b")
        }
        gated = await start_scripted(
            client, mock_llm, suffix=f"{unique_suffix}-c", root=tmp_path, tools=[WRITE],
            rules=lambda wid: call_then_done(WRITE, write_args(wid), "call_c"),
        )
        for session in (*asks.values(), gated):
            await wait_parked(client, session.id)
        a, b = asks["a"], asks["b"]

        # Each session serves its own wait and nothing of another's.
        for key, session in asks.items():
            pending = (await client.get(f"/v1/sessions/{session.id}/ask_user/pending")).json()
            assert (pending["tool_call_id"], pending["prompt"]) == (f"call_{key}", f"secret-{key}"), pending
            assert (await client.get(f"/v1/sessions/{session.id}/tool_approval/pending")).status_code == 404
        assert (await client.get(f"/v1/sessions/{gated.id}/ask_user/pending")).status_code == 404

        # Another session's call id is not an answer.
        for session, other_call in ((a, "call_b"), (b, "call_c")):
            refused = await client.post(
                f"/v1/sessions/{session.id}/ask_user/respond", json={"tool_call_id": other_call, "response": "x"},
            )
            assert refused.status_code == 404, refused.text
            assert refused.json()["extensions"]["code"] == "gate_not_pending", refused.text

        # Answering one leaves the others parked.
        before = (await client.get(f"/v1/sessions/{b.id}")).json()
        answered = await client.post(
            f"/v1/sessions/{a.id}/ask_user/respond", json={"tool_call_id": "call_a", "response": "for-a"},
        )
        assert answered.status_code == 202, answered.text
        await wait_completed(client, a.id)
        after = (await client.get(f"/v1/sessions/{b.id}")).json()
        assert (after["parked_status"], after["turn_no"]) == ("parked", before["turn_no"]), after
        assert (await client.get(f"/v1/sessions/{b.id}/ask_user/pending")).json()["prompt"] == "secret-b"

        approved = await client.post(
            f"/v1/sessions/{gated.id}/tool_approval/respond", json={"tool_call_id": "call_c", "decision": "approved"},
        )
        assert approved.status_code == 202, approved.text
        await wait_completed(client, gated.id)
        answered = await client.post(
            f"/v1/sessions/{b.id}/ask_user/respond", json={"tool_call_id": "call_b", "response": "for-b"},
        )
        assert answered.status_code == 202, answered.text
        await wait_completed(client, b.id)
        assert tool_result(registry, a.model, "call_a") == {"response": "for-a"}
        assert tool_result(registry, b.model, "call_b") == {"response": "for-b"}
        assert (await read_file(client, gated.workspace_id, "gated.txt")).json()["content"] == "written"
    finally:
        await restore()


@pytest.mark.parametrize("kind", ["ask_user", "approval"])
async def test_a_second_round_under_the_same_call_id_refuses_the_first_rounds_gate(
    kind: str, client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path,
) -> None:
    registry, _ = mock_llm
    if kind == "ask_user":
        tool, route, restore = ASK, "ask_user", None
        answers = ({"response": "one"}, {"response": "two"})
        marks = ("one", "two")

        def calls(_wid: str) -> tuple[dict, dict]:
            return {"prompt": "first?"}, {"prompt": "second?"}
    else:
        tool, route, restore = WRITE, "tool_approval", await gate_writes(client)
        answers = ({"decision": "approved"}, {"decision": "approved"})
        marks = ("first.txt", "second.txt")

        def calls(wid: str) -> tuple[dict, dict]:
            return write_args(wid, "first.txt", "one"), write_args(wid, "second.txt", "two")

    def rules(wid: str) -> list[Rule]:
        first_args, second_args = calls(wid)
        return [
            Rule(when_last_tool_result_contains=marks[1], emit_text="done"),
            Rule(
                when_last_tool_result_contains=marks[0], emit_tool=tool, emit_args=second_args,
                emit_tool_call_id="call_q",
            ),
            Rule(when_tool_result=False, emit_tool=tool, emit_args=first_args, emit_tool_call_id="call_q"),
        ]

    try:
        session = await start_scripted(client, mock_llm, suffix=unique_suffix, root=tmp_path, tools=[tool], rules=rules)
        base = f"/v1/sessions/{session.id}/{route}"
        await wait_parked(client, session.id)
        old_gate = (await client.get(f"{base}/pending")).json()["gate_id"]
        first = await client.post(f"{base}/respond", json={"tool_call_id": "call_q", "gate_id": old_gate, **answers[0]})
        assert first.status_code == 202, first.text

        pending = await _next_gate(client, f"{base}/pending", old_gate)
        assert pending["tool_call_id"] == "call_q", pending
        stale = await client.post(f"{base}/respond", json={"tool_call_id": "call_q", "gate_id": old_gate, **answers[1]})
        assert stale.status_code == 409 and stale.json()["extensions"]["code"] == "approval_stale", stale.text
        assert (await client.get(f"{base}/pending")).json()["gate_id"] == pending["gate_id"]
        # A respond that names no gate is still accepted while clients catch up.
        second = await client.post(f"{base}/respond", json={"tool_call_id": "call_q", **answers[1]})
        assert second.status_code == 202, second.text

        await wait_completed(client, session.id)
        result = tool_result(registry, session.model, "call_q")
        if kind == "ask_user":
            assert result == {"response": "two"}
        else:
            assert result == {"path": "second.txt", "size_bytes": 3}
            for path, content in (("first.txt", "one"), ("second.txt", "two")):
                assert (await read_file(client, session.workspace_id, path)).json()["content"] == content
    finally:
        if restore is not None:
            await restore()


async def test_an_approval_inside_a_subagent_runs_the_inner_tool_and_completes_the_delegation(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path,
) -> None:
    """The park is the subagent's ``call_tool``; approving it must run the inner tool as that subagent."""
    registry, base_url = mock_llm
    sub_done, parent_done = f"SUB-RAN-{unique_suffix}", f"PARENT-DONE-{unique_suffix}"
    restore = await enable_gate(client, "system", "list_toolset_tools")
    try:
        sub = await make_scripted_agent(
            client, registry, base_url, suffix=f"{unique_suffix}-sub", scenario=f"scripted:sub-{unique_suffix}",
            tools=["system__call_tool"],
            rules=[
                Rule(when_last_tool_result_contains="uuid_v4", emit_text=sub_done),
                Rule(when_tool_result=True, emit_text="SUB-GOT-AN-ERROR"),
                Rule(emit_tool="system__call_tool", emit_tool_call_id="call_sub",
                     emit_args={"tool": "system__list_toolset_tools", "arguments": {"toolset_id": "misc"}}),
            ],
        )
        parent = await make_scripted_agent(
            client, registry, base_url, suffix=f"{unique_suffix}-par", scenario=f"scripted:par-{unique_suffix}",
            tools=["system__invoke_agent"],
            rules=[
                Rule(when_last_tool_result_contains=sub_done, emit_text=parent_done),
                Rule(when_tool_result=True, emit_text="PARENT-SAW-A-FAILED-DELEGATION"),
                Rule(emit_tool="system__invoke_agent", emit_tool_call_id="call_parent",
                     emit_args={"agent_id": sub["agent_id"], "prompt": "List the tools of the misc toolset."}),
            ],
        )
        wid = await make_local_workspace(client, suffix=unique_suffix, root=tmp_path)
        sid = await start_agent_session(client, workspace_id=wid, agent_id=parent["agent_id"])

        await wait_parked(client, sid)
        pending = (await client.get(f"/v1/sessions/{sid}/tool_approval/pending")).json()
        assert (pending["tool_call_id"], pending["tool_name"], pending["arguments"]) == (
            "call_sub", "list_toolset_tools", {"toolset_id": "misc"},
        ), pending
        approved = await client.post(
            f"/v1/sessions/{sid}/tool_approval/respond",
            json={"tool_call_id": "call_sub", "gate_id": pending["gate_id"], "decision": "approved"},
        )
        assert approved.status_code == 202, approved.text
        await wait_completed(client, sid, timeout_s=90.0)

        transcript = (await client.get(f"/v1/sessions/{sid}/messages", params={"limit": 500})).text
        assert parent_done in transcript, transcript[-600:]
        # The subagent was handed the inner tool's real output under its own call_tool call.
        result = tool_result(registry, sub["model"], "call_sub")
        assert "uuid_v4" in json.dumps(result), result
    finally:
        await restore()


async def _inject_approval_park_on_ended_row(session_id: str, tool_call_id: str) -> None:
    """Written by hand: the API cannot park a session whose on-disk slot already ended."""
    now = datetime.now(timezone.utc)
    parked_until = now + timedelta(seconds=600)
    event_key = f"tool_approval:{session_id}:{tool_call_id}"
    parked_state = {
        "schema_version": 1,
        "tool_call_id": tool_call_id,
        "yielded": {
            "tool_name": "_approval",
            "event_key": event_key,
            "timeout": 600.0,
            "resume_metadata": {
                "tool_call_id": tool_call_id,
                "original_call": {"id": tool_call_id, "name": WRITE, "arguments": {}},
                "policy_id": "injected",
                "approval_type": "required",
            },
        },
        "llm_messages": [],
        "turn_no": 0,
        "started_at": to_jsonable_python(now),
        "resume_event_payload": None,
    }
    conn = await pg_connect()
    try:
        async with conn.transaction():
            # An unclaimed lease far in the future: the respond arms it, nothing claims the row before.
            await conn.execute(
                """
                INSERT INTO leases (kind, entity_id, next_attempt_at, priority_score, attempt_count)
                VALUES ('session', $1, now() + interval '1 hour', 100, 0)
                ON CONFLICT (kind, entity_id) DO UPDATE
                    SET claimed_by = NULL, claimed_at = NULL, expires_at = NULL,
                        next_attempt_at = now() + interval '1 hour'
                """,
                session_id,
            )
            await conn.execute(
                """
                UPDATE sessions
                SET data = jsonb_set(jsonb_set(jsonb_set(jsonb_set(jsonb_set(jsonb_set(data,
                             '{status}', to_jsonb('running'::text)),
                             '{parked_status}', to_jsonb('parked'::text)),
                             '{parked_event_key}', to_jsonb($2::text)),
                             '{parked_until}', to_jsonb($3::text)),
                             '{parked_at}', to_jsonb($4::text)),
                             '{parked_state}', $5::jsonb),
                    updated_at = now()
                WHERE id = $1
                """,
                session_id, event_key, to_jsonable_python(parked_until), to_jsonable_python(now),
                json.dumps(parked_state),
            )
    finally:
        await conn.close()


async def test_an_answer_for_a_session_whose_slot_already_ended_ends_the_row_instead_of_retrying(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path,
) -> None:
    """A resume that cannot write to the ENDED on-disk slot ends the row ``failed``; it must not stay claimable."""
    registry, base_url = mock_llm
    restore = await gate_writes(client)
    try:
        wid = await make_local_workspace(client, suffix=unique_suffix, root=tmp_path)
        agent = await make_scripted_agent(
            client, registry, base_url, suffix=unique_suffix, scenario=f"scripted:{unique_suffix}", tools=[WRITE],
            rules=[
                Rule(when_tool_result=False, emit_tool=WRITE, emit_args=write_args(wid), emit_tool_call_id="call_w"),
                Rule(emit_status=400, emit_error_message="scripted failure after the approval"),
            ],
        )
        # Autonomous, so a failed turn ENDS the session and its on-disk slot.
        created = await client.post(
            f"/v1/workspaces/{wid}/sessions",
            json={
                "binding": {"kind": "agent", "agent_id": agent["agent_id"]},
                "initial_instructions": "go", "auto_start": True, "autonomous": True,
            },
        )
        assert created.status_code == 201, created.text
        sid = created.json()["id"]
        await wait_parked(client, sid)
        approved = await client.post(
            f"/v1/sessions/{sid}/tool_approval/respond", json={"tool_call_id": "call_w", "decision": "approved"},
        )
        assert approved.status_code == 202, approved.text
        failed = await wait_terminal(client, sid)
        assert (failed["status"], failed["ended_reason"]) == ("ended", "failed"), failed

        await _inject_approval_park_on_ended_row(sid, "call_again")
        approved = await client.post(
            f"/v1/sessions/{sid}/tool_approval/respond", json={"tool_call_id": "call_again", "decision": "approved"},
        )
        assert approved.status_code == 202, approved.text
        row = await wait_row(client, sid, lambda r: r["parked_status"] is None)
        assert (row["status"], row["ended_reason"], row["parked_state"], row["parked_event_key"]) == (
            "ended", "failed", None, None,
        ), row
    finally:
        await restore()
