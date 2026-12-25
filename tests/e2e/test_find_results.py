"""What ``POST /v1/<entity>/find`` returns for a predicate the server accepts: which rows, and in which order."""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest

from tests._support.e2e_bodies import toolset_body
from tests._support.find_rows import field, like, offset_page, or_, pred, value
from tests._support.graph_rows import tag
from tests._support.model_profiles import agent_model, seed_llm_provider
from tests._support.session_rows import all_of, compare, eq
from tests._support.workspace_rows import created

P = f"ft-{tag()}"
ENDING = f"-end-{P[3:]}"
ONE_CHARACTER = ["a", "b", "c", "d", "1", "3"]
ORDERED = ["o-a", "o-b", "o-c", "o-d", "o-e"]
ENDS = [f"1{ENDING}", f"2{ENDING}", f"3{ENDING}"]
NAMES = [*ONE_CHARACTER, "aa", "22", "alpha", "select-x", "from-y", *ORDERED, *ENDS]


def rid(name: str) -> str:
    return f"{P}-{name}"


SEEDED = {rid(n) for n in NAMES}
EVERY = like(f"{P}-%")
ONE = like(f"{P}-_")
IN_ORDER = like(f"{P}-o-_")  # exactly the ORDERED rows


def _ne(name: str) -> dict:
    return compare("!=", "id", rid(name))


def _or_of_ands() -> dict:
    layer = [eq("id", f"none-match-{n}-{P}") for n in range(32)]
    for join in (all_of, or_, all_of, or_, all_of):
        layer = [join(layer[n], layer[n + 1]) for n in range(0, len(layer), 2)]
    return layer[0]


@pytest.fixture(scope="module")
def seeded(shared_client: httpx.Client) -> Iterator[None]:
    made: list[str] = []
    try:
        for name in NAMES:
            created(shared_client.post("/v1/toolsets", json=toolset_body(rid(name))))
            made.append(rid(name))
        yield
    finally:
        for entity_id in made:
            shared_client.delete(f"/v1/toolsets/{entity_id}")


# (id, predicate, the names of exactly the seeded rows that come back)
RESULTS = [
    ("eq", eq("id", rid("b")), ["b"]),
    ("ne", all_of(ONE, _ne("a")), ["b", "c", "d", "1", "3"]),
    ("ne-empty-string", all_of(IN_ORDER, compare("!=", "id", "")), ORDERED),
    ("gt", all_of(IN_ORDER, compare(">", "id", rid("o-b"))), ["o-c", "o-d", "o-e"]),
    ("ge", all_of(IN_ORDER, compare(">=", "id", rid("o-b"))), ["o-b", "o-c", "o-d", "o-e"]),
    ("lt", all_of(IN_ORDER, compare("<", "id", rid("o-b"))), ["o-a"]),
    ("le-keeps-the-boundary", all_of(IN_ORDER, compare("<=", "id", rid("o-b"))), ["o-a", "o-b"]),
    ("in-two", compare("in", "id", [rid("a"), rid("b")]), ["a", "b"]),
    ("in-one", compare("in", "id", [rid("b")]), ["b"]),
    ("in-none", compare("in", "id", []), []),
    ("in-a-thousand", compare("in", "id", [rid("a"), rid("b"), rid("c"), *(f"non-matching-{n}" for n in range(997))]),
     ["a", "b", "c"]),
    ("and-narrows", all_of(EVERY, eq("id", rid("b"))), ["b"]),
    ("and-of-the-same-clause-twice", all_of(IN_ORDER, IN_ORDER), ORDERED),
    ("and-of-an-in", all_of(IN_ORDER, compare("in", "id", [rid("o-a"), rid("o-b")])), ["o-a", "o-b"]),
    ("or-of-two-rows", or_(eq("id", rid("a")), eq("id", rid("c"))), ["a", "c"]),
    ("or-of-a-like-and-a-row", or_(IN_ORDER, eq("id", rid("a"))), ["a", *ORDERED]),
    ("or-inside-and-with-ne",
     all_of(IN_ORDER, or_(eq("id", rid("o-b")), all_of(_ne("o-c"), _ne("o-d")))),
     ["o-a", "o-b", "o-e"]),
    ("four-levels-deep",
     all_of(IN_ORDER, or_(eq("id", rid("o-a")), all_of(_ne("o-b"), or_(eq("id", rid("o-c")), _ne("o-d"))))),
     ["o-a", "o-c", "o-e"]),
    ("or-of-ands-five-deep", _or_of_ands(), []),
    ("ten-ands-deep", all_of(*[IN_ORDER] * 10), ORDERED),
    ("like-percent-after-the-prefix", EVERY, NAMES),
    ("like-percent-before-the-suffix", like(f"%{ENDING}"), ENDS),
    ("like-underscore-is-one-character", ONE, ONE_CHARACTER),
    ("like-keyword-stays-a-value", all_of(EVERY, like("%select%")), ["select-x"]),
    ("like-is-case-sensitive", like(f"{P.upper()}%"), []),
    ("like-empty-pattern", like(""), []),
    ("like-null", like(None), []),
    ("like-ten-thousand-characters", like("x" * 10_000), []),
    ("like-escaped-percent", like(f"{P}-\\%pct\\%"), []),
    ("eq-null", eq("id", None), []),
    ("field-against-field", all_of(EVERY, pred("=", field("id"), field("provider"))), []),
    ("value-on-the-left", pred("=", value(rid("b")), field("id")), ["b"]),
]


