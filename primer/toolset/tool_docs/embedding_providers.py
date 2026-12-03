"""The docs for the ``embedding_providers`` toolset: the generated find, the use-grant access pair, and the curated embedding provider operations.

Written from ``primer/api/routers/providers.py`` (the generated CRUD find
and the hand-written provider routes) and
``primer/api/routers/infra_access.py`` (the access sub-resource, mounted
``use_only``: providers are shared by use grants, there are no owners and
no per-tool flags). The error types are the problem slugs the dispatch
answers (``primer/api/errors.py``) in the glossary's words. Example args
validate against the live ``args_schema`` at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

_ROW = (
    '{"id":"embedding-provider-f7a8b9","provider":"openai",'
    '"models":[{"name":"text-embedding-3-small"}],'
    '"config":{"url":"http://embed.local:8080/v1","api_key":"**********","flavor":"other"},'
    '"limits":{"max_concurrency":2,"request_timeout_seconds":300.0}}'
)

_PAGE = (
    "a page {kind, offset, length, total, items}: the rows of this page, the "
    "requested offset, how many came back, and the total number of matches; "
    "with a cursor the page is {kind: cursor, next_cursor, items} and "
    "next_cursor is None when the last page has come"
)

_VIEW = (
    '{"owners":[],"grants":[{"user":{"id":"u_9c8b7a6d","username":"sam.okafor"},'
    '"level":"read"}],"public":false,"public_tools":[],"rev":2,"your_level":"owner"}'
)

DOCS: dict[str, ToolDoc] = {
    "find": ToolDoc(
        purpose="Page the embedding provider rows that match a predicate.",
        when=(
            "Use when you need to narrow the provider rows by field before "
            "paging them; for an unfiltered page, use the system toolset's "
            "list_embedding_providers. Admin only."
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
                            "right": {"kind": "value", "value": "openai"},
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
        purpose="Show who may use this embedding provider: its use grants and your own level on it.",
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
                    "no embedding provider with that id, or the caller "
                    "holds no access to it: both answers read as the same "
                    "not-found"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the row",
            ),
        ),
        examples=(
            ToolExample(args={"entity_id": "embedding-provider-f7a8b9"}, returns=_VIEW),
            ToolExample(
                args={"entity_id": "embedding-provider-5c4d3b"},
                returns="error not-found: EmbeddingProvider 'embedding-provider-5c4d3b' does not exist",
            ),
        ),
    ),
    "put_access": ToolDoc(
        purpose="Set who may use this embedding provider: replace its use grants in full.",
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
                meaning="no embedding provider with that id",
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
                    "entity_id": "embedding-provider-f7a8b9",
                    "body": {
                        "owners": [],
                        "grants": {"u_9c8b7a6d": "read"},
                        "rev": 2,
                    },
                },
                returns=(
                    '{"owners":[],"grants":[{"user":{"id":"u_9c8b7a6d","username":"sam.okafor"},'
                    '"level":"read"}],"public":false,"public_tools":[],"rev":3,"your_level":"owner"}'
                ),
            ),
            ToolExample(
                args={
                    "entity_id": "embedding-provider-f7a8b9",
                    "body": {"owners": [], "grants": {"u_9c8b7a6d": "read"}, "rev": 9},
                },
                returns=(
                    "error conflict: the sharing of EmbeddingProvider "
                    "'embedding-provider-f7a8b9' changed since rev 9; reload it"
                ),
            ),
        ),
    ),
    "discover_embedding_models": ToolDoc(
        purpose="Probe a draft embedding provider's upstream for the models it offers.",
        when=(
            "Use when you are setting up an embedding provider and want its "
            "real model list before saving it. A huggingface draft answers "
            "bad-request here on purpose: there is no inventory to list, the "
            "operator names the models and the console's suggest fallback "
            "fills the form. draft_test_embedding_provider probes the same "
            "draft but answers the probe as a 200 with ok false on failure "
            "and Hub-checks named huggingface models. Admin only."
        ),
        returns=(
            "{models: [{name, context_length?}]}: what the openai "
            "server's own model list, or Gemini's list kept to "
            "embed-capable models, answers now."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the config is invalid, the upstream refused or cannot "
                    "be reached, or the provider kind has no live list to "
                    "probe; configured credentials are masked out of the "
                    "message"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="provider or config is missing from the body",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "provider": "openai",
                        "config": {"url": "http://embed.local:8080/v1"},
                    }
                },
                returns=(
                    '{"models":[{"name":"text-embedding-3-small"},'
                    '{"name":"text-embedding-3-large"}]}'
                ),
            ),
            ToolExample(
                args={
                    "body": {
                        "provider": "huggingface",
                        "config": {"token": "hf_1aB2cD3E4fG5"},
                    }
                },
                returns=(
                    "error bad-request: live model discovery is not "
                    "supported for embedding provider 'huggingface'; "
                    "populate the models list manually or use the UI's "
                    "'Suggest models' fallback."
                ),
            ),
        ),
    ),
    "get_embedding_provider_models": ToolDoc(
        purpose="List the model names registered on this embedding provider, from its stored row.",
        when=(
            "Use when you need the models this provider embeds with; they "
            "are the names registered on the row, read with no network "
            "call. For a live list from the upstream, use "
            "discover_embedding_models, fed the row's provider and config. "
            "Admin only."
        ),
        returns="{models: [names]}: the model names stored on the row's models field.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no embedding provider with that id",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the row",
            ),
        ),
        examples=(
            ToolExample(
                args={"provider_id": "embedding-provider-f7a8b9"},
                returns='{"models":["text-embedding-3-small","text-embedding-3-large"]}',
            ),
            ToolExample(
                args={"provider_id": "embedding-provider-5c4d3b"},
                returns="error not-found: EmbeddingProvider 'embedding-provider-5c4d3b' does not exist",
            ),
        ),
    ),
    "invalidate_embedding_provider": ToolDoc(
        purpose="Drop the cached embedder adapter for this provider so the next call rebuilds it from the stored row.",
        when=(
            "Use when a change to the provider or its upstream is not "
            "taking effect and you want the next call to rebuild the "
            "adapter; LLM and cross-encoder adapters have their own "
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
                args={"provider_id": "embedding-provider-f7a8b9"},
                returns="null",
            ),
            ToolExample(
                args={"provider_id": "embedding-provider-5c4d3b"},
                returns="error backend-error: An unexpected error occurred. The incident has been logged.",
            ),
        ),
    ),
}
