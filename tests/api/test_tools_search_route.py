"""GET /v1/tools/search maps to system__search_tools (the curated mapping) and returns the same result.

The route and the tool share one core (``tool_catalog.search_tool_entries`` + ``search_tool_document``): the query words are ranked against the live catalogue,
so the route's answer is the tool's answer, not a second implementation. A query outside 1..200 characters is a 422, as the argument model's own bounds say.
"""

from __future__ import annotations

import pytest

from primer.api.routers.tools import tools_router  # noqa: F401 - the contract under test
from primer.toolset.tool_catalog import search_tool_document, search_tool_entries
from tests.api.conftest import app, client  # noqa: F401


async def test_the_route_returns_the_same_result_as_the_tool(app, client):
    registry = app.state.provider_registry
    matched = await search_tool_entries(registry, "read")
    expected = {
        "tools": [search_tool_document(entry) for entry in matched[:10]],
        "total": len(matched),
    }
    r = await client.get("/v1/tools/search", params={"q": "read"})
    assert r.status_code == 200, r.text
    assert r.json() == expected


async def test_the_route_respects_the_limit_parameter(app, client):
    registry = app.state.provider_registry
    matched = await search_tool_entries(registry, "read")
    expected = {
        "tools": [search_tool_document(entry) for entry in matched[:2]],
        "total": len(matched),
    }
    r = await client.get("/v1/tools/search", params={"q": "read", "limit": 2})
    assert r.status_code == 200, r.text
    assert r.json() == expected


async def test_a_query_matching_nothing_is_an_empty_list(app, client):
    r = await client.get("/v1/tools/search", params={"q": "zzqqxx"})
    assert r.status_code == 200, r.text
    assert r.json() == {"tools": [], "total": 0}


@pytest.mark.parametrize("q", ["", "x" * 201])
async def test_a_query_outside_its_bounds_is_a_422(app, client, q):
    r = await client.get("/v1/tools/search", params={"q": q})
    assert r.status_code == 422
