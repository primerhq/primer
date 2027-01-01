"""Every route and every tool is decided about: open to a page that was allowed it, or never a page's."""

from __future__ import annotations

import re
from functools import lru_cache

from fastapi import FastAPI

from primer.api import route_tools
from primer.api.app import create_app
from primer.api.config import AppConfig
from primer.api.route_tools import coverage_projection
from primer.artifacts.never import (
    NEVER_ROUTES,
    NEVER_TAGS,
    NEVER_TOOLS,
    OPEN_ROUTES,
    OPEN_SETUP_ROUTES,
    OPEN_TAGS,
    SETUP_TAGS,
    never_route,
    never_tool,
)
from primer.toolset.python_runner.door import _out_of_reach
from tests.docs._live_toolsets import built_in_tools

#: What decides about who gets in, or about what a page may do, has one of these words in its address.
_TELLING = re.compile("approval|password|token|sso|oidc|oauth|login|user|permission|credential|public")
#: Addresses with such a word that are open all the same.
_OPEN_ALL_THE_SAME = {
    # An agent's question to the person. Answering it is another route, and closed.
    ("GET", "/v1/sessions/{session_id}/ask_user/pending"),
}
#: Tools that no route stands for and that a page's run may use. A new one belongs here or in NEVER_TOOLS.
_OPEN_WITHOUT_A_ROUTE = {
    "collections__collections_list", "crud__list_python_tools", "misc__calculate", "misc__get_datetime",
    "misc__hash", "misc__inform_user", "misc__uuid_v4", "stored_files__copy_from_workspace", "stored_files__copy_to_workspace",
    "stored_files__delete_file", "stored_files__get_file_link", "stored_files__list_files", "stored_files__move_file",
    "stored_files__read_file", "stored_files__write_file", "system__ask_user", "system__call_tool",
    "system__create_graph_thread", "system__delete_graph_thread", "system__describe_tool", "system__find_agents",
    "system__find_channel_providers", "system__find_channels", "system__find_collection_documents_by_meta",
    "system__find_collections", "system__find_cross_encoder_providers", "system__find_documents",
    "system__find_embedding_providers", "system__find_graph_threads", "system__find_graphs", "system__find_llm_providers",
    "system__find_model_profiles", "system__find_semantic_search_providers", "system__find_toolsets",
    "system__get_entity_access", "system__get_graph_thread", "system__get_web_fetch_active_config",
    "system__get_web_search_active_config", "system__invoke_agent", "system__list_channel_bindings",
    "system__list_collection_documents", "system__list_graph_threads", "system__list_semantic_search_providers",
    "system__list_waits", "system__refresh_collection",
    "system__update_document", "system__update_graph_thread", "system__wait_for_event", "system__wiki_read",
    "system__wiki_search", "web__download", "web__http_request", "web__web_fetch", "web__web_search",
    "workspace_ext__invoke_graph", "workspace_ext__sleep", "workspace_ext__subscribe_to_channel_event",
    "workspace_ext__subscribe_to_trigger", "workspace_ext__watch_files", "workspaces__find_sessions",
    "workspaces__get_workspace_log", "workspaces__list_my_sessions", "workspaces__message_session",
    "workspaces__restart_workspace_session",
}


@lru_cache(maxsize=1)
def _app() -> FastAPI:
    return create_app(AppConfig())


def _operations() -> dict[tuple[str, str], frozenset[str]]:
    """The tags of every operation, by method and path."""
    return {
        (method.upper(), path): frozenset(operation.get("tags", ()))
        for path, item in _app().openapi()["paths"].items() for method, operation in item.items()
    }


def _refused(tool: str) -> bool:
    toolset_id, name = tool.split("__", 1)
    return never_tool(toolset_id, name)


