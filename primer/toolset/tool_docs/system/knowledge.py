"""The docs for the ``system`` toolset's knowledge area (batch 1: ``get_document_content``).

The doc is written from the handler in ``primer/toolset/_system_crud.py`` (``_get_content``)
and ``primer/common/line_window.py`` (``ranged_read``): the result is the handler's
``ToolCallResult.output`` (JSON), and the errors are the ``error_type`` stamps it answers.
The collection access gate (``primer/toolset/_collection_access.py``) answers not-found for
a collection the caller holds no level on and forbidden below read. Example args validate
against the tool's args_schema at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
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
}
