"""Applies the approval-preview allowlist (the path language is :mod:`primer.common.preview_paths`) to arguments.

The park stamps it, and :func:`scrub_args_for_display` is the ONE place the console and channel prompts ask what to
show. Withheld values show as ``<hidden>`` (never read: not stringified, measured, iterated or compared), unlike the
scrubber's ``<redacted>`` (a secret found).
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from primer.common.preview_paths import MAX_PATHS, classify, is_segment, path_syntax_error

# Drawn for a withheld argument: ``<hidden>`` = never read, unlike the scrubber's ``<redacted>``.
_HIDDEN = "<hidden>"
_PREVIEW_SOURCES = frozenset({"policy", "tool", "default"})
_HIDDEN_PATHS_KEPT = 64

# A name/value pair written as {"name": "Authorization", "value": "..."}: the value is secret when the name is.
_PAIR_NAME_KEYS = frozenset({"name", "key", "header", "field", "param", "variable", "var", "env", "label"})
_PAIR_VALUE_KEYS = frozenset({"value", "val"})
# Bounds of one walk (depth, members, characters): it runs on the event loop for every poll of pending yields and every
# channel dispatch. What it does not look at is hidden, and a cut container says how many it left out.
_REDACT_MAX_DEPTH = 8
_REDACT_MAX_ITEMS = 50
_REDACT_BUDGET = 12000
_REDACT_MEMBER_COST = 16
_NAME_SCAN_CHARS = 200             # an argument name is scanned no further than this
_BIG_DOCUMENT_CHARS = 1_000_000    # a JSON string bigger than this is text, not a document to parse
# A name the DEFAULT rule allows (a closed set by its schema: boolean, number, null, enum, const) is drawn when its value is also of that kind: the gate parks BEFORE schema
# validation, so a model can send any text under such a name, and a secret sent as an "enum" must not ride on the schema's promise.
_DEFAULT_TEXT_CHARS = 40


# A lead value's (Rego policy, python source, stdio command) fingerprint is computed by the PARK, so a card never reads
# a withheld value: text by hash and line count, a container by hash of its canonical JSON; a short value is itself.
_DIGEST_TEXT = re.compile(r"sha256 [0-9a-f]{12}, [0-9]{1,9} (?:lines?|chars of JSON)")
# Whether an update changes a lead value, against the row it replaces (``preview["changes"][path]``).
_CHANGE_TEXT = re.compile(r"unchanged|changed from [^\r\n\u2028\u2029]{1,80}")
_SCALAR_CHARS = 40


def text_digest(text: str) -> str:
    """The fingerprint a card draws for ``text``: the first 12 hex digits of its SHA-256 and its line count (``sha256 1a2b3c4d5e6f, 42 lines``)."""
    lines = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
    return f"sha256 {hashlib.sha256(text.encode('utf-8')).hexdigest()[:12]}, {lines} line{'' if lines == 1 else 's'}"


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def fingerprint(value: Any) -> str | None:
    """A lead value's fingerprint: :func:`text_digest` of text, hash and length of a container's canonical JSON, None for a
    scalar or short one-line string (drawn whole).
    """
    if isinstance(value, str):
        if len(value) <= _SCALAR_CHARS and "\n" not in value and "\r" not in value:
            return None
        return text_digest(value)
    if isinstance(value, (dict, list, tuple)):
        text = _canonical(value)
        return f"sha256 {hashlib.sha256(text.encode('utf-8')).hexdigest()[:12]}, {len(text)} chars of JSON"
    return None


def value_at(args: Any, path: str) -> tuple[bool, Any]:
    """``(True, value)`` for the value a dotted path names through nested dicts (no list is walked), else ``(False, None)``."""
    node = args
    for segment in path.split("."):
        if not isinstance(node, dict) or segment not in node:
            return False, None
        node = node[segment]
    return True, node


def lead_digests(lead: "list[str]", arguments: Any) -> dict[str, str]:
    """The fingerprints a park stamps for the ``lead`` paths of ``arguments`` (text, lists and objects; see :func:`fingerprint`)."""
    digests: dict[str, str] = {}
    for path in lead:
        found, value = value_at(arguments, path)
        digest = fingerprint(value) if found else None
        if digest is not None:
            digests[path] = digest
    return digests


def lead_changes(lead: "list[str]", arguments: Any, baseline: Any) -> dict[str, str]:
    """Per ``lead`` path, "unchanged" or "changed from <fingerprint or scalar>" against ``baseline``; absent paths are
    skipped.
    """
    changes: dict[str, str] = {}
    for path in lead:
        found, value = value_at(arguments, path)
        had, stored = value_at(baseline, path)
        if not (found and had):
            continue
        if _canonical(value) == _canonical(stored):
            changes[path] = "unchanged"
        else:
            changes[path] = f"changed from {fingerprint(stored) or _canonical(stored)[:_SCALAR_CHARS]}"
    return changes


def _parse_container(text: str) -> "dict | list | None":
    """The dict or list ``text`` is a JSON document of, else ``None`` (deeply nested text is not a document, it is a hazard)."""
    if text.lstrip()[:1] not in ("{", "["):
        return None
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, (dict, list)) else None


def _preview_stamp(metadata: Any) -> dict[str, Any] | None:
    """The park's stamp in ``resume_metadata["preview"]``, or None when missing or malformed (the default rule applies)."""
    stamp = metadata.get("preview") if isinstance(metadata, dict) else None
    if not isinstance(stamp, dict):
        return None
    paths, source = stamp.get("paths"), stamp.get("source")
    if source not in _PREVIEW_SOURCES or not isinstance(paths, list) or len(paths) > MAX_PATHS:
        return None
    if any(path_syntax_error(path) is not None for path in paths):
        return None
    out: dict[str, Any] = {"paths": list(paths), "source": source}
    lead = stamp.get("lead")
    if isinstance(lead, list) and len(lead) <= MAX_PATHS and all(path_syntax_error(path) is None for path in lead):
        out["lead"] = list(lead)
        digests = stamp.get("digests")
        if isinstance(digests, dict):
            out["digests"] = {
                path: digest for path, digest in digests.items()
                if path in lead and isinstance(digest, str) and _DIGEST_TEXT.fullmatch(digest)
            }
        changes = stamp.get("changes")
        if isinstance(changes, dict):
            out["changes"] = {
                path: change for path, change in changes.items()
                if path in lead and isinstance(change, str) and _CHANGE_TEXT.fullmatch(change)
            }
    return out


