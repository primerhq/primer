"""E2E: the ``?worker_id`` filter of ``GET /v1/sessions``.

A worker id nothing uses must give no sessions: an ignored filter would return the unfiltered set. The session is never
started, so no worker claims it, whatever workers are registered during the run.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import httpx

from tests._support.session_rows import a_workspace, agent_binding, new_session, session_env
from tests._support.smk import smk


@smk("SMK-AGT-05", status="partial")
async def test_filtering_by_an_unused_worker_id_returns_nothing(
    client: httpx.AsyncClient, shared_client: httpx.Client, tmp_path: Path,
) -> None:
    with session_env(shared_client, tmp_path) as env:
        async with a_workspace(client, env) as workspace_id:
            await new_session(client, workspace_id, agent_binding(env.agent_id))
            r = await client.get(
                "/v1/sessions", params={"worker_id": f"wkr_{uuid.uuid4().hex}", "limit": 50, "offset": 0},
            )
            assert r.status_code == 200, r.text
            assert r.json()["items"] == []
