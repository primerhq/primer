"""The docs for the ``semantic_search_providers`` toolset: the generated list/find, the type metadata, and the draft/saved reachability probes.

Written from ``primer/api/routers/semantic_search.py`` (the whole router is
mounted at the admin tier, so every tool here is admin only) and
``primer/api/routers/_crud.py`` for the generated list/find. The error
types are the problem slugs the dispatch answers
(``primer/api/errors.py``) in the glossary's words. ``q`` is accepted but
ignored on the list: these rows declare no searchable fields. Example args
validate against the live ``args_schema`` at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc

_ROW = (
    '{"id":"semantic-search-provider-3e4f5a","provider":"pgvector",'
    '"config":{"hostname":"db.internal","port":5432,"username":"primer",'
    '"password":"**********","database":"vectors"}}'
)

_PAGE = (
    "a page {kind, offset, length, total, items}: the rows of this page, the "
    "requested offset, how many came back, and the total number of matches; "
    "with a cursor the page is {kind: cursor, next_cursor, items} and "
    "next_cursor is None when the last page has come"
)

DOCS: dict[str, ToolDoc] = {
    "list": ToolDoc(
        purpose="List the semantic-search provider rows: the configured vector-store backends.",
        when=(
            "Use when you need to see which vector-store backends are "
            "configured; to narrow the rows with a predicate, use find. "
            "The q parameter is accepted but ignored: these rows have no "
            "searchable fields. Admin only."
        ),
        returns=(
            f"{_PAGE}. Each row carries "
            "`{id, provider, config}` with the password masked."
        ),
        examples=(
            ToolExample(
                args={"limit": 50, "order_by": ["id:asc"]},
                returns='{"kind":"offset","offset":0,"length":1,"total":1,"items":[' + _ROW + "]}",
            ),
        ),
    ),
    "find": ToolDoc(
        purpose="Page the semantic-search provider rows that match a predicate.",
        when=(
            "Use when you need to narrow the rows by field before paging "
            "them; for an unfiltered page, use list. Admin only."
        ),
        returns=_PAGE,
        examples=(
            ToolExample(
                args={
                    "body": {
                        "predicate": {
                            "kind": "predicate",
                            "left": {"kind": "field", "name": "provider"},
                            "op": "=",
                            "right": {"kind": "value", "value": "pgvector"},
                        },
                        "page": {"kind": "offset", "offset": 0, "length": 50},
                    }
                },
                returns='{"kind":"offset","offset":0,"length":1,"total":1,"items":[' + _ROW + "]}",
            ),
        ),
    ),
    "list_semantic_search_provider_types": ToolDoc(
        purpose="List the provider-type metadata for the semantic-search provider form: one entry per kind and the fields it takes.",
        when=(
            "Use when you are registering a new vector-store backend and "
            "need the field shape to fill in for each kind (pgvector, "
            "pgvectorscale, lancedb); to check a half-filled config, use "
            "test_semantic_search_provider_draft. Admin only."
        ),
        returns=(
            "one entry per kind: {label, config_fields, row_fields, "
            "discoverable}, each config field with its key, label, type, "
            "required flag and help text."
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"pgvector":{"label":"pgvector","config_fields":[{"key":"hostname",'
                    '"label":"Host","type":"text","required":true},'
                    '{"key":"port","label":"Port","type":"number","required":false},'
                    '{"key":"username","label":"Username","type":"text","required":true},'
                    '{"key":"password","label":"Password","type":"password","required":true},'
                    '{"key":"database","label":"Database","type":"text","required":true}],'
                    '"row_fields":[],"discoverable":false},'
                    '"lance":{"label":"LanceDB (embedded)","config_fields":[{"key":"path",'
                    '"label":"Storage directory","type":"text","required":true}],'
                    '"row_fields":[],"discoverable":false}}'
                ),
            ),
        ),
    ),
    "test_semantic_search_provider_draft": ToolDoc(
        purpose="Test a draft semantic-search provider's reachability without saving it: a live connection check that creates no schema and no files.",
        when=(
            "Use when you want to verify a half-filled provider form before "
            "creating the row; for a provider that is already saved, use "
            "test_semantic_search_provider_saved. Admin only."
        ),
        returns=(
            "{ok: true} when the backend answers (a Postgres-family "
            "provider: a bare connection and a no-op query; a lancedb "
            "provider: read-write access on its path or its parent). A "
            "failure answers {ok: false, error}, including a draft whose "
            "config does not validate."
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "provider": "lance",
                        "config": {"path": "/var/lib/primer/lance"},
                    }
                },
                returns='{"ok":true}',
            ),
        ),
    ),
    "test_semantic_search_provider_saved": ToolDoc(
        purpose="Test a saved semantic-search provider's reachability using its stored, unmasked config, creating no schema and no files.",
        when=(
            "Use when you want to verify a provider that is already saved; "
            "the stored password never travels over the wire to this call. "
            "For a form that is not saved yet, use "
            "test_semantic_search_provider_draft. Admin only."
        ),
        returns=(
            "{ok: true} when the backend answers; a failure answers "
            "{ok: false, error}."
        ),
        examples=(
            ToolExample(
                args={"entity_id": "semantic-search-provider-3e4f5a"},
                returns='{"ok":true}',
            ),
        ),
    ),
}
