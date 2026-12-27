"""A waiting agent session: what it says it waits for, and how one answer, a cancel or a timeout ends the wait.

A question (``ask_user``) and an approval gate park the session. A sleep or a file watch does not: the call answers
at once with a stored wait, and the result arrives later as a message.
"""

from __future__ import annotations

import re
from datetime import datetime

import httpx
import pytest

from primer.model.yield_ import GATE_ID_PATTERN
from tests._support.find_rows import offset_page
from tests._support.mock_llm import Rule
from tests._support.parks import (
    ASK, WRITE, call_then_done, gate_writes, read_file, start_scripted, tool_result, wait_parked, wait_row, write_args,
)
from tests._support.runs import wait_completed
from tests._support.session_rows import all_of, eq
from tests._support.smk import smk

pytestmark = pytest.mark.asyncio

_CALL = "call_wait"
_ROUTE = {"ask_user": "ask_user", "approval": "tool_approval"}
_ANSWERS = {
    "ask_user": ({"response": "Alice"}, {"response": "Bob"}),
    "approval": ({"decision": "approved"}, {"decision": "rejected"}),
}


async def _start_park(kind: str, client, mock_llm, suffix: str, root, *, timeout_s: float | None = None):
    """Start a session that parks on ``kind``; return it and the policy restore (approval only)."""
    if kind == "ask_user":
        extra = {} if timeout_s is None else {"timeout_seconds": timeout_s}
        args = {"prompt": "What is your name?", "response_schema": {"type": "string"}, **extra}
        session = await start_scripted(
            client, mock_llm, suffix=suffix, root=root, tools=[ASK], rules=lambda _: call_then_done(ASK, args, _CALL),
        )
        return session, None
    restore = await gate_writes(client, timeout_s=timeout_s)
    session = await start_scripted(
        client, mock_llm, suffix=suffix, root=root, tools=[WRITE],
        rules=lambda wid: call_then_done(WRITE, write_args(wid), _CALL),
    )
    return session, restore


@smk("SMK-EVT-01", "SMK-EVT-02", "SMK-EVT-03")
@pytest.mark.parametrize("kind", ["ask_user", "approval"])
async def test_a_park_says_what_it_waits_for_and_takes_one_answer(
    kind: str, client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path,
) -> None:
    registry, _ = mock_llm
    session, restore = await _start_park(kind, client, mock_llm, unique_suffix, tmp_path, timeout_s=600)
    sid, wid = session.id, session.workspace_id
    base = f"/v1/sessions/{sid}"
    other = "approval" if kind == "ask_user" else "ask_user"
    first, second = _ANSWERS[kind]
    try:
        row = await wait_parked(client, sid)
        assert (row["status"], row["session_state"]) == ("running", "parked")
        found = await client.post(
            "/v1/sessions/find",
            json={"predicate": all_of(eq("workspace_id", wid), eq("parked_status", "parked")), "page": offset_page()},
        )
        assert [item["id"] for item in found.json()["items"]] == [sid], found.text

        response = await client.get(f"{base}/{_ROUTE[kind]}/pending")
        assert response.status_code == 200, response.text
        pending = response.json()
        gate_id = pending.pop("gate_id")
        assert re.fullmatch(GATE_ID_PATTERN, gate_id), gate_id
        parked_at = datetime.fromisoformat(pending.pop("parked_at"))
        if kind == "ask_user":
            assert pending == {
                "tool_call_id": _CALL, "prompt": "What is your name?", "response_schema": {"type": "string"},
                "choices": None, "multiple": False, "allow_other": True,
            }
        else:
            assert pending.pop("policy_id")
            assert datetime.fromisoformat(pending.pop("timeout_at")) > parked_at
            assert pending == {
                "tool_call_id": _CALL, "tool_name": WRITE, "toolset_id": None, "arguments": write_args(wid),
                "approval_type": "required", "gate_reason": None, "approvers": None, "status": "pending",
            }

        # A wrong or stale answer is refused and leaves the park where it was.
        answer_url = f"{base}/{_ROUTE[kind]}/respond"
        assert (await client.get(f"{base}/{_ROUTE[other]}/pending")).status_code == 404
        for url, body in (
            (f"{base}/{_ROUTE[other]}/respond", {"tool_call_id": _CALL, **_ANSWERS[other][0]}),
            (answer_url, {"tool_call_id": "call_other", **first}),
        ):
            refused = await client.post(url, json=body)
            assert refused.status_code == 404, refused.text
            assert refused.json()["extensions"]["code"] == "gate_not_pending", refused.text
        assert (await client.post("/v1/sessions/no-such-session/yields/call_x/cancel", json={})).status_code == 404
        stale = await client.post(answer_url, json={"tool_call_id": _CALL, "gate_id": "0" * 32, **first})
        assert stale.status_code == 409 and stale.json()["extensions"]["code"] == "approval_stale", stale.text
        if kind == "ask_user":
            wrong = await client.post(answer_url, json={"tool_call_id": _CALL, "response": 7})
            assert wrong.status_code == 422, wrong.text
            assert wrong.json()["detail"] == "response failed schema validation: 7 is not of type 'string'"
        assert (await client.get(base)).json()["parked_status"] == "parked"

        # Pausing holds the answered park; a second answer changes nothing.
        session_url = f"/v1/workspaces/{wid}/sessions/{sid}"
        paused = await client.post(f"{session_url}/pause")
        assert paused.status_code == 204, paused.text
        accepted = await client.post(answer_url, json={"tool_call_id": _CALL, "gate_id": gate_id, **first})
        assert accepted.status_code == 202 and accepted.json() == {"status": "accepted"}, accepted.text
        held = await wait_row(client, sid, lambda r: r["status"] == "paused")
        assert held["parked_status"] == "resumable", held
        again = await client.post(answer_url, json={"tool_call_id": _CALL, "gate_id": gate_id, **second})
        assert again.status_code == 409 and again.json()["extensions"]["code"] == "already_decided", again.text

        resumed = await client.post(f"{session_url}/resume")
        assert resumed.status_code == 200, resumed.text
        done = await wait_completed(client, sid)
        assert (done["parked_status"], done["parked_state"]) == (None, None), done
        result = tool_result(registry, session.model, _CALL)
        if kind == "ask_user":
            assert result == {"response": "Alice"}
        else:
            assert result == {"path": "gated.txt", "size_bytes": 7}
            assert (await read_file(client, wid, "gated.txt")).json()["content"] == "written"
    finally:
        if restore is not None:
            await restore()


