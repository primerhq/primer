"""The docs for the ``llm_providers`` toolset: the generated find, the use-grant access pair, and the curated LLM provider operations.

Written from ``primer/api/routers/providers.py`` (the generated CRUD find,
the hand-written provider routes) and ``primer/api/routers/infra_access.py``
(the access sub-resource, mounted ``use_only``: providers are shared by use
grants, there are no owners and no per-tool flags). The error types are the
problem slugs the dispatch answers (``primer/api/errors.py``) in the
glossary's words. Example args validate against the live ``args_schema`` at
catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

_ROW = (
    '{"id":"llm-provider-7f3a9c","provider":"openresponses",'
    '"config":{"url":"https://llm.local:8091/v1","api_key":"**********","flavor":"other"},'
    '"limits":{"max_concurrency":4,"request_timeout_seconds":300.0},'
    '"last_probe_at":"2026-12-01T14:30:00Z","last_probe_ok":true,"last_error":null}'
)

_PAGE = (
    "a page {kind, offset, length, total, items}: the rows of this page, the "
    "requested offset, how many came back, and the total number of matches; "
    "with a cursor the page is {kind: cursor, next_cursor, items} and "
    "next_cursor is None when the last page has come"
)

_VIEW = (
    '{"owners":[],"grants":[{"user":{"id":"u_9c8b7a6d","username":"sam.okafor"},'
    '"level":"read"}],"public":false,"public_tools":[],"rev":3,"your_level":"owner"}'
)

DOCS: dict[str, ToolDoc] = {
    "find": ToolDoc(
        purpose="Page the LLM provider rows that match a predicate.",
        when=(
            "Use when you need to narrow the provider rows by field before "
            "paging them; for an unfiltered page, use the system toolset's "
            "list_llm_providers. Admin only."
        ),
        returns=_PAGE,
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is missing its page, or the page's length is "
                    "outside 1 to 200"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the rows",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "predicate": {
                            "kind": "predicate",
                            "left": {"kind": "field", "name": "provider"},
                            "op": "=",
                            "right": {"kind": "value", "value": "openresponses"},
                        },
                        "page": {"kind": "offset", "offset": 0, "length": 50},
                    }
                },
                returns='{"kind":"offset","offset":0,"length":1,"total":1,"items":[' + _ROW + "]}",
            ),
            ToolExample(
                args={"body": {"page": {"kind": "offset", "offset": 0, "length": 500}}},
                returns="error validation-error: One or more request parameters or body fields failed validation.",
            ),
        ),
    ),
    "get_access": ToolDoc(
        purpose="Show who may use this LLM provider: its use grants and your own level on it.",
        when=(
            "Use when you need to see a provider's sharing or check your own "
            "access to it; to change the sharing, use put_access."
        ),
        returns=(
            "{owners, grants, public, public_tools, rev, your_level}. A "
            "provider is shared by use grants only, so a non-admin caller "
            "sees your_level and public with owners, grants and public_tools "
            "empty and rev 0; an admin sees every grant and the current rev."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "no LLM provider with that id, or the caller holds no "
                    "access to it: both answers read as the same not-found"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the row",
            ),
        ),
        examples=(
            ToolExample(args={"entity_id": "llm-provider-7f3a9c"}, returns=_VIEW),
            ToolExample(
                args={"entity_id": "llm-provider-4d2e1a"},
                returns="error not-found: LLMProvider 'llm-provider-4d2e1a' does not exist",
            ),
        ),
    ),
    "put_access": ToolDoc(
        purpose="Set who may use this LLM provider: replace its use grants in full.",
        when=(
            "Use when you are granting or revoking use of a provider; the "
            "body replaces the whole sharing, so read it first with "
            "get_access. Admins only: for these rows only an admin may "
            "change the grants, and a non-admin caller is refused."
        ),
        returns=(
            "the updated sharing, the same shape as get_access, with rev "
            "incremented; pass the rev you read back to guard a race."
        ),
        errors=(
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an admin; only admins change a provider's use grants",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="no LLM provider with that id",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the rev you passed is stale: the sharing changed after "
                    "you read it, so reload it and retry"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "owners is not empty, a grant is not 'read', or "
                    "public_tools is set: a provider has no owners and no "
                    "per-tool flags"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "llm-provider-7f3a9c",
                    "body": {
                        "owners": [],
                        "grants": {"u_9c8b7a6d": "read"},
                        "rev": 3,
                    },
                },
                returns=(
                    '{"owners":[],"grants":[{"user":{"id":"u_9c8b7a6d","username":"sam.okafor"},'
                    '"level":"read"}],"public":false,"public_tools":[],"rev":4,"your_level":"owner"}'
                ),
            ),
            ToolExample(
                args={
                    "entity_id": "llm-provider-7f3a9c",
                    "body": {"owners": [], "grants": {"u_9c8b7a6d": "read"}, "rev": 9},
                },
                returns="error conflict: the sharing of LLMProvider 'llm-provider-7f3a9c' changed since rev 9; reload it",
            ),
        ),
    ),
    "discover_llm_models": ToolDoc(
        purpose="Probe a draft LLM provider's upstream for the models it currently offers.",
        when=(
            "Use when you are setting up a provider and want its real model "
            "list before saving it; for a provider that is already saved, "
            "use discover_saved_llm_models. Admin only."
        ),
        returns=(
            "{models: [{name, context_length?}]}: the upstream's live list; "
            "context_length is present only where the upstream reports one. "
            "An agent-runtime provider (claude_code, codex, antigravity) "
            "checks the CLI on this host instead and also carries a runtime "
            "block: {host, installed, version, logged_in, meets_minimum}."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the config is invalid, the upstream refused or cannot "
                    "be reached, or the CLI is missing, too old or not "
                    "logged in; configured credentials are masked out of "
                    "the message"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="provider or config is missing from the body",
            ),
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning="the probe of a slow upstream took too long and the dispatch gave up",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "provider": "openresponses",
                        "config": {
                            "url": "https://api.openai.com/v1",
                            "api_key": "sk-test-9f8e7d6c",
                        },
                    }
                },
                returns=(
                    '{"models":[{"name":"gpt-4o-mini","context_length":128000},'
                    '{"name":"gpt-4o"}]}'
                ),
            ),
            ToolExample(
                args={
                    "body": {
                        "provider": "ollama",
                        "config": {"url": "http://ollama.local:11434"},
                    }
                },
                returns=(
                    "error bad-request: ollama probe failed: "
                    "ConnectError: [Errno -3] Temporary failure in name resolution"
                ),
            ),
        ),
    ),
    "discover_saved_llm_models": ToolDoc(
        purpose="Probe a saved LLM provider's upstream for the models it currently offers, using its stored, unmasked config.",
        when=(
            "Use when you want what a saved provider's upstream offers now, "
            "to compare with the models registered on it; for a form that "
            "is not saved yet, use discover_llm_models. Admin only."
        ),
        returns=(
            "the same {models: [{name, context_length?}]} shape as the "
            "draft probe; the outcome is also stamped onto the row's "
            "last_probe_at, last_probe_ok and last_error."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no LLM provider with that id",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the probe failed: the upstream refused or cannot be "
                    "reached, or the CLI check failed; the failure is "
                    "stamped onto the row's last_error"
                ),
            ),
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning="the probe of a slow upstream took too long and the dispatch gave up",
            ),
        ),
        examples=(
            ToolExample(
                args={"provider_id": "llm-provider-7f3a9c"},
                returns='{"models":[{"name":"gpt-4o-mini","context_length":128000}]}'
            ),
            ToolExample(
                args={"provider_id": "llm-provider-4d2e1a"},
                returns="error not-found: LLMProvider 'llm-provider-4d2e1a' does not exist",
            ),
        ),
    ),
    "get_llm_provider_models": ToolDoc(
        purpose="List the model names registered on this provider, from its model profile rows.",
        when=(
            "Use when you need the models this deployment serves through "
            "the provider; for what the upstream offers live, use "
            "discover_saved_llm_models. Admin only."
        ),
        returns=(
            "{models: [names]}: the deduplicated, sorted model names across "
            "the provider's profiles; an empty list when the provider exists "
            "but has no profiles yet."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no LLM provider with that id",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the profiles",
            ),
        ),
        examples=(
            ToolExample(
                args={"provider_id": "llm-provider-7f3a9c"},
                returns='{"models":["gpt-4o","gpt-4o-mini"]}',
            ),
            ToolExample(
                args={"provider_id": "llm-provider-4d2e1a"},
                returns="error not-found: LLMProvider 'llm-provider-4d2e1a' does not exist",
            ),
        ),
    ),
    "get_llm_provider_model_settings": ToolDoc(
        purpose="List the model settings a profile on this provider may set, from the provider's wire.",
        when=(
            "Use when you are configuring a model profile and need the "
            "settings its provider wire admits; it does not depend on which "
            "profiles the provider has. Admin only."
        ),
        returns=(
            "{provider_type, flavor, reasoning_levels, wire, settings, "
            "body_passthrough, custom_reasoning}: the settings catalogue of "
            "the provider's wire (its type plus flavor), each setting with "
            "its key, type, wire path and allowed values."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no LLM provider with that id",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while building the catalogue",
            ),
        ),
        examples=(
            ToolExample(
                args={"provider_id": "llm-provider-7f3a9c"},
                returns=(
                    '{"provider_type":"openresponses","flavor":"other",'
                    '"reasoning_levels":["off","minimal","low","medium","high","xhigh","max"],'
                    '"wire":"openresponses/other",'
                    '"settings":[{"key":"reasoning_effort","type":"enum",'
                    '"wire_path":"reasoning.effort",'
                    '"values":["none","low","medium","high","xhigh","max"],"open":true}],'
                    '"body_passthrough":false,'
                    '"custom_reasoning":{"key":"reasoning_effort","wire_path":"reasoning.effort",'
                    '"suggestions":["low","medium","high"]}}'
                ),
            ),
            ToolExample(
                args={"provider_id": "llm-provider-4d2e1a"},
                returns="error not-found: LLMProvider 'llm-provider-4d2e1a' does not exist",
            ),
        ),
    ),
    "get_llm_provider_runtime_status": ToolDoc(
        purpose="Check the agent-runtime CLI this provider drives, on the host this worker runs on.",
        when=(
            "Use when you are debugging why an agent-runtime provider "
            "(claude_code, codex, antigravity) cannot run; a provider of "
            "any other kind answers not-found. Admin only."
        ),
        returns=(
            "{host, installed, version, logged_in, meets_minimum}: whether "
            "the CLI exists on this host, its version, whether it meets the "
            "minimum, and whether it is logged in."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "no LLM provider with that id, or the provider is not "
                    "an agent-runtime kind"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while checking the CLI",
            ),
        ),
        examples=(
            ToolExample(
                args={"provider_id": "llm-provider-8e9d2b"},
                returns=(
                    '{"host":"worker-1","installed":true,"version":"1.0.42",'
                    '"logged_in":true,"meets_minimum":true}'
                ),
            ),
            ToolExample(
                args={"provider_id": "llm-provider-4d2e1a"},
                returns="error not-found: LLMProvider 'llm-provider-4d2e1a' does not exist",
            ),
        ),
    ),
    "invalidate_llm_provider": ToolDoc(
        purpose="Drop the cached LLM adapter for this provider so the next call rebuilds it from the stored row.",
        when=(
            "Use when a change to the provider or its upstream is not "
            "taking effect and you want the next call to rebuild the "
            "adapter; embedding and cross-encoder adapters have their own "
            "invalidate tools. Admin only."
        ),
        returns="nothing: the cached adapter is dropped, the answer is an empty result.",
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while dropping the cache entry",
            ),
        ),
        examples=(
            ToolExample(
                args={"provider_id": "llm-provider-7f3a9c"},
                returns="null",
            ),
            ToolExample(
                args={"provider_id": "llm-provider-8e9d2b"},
                returns="error backend-error: An unexpected error occurred. The incident has been logged.",
            ),
        ),
    ),
}
