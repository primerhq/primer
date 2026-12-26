"""An external MCP client drives a session over ``/v1/mcp``: it creates one, reads the transcript and cancels a run.

It never drives the session through the REST API. It shows that the exposure allowlist limits the catalogue, that a
finished turn is readable over MCP and that cancel ends a session. The LLM is scripted; the transport, the gate and the
session tools are real.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    wait_completed,
)
from tests._support.smk import smk

pytestmark = pytest.mark.asyncio


# What a client needs to drive a session; all four pass the exposability floor (``primer/mcp/safety.py``).
_ALLOWLIST = [
    "workspaces__create_workspace_session",
    "workspaces__cancel_workspace_session",
    "workspaces__get_workspace_session",
    "workspaces__read_workspace_session_messages",
]

# Not in the allowlist: its absence from the catalogue proves the gate.
_FORBIDDEN = "workspaces__delete_workspace"


def _result_text(call_result) -> str:
    """Concatenate the text content blocks of an MCP CallToolResult."""
    parts: list[str] = []
    for blk in call_result.content:
        text = getattr(blk, "text", None)
        if text:
            parts.append(text)
    return "\n".join(parts)


async def _meta_call(session, scoped_id: str, arguments: dict):
    """Call one catalogue target through ``call_tool``."""
    outer = await session.call_tool(
        "call_tool",
        arguments={"scoped_id": scoped_id, "arguments": arguments},
    )
    if outer.is_error:
        return outer
    envelope = json.loads(_result_text(outer))
    return SimpleNamespace(
        is_error=not envelope.get("ok", False),
        content=[SimpleNamespace(text=envelope.get("output") or envelope.get("error", ""))],
    )


@smk("SMK-COOKBOOK-16")
async def test_mcp_service_drives_a_session_end_to_end(
    authed_client, mock_llm, unique_suffix, tmp_path,
):
    from contextlib import asynccontextmanager

    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    @asynccontextmanager
    async def _http_mcp_streams(url: str, *, headers: dict[str, str]):
        """mcp 2 takes headers through an injected httpx client; this keeps the url and headers call shape below."""
        async with create_mcp_http_client(headers=headers) as http_client:
            async with streamable_http_client(
                url, http_client=http_client,
            ) as streams:
                yield streams

    registry, base_url = mock_llm

    # No tools and one text turn, so the session always completes.
    agent = await make_scripted_agent(
        authed_client, registry, base_url,
        suffix=f"mcpsvc-{unique_suffix}",
        scenario=f"scripted:mcp-service-{unique_suffix}",
        system_prompt=["Reply with exactly: PONG"],
        rules=[Rule(when_tool_result=False, emit_text="PONG")],
    )
    wid = await make_local_workspace(
        authed_client, suffix=f"mcpsvc-{unique_suffix}", root=tmp_path,
    )

    # The PUT re-runs the exposability floor. A fresh exposure row defaults to rbac, so turn the allowlist gate on.
    enable = await authed_client.put(
        "/v1/mcp_exposure",
        json={"enabled": True, "mode": "allowlist", "allowed_tools": _ALLOWLIST},
    )
    assert enable.status_code in (200, 204), enable.text

    # The auth gate gives a cookie session full authority, so no bearer scope is needed.
    cookie_header = "; ".join(
        f"{c.name}={c.value}" for c in authed_client.cookies.jar
    )
    base = str(authed_client.base_url).rstrip("/")
    mcp_url = f"{base}/v1/mcp/"
    headers = {"Cookie": cookie_header}

    try:
        async with _http_mcp_streams(mcp_url, headers=headers) as (
            read, write,
        ):
            async with ClientSession(read, write) as sess:
                await sess.initialize()

                # The protocol lists only the fixed meta-tools; the catalogue applies the saved allowlist.
                listed = await sess.list_tools()
                names = {t.name for t in listed.tools}
                assert names == {"list_tools", "find_tools", "call_tool"}
                catalogue_result = await sess.call_tool(
                    "list_tools", arguments={"limit": 100},
                )
                assert not catalogue_result.is_error, _result_text(catalogue_result)
                catalogue = json.loads(_result_text(catalogue_result))
                catalogue_ids = {item["scoped_id"] for item in catalogue["items"]}
                assert catalogue_ids == set(_ALLOWLIST)
                assert _FORBIDDEN not in catalogue_ids

                created = await _meta_call(
                    sess,
                    "workspaces__create_workspace_session",
                    {
                        "workspace_id": wid,
                        "binding": {"kind": "agent", "agent_id": agent["agent_id"]},
                        "initial_instructions": "Reply with exactly: PONG",
                        "auto_start": True,
                    },
                )
                assert not created.is_error, _result_text(created)
                sid = json.loads(_result_text(created))["id"]
                assert sid

                # A clean stop rests the session parked, and the on-disk mirror behind get_workspace_session still reads
                # running, so poll the transcript. Read it with the session tool: raw .state reads are admin only.
                content = ""
                for _ in range(120):
                    read_res = await _meta_call(
                        sess,
                        "workspaces__read_workspace_session_messages",
                        {"workspace_id": wid, "session_id": sid},
                    )
                    if not read_res.is_error:
                        # The instruction says PONG too, so only the agent's own records count.
                        content = json.dumps([
                            rec for rec in json.loads(_result_text(read_res))["items"]
                            if rec.get("kind") != "user_input"
                        ])
                        if "PONG" in content:
                            break
                    await asyncio.sleep(0.5)
                assert "PONG" in content, (
                    "MCP-created session never produced its reply in the "
                    "transcript (get_workspace_session's on-disk mirror "
                    "does not reflect a clean-stop rest, see 01a0518a; the "
                    "transcript is the reliable cross-process signal)"
                )

                # The REST row does see the parked rest. Poll it: the transcript and the row are not written in a fixed
                # order.
                rest = await wait_completed(authed_client, sid, timeout_s=30.0)
                assert rest.get("session_state") == "parked", rest

                created2 = await _meta_call(
                    sess,
                    "workspaces__create_workspace_session",
                    {
                        "workspace_id": wid,
                        "binding": {
                            "kind": "agent", "agent_id": agent["agent_id"],
                        },
                        "initial_instructions": "Reply with exactly: PONG",
                        "auto_start": True,
                    },
                )
                assert not created2.is_error, _result_text(created2)
                sid2 = json.loads(_result_text(created2))["id"]

                cancelled = await _meta_call(
                    sess,
                    "workspaces__cancel_workspace_session",
                    {"workspace_id": wid, "session_id": sid2},
                )
                assert not cancelled.is_error, _result_text(cancelled)

                # An explicit cancel ends the row whether or not the turn had finished.
                term = None
                for _ in range(120):
                    got = await _meta_call(
                        sess,
                        "workspaces__get_workspace_session",
                        {"workspace_id": wid, "session_id": sid2},
                    )
                    body = json.loads(_result_text(got))
                    info = body.get("info", {})
                    if body.get("status") == "ended" or info.get("status") == "ended":
                        term = body
                        break
                    await asyncio.sleep(0.5)
                assert term is not None, "cancelled session never reached ended"
                assert term["info"]["ended_reason"] in ("cancelled", "completed"), term
    finally:
        await authed_client.put(
            "/v1/mcp_exposure", json={"enabled": False, "allowed_tools": []},
        )
        await authed_client.delete(f"/v1/workspaces/{wid}")
        await authed_client.delete(f"/v1/agents/{agent['agent_id']}")
        await authed_client.delete(f"/v1/llm_providers/{agent['provider_id']}")
