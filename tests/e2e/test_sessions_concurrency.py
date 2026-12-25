"""Two or three signals to one session at once: only allowed answers, and the session settles."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import httpx
import pytest

from tests._support.session_rows import (
    SessionEnv,
    a_graph,
    a_workspace,
    agent_binding,
    ended_session,
    graph_binding,
    new_session,
    read_session,
    session_env,
    session_url,
)


@pytest.fixture(scope="module")
def env(shared_client: httpx.Client, tmp_path_factory: pytest.TempPathFactory) -> Iterator[SessionEnv]:
    with session_env(shared_client, tmp_path_factory.mktemp("races")) as made:
        yield made


async def _at_once(client: httpx.AsyncClient, url: str, verbs: tuple[str, ...]) -> list[httpx.Response]:
    return await asyncio.gather(*[client.post(f"{url}/{verb}") for verb in verbs])


def _assert_allowed(verbs: tuple[str, ...], allowed: tuple[set[int], ...], answers: list[httpx.Response]) -> None:
    for verb, codes, r in zip(verbs, allowed, answers, strict=True):
        assert r.status_code in codes, f"{verb}: {r.status_code} {r.text}"
        if r.status_code == 409:
            assert r.json()["type"] == "/errors/conflict", r.json()


@pytest.mark.parametrize("verbs, allowed, ends_cancelled", [
    pytest.param(("pause", "cancel"), ({204, 409}, {200}), True, id="pause-and-cancel"),
    pytest.param(("cancel", "cancel", "cancel"), ({200, 409},) * 3, True, id="three-cancels"),
    pytest.param(("resume", "resume"), ({200}, {200}), False, id="two-resumes"),
    pytest.param(("resume", "pause"), ({200}, {204, 409}), False, id="resume-and-pause"),
])
async def test_signals_at_once(
    client: httpx.AsyncClient, env: SessionEnv, verbs: tuple[str, ...], allowed: tuple[set[int], ...],
    ends_cancelled: bool,
) -> None:
    async with a_workspace(client, env) as workspace_id:
        sid = await new_session(client, workspace_id, agent_binding(env.agent_id))
        url = session_url(workspace_id, sid)
        try:
            answers = await _at_once(client, url, verbs)
            _assert_allowed(verbs, allowed, answers)
            if ends_cancelled:
                assert 200 in [r.status_code for r in answers], [r.text for r in answers]
                row = await read_session(client, sid)
                assert (row["status"], row["ended_reason"]) == ("ended", "cancelled"), row
            else:
                for verb, r in zip(verbs, answers, strict=True):
                    if verb == "resume":
                        assert r.json()["id"] == sid, r.json()
                assert (await read_session(client, sid))["id"] == sid
        finally:
            await client.post(f"{url}/cancel")


async def test_resume_and_cancel_at_once_on_a_graph_session(client: httpx.AsyncClient, env: SessionEnv) -> None:
    async with a_graph(client, env.agent_id) as graph_id, a_workspace(client, env) as workspace_id:
        sid = await new_session(client, workspace_id, graph_binding(graph_id))
        url = session_url(workspace_id, sid)
        verbs = ("resume", "cancel")
        try:
            _assert_allowed(verbs, ({200, 409}, {200, 409}), await _at_once(client, url, verbs))
            row = await ended_session(client, sid)
            assert row["status"] == "ended", row
            assert row["ended_reason"] in ("completed", "cancelled"), row
            assert row["ended_at"] is not None, row
        finally:
            await client.post(f"{url}/cancel")
