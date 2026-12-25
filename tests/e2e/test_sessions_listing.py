"""Listing and finding sessions across workspaces: filters, predicates, ordering and cursor walks, on one set."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

import httpx
import pytest

from tests._support.session_rows import (
    agent_binding,
    agent_body,
    all_of,
    compare,
    eq,
    graph_binding,
    graph_body,
    session_env,
)
from tests._support.workspace_rows import created

# The sessions of the first workspace, in the order they are made. The server makes the ``main`` one with the workspace.
FIRST = ("main", "a1", "cancelled", "b1", "child", "grandchild", "g1", "h1")
OTHER = ("far_main", "far_cancelled", "far_b", "far_g")
CANCELLED = ("cancelled", "far_cancelled")


@dataclass(frozen=True)
class World:
    """``names``: ids by name (``ws``, ``other``, ``gone``, agents ``a``/``b``, graphs ``g``/``h``, each session)."""

    names: MappingProxyType
    rows: MappingProxyType
    a1_created_at: str

    def keys(self, items: list[dict]) -> list[str]:
        """The session keys of ``items`` in their order; a session this world did not make keeps its id."""
        by_id = {self.names[k]: k for k in (*FIRST, *OTHER)}
        return [by_id.get(item["id"], item["id"]) for item in items]


def _seed(client: httpx.Client, ids: dict[str, str]) -> str:
    """Make every session of the world into ``ids`` and cancel two; returns when ``a1`` was made."""
    made: dict[str, str] = {}

    def make(key: str, workspace: str, binding: dict, **fields: Any) -> None:
        body = {"binding": binding, "auto_start": False, **fields}
        row = created(client.post(f"/v1/workspaces/{ids[workspace]}/sessions", json=body))
        ids[key] = row["id"]
        made[key] = row["created_at"]

    make("a1", "ws", agent_binding(ids["a"]))
    make("cancelled", "ws", agent_binding(ids["a"]))
    make("b1", "ws", agent_binding(ids["b"]))
    make("child", "ws", agent_binding(ids["a"]), parent_session_id=ids["a1"])
    make("grandchild", "ws", agent_binding(ids["a"]), parent_session_id=ids["child"])
    make("g1", "ws", graph_binding(ids["g"]))
    make("h1", "ws", graph_binding(ids["h"]))
    make("far_cancelled", "other", agent_binding(ids["a"]))
    make("far_b", "other", agent_binding(ids["b"]))
    make("far_g", "other", graph_binding(ids["g"]))
    make("gone_session", "gone", agent_binding(ids["a"]))
    for key, workspace in (("cancelled", "ws"), ("far_cancelled", "other"), ("gone_session", "gone")):
        r = client.post(f"/v1/workspaces/{ids[workspace]}/sessions/{ids[key]}/cancel")
        assert r.status_code == 200, r.text
    return made["a1"]


def _expected_rows(ids: dict[str, str]) -> dict[str, tuple]:
    """What :func:`_seen` must report for each key."""
    targets = {key: ("agent", ids["a"]) for key in (*FIRST, *OTHER)}
    targets |= {key: ("agent", "primer") for key in ("main", "far_main")}
    targets |= {key: ("agent", ids["b"]) for key in ("b1", "far_b")}
    targets |= {key: ("graph", ids["g"]) for key in ("g1", "far_g")}
    targets |= {"h1": ("graph", ids["h"])}
    return {
        key: ("ended", "cancelled", *target) if key in CANCELLED else ("created", None, *target)
        for key, target in targets.items()
    }


@pytest.fixture(scope="module")
def world(shared_client: httpx.Client, tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    client = shared_client
    with session_env(client, tmp_path_factory.mktemp("listing")) as env:
        tag = uuid.uuid4().hex[:12]
        ids = {"a": env.agent_id, "b": f"agent-b-{tag}", "g": f"graph-g-{tag}", "h": f"graph-h-{tag}"}
        workspaces: list[str] = []
        try:
            created(client.post("/v1/agents", json=agent_body(ids["b"], env.provider_id)))
            for key in ("g", "h"):
                created(client.post("/v1/graphs", json=graph_body(ids[key], ids["a"])))
            for key in ("ws", "other", "gone"):
                body = {"template_id": env.template_id}
                ids[key] = created(client.post("/v1/workspaces", json=body))["id"]
                workspaces.append(ids[key])
            for key, workspace in (("main", "ws"), ("far_main", "other")):
                (row,) = client.get("/v1/sessions", params={"workspace_id": ids[workspace]}).json()["items"]
                ids[key] = row["id"]
            a1_created_at = _seed(client, ids)
            assert client.delete(f"/v1/workspaces/{ids['gone']}").status_code == 204
            yield World(MappingProxyType(ids), MappingProxyType(_expected_rows(ids)), a1_created_at)
        finally:
            for workspace in workspaces:
                client.delete(f"/v1/workspaces/{workspace}")
            for key in ("g", "h"):
                client.delete(f"/v1/graphs/{ids[key]}")
            client.delete(f"/v1/agents/{ids['b']}")


def _seen(world: World, items: list[dict]) -> dict[str, tuple]:
    """Each returned session as ``(status, ended_reason, kind, agent or graph)`` under its key."""
    return {
        key: (
            item["status"],
            item["ended_reason"],
            item["binding"]["kind"],
            item["binding"].get("agent_id") or item["binding"].get("graph_id"),
        )
        for key, item in zip(world.keys(items), items, strict=True)
    }


@pytest.mark.parametrize("query, expected", [
    pytest.param({"workspace_id": "{ws}"}, FIRST, id="one-workspace"),
    pytest.param({"agent_id": "{a}", "status": "created"}, ("a1", "child", "grandchild"), id="agent-and-created"),
    pytest.param({"agent_id": "{a}", "status": "ended"}, CANCELLED, id="agent-and-ended"),
    pytest.param(
        {"workspace_id": "{ws}", "agent_id": "{a}", "status": "created"}, ("a1", "child", "grandchild"),
        id="workspace-agent-and-status",
    ),
    pytest.param({"parent_session_id": "{a1}"}, ("child",), id="direct-children-only"),
    pytest.param({"agent_id": "missing-{ws}"}, (), id="no-such-agent"),
    pytest.param({"graph_id": "missing-{ws}"}, (), id="no-such-graph"),
])
async def test_the_list_filters(
    client: httpx.AsyncClient, world: World, query: dict[str, str], expected: tuple[str, ...],
) -> None:
    params = {key: value.format(**world.names) for key, value in query.items()}
    r = await client.get("/v1/sessions", params={**params, "limit": 50, "offset": 0})
    assert r.status_code == 200, r.text
    assert _seen(world, r.json()["items"]) == {key: world.rows[key] for key in expected}


async def test_the_running_filter_returns_only_running_sessions(client: httpx.AsyncClient, world: World) -> None:
    r = await client.get("/v1/sessions", params={"status": "running"})
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert all(item["status"] == "running" for item in items), items
    assert not {world.names[k] for k in (*FIRST, *OTHER)} & {item["id"] for item in items}


Predicate = Callable[[World], dict]


def _first(*extra: tuple[str, str, Any]) -> Predicate:
    """The first workspace's sessions, narrowed by ``(op, field, value)`` terms."""
    return lambda w: all_of(eq("workspace_id", w.names["ws"]), *[compare(*term) for term in extra])


