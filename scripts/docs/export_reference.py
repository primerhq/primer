"""Export the Primer website reference from a live server.

Run from the primer repo against the pinned docs instance:

    python -m scripts.docs.export_reference \
        --server http://127.0.0.1:8000 \
        --site /path/to/site-checkout \
        --auth-header-file /path/to/auth.header

Writes into the site checkout (the Starlight site consumes these paths):
``src/content/docs/docs/reference/tools/<toolset>.md`` (one page per
toolset), ``src/content/docs/docs/reference/api/<tag-slug>.md`` (one page
per OpenAPI tag, untagged operations in ``other.md``),
``src/content/docs/docs/reference/configuration.md`` and
``src/content/docs/docs/reference/cli.md``.

The catalogue call needs auth (the header file holds one ``Name: value``
line and is never printed); the OpenAPI document does not.
"""

from __future__ import annotations

import argparse
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import click
import httpx

DESC_MIN, DESC_MAX = 120, 160

CONFIG_DESCRIPTION = (
    "Every configuration field of Primer with its PRIMER_ environment "
    "variable, its default and its purpose, generated from the AppConfig "
    "schema."
)

CLI_DESCRIPTION = (
    "Every primer command and option, with its flags and defaults, generated "
    "from the CLI of the pinned release, so the page and the shell never "
    "drift apart."
)

assert DESC_MIN <= len(CONFIG_DESCRIPTION) <= DESC_MAX
assert DESC_MIN <= len(CLI_DESCRIPTION) <= DESC_MAX


def _code_flags(text: str) -> str:
    """Wrap any bare ``--`` flag in backticks.

    The site's markdown pipeline turns a double hyphen in prose into an en
    dash, which would both break the site's dash rule and corrupt flag text;
    a code span is immune. A flag already in backticks is left alone, and so
    is a ``--`` that is part of a longer hyphen run or glued to a word.
    """
    return re.sub(r"(?<![\w`-])(--\w[\w.-]*)(?![\w-])", r"`\1`", text)


# Internal references must not reach the public site. Board ticket ids, plan
# task refs, plan section and label refs, review ids, design-doc paths,
# spec numbers, phase labels, ruling notes, user-approved notes and leader
# ruling quotes come from primer's own docstrings and config descriptions;
# the route docstrings also feed agent tool descriptions whose size pins must
# not move this close to a release, so the export strips them here rather
# than at the source. Review ids are matched only inside parentheses, so
# UTF-8, ISO-8601, SHA-256 and RFC 7807 stay.
_BOARD_ID = r"(?:ticket\s+)?01a[0-9a-f]{5,}(?:-[0-9a-f]{4})?(?:\s+item\s+\d+)?"
_TASK_REF = r"P\d+\s+[Tt]ask\s+\d+"
_REVIEW_ID = r"(?<![A-Za-z0-9])[A-Z]{1,3}[0-9]?-[0-9]{2}(?![0-9])"
_SUPERPOWERS = r"docs/superpowers/\S+"
_LEADER_RULING = r"leader\s+ruling\s+[A-Za-z]+\s*:\s*'(?:[^']|'[^'])*'"
# A design-doc file name with its optional section number, bare of any path.
_DESIGN_DOC = r"[\w-]+-design\.md(?:\s+section\s+\d+)?"
# The separators a dropped token may leave behind (a dash only as a spaced
# word separator, which is how these docstrings write an en dash).
_SEP = r"(?:\s*[,;:/-]\s*)*"


def _drop(text: str, pat: str) -> str:
    """Remove every match of pat plus the separators it leaves behind."""
    return re.sub(rf"\s*{_SEP}({pat}){_SEP}", " ", text)


