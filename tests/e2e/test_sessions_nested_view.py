"""The session as its workspace serves it, beside ``GET /v1/sessions/{id}``."""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest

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


@pytest.fixture(scope="module")
def env(shared_client: httpx.Client, tmp_path_factory: pytest.TempPathFactory) -> Iterator[SessionEnv]:
    with session_env(shared_client, tmp_path_factory.mktemp("views")) as made:
        yield made


STEER = ("steer", {"instruction": "steer before cancel"})


@pytest.mark.parametrize("steps, status, reasons", [
    pytest.param([("pause", None)], "paused", None, id="paused"),
    pytest.param([("cancel", None)], "ended", ("cancelled",), id="cancelled"),
    pytest.param([STEER, ("cancel", None)], "ended", ("cancelled", "failed"), id="steered-then-cancelled"),
    pytest.param(
        [("pause", None), ("resume", None), ("cancel", None)], "ended", ("cancelled", "failed"),
        id="paused-resumed-cancelled",
    ),
])
async def test_both_views_agree(
    client: httpx.AsyncClient, env: SessionEnv, steps: list[tuple[str, dict | None]], status: str,
    reasons: tuple[str, ...] | None,
) -> None:
    async with a_workspace(client, env) as workspace_id:
        sid = await new_session(client, workspace_id, agent_binding(env.agent_id))
        url = session_url(workspace_id, sid)
        for verb, body in steps:
            r = await client.post(f"{url}/{verb}", json=body)
            assert r.status_code == (204 if verb == "pause" else 200), f"{verb}: {r.text}"

        if reasons is None:
            top = await read_session(client, sid)
            assert top["pause_requested"] is False, top
        else:
            top = await ended_session(client, sid)
            assert top["ended_reason"] in reasons, top
            assert top["ended_at"] is not None, top
        assert top["status"] == status, top
        # Read more than once: a later read must not fall back to the slot's own state.
        for _ in range(5):
            nested = await client.get(url)
            assert nested.status_code == 200, nested.text
            assert (nested.json()["status"], nested.json()["info"]["session_id"]) == (status, sid), nested.json()
