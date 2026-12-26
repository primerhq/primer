"""Cookbook "scheduled stock monitor": a scheduled trigger's fresh agent session must actually RUN to its end, with a
transcript, not be flipped to ``ended`` without one. Material news calls ``misc__inform_user`` once; no channel is
bound (``delivered_to: 0``), so the recorded call is what is checked. No network: the search is in the instruction."""
from __future__ import annotations

import asyncio
import json

import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    wait_terminal,
)
from tests._support.smk import smk
from tests._support.e2e_sessions import dispatched_session_id as _dispatched_session_id

pytestmark = [pytest.mark.asyncio]


_ALERT_MESSAGE = (
    "ALERT NVDA: regulator opened an antitrust probe into its data-center "
    "GPU sales -- likely to move the stock."
)


async def _create_scheduled_trigger(client, *, slug: str) -> dict:
    """Scheduled far in the future: only fire_now drives it."""
    r = await client.post(
        "/v1/triggers",
        json={
            "slug": slug,
            "name": f"E2E stock monitor {slug}",
            "config": {
                "kind": "scheduled",
                "cron": "0 0 1 1 *",  # 00:00 on Jan 1 -- effectively never
                "timezone": "UTC",
                "catchup": "none",
            },
            "enabled": True,
        },
    )
    assert r.status_code in (200, 201), r.text
    return r.json()


async def _create_agent_fresh_sub(
    client, *, trigger_id: str, agent_id: str, workspace_id: str, payload: str,
) -> dict:
    r = await client.post(
        f"/v1/triggers/{trigger_id}/subscriptions",
        json={
            "config": {
                "kind": "agent_fresh_session",
                "agent_id": agent_id,
                "workspace_id": workspace_id,
            },
            "payload_template": payload,
        },
    )
    assert r.status_code in (200, 201), r.text
    return r.json()


def _tool_calls(transcript: str) -> list[dict]:
    """Every assistant tool_call in the transcript."""
    calls: list[dict] = []
    for line in transcript.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("role") != "assistant":
            continue
        for part in obj.get("parts", []):
            if part.get("type") == "tool_call":
                calls.append(part)
    return calls


def _inform_user_messages(transcript: str) -> list[str]:
    """The ``message`` of every misc__inform_user call."""
    out: list[str] = []
    for part in _tool_calls(transcript):
        name = part.get("tool_name") or part.get("name") or ""
        if "inform_user" not in name:
            continue
        args = part.get("args") or part.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {}
        if isinstance(args, dict) and "message" in args:
            out.append(str(args["message"]))
    return out


async def _fire_and_wait(
    client, trigger_id: str, workspace_id: str, tmp_path,
) -> tuple[dict, str]:
    """fire_now, resolve the session, poll to its end; returns (row, transcript)."""
    r = await client.post(f"/v1/triggers/{trigger_id}/fire_now", json={})
    assert r.status_code == 200, r.text
    fire = r.json()
    assert not fire.get("skipped"), fire
    sid = _dispatched_session_id(fire)
    assert sid is not None, f"fire_now did not dispatch a session: {fire}"

    final = await wait_terminal(client, sid, timeout_s=120)
    # A trigger-fired session must run and leave a transcript.
    assert final.get("status") == "ended", final
    assert final.get("ended_reason") == "completed", (
        f"trigger-fired session did not run to completion (the slot-allocation "
        f"regression guard): {final}"
    )

    msgs = tmp_path / workspace_id / ".state" / "sessions" / sid / "messages.jsonl"
    assert msgs.exists(), (
        f"trigger-fired session wrote no on-disk transcript at {msgs} -- the "
        f"on-disk slot was not allocated (the bug this fix addresses)"
    )
    return final, msgs.read_text(encoding="utf-8")


