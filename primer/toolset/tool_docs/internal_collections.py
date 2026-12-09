"""The docs for the ``internal_collections`` toolset: the internal collections subsystem (batch 6).

Written from the routes in
``primer/api/routers/internal_collections.py``: the returns are the
routes' JSON response bodies, and the error types are the RFC 7807 slugs
the routes answer (404 not-found, 409 conflict, 422 validation-error,
500 backend-error, plus the dispatch's own route-tool-timeout). The
router is mounted at the admin tier. The config row is the system
collection's search toggle: one row, four reserved internal collections
behind it.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "put_config": ToolDoc(
        purpose=(
            "Activate or re-configure the internal collections "
            "subsystem: the embedding provider and model that vectorise "
            "the platform's own corpus, and the search provider that "
            "backs the four reserved internal collections."
        ),
        when=(
            "Use when the operator turns the subsystem on or changes its "
            "optional reranker; the vector-space fields (embedding "
            "provider, model, search provider) freeze once the subsystem "
            "is activated, so changing them needs a deactivation first."
        ),
        returns=(
            "the stored config row "
            "`{id, embedding_provider_id, embedding_model, "
            "search_provider_id, cross_encoder, activated_at}`."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "search_provider_id does not refer to a known "
                    "semantic search provider row"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the body changes a vector-space field while the "
                    "subsystem is active; deactivate first, then "
                    "re-configure and re-bootstrap"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body is missing its embedding provider, model or search provider",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while storing the row; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "embedding_provider_id": "emb-1a2b3c4d",
                        "embedding_model": "text-embedding-3-small",
                        "search_provider_id": "pgv-5e6f7a8b",
                    }
                },
                returns=(
                    '{"id":"_internal_collections_config",'
                    '"embedding_provider_id":"emb-1a2b3c4d",'
                    '"embedding_model":"text-embedding-3-small",'
                    '"search_provider_id":"pgv-5e6f7a8b","cross_encoder":null,'
                    '"activated_at":null}'
                ),
            ),
            ToolExample(
                args={"body": {"embedding_provider_id": "emb-1a2b3c4d"}},
                returns=(
                    "error validation-error: the body is missing its "
                    "embedding model and search provider"
                ),
            ),
        ),
    ),
    "get_config": ToolDoc(
        purpose="Read the internal collections subsystem's activation config.",
        when=(
            "Use when reading the subsystem's current state or verifying "
            "a config write; with allow_missing, an unconfigured "
            "subsystem answers an unconfigured marker instead of a "
            "not-found."
        ),
        returns=(
            "the config row as put_config stores it, or "
            "`{configured: false}` when the subsystem has no config row "
            "and allow_missing is set."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the subsystem is not configured and allow_missing is not set",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the row; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"allow_missing": True},
                returns='{"configured": false}',
            ),
            ToolExample(
                args={},
                returns=(
                    "error not-found: internal collections subsystem is "
                    "not configured; PUT the config to activate"
                ),
            ),
        ),
    ),
    "delete_config": ToolDoc(
        purpose=(
            "Clear the internal collections subsystem config: deactivate "
            "the subsystem, disable semantic search on the system "
            "collection and drop the four reserved collections from the "
            "backing search provider."
        ),
        when=(
            "Use when the operator turns the subsystem off, or as the "
            "first step to change its vector space once it is active; the "
            "optional reranker does not need a deactivation to change."
        ),
        returns="nothing: the route answers 204 once the config row is cleared.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the subsystem is not configured; nothing to delete",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while clearing; the config stays in place, so a retry is safe",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns="the config is cleared (204, no body)",
            ),
            ToolExample(
                args={},
                returns=(
                    "error not-found: internal collections subsystem is "
                    "not configured; nothing to delete"
                ),
            ),
        ),
    ),
    "bootstrap": ToolDoc(
        purpose=(
            "Enable semantic search on the system collection and index its "
            "documents in the background."
        ),
        when=(
            "Use when you have written the subsystem config and want to "
            "index the system collection. The call answers at once with "
            "status running and state indexing; poll bootstrap_status "
            "until the state is ready or error, and do not call this again "
            "while a run goes (the same config starts nothing, a different "
            "config answers a conflict)."
        ),
        returns=(
            "`{status, state, collection_id, error, search}`: status is "
            "running while the backfill goes (state indexing), succeeded "
            "once ready, failed on error; plus the system collection's id, "
            "an error hint when failed, and the search block."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the subsystem is not configured; write the config first",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "an embedder or search provider the config names is "
                    "not registered, or the caller may not use it; or a "
                    "backfill is already running with a different config "
                    "(delete the config to stop it, then re-configure)"
                ),
            ),
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning=(
                    "the call outlived the dispatch budget; read "
                    "bootstrap_status for the outcome"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while enabling or indexing; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"status":"running","state":"indexing",'
                    '"collection_id":"system","error":null,'
                    '"search":{"state":"indexing","error":null}}'
                ),
            ),
            ToolExample(
                args={},
                returns=(
                    "error not-found: internal collections subsystem is "
                    "not configured; PUT the config first"
                ),
            ),
        ),
    ),
    "bootstrap_status": ToolDoc(
        purpose=(
            "Read the system collection's search state in the console's "
            "polling vocabulary, with the indexed document counts."
        ),
        when=(
            "Use when verifying the bootstrap's durable outcome after the "
            "bootstrap call, or polling the subsystem's state; it always "
            "answers, with an idle row when no bootstrap has ever run."
        ),
        returns=(
            "`{state, status, error, documents_total, "
            "documents_indexed}`: the authoritative state (ready, "
            "indexing, error or disabled), the terminal-vocabulary "
            "mirror (succeeded, running, failed or idle), an error hint "
            "when in error, and the indexed-document counts."
        ),
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the state; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"state":"ready","status":"succeeded","error":null,'
                    '"documents_total":34,"documents_indexed":34}'
                ),
            ),
            ToolExample(
                args={},
                returns="error backend-error: internal error",
            ),
        ),
    ),
}