def _history_sentences(text: str) -> str:
    """Drop sentences whose time word was anchored on a board id.

    "Before <id> the first token was checked" is change history, not a
    reference. Once the id goes, the sentence would open with a time word
    whose object is missing, so the whole sentence goes and the sentences
    around it stay.
    """
    anchor = re.compile(
        r"(?:(?<=^)|(?<=\.\s))"
        r"(?:Before|After|Since|Until|As of)\s+"
        r"(?:ticket\s+)?01a[0-9a-f]{5,}(?:-[0-9a-f]{4})?(?:\s+item\s+\d+)?",
    )
    while True:
        m = anchor.search(text)
        if m is None:
            return text
        end = text.find(". ", m.end())
        stop = len(text) if end == -1 else end + 1
        text = text[: m.start()] + text[stop:]


def _in_parens(text: str, pos: int) -> bool:
    """Whether pos sits inside more open than close parens."""
    return text.count("(", 0, pos) > text.count(")", 0, pos)


def _plan_task_sentences(text: str) -> str:
    """Drop sentences that name a plan task outside parentheses.

    "The child env is Task 5's scrubbed child_env" is plan prose, not a
    reference: the sentence has no point once the task is out, so the whole
    sentence goes and the sentences around it stay. A task ref inside
    parentheses is a note the paren pass drops, and its sentence keeps.
    """
    anchor = re.compile(r"\bTask\s+\d+(?:\s+stage\s+\d+)?\b")
    while True:
        hit = next(
            (c for c in anchor.finditer(text) if not _in_parens(text, c.start())),
            None,
        )
        if hit is None:
            return text
        start = text.rfind(". ", 0, hit.start())
        start = 0 if start == -1 else start + 2
        end = text.find(". ", hit.end())
        stop = len(text) if end == -1 else end + 1
        text = text[:start] + text[stop:]


# A Sphinx role the site never renders, followed by a backticked name:
# the marker goes and the name stays a plain code span (a leading ~ or a
# dotted path is kept as written, without the ~).
_ROLE = re.compile(r":(?:class|meth|func|attr|mod|exc|data|obj):`(~?)([\w./]+)`")


def _roles(text: str) -> str:
    return _ROLE.sub(r"`\2`", text)


def _public_paren(m: re.Match) -> str:
    """The paren's content with its internal references dropped.

    A paren that was empty in the source is a call mention (``name()``) and
    stays. Review ids, user-approved notes, work-item tags, plan section
    refs, spec numbers and phase labels inside are dropped. A paren holding
    a section sign or the word ruling is a pointer, so it goes whole; an
    emptied paren goes away with its leading space, and so does a paren
    whose leftover is only 'access-control' (its pointer, not a claim); a
    kept one keeps its leading space.
    """
    inner = m.group(2)
    if inner == "":
        return m.group(1) + "()"
    inner = _drop(_drop(inner, _REVIEW_ID), r"user-approved")
    inner = re.sub(r"\bW\d+[a-z]?\b", " ", inner)
    inner = re.sub(r"\bTask\s+\d+(?:\s+stage\s+\d+)?", " ", inner)
    inner = _drop(inner, r"spec\s+\d+(?:\.\d+)*")
    inner = re.sub(r"\bS\d+(?:\s+spec)?\s+section\s+\d+", " ", inner)
    inner = re.sub(r"\bPhase\s+\d+", " ", inner)
    if re.search(r"\bruling\b", inner) or "\u00a7" in inner:
        return ""
    left = inner.strip(" ,;:/-")
    if left in ("", "access-control"):
        return ""
    return m.group(1) + "(" + left + ")"


