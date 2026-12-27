"""Primer checks completion on an unattended session: it answers, replies to the finish check and ends completed, with
the answer, not the reply, as its last message.

A chat that used a tool is answered once. The check's notice is on the outgoing prompt only, so the mock matches the
check call by it. The seeded Primer is shared server state: its model is re-pointed at the mock and restored.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from primer.agent.loop import TURN_CONTINUATION_NOTICE
from tests._support.mock_llm import Rule
from tests._support.model_profiles import profile_id_for, seed_llm_provider
from tests._support.runs import (
    make_local_workspace,
    start_agent_session,
    wait_completed,
)


_REPLY = "Yes, everything that was asked is done."


def _assistant_texts(items: list[dict]) -> list[str]:
    # Persistence writes one assistant_token record per assistant message, so this counts the texts.
    return [
        str(r.get("payload", {}).get("text", ""))
        for r in items
        if r.get("kind") == "assistant_token"
    ]


async def _turn_end(client, sid: str) -> dict:
    """The turn's last log line. The server writes it just after the session row says that the turn is over."""
    items: list[dict] = []
    for _ in range(50):
        items = (await client.get(f"/v1/sessions/{sid}/turn_log", params={"limit": 1000})).json()["items"]
        completed = [r for r in items if r.get("kind") == "completed"]
        if completed:
            return completed[-1]
        await asyncio.sleep(0.2)
    raise AssertionError(f"no completed turn record: {items[-3:]}")


def _requests_for(registry, model: str) -> list[dict]:
    return [r for r in registry.requests if r.get("model") == model]


def _has_notice(req: dict) -> bool:
    return TURN_CONTINUATION_NOTICE in json.dumps(req)


def _list_files_then(wid: str, text: str) -> list[Rule]:
    args = {"workspace_id": wid, "path": "."}
    return [
        Rule(when_last_user_contains=TURN_CONTINUATION_NOTICE[:40], emit_text=_REPLY),
        Rule(when_tool_result=False, emit_tool="workspaces__list_workspace_files", emit_args=args),
        Rule(when_tool_result=True, emit_text=text),
    ]


async def _set_primer_model(client, profile_id: str) -> None:
    """Point the seeded Primer at a profile (full-row replace; the other
    stored fields round-trip unchanged)."""
    row = (await client.get("/v1/agents/primer")).json()
    row["model"] = {"profile_id": profile_id}
    put = await client.put("/v1/agents/primer", json=row)
    assert put.status_code == 200, put.text
    back = (await client.get("/v1/agents/primer")).json()
    assert back["model"] == {"profile_id": profile_id}, back
    # The long-horizon settings survive the re-point.
    assert back["turn_continuation_steps"] == 1, back
    assert back["max_tool_turns"] is None, back