def _allow_only(args: dict, paths: "list[str]", budget: "list[int] | None" = None) -> tuple[dict, list[str]]:
    """``args`` with members the allowlist does not name replaced by ``_HIDDEN`` unread, and the withheld dotted paths.

    The walk is charged to the shared ``budget``: lists are transparent, so lists of lists would be walked in full. A key
    that is not one path segment is withheld where a path goes deeper, and so is a ``name``/``value`` pair's value whose
    name is not shown.
    """
    hidden: list[str] = []
    if budget is None:
        budget = [_REDACT_BUDGET]

    def withhold(path: str) -> str:
        if len(hidden) < _HIDDEN_PATHS_KEPT and path not in hidden:
            hidden.append(path)
        return _HIDDEN

    def more(path: str, count: int) -> str:
        marker = f"<{count} more>"
        withhold(f"{path} {marker}" if path else marker)
        return marker

    def look(path: str) -> str:
        """``classify`` for one visit, charged to the budget; a position there is no budget left for is not looked at (``none``: withheld)."""
        if budget[0] <= 0:
            return "none"
        budget[0] -= _REDACT_MEMBER_COST + len(path)
        return classify(paths, path)

    def walk(value: Any, path: str, depth: int, kind: str) -> Any:
        if kind == "all":
            return value
        if kind == "none" or depth > _REDACT_MAX_DEPTH:
            return withhold(path)
        if isinstance(value, dict):
            return walk_dict(value, path, depth)
        if isinstance(value, (list, tuple)):
            items: list[Any] = []
            for index, member in enumerate(value):
                if index >= _REDACT_MAX_ITEMS or budget[0] <= 0:
                    items.append(more(path, len(value) - index))
                    break
                budget[0] -= _REDACT_MEMBER_COST + len(path)
                items.append(walk(member, path, depth + 1, kind))          # a list is transparent: its members are at the list's own path
            return items
        return withhold(path)          # a deeper path was allowed but the value is a scalar: there is no part of it to show

    def walk_dict(value: dict, path: str, depth: int) -> dict:
        out: dict[Any, Any] = {}
        kinds: dict[Any, str] = {}
        cut = False
        for index, key in enumerate(value):
            # the top level is always walked (to the item cap): an argument the budget does not cover is still NAMED on the card, as withheld
            if index >= _REDACT_MAX_ITEMS or (budget[0] <= 0 and path):
                out["..."] = more(path, len(value) - index)
                cut = True
                break
            name = str(key)[:_NAME_SCAN_CHARS]
            child = f"{path}.{name}" if path else name
            if not is_segment(key):
                budget[0] -= _REDACT_MEMBER_COST + len(child)
                kinds[key], out[key] = "none", withhold(child)
                continue
            kinds[key] = look(child)
            out[key] = walk(value[key], child, depth + 1, kinds[key])
        if cut or any(kinds.get(key) != "all" for key in out if str(key)[:_NAME_SCAN_CHARS].lower() in _PAIR_NAME_KEYS):
            for key in out:
                if str(key)[:_NAME_SCAN_CHARS].lower() in _PAIR_VALUE_KEYS and out[key] is not _HIDDEN:
                    out[key] = withhold(f"{path}.{key}" if path else str(key))
        return out

    return walk_dict(args, "", 0), hidden