def _public(text: str) -> str:
    """The copy with primer's internal references stripped."""
    text = _roles(text)
    text = _history_sentences(text)
    text = _plan_task_sentences(text)
    text = re.sub(r"\s*See\s+" + _SUPERPOWERS, " ", text)
    text = re.sub(r"\s*" + _SUPERPOWERS, " ", text)
    text = re.sub(r"\s*" + _LEADER_RULING, " ", text)
    # A spec pointer: 'Per spec' is only ever followed by the section it
    # points at, so the pair drops wherever it stands; a sentence that is
    # only the pointer is gone with it.
    text = re.sub(r"Per spec\s+\u00a7[\d.]+", " ", text)
    # An id or a plan label at the head of a sentence explains the
    # sentence: drop it with its colon and start the sentence with a
    # capital. The leading context is kept, whatever whitespace separates
    # it from the label.
    text = re.sub(
        r"((?:^|(?<=\.)\s*))"
        r"((?:ticket\s+)?01a[0-9a-f]{5,}(?:-[0-9a-f]{4})?(?:\s+item\s+\d+)?|S\d+)"
        r"\s*:\s+([a-z])(\w*)",
        lambda m: m.group(1) + m.group(3).upper() + m.group(4),
        text,
    )
    for pat in (_BOARD_ID, _TASK_REF, r"user-approved", _DESIGN_DOC):
        text = _drop(text, pat)
    text = re.sub(r"(\s*)\(([^()]*)\)", _public_paren, text)
    # A bare section reference no paren or sentence rule caught.
    text = re.sub(r"\s*\u00a7[\d.]+", " ", text)
    # A dropped token may strand its punctuation next to a word. A colon is
    # not re-attached: a Sphinx role (now a code span) or a reference's own
    # colon needs the space, and the paren drop already leaves its colon in
    # place.
    text = re.sub(r"(\w) ([.,;])", r"\1\2", text)
    return re.sub(r"  +", " ", text).strip()


def _clean(text: str) -> str:
    """Site copy carries no em or en dash and no newline inside a cell.

    The API docstrings write an em dash as a space-delimited double hyphen
    (`` -- ``); the site's markdown pipeline would turn that into an en
    dash, so a standalone ``--`` collapses to a single hyphen. A ``--``
    touching a word is a flag and is left for ``_code_flags``. Every string
    also passes through ``_public``, which strips internal references.
    """
    return _public(
        _code_flags(
            re.sub(r"(?<=\s)--(?=\s)", "-", text)
            .replace("\u2014", "-")
            .replace("\u2013", "-")
            .replace("\n", " ")
        )
    )


def _cell(text: str) -> str:
    return _plain(text).replace("|", "\\|")


def _plain(text: str) -> str:
    """The cell text without the table pipe escape.

    The request-body paragraph and the response list are not table rows,
    so an escaped pipe would render literally inside their code spans.
    """
    return _clean(text).strip()


