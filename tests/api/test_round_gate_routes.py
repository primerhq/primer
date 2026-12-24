"""The routes answer a gate of a round of tool jobs as they answer a classic gate (tool jobs, spec 7.2 and 7.3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.session.yields import leaf_key_for

PARKED_AT = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
DEADLINE = datetime(2031, 3, 1, 12, 0, tzinfo=UTC)


def _gate_id(n: int) -> str:
    return f"{n:032x}"


def _entry(session_id: str, n: int, kind: str) -> dict:
    """One job's gate as the session row lists it. Every job's call has the same provider id."""
    domain = "ask_user" if kind == "ask_user" else "tool_approval"
    return {
        "kind": kind, "node_id": None, "tool_call_id": "c1",
        "event_key": f"{domain}:{session_id}:x:tool:0:{n}:abcd1234",
        "resume_metadata": {
            "gate_id": _gate_id(n), "tool_call_id": "c1", "prompt": f"question {n}?",
            "original_call": {"id": "c1", "name": f"tool_{n}", "arguments": {}},
        },
        "task_id": f"{session_id}/x:tool:0:{n}", "parked_at": PARKED_AT.isoformat(),
        "deadline": (DEADLINE + timedelta(seconds=n)).isoformat(),
    }


async def _round(app, session_id: str, *gates: dict) -> None:
    """A session parked on a round of jobs that wait on ``gates``."""
    round_key = f"tool_wait:{session_id}:0:x"
    started = datetime.now(UTC)
    await app.state.storage_provider.get_storage(WorkspaceSession).create(WorkspaceSession(
        id=session_id, workspace_id="ws-x", binding=AgentSessionBinding(agent_id="ag-x"),
        status=SessionStatus.RUNNING, created_at=started, parked_status="parked", parked_at=started,
        parked_event_key=round_key, parked_event_keys=[round_key, *[gate["event_key"] for gate in gates]],
        parked_state={
            "kind": "tool_wait", "outstanding_task_ids": [f"{session_id}/x:tool:0:1"], "notifying_task_ids": [],
            "event_key": round_key, "llm_messages": [], "turn_no": 0, "started_at": started.isoformat(),
            "pending_task_gates": list(gates),
        },
    ))


async def _replies(app, session_id: str) -> dict:
    row = await app.state.storage_provider.get_storage(WorkspaceSession).get(session_id)
    return row.parked_state.get("resume_event_payloads") or {}


async def test_the_gate_id_picks_one_question_of_two(app, client):
    first, second = _entry("r-ask", 1, "ask_user"), _entry("r-ask", 2, "ask_user")
    await _round(app, "r-ask", first, second)

    resp = await client.post(
        "/v1/sessions/r-ask/ask_user/respond",
        json={"tool_call_id": "c1", "gate_id": _gate_id(2), "response": "blue"},
    )

    assert resp.status_code == 202, resp.text
    assert list(await _replies(app, "r-ask")) == [leaf_key_for(second["event_key"])]
    pending = (await client.get("/v1/sessions/r-ask/ask_user/pending")).json()
    assert (pending["gate_id"], pending["prompt"], pending["parked_at"]) == (
        _gate_id(1), "question 1?", PARKED_AT.isoformat(),
    ), "the unanswered one is offered, with the time it has waited since"


async def test_an_approval_shows_its_own_time_and_takes_its_own_decision(app, client):
    first, second = _entry("r-ap", 1, "_approval"), _entry("r-ap", 2, "_approval")
    await _round(app, "r-ap", first, second)

    pending = (await client.get("/v1/sessions/r-ap/tool_approval/pending")).json()
    assert (pending["tool_name"], pending["parked_at"]) == ("tool_1", PARKED_AT.isoformat())
    assert datetime.fromisoformat(pending["timeout_at"]) == DEADLINE + timedelta(seconds=1)

    resp = await client.post(
        "/v1/sessions/r-ap/tool_approval/respond",
        json={"tool_call_id": "c1", "gate_id": _gate_id(2), "decision": "approved"},
    )

    assert resp.status_code == 202, resp.text
    assert list(await _replies(app, "r-ap")) == [leaf_key_for(second["event_key"])]


async def test_a_wait_of_a_job_is_cancelled_by_its_call(app, client):
    question = _entry("r-cancel", 1, "ask_user")
    await _round(app, "r-cancel", question)

    resp = await client.post("/v1/sessions/r-cancel/yields/c1/cancel", json={"gate_id": _gate_id(1)})

    assert resp.status_code == 202, resp.text
    assert list(await _replies(app, "r-cancel")) == [leaf_key_for(question["event_key"])]


async def test_an_answer_for_a_gate_that_has_gone_is_not_pending(app, client):
    await _round(app, "r-gone")

    ask = await client.post("/v1/sessions/r-gone/ask_user/respond", json={"tool_call_id": "c1", "response": "x"})
    approval = await client.post(
        "/v1/sessions/r-gone/tool_approval/respond", json={"tool_call_id": "c1", "decision": "approved"},
    )

    for resp in (ask, approval):
        assert resp.status_code == 404, resp.text
        assert "gate_not_pending" in resp.text