@smk("SMK-COOKBOOK-04")
async def test_monitor_alerts_on_material_news(
    authed_client, mock_llm, unique_suffix, tmp_path,
):
    """Material news: the fired session runs and records an inform_user alert."""
    registry, base_url = mock_llm
    sfx = f"stk-mat-{unique_suffix}"
    cleanup: list[str] = []
    try:
        # No tool result -> alert; after it -> a closing line.
        agent = await make_scripted_agent(
            authed_client, registry, base_url, suffix=sfx,
            scenario=f"scripted:{sfx}",
            tools=["misc__inform_user"],
            system_prompt=[
                "You monitor stock news. Judge whether the news in your input "
                "is materially impactful. If material, call inform_user ONCE "
                "with a one-line alert; otherwise do not call it. Then stop."
            ],
            rules=[
                Rule(
                    when_tool_result=False,
                    emit_tool="misc__inform_user",
                    emit_args={"message": _ALERT_MESSAGE},
                ),
                Rule(when_tool_result=True, emit_text="Alert sent. Done."),
            ],
        )
        wid = await make_local_workspace(authed_client, suffix=sfx, root=tmp_path)

        trigger = await _create_scheduled_trigger(
            authed_client, slug=f"e2e-stk-mat-{unique_suffix}",
        )
        cleanup.append(f"/v1/triggers/{trigger['id']}")
        await _create_agent_fresh_sub(
            authed_client, trigger_id=trigger["id"], agent_id=agent["agent_id"],
            workspace_id=wid,
            payload=(
                "Check these tickers for material news and alert if material: "
                "NVDA. News: a regulator opened an antitrust probe into NVDA's "
                "data-center GPU sales."
            ),
        )

        _final, transcript = await _fire_and_wait(
            authed_client, trigger["id"], wid, tmp_path,
        )

        # The alert was recorded.
        msgs = _inform_user_messages(transcript)
        assert msgs, (
            f"material path did not record a misc__inform_user tool_call: "
            f"{transcript!r}"
        )
        assert _ALERT_MESSAGE in msgs, (
            f"inform_user alert message not found in transcript calls: {msgs!r}"
        )
    finally:
        for url in reversed(cleanup):
            await authed_client.delete(url)


@smk("SMK-COOKBOOK-04")
async def test_monitor_silent_on_no_news(
    authed_client, mock_llm, unique_suffix, tmp_path,
):
    """No material news: the session still runs, with no inform_user call."""
    registry, base_url = mock_llm
    sfx = f"stk-sil-{unique_suffix}"
    cleanup: list[str] = []
    try:
        # Plain text, no tool call.
        agent = await make_scripted_agent(
            authed_client, registry, base_url, suffix=sfx,
            scenario=f"scripted:{sfx}",
            tools=["misc__inform_user"],
            system_prompt=[
                "You monitor stock news. If nothing is materially impactful, "
                "do not call inform_user; just stop."
            ],
            rules=[
                Rule(
                    when_tool_result=False,
                    emit_text="Reviewed the news; nothing material today.",
                ),
            ],
        )
        wid = await make_local_workspace(authed_client, suffix=sfx, root=tmp_path)

        trigger = await _create_scheduled_trigger(
            authed_client, slug=f"e2e-stk-sil-{unique_suffix}",
        )
        cleanup.append(f"/v1/triggers/{trigger['id']}")
        await _create_agent_fresh_sub(
            authed_client, trigger_id=trigger["id"], agent_id=agent["agent_id"],
            workspace_id=wid,
            payload=(
                "Check these tickers for material news and alert if material: "
                "TSLA. News: a minor blog reposted last quarter's known "
                "delivery figures; nothing new."
            ),
        )

        _final, transcript = await _fire_and_wait(
            authed_client, trigger["id"], wid, tmp_path,
        )

        # No inform_user call on the silent path.
        assert "inform_user" not in transcript, (
            f"silent path unexpectedly called inform_user: {transcript!r}"
        )
        assert not _inform_user_messages(transcript)
    finally:
        for url in reversed(cleanup):
            await authed_client.delete(url)
