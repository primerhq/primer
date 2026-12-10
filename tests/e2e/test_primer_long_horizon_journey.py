"""E2E journey: Primer answers the completion check after tool work.

Long-horizon plan Task 3 (spec v1.1, decisions 2-3 and 5): the seeded Primer
runs with ``turn_continuation_steps=1`` and no round cap. In a chat session
on the mock model, a message whose scripted reply runs one tool and then
answers is checked once: the turn ends with exactly two assistant texts (the
answer and the reply to the finish check), and the terminal turn record
carries the model's own stop reason (not ``continuation_exhausted``) plus the
spent step. A plain question with no tool round makes exactly one model call
and one reply, and its terminal record carries no ``continuations`` key at
all (the gate never fired).

The mock cannot be told the check apart from the answer by rule: its rules
key on the persisted conversation only, and the check's notice rides the
outgoing prompt only. The journey therefore asserts the notice from the
mock's captured requests: it sits in the check's answer call and in no other
request of the turn.

The seeded Primer is shared server state: its model row is re-pointed at the
mock for this journey and restored at the end; the mock provider and its
profiles stay on the shared server afterwards (the restored row references
them, the pattern every other seeded-world journey follows).
"""

from __future__ import annotations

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


def _assistant_texts(items: list[dict]) -> list[str]:
    # persistence coalesces each assistant message into one assistant_token
    # record (on Done/ToolCallEnd), so the count is the count of assistant
    # text messages the turn ran.
    return [
        str(r.get("payload", {}).get("text", ""))
        for r in items
        if r.get("kind") == "assistant_token"
    ]


def _terminal(items: list[dict]) -> dict:
    completed = [r for r in items if r.get("kind") == "completed"]
    assert completed, f"no completed turn record: {items[-3:]}"
    return completed[-1]


def _requests_for(registry, model: str) -> list[dict]:
    return [r for r in registry.requests if r.get("model") == model]


def _has_notice(req: dict) -> bool:
    return TURN_CONTINUATION_NOTICE in json.dumps(req)


async def _set_primer_model(client, profile_id: str) -> None:
    """Point the seeded Primer at a profile (full-row replace; the other
    stored fields round-trip unchanged)."""
    row = (await client.get("/v1/agents/primer")).json()
    row["model"] = {"profile_id": profile_id}
    put = await client.put("/v1/agents/primer", json=row)
    assert put.status_code == 200, put.text
    back = (await client.get("/v1/agents/primer")).json()
    assert back["model"] == {"profile_id": profile_id}, back
    # The long-horizon settings survive the re-point (Task 2's row move).
    assert back["turn_continuation_steps"] == 1, back
    assert back["max_tool_turns"] is None, back