@pytest.mark.parametrize("predicate, expected", [
    pytest.param(_first(), FIRST, id="one-workspace"),
    pytest.param(
        _first(("=", "binding.kind", "agent")), ("main", "a1", "cancelled", "b1", "child", "grandchild"),
        id="agent-bound",
    ),
    pytest.param(_first(("=", "binding.kind", "graph")), ("g1", "h1"), id="graph-bound"),
    pytest.param(
        lambda w: all_of(_first(("=", "binding.kind", "graph"))(w), eq("binding.graph_id", w.names["g"])), ("g1",),
        id="workspace-kind-and-graph",
    ),
    pytest.param(
        lambda w: all_of(eq("binding.kind", "agent"), eq("binding.agent_id", w.names["b"])), ("b1", "far_b"),
        id="kind-and-agent",
    ),
    pytest.param(lambda w: eq("id", w.names["cancelled"]), ("cancelled",), id="a-cancelled-row-reads-ended"),
    pytest.param(_first((">", "turn_no", -1)), FIRST, id="turn-above-minus-one"),
    pytest.param(_first(("=", "turn_no", 0)), FIRST, id="turn-zero"),
    pytest.param(lambda w: eq("turn_no", 9223372036854775807), (), id="turn-int64-max"),
    pytest.param(_first(("=", "cancel_requested", False)), FIRST, id="cancel-not-requested"),
    pytest.param(lambda w: _first((">", "created_at", w.a1_created_at))(w), FIRST[2:], id="created-after-a1"),
    pytest.param(lambda w: _first((">=", "created_at", w.a1_created_at))(w), FIRST[1:], id="created-from-a1-on"),
    pytest.param(lambda w: eq("workspace_id", w.names["gone"]), (), id="a-deleted-workspace"),
])
async def test_find_returns_the_matching_sessions(
    client: httpx.AsyncClient, world: World, predicate: Predicate, expected: tuple[str, ...],
) -> None:
    body = {"predicate": predicate(world), "page": {"kind": "offset", "offset": 0, "length": 50}}
    r = await client.post("/v1/sessions/find", json=body)
    assert r.status_code == 200, r.text
    assert _seen(world, r.json()["items"]) == {key: world.rows[key] for key in expected}


