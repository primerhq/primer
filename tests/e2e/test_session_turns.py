"""A session's turns against the scripted model: what a finished turn records, and what reaches one that is running."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager

import httpx
import pytest

from tests._support.mock_llm import Rule, ScriptRegistry
from tests._support.runs import (
    make_scripted_agent,
    wait_completed,
    wait_for_status,
    wait_model_request,
    wait_turn_advanced,
)
from tests._support.session_rows import (
    SessionEnv,
    a_workspace,
    agent_binding,
    all_of,
    compare,
    eq,
    new_session,
    read_session,
    session_env,
    session_url,
)

# About 8 s of streaming (60 words, 3 a chunk, 0.4 s apart), so a signal sent once the model is asked lands mid turn.
_SLOW = Rule(emit_text=" ".join(["word"] * 60), text_chunk_words=3, chunk_delay_s=0.4)


@pytest.fixture(scope="module")
def env(shared_client: httpx.Client, tmp_path_factory: pytest.TempPathFactory) -> Iterator[SessionEnv]:
    with session_env(shared_client, tmp_path_factory.mktemp("turns")) as made:
        yield made


@asynccontextmanager
async def _scripted(client: httpx.AsyncClient, mock_llm, *rules: Rule) -> AsyncIterator[tuple[str, str]]:
    """``(agent_id, model)`` of an agent whose model answers by ``rules``."""
    registry, base_url = mock_llm
    tag = uuid.uuid4().hex[:12]
    made = await make_scripted_agent(
        client, registry, base_url, suffix=tag, scenario=f"scripted:turns-{tag}", rules=list(rules),
    )
    try:
        yield made["agent_id"], made["model"]
    finally:
        await client.delete(f"/v1/agents/{made['agent_id']}")
        await client.delete(f"/v1/llm_providers/{made['provider_id']}")


def _calls(registry: ScriptRegistry, model: str) -> list[dict]:
    return [r for r in registry.requests if r.get("model") == model]


async def _commits(client: httpx.AsyncClient, workspace_id: str) -> int:
    r = await client.get(f"/v1/workspaces/{workspace_id}/log")
    assert r.status_code == 200, r.text
    return len(r.json()["commits"])


async def _turn(client: httpx.AsyncClient, session_id: str, *, after: int = 0) -> dict:
    """The row once the turn after turn ``after`` has finished and been counted."""
    await wait_completed(client, session_id)
    return await wait_turn_advanced(client, session_id, min_turn_no=after, timeout_s=30.0)


async def test_a_finished_turn_is_recorded_on_the_session_and_in_the_workspace_log(
    client: httpx.AsyncClient, env: SessionEnv, mock_llm,
) -> None:
    async with _scripted(client, mock_llm, Rule(emit_text="OK")) as (agent_id, _), a_workspace(client, env) as wid:
        sid = await new_session(client, wid, agent_binding(agent_id), initial_instructions="Reply with OK.")
        before = await _commits(client, wid)
        r = await client.post(f"{session_url(wid, sid)}/resume")
        assert r.status_code == 200, r.text

        row = await _turn(client, sid)
        assert (row["status"], row["turn_no"], row["last_turn_error"]) == ("waiting", 1, None), row
        assert row["last_turn_at"] is not None, row
        workers = await client.get("/v1/workers")
        assert row["last_worker_id"] in {w["id"] for w in workers.json()["items"]}, (row, workers.json())
        assert await _commits(client, wid) > before

        for op, bound, found in ((">=", 1, True), ("<=", 0, False)):
            r = await client.post("/v1/sessions/find", json={
                "predicate": all_of(eq("workspace_id", wid), compare(op, "turn_no", bound)),
                "page": {"kind": "offset", "offset": 0, "length": 5},
            })
            assert r.status_code == 200, r.text
            assert (sid in [s["id"] for s in r.json()["items"]]) is found, (op, r.json())


async def test_a_message_sent_before_the_first_turn_reaches_the_model_after_the_opening_one(
    client: httpx.AsyncClient, env: SessionEnv, mock_llm,
) -> None:
    registry, _ = mock_llm
    async with _scripted(client, mock_llm, Rule(emit_text="OK")) as (agent_id, model), a_workspace(client, env) as wid:
        sid = await new_session(client, wid, agent_binding(agent_id), initial_instructions="OPENING-WORDS")
        r = await client.post(f"{session_url(wid, sid)}/steer", json={"instruction": "LATER-WORDS"})
        assert (r.status_code, r.json()["status"]) == (200, "running"), r.text

        row = await _turn(client, sid)
        assert (row["status"], row["turn_no"]) == ("waiting", 1), row
        calls = _calls(registry, model)
        assert len(calls) == 1, calls
        said = " ".join(str(m.get("content")) for m in calls[0]["messages"] if m.get("role") == "user")
        assert 0 <= said.find("OPENING-WORDS") < said.find("LATER-WORDS"), said


async def test_two_pauses_at_once_let_the_running_turn_finish_and_leave_the_session_paused(
    client: httpx.AsyncClient, env: SessionEnv, mock_llm,
) -> None:
    registry, _ = mock_llm
    async with _scripted(client, mock_llm, _SLOW) as (agent_id, model), a_workspace(client, env) as wid:
        sid = await new_session(
            client, wid, agent_binding(agent_id), initial_instructions="go", auto_start=True,
        )
        url = session_url(wid, sid)
        await wait_model_request(registry, model)
        pauses = await asyncio.gather(client.post(f"{url}/pause"), client.post(f"{url}/pause"))
        assert [r.status_code for r in pauses] == [204, 204], [r.text for r in pauses]

        await wait_for_status(client, sid, "paused", timeout_s=60.0)
        row = await wait_turn_advanced(client, sid, timeout_s=30.0)
        assert (row["status"], row["pause_requested"], row["turn_no"]) == ("paused", True, 1), row
        assert len(_calls(registry, model)) == 1

        r = await client.post(f"{url}/resume")
        assert r.status_code == 200, r.text
        assert (r.json()["status"], r.json()["pause_requested"]) == ("running", False), r.json()
        row = await _turn(client, sid, after=1)
        assert (row["status"], row["turn_no"], len(_calls(registry, model))) == ("waiting", 2, 2), row


async def test_a_message_and_a_cancel_at_once_on_a_running_turn_both_land(
    client: httpx.AsyncClient, env: SessionEnv, mock_llm,
) -> None:
    registry, _ = mock_llm
    rules = (Rule(when_last_user_contains="STOP-NOW", emit_text="DONE"), _SLOW)
    async with _scripted(client, mock_llm, *rules) as (agent_id, model), a_workspace(client, env) as wid:
        sid = await new_session(
            client, wid, agent_binding(agent_id), initial_instructions="go", auto_start=True,
        )
        url = session_url(wid, sid)
        await wait_model_request(registry, model)
        answers = await asyncio.gather(
            client.post(f"{url}/steer", json={"instruction": "STOP-NOW"}), client.post(f"{url}/cancel"),
        )
        assert [r.status_code for r in answers] == [200, 200], [r.text for r in answers]

        # Either the cancel ends it, or the message opens it again and its own turn then rests it.
        row = await wait_completed(client, sid)
        assert row["status"] in ("ended", "waiting"), row
        if row["status"] == "ended":
            assert row["ended_reason"] == "cancelled", row


async def test_more_sessions_than_the_worker_pool_holds_all_finish_their_turn(
    client: httpx.AsyncClient, env: SessionEnv, mock_llm,
) -> None:
    registry, _ = mock_llm
    rule = Rule(emit_text=" ".join(["word"] * 12), text_chunk_words=3, chunk_delay_s=0.5)
    async with _scripted(client, mock_llm, rule) as (agent_id, model), a_workspace(client, env) as wid:
        # Six in one workspace, on the bring-up's pool of four.
        sids = [
            await new_session(client, wid, agent_binding(agent_id), initial_instructions="go") for _ in range(6)
        ]
        resumes = await asyncio.gather(*[client.post(f"{session_url(wid, sid)}/resume") for sid in sids])
        assert [r.status_code for r in resumes] == [200] * 6, [r.text for r in resumes]

        load: list[tuple[int, int]] = []
        deadline = asyncio.get_running_loop().time() + 120.0
        while True:
            pool = (await client.get("/v1/health")).json()["worker_pool"]
            load.append((pool["in_flight"], pool["capacity"]))
            rows = [await read_session(client, sid) for sid in sids]
            done = all((r["session_state"], r["turn_no"]) == ("parked", 1) for r in rows)
            if done or asyncio.get_running_loop().time() > deadline:
                break
            await asyncio.sleep(0.5)

        assert [(r["status"], r["turn_no"]) for r in rows] == [("waiting", 1)] * 6, rows
        assert len(_calls(registry, model)) == 6
        assert all(in_flight <= capacity for in_flight, capacity in load), load
