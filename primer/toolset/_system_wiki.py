"""The platform wiki agent tools: wiki_read and wiki_search (pivot P1, task 12).

The system collection holds the platform wiki (task 11): the table of
contents at ``index``, the hand-written pages, the generated reference layer
and the live install map under ``this-install/``. These two tools are how an
agent run navigates it: read one page by path (its title, summary, kind,
audience, body and children, or just one of its sections, a line window or
its matching lines), or search it through the collections ``search`` tool.
Both are user-role and non-pausing, so they are part of the core kit
(``primer/toolset/core_kit.py``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field, ValidationError

from primer.model.chat import Tool, ToolCallResult
from primer.model.except_ import NotFoundError, PrimerError
from primer.model.yield_ import ToolContext
from primer.common.line_window import ranged_read
from primer.common.user_regex import UserRegexError, UserRegexTimeout
from primer.knowledge.wiki.anchors import page_anchors

from primer.toolset._describe import make_tool
from primer.toolset._helpers import err as _err, ok as _ok
from primer.toolset._system_common import (
    SYSTEM_TOOLSET_ID,
    _err_from_primer,
    _err_from_validation,
)

if TYPE_CHECKING:
    from primer.toolset.internal import ToolHandler


class _WikiReadArgs(BaseModel):
    path: str = Field(
        default="", max_length=300,
        description="Slug path of the page; '' reads the table of contents "
        "(index). Leading or trailing slashes, a trailing .md and a #anchor "
        "are stripped. A #anchor reads only the section under that heading, "
        "to the next heading of the same or a higher level (the last section "
        "runs to the end of the page); an unknown anchor is a not-found that "
        "lists the page's anchors.",
    )
    offset: int = Field(
        default=0, ge=0,
        description="The first line to return, 0-indexed (the "
        "``workspace__read`` offset); inside a #anchor section it counts "
        "from the section's first line, and line numbers are reported from "
        "the page's first line either way.",
    )
    limit: int | None = Field(
        default=None, ge=1,
        description="At most this many lines to return; omit for no cap.",
    )
    pattern: str | None = Field(
        default=None,
        description=(
            "Regular expression: only the window's lines that match it are "
            "returned, and listed in ``matches`` with their page line "
            "numbers, at most 500. An invalid or over-budget pattern is a "
            "bad request."
        ),
    )


class _WikiSearchArgs(BaseModel):
    query: str = Field(..., min_length=1, description=(
        "What to find: natural language for auto/fulltext/semantic, an exact "
        "substring for literal."))
    mode: Literal["auto", "semantic", "fulltext", "literal"] = Field(
        default="auto")
    path_prefix: str | None = Field(
        default=None,
        description="Restrict hits to paths under this prefix (e.g. "
        "start-here/). The live map under this-install/ is excluded by "
        "default; pass 'this-install' (or a sub-prefix such as "
        "'this-install/agents/') to search it.",
    )
    limit: int = Field(default=10, ge=1, le=50)


def _normalize_path(raw: str) -> tuple[str, str | None]:
    """The path the tree service is asked for, and the #anchor that selects a
    section: spaces, slashes and .md come off; the empty path reads the table
    of contents."""
    path, _, anchor = raw.strip().partition("#")
    if path.endswith(".md"):
        path = path[: -len(".md")]
    path = path.strip("/")
    return (path or "index"), (anchor or None)


def _section_range(body: str, anchor: str, total: int) -> tuple[int, int] | None:
    """The [start, end) line range of the section under ``anchor``, 0-indexed
    over the page's lines (its heading through the line before the next
    heading of the same or a higher level; the last section runs to the end
    of the page); None when no heading carries the anchor.

    ``total`` is the page's line count on the same line list the heading
    indexes address.
    """
    anchors = page_anchors(body)
    for index, (name, level, line) in enumerate(anchors):
        if name != anchor:
            continue
        end = total
        for other_level, other_line in (
            (level2, line2) for _name, level2, line2 in anchors[index + 1:]
        ):
            if other_level <= level:
                end = other_line
                break
        return line, end
    return None


def _wiki_read_tool(
    storage_provider,
) -> tuple[str, tuple[Tool, ToolHandler]]:
    from primer.knowledge.system_collection import SYSTEM_COLLECTION_ID
    from primer.knowledge.tree import DocumentTreeService
    from primer.model.collection import Document

    # Lazily memoised, like the _system_crud document tree factory: building
    # the toolset over a provider with no content store (the in-memory
    # unit-test fakes) must not touch get_content_store.
    cached: dict[str, DocumentTreeService] = {}

    def _tree() -> DocumentTreeService:
        if "svc" not in cached:
            cached["svc"] = DocumentTreeService(storage_provider)
        return cached["svc"]

    from primer.access.person import person_for_tool
    from primer.model.access import AccessLevel
    from primer.model.collection import Collection
    from primer.toolset._collection_access import collection_for

    docs = storage_provider.get_storage(Document)
    collections = storage_provider.get_storage(Collection)

    async def _handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _WikiReadArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # The caller reads the wiki with their own access; it works for everyone because ``system`` is public (P3 Decision 7).
        _, denied = await collection_for(collections, person_for_tool(ctx), SYSTEM_COLLECTION_ID, AccessLevel.READ)
        if denied is not None:
            return denied
        tree = _tree()
        path, anchor = _normalize_path(args.path)
        try:
            res = await tree.read(
                collection_id=SYSTEM_COLLECTION_ID,
                path=path,
            )
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        meta = res.document.meta or {}
        # The stored body opens with the page's summary line (the search
        # indexes over the stored content see it); the read returns the
        # stored body as is, so its line numbers count the summary line as
        # line 1, like every other reader of the page.
        body = res.body
        if meta.get("kind") == "toc":
            # The table of contents is a root page with no tree-children;
            # its children are the collection root's entries, the Contents
            # list itself (the sections, the reference root, the live map
            # root, the legacy roots), the TOC itself aside.
            roots = await tree.tree(
                collection_id=SYSTEM_COLLECTION_ID, parent="", depth=1,
            )
            nodes = [n for n in roots if n.path != "index"]
        else:
            nodes = res.children
        children = []
        for node in nodes:
            # The node carries the title; the summary lives on the child
            # document's meta (task 11 writes it there).
            child = await docs.get(node.document_id)
            cmeta = (child.meta if child is not None else None) or {}
            children.append({
                "path": node.path,
                "title": node.title,
                "summary": cmeta.get("summary"),
            })
        # The page's lines on the same list the heading indexes address
        # (ranged_read's meaning: a trailing newline ends the last line, so
        # it is not a line).
        lines = body.split("\n")
        if lines and lines[-1] == "":
            lines = lines[:-1]
        base = 0
        if anchor is not None:
            found = _section_range(body, anchor, len(lines))
            if found is None:
                available = ", ".join(name for name, _level, _line in page_anchors(body))
                return _err(
                    f"no such anchor {anchor!r} on page {res.document.path!r}; "
                    f"the page's anchors: {available}",
                    error_type="not-found",
                )
            base, end = found
            # The trailing newline keeps ranged_read's line list in step
            # with the page's lines when the section ends on a blank line.
            section_text = "\n".join(lines[base:end])
            window_text = section_text + "\n"
        else:
            window_text = body
        try:
            ranged = ranged_read(
                window_text, offset=args.offset, limit=args.limit, pattern=args.pattern,
            )
        except UserRegexError as exc:
            return _err(f"pattern: {exc}", error_type="bad-request")
        except UserRegexTimeout as exc:
            return _err(str(exc), error_type="bad-request")
        if anchor is not None:
            if "total_lines" not in ranged:
                # A #anchor with no window arguments: the section's lines
                # as-is, and its bounds as page line numbers.
                ranged["text"] = section_text
                ranged["total_lines"] = end - base
                ranged["start_line"] = base + 1
                ranged["end_line"] = end
                ranged["truncated"] = False
            else:
                # The window counts from the section's first line; the line
                # numbers are reported from the page's first line.
                ranged["start_line"] += base
                ranged["end_line"] += base
                for match in ranged.get("matches", ()):
                    match["line"] += base
        out = {
            "path": res.document.path,
            "title": res.document.title or res.document.slug,
            "summary": meta.get("summary"),
            "kind": meta.get("kind"),
            "audience": meta.get("audience") or "user",
            "body": ranged["text"],
            "children": children,
        }
        out.update({key: value for key, value in ranged.items() if key != "text"})
        if anchor is not None:
            out["section"] = anchor
        return _ok(out)

    return "wiki_read", (
        make_tool(
            id="wiki_read",
            toolset_id=SYSTEM_TOOLSET_ID,
            args_schema=_WikiReadArgs.model_json_schema(),
            required_role="user",
        ),
        _handler,
    )


def _wiki_search_tool(
    provider_registry,
) -> tuple[str, tuple[Tool, ToolHandler]]:
    import json

    from primer.knowledge.system_collection import LIVE_ROOT, SYSTEM_COLLECTION_ID

    async def _handler(arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolCallResult:
        try:
            args = _WikiSearchArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        try:
            collections = await provider_registry.get_toolset("collections")
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="provider-error")
        norm_prefix = (args.path_prefix or "").strip().lstrip("/")
        include_live = (
            norm_prefix == LIVE_ROOT or norm_prefix.startswith(LIVE_ROOT + "/")
        )
        fetch_limit = (
            args.limit if include_live else min(100, max(args.limit * 5, 50))
        )
        # The caller's context travels on: the collections search acts with their access (P3 Decision 7).
        res = await collections.call(
            tool_name="search",
            arguments={
                "collection": SYSTEM_COLLECTION_ID,
                "query": args.query,
                "mode": args.mode,
                "path_prefix": args.path_prefix,
                "limit": fetch_limit,
            },
            ctx=ctx,
        )
        if res.is_error:
            return res.model_copy(
                update={
                    "output": res.output.replace(
                        "available: fulltext, literal, regex",
                        "available: fulltext, literal",
                    )
                }
            )
        try:
            payload = json.loads(res.output)
            hits = payload.get("hits", [])
            if not include_live:
                hits = [
                    h
                    for h in hits
                    if h.get("path") != LIVE_ROOT
                    and not str(h.get("path", "")).startswith(LIVE_ROOT + "/")
                ]
                if len(hits) > args.limit:
                    payload["truncated"] = True
                hits = hits[: args.limit]
            payload["hits"] = hits
            # literal matches an exact substring, not a question: a
            # query of several words rarely appears verbatim, so an
            # empty answer says so (over the live map too, which takes
            # the unfiltered path above).
            if (
                args.mode == "literal"
                and not payload["hits"]
                and len(args.query.split()) > 1
            ):
                payload["hint"] = (
                    "literal matches an exact substring, not a question: "
                    "several words rarely appear verbatim in one page - "
                    "search with mode auto instead"
                )
            return _ok(payload)
        except Exception:  # noqa: BLE001
            return res

    return "wiki_search", (
        make_tool(
            id="wiki_search",
            toolset_id=SYSTEM_TOOLSET_ID,
            args_schema=_WikiSearchArgs.model_json_schema(),
            required_role="user",
        ),
        _handler,
    )


