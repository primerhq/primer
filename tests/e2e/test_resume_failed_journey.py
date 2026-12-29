"""A session fails because its prompt does not fit the model. The cause goes away, a trigger with a ``resume_failed``
subscription fires, and the session does the work it was asked for, with no new message. The LLM is scripted."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_for_records,
    wait_terminal,
)

ASKED = "Count the invoices."
ANSWER = "There are twelve invoices."


@pytest.mark.asyncio
async def test_a_fire_resumes_a_failed_session(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path: Path,
) -> None:
    registry, base_url = mock_llm
    wid = await make_local_workspace(client, suffix=unique_suffix, root=tmp_path)
    scenario = f"resumefailed:{unique_suffix}"
    # The one kind of model error that is not tried again without end: asking again cannot make the prompt fit.
    agent = await make_scripted_agent(
        client, registry, base_url, suffix=f"rsf-{unique_suffix}", scenario=scenario,
        rules=[Rule(emit_status=400, emit_error_message="The prompt is longer than this model's maximum context length.")],
    )
    sid = await start_agent_session(client, workspace_id=wid, agent_id=agent["agent_id"], instructions=ASKED)
    row = await wait_terminal(client, sid)
    assert (row["status"], row["ended_reason"]) == ("ended", "failed"), row

    fire_at = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    r = await client.post("/v1/triggers", json={
        "slug": f"rsf-{unique_suffix}", "name": "Resume what failed", "config": {"kind": "delayed", "fire_at": fire_at},
    })
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    try:
        subscriptions = f"/v1/triggers/{tid}/subscriptions"
        config = {"kind": "resume_failed", "session_id": sid}
        refused = await client.post(subscriptions, json={"config": config, "payload_template": "go on"})
        assert refused.status_code == 422, refused.text
        saved = await client.post(subscriptions, json={"config": config})
        assert saved.status_code == 201, saved.text
        assert saved.json()["config"] == config

        registry.register(scenario, [Rule(when_last_user_contains=ASKED, emit_text=ANSWER)])
        fired = await client.post(f"/v1/triggers/{tid}/fire_now")
        assert fired.status_code in (200, 201, 202), fired.text
        await wait_for_records(client, sid, "assistant_token", (ANSWER,))

        r = await client.get(f"/v1/sessions/{sid}/messages", params={"limit": 500})
        asked = [m for m in r.json()["items"] if m.get("kind") in ("user_input", "steer")]
        assert [m["payload"]["text"] for m in asked] == [ASKED]
    finally:
        await client.delete(f"/v1/triggers/{tid}")
