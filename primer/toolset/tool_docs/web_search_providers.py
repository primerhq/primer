"""The docs for the ``web_search_providers`` toolset: the CRUD over the web search provider rows (batch 9).

Each doc is written from the routes ``make_crud_router`` builds in
``primer/api/routers/_crud.py`` as wired by
``primer/api/routers/web_search.py``: a success is the route's JSON
response body (the stored row, secrets masked), and a failure is the
route's problem answer, named by the slug of its error type. The reads
are the user tier; every write (create, update, delete, find) is admin.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "create": ToolDoc(
        purpose=(
            "Create a web search provider row: an id, a provider_type "
            "and its config."
        ),
        when=(
            "Use when adding a search provider before it can be named by "
            "the active config; probe the config first with "
            "``web_search__test_provider``. The id must be free "
            "(``DuckDuckGo`` is the reserved bootstrap id) and "
            "``config.type`` must match ``provider_type``. Admin role."
        ),
        returns=(
            "the stored row: id, provider_type and config, with every "
            "secret masked in the answer."
        ),
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the id already exists, or it is the reserved "
                    "bootstrap id DuckDuckGo"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is missing a field, config.type does not "
                    "match provider_type, a required key is missing, or a "
                    "masked placeholder served by a read is sent as a "
                    "credential (re-enter the secret)"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin (creates are the write tier)",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="the server failed internally while writing the row",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "id": "tavily-1",
                        "provider_type": "tavily",
                        "config": {"type": "tavily", "api_key": "tvly-dev-abc123"},
                    }
                },
                returns=(
                    '{"id":"tavily-1","provider_type":"tavily",'
                    '"config":{"type":"tavily","api_key":"**********"}}'
                ),
            ),
            ToolExample(
                args={
                    "body": {
                        "id": "DuckDuckGo",
                        "provider_type": "duckduckgo",
                        "config": {"type": "duckduckgo"},
                    }
                },
                returns=(
                    "error conflict: id 'DuckDuckGo' is reserved for the "
                    "bootstrap-managed provider; choose a different id"
                ),
            ),
        ),
    ),
    "get": ToolDoc(
        purpose="Read one web search provider row by id.",
        when=(
            "Use when you need a provider's config, or to read a row "
            "before replacing it with ``web_search_providers__update`` "
            "(that tool takes the whole row back); use "
            "``web_search_providers__list`` for several rows. Secrets "
            "come back masked, so a read value cannot re-store the "
            "credential: re-enter it."
        ),
        returns="the row: id, provider_type and config, with every secret masked.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no web search provider row has that id",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="the server failed internally while reading the row",
            ),
        ),
        examples=(
            ToolExample(
                args={"entity_id": "tavily-1"},
                returns=(
                    '{"id":"tavily-1","provider_type":"tavily",'
                    '"config":{"type":"tavily","api_key":"**********"}}'
                ),
            ),
            ToolExample(
                args={"entity_id": "no-such-provider"},
                returns=(
                    "error not-found: WebSearchProvider 'no-such-provider' "
                    "does not exist"
                ),
            ),
        ),
    ),
    "update": ToolDoc(
        purpose=(
            "Replace a web search provider row in full: every field of "
            "the row, not only the ones you change."
        ),
        when=(
            "Use when changing a provider's config or type; read the row "
            "first with ``web_search_providers__get`` and send it back "
            "whole. A masked value you leave as served is restored from "
            "storage, so the credential is not corrupted; re-enter any "
            "secret you want to change. Admin role."
        ),
        returns="the stored row, with every secret masked.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no web search provider row has that id",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the id in the body differs from the id in the path",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is invalid: a missing field, config.type "
                    "does not match provider_type, or a served mask is "
                    "left in the config of a changed provider_type, which "
                    "is refused (re-enter the secret)"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin (updates are the write tier)",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "tavily-1",
                    "body": {
                        "id": "tavily-1",
                        "provider_type": "tavily",
                        "config": {"type": "tavily", "api_key": "tvly-dev-new789"},
                    },
                },
                returns=(
                    '{"id":"tavily-1","provider_type":"tavily",'
                    '"config":{"type":"tavily","api_key":"**********"}}'
                ),
            ),
            ToolExample(
                args={
                    "entity_id": "tavily-1",
                    "body": {
                        "id": "other-id",
                        "provider_type": "tavily",
                        "config": {"type": "tavily", "api_key": "tvly-dev-new789"},
                    },
                },
                returns=(
                    "error conflict: path id 'tavily-1' does not match "
                    "body id 'other-id'"
                ),
            ),
        ),
    ),
    "delete": ToolDoc(
        purpose="Delete a web search provider row by id.",
        when=(
            "Use when removing a provider nothing references; the active "
            "config must not name the id (change it with "
            "``web_search__put_active_config`` first), and the reserved "
            "bootstrap id ``DuckDuckGo`` cannot be deleted. Admin role."
        ),
        returns="nothing on success (an empty answer); the row is gone.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no web search provider row has that id",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the active config still names the id (its "
                    "provider_id, or one of its provider_ids); change the "
                    "active config first"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the id is the reserved bootstrap provider, or the "
                    "caller is not an admin"
                ),
            ),
        ),
        examples=(
            ToolExample(args={"entity_id": "tavily-1"}, returns="null"),
            ToolExample(
                args={"entity_id": "DuckDuckGo"},
                returns=(
                    "error forbidden: id 'DuckDuckGo' is reserved; the "
                    "bootstrap-managed provider cannot be deleted"
                ),
            ),
            ToolExample(
                args={"entity_id": "tavily-1"},
                returns=(
                    "error conflict: currently referenced by the active "
                    "web search config; update the active config first"
                ),
            ),
        ),
    ),
    "list": ToolDoc(
        purpose=(
            "List web search provider rows, one page at a time, with "
            "secrets masked."
        ),
        when=(
            "Use when you need several or all search providers at once; "
            "page with ``offset`` and ``limit`` (the default page is 20 "
            "rows, at most 200) and sort with ``order_by`` (for example "
            "``id:asc``). ``web_search_providers__find`` filters by a "
            "predicate instead."
        ),
        returns=(
            "a page `{offset, length, total, items}`: the rows on the "
            "page (secrets masked) and the total row count."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a query parameter does not match its type (a "
                    "non-numeric limit or offset), or a page size or "
                    "offset is out of range"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "offset and cursor are given together, or a sort "
                    "direction is not asc or desc"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="the server failed internally while reading the page",
            ),
        ),
        examples=(
            ToolExample(
                args={"limit": 20, "offset": 0, "order_by": ["id:asc"]},
                returns=(
                    '{"offset":0,"length":2,"total":2,"items":['
                    '{"id":"DuckDuckGo","provider_type":"duckduckgo",'
                    '"config":{"type":"duckduckgo"}},'
                    '{"id":"tavily-1","provider_type":"tavily",'
                    '"config":{"type":"tavily","api_key":"**********"}}]}'
                ),
            ),
            ToolExample(
                args={"limit": 0},
                returns="error validation-error: limit must be at least 1",
            ),
        ),
    ),
    "find": ToolDoc(
        purpose=(
            "Find web search provider rows matching a predicate, one "
            "page at a time, with secrets masked."
        ),
        when=(
            "Use when you need a filtered page of search providers (for "
            "example, the rows of one provider_type) that the plain "
            "``web_search_providers__list`` cannot express; a "
            "``predicate`` of null lists every row. It is a POST, so it "
            "keeps the write tier. Admin role."
        ),
        returns=(
            "a page `{offset, length, total, items}` of the matching "
            "rows, secrets masked."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is missing its page request, the predicate "
                    "is malformed, a sort direction is not asc or desc, "
                    "or the predicate or the sort touches a secret field, "
                    "which is refused"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin (finds keep the write tier)",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "predicate": {
                            "kind": "predicate",
                            "left": {"kind": "field", "name": "provider_type"},
                            "op": "=",
                            "right": {"kind": "value", "value": "tavily"},
                        },
                        "page": {"kind": "offset", "offset": 0, "length": 20},
                    }
                },
                returns=(
                    '{"offset":0,"length":1,"total":1,"items":['
                    '{"id":"tavily-1","provider_type":"tavily",'
                    '"config":{"type":"tavily","api_key":"**********"}}]}'
                ),
            ),
            ToolExample(
                args={
                    "body": {
                        "predicate": {
                            "kind": "predicate",
                            "left": {"kind": "field", "name": "provider_type"},
                            "op": "=",
                            "right": {"kind": "value", "value": "tavily"},
                        }
                    }
                },
                returns=(
                    "error validation-error: the find body is missing its "
                    "page request (offset or cursor, with a length)"
                ),
            ),
        ),
    ),
}
