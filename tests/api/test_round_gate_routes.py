"""The routes answer a gate of a round of tool jobs as they answer a classic gate (tool jobs)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from tests.api.test_approver_routing import _login_user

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


async def _round(app, session_id: str, *gates: dict, workspace_id: str = "ws-x") -> None:
    """A session parked on a round of jobs that wait on ``gates``."""
    round_key = f"tool_wait:{session_id}:0:x"
    started = datetime.now(UTC)
    await app.state.storage_provider.get_storage(WorkspaceSession).create(WorkspaceSession(
        id=session_id, workspace_id=workspace_id, binding=AgentSessionBinding(agent_id="ag-x"),
        status=SessionStatus.RUNNING, created_at=started, parked_status="parked", parked_at=started,
        parked_event_key=round_key, parked_event_keys=[round_key, *[gate["event_key"] for gate in gates]],
        parked_state={
            "kind": "tool_wait", "outstanding_task_ids": [f"{session_id}/x:tool:0:1"], "notifying_task_ids": [],
            "event_key": round_key, "llm_messages": [], "turn_no": 0, "started_at": started.isoformat(),
            "pending_task_gates": list(gates),
        },
    ))


async def _graph_park(app, session_id: str, *gates: dict) -> str:
    """A graph parked at node ``y``'s own question while node ``x``'s jobs wait on ``gates``; returns the own key."""
    own_key = f"ask_user:{session_id}:y:c1"
    metadata = {"gate_id": _gate_id(9), "tool_call_id": "c1", "prompt": "the graph's question?"}
    own = {"node_id": "y", "tool_call_id": "c1", "resume_metadata": metadata}
    checkpoint = {
        "pending_agent_yields": [{**own, "event_key": own_key, "tool_name": "ask_user"}],
        "pending_dispatch": [{**own, "kind": "ask_user"}],
        "pending_tool_waits": [{"node_id": "x", "outstanding_task_ids": [g["task_id"] for g in gates], "notifying_results": []}],
    }
    await app.state.storage_provider.get_storage(WorkspaceSession).create(WorkspaceSession(
        id=session_id, workspace_id="ws-x", binding=AgentSessionBinding(agent_id="ag-x"),
        status=SessionStatus.RUNNING, created_at=datetime.now(UTC), parked_status="parked",
        parked_at=datetime.now(UTC), parked_event_key=own_key,
        parked_event_keys=[own_key, *[gate["event_key"] for gate in gates]],
        parked_state={
            "yielded": {"tool_name": "_approval", "event_key": own_key, "resume_metadata": metadata},
            "tool_call_id": "c1", "graph_checkpoint": checkpoint, "pending_task_gates": list(gates),
        },
    ))
    return own_key


async def _replies(app, session_id: str) -> dict:
    row = await app.state.storage_provider.get_storage(WorkspaceSession).get(session_id)
    return row.parked_state.get("resume_event_payloads") or {}


async def _answered(app, session_id: str) -> list[str]:
    """The event keys the session holds a reply for."""
    return [reply["event_key"] for reply in (await _replies(app, session_id)).values()]


async def test_the_gate_id_picks_one_question_of_two(app, client):
    first, second = _entry("r-ask", 1, "ask_user"), _entry("r-ask", 2, "ask_user")
    await _round(app, "r-ask", first, second)

    resp = await client.post(
        "/v1/sessions/r-ask/ask_user/respond",
        json={"tool_call_id": "c1", "gate_id": _gate_id(2), "response": "blue"},
    )

    assert resp.status_code == 202, resp.text
    assert await _answered(app, "r-ask") == [second["event_key"]]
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
    assert await _answered(app, "r-ap") == [second["event_key"]]


async def test_a_wait_of_a_job_is_cancelled_by_its_call(app, client):
    question = _entry("r-cancel", 1, "ask_user")
    await _round(app, "r-cancel", question)

    resp = await client.post("/v1/sessions/r-cancel/yields/c1/cancel", json={"gate_id": _gate_id(1)})

    assert resp.status_code == 202, resp.text
    assert await _answered(app, "r-cancel") == [question["event_key"]]


async def test_a_graphs_question_and_a_jobs_are_each_answered_by_its_gate_id(app, client):
    job = _entry("r-both", 1, "ask_user")
    own_key = await _graph_park(app, "r-both", job)

    asked = []
    for answer in ("blue", "red"):
        pending = (await client.get("/v1/sessions/r-both/ask_user/pending")).json()
        asked.append(pending["gate_id"])
        resp = await client.post(
            "/v1/sessions/r-both/ask_user/respond",
            json={"tool_call_id": "c1", "gate_id": pending["gate_id"], "response": answer},
        )
        assert resp.status_code == 202, resp.text

    assert asked == [_gate_id(1), _gate_id(9)], "the job's question, then the graph's own"
    assert sorted(await _answered(app, "r-both")) == sorted([job["event_key"], own_key])


async def test_a_jobs_wait_beside_a_graphs_own_question_is_cancelled_by_its_gate_id(app, client):
    job = _entry("r-gc", 1, "ask_user")
    await _graph_park(app, "r-gc", job)

    resp = await client.post("/v1/sessions/r-gc/yields/c1/cancel", json={"gate_id": _gate_id(1)})

    assert resp.status_code == 202, resp.text
    assert await _answered(app, "r-gc") == [job["event_key"]]


async def test_an_answer_for_a_gate_that_has_gone_is_not_pending(app, client):
    await _round(app, "r-gone")

    ask = await client.post("/v1/sessions/r-gone/ask_user/respond", json={"tool_call_id": "c1", "response": "x"})
    approval = await client.post(
        "/v1/sessions/r-gone/tool_approval/respond", json={"tool_call_id": "c1", "decision": "approved"},
    )

    for resp in (ask, approval):
        assert resp.status_code == 404, resp.text
        assert "gate_not_pending" in resp.text


async def _decide(client, session_id: str, gate_id: str, decision: str = "approved"):
    return await client.post(
        f"/v1/sessions/{session_id}/tool_approval/respond",
        json={"tool_call_id": "c1", "gate_id": gate_id, "decision": decision},
    )


async def test_a_jobs_approval_refuses_a_person_who_may_not_decide_it_and_writes_nothing(app, client):
    gate = _entry("r-who", 1, "_approval")
    gate["resume_metadata"]["approvers"] = {"kind": "users", "users": ["alice"]}
    await _round(app, "r-who", gate, workspace_id="ws")
    await _login_user(client, app, "bob")

    resp = await _decide(client, "r-who", _gate_id(1))

    assert resp.status_code == 403, resp.text
    assert "approver_mismatch" in resp.text
    row = await app.state.storage_provider.get_storage(WorkspaceSession).get("r-who")
    assert (row.parked_status, await _replies(app, "r-who")) == ("parked", {})


async def test_a_jobs_approval_takes_one_decision(app, client):
    await _round(app, "r-one", _entry("r-one", 1, "_approval"), _entry("r-one", 2, "_approval"))

    first = await _decide(client, "r-one", _gate_id(1))
    again = await _decide(client, "r-one", _gate_id(1))
    other = await _decide(client, "r-one", _gate_id(1), "rejected")

    assert (first.status_code, again.status_code) == (202, 202), (first.text, again.text)
    assert other.status_code == 409, other.text
    assert "already_decided" in other.text
    ((_leaf, reply),) = (await _replies(app, "r-one")).items()
    assert reply["payload"]["decision"] == "approved"


async def test_a_decision_for_a_gate_a_newer_one_replaced_is_stale(app, client):
    await _round(app, "r-stale", _entry("r-stale", 2, "_approval"))

    resp = await _decide(client, "r-stale", _gate_id(1))

    assert resp.status_code == 409, resp.text
    assert "approval_stale" in resp.text
    assert await _replies(app, "r-stale") == {}