def _curated(*, never: bool) -> set[str]:
    """The hand-written tools of the routes that are never a page's, or of the others."""
    tags = _operations()
    return {
        tool for row in coverage_projection(_app()) if row.state == "curated" for tool in row.tool_ids
        if never_route(row.method, row.path, tags[(row.method, row.path)]) is never
    }


def test_every_tag_is_in_one_of_the_lists() -> None:
    used = frozenset().union(*_operations().values())
    assert used == OPEN_TAGS | SETUP_TAGS | NEVER_TAGS
    assert len(used) == len(OPEN_TAGS) + len(SETUP_TAGS) + len(NEVER_TAGS)


def test_every_route_named_in_a_list_exists() -> None:
    assert NEVER_ROUTES | OPEN_ROUTES | OPEN_SETUP_ROUTES <= _operations().keys()
    assert {key for key, tags in _operations().items() if not tags} == OPEN_ROUTES


def test_a_new_router_or_a_route_without_a_tag_is_refused() -> None:
    assert never_route("GET", "/v1/something", {"something new"})
    assert never_route("GET", "/v1/something", {"agents", "something new"})
    assert never_route("GET", "/v1/something", ())
    assert not never_route("GET", "/v1/something", {"agents"})


def test_the_setup_is_read_and_never_changed() -> None:
    setup = {key: tags for key, tags in _operations().items() if tags & SETUP_TAGS and not tags & NEVER_TAGS}
    open_to_pages = {key for key, tags in setup.items() if not never_route(*key, tags)}
    assert {(method, path) for method, path in open_to_pages if method != "GET" and not path.endswith("/find")} == OPEN_SETUP_ROUTES
    assert {("GET", "/v1/toolsets"), ("POST", "/v1/toolsets/find"), ("GET", "/v1/secrets")} <= open_to_pages
    assert never_route("POST", "/v1/toolsets/{toolset_id}/anything_new", {"toolsets"})
    assert never_route("PUT", "/v1/agents/{agent_id}/model", {"agents", "model_profiles"})


def test_nobody_is_let_in_by_a_page() -> None:
    changes = [key for key, tags in _operations().items() if "access" in key[1] and key[0] != "GET" and not never_route(*key, tags)]
    assert changes == []


def test_no_open_address_speaks_of_who_gets_in() -> None:
    telling = {key for key, tags in _operations().items() if _TELLING.search(key[1]) and not never_route(*key, tags)}
    assert telling == _OPEN_ALL_THE_SAME


def test_a_tool_of_a_closed_route_is_closed_too() -> None:
    assert {tool for tool in _curated(never=True) if not _refused(tool)} == set()


def test_every_tool_without_a_route_is_decided_about() -> None:
    tools = {f"{toolset_id}__{tool.id}" for toolset_id, by_name in built_in_tools().items() for tool in by_name.values()}
    without_a_route = tools - _curated(never=True) - _curated(never=False)
    assert {tool for tool in without_a_route if not _refused(tool)} == _OPEN_WITHOUT_A_ROUTE
    assert tools >= NEVER_TOOLS


def test_the_old_name_of_a_toolset_opens_nothing() -> None:
    assert never_tool("_system", "set_active_object_store")
    assert never_tool("system", "set_active_object_store")
    assert not never_tool("system", "invoke_agent")


def test_the_code_of_a_tool_is_refused_the_tools_made_from_these_routes(monkeypatch) -> None:
    """``never_tool`` names hand-written tools only; one made from a route is judged by its route."""
    made = _app().state.generated_route_toolsets
    monkeypatch.setattr(route_tools, "_LATEST_SNAPSHOT", made)
    routes = {f"{item.tool.toolset_id}__{item.tool.id}": (item.method, item.path) for item in made.operations}
    tags = _operations()
    refused = {tool for tool in routes if _out_of_reach(tool)}
    assert refused == {tool for tool, route in routes.items() if never_route(*route, tags[route])}
    assert {"setup__seed_now", "toolsets__put_access", "waits__post_cancel_wait"} <= refused
