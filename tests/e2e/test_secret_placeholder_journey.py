"""End-to-end: a write-only secret resolves into a run and comes back as its placeholder (task 1.3).

A secret created through REST is named in the command of the ``workspace__exec`` a scripted agent runs in a local
workspace session. The platform resolves ``${secret:NAME}`` in the dispatched arguments, so the value reaches the
shell; what the run reports is the placeholder, not the value: the transcript keeps what the model wrote (the
placeholder in the tool call) and the exec's output comes back with the value written back to the placeholder. No
transcript record holds the plaintext. The REST read back confirms the served shape: the mask and the fingerprint,
never the value, and the resolution moved the row's ``last_used_at``.

Deterministic: the scripted mock LLM (rules) is the model, the backend is local, and the only tool the agent ever
calls is the workspace-injected ``workspace__exec``.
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
        # 1. The secret through REST: sealed on the write, served as the mask and the fingerprint.
        r = await authed_client.post(
            "/v1/secrets",
            json={"name": name, "description": "secrets journey", "value": value},
        )
        assert r.status_code == 201, r.text
        row = r.json()
        assert row["value"] == "***" and row["fingerprint"] == fingerprint_of(value), row
        secret_id = row["id"]

        # 2. The scripted agent: its only tool call is the exec whose command names the secret.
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

        # 3. A local workspace, one session.
        wid = await make_local_workspace(authed_client, suffix=f"sec-{suffix}", root=tmp_path)
        sid = await start_agent_session(
            authed_client, workspace_id=wid, agent_id=agent["agent_id"],
            instructions="echo the secret",
        )
        final = await wait_completed(authed_client, sid, timeout_s=90.0)
        assert final.get("session_state") == "parked", f"the session did not complete cleanly: {final}"

        # 4. The transcript: the exec's tool RESULT carries the placeholder (the echoed
        #    value written back to it) and is not an error - the call the model wrote also
        #    carries the placeholder, so checking the blob alone cannot tell a failed
        #    resolution (whose placeholder came back as a forbidden tool error) from a
        #    successful one. The plaintext never is in the blob.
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

        # 5. The REST read back: the served shape is the mask and the fingerprint, and the
        #    resolution moved the stamp.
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