def _fm(value: str) -> str:
    """A frontmatter value, quoted so a colon stays valid YAML."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _frontmatter(md: str) -> dict[str, str]:
    """The flat frontmatter values the export writes (quoted, unescaped)."""
    lines = md.splitlines()
    assert lines[0] == "---"
    out: dict[str, str] = {}
    for line in lines[1 : lines.index("---", 1)]:
        if line.startswith(" "):
            continue
        key, sep, value = line.partition(":")
        if not sep:
            continue
        out[key.strip()] = value.strip().strip('"')
    return out


def _first_sentence(text: str) -> str:
    text = _clean(text).strip()
    for i, ch in enumerate(text):
        if ch in ".!?":
            nxt = text[i + 1] if i + 1 < len(text) else " "
            if ch == "." and (nxt.isdigit() or nxt == "."):
                continue  # a decimal, or a range like 1..20
            return text[: i + 1]
    return text


def _default_str(value: Any) -> str:
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value if value else "-"
    return str(value)


def env_name(path: tuple[str, ...]) -> str:
    """The PRIMER_ environment variable for a dotted config path."""
    return "PRIMER_" + "__".join(part.upper() for part in path)


def _toolset_description(toolset: str, count: int) -> str:
    if count == 1:
        return (
            f"The {count} tool of the {toolset} toolset on Primer, with "
            "its scoped id, purpose and input fields, generated from the "
            "pinned release."
        )
    return (
        f"All {count} tools of the {toolset} toolset on Primer, each with "
        "its scoped id, purpose and input fields, generated from the "
        "pinned release."
    )


def _ref_name(spec: Any) -> str:
    """The model name a $ref carries (the last segment of its path)."""
    ref = spec.get("$ref") if isinstance(spec, dict) else None
    return ref.rsplit("/", 1)[-1] if isinstance(ref, str) and ref else ""


def _schema_type(spec: Any, defs: dict) -> str:
    if isinstance(spec, str):
        return spec
    if not isinstance(spec, dict):
        return "any"
    ref = _ref_name(spec)
    spec = _deref(spec, defs)
    members = _members(spec)
    if members:
        if len(members) == 1:
            return _schema_type(members[0], defs)
        return " | ".join(_schema_type(m, defs) for m in members)
    if "enum" in spec:
        return "one of " + ", ".join(f"`{v}`" for v in spec["enum"])
    if ref and ("properties" in spec or spec.get("type") == "object"):
        # a $ref to an object model: the model name is the type
        return str(spec.get("title") or ref)
    if "type" in spec:
        return str(spec["type"])
    return ref or "any"


def render_tool_pages(catalogue: list[dict]) -> dict[str, str]:
    """One markdown page per toolset, tools sorted by scoped id."""
    groups: dict[str, list[dict]] = {}
    for item in catalogue:
        groups.setdefault(item["id"].split("__", 1)[0], []).append(item)
    pages: dict[str, str] = {}
    for toolset in sorted(groups):
        tools = sorted(groups[toolset], key=lambda t: t["id"])
        pages[f"{toolset}.md"] = _toolset_page(toolset, tools)
    return pages


def _toolset_page(toolset: str, tools: list[dict]) -> str:
    lines = [
        "---",
        f"title: {_fm(f'{toolset} toolset reference')}",
        f"description: {_fm(_toolset_description(toolset, len(tools)))}",
        "---",
        "",
    ]
    for tool in tools:
        schema = tool.get("input_schema") or {}
        defs = schema.get("$defs", {})
        props = schema.get("properties") or {}
        required = set(schema.get("required") or [])
        lines += [
            f"## `{tool['id']}`",
            "",
            _first_sentence(tool.get("description") or "(no description)"),
            "",
        ]
        if not props:
            lines += ["(no input)", ""]
            continue
        lines += ["| Field | Type | Required | Description |", "|---|---|---|---|"]
        for name, spec in props.items():
            desc = _first_sentence(str(spec.get("description") or "")) or "-"
            lines.append(
                f"| `{name}` | {_cell(_schema_type(spec, defs))} | "
                f"{'yes' if name in required else 'no'} | {_cell(desc)} |"
            )
        lines.append("")
    return "\n".join(lines)


def _deref(spec: Any, defs: dict) -> Any:
    if isinstance(spec, dict) and spec.get("$ref"):
        target = defs.get(spec["$ref"].rsplit("/", 1)[-1], {})
        return {**target, **{k: v for k, v in spec.items() if k != "$ref"}}
    return spec


def _members(spec: Any) -> list | None:
    if not isinstance(spec, dict):
        return None
    for key in ("anyOf", "oneOf", "allOf"):
        if key in spec:
            return [
                m
                for m in spec[key]
                if not (isinstance(m, dict) and m == {"type": "null"})
            ]
    return None


def _is_object(spec: Any, defs: dict) -> bool:
    return isinstance(spec, dict) and "properties" in _deref(spec, defs)


def _model_name(spec: Any, defs: dict) -> str:
    spec = _deref(spec, defs)
    if isinstance(spec, dict):
        return str(spec.get("title") or spec.get("type") or "any")
    return str(spec)


def _default_of(spec: Any) -> str:
    return _default_str(spec.get("default") if isinstance(spec, dict) else None)


def _desc(spec: Any) -> str:
    if isinstance(spec, dict):
        return _clean(str(spec.get("description", ""))).strip()
    return ""


def _walk(
    spec: Any,
    path: tuple[str, ...],
    defs: dict,
    *,
    own: bool = True,
) -> Iterator[tuple[str, str, str, str]]:
    """Yield (path, type, default, description) rows for every field.

    Union fields list their object members under the same path (the
    member's name rides in the type); a member with no fields of its own
    becomes one row.
    """
    spec = _deref(spec, defs)
    members = _members(spec)
    if members is None:
        members = [spec]
    objects = [m for m in members if _is_object(m, defs)]
    if len(objects) > 1:
        for m in objects:
            name = _model_name(m, defs)
            if _deref(m, defs).get("properties"):
                for row in _walk(m, path, defs, own=False):
                    yield row[0], f"{row[1]} ({name})", row[2], row[3]
            else:
                yield path, name, _default_of(spec), _desc(spec)
        return
    if objects:
        obj = _deref(objects[0], defs)
        if own:
            yield path, _model_name(obj, defs), _default_of(spec), _desc(spec)
        for name, sub in (obj.get("properties") or {}).items():
            yield from _walk(sub, path + (name,), defs)
        return
    yield path, _schema_type(spec, defs), _default_of(spec), _desc(spec)


def render_config_page(schema: dict) -> str:
    defs = schema.get("$defs", {})
    lines = [
        "---",
        f"title: {_fm('Configuration reference: every PRIMER_ variable')}",
        f"description: {_fm(CONFIG_DESCRIPTION)}",
        "---",
        "",
        "| Field | Environment variable | Type | Default | Description |",
        "|---|---|---|---|---|",
    ]
    for name, spec in (schema.get("properties") or {}).items():
        for path, ctype, default, desc in _walk(spec, (name,), defs):
            lines.append(
                f"| `{'.'.join(path)}` | `{env_name(path)}` | {_cell(ctype)} | "
                f"`{default}` | {_cell(desc) or '-'} |"
            )
    lines.append("")
    return "\n".join(lines)


def render_cli_page(command: click.Command) -> str:
    lines = [
        "---",
        f"title: {_fm('Command line reference: the primer CLI')}",
        f"description: {_fm(CLI_DESCRIPTION)}",
        "---",
        "",
        "Every command of the `primer` CLI, generated from the pinned release.",
        "",
    ]
    _cli_section(command, "primer", lines)
    return "\n".join(lines)


def _cli_section(cmd: click.Command, name: str, lines: list[str]) -> None:
    subs = getattr(cmd, "commands", None)
    if isinstance(subs, dict) and subs:
        for sub in subs.values():
            if not sub.hidden:
                _cli_section(sub, f"{name} {sub.name}", lines)
        return
    lines += [
        "## " + f"`{name}`",
        "",
        _clean(str(cmd.help or "")).strip() or "(no help)",
        "",
    ]
    # Typer vendors its own click (typer._click), so isinstance checks
    # against the public click module fail: duck-type on the flag spelling.
    options = [p for p in cmd.params if getattr(p, "opts", None)]
    if not options:
        return
    lines += ["| Flag | Required | Default | Description |", "|---|---|---|---|"]
    for p in options:
        flags = ", ".join(f"`{o}`" for o in p.opts)
        lines.append(
            f"| {flags} | {'yes' if p.required else 'no'} | "
            f"`{_default_str(p.default)}` | {_cell(str(p.help or '')) or '-'} |"
        )
    lines.append("")


def _tag_slug(tag: str) -> str:
    """A file-system slug for a tag: lowercase, runs of other chars to hyphens."""
    return re.sub(r"[^a-z0-9_]+", "-", tag.lower()).strip("-") or "other"


def _api_title(tag: str) -> str:
    """The REST page title, 21 to 51 chars: the tag plus REST API.

    A short tag is padded with " of Primer"; a tag so long the title would
    pass 51 chars is trimmed to fit (the page body carries the full name).
    """
    title = f"{tag} REST API"
    if len(title) < 21:
        title += " of Primer"
    if len(title) > 51:
        title = f"{tag[:41]} REST API"
    return title


def _api_description(count: int, untagged: bool = False) -> str:
    if untagged:
        return (
            f"All {count} untagged operations of the Primer REST API, with "
            "method, path, parameters, request body and responses, from the "
            "pinned release's OpenAPI document."
        )
    return (
        f"All {count} operations of this tag, with method, path, parameters, "
        "request body and responses, from the pinned release's OpenAPI "
        "document."
    )


assert DESC_MIN <= len(_api_description(1)) <= DESC_MAX
assert DESC_MIN <= len(_api_description(999)) <= DESC_MAX
assert DESC_MIN <= len(_api_description(1, untagged=True)) <= DESC_MAX
assert DESC_MIN <= len(_api_description(999, untagged=True)) <= DESC_MAX


def _request_body_names(op: dict, defs: dict) -> str:
    content = (op.get("requestBody") or {}).get("content") or {}
    if not content:
        return ""
    parts = []
    for mime, media in content.items():
        schema = media.get("schema") if isinstance(media, dict) else None
        name = _schema_type(schema, defs) if schema else "(no schema)"
        parts.append(f"`{_plain(name)}` ({_plain(str(mime))})")
    return "; ".join(parts)


def _response_names(op: dict, defs: dict) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for code, resp in (op.get("responses") or {}).items():
        if not isinstance(resp, dict):
            continue
        names = []
        for media in (resp.get("content") or {}).values():
            schema = media.get("schema") if isinstance(media, dict) else None
            if schema:
                names.append(f"`{_plain(_schema_type(schema, defs))}`")
        out.append((str(code), ", ".join(names) or "(no body)"))
    return out


def _type_cell(spec: Any, defs: dict) -> str:
    """The type for a parameter table row, backticked unless it already
    carries code spans (a union of enum values)."""
    t = _cell(_schema_type(spec, defs))
    return f"`{t}`" if "`" not in t else t


def _api_page(
    tag: str,
    rows: list[tuple[str, str, dict]],
    order: int,
    defs: dict,
    untagged: bool = False,
) -> str:
    lines = [
        "---",
        f"title: {_fm(_api_title(tag))}",
        f"description: {_fm(_api_description(len(rows), untagged))}",
        "sidebar:",
        f"  order: {order}",
        "---",
        "",
    ]
    for method, path, op in rows:
        lines += [f"## `{method} {path}`", ""]
        summary = _clean(str(op.get("summary") or "")).strip()
        if summary:
            lines += [summary, ""]
        description = _clean(str(op.get("description") or "")).strip()
        if description:
            lines += [description, ""]
        params = op.get("parameters") or []
        if params:
            lines += [
                "| Parameter | In | Required | Type | Description |",
                "|---|---|---|---|---|",
            ]
            for p in params:
                lines.append(
                    f"| `{_cell(str(p.get('name') or '?'))}` | "
                    f"{_cell(str(p.get('in') or '?'))} | "
                    f"{'yes' if p.get('required') else 'no'} | "
                    f"{_type_cell(p.get('schema'), defs)} | "
                    f"{_cell(str(p.get('description') or '')) or '-'} |"
                )
            lines.append("")
        body = _request_body_names(op, defs)
        if body:
            lines += ["**Request body**", "", body, ""]
        responses = _response_names(op, defs)
        if responses:
            lines += ["**Responses**", ""]
            lines += [f"- `{code}`: {names}" for code, names in responses]
            lines.append("")
    return "\n".join(lines)


def render_api_pages(openapi: dict) -> dict[str, str]:
    """One markdown page per OpenAPI tag, operations sorted by path and method.

    Untagged operations go to ``other.md``. An operation with several tags
    appears on every tag's page. The page order follows the sorted tags,
    ``other.md`` last, via ``sidebar.order``.
    """
    ops: list[tuple[str, str, dict]] = []
    for path, item in (openapi.get("paths") or {}).items():
        for method in ("get", "post", "put", "delete", "patch", "head", "options"):
            op = item.get(method)
            if isinstance(op, dict):
                ops.append((method.upper(), str(path), op))
    by_tag: dict[str, list[tuple[str, str, dict]]] = {}
    untagged: list[tuple[str, str, dict]] = []
    for row in ops:
        tags = row[2].get("tags") or []
        if not tags:
            untagged.append(row)
        for tag in tags:
            by_tag.setdefault(str(tag), []).append(row)
    defs = (openapi.get("components") or {}).get("schemas") or {}
    slugs: dict[str, str] = {}
    for tag in sorted(by_tag):
        slug = _tag_slug(tag)
        n = 2
        while slug in slugs.values():
            slug = f"{_tag_slug(tag)}-{n}"
            n += 1
        slugs[tag] = slug
    pages: dict[str, str] = {}
    for rank, tag in enumerate(sorted(by_tag), start=1):
        rows = sorted(by_tag[tag], key=lambda r: (r[1], r[0]))
        pages[f"{slugs[tag]}.md"] = _api_page(tag, rows, rank, defs)
    if untagged:
        rows = sorted(untagged, key=lambda r: (r[1], r[0]))
        pages["other.md"] = _api_page(
            "other", rows, len(by_tag) + 1, defs, untagged=True
        )
    return pages


def _auth_headers(path: str | None) -> dict[str, str]:
    if path is None:
        return {}
    line = Path(path).read_text(encoding="utf-8").strip()
    name, sep, value = line.partition(":")
    if not sep or not name.strip() or not value.strip():
        raise SystemExit("the auth header file must hold one 'Name: value' line")
    return {name.strip(): value.strip()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export the Primer website reference from a live server.",
    )
    parser.add_argument("--server", required=True, help="Base URL of the server.")
    parser.add_argument("--site", required=True, help="Site checkout to write into.")
    parser.add_argument(
        "--auth-header-file",
        default=None,
        help="File with one 'Name: value' header line for the catalogue call.",
    )
    args = parser.parse_args(argv)

    import typer
    from primer.api.config import AppConfig
    from primer.cli import app as cli_app

    with httpx.Client(base_url=args.server, timeout=60.0) as client:
        openapi = client.get("/v1/openapi.json").json()
        response = client.get(
            "/v1/tools/catalogue", headers=_auth_headers(args.auth_header_file)
        )
        response.raise_for_status()
        catalogue = response.json()["items"]

    pages = render_tool_pages(catalogue)
    api_pages = render_api_pages(openapi)
    for name, md in [*pages.items(), *api_pages.items()]:
        fm = _frontmatter(md)
        if not DESC_MIN <= len(fm["description"]) <= DESC_MAX:
            raise SystemExit(
                f"{name}: frontmatter description is {len(fm['description'])} "
                f"chars, need {DESC_MIN} to {DESC_MAX}"
            )
        if not 21 <= len(fm["title"]) <= 51:
            raise SystemExit(
                f"{name}: frontmatter title is {len(fm['title'])} chars, need 21 to 51"
            )
    site = Path(args.site)
    tools_dir = site / "src" / "content" / "docs" / "docs" / "reference" / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    for name, md in pages.items():
        (tools_dir / name).write_text(md, encoding="utf-8")
    api_dir = tools_dir.parent / "api"
    api_dir.mkdir(parents=True, exist_ok=True)
    for name, md in api_pages.items():
        (api_dir / name).write_text(md, encoding="utf-8")
    ref_dir = tools_dir.parent
    schema = AppConfig.model_json_schema()
    ref_dir.joinpath("configuration.md").write_text(
        render_config_page(schema), encoding="utf-8"
    )
    cli_page = render_cli_page(typer.main.get_command(cli_app))
    ref_dir.joinpath("cli.md").write_text(cli_page, encoding="utf-8")
    print(f"tools: {len(pages)} toolsets, {len(catalogue)} tools")
    print(f"api: {len(api_pages)} tag pages")
    print(f"config: {len(schema['properties'])} top-level fields")
    print(f"cli: {cli_page.count(chr(10) + '## ')} commands")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
