"""Which item covers which call."""

from __future__ import annotations

from primer.artifacts.needs import allows, covers, item_for, more_than
from primer.model.page_artifact import NeedAgent, NeedApi, NeedCollection, NeedEverything


def api(method: str, path: str) -> NeedApi:
    return NeedApi(method=method, path=path)


def collection(id: str, change: bool = False) -> NeedCollection:
    return NeedCollection(id=id, change=change)


def agent(id: str) -> NeedAgent:
    return NeedAgent(id=id)


def test_a_collection_item_reads_and_searches_that_collection_only() -> None:
    allowed = [collection("sales")]
    assert allows(allowed, method="GET", template="/v1/collections/{entity_id}", path="/v1/collections/sales")
    assert allows(
        allowed, method="GET", template="/v1/collections/{collection_id}/docs", path="/v1/collections/sales/docs"
    )
    assert allows(
        allowed, method="GET", template="/v1/collections/{collection_id}/grep", path="/v1/collections/sales/grep"
    )
    assert allows(
        allowed, method="POST", template="/v1/collections/{collection_id}/search", path="/v1/collections/sales/search"
    )
    assert not allows(
        allowed, method="GET", template="/v1/collections/{entity_id}", path="/v1/collections/other"
    )
    assert not allows(
        allowed,
        method="GET",
        template="/v1/collections/{collection_id}/docs",
        path="/v1/collections/other/docs",
    )
    assert not allows(
        allowed,
        method="GET",
        template="/v1/collections/{collection_id}/grep",
        path="/v1/collections/other/grep",
    )
    assert not allows(
        allowed,
        method="POST",
        template="/v1/collections/{collection_id}/search",
        path="/v1/collections/other/search",
    )
    assert not allows(
        allowed, method="POST", template="/v1/collections/{collection_id}/docs", path="/v1/collections/sales/docs"
    )
    assert not allows(
        allowed,
        method="DELETE",
        template="/v1/collections/{collection_id}/documents",
        path="/v1/collections/sales/documents",
    )


def test_a_collection_item_with_change_also_changes_its_documents() -> None:
    allowed = [collection("sales", True)]
    assert allows(
        allowed, method="GET", template="/v1/collections/{collection_id}/docs", path="/v1/collections/sales/docs"
    )
    assert allows(
        allowed, method="POST", template="/v1/collections/{collection_id}/docs", path="/v1/collections/sales/docs"
    )
    assert allows(
        allowed,
        method="PATCH",
        template="/v1/collections/{collection_id}/docs",
        path="/v1/collections/sales/docs",
    )
    assert allows(
        allowed,
        method="PUT",
        template="/v1/collections/{collection_id}/documents",
        path="/v1/collections/sales/documents",
    )
    assert not allows(
        allowed, method="DELETE", template="/v1/collections/{entity_id}", path="/v1/collections/sales"
    )
    assert not allows(
        allowed,
        method="PUT",
        template="/v1/collections/{entity_id}/access",
        path="/v1/collections/sales/access",
    )
    assert not allows(
        allowed,
        method="PUT",
        template="/v1/collections/{collection_id}/search",
        path="/v1/collections/sales/search",
    )


def test_an_api_item_names_one_row_or_all() -> None:
    all_agents = api("GET", "/v1/agents/{agent_id}")
    assert allows(
        [all_agents], method="GET", template="/v1/agents/{entity_id}", path="/v1/agents/a1"
    )
    assert not allows(
        [all_agents], method="DELETE", template="/v1/agents/{entity_id}", path="/v1/agents/a1"
    )
    assert not allows(
        [all_agents], method="GET", template="/v1/agents/{entity_id}/access", path="/v1/agents/a1/access"
    )
    assert not allows(
        [all_agents], method="GET", template="/v1/agents/_types", path="/v1/agents/_types"
    )
    one_agent = api("GET", "/v1/agents/a1")
    assert allows([one_agent], method="GET", template="/v1/agents/{entity_id}", path="/v1/agents/a1")
    assert not allows([one_agent], method="GET", template="/v1/agents/{entity_id}", path="/v1/agents/a2")
    assert not allows([one_agent], method="GET", template="/v1/agents/{entity_id}/access", path="/v1/agents/a1/access")


def test_an_item_with_a_parameter_in_one_place_is_held_to_the_rest() -> None:
    allowed = [api("GET", "/v1/workspaces/w1/sessions/{id}")]
    template = "/v1/workspaces/{workspace_id}/sessions/{session_id}"
    assert allows(allowed, method="GET", template=template, path="/v1/workspaces/w1/sessions/s1")
    assert not allows(allowed, method="GET", template=template, path="/v1/workspaces/w2/sessions/s1")


def test_the_refusal_names_the_smallest_item() -> None:
    assert (
        item_for("GET", "/v1/collections/{collection_id}/docs", "/v1/collections/sales/docs")
        == collection("sales")
    )
    assert item_for("POST", "/v1/collections/{collection_id}/docs", "/v1/collections/sales/docs") == collection(
        "sales", True
    )
    assert (
        item_for("GET", "/v1/agents/{entity_id}", "/v1/agents/a1")
        == api("GET", "/v1/agents/{entity_id}")
    )


def test_everything_covers_all_and_is_covered_by_nothing_else() -> None:
    everything = NeedEverything()
    assert covers([everything], collection("sales", True))
    assert covers([everything], api("DELETE", "/v1/collections/sales"))
    assert not covers([collection("sales", True)], everything)
    assert not covers([api("GET", "/v1/agents/{agent_id}")], everything)
    assert covers([collection("sales", True)], collection("sales"))


def test_a_version_that_needs_more_asks_for_what_is_new() -> None:
    new = [agent("a"), collection("s", True), agent("a")]
    assert more_than(new, [agent("a"), collection("s")]) == [collection("s", True)]
    assert more_than(new, [agent("a"), collection("s", True)]) == []
    assert more_than([collection("s", True), collection("s")], []) == [collection("s", True)]
    assert more_than([api("GET", "/v1/agents/{id}")], [api("GET", "/v1/agents/{agent_id}")]) == []


def test_an_address_without_a_parameter_is_never_dropped_for_one_that_has_it() -> None:
    """``/v1/sessions/recent`` is a route of its own, and what is dropped here the viewer is never asked for."""
    both = [api("GET", "/v1/sessions/{session_id}"), api("GET", "/v1/sessions/recent")]
    assert more_than(both, []) == both
    assert more_than(both[1:], both[:1]) == both[1:]
    assert allows(both, method="GET", template="/v1/sessions/recent", path="/v1/sessions/recent")
