"""The launch-time base prompt survives resume and compaction, on a scripted agent with no DB injection.

On the launch, resumed and post-compaction turns the system message starts byte for byte with the base prompt,
and the agent follows it (its answer holds the token). The real compactor runs (``POST .../compact``) and its
request never holds the base prompt, which sits in the system slot it never sees. Needs ``PRIMER_RUN_E2E=1``.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_completed,
)
from tests._support.yield_journeys import wait_for_resume
from tests._support.tool_records import scenario_requests as _scenario_requests

BASE = "ALWAYS: answer the token question with the token TOKEN-42."
TOKEN = "TOKEN-42"
QUESTION = "what is the token?"


def _system_head(req: dict) -> str:
    for m in req.get("messages") or []:
        if m.get("role") == "system":
            return str(m.get("content") or "")
    raise AssertionError(f"no system message in the captured request: {req!r}")


async def _wait_for_new_request(registry, scenario: str, before: int, timeout_s: float = 60.0) -> dict:
    """Poll until a request lands past ``before``, counted before the step that drives it."""
    deadline = asyncio.get_event_loop().time() + timeout_s
    while asyncio.get_event_loop().time() < deadline:
        reqs = _scenario_requests(registry, scenario)
        if len(reqs) > before:
            return reqs[-1]
        await asyncio.sleep(0.5)
    raise AssertionError(f"no new model request landed within {timeout_s}s (scenario {scenario!r})")


async def _wait_for_token_answers(client: httpx.AsyncClient, sid: str, count: int, timeout_s: float = 60.0) -> int:
    """Poll until ``count`` assistant answers hold the token, and return how many do."""
    deadline = asyncio.get_event_loop().time() + timeout_s
    while asyncio.get_event_loop().time() < deadline:
        items = (await client.get(f"/v1/sessions/{sid}/messages", params={"limit": 500})).json()["items"]
        answers = [
            r.get("payload", {}).get("text", "")
            for r in items
            if r.get("kind") == "assistant_token"
        ]
        n = sum(1 for t in answers if TOKEN in str(t))
        if n >= count:
            return n
        await asyncio.sleep(0.5)
    raise AssertionError(f"session {sid} never answered the token {count}x: {answers!r}")


@pytest.mark.asyncio
async def test_the_base_prompt_survives_compaction_and_resume(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path,
) -> None:
    registry, base_url = mock_llm
    scenario = f"scripted:{unique_suffix}"

    # First match wins: the post-compaction steer ("second token") answers; the launch (no result yet) asks; the
    # resume answers with the token. The compactor offers no tools and takes the registry's default.
    agent = await make_scripted_agent(
        client, registry, base_url,
        suffix=unique_suffix, scenario=scenario,
        tools=["system__ask_user"],
        rules=[
            Rule(when_last_user_contains="second token", emit_text=TOKEN),
            Rule(when_tool_offered="ask_user", when_tool_result=False,
                 emit_tool="system__ask_user", emit_args={"prompt": QUESTION}),
            Rule(when_tool_result=True, emit_text=TOKEN),
        ],
    )
    wid = await make_local_workspace(client, suffix=unique_suffix, root=tmp_path)
    sid = await start_agent_session(
        client, workspace_id=wid, agent_id=agent["agent_id"],
        instructions=QUESTION, base_prompt=BASE,
    )

    deadline = asyncio.get_event_loop().time() + 60.0
    parked: dict = {}
    while asyncio.get_event_loop().time() < deadline:
        r = await client.get(f"/v1/sessions/{sid}")
        if r.status_code == 200:
            parked = r.json()
            if parked.get("parked_status") == "parked":
                break
            if parked.get("status") in ("ended",) or parked.get("session_state") == "parked":
                raise AssertionError(
                    f"session {sid} finished before parking on ask_user: {parked!r}"
                )
        await asyncio.sleep(0.5)
    assert parked.get("parked_status") == "parked", f"never parked: {parked!r}"
    initial_turn_no = parked["turn_no"]

    reqs = _scenario_requests(registry, scenario)
    assert reqs, "no model request captured for the launch turn"
    head = _system_head(reqs[0])
    assert head.startswith(BASE + "\n\n"), f"launch turn lost the base prompt head: {head[:120]!r}"

    # Count before the POST: it drives the resumed request.
    n_before_resume = len(_scenario_requests(registry, scenario))
    r = await client.get(f"/v1/sessions/{sid}/ask_user/pending")
    assert r.status_code == 200, r.text
    pending = r.json()
    r = await client.post(
        f"/v1/sessions/{sid}/ask_user/respond",
        json={"tool_call_id": pending["tool_call_id"], "response": "the token, as instructed"},
    )
    assert r.status_code == 202, r.text
    body = await wait_for_resume(client, sid, min_turn_no=initial_turn_no + 1)
    assert body["parked_status"] is None, body

    resumed_req = await _wait_for_new_request(registry, scenario, n_before_resume)
    head = _system_head(resumed_req)
    assert head.startswith(BASE + "\n\n"), f"resumed turn lost the base prompt head: {head[:120]!r}"
    await wait_completed(client, sid)
    assert await _wait_for_token_answers(client, sid, 1) >= 1, "the agent never answered the token"

    # A compaction call never carries the base prompt.
    n_before_compact = len(_scenario_requests(registry, scenario))
    r = await client.post(f"/v1/workspaces/{wid}/sessions/{sid}/compact")
    assert r.status_code == 200, r.text
    new_reqs = _scenario_requests(registry, scenario)
    assert len(new_reqs) > n_before_compact, "the compactor never made its LLM call"
    compactor_req = new_reqs[-1]
    assert BASE not in json.dumps(compactor_req.get("messages", [])), (
        "the compactor's input (prompt + serialised history) held the base prompt"
    )
    assert not _system_head(compactor_req).startswith(BASE), (
        "the compactor's own system message is not the compaction prompt"
    )

    n_before_post = len(_scenario_requests(registry, scenario))
    r = await client.post(
        f"/v1/workspaces/{wid}/sessions/{sid}/steer",
        json={"instruction": "what is the second token?"},
    )
    assert r.status_code == 200, r.text
    post_req = await _wait_for_new_request(registry, scenario, n_before_post)
    head = _system_head(post_req)
    assert head.startswith(BASE + "\n\n"), f"post-compaction turn lost the base prompt head: {head[:120]!r}"
    # The resumed turn's token answer is still there: the same history, folded.
    assistant_texts = [
        str(m.get("content") or "") for m in post_req.get("messages") or []
        if m.get("role") == "assistant"
    ]
    assert any(TOKEN in t for t in assistant_texts), (
        f"the pre-compaction answer is gone from the post-compaction history: {assistant_texts!r}"
    )
    await wait_completed(client, sid)
    assert await _wait_for_token_answers(client, sid, 2) >= 2, (
        "the post-compaction agent did not follow the base prompt a second time"
    )
