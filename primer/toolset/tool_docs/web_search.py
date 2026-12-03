"""The docs for the ``web_search`` toolset: the active-config read and write and the provider helpers (batch 9).

Each doc is written from the routes in ``primer/api/routers/web_search.py``
and what they call: a success is the route's JSON response body, and a
failure is the route's problem answer, named by the slug of its error
type. The ``test_provider`` probe answers its expected failures as
``ok: false`` in the body, not as an error.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "get_active_config": ToolDoc(
        purpose=(
            "Read the deployment's active web search config: one provider "
            "(single mode) or an ordered list tried in turn (aggregated "
            "mode)."
        ),
        when=(
            "Use when you need the current search choice, or before "
            "``web_search__put_active_config``; the write side is admin-"
            "only, this read is not."
        ),
        returns=(
            "the config row: `{id, config}` with config `{mode: \"single\", "
            "provider_id}` or `{mode: \"aggregated\", provider_ids}` tried "
            "in that order."
        ),
        errors=(
            ToolErrorDoc(
                type="unavailable",
                meaning=(
                    "the config row is missing (bootstrap creates it at "
                    "startup); check the server logs for a bootstrap "
                    "failure"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="the server failed internally while reading the row",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns='{"id":"_active_web_search_config","config":{"mode":"single","provider_id":"DuckDuckGo"}}',
            ),
            ToolExample(
                args={},
                returns=(
                    "error unavailable: the active web search config row "
                    "is missing; bootstrap should have created it at "
                    "startup. Check server logs for bootstrap failures."
                ),
            ),
        ),
    ),
    "list_provider_types": ToolDoc(
        purpose=(
            "List the web search provider types a config can name, with "
            "the fields each one takes."
        ),
        when=(
            "Use when choosing the provider_type for a draft search "
            "provider, or before ``web_search__test_provider``; it is "
            "the same table the console's provider form fills from."
        ),
        returns=(
            "a map of provider type to `{config_fields}`: the names of "
            "the config fields the operator must fill in."
        ),
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning=(
                    "the server failed internally while answering (the "
                    "metadata is static, so this is rare)"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"duckduckgo":{"config_fields":[]},'
                    '"tavily":{"config_fields":["api_key"]},'
                    '"firecrawl":{"config_fields":["api_key"]},'
                    '"exa":{"config_fields":["api_key"]}}'
                ),
            ),
            ToolExample(
                args={},
                returns=(
                    "error backend-error: internal error (the provider-"
                    "type metadata is static and does not fail by itself)"
                ),
            ),
        ),
    ),
    "test_provider": ToolDoc(
        purpose=(
            "Probe a draft web search provider config with a one-shot "
            "search of a fixed query, without storing anything."
        ),
        when=(
            "Use when checking a draft search provider's config (a type, "
            "an api_key) before ``web_search_providers__create`` or "
            "``web_search_providers__update``; the probe runs a fixed "
            "single-hit search with a transient adapter and discards it. "
            "Admin role."
        ),
        returns=(
            "`{ok: true, hits}` with the probe's hit(s) when the search "
            "succeeds, or `{ok: false, error}` with the cleaned error "
            "text when the draft is invalid or the search fails (a "
            "failed probe is an answer, not an error)."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is not a provider draft: it must name an "
                    "id, a provider_type and a config"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin (the probe keeps the write tier)",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning=(
                    "the server failed internally while running the "
                    "probe; an invalid draft or a failing provider "
                    "answers ok: false in the body instead"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "id": "tavily-probe",
                        "provider_type": "tavily",
                        "config": {"type": "tavily", "api_key": "tvly-dev-abc123"},
                    }
                },
                returns=(
                    '{"ok":true,"hits":[{"title":"primer","url":'
                    '"https://github.com/primer-hq/primer",'
                    '"snippet":"The agent platform."}]}'
                ),
            ),
            ToolExample(
                args={
                    "body": {
                        "id": "exa-probe",
                        "provider_type": "duckduckgo",
                        "config": {"type": "exa", "api_key": "xx-000000000000000000"},
                    }
                },
                returns=(
                    '{"ok":false,"error":"invalid draft: the config kind '
                    'does not match provider_type"}'
                ),
            ),
            ToolExample(
                args={"body": {}},
                returns=(
                    "error validation-error: the body must name an id, a "
                    "provider_type and a config"
                ),
            ),
        ),
    ),
    "put_active_config": ToolDoc(
        purpose=(
            "Replace the deployment's active web search config: one "
            "provider (single mode) or an ordered list tried in turn "
            "(aggregated mode)."
        ),
        when=(
            "Use when you are asked to change which provider answers "
            "``web_search`` calls; read the existing provider ids with "
            "``web_search__get_active_config`` first. Admin role. This "
            "write drops the serving process's config cache, so it takes "
            "effect there at once; the other server processes pick it up "
            "within their 5 second cache."
        ),
        returns=(
            "the stored config row: `{id, config}` with the new config "
            "(a repeated id is kept once)."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "config does not match the schema, or names a "
                    "provider id that does not exist; nothing is stored "
                    "then"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin (the write side is admin-only)",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="the server failed internally while writing the row",
            ),
        ),
        examples=(
            ToolExample(
                args={"body": {"config": {"mode": "single", "provider_id": "DuckDuckGo"}}},
                returns='{"id":"_active_web_search_config","config":{"mode":"single","provider_id":"DuckDuckGo"}}',
            ),
            ToolExample(
                args={"body": {}},
                returns=(
                    "error validation-error: the body must carry the "
                    "config to store (single or aggregated mode)"
                ),
            ),
        ),
    ),
}
