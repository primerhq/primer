"""The docs for the ``cross_encoder_providers`` toolset: the generated find, the use-grant access pair, and the curated cross-encoder provider operations.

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
    '{"id":"cross-encoder-provider-0c1d2e","provider":"huggingface",'
    '"models":[{"name":"BAAI/bge-reranker-v2-m3"}],'
    '"config":{"token":"**********"},'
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
    '"level":"read"}],"public":false,"public_tools":[],"rev":1,"your_level":"owner"}'
)

DOCS: dict[str, ToolDoc] = {
    "find": ToolDoc(
        purpose="Page the cross-encoder provider rows that match a predicate.",
        when=(
            "Use when you need to narrow the provider rows by field before "
            "paging them; for an unfiltered page, use the system toolset's "
            "list_cross_encoder_providers. Admin only."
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
                            "right": {"kind": "value", "value": "huggingface"},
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
        purpose="Show who may use this cross-encoder provider: its use grants and your own level on it.",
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
                    "no cross-encoder provider with that id, or the caller "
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
            ToolExample(
                args={"entity_id": "cross-encoder-provider-0c1d2e"},
                returns=_VIEW,
            ),
            ToolExample(
                args={"entity_id": "cross-encoder-provider-6f5e4d"},
                returns="error not-found: CrossEncoderProvider 'cross-encoder-provider-6f5e4d' does not exist",
            ),
        ),
    ),
    "put_access": ToolDoc(
        purpose="Set who may use this cross-encoder provider: replace its use grants in full.",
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
                meaning="no cross-encoder provider with that id",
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
                    "entity_id": "cross-encoder-provider-0c1d2e",
                    "body": {
                        "owners": [],
                        "grants": {"u_9c8b7a6d": "read"},
                        "rev": 1,
                    },
                },
                returns=(
                    '{"owners":[],"grants":[{"user":{"id":"u_9c8b7a6d","username":"sam.okafor"},'
                    '"level":"read"}],"public":false,"public_tools":[],"rev":2,"your_level":"owner"}'
                ),
            ),
            ToolExample(
                args={
                    "entity_id": "cross-encoder-provider-0c1d2e",
                    "body": {"owners": [], "grants": {"u_9c8b7a6d": "read"}, "rev": 9},
                },
                returns=(
                    "error conflict: the sharing of CrossEncoderProvider "
                    "'cross-encoder-provider-0c1d2e' changed since rev 9; reload it"
                ),
            ),
        ),
    ),
    "get_cross_encoder_provider_models": ToolDoc(
        purpose="Fetch the live model list from this cross-encoder provider.",
        when=(
            "Use when you want what the configured cross-encoder adapter "
            "serves right now; it reads the row's stored (unmasked) config, "
            "so it works for a saved provider. Admin only."
        ),
        returns="{models: [names]}: the model names the adapter's list-models call answers.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no cross-encoder provider with that id",
            ),
            ToolErrorDoc(
                type="provider-error",
                meaning="the adapter failed to list its models (the Hub refused or cannot be reached)",
            ),
            ToolErrorDoc(
                type="unavailable",
                meaning="the network call failed without an answer",
            ),
        ),
        examples=(
            ToolExample(
                args={"provider_id": "cross-encoder-provider-0c1d2e"},
                returns='{"models":["BAAI/bge-reranker-v2-m3"]}',
            ),
            ToolExample(
                args={"provider_id": "cross-encoder-provider-6f5e4d"},
                returns="error not-found: CrossEncoderProvider 'cross-encoder-provider-6f5e4d' does not exist",
            ),
        ),
    ),
    "invalidate_cross_encoder_provider": ToolDoc(
        purpose="Drop the cached cross-encoder adapter for this provider so the next call rebuilds it from the stored row.",
        when=(
            "Use when a change to the provider or its upstream is not "
            "taking effect and you want the next call to rebuild the "
            "adapter; LLM and embedding adapters have their own invalidate "
            "tools. Admin only."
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
                args={"provider_id": "cross-encoder-provider-0c1d2e"},
                returns="null",
            ),
            ToolExample(
                args={"provider_id": "cross-encoder-provider-6f5e4d"},
                returns="error backend-error: An unexpected error occurred. The incident has been logged.",
            ),
        ),
    ),
}
