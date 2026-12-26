"""Cookbook "Tiered Help Desk": a front-line agent hands a conversation to a specialist with ``switch_to_agent``. The
specialist inherits the history. The switch is QUEUED and applied at the turn boundary (mid-turn it would hand the
front line's tool results to the specialist); the session keeps its id and transcript, with a bumped ``binding_epoch``
and an agent marker."""

from __future__ import annotations

import json
from pathlib import Path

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

_QUESTION = "I was charged twice for my subscription last month"
_HANDOFF_PROMPT = "Customer reports a duplicate subscription charge."


def _messages(root: Path, wid: str, sid: str) -> list[dict]:
    """The on-disk transcript; turn_log has no text."""
    path = root / wid / ".state" / "sessions" / sid / "messages.jsonl"
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


@smk("SMK-COOKBOOK-13")
async def test_front_line_hands_off_to_the_specialist(
    authed_client, mock_llm, unique_suffix, tmp_path,
):
    """The front line hands the conversation to a billing specialist, which must exist for the switch."""
    registry, base_url = mock_llm
    sfx = unique_suffix
    cleanup: list[str] = []
    try:
        # The specialist exists before the handoff names it.
        spec = await make_scripted_agent(
            authed_client, registry, base_url,
            suffix=f"spec{sfx}", scenario=f"scripted:desk-spec-{sfx}",
            rules=[Rule(emit_text="I have refunded the duplicate charge.")],
            system_prompt=["You are a billing specialist."],
        )
        cleanup.append(f"/v1/agents/{spec['agent_id']}")

        front = await make_scripted_agent(
            authed_client, registry, base_url,
            suffix=f"fl{sfx}", scenario=f"scripted:desk-fl-{sfx}",
            rules=[
                # Not the front line's job. when_tool_result=False: the last user message never changes in the turn,
                # so an unscoped rule would match every call and loop until the context budget fails it.
                Rule(
                    when_last_user_contains="charged twice",
                    when_tool_result=False,
                    emit_tool="system__switch_to_agent",
                    emit_args={
                        "agent_id": spec["agent_id"],
                        "prompt": _HANDOFF_PROMPT,
                    },
                ),
                Rule(when_tool_result=True, emit_text="Handing you over."),
            ],
            tools=["system__switch_to_agent"],
            system_prompt=["You are a front-line support agent."],
        )
        cleanup.append(f"/v1/agents/{front['agent_id']}")

        wid = await make_local_workspace(
            authed_client, suffix=f"desk{sfx}", root=tmp_path,
        )
        cleanup.append(f"/v1/workspaces/{wid}")

        sid = await start_agent_session(
            authed_client, workspace_id=wid,
            agent_id=front["agent_id"], instructions=_QUESTION,
        )
        await wait_completed(authed_client, sid)

        row = (await authed_client.get(f"/v1/sessions/{sid}")).json()

        # 1. The switch applied at the turn boundary: nothing is left queued.
        assert row["binding"]["agent_id"] == spec["agent_id"], (
            "the session should be bound to the specialist after the handoff"
        )
        assert not row.get("pending_binding_switch"), (
            "the queued switch should have been applied at the checkpoint"
        )

        # 2. The same session, with the switch recorded.
        assert row["id"] == sid
        assert row["binding_epoch"] >= 1, (
            "a handoff must bump the epoch so in-flight work is fenced"
        )

        records = _messages(tmp_path, wid, sid)
        markers = [r for r in records if r.get("kind") == "agent_marker"]
        assert markers, "the handoff left no agent marker in the transcript"
        payload = markers[-1]["payload"]
        assert payload["to_binding"]["agent_id"] == spec["agent_id"]
        assert payload["from_binding"]["agent_id"] == front["agent_id"]
        assert payload["actor"] == "agent", (
            "the AGENT decided this handoff, not an operator"
        )

        # 3. The customer's question is still in the specialist's history.
        text = json.dumps(records)
        assert _QUESTION in text, (
            "the transcript lost the customer's question across the handoff"
        )
    finally:
        for url in reversed(cleanup):
            await authed_client.delete(url)


@smk("SMK-COOKBOOK-13")
async def test_handoff_to_an_unknown_specialist_is_refused(
    authed_client, mock_llm, unique_suffix, tmp_path,
):
    """A typo in the target id is a tool error the agent sees, not a session bound to nothing."""
    registry, base_url = mock_llm
    sfx = unique_suffix
    cleanup: list[str] = []
    try:
        front = await make_scripted_agent(
            authed_client, registry, base_url,
            suffix=f"bad{sfx}", scenario=f"scripted:desk-bad-{sfx}",
            rules=[
                # Scoped to before the tool result, or the turn loops.
                Rule(
                    when_last_user_contains="charged twice",
                    when_tool_result=False,
                    emit_tool="system__switch_to_agent",
                    emit_args={
                        "agent_id": f"no-such-agent-{sfx}",
                        "prompt": _HANDOFF_PROMPT,
                    },
                ),
                Rule(when_tool_result=True, emit_text="I could not hand off."),
            ],
            tools=["system__switch_to_agent"],
            system_prompt=["You are a front-line support agent."],
        )
        cleanup.append(f"/v1/agents/{front['agent_id']}")

        wid = await make_local_workspace(
            authed_client, suffix=f"deskbad{sfx}", root=tmp_path,
        )
        cleanup.append(f"/v1/workspaces/{wid}")

        sid = await start_agent_session(
            authed_client, workspace_id=wid,
            agent_id=front["agent_id"], instructions=_QUESTION,
        )
        await wait_completed(authed_client, sid)

        row = (await authed_client.get(f"/v1/sessions/{sid}")).json()
        assert row["binding"]["agent_id"] == front["agent_id"], (
            "a refused handoff must leave the binding where it was"
        )
        assert not row.get("pending_binding_switch")

        text = json.dumps(_messages(tmp_path, wid, sid))
        assert "does not exist" in text, (
            "the agent was not told why the handoff failed"
        )
    finally:
        for url in reversed(cleanup):
            await authed_client.delete(url)
