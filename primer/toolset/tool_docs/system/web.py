"""The web batch of the ``system`` toolset docs: the web-config and canvas-settings tools (batch 9).

Each doc is written from the handlers in ``primer/toolset/_system_web.py``
and ``primer/toolset/_system_canvas.py``: the returns and the error types
are what the handlers really answer. The other ``system`` tools join with
their own batches.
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
            ToolErrorDoc(
                type="storage-error",
                meaning=(
                    "the storage backend failed while reading the config "
                    "or the provider rows"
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
            ToolExample(
                args={},
                returns=(
                    "error unavailable: the active web search config is "
                    "missing; the server creates it at startup, so check "
                    "the server logs for a bootstrap failure"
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
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "config does not match the schema, names a provider "
                    "id that does not exist, or lists no provider; nothing "
                    "is stored then"
                ),
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage backend failed while writing the config row",
            ),
        ),
        examples=(
            ToolExample(
                args={"config": {"mode": "aggregated", "provider_ids": ["tavily-1", "DuckDuckGo"]}},
                returns=(
                    '{"config":{"mode":"aggregated","provider_ids":["tavily-1","DuckDuckGo"]}}'
                ),
            ),
            ToolExample(
                args={"config": {"mode": "single"}},
                returns=(
                    "error validation-error: argument validation failed: "
                    "the single-mode config is missing its provider_id"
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
            ToolErrorDoc(
                type="storage-error",
                meaning=(
                    "the storage backend failed while reading the config "
                    "or the provider rows"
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
            ToolExample(
                args={},
                returns=(
                    "error unavailable: the active web fetch config is "
                    "missing; the server creates it at startup, so check "
                    "the server logs for a bootstrap failure"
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
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "config does not match the schema, names a fetcher "
                    "id that does not exist, or lists no fetcher; nothing "
                    "is stored then"
                ),
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage backend failed while writing the config row",
            ),
        ),
        examples=(
            ToolExample(
                args={"config": {"mode": "single", "provider_id": "local"}},
                returns='{"config":{"mode":"single","provider_id":"local"}}',
            ),
            ToolExample(
                args={"config": {"mode": "aggregated", "provider_ids": []}},
                returns=(
                    "error validation-error: argument validation failed: "
                    "the aggregated config's provider_ids must name at "
                    "least one provider"
                ),
            ),
        ),
    ),
    "get_canvas_settings": ToolDoc(
        purpose=(
            "Read the canvas settings: media policy, strict mode and "
            "limits."
        ),
        when=(
            "Use when checking where session canvases may load media "
            "from, whether an Html element waits for the user's Run, "
            "whether agents have the canvas tools, or the canvas limits; "
            "before ``update_canvas_settings`` it gives the values to "
            "keep. It returns the stored settings, or the defaults when "
            "none were saved. Admin role."
        ),
        returns=(
            "the settings row: agent_tools_enabled, media_policy, "
            "media_allowlist, strict_mode, max_elements, max_html_bytes, "
            "max_canvas_bytes, max_events and "
            "max_waking_events_per_minute."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="any argument at all (the tool takes none)",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage backend failed while reading the settings row",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"id":"_canvas_settings","agent_tools_enabled":true,'
                    '"media_policy":"any-https","media_allowlist":[],'
                    '"strict_mode":false,"max_elements":200,'
                    '"max_html_bytes":65536,"max_canvas_bytes":524288,'
                    '"max_events":100,"max_waking_events_per_minute":10}'
                ),
            ),
            ToolExample(
                args={"strict_mode": True},
                returns=(
                    "error validation-error: argument validation failed: "
                    "an extra input strict_mode is not permitted (the tool "
                    "takes no arguments)"
                ),
            ),
        ),
    ),
    "update_canvas_settings": ToolDoc(
        purpose=(
            "Change the canvas settings; fields you leave out keep their "
            "values."
        ),
        when=(
            "Use when an operator asks to change where canvases load "
            "media from (``media_policy``: ``any-https``, ``allowlist`` "
            "with the ``media_allowlist`` hosts, or ``none``), strict "
            "mode, whether agents have the canvas tools, or a canvas "
            "limit; read the current values with ``get_canvas_settings`` "
            "first. It returns the stored settings. Admin role."
        ),
        returns=(
            "the stored settings row: every settings field, the given "
            "ones changed and the rest as they were."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a value is out of range, a host is not a valid "
                    "allowlist host, or an unknown setting name is given; "
                    "nothing changes then"
                ),
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="the storage backend failed while writing the settings row",
            ),
        ),
        examples=(
            ToolExample(
                args={"media_policy": "allowlist", "media_allowlist": ["media.example.com", "*.cdn.example.com"]},
                returns=(
                    '{"id":"_canvas_settings","agent_tools_enabled":true,'
                    '"media_policy":"allowlist",'
                    '"media_allowlist":["media.example.com","*.cdn.example.com"],'
                    '"strict_mode":false,"max_elements":200,'
                    '"max_html_bytes":65536,"max_canvas_bytes":524288,'
                    '"max_events":100,"max_waking_events_per_minute":10}'
                ),
            ),
            ToolExample(
                args={"max_elements": 0},
                returns=(
                    "error validation-error: argument validation failed: "
                    "max_elements must be at least 1"
                ),
            ),
        ),
    ),
}
