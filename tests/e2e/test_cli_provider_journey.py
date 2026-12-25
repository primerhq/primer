"""A subprocess-CLI provider's gated tool call parks, is approved, runs for real and its result goes back to the CLI.

The model is the vendor's CLI double. The server must be a HOST process brought up with the FAKE_* exports each
row of ``tests/_support/cli_vendors.py`` names; the test fails at once when they are missing.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import httpx
import pytest

from tests._support.cli_vendors import (
    INSTRUCTION,
    PROBE_CONTENT,
    PROBE_PATH,
    SYSTEM_PROMPT,
    TOOL,
    Antigravity,
    ClaudeCode,
    Codex,
)
from tests._support.e2e_sessions import delete_urls
from tests._support.model_profiles import agent_model, profile_id_for, seed_llm_provider
from tests._support.parks import wait_row
from tests._support.runs import enable_gate, make_local_workspace, start_agent_session, wait_completed
from tests._support.session_records import assistant_answers


@pytest.mark.parametrize("vendor", [Codex, ClaudeCode, Antigravity], ids=["codex", "claude_code", "antigravity"])
async def test_a_cli_providers_gated_call_runs_after_approval(
    client: httpx.AsyncClient, unique_suffix: str, tmp_path: Path, vendor: type,
) -> None:
    cli = vendor()
    for name, value in cli.env.items():
        assert os.environ.get(name) == value, f"export {name}={value} and bring the host-process server up again"
    answer = cli.write_fixtures()
    llm_id, agent_id = f"cli-{cli.slug}-{unique_suffix}", f"cli-ag-{unique_suffix}"

    made = await seed_llm_provider(client, {
        "id": llm_id,
        "provider": cli.provider,
        "config": cli.config(tmp_path),
        "models": [{"name": cli.model, "context_length": cli.context_length}],
        "limits": {"max_concurrency": 1},
    })
    assert made.status_code == 201, made.text
    made = await client.post("/v1/agents", json={
        "id": agent_id,
        "description": "gated CLI tool call",
        "model": agent_model(llm_id, cli.model),
        "tools": [],
        "system_prompt": [SYSTEM_PROMPT],
    })
    assert made.status_code == 201, made.text
    workspace_id = await make_local_workspace(client, suffix=unique_suffix, root=tmp_path)
    restore = await enable_gate(client, "workspace", "write")
    try:
        session_id = await start_agent_session(
            client, workspace_id=workspace_id, agent_id=agent_id, instructions=INSTRUCTION,
        )
        await wait_row(client, session_id, lambda row: row["parked_status"] == "parked", timeout_s=90.0)
        await cli.check_first_step()

        pending = (await client.get(f"/v1/sessions/{session_id}/tool_approval/pending")).json()
        assert (pending["tool_call_id"], pending["tool_name"], pending["approval_type"]) == (
            cli.call_id, TOOL, "required",
        ), pending
        approved = await client.post(
            f"/v1/sessions/{session_id}/tool_approval/respond",
            json={"tool_call_id": cli.call_id, "decision": "approved"},
        )
        assert (approved.status_code, approved.json()) == (202, {"status": "accepted"}), approved.text

        await cli.check_second_step()
        assert (tmp_path / workspace_id / PROBE_PATH).read_text(encoding="utf-8") == PROBE_CONTENT
        done = await wait_completed(client, session_id)
        assert (done["status"], done["parked_status"]) == ("waiting", None), done
        for _ in range(20):  # the message line can trail the session row
            log = await client.get(f"/v1/sessions/{session_id}/messages", params={"limit": 500})
            said = assistant_answers(log.json()["items"])
            if answer in "".join(said):
                break
            await asyncio.sleep(0.5)
        assert answer in "".join(said), said
    finally:
        await restore()
        await delete_urls(client, [
            f"/v1/workspaces/{workspace_id}",
            f"/v1/workspace_templates/tpl-{unique_suffix}",
            f"/v1/workspace_providers/wp-{unique_suffix}",
            f"/v1/agents/{agent_id}",
            f"/v1/model_profiles/{profile_id_for(llm_id, cli.model)}",
            f"/v1/llm_providers/{llm_id}",
        ])
