"""Cookbook "App Builder": from one request an agent makes a collection, a document, an agent, a graph and a trigger
with the internal CRUD tools and fires it; all must persist, be searchable and run. Mock-scripted: the first matching
rule wins and each create result echoes the whole entity, so rules are ordered latest-first and keyed on a token unique
to the previous step's result (``"embedder"``, ``"document-``, ``"system_prompt"``, ``"nodes"``), or one tool loops."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    enable_gate,
    make_local_workspace,
    make_scripted_agent,
    wait_completed_approving,
    wait_terminal,
)
from tests._support.smk import smk
from tests._support.testconfig import requires
from tests._support.model_profiles import agent_model, seed_llm_provider
from tests.e2e.conftest import pgvector_ssp_config
from tests._support.e2e_sessions import dispatched_session_id as _dispatched_session_id

pytestmark = [pytest.mark.asyncio]


_SSP = {
    "provider": "pgvector",
    "config": pgvector_ssp_config(),
}
_EMBED_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
_EMBED = {
    "provider": "huggingface",
    "models": [{"name": _EMBED_MODEL, "dim": 384}],
    "config": {"token": "hf-placeholder"},
    "limits": {"max_concurrency": 1},
}

_DOC_PATH = "news/today.md"
_DOC_BODY = (
    "Today's headlines: the platform shipped generic collections; "
    "the channel media pipeline went live; the release pipeline is staged."
)


def _builder_tool_calls(transcript: str) -> list[str]:
    """The tool names the builder called, in order."""
    names: list[str] = []
    for line in transcript.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        # A tool_call is a top-level record and/or an assistant message part.
        if obj.get("kind") == "tool_call":
            payload = obj.get("payload") or {}
            name = payload.get("name") or payload.get("tool_name")
            if name:
                names.append(name)
            continue
        if obj.get("role") == "assistant":
            for part in obj.get("parts", []):
                if part.get("type") == "tool_call":
                    name = part.get("tool_name") or part.get("name")
                    if name:
                        names.append(name)
    return names


@smk("SMK-COOKBOOK-14")
@requires("embedder", "pgvector")
async def test_app_builder_provisions_and_runs_mini_app(
    authed_client, mock_llm, unique_suffix, tmp_path,
):
    registry, base_url = mock_llm
    sfx = unique_suffix
    scenario = f"scripted:builder-{sfx}"

    coll_id = f"digest-kb-{sfx}"
    summarizer_id = f"summarizer-{sfx}"
    graph_id = f"digest-graph-{sfx}"
    trigger_slug = f"nightly-digest-{sfx}"
    ssp_id = f"ssp-{sfx}"
    emb_id = f"emb-{sfx}"
    # The summarizer gets its own scenario and provider, so its turn never matches a builder rule. The provider
    # is created here; the builder references it by id.
    digest_scenario = f"scripted:digest-{sfx}"
    digest_provider_id = f"p-digest-{sfx}"
    digest_line = "Digest: generic collections shipped; channel media live; release staged."
    registry.register(digest_scenario, [Rule(emit_text=digest_line)])

    cleanup: list[str] = []
    trigger_id: str | None = None
    restores: list = []
    try:
        # No write is gated by default: enable the three gates this journey parks on; restored in cleanup.
        restores = [
            await enable_gate(authed_client, toolset_id, tool_name)
            for toolset_id, tool_name in (
                ("system", "create_agent"),
                ("system", "create_graph"),
                ("trigger", "create"),
            )
        ]
        # An embedder and an SSP, so the built collection is searchable.
        r = await authed_client.post("/v1/ssp", json={"id": ssp_id, **_SSP})
        assert r.status_code in (201, 409), r.text
        cleanup.append(f"/v1/ssp/{ssp_id}")
        r = await authed_client.post(
            "/v1/embedding_providers", json={"id": emb_id, **_EMBED},
        )
        assert r.status_code in (201, 409), r.text
        cleanup.append(f"/v1/embedding_providers/{emb_id}")

        # The summarizer's provider: the mock, listing only the digest scenario.
        r = await seed_llm_provider(authed_client, {
                "id": digest_provider_id,
                "provider": "openchat",
                "models": [{"name": digest_scenario, "context_length": 8192}],
                "config": {"url": base_url, "flavor": "lmstudio"},
                "limits": {"max_concurrency": 4},
            },
        )
        assert r.status_code in (200, 201, 409), r.text
        cleanup.append(f"/v1/llm_providers/{digest_provider_id}")

        # The graph the builder will create: begin -> summarizer -> end.
        graph_body = {
            "id": graph_id,
            "description": "Summarize today's news into a one-line digest.",
            "nodes": [
                {"kind": "begin", "id": "begin"},
                {
                    "kind": "agent", "id": "summ",
                    "agent_id": summarizer_id,
                    "input_template": "Summarize today's news into a digest.",
                },
                {"kind": "end", "id": "end",
                 "output_template": "{{ nodes.summ.text }}"},
            ],
            "edges": [
                {"kind": "static", "from_node": "begin", "to_node": "summ"},
                {"kind": "static", "from_node": "summ", "to_node": "end"},
            ],
        }

        # One CRUD call per turn, rules latest-first (see the module docstring).
        builder_tools = [
            "system__create_collection", "system__put_document",
            "system__create_agent", "system__create_graph",
            "trigger__create", "trigger__create_subscription",
            "trigger__fire_now",
        ]
        rules = [
            # after create_graph -> the trigger
            Rule(
                when_last_tool_result_contains='"nodes"',
                emit_tool="trigger__create",
                emit_args={
                    "slug": trigger_slug,
                    "name": "Nightly digest",
                    "config": {"kind": "scheduled", "cron": "0 2 1 1 *",
                               "timezone": "UTC", "catchup": "none"},
                },
                emit_tool_call_id="c5",
            ),
            # after create_agent -> the graph
            Rule(
                when_last_tool_result_contains='"system_prompt"',
                emit_tool="system__create_graph",
                emit_args={"entity": graph_body},
                emit_tool_call_id="c4",
            ),
            # after put_document -> the agent
            Rule(
                when_last_tool_result_contains='"document-',
                emit_tool="system__create_agent",
                emit_args={"entity": {
                    "id": summarizer_id,
                    "description": "Summarizes the news into a digest.",
                    "model": agent_model(digest_provider_id, digest_scenario),
                    "tools": [],
                    "system_prompt": ["Return a one-line digest of the news."],
                }},
                emit_tool_call_id="c3",
            ),
            # after create_collection (its description is unique) -> a document
            Rule(
                when_last_tool_result_contains="News digest knowledge base",
                emit_tool="system__put_document",
                emit_args={
                    "collection_id": coll_id, "path": _DOC_PATH,
                    "content": _DOC_BODY, "title": "Today",
                },
                emit_tool_call_id="c2",
            ),
            # first turn -> the collection
            Rule(
                when_tool_result=False,
                emit_tool="system__create_collection",
                emit_args={"entity": {
                    "id": coll_id,
                    "description": "News digest knowledge base",
                }},
                emit_tool_call_id="c1",
            ),
            # after the trigger -> stop
            Rule(
                when_last_tool_result_contains=trigger_slug,
                emit_text="Built the digest app: collection, doc, agent, graph, trigger.",
            ),
        ]
        builder = await make_scripted_agent(
            authed_client, registry, base_url, suffix=f"builder-{sfx}",
            scenario=scenario,
            tools=builder_tools,
            system_prompt=[
                "You build a whole mini-app from one request using the CRUD "
                "tools: create the collection, seed a doc, create the agent, "
                "create the graph, then create a scheduled trigger."
            ],
            rules=rules,
        )

        wid = await make_local_workspace(
            authed_client, suffix=f"builder-{sfx}", root=tmp_path,
        )

        r = await authed_client.post(
            f"/v1/workspaces/{wid}/sessions",
            json={
                "binding": {"kind": "agent", "agent_id": builder["agent_id"]},
                "initial_instructions": (
                    "Build a nightly news-digest app: create the collection, "
                    "seed a doc, create the summarizer agent, create the digest "
                    "graph, and create a scheduled trigger."
                ),
                "auto_start": True,
            },
        )
        assert r.status_code in (200, 201), r.text
        build_sid = r.json()["id"]
        # An agent session rests parked on a clean stop; the trigger's graph session below ends. The agent, graph
        # and trigger creates each park once and are approved; collection and document writes are not gated.
        build_final, approvals = await wait_completed_approving(authed_client, build_sid, timeout_s=120)
        assert build_final.get("session_state") == "parked", (
            f"the builder agent did not finish provisioning the app: {build_final}"
        )
        assert approvals == 3, f"expected the agent, graph and trigger writes to park once each, approved {approvals}"

        # Each CRUD tool once, in order: no single-tool loop.
        build_msgs = (
            tmp_path / wid / ".state" / "sessions" / build_sid / "messages.jsonl"
        )
        assert build_msgs.exists(), f"builder wrote no transcript at {build_msgs}"
        called = _builder_tool_calls(build_msgs.read_text(encoding="utf-8"))
        assert called == [
            "system__create_collection",
            "system__put_document",
            "system__create_agent",
            "system__create_graph",
            "trigger__create",
        ], f"builder did not call the CRUD tools in assembly order: {called}"

        for label, url in [
            ("collection", f"/v1/collections/{coll_id}"),
            ("agent", f"/v1/agents/{summarizer_id}"),
            ("graph", f"/v1/graphs/{graph_id}"),
        ]:
            g = await authed_client.get(url)
            assert g.status_code == 200, f"{label} not persisted: {g.text}"

        # The trigger the agent created via trigger__create persisted.
        tg = await authed_client.get("/v1/triggers")
        assert tg.status_code == 200, tg.text
        items = tg.json().get("items", [])
        trigger = next((t for t in items if t.get("slug") == trigger_slug), None)
        assert trigger is not None, (
            f"trigger {trigger_slug!r} not created by the agent: {items}"
        )
        trigger_id = trigger["id"]
        gt = await authed_client.get(f"/v1/triggers/{trigger_id}")
        assert gt.status_code == 200, gt.text

        # No agent tool binds a vector space, so search is enabled here; enabling indexes the existing document.
        r = await authed_client.put(f"/v1/collections/{coll_id}/search", json={
            "embedder": {"provider_id": emb_id, "model": _EMBED_MODEL},
            "vector_store_provider_id": ssp_id,
        })
        assert r.status_code in (200, 201, 202), r.text

        srch = await authed_client.post(
            f"/v1/collections/{coll_id}/search",
            json={"query": "channel media pipeline", "top_k": 5},
        )
        assert srch.status_code == 200, srch.text
        hits = srch.json().get("hits", [])
        assert hits, (
            f"the doc the agent seeded via put_document is not searchable: "
            f"{srch.json()}"
        )

        rs = await authed_client.post(
            f"/v1/triggers/{trigger_id}/subscriptions",
            json={
                "config": {
                    "kind": "graph_fresh_session",
                    "graph_id": graph_id,
                    "workspace_id": wid,
                },
                "payload_template": json.dumps({"run": "manual"}),
                "parallelism": "skip",
            },
        )
        assert rs.status_code in (200, 201), rs.text
        sub_id = rs.json()["id"]

        fr = await authed_client.post(
            f"/v1/triggers/{trigger_id}/fire_now", json={},
        )
        assert fr.status_code == 200, fr.text
        fire = fr.json()
        assert not fire.get("skipped"), fire
        run_sid = _dispatched_session_id(fire)
        assert run_sid is not None, f"fire_now dispatched no graph session: {fire}"

        run_final = await wait_terminal(authed_client, run_sid, timeout_s=120)
        assert run_final.get("status") == "ended", run_final
        assert run_final.get("ended_reason") == "completed", (
            f"the assembled app's fired graph did not run to completion: "
            f"{run_final}"
        )
        assert (run_final.get("metadata") or {}).get("subscription_id") == sub_id, (
            f"the fired graph session was not tagged with the subscription id: "
            f"{run_final}"
        )

        run_msgs = (
            tmp_path / wid / ".state" / "sessions" / run_sid / "messages.jsonl"
        )
        run_state = (
            tmp_path / wid / ".state" / "graphs" / run_sid / "state.json"
        )
        assert run_msgs.exists(), (
            f"the fired graph wrote no on-disk transcript at {run_msgs} -- the "
            f"assembled app did not actually run"
        )
        assert run_state.exists(), (
            f"the fired graph wrote no on-disk state at {run_state}"
        )
        state = json.loads(run_state.read_text(encoding="utf-8"))
        assert state.get("ended_reason") == "completed", state
    finally:
        # Best-effort cleanup (deleting the trigger drops its subscription), so a delete error cannot mask the verdict.
        import contextlib

        # Put the gates back before anything else is removed.
        for restore in reversed(restores):
            with contextlib.suppress(Exception):
                await restore()

        urls: list[str] = []
        if trigger_id is not None:
            urls.append(f"/v1/triggers/{trigger_id}")
        urls += [
            f"/v1/graphs/{graph_id}",
            f"/v1/agents/{summarizer_id}",
            f"/v1/collections/{coll_id}",
        ]
        urls += list(reversed(cleanup))
        for url in urls:
            with contextlib.suppress(Exception):
                await authed_client.delete(url)
