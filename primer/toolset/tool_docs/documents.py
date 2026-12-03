"""The docs for the ``documents`` toolset: the REST-backed document tools (batch 6).

Written from the document router in ``primer/api/routers/knowledge.py``:
the returns are the routes' JSON response bodies, and the error types are
the RFC 7807 slugs the routes answer (400 bad-request, 403 forbidden,
404 not-found, 409 conflict, 422 validation-error, 500 backend-error).
The router is mounted at the signed-in-user tier; a document inherits its
collection's access (a write needs full, and a document in a collection
the caller cannot read answers not-found), and a document's place in the
tree is immutable through this door.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "find": ToolDoc(
        purpose=(
            "Find document rows matching a predicate, one page at a "
            "time."
        ),
        when=(
            "Use when you need a filtered page of document rows (for "
            "example, the rows of one collection by id) that the plain "
            "listing cannot express; a predicate of null lists every row "
            "in the collections the caller may read. The predicate body "
            "is too big for a query string, so the route is a POST."
        ),
        returns=(
            "a page `{offset, length, total, items}` of the matching "
            "document rows (the entity fields: collection, place in the "
            "tree, title and meta), bodies not included."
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
                        "predicate": {
                            "kind": "predicate",
                            "left": {"kind": "field", "name": "collection_id"},
                            "op": "=",
                            "right": {"kind": "value", "value": "kb-1"},
                        },
                        "page": {"kind": "offset", "offset": 0, "length": 20},
                    }
                },
                returns=(
                    '{"offset":0,"length":1,"total":1,"items":['
                    '{"id":"document-a1b2c3d4e5f6","collection_id":"kb-1",'
                    '"slug":"intro","path":"guides/intro"}]}'
                ),
            ),
            ToolExample(
                args={"body": {}},
                returns="error validation-error: the body is missing its page request",
            ),
        ),
    ),
    "list": ToolDoc(
        purpose="List document rows, one page at a time.",
        when=(
            "Use when you need to browse or paginate the document rows in "
            "the collections the caller may read; for one known id or a "
            "predicate, use the matching get or find. The q parameter is "
            "accepted but ignored for documents."
        ),
        returns=(
            "a page `{offset, length, total, items}` of the document rows "
            "(the entity fields, bodies not included), offset-paged with "
            "a default page of 20."
        ),
        errors=(
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "both offset and cursor are supplied, or a sort "
                    "direction is not asc or desc"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="limit is outside 1 to 200, or the sort names a field the route refuses",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the rows; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={"limit": 20, "offset": 0},
                returns=(
                    '{"offset":0,"length":1,"total":1,"items":['
                    '{"id":"document-a1b2c3d4e5f6","slug":"intro",'
                    '"path":"guides/intro"}]}'
                ),
            ),
            ToolExample(
                args={"offset": 0, "cursor": "abc123"},
                returns=(
                    "error bad-request: supply either ?offset or ?cursor, "
                    "not both"
                ),
            ),
        ),
    ),
    "update": ToolDoc(
        purpose="Replace a document row by id: title and meta only.",
        when=(
            "Use when renaming or re-labelling a document row: send the "
            "full row as read by the matching get. The body, path and "
            "place in the tree are written by the content doors "
            "(put_document and move_document), and a changed path, slug, "
            "parent or collection is refused here."
        ),
        returns=(
            "the updated document row (title and meta changed, the rest "
            "as stored)."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the body is not a well-formed document row, a text "
                    "field is over the route's cap, or the embedder "
                    "dimension does not match the collection's index "
                    "(the row is written first; the index refusal "
                    "answers 422 with a problem type outside the "
                    "glossary)"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="the body id does not match the path id",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the caller holds a level on the document's collection that is below the write level",
            ),
            ToolErrorDoc(
                type="not-found",
                meaning=(
                    "the document does not exist, or it lives in a "
                    "collection the caller cannot read"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the body changes the path, slug, parent or "
                    "collection, or the collection is system-owned"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "entity_id": "document-a1b2c3d4e5f6",
                    "body": {
                        "id": "document-a1b2c3d4e5f6",
                        "collection_id": "kb-1",
                        "slug": "intro",
                        "path": "guides/intro",
                        "title": "Getting started",
                    },
                },
                returns=(
                    '{"id":"document-a1b2c3d4e5f6","collection_id":"kb-1",'
                    '"slug":"intro","path":"guides/intro",'
                    '"title":"Getting started"}'
                ),
            ),
            ToolExample(
                args={
                    "entity_id": "document-a1b2c3d4e5f6",
                    "body": {
                        "id": "document-999999999999",
                        "collection_id": "kb-1",
                        "slug": "intro",
                        "path": "guides/intro",
                    },
                },
                returns=(
                    "error conflict: path id 'document-a1b2c3d4e5f6' does "
                    "not match body id 'document-999999999999'"
                ),
            ),
        ),
    ),
}
