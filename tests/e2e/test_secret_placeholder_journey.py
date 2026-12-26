"""A write-only secret resolves into a run and comes back as its placeholder.

A scripted agent's ``workspace__exec`` command names ``${secret:NAME}``. The shell gets the value, but the transcript
and the exec output hold only the placeholder, and REST serves the mask and fingerprint.
"""

from __future__ import annotations

import json

import pytest

from primer.model.secret import fingerprint_of
from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_completed,
)


@pytest.mark.asyncio
async def test_a_secret_resolves_into_the_run_and_comes_back_as_the_placeholder(
    authed_client, mock_llm, unique_suffix, tmp_path,
) -> None:
    registry, base_url = mock_llm
    suffix = unique_suffix
    name = f"e2e_secret_{suffix}"
    value = f"e2e-secret-value-{suffix}"
    placeholder = "${secret:" + name + "}"
    secret_id: str | None = None
    agent: dict | None = None
    wid: str | None = None
    try:
        # A secret made over REST is sealed on write and served as the mask and fingerprint.
        r = await authed_client.post(
            "/v1/secrets",
            json={"name": name, "description": "secrets journey", "value": value},
        )
        assert r.status_code == 201, r.text
        row = r.json()
        assert row["value"] == "***" and row["fingerprint"] == fingerprint_of(value), row
        secret_id = row["id"]

        # The agent's only call is the exec that names the secret.
        agent = await make_scripted_agent(
            authed_client, registry, base_url,
            suffix=f"sec-{suffix}",
            scenario=f"scripted:secret-echo-{suffix}",
            rules=[
                Rule(
                    when_tool_result=False,
                    emit_tool="workspace__exec",
                    emit_args={"command": f"echo {placeholder}", "description": "echo the resolved secret"},
                ),
                Rule(when_tool_result=True, emit_text="done"),
            ],
        )

        wid = await make_local_workspace(authed_client, suffix=f"sec-{suffix}", root=tmp_path)
        sid = await start_agent_session(
            authed_client, workspace_id=wid, agent_id=agent["agent_id"],
            instructions="echo the secret",
        )
        final = await wait_completed(authed_client, sid, timeout_s=90.0)
        assert final.get("session_state") == "parked", f"the session did not complete cleanly: {final}"

        # The exec result must carry the placeholder and not be an error: a failed resolution also shows the
        # placeholder.
        log = await authed_client.get(f"/v1/sessions/{sid}/messages", params={"limit": 500})
        assert log.status_code == 200, log.text
        items = log.json()["items"]
        blob = json.dumps(items)
        assert value not in blob, "no transcript record holds the plaintext"
        results = [m for m in items if m.get("kind") == "tool_result"]
        assert results, "the exec wrote a tool result to the transcript"
        payload = results[0].get("payload", {})
        output = json.dumps(payload.get("output"))
        assert placeholder in output, (
            "the exec's tool result carries the placeholder the value was written back to"
        )
        assert payload.get("error") in (None, False), f"the exec failed: {payload}"
        assert "forbidden" not in output and "not available to this run" not in output, (
            "the placeholder did not resolve; the exec's result is a refusal"
        )

        # The read serves the mask and fingerprint, and the resolution moved ``last_used_at``.
        r = await authed_client.get(f"/v1/secrets/{secret_id}")
        assert r.status_code == 200, r.text
        row = r.json()
        assert row["value"] == "***" and row["fingerprint"] == fingerprint_of(value), row
        assert row["last_used_at"], "the resolution moved last_used_at"
    finally:
        if wid is not None:
            await authed_client.delete(f"/v1/workspaces/{wid}")
        if agent is not None:
            await authed_client.delete(f"/v1/agents/{agent['agent_id']}")
            await authed_client.delete(f"/v1/llm_providers/{agent['provider_id']}")
        if secret_id is not None:
            r = await authed_client.delete(f"/v1/secrets/{secret_id}")
            assert r.status_code == 204, r.text