@pytest.mark.asyncio
async def test_primer_answers_the_completion_check_after_tool_work(
    authed_client, mock_llm, unique_suffix, tmp_path,
) -> None:
    registry, mock_url = mock_llm
    suffix = unique_suffix
    answer = f"ph-answer-{suffix}"
    plain = f"ph-plain-{suffix}"
    tools_model = f"ph-tools-{suffix}"
    plain_model = f"ph-plain-model-{suffix}"
    provider_id = f"p-ph-{suffix}"
    tools_profile = profile_id_for(provider_id, tools_model)
    plain_profile = profile_id_for(provider_id, plain_model)

    # 32000 keeps the seeded primer's soft compaction (0.8) out of these
    # small transcripts (the trigger is a ratio of the context window).
    pr = await seed_llm_provider(
        authed_client,
        {
            "id": provider_id,
            "provider": "openchat",
            "models": [
                {"name": tools_model, "context_length": 32000},
                {"name": plain_model, "context_length": 32000},
            ],
            "config": {"url": mock_url, "flavor": "lmstudio"},
            "limits": {"max_concurrency": 4},
        },
    )
    assert pr.status_code in (200, 201), pr.text

    # Seed the default world (the per-journey pattern): the seed cannot run
    # before a model profile exists, so it runs after the provider and its
    # profiles above, and it is what creates the seeded Primer row this
    # journey re-points and restores. The provider and profiles stay on the
    # shared server afterwards (the restored row references them, as with
    # every other seeded-world journey).
    seeded = await authed_client.post("/v1/setup/seed")
    assert seeded.status_code == 200, seeded.text

    # The seeded Primer carries the long-horizon settings over the live API.
    orig = (await authed_client.get("/v1/agents/primer")).json()
    assert orig.get("turn_continuation_steps") == 1, orig
    assert orig.get("max_tool_turns") is None, orig

    try:
        # 1. The tool-using message: one tool round, then the answer, then
        #    the reply to the finish check. The rule that names the tool is
        #    registered after the workspace exists: its args must carry the
        #    live workspace id.
        wid = await make_local_workspace(
            authed_client, suffix=f"ph-{suffix}", root=tmp_path
        )
        registry.register(tools_model, [
            Rule(
                when_tool_result=False,
                emit_tool="workspaces__list_workspace_files",
                emit_args={"workspace_id": wid, "path": "."},
            ),
            Rule(when_tool_result=True, emit_text=answer),
        ])
        try:
            await _set_primer_model(authed_client, tools_profile)
            sid = await start_agent_session(
                authed_client,
                workspace_id=wid,
                agent_id="primer",
                instructions="list the workspace files and report what you found",
            )
            final = await wait_completed(authed_client, sid, timeout_s=180.0)
            assert final.get("session_state") == "parked", final

            items = (
                await authed_client.get(
                    f"/v1/sessions/{sid}/messages", params={"limit": 500}
                )
            ).json()["items"]

            # The work: one call to the kit's list tool, which ran.
            tool_calls = [
                r for r in items if r.get("kind") == "tool_call"
            ]
            assert [
                t.get("payload", {}).get("name") for t in tool_calls
            ] == ["workspaces__list_workspace_files"], tool_calls
            tool_results = [r for r in items if r.get("kind") == "tool_result"]
            assert len(tool_results) == 1, items
            out = json.loads(tool_results[0]["payload"]["output"])
            # The tool's success page (a page of FileEntry objects), not a
            # validation or access refusal.
            assert isinstance(out.get("items"), list) and "total" in out, out

            # Exactly two assistant texts: the answer and the reply to the
            # finish check (same scripted text - the mock cannot tell the
            # two calls apart; the notice pin below is the discriminator).
            texts = _assistant_texts(items)
            assert len(texts) == 2, (
                f"the tool-using turn gave {len(texts)} assistant texts, "
                f"expected the answer and the reply to the finish check: {texts}"
            )
            assert texts[0] == answer, texts

            # The terminal turn record: the model's own stop reason (NOT the
            # exhaustion mark - the reply to the check ran no tool round),
            # the spent step, and nothing after it.
            tlog = (
                await authed_client.get(
                    f"/v1/sessions/{sid}/turn_log", params={"limit": 1000}
                )
            ).json()["items"]
            terminal = _terminal(tlog)
            assert terminal["finish_reason"] == "stop", terminal
            assert terminal["continuations"] == 1, terminal

            # The notice rides the check's answer call only: the third
            # request of the turn, and no other.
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

        # 2. The plain question: no tool round, exactly one model call and
        #    one reply, and the terminal record carries no continuations key
        #    (the gate never fired, so the serializer omits it).
        wid = await make_local_workspace(
            authed_client, suffix=f"ph2-{suffix}", root=tmp_path
        )
        registry.register(plain_model, [Rule(emit_text=plain)])
        try:
            await _set_primer_model(authed_client, plain_profile)
            sid = await start_agent_session(
                authed_client,
                workspace_id=wid,
                agent_id="primer",
                instructions="say what you are",
            )
            final = await wait_completed(authed_client, sid, timeout_s=180.0)
            assert final.get("session_state") == "parked", final

            items = (
                await authed_client.get(
                    f"/v1/sessions/{sid}/messages", params={"limit": 500}
                )
            ).json()["items"]
            assert _assistant_texts(items) == [plain], items

            reqs = _requests_for(registry, plain_model)
            assert len(reqs) == 1, (
                f"a chat with no tool round makes exactly one model call: "
                f"{len(reqs)}"
            )
            assert not _has_notice(reqs[0]), "the plain question got a check"

            tlog = (
                await authed_client.get(
                    f"/v1/sessions/{sid}/turn_log", params={"limit": 1000}
                )
            ).json()["items"]
            terminal = _terminal(tlog)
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
        # The seeded Primer is shared server state: restore its stored row.
        # The provider and profiles stay on the shared server (the other
        # seeded-world journeys do the same): the restored row references
        # this journey's profile, and a later journey that uses the Primer
        # re-points the agent itself.
        restore = await authed_client.put("/v1/agents/primer", json=orig)
        assert restore.status_code == 200, restore.text
        back = (await authed_client.get("/v1/agents/primer")).json()
        assert back["model"] == orig["model"], back