@pytest.mark.parametrize("predicate, names", [row[1:] for row in RESULTS], ids=[row[0] for row in RESULTS])
async def test_find_returns_exactly_the_matching_rows(
    client: httpx.AsyncClient, seeded: None, predicate: dict, names: list[str],
) -> None:
    for _ in range(2):  # the same request twice answers the same
        r = await client.post("/v1/toolsets/find", json={"predicate": predicate, "page": offset_page()})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["kind"] == "offset"
        assert sorted(x["id"] for x in body["items"]) == sorted(rid(n) for n in names)


@pytest.mark.parametrize(
    "order_by, names",
    [
        ([{"field": "id", "direction": "asc"}], ORDERED),
        ([{"field": "id", "direction": "desc"}], ORDERED[::-1]),
        ([], ORDERED),
    ],
    ids=["ascending", "descending", "empty-order-by-is-ascending"],
)
async def test_find_returns_the_rows_in_the_asked_order(
    client: httpx.AsyncClient, seeded: None, order_by: list, names: list[str],
) -> None:
    body = {"predicate": IN_ORDER, "page": offset_page(), "order_by": order_by}
    for _ in range(2):
        r = await client.post("/v1/toolsets/find", json=body)
        assert r.status_code == 200, r.text
        assert [x["id"] for x in r.json()["items"]] == [rid(n) for n in names]


async def test_no_predicate_a_null_one_and_a_bare_percent_list_every_row(
    client: httpx.AsyncClient, seeded: None,
) -> None:
    seen: list[set[str]] = []
    for extra in ({}, {"predicate": None}, {"predicate": like("%")}):
        r = await client.post("/v1/toolsets/find", json={**extra, "page": offset_page(200)})
        assert r.status_code == 200, r.text
        body = r.json()
        assert (body["kind"], body["offset"]) == ("offset", 0)
        assert body["length"] == len(body["items"]) <= body["total"]
        ids = {x["id"] for x in body["items"]}
        assert SEEDED <= ids
        seen.append(ids)
    assert seen[0] == seen[1]


async def test_an_injection_shaped_value_stays_a_value(client: httpx.AsyncClient, seeded: None) -> None:
    attack = like(f"{P}-; DROP TABLE toolsets; --")
    r = await client.post("/v1/toolsets/find", json={"predicate": attack, "page": offset_page()})
    assert r.status_code == 200, r.text
    assert r.json()["items"] == []

    after = await client.post("/v1/toolsets/find", json={"predicate": EVERY, "page": offset_page()})
    assert after.status_code == 200, after.text
    assert {x["id"] for x in after.json()["items"]} == SEEDED


async def test_a_hundred_ands_deep_is_answered_or_refused_cleanly(client: httpx.AsyncClient, seeded: None) -> None:
    r = await client.post("/v1/toolsets/find", json={"predicate": all_of(*[IN_ORDER] * 100), "page": offset_page()})
    assert r.status_code in (200, 400, 422), r.text
    assert r.json().get("type") != "/errors/internal", r.text
    if r.status_code == 200:
        assert sorted(x["id"] for x in r.json()["items"]) == [rid(n) for n in ORDERED]


# Values the session table answers although they do not look like the column's type.
@pytest.mark.parametrize(
    "predicate",
    [
        compare(">", "turn_no", True),
        compare("~=", "turn_no", "1%"),
        compare(">=", "created_at", "not-a-real-datetime-2026-99-99T99:99:99Z"),
    ],
    ids=["bool-against-int", "like-on-int", "text-against-datetime"],
)
async def test_sessions_find_answers_a_loose_value(client: httpx.AsyncClient, predicate: dict) -> None:
    r = await client.post("/v1/sessions/find", json={"predicate": predicate, "page": offset_page()})
    assert r.status_code == 200, r.text
    assert r.json()["kind"] == "offset"


async def test_a_description_with_bidi_controls_comes_back_byte_for_byte(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    provider_id = f"llm-bidi-{unique_suffix}"
    agent_id = f"ag-bidi-{unique_suffix}"
    description = "before \u202erlo\u202c after \u202dlro\u202c \u200fmark"
    r = await seed_llm_provider(client, {
        "id": provider_id,
        "provider": "anthropic",
        "models": [{"name": "claude-sonnet-4-6", "context_length": 200_000}],
        "config": {"api_key": "sk-test-placeholder"},
        "limits": {"max_concurrency": 1},
    })
    assert r.status_code == 201, r.text
    try:
        made = await client.post("/v1/agents", json={
            "id": agent_id,
            "description": description,
            "model": agent_model(provider_id, "claude-sonnet-4-6"),
            "tools": [],
            "system_prompt": ["test"],
        })
        assert made.status_code == 201, made.text
        try:
            got = await client.get(f"/v1/agents/{agent_id}")
            assert got.status_code == 200, got.text
            assert got.json()["description"] == description

            find = {"predicate": like(f"{agent_id}%"), "page": offset_page()}
            found = await client.post("/v1/agents/find", json=find)
            assert found.status_code == 200, found.text
            assert agent_id in [x["id"] for x in found.json()["items"]]
        finally:
            await client.delete(f"/v1/agents/{agent_id}")
    finally:
        await client.delete(f"/v1/llm_providers/{provider_id}")