def _value_rule(args: dict) -> tuple[dict, list[str]]:
    """The rule for a row with no stamp: booleans, numbers and null are shown; text, containers and a pair value are not."""
    hidden: list[str] = []
    out: dict[Any, Any] = {}
    for key, value in args.items():
        if value is None or isinstance(value, (bool, int, float)):
            out[key] = value
        else:
            out[key] = _HIDDEN
            if len(hidden) < _HIDDEN_PATHS_KEPT:
                hidden.append(str(key))
    if any(out[key] is _HIDDEN for key in out if str(key)[:_NAME_SCAN_CHARS].lower() in _PAIR_NAME_KEYS):
        for key in out:
            if str(key)[:_NAME_SCAN_CHARS].lower() in _PAIR_VALUE_KEYS and out[key] is not _HIDDEN:
                out[key] = _HIDDEN
                if len(hidden) < _HIDDEN_PATHS_KEPT:
                    hidden.append(str(key))
    return out, hidden


def _of_the_default_kind(value: Any) -> bool:
    """A boolean, a number, ``null`` or a short string: what a closed-set argument holds when the call is the one its schema describes."""
    return value is None or isinstance(value, (bool, int, float)) or (isinstance(value, str) and len(value) <= _DEFAULT_TEXT_CHARS)


def scrub_args_for_display(args: Any, stamp: dict[str, Any] | None) -> tuple[Any, list[str]]:
    """What an approval prompt may show under ``stamp`` (None: the default rule), and the withheld paths.

    A JSON string of arguments is parsed first. The call's arguments are not mutated.
    """
    if isinstance(args, str):
        if len(args) <= _BIG_DOCUMENT_CHARS:
            document = _parse_container(args)
            if document is not None:
                args = document
    if isinstance(args, dict):
        if stamp is None:
            return _value_rule(args)
        scrubbed, withheld = _allow_only(args, stamp["paths"], [_REDACT_BUDGET])
        if stamp["source"] == "default":
            for key in list(scrubbed):
                if scrubbed[key] is not _HIDDEN and not _of_the_default_kind(scrubbed[key]):
                    scrubbed[key] = _HIDDEN
                    if len(withheld) < _HIDDEN_PATHS_KEPT and str(key) not in withheld:
                        withheld.append(str(key))
        return scrubbed, withheld
    if args is None or args == "":
        return args, []
    return _HIDDEN, []        # no path can name a bare value: it is withheld whole


__all__ = [
    "_HIDDEN",
    "_PREVIEW_SOURCES",
    "_HIDDEN_PATHS_KEPT",
    "_parse_container",
    "_preview_stamp",
    "_allow_only",
    "_value_rule",
    "_of_the_default_kind",
    "fingerprint",
    "lead_changes",
    "lead_digests",
    "scrub_args_for_display",
    "text_digest",
    "value_at",
]
