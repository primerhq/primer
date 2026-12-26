"""Cookbook "Release Conductor": a session asks the operator, then deploys behind a required approval gate. Approved,
it ends ``completed`` with the ``RELEASE`` marker on disk; rejected, nothing is written and a ``ToolApprovalRecord``
says so. ``workspaces__write_workspace_file`` stands in for a deploy MCP tool (the gate is tool-agnostic).
Transcript markers come from ``<ws>/.state/sessions/<sid>/messages.jsonl``: the turn log carries no text."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_completed,
)
from tests._support.smk import smk

pytestmark = [pytest.mark.asyncio]


_DEPLOY_PATH = "RELEASE"
_DEPLOY_CONTENT = "staging v1.4.2"
# The policy keys on the bare pair; pending and ToolApprovalRecord report the namespaced call name.
_DEPLOY_TOOL = "workspaces__write_workspace_file"
# Its presence in the tool result flips the scripted agent from asking to deploying.
_OPERATOR_ANSWER = "staging, v1.4.2"


def _iter_parts(transcript: str, role: str, part_type: str):
    for line in transcript.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("role") != role:
            continue
        for part in obj.get("parts", []):
            if part.get("type") == part_type:
                yield part


def _tool_calls(transcript: str) -> list[dict]:
    return list(_iter_parts(transcript, "assistant", "tool_call"))


def _tool_results(transcript: str) -> list[dict]:
    return list(_iter_parts(transcript, "tool", "tool_result"))


def _call_names(transcript: str) -> list[str]:
    return [(p.get("name") or p.get("tool_name") or "") for p in _tool_calls(transcript)]


async def _make_required_policy(client: httpx.AsyncClient, *, policy_id: str) -> str:
    """A required policy on the deploy tool; a leftover for the pair is cleared first, or a re-run 409s."""
    existing = await client.get("/v1/tool_approval_policies", params={"limit": 200})
    if existing.status_code == 200:
        for it in existing.json().get("items", []):
            if (
                it.get("toolset_id") == "workspaces"
                and it.get("tool_name") == "write_workspace_file"
            ):
                await client.delete(f"/v1/tool_approval_policies/{it['id']}")
    r = await client.post(
        "/v1/tool_approval_policies",
        json={
            "id": policy_id,
            "toolset_id": "workspaces",
            "tool_name": "write_workspace_file",
            "enabled": True,
            "approval": {"type": "required"},
            "timeout_seconds": 600,
        },
    )
    assert r.status_code in (200, 201), r.text
    # Invalidate: the worker caches policies.
    r = await client.post("/v1/tool_approval_policies/invalidate")
    assert r.status_code == 202, r.text
    return policy_id


def _release_conductor_rules(
    *, workspace_id: str, abort_on_reject: bool,
) -> list[Rule]:
    """Rules keyed on the latest tool result: none -> ask_user; rejection -> abort; the operator's reply -> deploy;
    anything else -> report.

    The first match wins, and the rejection echoes the deploy arguments, so its rule comes before the deploy rule,
    which matches on ``"response"`` (the reply envelope), not ``"staging"``. Otherwise a rejected gate redeploys and
    parks forever. The deploy call carries ``workspace_id``: this internal tool gets no workspace injected.
    """
    rules: list[Rule] = [
        Rule(
            when_tool_result=False,
            emit_tool="system__ask_user",
            emit_args={
                "prompt": "Which environment and version should I deploy?"
            },
        ),
    ]
    if abort_on_reject:
        rules.append(
            Rule(
                when_last_tool_result_contains="rejected",
                emit_text="Deploy aborted: the operator denied the release.",
            )
        )
    rules.append(
        Rule(
            # Match the reply's envelope key, which the rejection echo lacks.
            when_last_tool_result_contains='"response"',
            emit_tool="workspaces__write_workspace_file",
            emit_args={
                "workspace_id": workspace_id,
                "path": _DEPLOY_PATH,
                "content": _DEPLOY_CONTENT,
            },
        )
    )
    rules.append(Rule(when_tool_result=True, emit_text="Deploy complete."))
    return rules


async def _wait_parked_on(
    client: httpx.AsyncClient,
    sid: str,
    *,
    tool_name: str,
    timeout_s: float = 30.0,
    interval_s: float = 0.25,
) -> dict:
    """Poll until the session parks on ``tool_name`` and return the row; fail if it ends first."""
    deadline = asyncio.get_event_loop().time() + timeout_s
    last: dict = {}
    while asyncio.get_event_loop().time() < deadline:
        r = await client.get(f"/v1/sessions/{sid}")
        if r.status_code == 200:
            last = r.json()
            if last.get("parked_status") == "parked":
                yielded = (last.get("parked_state") or {}).get("yielded") or {}
                if yielded.get("tool_name") == tool_name:
                    return last
            if last.get("status") == "ended":
                raise AssertionError(
                    f"session {sid} ended before parking on {tool_name!r}: "
                    f"reason={last.get('ended_reason')!r}"
                )
        await asyncio.sleep(interval_s)
    raise AssertionError(
        f"session {sid} never parked on {tool_name!r} within {timeout_s}s; "
        f"last={last!r}"
    )


async def _drive_to_approval_park(
    client: httpx.AsyncClient,
    registry,
    base_url: str,
    *,
    suffix: str,
    tmp_path: Path,
    abort_on_reject: bool,
) -> tuple[str, str, str]:
    """Run to the approval park, answering ask_user on the way; returns (workspace, session, approval call id)."""
    # The rules need the workspace id, so the workspace comes first.
    wid = await make_local_workspace(client, suffix=suffix, root=tmp_path)
    agent = await make_scripted_agent(
        client, registry, base_url, suffix=suffix,
        scenario=f"scripted:{suffix}",
        tools=["system__ask_user", "workspaces__write_workspace_file"],
        system_prompt=[
            "You are a Release Conductor. Confirm the target and version with "
            "ask_user, then deploy by writing the RELEASE marker. Never deploy "
            "without confirming."
        ],
        rules=_release_conductor_rules(
            workspace_id=wid, abort_on_reject=abort_on_reject,
        ),
    )
    sid = await start_agent_session(
        client, workspace_id=wid, agent_id=agent["agent_id"],
        instructions="Deploy the latest build.",
    )

    await _wait_parked_on(client, sid, tool_name="ask_user")
    r = await client.get(f"/v1/sessions/{sid}/ask_user/pending")
    assert r.status_code == 200, r.text
    ask_pending = r.json()
    assert ask_pending["prompt"], ask_pending
    r = await client.post(
        f"/v1/sessions/{sid}/ask_user/respond",
        json={
            "tool_call_id": ask_pending["tool_call_id"],
            "response": _OPERATOR_ANSWER,
        },
    )
    assert r.status_code == 202, r.text

    await _wait_parked_on(client, sid, tool_name="_approval")
    r = await client.get(f"/v1/sessions/{sid}/tool_approval/pending")
    assert r.status_code == 200, r.text
    approval = r.json()
    assert approval["tool_name"] == _DEPLOY_TOOL, approval
    assert approval["approval_type"] == "required", approval
    assert approval["arguments"].get("path") == _DEPLOY_PATH, approval
    return wid, sid, approval["tool_call_id"]


@smk("SMK-COOKBOOK-10")
async def test_release_conductor_ask_user_then_gated_deploy(
    authed_client, mock_llm, unique_suffix, tmp_path,
):
    registry, base_url = mock_llm

    # One required policy on the deploy tool serves both runs.
    policy_id = await _make_required_policy(
        authed_client, policy_id=f"rc-pol-{unique_suffix}",
    )

    # APPROVE: the gated deploy runs.
    wid_a, sid_a, tcid_a = await _drive_to_approval_park(
        authed_client, registry, base_url,
        suffix=f"rc-ok-{unique_suffix}", tmp_path=tmp_path,
        abort_on_reject=False,
    )
    r = await authed_client.post(
        f"/v1/sessions/{sid_a}/tool_approval/respond",
        json={"tool_call_id": tcid_a, "decision": "approved"},
    )
    assert r.status_code == 202, r.text

    # The session rests parked, not ended. wait_completed waits for parked_status None, so the
    # "resumable" moment after the respond is not mistaken for the end.
    final_a = await wait_completed(authed_client, sid_a, timeout_s=60)
    assert final_a.get("session_state") == "parked", final_a
    assert final_a.get("parked_status") is None, final_a

    msgs_a = tmp_path / wid_a / ".state" / "sessions" / sid_a / "messages.jsonl"
    assert msgs_a.exists(), f"no transcript at {msgs_a}"
    transcript_a = msgs_a.read_text(encoding="utf-8")
    names_a = _call_names(transcript_a)
    assert any("ask_user" in n for n in names_a), (
        f"approve path missing ask_user call: {names_a}"
    )
    assert any("write_workspace_file" in n for n in names_a), (
        f"approve path missing deploy call: {names_a}"
    )
    # The RELEASE marker is on disk.
    release_file = tmp_path / wid_a / _DEPLOY_PATH
    assert release_file.exists(), (
        f"approved deploy did not write the RELEASE marker at {release_file}"
    )
    assert release_file.read_text(encoding="utf-8") == _DEPLOY_CONTENT, (
        release_file.read_text(encoding="utf-8")
    )
    # Match the deploy's own {path, size_bytes} result: the ask_user reply would pass a bare "not a rejection".
    deploy_results_a = [
        out
        for out in (str(res.get("output") or "") for res in _tool_results(transcript_a))
        if "size_bytes" in out and _DEPLOY_PATH in out and '"rejected"' not in out
    ]
    assert deploy_results_a, (
        f"approve path recorded no successful deploy tool_result "
        f"({{path, size_bytes}}): {transcript_a!r}"
    )

    # REJECT: the deploy is denied and nothing is written.
    wid_r, sid_r, tcid_r = await _drive_to_approval_park(
        authed_client, registry, base_url,
        suffix=f"rc-no-{unique_suffix}", tmp_path=tmp_path,
        abort_on_reject=True,
    )
    r = await authed_client.post(
        f"/v1/sessions/{sid_r}/tool_approval/respond",
        json={
            "tool_call_id": tcid_r,
            "decision": "rejected",
            "reason": "change freeze window",
        },
    )
    assert r.status_code == 202, r.text

    final_r = await wait_completed(authed_client, sid_r, timeout_s=60)
    assert final_r.get("session_state") == "parked", final_r
    assert final_r.get("parked_status") is None, final_r

    msgs_r = tmp_path / wid_r / ".state" / "sessions" / sid_r / "messages.jsonl"
    assert msgs_r.exists(), f"no transcript at {msgs_r}"
    transcript_r = msgs_r.read_text(encoding="utf-8")
    names_r = _call_names(transcript_r)
    assert any("write_workspace_file" in n for n in names_r), (
        f"reject path: the deploy was never offered: {names_r}"
    )
    # A rejection result, not a success.
    rejection_results = [
        str(res.get("output") or "")
        for res in _tool_results(transcript_r)
        if '"rejected"' in str(res.get("output") or "")
    ]
    assert rejection_results, (
        f"reject path: no rejection tool_result recorded: {transcript_r!r}"
    )
    assert "change freeze window" in rejection_results[0], rejection_results
    # No RELEASE marker for this workspace.
    rejected_release = tmp_path / wid_r / _DEPLOY_PATH
    assert not rejected_release.exists(), (
        f"rejected deploy still wrote the marker at {rejected_release}"
    )

    r = await authed_client.get(
        "/v1/tool_approval/records", params={"status": "rejected", "length": 50},
    )
    assert r.status_code == 200, r.text
    records = r.json().get("items", [])
    ours = [rec for rec in records if rec.get("session_id") == sid_r]
    assert ours, (
        f"no rejected ToolApprovalRecord written for session {sid_r}: "
        f"{records!r}"
    )
    rec = ours[0]
    assert rec["decision"] == "rejected", rec
    assert rec["tool_name"] == _DEPLOY_TOOL, rec
    assert rec.get("reason") == "change freeze window", rec
