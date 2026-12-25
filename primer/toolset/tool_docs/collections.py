"""The docs for the ``collections`` toolset: the curated document-tree tools (batch 6).

All eight tools are written from the handlers in ``primer/toolset/collections.py``:
the returns and the error types are what the handlers really answer
(``not-found``, ``conflict``, ``validation-error`` and ``forbidden`` from
``collection_for`` and the tree service). The handlers' remaining faults
surface as the toolset's own ``tool-error`` answer (``collections_list``
answers them as plain untyped error text, its handler having no typed
mapping at all); both are outside the doc glossary, so each doc lists
only the typed errors above. ``collections_list`` has no typed errors at
all; its single line names its untyped internal faults with the closest
glossary type and says so. Every tool acts with the caller's collection
access: reads need read, writes need full, and a collection the caller
cannot read answers exactly like a missing one.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "collections_list": ToolDoc(
        purpose=(
            "List every collection the caller can see, with the best "
            "search rung each offers right now."
        ),
        when=(
            "Use when you need to find which wiki holds the material before "
            "reading or grepping it; it is the entry point of this toolset. "
            "The listing is scoped to the caller's access, so a collection "
            "it does not name is one it may not read."
        ),
        returns=(
            "`{collections: [...]}`: every visible collection as "
            "`{id, description, system, search}`; `search` names the best "
            "rung offered (\"semantic\" or \"fulltext\") and `system` "
            "marks the platform-owned, read-only rows."
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"collections":[{"id":"kb-1","description":"Team wiki",'
                    '"system":false,"search":"fulltext"}]}'
                ),
            ),
        ),
    ),
    "collection_tree": ToolDoc(
        purpose="List the document tree under a parent path in a collection.",
        when=(
            "Use when you need to discover what exists before guessing a "
            "path; depth 1 lists only the immediate children, and a "
            "missing parent path answers not-found. For one path you "
            "already know, use read_document."
        ),
        returns=(
            "`{nodes: [...]}`: one `{path, slug, title, document_id, "
            "has_children}` per child of the parent, in slug order."
        ),
        examples=(
            ToolExample(
                args={"collection": "kb-1", "parent": "", "depth": 2},
                returns=(
                    '{"nodes":[{"path":"guides","slug":"guides",'
                    '"title":"Guides","document_id":"document-a1b2c3d4e5f6",'
                    '"has_children":true}]}'
                ),
            ),
        ),
    ),
    "read_document": ToolDoc(
        purpose="Read one document's body at its slug path and list its children.",
        when=(
            "Use when you already know the slug path; collection_tree "
            "finds it. A miss names the siblings it did find at that "
            "level."
        ),
        returns=(
            "`{path, title, body, children}`: the body text, the display "
            "title (the slug when unset), and the child nodes as collection_tree lists them."
        ),
        examples=(
            ToolExample(
                args={"collection": "kb-1", "path": "guides/intro"},
                returns=(
                    '{"path":"guides/intro","title":"Intro",'
                    '"body":"# Intro\\nThe first page.","children":[]}'
                ),
            ),
        ),
    ),
    "search": ToolDoc(
        purpose=(
            "Search a collection's document bodies. One tool for every "
            "rung: mode defaults to auto, the best rung the collection "
            "offers, and the result states mode_used."
        ),
        when=(
            "Use when you need ranked or exact matches over document "
            "content; default to mode auto. literal is for exact "
            "substrings, regex only for a pattern. For a document's "
            "metadata fields, use find_collection_documents_by_meta."
        ),
        returns=(
            "`{hits, truncated, mode_used}`: one match dict per hit (the "
            "document path, the matched text, and a score when the rung "
            "provides one), whether the limit cut the list, and the rung "
            "actually used; auto adds a `note` when it fell back."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "query is missing, mode is not one of auto, semantic, "
                    "fulltext, literal or regex, limit is outside 1 to 100, "
                    "or a regex query is too long for the match budget"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "an explicit mode names a rung the collection does not "
                    "offer right now; the answer names the available ones"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"collection": "kb-1", "query": "how refunds work"},
                returns=(
                    '{"hits":[{"path":"guides/refunds","excerpt":"refunds '
                    'are processed within..."}],"truncated":false,'
                    '"mode_used":"fulltext"}'
                ),
            ),
        ),
    ),
    "create_document": ToolDoc(
        purpose="Create a document under a parent path with a body, in one call.",
        when=(
            "Use when adding a page to a wiki the caller can write; the "
            "slug must match [a-z0-9-] and the parent must already exist. "
            "To move an existing page, use move_document."
        ),
        returns=(
            "`{path, document_id}`: the path created and the new "
            "document's id."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a required argument is missing, the slug does not "
                    "match [a-z0-9-], or the body is over the 1 MiB cap"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning="a document already lives at the path; the answer names the siblings",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the collection is system-owned and read-only, or the "
                    "caller holds a level below the write level"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"collection": "kb-1", "parent": "guides", "slug": "intro", "body": "# Intro"},
                returns='{"path":"guides/intro","document_id":"document-a1b2c3d4e5f6"}',
            ),
        ),
    ),
    "update_document": ToolDoc(
        purpose="Replace a document's body and/or title in place, at its path.",
        when=(
            "Use when revising an existing page; omit body to retitle "
            "without touching the text. To relocate a page, use "
            "move_document."
        ),
        returns=(
            "`{path, document_id}`: the unchanged path and the document's id."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the path argument is missing, or the body is over the "
                    "1 MiB cap"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the collection is system-owned and read-only, or the "
                    "caller holds a level below the write level"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"collection": "kb-1", "path": "guides/intro", "body": "# New"},
                returns='{"path":"guides/intro","document_id":"document-a1b2c3d4e5f6"}',
            ),
        ),
    ),
    "move_document": ToolDoc(
        purpose="Move a document and its whole subtree to a new parent and/or slug.",
        when=(
            "Use when reorganising a wiki; document ids survive the move. "
            "Moving a node into its own subtree is refused, and an "
            "occupied destination is a conflict."
        ),
        returns=(
            "`{path, document_id}`: the document's new path and its id."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the path argument is missing, the new slug does not "
                    "match [a-z0-9-], or the move targets the document's "
                    "own subtree"
                ),
            ),
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "a document already lives at the destination path, or "
                    "the document kept moving mid-call; retry the move"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the collection is system-owned and read-only, or the "
                    "caller holds a level below the write level"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"collection": "kb-1", "path": "intro", "new_parent": "guides"},
                returns='{"path":"guides/intro","document_id":"document-a1b2c3d4e5f6"}',
            ),
        ),
    ),
    "delete_document": ToolDoc(
        purpose="Delete a document at its path, optionally with its whole subtree.",
        when=(
            "Use when removing a page; pass recursive for a whole branch. "
            "Without recursive, a node that still has children is a "
            "conflict."
        ),
        returns=(
            "`{deleted: [...]}`: the document ids removed, the node first."
        ),
        errors=(
            ToolErrorDoc(
                type="conflict",
                meaning=(
                    "the path has children and recursive was not passed, or "
                    "the tree changed mid-delete; retry the delete"
                ),
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning=(
                    "the collection is system-owned and read-only, or the "
                    "caller holds a level below the write level"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"collection": "kb-1", "path": "old", "recursive": True},
                returns=(
                    '{"deleted":["document-a1b2c3d4e5f6",'
                    '"document-b2c3d4e5f6a7"]}'
                ),
            ),
        ),
    ),
}
