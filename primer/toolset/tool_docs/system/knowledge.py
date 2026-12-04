"""The docs for the ``system`` toolset's knowledge area (batch 6).

Twenty tools: the collection and document rows of the generic CRUD
factory (``primer/toolset/_system_crud.py``'s ``_crud_tools_for``, wired
with the collection access rules of
``primer/toolset/_collection_access.py``) and the curated document tools
(the content doors: ``list_documents``, ``put_document``,
``move_document``, and the write, search and refresh tools). Each doc is
written from the handler: the returns and the error types are what the
handler really answers. A collection the caller holds no level on
answers exactly like a missing one (``not-found``); a level below the
one the call needs answers ``forbidden``; a write on a system-owned
collection is refused whoever asks. ``get_document_content`` (the line-window content door) is documented by
batch 1. The two git collection tools (``sync_collection`` and ``push_collection``, built by
``_collection_extras``) follow: ``bad-request`` for a missing or invalid git source, ``conflict``
for the per-collection sync lock and a non-fast-forward push.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "create_collection": ToolDoc(
        purpose=(
            "Create a new collection row from the full ``entity`` body; "
            "the server assigns the id when the body omits it."
        ),
        when=(
            "Use when adding a wiki to hold documents. A duplicate id "
            "answers conflict, and an id reserved for the platform (its "
            "internal prefix or the platform wiki's id) answers "
            "validation-error. The ``system`` flag belongs to the "
            "platform: a create that sets it answers forbidden. A "
            "``search`` block whose providers the caller may not use "
            "answers conflict, as the enable route would."
        ),
        returns=(
            "the stored Collection row (the id as assigned, the sharing "
            "set to the caller)."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="the entity body is missing",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body does not validate, or its id is not a valid "
                    "slug or is reserved for the platform"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "a collection with the id already exists, or the "
                    "search block names providers the caller may not use"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the body sets the platform-owned ``system`` flag",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while storing the row; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"entity": {"id": "kb-1", "description": "Team wiki"}},
                returns=(
                    '{"id":"kb-1","description":"Team wiki","system":false,'
                    '"search":null}'
                ),
            ),
            ToolExample(
                args={"entity": {}},
                returns="error validation-error: the body is missing its description",
            ),
        ),
    ),
    "get_collection": ToolDoc(
        purpose="Fetch one collection by ``id``; returns the full entity row.",
        when=(
            "Use when you know the exact id and need the row (description, "
            "``system`` flag, ``search`` block); a row the caller cannot "
            "read answers exactly like a missing id."
        ),
        returns="the stored Collection row.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the collection does not exist, or the caller holds no "
                    "level on it"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller's level on the collection is below read",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "kb-1"},
                returns=(
                    '{"id":"kb-1","description":"Team wiki","system":false,'
                    '"search":null}'
                ),
            ),
            ToolExample(
                args={"id": "kb-missing"},
                returns="error not-found: Collection 'kb-missing' does not exist",
            ),
        ),
    ),
    "list_collections": ToolDoc(
        purpose="List the collections the caller can read, one page at a time.",
        when=(
            "Use when you need to browse or paginate collections; not for "
            "one known id (use get_collection) or a predicate (use "
            "find_collections). The page is scoped to the caller's "
            "access."
        ),
        returns=(
            "`{items, length, total, next_cursor}`: a page of Collection "
            "rows."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "both offset and cursor are supplied, or an order_by "
                    "direction is not asc or desc"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the limit is outside 1 to 200, or a cursor does not "
                    "belong to this request"
                ),
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while reading the rows; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"offset": 0, "limit": 20},
                returns=(
                    '{"items":[{"id":"kb-1","description":"Team wiki"}],'
                    '"length":1,"total":1,"next_cursor":null}'
                ),
            ),
            ToolExample(
                args={"offset": 0, "cursor": "abc"},
                returns="error bad-request: supply either offset or cursor, not both",
            ),
        ),
    ),
    "update_collection": ToolDoc(
        purpose=(
            "Replace an existing collection row; pass ``id`` and the full "
            "``entity`` (replaces, does not patch)."
        ),
        when=(
            "Use when overwriting a whole row; the body ``id`` must equal "
            "the path ``id``. The ``system`` flag and the ``search`` block "
            "belong to the platform: changing either answers forbidden "
            "(send the stored values back unchanged; leaving ``search`` "
            "out means no search)."
        ),
        returns="the updated Collection row.",
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning="the id or the entity body is missing",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the body id differs from the path id, or the sharing "
                    "changed between the read and the write"
                ),
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the collection does not exist",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the body changes the ``system`` flag or the ``search`` "
                    "block, or the caller's level is below full"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the entity body does not validate",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while writing the row; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "kb-1", "entity": {"id": "kb-1", "description": "Team wiki, revised"}},
                returns="the updated Collection row",
            ),
            ToolExample(
                args={"id": "kb-1", "entity": "not-an-object"},
                returns="error validation-error: the entity body must be an object",
            ),
        ),
    ),
    "delete_collection": ToolDoc(
        purpose=(
            "Delete a collection and everything it owns; returns "
            "``{deleted, id}``."
        ),
        when=(
            "Use when removing a wiki and its documents. The delete is a "
            "cascade: its documents, their content and its vector chunks "
            "go first (the vector namespace is dropped, then the "
            "documents, then the row). If the vector store cannot be "
            "reached the delete is refused and nothing is changed."
        ),
        returns="`{deleted: true, id}`.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the id argument is missing",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the collection does not exist",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the caller's level is below owner, or the collection "
                    "is system-owned and read-only"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "documents keep being added to the collection while "
                    "the cascade runs; stop the writer and retry"
                ),
            ),
            ToolErrorDoc(
                type="provider-error",
                meaning=(
                    "the vector store cannot be reached while dropping the "
                    "index; nothing was changed"
                ),
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while deleting; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "kb-1"},
                returns='{"deleted":true,"id":"kb-1"}',
            ),
            ToolExample(
                args={"id": "kb-missing"},
                returns="error not-found: Collection 'kb-missing' does not exist",
            ),
        ),
    ),
    "find_collections": ToolDoc(
        purpose=(
            "Find collection rows matching a predicate tree; same "
            "pagination as list_collections."
        ),
        when=(
            "Use when filtering collections by field values; pass "
            "``predicate=null`` to match all (a page of every readable "
            "collection). The page is scoped to the caller's access."
        ),
        returns=(
            "`{items, length, total, next_cursor}`: a page of the matching "
            "Collection rows."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "both offset and cursor are supplied, or an order_by "
                    "direction is not asc or desc"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the limit is outside 1 to 200, a cursor does not "
                    "belong to this request, or a predicate the backend "
                    "cannot translate"
                ),
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while reading the rows; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "predicate": {
                        "kind": "predicate",
                        "left": {"kind": "field", "name": "system"},
                        "op": "=",
                        "right": {"kind": "value", "value": False},
                    }
                },
                returns="a page of the non-system collections",
            ),
            ToolExample(
                args={"offset": 0, "cursor": "abc"},
                returns="error bad-request: supply either offset or cursor, not both",
            ),
        ),
    ),
    "get_document": ToolDoc(
        purpose=(
            "Fetch one document row by ``id``; returns the full entity "
            "(title, meta and place in the tree, no body)."
        ),
        when=(
            "Use when you know the document's exact id. The document "
            "inherits its collection's access: a row whose collection the "
            "caller cannot read answers exactly like a missing id."
        ),
        returns="the stored Document row.",
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the document does not exist, or its collection does "
                    "not exist or the caller holds no level on it"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the caller's level on the document's collection is "
                    "below read"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "document-a1b2c3d4e5f6"},
                returns=(
                    '{"id":"document-a1b2c3d4e5f6","collection_id":"kb-1",'
                    '"slug":"intro","path":"guides/intro","title":"Intro"}'
                ),
            ),
            ToolExample(
                args={"id": "document-missing"},
                returns="error not-found: Document 'document-missing' does not exist",
            ),
        ),
    ),
    "find_documents": ToolDoc(
        purpose=(
            "Find document rows matching a predicate tree; same "
            "pagination as the entity ``list`` tools."
        ),
        when=(
            "Use when you want a predicate over document rows (by "
            "collection, by a meta field); pass ``predicate=null`` for "
            "every document row the caller can read. The page is scoped "
            "to the collections the caller can read."
        ),
        returns=(
            "`{items, length, total, next_cursor}`: a page of the matching "
            "Document rows."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "both offset and cursor are supplied, or an order_by "
                    "direction is not asc or desc"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the limit is outside 1 to 200, a cursor does not "
                    "belong to this request, or a predicate the backend "
                    "cannot translate"
                ),
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while reading the rows; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "predicate": {
                        "kind": "predicate",
                        "left": {"kind": "field", "name": "collection_id"},
                        "op": "=",
                        "right": {"kind": "value", "value": "kb-1"},
                    }
                },
                returns="a page of the documents in the collection",
            ),
            ToolExample(
                args={"offset": 0, "cursor": "abc"},
                returns="error bad-request: supply either offset or cursor, not both",
            ),
        ),
    ),
    "list_collection_documents": ToolDoc(
        purpose=(
            "List the document rows belonging to one collection, one page "
            "at a time."
        ),
        when=(
            "Use when you want every document under a collection id (a "
            "server-side filter on ``collection_id``); bodies are not "
            "included. For the path hierarchy with sizes, use "
            "list_documents; for exact metadata matching, use "
            "find_collection_documents_by_meta."
        ),
        returns=(
            "`{items, length, total, next_cursor}`: a page of Document "
            "rows (the entity fields: collection, place in the tree, "
            "title and meta)."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "both offset and cursor are supplied, or an order_by "
                    "direction is not asc or desc"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the limit is outside 1 to 200, or a cursor does not "
                    "belong to this request"
                ),
            ),
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the collection does not exist, or the caller holds no "
                    "level on it"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller's level on the collection is below read",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while reading the rows; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"collection_id": "kb-1", "limit": 20},
                returns=(
                    '{"items":[{"id":"document-a1b2c3d4e5f6","path":'
                    '"guides/intro"}],"length":1,"total":1,'
                    '"next_cursor":null}'
                ),
            ),
            ToolExample(
                args={"collection_id": "kb-missing"},
                returns="error not-found: Collection 'kb-missing' does not exist",
            ),
        ),
    ),
    "find_collection_documents_by_meta": ToolDoc(
        purpose="Find a collection's documents by exact metadata equality.",
        when=(
            "Use when you want exact metadata matching (``meta_filter`` is "
            "a flat `{key: value}` dict joined with AND); not for "
            "free-text relevance (use search_collection) nor for richer "
            "predicates (use find_documents)."
        ),
        returns=(
            "`{items, length, total, next_cursor}`: a page of the matching "
            "Document rows."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "both offset and cursor are supplied, or an order_by "
                    "direction is not asc or desc"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the limit is outside 1 to 200, or a cursor does not "
                    "belong to this request"
                ),
            ),
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the collection does not exist, or the caller holds no "
                    "level on it"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller's level on the collection is below read",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while reading the rows; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"collection_id": "kb-1", "meta_filter": {"source": "web"}},
                returns=(
                    '{"items":[{"id":"document-a1b2c3d4e5f6","path":'
                    '"web/notes"}],"length":1,"total":1,"next_cursor":null}'
                ),
            ),
            ToolExample(
                args={"collection_id": "kb-1", "offset": 5, "cursor": "abc"},
                returns="error bad-request: supply either offset or cursor, not both",
            ),
        ),
    ),
    "search_collection": ToolDoc(
        purpose=(
            "Run semantic search over a collection's document contents, "
            "vectorising the query with the collection's own embedder."
        ),
        when=(
            "Use when you want free-text relevance ranking over document "
            "content; for exact metadata matching use "
            "find_collection_documents_by_meta. Search must be enabled on "
            "the collection, and its providers must be usable by the "
            "caller."
        ),
        returns=(
            "`{hits: [{document_id, chunk_id, score, text, meta}]}` ranked "
            "most-relevant first; an empty list when nothing is indexed "
            "yet."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the collection or query argument is missing, or top_k "
                    "is outside 1 to 100"
                ),
            ),
            ToolErrorDoc(
                type="unavailable",
                meaning=(
                    "no search registry is wired into this process; the "
                    "other doors (grep, the document tree) remain "
                    "available"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "search is not enabled on the collection, or its "
                    "providers are not usable by the caller"
                ),
            ),
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the collection, or the embedder or vector-store "
                    "provider it names, does not exist"
                ),
            ),
            ToolErrorDoc(
                type="provider-error",
                meaning=(
                    "the embedder or the vector store failed while running "
                    "the search"
                ),
            ),
            ToolErrorDoc(
                type="search-error",
                meaning="the similarity search itself failed",
            ),
        ),
        examples=(
            ToolExample(
                args={"collection_id": "kb-1", "query": "onboarding", "top_k": 5},
                returns=(
                    '{"hits":[{"document_id":"document-a1b2c3d4e5f6",'
                    '"chunk_id":"chunk-01","score":0.91,"text":"Welcome '
                    'to the team...","meta":{}}]}'
                ),
            ),
            ToolExample(
                args={"collection_id": "kb-1", "query": "onboarding"},
                returns=(
                    "error conflict: semantic search is not enabled on this "
                    "collection"
                ),
            ),
        ),
    ),
    "refresh_collection": ToolDoc(
        purpose="Re-embed every document in a collection.",
        when=(
            "Use when you have swapped the embedder and want the existing "
            "documents re-vectorised against the new model; it needs "
            "owner access on the collection. The call is a stub: until "
            "the SearchService ingestion pipeline lands it always "
            "answers not-implemented."
        ),
        returns="a refresh acknowledgement once implemented.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the collection argument is missing",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the collection does not exist, or the caller holds no "
                    "level on it"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the caller's level is below owner, or the collection "
                    "is system-owned and read-only"
                ),
            ),
            ToolErrorDoc(
                type="not-implemented",
                meaning=(
                    "always, until the SearchService ingestion pipeline "
                    "lands; nothing is re-embedded"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"collection_id": "kb-1"},
                returns=(
                    "error not-implemented: refresh requires the "
                    "SearchService ingestion pipeline; not yet implemented"
                ),
            ),
            ToolExample(
                args={},
                returns="error validation-error: the collection argument is missing",
            ),
        ),
    ),
    "create_document": ToolDoc(
        purpose=(
            "Create an empty document at ``parent_id``/``slug`` in a "
            "collection and return it; the service assigns the id."
        ),
        when=(
            "Use when you want a document node with no body yet (put the "
            "text in afterwards with put_document, or create it with its "
            "body in one call using put_document alone). Any ``id`` in "
            "``entity`` is ignored: read the id from the result. ``path`` "
            "must equal the parent's path plus ``/slug`` (or just "
            "``slug`` at the root); ``slug`` matches [a-z0-9-]. A path "
            "that already exists answers conflict, an unknown collection "
            "or parent answers not-found, and a system-owned collection "
            "answers forbidden."
        ),
        returns="the created Document row, with its assigned id.",
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the entity body is missing, its path does not equal "
                    "the parent's path plus the slug, its slug does not "
                    "match [a-z0-9-], or the parent document lives in "
                    "another collection"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the entity body does not validate",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the collection or the parent document does not exist, "
                    "or the caller holds no level on the collection"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="a document already lives at the path",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the caller's level on the collection is below full, "
                    "or the collection is system-owned and read-only"
                ),
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while writing; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity": {
                        "collection_id": "kb-1",
                        "slug": "notes",
                        "path": "notes",
                        "title": "Notes",
                    }
                },
                returns="the created Document row, with its assigned id",
            ),
            ToolExample(
                args={
                    "entity": {
                        "collection_id": "kb-1",
                        "slug": "notes",
                        "path": "wrong/path",
                    }
                },
                returns=(
                    "error bad-request: path is derived from parent_id and "
                    "slug: expected 'notes', got 'wrong/path'"
                ),
            ),
        ),
    ),
    "update_document": ToolDoc(
        purpose=(
            "Change a document's ``title`` and ``meta`` by ``id``; the "
            "body, path and place in the tree are untouched."
        ),
        when=(
            "Use when renaming or re-labelling a document: send the full "
            "row as read by the matching get_document. A changed ``path`` "
            "or ``slug`` answers bad-request (use move_document to "
            "relocate it, and put_document for the body); a document "
            "moved between the read and the write answers conflict."
        ),
        returns="the updated Document row.",
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the id or entity is missing, or the body changes the "
                    "path, slug, parent or collection"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the entity body does not validate",
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the body id differs from the path id, or the document "
                    "was moved while the update ran; nothing was changed"
                ),
            ),
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the document does not exist, or its collection does "
                    "not exist or the caller holds no level on it"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the caller's level on the collection is below full, "
                    "or the collection is system-owned and read-only"
                ),
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while writing; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "id": "document-0123456789ab",
                    "entity": {
                        "id": "document-0123456789ab",
                        "collection_id": "kb-1",
                        "slug": "notes",
                        "path": "notes",
                        "title": "Meeting notes",
                        "meta": {"owner": "ops"},
                    },
                },
                returns="the updated Document row",
            ),
            ToolExample(
                args={"id": "document-0123456789ab", "entity": {}},
                returns=(
                    "error validation-error: the entity is missing "
                    "collection_id, slug and path"
                ),
            ),
        ),
    ),
    "delete_document": ToolDoc(
        purpose=(
            "Delete a document by ``id``: its entity, its body and its "
            "search index entries; returns ``{deleted, id}``."
        ),
        when=(
            "Use when removing one document. A document that still has "
            "children is refused (conflict): delete the children first; "
            "the collections toolset's delete_document can take a whole "
            "subtree with recursive."
        ),
        returns="`{deleted: true, id}`.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the id argument is missing",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the document does not exist, or its collection does "
                    "not exist or the caller holds no level on it"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the document still has child documents",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the caller's level on the collection is below full, "
                    "or the collection is system-owned and read-only"
                ),
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while deleting; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"id": "document-0123456789ab"},
                returns='{"deleted":true,"id":"document-0123456789ab"}',
            ),
            ToolExample(
                args={"id": "document-a1b2c3d4e5f6"},
                returns=(
                    "error conflict: document 'guides' has child documents; "
                    "delete them first"
                ),
            ),
        ),
    ),
    "put_document": ToolDoc(
        purpose="Upsert a document body at a path within a collection.",
        when=(
            "Use when you have raw text to store at a path: the body goes "
            "to the content store addressed by (collection_id, path), the "
            "entity is created or replaced at that path, and a search-on "
            "collection re-indexes the document best-effort after the "
            "write. An oversized body is refused, like the REST route's "
            "413."
        ),
        returns="the stored Document entity.",
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the arguments do not validate, or the body is over "
                    "the size cap"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="a write the content service refuses for the path",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the collection does not exist, or the caller holds no "
                    "level on it"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the caller's level on the collection is below full, "
                    "or the collection is system-owned and read-only"
                ),
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while writing; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "collection_id": "kb-1",
                    "path": "onboarding.md",
                    "content": "Welcome to the team.",
                    "title": "Onboarding Guide",
                },
                returns="the stored Document entity",
            ),
            ToolExample(
                args={"collection_id": "kb-1", "path": "onboarding.md"},
                returns="error validation-error: the content argument is missing",
            ),
        ),
    ),
    "list_documents": ToolDoc(
        purpose="List a collection's documents by path, without bodies.",
        when=(
            "Use when you want the path hierarchy of a collection; pass "
            "an optional ``prefix`` to scope to a subtree. At most 1000 "
            "entries per page: pass ``next_after_path`` back as "
            "``after_path`` for the next page. To read a body, use "
            "get_document_content."
        ),
        returns=(
            "`{documents: [{path, document_id, size}], "
            "next_after_path}` (null on the last page)."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the arguments do not validate (the limit is outside 1 "
                    "to 1000)"
                ),
            ),
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the collection does not exist, or the caller holds no "
                    "level on it"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller's level on the collection is below read",
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while listing; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"collection_id": "kb-1", "prefix": "concepts/"},
                returns=(
                    '{"documents":[{"path":"concepts/slo.md",'
                    '"document_id":"document-a1b2c3d4e5f6","size":1024}],'
                    '"next_after_path":null}'
                ),
            ),
            ToolExample(
                args={"collection_id": "kb-1", "limit": 5000},
                returns="error validation-error: the limit must be between 1 and 1000",
            ),
        ),
    ),
    "move_document": ToolDoc(
        purpose=(
            "Move a document from one path to another within a "
            "collection."
        ),
        when=(
            "Use when you want to rename or relocate a document; the same "
            "entity keeps its id and body, only the path changes. A "
            "source path that does not exist answers not-found, a "
            "destination path that is already taken answers conflict, and "
            "a destination that is the document itself or a path inside "
            "its own subtree answers bad-request."
        ),
        returns="`{moved: true, collection_id, from, to}`.",
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the destination is the document itself, or a path "
                    "inside its own subtree"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the collection, from or to argument is missing"
                ),
            ),
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the source path holds no document, or the collection "
                    "does not exist or the caller holds no level on it"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the destination path is already taken",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the caller's level on the collection is below full, "
                    "or the collection is system-owned and read-only"
                ),
            ),
            ToolErrorDoc(
                type="storage-error",
                meaning="a backend storage failure while moving; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "collection_id": "kb-1",
                    "from": "draft.md",
                    "to": "concepts/final.md",
                },
                returns=(
                    '{"moved":true,"collection_id":"kb-1","from":"draft.md",'
                    '"to":"concepts/final.md"}'
                ),
            ),
            ToolExample(
                args={
                    "collection_id": "kb-1",
                    "from": "draft.md",
                    "to": "onboarding.md",
                },
                returns=(
                    "error conflict: 'onboarding.md' is already taken in "
                    "the collection"
                ),
            ),
        ),
    ),
    "get_document_content": ToolDoc(
        purpose="Read a document's body from a collection's content store, as a line window.",
        when=(
            "Use when you know a document's path inside a collection and want its text; "
            "``offset`` is the 0-indexed first line (the ``workspace__read`` meaning), "
            "``limit`` caps the lines, and ``pattern`` returns only the window's lines "
            "that match it. Not for listing the collection's documents (use "
            "``list_documents``), for searching across them (use the search tools) or for "
            "writing one (use ``put_document``). Needs read access on the collection. A "
            "collection you hold no access to answers type=not-found, as an unknown id "
            "does; a level below read answers type=forbidden."
        ),
        returns=(
            "``{id, collection_id, path, title, content}``: the document's identity and "
            "the window's lines joined with newlines. With none of ``offset``, "
            "``limit`` or ``pattern`` set, the body comes back whole under ``content`` "
            "and nothing else. With any set, the answer adds ``total_lines``, "
            "``start_line`` and ``end_line`` (1-indexed, inclusive, of the window) and "
            "``truncated`` (true when lines exist after the window); with a pattern, "
            "``content`` holds only the matching lines and the answer adds ``matches`` "
            "(``[{line, text}]``, the 1-indexed body line and its text, at most 500; a "
            "cap that cut the list sets ``truncated``)."
        ),
        errors=(
            ToolErrorDoc(type="validation-error", meaning="a missing argument, a negative offset, or a limit below 1"),
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "an unknown collection, a collection you hold no access to, or a "
                    "path that names no document"
                ),
            ),
            ToolErrorDoc(type="forbidden", meaning="a level below read on the collection"),
            ToolErrorDoc(type="bad-request", meaning="an invalid pattern, or one that overruns its match budget"),
            ToolErrorDoc(type="storage-error", meaning="a content-store failure while reading the body"),
        ),
        examples=(
            ToolExample(
                args={"collection_id": "kb-1", "path": "concepts/slo.md", "offset": 0, "limit": 40},
                returns="{id, collection_id, path, title, content, total_lines, start_line, end_line, truncated}",
            ),
            ToolExample(
                args={"collection_id": "kb-1", "path": ""},
                returns="error validation-error: path: input should have at least 1 character",
            ),
        ),
    ),
    "sync_collection": ToolDoc(
        purpose=(
            "Sync a git-backed collection from its source repository now: clone "
            "or fetch the configured branch and make the collection's documents "
            "equal the repository tree."
        ),
        when=(
            "Use when the user asks to refresh, fetch, pull, or update a "
            "git-backed collection's documents from its repository, or right "
            "after the remote repository changed. To send the collection's "
            "local edits back to the repository, use push_collection instead."
        ),
        returns=(
            "`{report, collection}`: the report is `{commit, created, "
            "updated, deleted, skipped}` (the synced commit sha and the "
            "document paths per outcome); the collection is the row after "
            "the sync, with its fresh source state."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the collection_id argument is missing or empty",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the collection does not exist or is not visible to the caller",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller lacks full access to the collection",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the collection has no git source, the source's secret "
                    "cannot be resolved (not found, or no secret provider is "
                    "configured), or the repository tree cannot be applied"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "a sync of this collection is already running: the "
                    "per-collection sync lock is held"
                ),
            ),
            ToolErrorDoc(
                type="tool-error",
                meaning=(
                    "a git or backend failure while fetching or applying the "
                    "tree that the handler could not classify more precisely; "
                    "the failure is recorded on the collection's source state "
                    "(status=error)"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"collection_id": "kb-runbooks"},
                returns=(
                    '{"report":{"commit":"9f31c2ab","created":[],"updated":["runbooks/backup.md"],'
                    '"deleted":[],"skipped":[]},"collection":{"source":{"state":{"status":"idle"}}}}'
                ),
            ),
            ToolExample(
                args={"collection_id": "kb-plain"},
                returns="error bad-request: collection 'kb-plain' has no git source to sync",
            ),
        ),
    ),
    "push_collection": ToolDoc(
        purpose=(
            "Push a writable git-backed collection's local document changes "
            "back to its source: one commit of the pending documents, then a "
            "direct commit to the branch or a pull request against it."
        ),
        when=(
            "Use when the user asks to push, publish, or send a writable "
            "git-backed collection's local edits to its repository. To fetch "
            "the repository's new contents instead, use sync_collection."
        ),
        returns=(
            "`{commit, branch, pr, manual}`: the sha that landed (null when "
            "there was nothing to push), the head branch for a pull request, "
            "the opened request (null on a direct commit), or the manual "
            "note for the forges this release does not open requests through."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning="the collection_id argument is missing or empty",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning="the collection does not exist or is not visible to the caller",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the caller lacks full access, or the collection is a "
                    "read-only git mirror"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the collection has no git source, the source is not "
                    "writable, or the source's secret cannot be resolved "
                    "(not found, or no secret provider is configured)"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "a sync or push is already running, the collection has "
                    "no synced cache yet, or the remote branch moved since "
                    "the last sync (sync first; a push never forces)"
                ),
            ),
            ToolErrorDoc(
                type="tool-error",
                meaning=(
                    "a git or backend failure while committing or pushing "
                    "that the handler could not classify more precisely"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"collection_id": "kb-runbooks", "message": "docs: add backup runbook"},
                # a direct push: the code only sets branch in pull_request mode
                returns='{"commit":"4c8e0d1f","branch":null,"pr":null,"manual":null}',
            ),
            ToolExample(
                args={"collection_id": "kb-mirror"},
                returns="error forbidden: this collection mirrors a git repository and is read-only",
            ),
        ),
    ),
}
