"""The docs for the ``collections_api`` toolset: the REST-backed collection tools (batch 6).

Written from the routes in ``primer/api/routers/knowledge.py`` and the
access router in ``primer/api/routers/access.py``: the returns are the
routes' JSON response bodies, and the error types are the RFC 7807 slugs
the routes answer (400 bad-request, 403 forbidden, 404 not-found, 409
conflict, 422 validation-error, 500 backend-error). The routes are
mounted at the signed-in-user tier; per-row access still applies inside
them (a collection the caller cannot read answers not-found on a by-id
read, and listings are filtered to readable rows).
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "find": ToolDoc(
        purpose=(
            "Find collection rows matching a predicate, one page at a "
            "time."
        ),
        when=(
            "Use when you need a filtered page of collections (for "
            "example, the system-owned rows) that the plain listing "
            "cannot express; a predicate of null lists every row the "
            "caller may see. The predicate body is too big for a query "
            "string, so the route is a POST."
        ),
        returns=(
            "a page `{offset, length, total, items}` of the matching "
            "collections, each as the full stored row (including its "
            "search block and its sharing)."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is missing its page request, length is "
                    "outside 1 to 200, the predicate is malformed, a sort "
                    "direction is not asc or desc, or the predicate or "
                    "the sort touches a field the route refuses"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the cursor does not belong to this request, or the "
                    "predicate cannot be translated to a query"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the rows; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "page": {"kind": "offset", "offset": 0, "length": 20},
                        "predicate": None,
                    }
                },
                returns=(
                    '{"offset":0,"length":1,"total":1,'
                    '"items":[{"id":"collection-a1b2c3d4",'
                    '"description":"Team wiki"}]}'
                ),
            ),
            ToolExample(
                args={"body": {}},
                returns="error validation-error: the body is missing its page request",
            ),
        ),
    ),
    "get_access": ToolDoc(
        purpose="Who a collection is shared with.",
        when=(
            "Use when you need who a collection is shared with, or "
            "before put_access: the rev it returns must be sent back on "
            "the next write. A collection the caller cannot read answers "
            "not-found."
        ),
        returns=(
            "`{owners, grants, public, public_tools, rev, your_level}`: "
            "the owner and grantee user refs, the read/full level of each "
            "grant, whether every signed-in caller may read, and rev, the "
            "number put_access must match."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="the collection does not exist, or the caller holds no read level on it",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the sharing; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"entity_id": "collection-a1b2c3d4"},
                returns=(
                    '{"owners":[{"id":"user-1a2b3c4d","username":"amara"}],'
                    '"grants":[{"id":"user-5e6f7a8b","username":"ben","level":"read"}],'
                    '"public":false,"public_tools":[],"rev":3,"your_level":"full"}'
                ),
            ),
            ToolExample(
                args={"entity_id": "collection-000000000000"},
                returns=(
                    "error not-found: Collection 'collection-000000000000' "
                    "does not exist"
                ),
            ),
        ),
    ),
    "put_access": ToolDoc(
        purpose="Change who a collection is shared with (owners only).",
        when=(
            "Use when re-sharing a collection you own: it replaces the "
            "whole sharing state at once. Send the rev from get_access; a "
            "stale rev is a conflict. To share an agent, use its own "
            "sharing tools instead."
        ),
        returns=(
            "the new sharing, as get_access returns it, with rev "
            "incremented."
        ),
        errors=(
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an owner of the collection",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the collection does not exist, or the caller holds no level on it",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the sent rev no longer matches, or the sharing "
                    "changed meanwhile; reload it and retry"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body names no owners at all, or a new owner or "
                    "grantee is a disabled, restricted or missing user"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "collection-a1b2c3d4",
                    "body": {
                        "owners": ["user-1a2b3c4d"],
                        "grants": {"user-5e6f7a8b": "read"},
                        "public": False,
                        "rev": 3,
                    },
                },
                returns=(
                    '{"owners":[{"id":"user-1a2b3c4d","username":"amara"}],'
                    '"grants":[{"id":"user-5e6f7a8b","username":"ben","level":"read"}],'
                    '"public":false,"public_tools":[],"rev":4,"your_level":"full"}'
                ),
            ),
            ToolExample(
                args={
                    "entity_id": "collection-a1b2c3d4",
                    "body": {"grants": {}},
                },
                returns="error validation-error: the body is missing its owners list",
            ),
        ),
    ),
    "delete_collection_document": ToolDoc(
        purpose="Delete one document at its path within a collection.",
        when=(
            "Use when removing a single page by path; it drops the "
            "entity and its body atomically and unindexes it best-effort. "
            "For a whole subtree, the collections toolset's "
            "delete_document with recursive is the wider door."
        ),
        returns="nothing: the route answers 204 when the document is gone.",
        errors=(
            ToolErrorDoc(
                type="forbidden",
                meaning="the collection is system-owned, or the caller holds a level below the write level",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the collection does not exist, or no document lives "
                    "at the path"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while deleting; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"collection_id": "kb-1", "path": "old/draft"},
                returns="the document is gone (204, no body)",
            ),
            ToolExample(
                args={"collection_id": "kb-1", "path": "no/such/page"},
                returns=(
                    "error not-found: no document at path 'no/such/page' in "
                    "collection 'kb-1'"
                ),
            ),
        ),
    ),
    "disable_collection_search": ToolDoc(
        purpose="Turn semantic search off on a collection and drop its vectors.",
        when=(
            "Use when stopping the vector index on a collection; a "
            "missing provider or an empty namespace still disables, so it "
            "always succeeds once the caller owns the collection. To read "
            "the state afterwards, use get_collection_search_status."
        ),
        returns="nothing: the route answers 204 once the search block is off.",
        errors=(
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an owner of the collection",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the collection does not exist",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while dropping the vectors; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"collection_id": "kb-1"},
                returns="search is off (204, no body)",
            ),
            ToolExample(
                args={"collection_id": "kb-0"},
                returns="error not-found: Collection 'kb-0' does not exist",
            ),
        ),
    ),
    "enable_collection_search": ToolDoc(
        purpose=(
            "Turn semantic search on on a collection and backfill its "
            "existing documents in the background."
        ),
        when=(
            "Use when starting the vector index with a named embedder and "
            "vector store provider. The call answers at once with the "
            "collection whose search state is indexing; poll the "
            "collection's search block (or get_collection_search_status) "
            "until the state is ready or error, and do not call this again "
            "while a run goes (the same config starts nothing, a different "
            "config answers a conflict). A failure leaves the partial "
            "index and the state in error; re-issuing the same PUT retries."
        ),
        returns=(
            "the updated collection row, with its search block "
            "(`{state, error}` plus the providers it names); the answer "
            "carries indexing, and the state turns ready or error as the "
            "backfill lands."
        ),
        errors=(
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller is not an owner of the collection",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the collection does not exist",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "an embedder, vector store or cross-encoder provider "
                    "the body names is not registered, or the caller may "
                    "not use it; or a backfill is already running for the "
                    "collection with a different config (disable search "
                    "first to stop it)"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body is missing its embedder or vector store provider",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "collection_id": "kb-1",
                    "body": {
                        "embedder": {
                            "provider_id": "emb-1a2b3c4d",
                            "model": "text-embedding-3-small",
                        },
                        "vector_store_provider_id": "pgv-5e6f7a8b",
                    },
                },
                returns=(
                    '{"id":"collection-a1b2c3d4","search":{"state":"indexing",'
                    '"error":null}}'
                ),
            ),
            ToolExample(
                args={"collection_id": "kb-1"},
                returns="error validation-error: the body is missing its search config",
            ),
        ),
    ),
    "get_collection_search_status": ToolDoc(
        purpose="Report a collection's search state and indexing progress.",
        when=(
            "Use when checking whether semantic search is ready, still "
            "indexing or in error, and how many documents are indexed; "
            "disabled means the search block is off."
        ),
        returns=(
            "`{state, error, documents_total, documents_indexed}`: the "
            "state (ready, indexing, error or disabled), a hint when the "
            "state is error, and the indexed-document counts."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the collection does not exist, or the caller cannot "
                    "read it"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the state; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"collection_id": "kb-1"},
                returns=(
                    '{"state":"ready","error":null,"documents_total":120,'
                    '"documents_indexed":120}'
                ),
            ),
            ToolExample(
                args={"collection_id": "kb-0"},
                returns="error not-found: Collection 'kb-0' does not exist",
            ),
        ),
    ),
    "grep_docs": ToolDoc(
        purpose="Regex line search across a collection's document bodies.",
        when=(
            "Use when you need exact-line matches over a small corpus; it "
            "scans the stored bodies line by line with a per-search time "
            "budget. For meaning-based ranking, use search or the system "
            "toolset's search_collection instead."
        ),
        returns=(
            "`{hits, truncated}`: up to max_results matches as "
            "`{path, line, excerpt}` (the matching line), and whether the "
            "cap or the budget cut the scan."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the pattern argument is missing, or max_results is outside 1 to 500",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the regex pattern is invalid, or the match budget "
                    "ran out mid-scan"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds a level on the collection that is below read",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the collection does not exist",
            ),
        ),
        examples=(
            ToolExample(
                args={"collection_id": "kb-1", "q": "TODO"},
                returns=(
                    '{"hits":[{"path":"guides/intro","line":12,'
                    '"excerpt":"TODO: link the refund page"}],'
                    '"truncated":false}'
                ),
            ),
            ToolExample(
                args={"collection_id": "kb-1", "q": "["},
                returns="error bad-request: the regex pattern is invalid",
            ),
        ),
    ),
    "import_collection_zip": ToolDoc(
        purpose="Import a zip archive's directory structure into a collection's tree.",
        when=(
            "Use when bulk-loading a wiki from an archive: directory "
            "segments and filenames become slug paths, binary or "
            "non-UTF-8 entries are reported rather than failing the "
            "import, and conflict picks what happens at an existing path. "
            "For one raw text body at a known path, the system toolset's "
            "put_document is the narrower door."
        ),
        returns=(
            "`{created, skipped, overwritten, rejected, index_failed}`: "
            "the paths written by outcome, the rejected entries with the "
            "reason, and whether the post-import index pass failed (the "
            "rows are written either way; the next pass catches up)."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the upload is missing, or a size cap is hit: the "
                    "upload over 32 MiB, an entry count over the cap, or "
                    "an archive inflating past the uncompressed cap "
                    "(each answered 413 with a problem type outside the "
                    "glossary); nothing is written then"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the upload is not a zip archive, is empty, or an "
                    "entry cannot be read"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "conflict is fail and a path already exists; the "
                    "answer carries the report of what was written before "
                    "it stopped"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the collection is system-owned, or the caller holds a level below the write level",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "collection_id": "kb-1",
                    "parent": "",
                    "conflict": "skip",
                    "body": {"file": "UEsDBBQAAAAIA..."},
                },
                returns=(
                    '{"created":["guides/intro","guides/refunds"],'
                    '"skipped":["old/notes"],"overwritten":[],'
                    '"rejected":[],"index_failed":false}'
                ),
            ),
            ToolExample(
                args={"collection_id": "kb-1", "body": {"file": ""}},
                returns="error bad-request: uploaded archive is empty",
            ),
        ),
    ),
    "list_indexed_documents": ToolDoc(
        purpose="List the entries a collection's vector store has indexed, page by page.",
        when=(
            "Use when inspecting the actual chunks behind semantic search "
            "(including the platform's internal collections, whose "
            "content lives only in the index); pass document_id to see "
            "one document's chunks. The entries come from the vector "
            "store, so search must be enabled on the collection."
        ),
        returns=(
            "`{items, total, offset, limit, truncated}`: the page of "
            "`{document_id, chunk_id, text, meta}` sorted by (document_id, "
            "chunk_id), and the window echoed back."
        ),
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "semantic search is not enabled on the collection; "
                    "enable it with enable_collection_search first"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="limit is outside 1 to 500, or offset is negative",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds a level on the collection that is below read",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the collection does not exist",
            ),
            ToolErrorDoc(
                type="provider-error",
                meaning=(
                    "the vector store provider the collection's search "
                    "block names is unreachable or fails (502/503); retry "
                    "once it is reachable"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"collection_id": "kb-1", "limit": 10, "offset": 0},
                returns=(
                    '{"items":[{"document_id":"document-a1b2c3d4e5f6",'
                    '"chunk_id":"c1","text":"Refunds are processed...",'
                    '"meta":{"path":"guides/refunds"}}],'
                    '"total":1,"offset":0,"limit":10,"truncated":false}'
                ),
            ),
            ToolExample(
                args={"collection_id": "kb-1"},
                returns=(
                    "error conflict: semantic search is not enabled on "
                    "collection 'kb-1'; enable it with PUT search first"
                ),
            ),
        ),
    ),
}
