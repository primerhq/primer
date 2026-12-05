"""Hand-written wiki pages: the frontmatter rules and the file-to-path mapping.

One page per ``.md`` file under ``docs/wiki/``. A page opens with a YAML
frontmatter block between two ``---`` lines (``title`` and ``summary`` are
required, ``audience``, ``tools``, ``related``, ``order`` and the ``runbook:``
block of a runbook page are optional, any other key is an error). The body
must not open with a ``# `` heading: the build renders ``# <title>`` from the
frontmatter.

Every problem raises :class:`WikiSourceError`, whose message names the file and
the rule it broke, so the boot can log it and keep the stored wiki.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

import primer
from primer.knowledge.tree import STRICT_SLUG_RE
from primer.knowledge.wiki.anchors import page_anchors

WIKI_DIR_ENV = "PRIMER_WIKI_DIR"

#: The repository the hand-written wiki lives in (spec 4.1, decision D1) and the
#: branch the build follows. ``$PRIMER_WIKI_REPO_URL`` points the system
#: collection's git source at a mirror or a local repository; the boot records
#: it on the collection (spec 4.2) and never fetches it - the bundled copy
#: (``resolve_wiki_dir``) seeds the documents, so a boot needs no network.
WIKI_REPO_URL_ENV = "PRIMER_WIKI_REPO_URL"
DEFAULT_WIKI_REPO_URL = "https://github.com/primerhq/primer-wiki.git"
WIKI_REPO_BRANCH = "main"


def wiki_repo_url() -> str:
    """The wiki repository's url: ``$PRIMER_WIKI_REPO_URL`` when set, else the canonical one."""
    return os.getenv(WIKI_REPO_URL_ENV) or DEFAULT_WIKI_REPO_URL

SUMMARY_MAX = 160
"""The longest one-line summary a page may carry."""

PageKind = Literal["toc", "section", "guide", "reference", "live"]

_BOM = chr(0xFEFF)  # some editors start a UTF-8 file with a byte order mark
_FRONTMATTER_KEYS = ("title", "summary", "audience", "tools", "related", "order", "runbook")
_AUDIENCES = ("user", "admin")
_HEADING_RE = re.compile(r"#(?:[ \t]|$)")
_RUNBOOK_KEYS = ("kind", "does", "inputs", "outputs", "invokes", "parts")
_RUNBOOK_KINDS = ("procedure", "playbook")
_DOES_MAX = 160
"""The longest one-line description a runbook may declare."""


class WikiSourceError(ValueError):
    """A wiki source file or folder breaks a rule; the message names the file and the rule."""


@dataclass(frozen=True)
class WikiPage:
    """One page of the wiki, as it will be stored.

    ``body`` opens with ``# <title>``. ``meta`` always holds ``kind`` and
    ``summary`` plus the optional frontmatter keys the page set; it is what the
    document's ``meta`` becomes.
    """

    path: str
    title: str
    summary: str
    body: str
    kind: PageKind
    meta: dict[str, Any]


def indexed_body(page: WikiPage) -> str:
    """The body the write path stores: the page's summary line ahead of the
    body, so the search indexes over the stored content (the full-text
    match and the semantic chunks) see the summary, which lives in the
    document's meta and is not in the body. A page without a summary is
    stored as is. ``wiki_read`` strips the line again: what it returns is
    unchanged (:func:`strip_summary_prefix`)."""
    if not page.summary:
        return page.body
    return f"{page.summary}\n\n{page.body}"


def strip_summary_prefix(body: str, summary: str | None) -> str:
    """The read-side counterpart of :func:`indexed_body`: the stored body
    carries the page's summary line ahead of the body so the search
    indexes see it; the read of a page returns the body without it, as it
    always has. A body that does not open with the line (no summary, or a
    page written before the prefix landed) stands unchanged."""
    if not summary:
        return body
    prefix = f"{summary}\n\n"
    return body[len(prefix):] if body.startswith(prefix) else body


def sibling_key(page: WikiPage) -> tuple[int, int, str, str, str]:
    """Sort key for pages that share a parent: ``order`` first (a page without one comes last), then title, then path."""
    order = page.meta.get("order")
    return (
        0 if order is not None else 1,
        order if order is not None else 0,
        page.title.casefold(),
        page.title,
        page.path,
    )


_LABEL_ESCAPE_RE = re.compile(r"([\\\[\]])")


def page_line(page: WikiPage, *, depth: int = 0) -> str:
    """``- [<title>](<path>) - <summary>``: the one line every listing uses (no dash when the summary is empty)."""
    label = _LABEL_ESCAPE_RE.sub(r"\\\1", page.title)
    line = f"{'  ' * depth}- [{label}]({page.path})"
    return f"{line} - {page.summary}" if page.summary else line