@smk("SMK-EVT-05")
@smk("SMK-WEB-09", status="partial")
@pytest.mark.parametrize(
    "kind,how",
    [
        ("ask_user", "cancel"), ("ask_user", "timeout"),
        ("approval", "reject"), ("approval", "cancel"), ("approval", "timeout"),
    ],
)
async def test_a_park_that_is_not_answered_tells_the_model_why_and_runs_nothing(
    kind: str, how: str, client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path,
) -> None:
    registry, _ = mock_llm
    session, restore = await _start_park(
        kind, client, mock_llm, unique_suffix, tmp_path, timeout_s=1.0 if how == "timeout" else None,
    )
    sid, wid = session.id, session.workspace_id
    base = f"/v1/sessions/{sid}"
    try:
        if how != "timeout":
            await wait_parked(client, sid)
            gate_id = (await client.get(f"{base}/{_ROUTE[kind]}/pending")).json()["gate_id"]
            if how == "cancel":
                ended = await client.post(
                    f"{base}/yields/{_CALL}/cancel", json={"gate_id": gate_id, "reason": "skip it"},
                )
            else:
                ended = await client.post(
                    f"{base}/tool_approval/respond",
                    json={"tool_call_id": _CALL, "gate_id": gate_id, "decision": "rejected", "reason": "not today"},
                )
            assert ended.status_code == 202 and ended.json() == {"status": "accepted"}, ended.text

        done = await wait_completed(client, sid, timeout_s=90.0)
        assert done["parked_status"] is None, done
        result = tool_result(registry, session.model, _CALL)
        if kind == "ask_user":
            assert result.pop("elapsed_seconds") >= 0
            expected = {"cancelled": True, "cancel_reason": "skip it"} if how == "cancel" else {"timed_out": True}
            assert result == expected
        else:
            reason = {"reject": "not today", "cancel": "skip it", "timeout": "timed-out"}[how]
            assert result == {"rejected": True, "reason": reason, "tool_name": WRITE, "arguments": write_args(wid)}
            assert (await read_file(client, wid, "gated.txt")).status_code == 404
    finally:
        if restore is not None:
            await restore()


@pytest.mark.parametrize(
    "tool,args",
    [
        pytest.param("workspace_ext__sleep", {"seconds": 300, "mode": "wake"}, id="sleep-then-cancel"),
        pytest.param("workspace_ext__watch_files", {"paths": ["watched.txt"]}, id="watch-then-write"),
    ],
)
async def test_a_sleep_or_file_watch_answers_at_once_and_leaves_no_prompt(
    tool: str, args: dict, client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path,
) -> None:
    registry, _ = mock_llm
    session = await start_scripted(
        client, mock_llm, suffix=unique_suffix, root=tmp_path, tools=[tool],
        rules=lambda _: [Rule(when_last_user_contains="fired]", emit_text="seen"), *call_then_done(tool, args, _CALL)],
    )
    sid, wid = session.id, session.workspace_id
    base = f"/v1/sessions/{sid}"
    row = await wait_completed(client, sid)
    assert row["parked_status"] is None, row
    for route in _ROUTE.values():
        assert (await client.get(f"{base}/{route}/pending")).status_code == 404

    (wait,) = (await client.get(f"{base}/waits")).json()["items"]
    assert (wait["tool_name"], wait["tool_call_id"], wait["state"]) == (tool.split("__")[1], _CALL, "waiting")
    result = tool_result(registry, session.model, _CALL)
    assert (result["waiting"], result["wait_id"]) == (True, wait["id"]), result

    if "sleep" in tool:
        cancelled = await client.post(f"{base}/waits/{wait['id']}/cancel", json={"reason": "not needed"})
        assert cancelled.status_code == 200, cancelled.text
        assert (cancelled.json()["state"], cancelled.json()["end_note"]) == ("cancelled", "not needed")
        assert (await client.get(f"{base}/waits")).json() == {"items": []}
        return

    written = await client.put(f"/v1/workspaces/{wid}/files", params={"path": "watched.txt"}, json={"content": "x"})
    assert written.status_code == 204, written.text
    marker = f"[wait {wait['id']} fired]"
    await wait_row(client, sid, lambda r: any(
        marker in str(m.get("content")) and "watched.txt" in str(m.get("content"))
        for request in registry.requests if request.get("model") == session.model
        for m in request.get("messages", [])
    ))