async def test_a_cancelled_session_did_not_ask_for_a_cancel(client: httpx.AsyncClient, world: World) -> None:
    r = await client.get(f"/v1/sessions/{world.names['cancelled']}")
    assert r.status_code == 200, r.text
    assert r.json()["cancel_requested"] is False


def _deep(levels: int) -> dict:
    nested: dict = eq("id", "no-such-session")
    for _ in range(levels):
        nested = {"kind": "and", "predicates": [nested]}
    return nested


@pytest.mark.parametrize("method, url, body, status, error", [
    pytest.param("GET", "/v1/sessions?status=", None, 422, "/errors/validation-error", id="empty-status"),
    pytest.param(
        "POST", "/v1/sessions/find", {"predicate": eq("attempt_count", 0), "page": {"kind": "offset", "length": 5}},
        400, "/errors/bad-request", id="a-field-sessions-do-not-have",
    ),
    pytest.param(
        "POST", "/v1/sessions/find", {"predicate": _deep(50), "page": {"kind": "offset", "length": 5}},
        422, "/errors/validation-error", id="50-levels-of-an-unknown-predicate-kind",
    ),
])
async def test_a_refused_query(
    client: httpx.AsyncClient, method: str, url: str, body: dict | None, status: int, error: str,
) -> None:
    r = await client.request(method, url, json=body)
    assert r.status_code == status, r.text
    envelope = r.json()
    assert envelope["type"] == error, envelope
    assert {"title", "status", "detail"} <= envelope.keys()


@pytest.mark.parametrize("direction", ["asc", "desc"])
async def test_order_by_creation_time(client: httpx.AsyncClient, world: World, direction: str) -> None:
    expected = list(FIRST) if direction == "asc" else list(reversed(FIRST))
    listed = await client.get(
        "/v1/sessions", params={"workspace_id": world.names["ws"], "order_by": f"created_at:{direction}", "limit": 50},
    )
    assert listed.status_code == 200, listed.text
    assert world.keys(listed.json()["items"]) == expected
    found = await client.post("/v1/sessions/find", json={
        "predicate": _first()(world),
        "order_by": [{"field": "created_at", "direction": direction}],
        "page": {"kind": "offset", "offset": 0, "length": 50},
    })
    assert found.status_code == 200, found.text
    assert world.keys(found.json()["items"]) == expected


@pytest.mark.parametrize("direction", ["asc", "desc"])
async def test_order_by_a_number_keeps_every_session(client: httpx.AsyncClient, world: World, direction: str) -> None:
    r = await client.post("/v1/sessions/find", json={
        "predicate": _first()(world),
        "order_by": [{"field": "turn_no", "direction": direction}],
        "page": {"kind": "offset", "offset": 0, "length": 50},
    })
    assert r.status_code == 200, r.text
    assert sorted(world.keys(r.json()["items"])) == sorted(FIRST)


@pytest.mark.parametrize("predicate, order_by, expected", [
    pytest.param(_first(), None, FIRST, id="one-workspace"),
    pytest.param(
        lambda w: all_of(eq("status", "created"), compare("in", "workspace_id", [w.names["ws"], w.names["other"]])),
        None, ("main", "a1", "b1", "child", "grandchild", "g1", "h1", "far_main", "far_b", "far_g"),
        id="status-in-two-workspaces",
    ),
    pytest.param(
        _first(("=", "binding.kind", "agent")), [{"field": "created_at", "direction": "desc"}],
        ("grandchild", "child", "b1", "cancelled", "a1", "main"), id="newest-first",
    ),
])
async def test_a_cursor_walk_returns_each_session_once(
    client: httpx.AsyncClient, world: World, predicate: Predicate, order_by: list[dict] | None,
    expected: tuple[str, ...],
) -> None:
    seen: list[dict] = []
    cursor: str | None = None
    for _ in range(10):
        body = {"predicate": predicate(world), "page": {"kind": "cursor", "cursor": cursor, "length": 3}}
        r = await client.post("/v1/sessions/find", json=body if order_by is None else {**body, "order_by": order_by})
        assert r.status_code == 200, r.text
        page = r.json()
        assert page["kind"] == "cursor", page
        seen.extend(page["items"])
        cursor = page.get("next_cursor")
        if cursor is None:
            break
    else:
        pytest.fail(f"the walk did not end: {world.keys(seen)}")
    keys = world.keys(seen)
    if order_by is None:
        assert sorted(keys) == sorted(expected)
    else:
        assert keys == list(expected)
