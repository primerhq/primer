"""The web batch of the ``system`` toolset docs: the web-config tools (batch 9).

Each doc is written from the handlers in ``primer/toolset/_system_web.py``: the returns and the error types are what
they really answer, ``storage-error`` on a storage failure included.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "get_web_search_active_config": ToolDoc(
        purpose=(
            "Read where web searches go: one provider (single mode) or an "
            "ordered list tried in turn (aggregated mode)."
        ),
        when=(
            "Use when you need the deployment's current web search choice, "
            "and before ``set_web_search_active_config``: it also returns "
            "the provider ids the set may name. One choice per deployment: "
            "it answers every agent's ``web_search`` calls. Admin role."
        ),
        returns=(
            "`{config, providers}`: the stored config (`{mode: \"single\", "
            "provider_id}` or `{mode: \"aggregated\", provider_ids}` tried "
            "in that order) and the existing web search providers as "
            "`{id, provider_type}` (the first 200, in id order)."
        ),
        errors=(
            ToolErrorDoc(
                type="unavailable",
                meaning=(
                    "the active config row is missing; the server creates "
                    "it at startup, so check the server logs for a "
                    "bootstrap failure"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"config":{"mode":"single","provider_id":"DuckDuckGo"},'
                    '"providers":[{"id":"DuckDuckGo","provider_type":"duckduckgo"},'
                    '{"id":"tavily-1","provider_type":"tavily"}]}'
                ),
            ),
        ),
    ),
    "set_web_search_active_config": ToolDoc(
        purpose=(
            "Choose where web searches go: one provider, or an ordered "
            "list where the next provider is tried when one fails."
        ),
        when=(
            "Use when you are asked to change which provider answers "
            "``web_search`` calls. Every id must be an existing web "
            "search provider: read them with "
            "``get_web_search_active_config`` first. Admin role. The "
            "change takes effect in every server process within 5 seconds: "
            "each process caches the setting for up to 5 seconds and this "
            "tool does not clear that cache."
        ),
        returns=(
            "`{config}`: the stored config, `{mode: \"single\", "
            "provider_id}` or `{mode: \"aggregated\", provider_ids}` (a "
            "repeated id is kept once)."
        ),
        examples=(
            ToolExample(
                args={"config": {"mode": "aggregated", "provider_ids": ["tavily-1", "DuckDuckGo"]}},
                returns=(
                    '{"config":{"mode":"aggregated","provider_ids":["tavily-1","DuckDuckGo"]}}'
                ),
            ),
        ),
    ),
    "get_web_fetch_active_config": ToolDoc(
        purpose=(
            "Read where page fetches go: one fetcher (single mode) or an "
            "ordered list tried in turn (aggregated mode)."
        ),
        when=(
            "Use when you need the deployment's current web fetch choice, "
            "and before ``set_web_fetch_active_config``: it also returns "
            "the fetcher ids the set may name. One choice per deployment: "
            "it answers every agent's ``web_fetch`` calls. Admin role."
        ),
        returns=(
            "`{config, providers}`: the stored config (`{mode: \"single\", "
            "provider_id}` or `{mode: \"aggregated\", provider_ids}` tried "
            "in that order) and the existing web fetch providers as "
            "`{id, provider_type}` (the first 200, in id order)."
        ),
        errors=(
            ToolErrorDoc(
                type="unavailable",
                meaning=(
                    "the active config row is missing; the server creates "
                    "it at startup, so check the server logs for a "
                    "bootstrap failure"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"config":{"mode":"single","provider_id":"local"},'
                    '"providers":[{"id":"jina-1","provider_type":"jina"},'
                    '{"id":"local","provider_type":"local"}]}'
                ),
            ),
        ),
    ),
    "set_web_fetch_active_config": ToolDoc(
        purpose=(
            "Choose where page fetches go: one fetcher, or an ordered "
            "list where the next fetcher is tried when one fails or "
            "returns too little text."
        ),
        when=(
            "Use when you are asked to change which fetcher answers "
            "``web_fetch`` calls. Every id must be an existing web fetch "
            "provider: read them with ``get_web_fetch_active_config`` "
            "first. Admin role. The change takes effect in every server "
            "process within 5 seconds: each process caches the setting "
            "for up to 5 seconds and this tool does not clear that cache."
        ),
        returns=(
            "`{config}`: the stored config, `{mode: \"single\", "
            "provider_id}` or `{mode: \"aggregated\", provider_ids}` (a "
            "repeated id is kept once)."
        ),
        examples=(
            ToolExample(
                args={"config": {"mode": "single", "provider_id": "local"}},
                returns='{"config":{"mode":"single","provider_id":"local"}}',
            ),
        ),
    ),
}