@pytest.mark.asyncio
async def test_primer_answers_the_completion_check_after_tool_work(
    authed_client, mock_llm, unique_suffix, tmp_path,
) -> None:
    registry, mock_url = mock_llm
    suffix = unique_suffix
    answer = f"ph-answer-{suffix}"
    chat_answer = f"ph-chat-{suffix}"
    tools_model = f"ph-tools-{suffix}"
    chat_model = f"ph-chat-model-{suffix}"
    provider_id = f"p-ph-{suffix}"
    tools_profile = profile_id_for(provider_id, tools_model)
    chat_profile = profile_id_for(provider_id, chat_model)

    # 32000 keeps the seeded primer's soft compaction (0.8) out of these
    # small transcripts (the trigger is a ratio of the context window).
    pr = await seed_llm_provider(
        authed_client,
        {
            "id": provider_id,
            "provider": "openchat",
            "models": [
                {"name": tools_model, "context_length": 32000},
                {"name": chat_model, "context_length": 32000},
            ],
            "config": {"url": mock_url},
            "limits": {"max_concurrency": 4},
        },
    )
    assert pr.status_code in (200, 201), pr.text

    # Seeding needs a model profile, so it follows the provider and profiles; they stay, as the restored row references
    # them.
    seeded = await authed_client.post("/v1/setup/seed")
    assert seeded.status_code == 200, seeded.text

    # The seeded Primer carries the long-horizon settings over the live API.
    orig = (await authed_client.get("/v1/agents/primer")).json()
    assert orig.get("turn_continuation_steps") == 1, orig
    assert orig.get("max_tool_turns") is None, orig

    try:
        # The tool rule is registered after the workspace exists, as its arguments carry the workspace id.
        wid = await make_local_workspace(
            authed_client, suffix=f"ph-{suffix}", root=tmp_path
        )
        registry.register(tools_model, _list_files_then(wid, answer))
        try:
            await _set_primer_model(authed_client, tools_profile)
            sid = await start_agent_session(
                authed_client,
                workspace_id=wid,
                agent_id="primer",
                instructions="list the workspace files and report what you found",
                autonomous=True,
            )
            final = await wait_completed(authed_client, sid, timeout_s=180.0)
            # An unattended session ends where a chat would rest.
            assert (final.get("status"), final.get("ended_reason")) == ("ended", "completed"), final

            items = (
                await authed_client.get(
                    f"/v1/sessions/{sid}/messages", params={"limit": 500}
                )
            ).json()["items"]

            tool_calls = [
                r for r in items if r.get("kind") == "tool_call"
            ]
            assert [
                t.get("payload", {}).get("name") for t in tool_calls
            ] == ["workspaces__list_workspace_files"], tool_calls
            tool_results = [r for r in items if r.get("kind") == "tool_result"]
            assert len(tool_results) == 1, items
            out = json.loads(tool_results[0]["payload"]["output"])
            # A success page, not a validation or access refusal.
            assert isinstance(out.get("items"), list) and "total" in out, out

            # The reply to the check confirms the answer, so it is logged as reasoning and the answer stays the last.
            assert _assistant_texts(items) == [answer], items
            reasoning = "".join(
                str(r.get("payload", {}).get("text", "")) for r in items if r.get("kind") == "reasoning"
            )
            assert _REPLY in reasoning, items

            # The model's own stop reason, not the exhaustion mark, and one spent step.
            terminal = await _turn_end(authed_client, sid)
            assert terminal["finish_reason"] == "stop", terminal
            assert terminal["continuations"] == 1, terminal

            # The notice rides the check's call only.
            reqs = _requests_for(registry, tools_model)
            assert len(reqs) == 3, [
                (r.get("model"), sorted(r)) for r in reqs
            ]
            assert [_has_notice(r) for r in reqs] == [False, False, True], (
                f"the check's notice must sit in the check's answer call "
                f"only: {[_has_notice(r) for r in reqs]}"
            )
        finally:
            await authed_client.delete(f"/v1/workspaces/{wid}")
            await authed_client.delete(
                f"/v1/workspace_templates/tpl-ph-{suffix}"
            )
            await authed_client.delete(
                f"/v1/workspace_providers/wp-ph-{suffix}"
            )

        # A chat is answered once, tool round or not: one call per round, no notice and no continuations key.
        wid = await make_local_workspace(
            authed_client, suffix=f"ph2-{suffix}", root=tmp_path
        )
        registry.register(chat_model, _list_files_then(wid, chat_answer))
        try:
            await _set_primer_model(authed_client, chat_profile)
            sid = await start_agent_session(
                authed_client,
                workspace_id=wid,
                agent_id="primer",
                instructions="list the workspace files",
            )
            final = await wait_completed(authed_client, sid, timeout_s=180.0)
            assert final.get("session_state") == "parked", final

            items = (
                await authed_client.get(
                    f"/v1/sessions/{sid}/messages", params={"limit": 500}
                )
            ).json()["items"]
            assert _assistant_texts(items) == [chat_answer], items

            reqs = _requests_for(registry, chat_model)
            assert [_has_notice(r) for r in reqs] == [False, False], reqs

            terminal = await _turn_end(authed_client, sid)
            assert terminal["finish_reason"] == "stop", terminal
            assert "continuations" not in terminal, terminal
        finally:
            await authed_client.delete(f"/v1/workspaces/{wid}")
            await authed_client.delete(
                f"/v1/workspace_templates/tpl-ph2-{suffix}"
            )
            await authed_client.delete(
                f"/v1/workspace_providers/wp-ph2-{suffix}"
            )
    finally:
        # Restore the shared row; the provider and profiles stay, since it references them.
        restore = await authed_client.put("/v1/agents/primer", json=orig)
        assert restore.status_code == 200, restore.text
        back = (await authed_client.get("/v1/agents/primer")).json()
        assert back["model"] == orig["model"], back
