"""Pause, resume, cancel and steer on one session: what each answers in each state."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator

import httpx
import pytest

from tests._support.mock_llm import Rule
from tests._support.model_profiles import agent_model, seed_llm_provider
from tests._support.session_rows import (
    SessionEnv,
    a_workspace,
    agent_binding,
    ended_session,
    new_session,
    read_session,
    session_env,
    session_url,
)
from tests._support.workspace_rows import created

CONFLICT = "/errors/conflict"


@pytest.fixture(scope="module")
def env(shared_client: httpx.Client, tmp_path_factory: pytest.TempPathFactory) -> Iterator[SessionEnv]:
    with session_env(shared_client, tmp_path_factory.mktemp("signals")) as made:
        yield made


@pytest.fixture
async def session(client: httpx.AsyncClient, env: SessionEnv) -> AsyncIterator[tuple[str, str]]:
    """``(url, id)`` of a session nothing has started, in its own workspace."""
    async with a_workspace(client, env) as workspace_id:
        sid = await new_session(client, workspace_id, agent_binding(env.agent_id))
        yield session_url(workspace_id, sid), sid


@pytest.mark.parametrize("before", [[], ["pause"]], ids=["from-created", "from-paused"])
async def test_cancelling_an_idle_session_ends_it_for_good(
    client: httpx.AsyncClient, session: tuple[str, str], before: list[str],
) -> None:
    url, sid = session
    for verb in before:
        r = await client.post(f"{url}/{verb}")
        assert r.status_code == 204, r.text
        assert (await read_session(client, sid))["status"] == "paused"

    cancel = await client.post(f"{url}/cancel")
    assert cancel.status_code == 200, cancel.text
    body = cancel.json()
    assert (body["id"], body["status"], body["ended_reason"]) == (sid, "ended", "cancelled"), body
    assert body["ended_at"] is not None, body

    for verb in ("resume", "pause", "cancel", "resume"):
        r = await client.post(f"{url}/{verb}")
        assert r.status_code == 409, f"{verb}: {r.text}"
        assert r.json()["type"] == CONFLICT, r.json()
    after = await read_session(client, sid)
    assert (after["status"], after["ended_reason"], after["ended_at"]) == ("ended", "cancelled", body["ended_at"])


@pytest.mark.parametrize("steps, final, reasons", [
    pytest.param([("pause", {204}), ("pause", {204})], {"paused"}, {None}, id="pause-twice"),
    pytest.param([("pause", {204}), ("resume", {200})], None, None, id="pause-resume"),
    pytest.param(
        [("pause", {204}), ("resume", {200}), ("pause", {204, 409})], {"ended", "paused"}, None,
        id="pause-resume-pause",
    ),
    pytest.param(
        [("resume", {200}), ("cancel", {200, 409})], {"ended"}, {"cancelled", "completed", "failed"},
        id="resume-cancel",
    ),
    pytest.param(
        [("pause", {204}), ("resume", {200}), ("cancel", {200, 409})], {"ended"}, {"cancelled", "failed"},
        id="pause-resume-cancel",
    ),
])
async def test_a_sequence_of_signals(
    client: httpx.AsyncClient, session: tuple[str, str], steps: list[tuple[str, set[int]]],
    final: set[str] | None, reasons: set[str | None] | None,
) -> None:
    url, sid = session
    for verb, allowed in steps:
        r = await client.post(f"{url}/{verb}")
        assert r.status_code in allowed, f"{verb}: {r.text}"
        if verb == "resume":
            assert (r.json()["id"], r.json()["status"]) == (sid, "running"), r.json()
    if final is None:
        return
    row = await read_session(client, sid)
    for _ in range(60):
        if row["status"] in final:
            break
        await asyncio.sleep(0.5)
        row = await read_session(client, sid)
    assert row["status"] in final, row
    if reasons is not None:
        assert row["ended_reason"] in reasons, row
    if row["status"] == "ended":
        again = await client.post(f"{url}/resume")
        assert again.status_code == 409, again.text
        assert again.json()["type"] == CONFLICT


@pytest.mark.parametrize("workspace, verb, body", [
    pytest.param(None, "cancel", None, id="cancel"),
    pytest.param(None, "pause", None, id="pause"),
    pytest.param(None, "resume", None, id="resume"),
    pytest.param(None, "steer", {"instruction": "this will not matter"}, id="steer"),
    pytest.param("missing-ws", "resume", None, id="resume-in-a-missing-workspace"),
])
async def test_a_signal_to_a_missing_session_is_404(
    client: httpx.AsyncClient, env: SessionEnv, unique_suffix: str,
    workspace: str | None, verb: str, body: dict | None,
) -> None:
    async with a_workspace(client, env) as workspace_id:
        target = f"{workspace}-{unique_suffix}" if workspace else workspace_id
        r = await client.post(f"{session_url(target, f'missing-sess-{unique_suffix}')}/{verb}", json=body)
    assert r.status_code == 404, r.text
    assert (r.json()["type"], r.json()["status"]) == ("/errors/not-found", 404), r.json()


@pytest.mark.parametrize("instructions", [
    pytest.param(["first instruction", "second instruction", "third instruction"], id="three-in-a-row"),
    pytest.param(["x" * (64 * 1024)], id="64-kib"),
])
async def test_steering_accepts(
    client: httpx.AsyncClient, session: tuple[str, str], instructions: list[str],
) -> None:
    url, sid = session
    for text in instructions:
        r = await client.post(f"{url}/steer", json={"instruction": text})
        assert r.status_code == 200, r.text
        assert r.json()["id"] == sid
    assert (await read_session(client, sid))["id"] == sid


async def test_an_empty_instruction_is_refused_and_the_next_one_lands(
    client: httpx.AsyncClient, session: tuple[str, str],
) -> None:
    url, sid = session
    empty = await client.post(f"{url}/steer", json={"instruction": ""})
    assert empty.status_code == 422, empty.text
    assert empty.json()["type"] == "/errors/validation-error"
    valid = await client.post(f"{url}/steer", json={"instruction": "a valid instruction"})
    assert valid.status_code == 200, valid.text
    assert valid.json()["status"] == "running", valid.json()
    row = await read_session(client, sid)
    assert row["id"] == sid and row["status"] in ("created", "running", "paused", "ended"), row


async def test_steering_a_paused_session_then_resume_and_cancel(
    client: httpx.AsyncClient, session: tuple[str, str],
) -> None:
    url, sid = session
    assert (await client.post(f"{url}/pause")).status_code == 204
    steer = await client.post(f"{url}/steer", json={"instruction": "queued during a pause"})
    assert steer.status_code == 200, steer.text
    assert (await read_session(client, sid))["id"] == sid
    for verb in ("resume", "cancel"):
        r = await client.post(f"{url}/{verb}")
        assert r.status_code == 200, f"{verb}: {r.text}"
    row = await ended_session(client, sid)
    assert (row["status"], row["id"]) == ("ended", sid), row


@pytest.mark.parametrize("before", [[], ["pause"]], ids=["from-created", "from-paused"])
async def test_steering_a_cancelled_session_opens_it_again(
    client: httpx.AsyncClient, session: tuple[str, str], before: list[str],
) -> None:
    url, sid = session
    for verb in before:
        assert (await client.post(f"{url}/{verb}")).status_code == 204
    cancel = await client.post(f"{url}/cancel")
    assert cancel.status_code == 200, cancel.text
    assert (cancel.json()["status"], cancel.json()["ended_reason"]) == ("ended", "cancelled"), cancel.json()

    steer = await client.post(f"{url}/steer", json={"instruction": "after the end"})
    assert steer.status_code == 200, steer.text
    reopened = steer.json()
    assert (reopened["status"], reopened["ended_reason"], reopened["metadata"]["invocation"]) == ("running", None, 2)
    messages = await client.get(f"/v1/sessions/{sid}/messages")
    assert messages.status_code == 200, messages.text
    assert "invocation_divider" in [item["kind"] for item in messages.json()["items"]]
    after = await read_session(client, sid)
    assert after["metadata"]["invocation"] == 2, after
    assert not (after["status"] == "ended" and after["ended_reason"] == "cancelled"), after

    pause = await client.post(f"{url}/pause")
    assert pause.status_code in (204, 409), pause.text
    assert (await read_session(client, sid))["metadata"]["invocation"] == 2


async def test_a_second_resume_leaves_a_running_session(
    client: httpx.AsyncClient, env: SessionEnv, mock_llm, unique_suffix: str,
) -> None:
    registry, mock_url = mock_llm
    scenario = f"slow-resume-{unique_suffix}"
    # Slow enough that the turn is still running at the second resume.
    registry.register(scenario, [Rule(emit_text=" ".join(["word"] * 40), text_chunk_words=1, chunk_delay_s=1.0)])
    provider_id, agent_id = f"llm-{unique_suffix}", f"agent-{unique_suffix}"
    r = await seed_llm_provider(client, {
        "id": provider_id,
        "provider": "openchat",
        "models": [{"name": scenario, "context_length": 32_768}],
        "config": {"url": mock_url},
        "limits": {"max_concurrency": 1},
    })
    assert r.status_code == 201, r.text
    try:
        created(await client.post("/v1/agents", json={
            "id": agent_id, "description": "slow", "model": agent_model(provider_id, scenario), "tools": [],
        }))
        async with a_workspace(client, env) as workspace_id:
            sid = await new_session(client, workspace_id, agent_binding(agent_id))
            url = session_url(workspace_id, sid)
            try:
                for _ in range(2):
                    resume = await client.post(f"{url}/resume")
                    assert resume.status_code == 200, resume.text
                    assert (resume.json()["id"], resume.json()["status"]) == (sid, "running"), resume.json()
            finally:
                await client.post(f"{url}/cancel")
    finally:
        await client.delete(f"/v1/agents/{agent_id}")
        await client.delete(f"/v1/llm_providers/{provider_id}")


async def test_a_pause_ends_the_wait_for_a_failing_model_and_a_resume_answers(
    client: httpx.AsyncClient, env: SessionEnv, mock_llm, unique_suffix: str,
) -> None:
    registry, mock_url = mock_llm
    scenario = f"pause-retry-{unique_suffix}"
    registry.register(scenario, [Rule(emit_status=401, emit_error_message="bad key")])
    provider_id, agent_id = f"llm-{unique_suffix}", f"agent-{unique_suffix}"
    r = await seed_llm_provider(client, {
        "id": provider_id,
        "provider": "openchat",
        "models": [{"name": scenario, "context_length": 32_768}],
        "config": {"url": mock_url},
        "limits": {"max_concurrency": 1, "max_retries": 0, "retry_delay_seconds": 0, "retry_backoff_seconds": 3600},
    })
    assert r.status_code == 201, r.text
    try:
        created(await client.post("/v1/agents", json={
            "id": agent_id, "description": "retrying", "model": agent_model(provider_id, scenario), "tools": [],
        }))
        async with a_workspace(client, env) as workspace_id:
            sid = await new_session(client, workspace_id, agent_binding(agent_id))
            url = session_url(workspace_id, sid)
            assert (await client.post(f"{url}/steer", json={"instruction": "start now"})).status_code == 200
            row = None
            deadline = asyncio.get_running_loop().time() + 30.0
            while True:
                row = await read_session(client, sid)
                if row["agent_phase"] == "retrying" or asyncio.get_running_loop().time() > deadline:
                    break
                await asyncio.sleep(0.5)
            assert row["agent_phase"] == "retrying", row
            pause = await client.post(f"{url}/pause")
            assert pause.status_code == 204, pause.text
            row = None
            deadline = asyncio.get_running_loop().time() + 30.0
            while True:
                row = await read_session(client, sid)
                if row["status"] == "paused" or asyncio.get_running_loop().time() > deadline:
                    break
                await asyncio.sleep(0.5)
            assert row["status"] == "paused", row
            registry.register(scenario, [Rule(emit_text="back again")])
            resume = await client.post(f"{url}/resume")
            assert resume.status_code == 200, resume.text
            answer = ""
            deadline = asyncio.get_running_loop().time() + 30.0
            while True:
                messages = await client.get(f"/v1/sessions/{sid}/messages")
                assert messages.status_code == 200, messages.text
                answer = messages.text
                if "back again" in answer or asyncio.get_running_loop().time() > deadline:
                    break
                await asyncio.sleep(0.5)
            assert "back again" in answer
    finally:
        await client.delete(f"/v1/agents/{agent_id}")
        await client.delete(f"/v1/llm_providers/{provider_id}")