def resolve_wiki_dir() -> Path:
    """``$PRIMER_WIKI_DIR`` when set, else the wiki the package carries, else ``docs/wiki`` beside it.

    The wheel maps ``docs/wiki`` to ``primer/_docs/wiki`` (pyproject ``force-include``), which comes first so a pip install finds it; the image clones the wiki repository at build time and lands its ``pages/`` tree at ``docs/wiki`` next to the package (``Dockerfile``), so the repo-relative default holds in a deployment and a checkout. A checkout fills ``docs/wiki`` with ``scripts/fetch_wiki.sh`` (task 3.2 step B).
    """
    env = os.getenv(WIKI_DIR_ENV)
    if env:
        return Path(env)
    package = Path(primer.__file__).resolve().parent
    packaged = package / "_docs" / "wiki"
    return packaged if packaged.is_dir() else package.parent / "docs" / "wiki"


def _split_frontmatter(text: str, label: str) -> tuple[str, str]:
    lines = text.lstrip(_BOM).replace("\r\n", "\n").split("\n")
    if lines[0].rstrip() != "---":
        raise WikiSourceError(
            f"{label}: the page must start with a frontmatter block (YAML between two '---' lines)"
        )
    for index in range(1, len(lines)):
        if lines[index].rstrip() == "---":
            return "\n".join(lines[1:index]), "\n".join(lines[index + 1:])
    raise WikiSourceError(f"{label}: the frontmatter block is not closed (no second '---' line)")


def _one_line(data: dict[Any, Any], key: str, label: str) -> str:
    value = data.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise WikiSourceError(f"{label}: {key} is required in the frontmatter")
    if not isinstance(value, str):
        raise WikiSourceError(f"{label}: {key} must be a string (quote it if YAML reads it as something else)")
    value = value.strip()
    if "\n" in value or "\r" in value:
        raise WikiSourceError(f"{label}: {key} must be one line")
    return value


