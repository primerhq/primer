"""End-to-end: ``/status`` of an agent or a graph follows what it refers to, and a referred-to row cannot be deleted."""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest

from tests._support.e2e_bodies import toolset_body
from tests._support.graph_rows import (
    agent_env,
    agent_node,
    begin,
    check_issues,
    end,
    graph,
    status_of,
    stored,
    tag,
)
from tests._support.model_profiles import seed_llm_provider
from tests._support.session_rows import agent_body, graph_body, llm_body

Env = tuple[str, str]


@pytest.fixture(scope="module")
def env(shared_client: httpx.Client) -> Iterator[Env]:
    with agent_env(shared_client) as made:
        yield made


@pytest.fixture
def own_env(shared_client: httpx.Client) -> Iterator[Env]:
    with agent_env(shared_client) as made:
        yield made


@pytest.mark.parametrize("kind", ["agents", "graphs"])
async def test_status_of_a_row_that_does_not_exist(client: httpx.AsyncClient, kind: str) -> None:
    r = await client.get(f"/v1/{kind}/missing-{tag()}/status")
    assert r.status_code == 404, r.text
    assert (r.json()["type"], r.json()["status"]) == ("/errors/not-found", 404), r.text


async def test_status_follows_the_provider_being_deleted_and_made_again(
    client: httpx.AsyncClient, own_env: Env,
) -> None:
    provider_id, agent_id = own_env
    graph_id, late_agent = f"graph-{tag()}", f"agent-late-{tag()}"
    async with stored(client, "/v1/graphs", graph_body(graph_id, agent_id)):
        check_issues(await status_of(client, "agents", agent_id))
        check_issues(await status_of(client, "graphs", graph_id))

        gone = await client.delete(f"/v1/llm_providers/{provider_id}")
        assert gone.status_code == 204, gone.text
        check_issues(await status_of(client, "agents", agent_id), provider_id)
        # A graph looks at its agents, not at what they run on.
        check_issues(await status_of(client, "graphs", graph_id))
        # An agent made now is accepted, because its profile is still there, and is flagged at once.
        async with stored(client, "/v1/agents", agent_body(late_agent, provider_id)):
            check_issues(await status_of(client, "agents", late_agent), provider_id)

        again = await seed_llm_provider(client, llm_body(provider_id))
        assert again.status_code == 201, again.text
        check_issues(await status_of(client, "agents", agent_id))


@pytest.mark.parametrize("scoped", [True, False], ids=["scoped_tool_ids", "bare_toolset_ids"])
async def test_deleting_one_of_two_toolsets_flags_only_that_one(
    client: httpx.AsyncClient, env: Env, scoped: bool,
) -> None:
    provider_id, _ = env
    kept, gone = f"ts-kept-{tag()}", f"ts-gone-{tag()}"
    agent_id = f"agent-{tag()}"
    tools = [f"{kept}__alpha", f"{gone}__beta"] if scoped else [kept, gone]
    async with stored(client, "/v1/toolsets", toolset_body(kept), toolset_body(gone)):
        async with stored(client, "/v1/agents", agent_body(agent_id, provider_id, tools=tools)):
            check_issues(await status_of(client, "agents", agent_id))
            rm = await client.delete(f"/v1/toolsets/{gone}")
            assert rm.status_code == 204, rm.text
            status = await status_of(client, "agents", agent_id)
            check_issues(status, gone)
            assert kept not in " ".join(status["issues"]), status


async def test_an_update_adding_a_tool_of_a_missing_toolset_is_refused(
    client: httpx.AsyncClient, env: Env,
) -> None:
    provider_id, _ = env
    present, missing = f"ts-{tag()}", f"missing-{tag()}"
    agent_id = f"agent-{tag()}"
    tools = [f"{present}__alpha"]
    async with stored(client, "/v1/toolsets", toolset_body(present)):
        async with stored(client, "/v1/agents", agent_body(agent_id, provider_id, tools=tools)):
            check_issues(await status_of(client, "agents", agent_id))
            body = agent_body(agent_id, provider_id, tools=[*tools, f"{missing}__beta"])
            put = await client.put(f"/v1/agents/{agent_id}", json=body)
            assert put.status_code == 422, put.text
            assert put.json()["extensions"]["error"] == "toolset_not_found", put.text
            assert missing in put.json()["detail"], put.text
            assert present not in put.json()["detail"], put.text
            got = await client.get(f"/v1/agents/{agent_id}")
            assert got.status_code == 200, got.text
            assert got.json()["tools"] == tools
            check_issues(await status_of(client, "agents", agent_id))


async def test_an_agent_a_graph_names_cannot_be_deleted(client: httpx.AsyncClient, env: Env) -> None:
    provider_id, _ = env
    agent_id, graph_id = f"agent-{tag()}", f"graph-{tag()}"
    async with stored(client, "/v1/agents", agent_body(agent_id, provider_id)):
        async with stored(client, "/v1/graphs", graph_body(graph_id, agent_id)):
            check_issues(await status_of(client, "graphs", graph_id))
            refused = await client.delete(f"/v1/agents/{agent_id}")
            assert refused.status_code == 409, refused.text
            assert "in_use_by" in refused.text and graph_id in refused.text, refused.text
            assert (await client.get(f"/v1/agents/{agent_id}")).status_code == 200
            check_issues(await status_of(client, "graphs", graph_id))

            for path in (f"/v1/graphs/{graph_id}", f"/v1/agents/{agent_id}"):
                r = await client.delete(path)
                assert r.status_code == 204, r.text


async def test_status_of_a_graph_reads_the_nodes_it_has_now(client: httpx.AsyncClient, env: Env) -> None:
    provider_id, _ = env
    first, second = f"agent-first-{tag()}", f"agent-second-{tag()}"
    graph_id, missing = f"graph-{tag()}", f"agent-missing-{tag()}"
    async with stored(client, "/v1/agents", agent_body(first, provider_id), agent_body(second, provider_id)):
        async with stored(client, "/v1/graphs", graph(graph_id, begin(), agent_node("n_v1", first), end())):
            check_issues(await status_of(client, "graphs", graph_id))
            replaced = graph(graph_id, begin(), agent_node("n_v2", missing), end())
            put = await client.put(f"/v1/graphs/{graph_id}", json=replaced)
            assert put.status_code == 200, put.text
            status = await status_of(client, "graphs", graph_id)
            check_issues(status, missing)
            assert first not in " ".join(status["issues"]), status
