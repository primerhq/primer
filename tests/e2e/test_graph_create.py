"""End-to-end: which graphs a create accepts, what it keeps of them, and what ``/status`` says about their references.

A create checks referential integrity only, so a draft that could not run is stored; whether it can run is asked when a
session starts.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import httpx
import pytest

from tests._support.graph_rows import (
    agent_env,
    agent_node,
    begin,
    check_issues,
    edge,
    end,
    graph,
    graph_node,
    status_of,
    stored,
    tag,
)
from tests._support.session_rows import graph_body

GHOST_AGENT = "agent-that-is-not-there"
GHOST_GRAPH = "graph-that-is-not-there"
ITSELF = "<the graph's own id>"
LINES = "line-1\nline-2\twith-tab\ncontrol-x01:\x01:end-x01\nline-3"
BROKEN_TEMPLATE = "{{ unclosed_variable"
NO_ROUTER = "router-that-is-not-registered"
ODD_IDS = ["x", "ノード", "n" * 200, " ws "]
CASE_IDS = ["end", " ", "End", "END"]
MANY_IDS = [f"n{i:03d}" for i in range(100)]
CHAIN_IDS = [f"n{i:03d}" for i in range(200)]


@pytest.fixture(scope="module")
def agent_id(shared_client: httpx.Client) -> Iterator[str]:
    with agent_env(shared_client) as (_, made):
        yield made


def _ids(got: dict) -> list[str]:
    return [n["id"] for n in got["nodes"]]


def _pairs(got: dict) -> list[tuple[str, str]]:
    return [(e["from_node"], e["to_node"]) for e in got["edges"]]


def _agents(g: str, agent: str, ids: list[str], targets: list[tuple[str, str]], **fields: object) -> dict:
    """``start``, one agent node per id, ``done``, joined as ``targets`` says."""
    nodes = [begin(), *(agent_node(i, agent) for i in ids), end()]
    return graph(g, *nodes, edges=[edge(a, b) for a, b in targets], **fields)


def _ok(row_id: str, body: Callable, read: Callable, want: object, *, missing: tuple[str, ...] = ()) -> object:
    return pytest.param(body, read, want, missing, id=row_id)


ACCEPTED = [
    _ok(
        "two_end_nodes",
        lambda g, a: graph(
            g, begin(), agent_node("n1", a), end("end-a"), end("end-b"),
            edges=[edge("start", "n1"), edge("n1", "end-a"), edge("n1", "end-b")],
        ),
        lambda got: [n["id"] for n in got["nodes"] if n["kind"] == "end"],
        ["end-a", "end-b"],
    ),
    _ok(
        "edge_from_a_node_to_itself",
        lambda g, a: _agents(g, a, ["n1"], [("start", "n1"), ("n1", "n1"), ("n1", "done")]),
        _pairs,
        [("start", "n1"), ("n1", "n1"), ("n1", "done")],
    ),
    _ok("begin_straight_to_end", lambda g, a: graph(g, begin(), end()), _ids, ["start", "done"]),
    _ok(
        "cycle_without_a_cap",
        lambda g, a: _agents(g, a, ["n1", "n2"], [("start", "n1"), ("n1", "n2"), ("n2", "n1"), ("n2", "done")]),
        lambda got: (got["max_iterations"], _pairs(got)),
        (None, [("start", "n1"), ("n1", "n2"), ("n2", "n1"), ("n2", "done")]),
    ),
    _ok("cap_of_one", lambda g, a: graph_body(g, a, max_iterations=1), lambda got: got["max_iterations"], 1),
    _ok(
        "cap_above_32_bits",
        lambda g, a: graph_body(g, a, max_iterations=2**31),
        lambda got: got["max_iterations"],
        2**31,
    ),
    _ok("cap_of_null", lambda g, a: graph_body(g, a, max_iterations=None), lambda got: got["max_iterations"], None),
    _ok(
        "router_that_is_not_registered",
        lambda g, a: graph(
            g, begin(), agent_node("n1", a), end(), max_iterations=10,
            edges=[
                edge("start", "n1"),
                {"kind": "conditional", "from_node": "n1", "router": {"kind": "callable", "callable_id": NO_ROUTER}},
            ],
        ),
        lambda got: [
            (e["from_node"], e["router"]["kind"], e["router"]["callable_id"])
            for e in got["edges"] if e["kind"] == "conditional"
        ],
        [("n1", "callable", NO_ROUTER)],
    ),
    _ok(
        "missing_agent",
        lambda g, a: graph_body(g, GHOST_AGENT),
        lambda got: got["nodes"][1]["agent_id"],
        GHOST_AGENT,
        missing=(GHOST_AGENT,),
    ),
    _ok(
        "missing_sub_graph",
        lambda g, a: graph(g, begin(), graph_node("sub", GHOST_GRAPH), end()),
        _ids,
        ["start", "sub", "done"],
        missing=(GHOST_GRAPH,),
    ),
    _ok(
        "missing_agent_and_missing_sub_graph",
        lambda g, a: graph(g, begin(), agent_node("n1", GHOST_AGENT), graph_node("n2", GHOST_GRAPH), end()),
        _ids,
        ["start", "n1", "n2", "done"],
        missing=(GHOST_AGENT, GHOST_GRAPH),
    ),
    _ok(
        "agent_beside_a_missing_sub_graph",
        lambda g, a: graph(g, begin(), agent_node("an", a), graph_node("sn", GHOST_GRAPH), end()),
        lambda got: sorted(n["kind"] for n in got["nodes"]),
        ["agent", "begin", "end", "graph"],
        missing=(GHOST_GRAPH,),
    ),
    _ok(
        "names_itself_as_its_agent",
        lambda g, a: graph_body(g, g),
        _ids,
        ["begin", "n1", "end"],
        missing=(ITSELF,),
    ),
    _ok(
        "unusual_node_ids",
        lambda g, a: _agents(g, a, ODD_IDS, [("start", ODD_IDS[0]), *((i, "done") for i in ODD_IDS)]),
        _ids,
        ["start", *ODD_IDS, "done"],
    ),
    _ok(
        "reserved_looking_node_ids",
        lambda g, a: graph(
            g, begin("begin_node"), agent_node("main", a), agent_node("_internal", a), end("end_node"),
            edges=[edge("begin_node", "main"), edge("main", "end_node"), edge("_internal", "end_node")],
        ),
        _ids,
        ["begin_node", "main", "_internal", "end_node"],
    ),
    _ok(
        "node_ids_that_differ_by_case_or_space",
        lambda g, a: graph(g, *(agent_node(i, a) for i in CASE_IDS), edges=[], entry_node_id="end"),
        _ids,
        CASE_IDS,
    ),
    _ok("empty_description", lambda g, a: graph_body(g, a, description=""), lambda got: got["description"], ""),
    _ok(
        "control_characters_in_the_description",
        lambda g, a: graph_body(g, a, description=LINES),
        lambda got: got["description"],
        LINES,
    ),
    _ok(
        "template_that_does_not_parse",
        lambda g, a: graph(g, begin(), agent_node("n1", a, input_template=BROKEN_TEMPLATE), end()),
        lambda got: got["nodes"][1]["input_template"],
        BROKEN_TEMPLATE,
    ),
    _ok("no_nodes_at_all", lambda g, a: graph(g), lambda got: (got["nodes"], got["edges"]), ([], [])),
    _ok("no_begin_node", lambda g, a: graph(g, agent_node("n1", a), end()), _ids, ["n1", "done"]),
    _ok(
        "a_hundred_agent_nodes",
        lambda g, a: _agents(g, a, MANY_IDS, [("start", MANY_IDS[0]), *((i, "done") for i in MANY_IDS)]),
        _ids,
        ["start", *MANY_IDS, "done"],
    ),
    _ok(
        "a_chain_of_two_hundred_nodes",
        lambda g, a: graph(g, begin("n000"), *(agent_node(i, a) for i in CHAIN_IDS[1:-1]), end("n199")),
        lambda got: (_ids(got), len(got["edges"]), [n["id"] for n in got["nodes"] if n["kind"] == "begin"]),
        (CHAIN_IDS, 199, ["n000"]),
    ),
    _ok(
        "agent_node_with_a_stray_graph_id",
        lambda g, a: graph(g, begin(), agent_node("n1", a, graph_id="should-not-be-here"), end()),
        lambda got: (got["nodes"][1]["kind"], "graph_id" in got["nodes"][1]),
        ("agent", False),
    ),
    _ok(
        "the_same_edge_twice",
        lambda g, a: _agents(g, a, ["n1"], [("start", "n1"), ("n1", "done"), ("n1", "done")]),
        _pairs,
        [("start", "n1"), ("n1", "done"), ("n1", "done")],
    ),
    _ok(
        "nodes_no_edge_reaches",
        lambda g, a: _agents(g, a, ["n1", "n2"], [("start", "done")]),
        lambda got: (len(got["edges"]), len(got["nodes"])),
        (1, 4),
    ),
]


@pytest.mark.parametrize(("body", "read", "want", "missing"), ACCEPTED)
async def test_an_accepted_graph_is_stored_as_sent(
    client: httpx.AsyncClient, agent_id: str, body: Callable, read: Callable, want: object, missing: tuple[str, ...],
) -> None:
    graph_id = f"graph-{tag()}"
    async with stored(client, "/v1/graphs", body(graph_id, agent_id)):
        got = await client.get(f"/v1/graphs/{graph_id}")
        assert got.status_code == 200, got.text
        assert read(got.json()) == want
        status = await status_of(client, "graphs", graph_id)
        check_issues(status, *(graph_id if name == ITSELF else name for name in missing))
        assert agent_id not in " ".join(status["issues"]), status


def _refused(row_id: str, body: Callable, fragment: str) -> object:
    return pytest.param(body, fragment, id=row_id)


def _branch(target: str) -> dict:
    return {"conditions": [], "to_node": target}


REFUSED = [
    _refused(
        "edge_to_an_unknown_node",
        lambda g, a: _agents(g, a, ["n1"], [("start", "n1"), ("n1", "no-such-node")]),
        "no-such-node",
    ),
    _refused("edge_from_an_unknown_node", lambda g, a: _agents(g, a, ["n1"], [("ghost", "done")]), "ghost"),
    _refused(
        "router_branch_to_an_unknown_node",
        lambda g, a: graph(
            g, begin(),
            agent_node("n1", a, response_format={"type": "object", "properties": {"action": {"type": "string"}}}),
            end(),
            edges=[
                edge("start", "n1"),
                {
                    "kind": "conditional",
                    "from_node": "n1",
                    "router": {"kind": "json_path", "branches": [_branch("done"), _branch("ghost-not-a-node")]},
                },
            ],
        ),
        "ghost-not-a-node",
    ),
    _refused("cap_of_zero", lambda g, a: graph_body(g, a, max_iterations=0), "max_iterations"),
    _refused("cap_below_zero", lambda g, a: graph_body(g, a, max_iterations=-5), "max_iterations"),
    _refused("empty_node_id", lambda g, a: _agents(g, a, [""], [("start", "done")]), "at least 1"),
    _refused(
        "two_nodes_with_one_id",
        lambda g, a: _agents(g, a, ["n1", "n1"], [("start", "n1"), ("n1", "done")]),
        "duplicate node id",
    ),
]


@pytest.mark.parametrize(("body", "fragment"), REFUSED)
async def test_a_refused_graph_is_not_stored(
    client: httpx.AsyncClient, agent_id: str, body: Callable, fragment: str,
) -> None:
    graph_id = f"graph-{tag()}"
    r = await client.post("/v1/graphs", json=body(graph_id, agent_id))
    assert r.status_code == 422, r.text
    assert r.json()["type"] == "/errors/validation-error", r.text
    assert fragment in r.text, r.text
    got = await client.get(f"/v1/graphs/{graph_id}")
    assert got.status_code == 404, got.text


def _one_level_only(g: str, agent: str) -> tuple[list[dict], dict[str, tuple[str, ...]]]:
    sub, top = f"{g}-sub", f"{g}-top"
    nodes = [begin(), agent_node("missing_node", GHOST_AGENT), graph_node("sub_node", sub), end()]
    return [graph_body(sub, agent), graph(top, *nodes)], {top: (GHOST_AGENT,)}


def _sub_graphs_of_each_other(g: str, agent: str) -> tuple[list[dict], dict[str, tuple[str, ...]]]:
    a, b = f"{g}-a", f"{g}-b"
    bodies = [
        graph(a, begin(), graph_node("subB", b), end()),
        graph(b, begin(), graph_node("subA", a), end()),
    ]
    return bodies, {a: (), b: ()}


def _broken_two_levels_down(g: str, agent: str) -> tuple[list[dict], dict[str, tuple[str, ...]]]:
    a, b, c = f"{g}-a", f"{g}-b", f"{g}-c"
    bodies = [
        graph(c, begin(), agent_node("n_c", GHOST_AGENT), end()),
        graph(b, begin(), graph_node("n_b", c), end()),
        graph(a, begin(), graph_node("n_a", b), end()),
    ]
    return bodies, {a: ()}


@pytest.mark.parametrize(
    "rows",
    [_one_level_only, _sub_graphs_of_each_other, _broken_two_levels_down],
    ids=["status_reads_one_level", "sub_graphs_of_each_other", "broken_two_levels_down"],
)
async def test_status_of_graphs_that_use_sub_graphs(
    client: httpx.AsyncClient, agent_id: str, rows: Callable,
) -> None:
    bodies, expected = rows(f"graph-{tag()}", agent_id)
    async with stored(client, "/v1/graphs", *bodies):
        for graph_id, missing in expected.items():
            check_issues(await status_of(client, "graphs", graph_id), *missing)
        # Two graphs that name each other block each other's delete until one lets go.
        await client.put(f"/v1/graphs/{bodies[0]['id']}", json=graph(bodies[0]["id"]))