def _string_list(value: Any, key: str, what: str, label: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise WikiSourceError(f"{label}: {key} must be a list of {what} (strings)")
    return [item.strip() for item in value]


def _validate_runbook_parts(value: Any, body: str, label: str) -> list[dict[str, str]]:
    """The ``parts`` of a runbook block: each a ``title`` plus the ``anchor`` of a heading it names."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise WikiSourceError(f"{label} (runbook): parts must be a list")
    available = [anchor for anchor, _level, _line in page_anchors(body)]
    parts: list[dict[str, str]] = []
    for index, part in enumerate(value):
        where = f"{label}: runbook.parts[{index}]"
        if not isinstance(part, dict) or set(part) != {"title", "anchor"}:
            raise WikiSourceError(f"{where} must be a mapping with the keys 'title' and 'anchor'")
        title, anchor = part["title"], part["anchor"]
        if not isinstance(title, str) or not title.strip() or not isinstance(anchor, str) or not anchor.strip():
            raise WikiSourceError(f"{where} needs a one-line string title and anchor")
        if anchor not in available:
            raise WikiSourceError(
                f"{where} anchor {anchor!r} is not a heading of the body (available: {', '.join(available)})"
            )
        parts.append({"title": title.strip(), "anchor": anchor})
    return parts


def _validate_runbook(value: Any, body: str, label: str) -> dict[str, Any]:
    """The ``runbook:`` frontmatter block of a runbook page, validated.

    ``kind``, ``does``, ``inputs`` and ``outputs`` are required; ``invokes`` and
    ``parts`` default to empty. A part's anchor must name a heading of the page's
    own body (:func:`primer.knowledge.wiki.anchors.page_anchors`); a target of
    ``invokes`` must name another runbook (the build checks that: the parser sees
    one page at a time).
    """
    if not isinstance(value, dict):
        raise WikiSourceError(f"{label}: runbook: must be a mapping of keys to values")
    unknown = [key for key in value if key not in _RUNBOOK_KEYS]
    if unknown:
        raise WikiSourceError(
            f"{label}: unknown key {unknown[0]!r} in runbook: (allowed: {', '.join(_RUNBOOK_KEYS)})"
        )
    kind = value.get("kind")
    if kind not in _RUNBOOK_KINDS:
        raise WikiSourceError(f"{label}: runbook.kind must be 'procedure' or 'playbook' (got {kind!r})")
    does = value.get("does")
    if not isinstance(does, str) or not does.strip() or "\n" in does:
        raise WikiSourceError(f"{label}: runbook.does must be a one-line string")
    does = does.strip()
    if len(does) > _DOES_MAX:
        raise WikiSourceError(f"{label}: runbook.does must be at most {_DOES_MAX} characters (it has {len(does)})")
    runbook_label = f"{label} (runbook)"
    return {
        "kind": kind,
        "does": does,
        "inputs": _string_list(value.get("inputs"), "inputs", "runner inputs", runbook_label),
        "outputs": _string_list(value.get("outputs"), "outputs", "what exists when it is done", runbook_label),
        "invokes": (
            _string_list(value.get("invokes"), "invokes", "runbook paths", runbook_label)
            if value.get("invokes") is not None else []
        ),
        "parts": _validate_runbook_parts(value.get("parts"), body, label),
    }


def parse_page_source(
    text: str, *, path: str, kind: PageKind = "guide", source: str | None = None,
) -> WikiPage:
    """Parse one page file's text into a :class:`WikiPage`.

    ``source`` names the file in error messages (``start-here/broken.md``); it
    defaults to the page ``path``.
    """
    label = source or path
    front, rest = _split_frontmatter(text, label)
    try:
        data = yaml.safe_load(front)
    except yaml.YAMLError as exc:
        raise WikiSourceError(f"{label}: the frontmatter is not valid YAML: {' '.join(str(exc).split())}") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise WikiSourceError(f"{label}: the frontmatter must be a mapping of keys to values")
    for key in data:
        if key not in _FRONTMATTER_KEYS:
            raise WikiSourceError(
                f"{label}: unknown key {key!r} in the frontmatter (allowed: {', '.join(_FRONTMATTER_KEYS)})"
            )
    title = _one_line(data, "title", label)
    summary = _one_line(data, "summary", label)
    if len(summary) > SUMMARY_MAX:
        raise WikiSourceError(f"{label}: summary must be at most {SUMMARY_MAX} characters (it has {len(summary)})")

    meta: dict[str, Any] = {"kind": kind, "summary": summary}
    if data.get("audience") is not None:
        if data["audience"] not in _AUDIENCES:
            raise WikiSourceError(f"{label}: audience must be 'user' or 'admin' (got {data['audience']!r})")
        meta["audience"] = data["audience"]
    if data.get("tools") is not None:
        meta["tools"] = _string_list(data["tools"], "tools", "scoped tool ids", label)
    if data.get("related") is not None:
        meta["related"] = _string_list(data["related"], "related", "wiki paths", label)
    if data.get("order") is not None:
        order = data["order"]
        if not isinstance(order, int) or isinstance(order, bool):
            raise WikiSourceError(f"{label}: order must be an integer (got {order!r})")
        meta["order"] = order

    body = rest.strip()
    first_line = body.split("\n", 1)[0]
    if _HEADING_RE.match(first_line):
        raise WikiSourceError(
            f"{label}: the body must not start with a '# ' heading; "
            f"the build renders '# {title}' from the frontmatter title"
        )
    rendered = f"# {title}\n\n{body}\n"
    if data.get("runbook") is not None:
        meta["runbook"] = _validate_runbook(data["runbook"], rendered, label)
    return WikiPage(
        path=path, title=title, summary=summary, body=rendered, kind=kind, meta=meta,
    )


def load_source_pages(root: Path) -> dict[str, WikiPage]:
    """Read every page under ``root``: ``{page path: page}``, sorted by path.

    ``root/index.md`` is the page ``index`` (kind ``toc``); ``<folder>/index.md`` is the
    page ``<folder>`` (kind ``section``); any other file is a ``guide`` at its path without
    ``.md``. Files whose name starts with ``_`` or ``.``, folders whose name starts with
    ``.``, and files that are not ``.md`` are not pages. A root that does not exist is an
    empty wiki.
    """
    root = Path(root)
    if not root.exists():
        return {}
    if not root.is_dir():
        raise WikiSourceError(f"{root}: the wiki source path is not a directory")

    found: dict[str, tuple[Path, str, PageKind]] = {}
    folders_needing_index: set[tuple[str, ...]] = set()
    folders_with_index: set[tuple[str, ...]] = set()
    for file in sorted(root.rglob("*.md")):
        rel = file.relative_to(root)
        parts = rel.parts
        if not file.is_file() or parts[-1].startswith("_") or any(part.startswith(".") for part in parts):
            continue
        folder = parts[:-1]
        stem = parts[-1][: -len(".md")]
        for segment in (*folder, stem):
            if STRICT_SLUG_RE.fullmatch(segment) is None:
                raise WikiSourceError(f"{rel.as_posix()}: path segment {segment!r} must match [a-z0-9-]+")
        if stem == "index":
            segments = folder
            kind: PageKind = "section" if folder else "toc"
            folders_with_index.add(folder)
        else:
            segments = (*folder, stem)
            kind = "guide"
        path = "/".join(segments) or "index"
        if path in found:
            raise WikiSourceError(
                f"{path}: two files define this page ({found[path][1]} and {rel.as_posix()})"
            )
        found[path] = (file, rel.as_posix(), kind)
        folders_needing_index.update(folder[:depth] for depth in range(len(folder) + 1))

    for folder in sorted(folders_needing_index):
        if folder not in folders_with_index:
            name = "/".join(folder) if folder else str(root)
            raise WikiSourceError(f"{name}: a folder needs an index.md")

    pages: dict[str, WikiPage] = {}
    for path in sorted(found):
        file, rel_name, kind = found[path]
        try:
            text = file.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise WikiSourceError(f"{rel_name}: the file is not valid UTF-8") from exc
        except OSError as exc:
            raise WikiSourceError(f"{rel_name}: cannot read the file ({exc.strerror or exc})") from exc
        pages[path] = parse_page_source(text, path=path, kind=kind, source=rel_name)
    return pages


__all__ = [
    "SUMMARY_MAX",
    "WIKI_DIR_ENV",
    "PageKind",
    "WikiPage",
    "WikiSourceError",
    "indexed_body",
    "load_source_pages",
    "page_line",
    "parse_page_source",
    "resolve_wiki_dir",
    "sibling_key",
    "strip_summary_prefix",
]
