"""``${secret:NAME}`` placeholders: find, resolve, redact.

A value is substituted at the last moment, in the process that needs it, and never handed back: ``resolve`` writes it
in, ``redact`` writes the placeholder back, :func:`secret_redaction` masks logs and events meanwhile. Every resolution
also registers its pairs process-wide, and every redaction point masks against all of them, so a value resolved at
config time stays redacted later.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, SecretStr

from primer.model.except_ import ConfigError, PrimerError
from primer.secret.registry import all_pairs, register_pairs

if TYPE_CHECKING:
    from primer.access.person import Person
    from primer.int.secret_provider import SecretProvider
    from primer.model.chat import ToolCallResult, ToolResultPart

__all__ = [
    "ARGUMENT_FIELDS",
    "PLACEHOLDER_RE",
    "SecretNotAvailableError",
    "find_placeholders",
    "mask_values",
    "redact",
    "redact_exception_message",
    "redact_result",
    "resolve",
    "resolve_arguments",
    "resolve_row",
    "resolved_values",
    "secret_redaction",
]

#: What a placeholder may carry.
_NAME = r"[A-Za-z_][A-Za-z0-9_]{0,63}"

#: ``${secret:NAME}``.
PLACEHOLDER_RE = re.compile(r"\$\{secret:(" + _NAME + r")\}")

#: The tool argument fields that accept placeholders (a fixed list).
ARGUMENT_FIELDS = ("command", "headers")

#: The values the current in-flight secret resolution put in flight. ``None``
#: outside a resolution; a nested resolution adds to the outer's.
_in_flight: ContextVar[frozenset[str] | None] = ContextVar(
    "primer_secret_in_flight", default=None
)


class SecretNotAvailableError(Exception):
    """A placeholder named a secret the caller may not use: a tool error naming it, never a silent empty string."""

    def __init__(self, name: str) -> None:
        super().__init__(f"secret {name} is not available")
        self.name = name


def find_placeholders(text: str) -> list[str]:
    """The secret names a text's placeholders carry: first-appearance order,
    deduplicated."""
    seen: list[str] = []
    for name in PLACEHOLDER_RE.findall(text):
        if name not in seen:
            seen.append(name)
    return seen


def is_placeholder(value: str) -> bool:
    """``True`` when ``value`` is exactly one ``${secret:NAME}``, with nothing around it."""
    return placeholder_name(value) is not None


def placeholder_name(value: str) -> str | None:
    """The secret NAME when ``value`` is exactly one ``${secret:NAME}`` placeholder, else ``None``."""
    match = PLACEHOLDER_RE.fullmatch(value)
    return match.group(1) if match else None


async def resolve(
    text: str,
    *,
    identity: "Person | None",
    provider: "SecretProvider",
) -> tuple[str, list[tuple[str, str]]]:
    """Substitute every placeholder; returns the text and the ``(name, value)`` pairs for :func:`redact`.

    ``identity=None`` reads only public and env secrets. A refused name raises :class:`SecretNotAvailableError` before
    any substitution.
    """
    names = find_placeholders(text)
    if not names:
        return text, []
    used: list[tuple[str, str]] = []
    for name in names:
        secret = await provider.get_secret(name, identity=identity)
        if secret is None:
            raise SecretNotAvailableError(name)
        value = secret.get_secret_value()
        used.append((name, value))
        text = text.replace(f"${{secret:{name}}}", value)
    return text, used


def _write_back(text: str, pairs: Iterable[tuple[str, str]]) -> str:
    """Replace each value with its placeholder, longest first so a value that prefixes another cannot break it; a
    rotated name's old values map to it too.
    """
    seen: set[str] = set()
    for name, value in sorted(pairs, key=lambda pair: len(pair[1]), reverse=True):
        if value and value not in seen:
            seen.add(value)
            text = text.replace(value, f"${{secret:{name}}}")
    return text


def redact(text: str, used: list[tuple[str, str]]) -> str:
    """Write the placeholder back for ``used`` and for every value in the process-wide registry."""
    pairs: list[tuple[str, str]] = list(all_pairs())
    for name, value in used:
        if value:
            pairs.append((name, value))
    return _write_back(text, pairs)


def _redact_structure(value: Any, pairs: list[tuple[str, str]]) -> Any:
    """Redact every string at any depth of a JSON-shaped value, dict keys included; other leaves stay."""
    if isinstance(value, str):
        return _write_back(value, pairs)
    if isinstance(value, dict):
        return {
            _redact_structure(k, pairs): _redact_structure(v, pairs)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return type(value)(_redact_structure(item, pairs) for item in value)
    return value


def redact_result(
    result: "ToolResultPart | ToolCallResult", used: list[tuple[str, str]]
) -> "ToolResultPart | ToolCallResult":
    """Redact EVERY string of a tool result, its ``metadata`` / ``extended`` extras included (a tool may echo an
    argument there). Returns the same object when nothing changed.
    """
    pairs: list[tuple[str, str]] = list(all_pairs())
    for name, value in used:
        if value:
            pairs.append((name, value))
    if not pairs:
        return result
    updates: dict[str, Any] = {}
    output = _write_back(result.output, pairs)
    if output != result.output:
        updates["output"] = output
    extras_field = "metadata" if hasattr(result, "metadata") else "extended"
    extras = getattr(result, extras_field)
    if isinstance(extras, dict):
        scrubbed = _redact_structure(extras, pairs)
        if scrubbed != extras:
            updates[extras_field] = scrubbed
    return result.model_copy(update=updates) if updates else result


#: Bound on the ``__cause__`` / ``__context__`` links a scrub walks.
_CHAIN_LINKS = 32


def _scrub_one(exc: BaseException, pairs: list[tuple[str, str]]) -> None:
    """Scrub one exception's message: ``message`` for a :class:`PrimerError`, ``args`` for anything else."""
    stored = getattr(exc, "message", None)
    if isinstance(stored, str):
        # Its ``__str__`` renders this attribute, so the scrub belongs here
        # (``args`` is kept in line for a ``repr`` that shows it).
        scrubbed = _write_back(stored, pairs)
        exc.message = scrubbed
        exc.args = (scrubbed,)
        return
    try:
        text = str(exc)
    except Exception:  # noqa: BLE001 - an exception whose str() raises keeps its message
        return
    redacted = _write_back(text, pairs)
    if redacted != text:
        exc.args = (redacted,)


def redact_exception_message(exc: BaseException, used: list[tuple[str, str]]) -> None:
    """Write placeholders back into an exception's message and its ``__cause__`` / ``__context__`` chain, in place.

    The message reaches envelopes, logs and events outside the redaction context; in place keeps the type and traceback.
    Uses ``used`` and the registry, bounded and cycle-safe.
    """
    pairs: list[tuple[str, str]] = list(all_pairs())
    for name, value in used:
        if value:
            pairs.append((name, value))
    if not pairs:
        return
    seen: set[int] = set()
    pending: list[BaseException] = [exc]
    while pending and len(seen) < _CHAIN_LINKS:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        _scrub_one(current, pairs)
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        if current.__context__ is not None:
            pending.append(current.__context__)


def resolved_values() -> frozenset[str] | None:
    """The in-flight resolved values, or ``None`` outside a resolution."""
    return _in_flight.get()


@contextmanager
def secret_redaction(values: Iterable[str]) -> Iterator[None]:
    """Mask the values in logs and events for the block; nestable."""
    token = _in_flight.set((_in_flight.get() or frozenset()) | frozenset(values))
    try:
        yield
    finally:
        _in_flight.reset(token)


def mask_values(text: str, *, mask: str = "***") -> str:
    """Replace every registered or in-flight value with ``mask``; an empty value masks nothing."""
    values = {value for value in _in_flight.get() or () if value}
    values.update(value for _name, value in all_pairs())
    if not values:
        return text
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, mask)
    return text


#: The listed fields: a ``command`` string and the string values of a ``headers`` dict.


async def resolve_arguments(
    args: dict[str, Any],
    *,
    identity: "Person | None",
    provider: "SecretProvider",
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    """Resolve the listed argument fields of a tool call; the same dict when none carries a placeholder.

    A refused name raises :class:`SecretNotAvailableError`. The pairs are registered, so the values stay redacted later.
    """
    if not args:
        return args, []
    used: list[tuple[str, str]] = []
    seen: set[str] = set()
    changed = False
    out: dict[str, Any] = {}

    def _collect(used_here: list[tuple[str, str]]) -> None:
        # The same name in two fields resolves to the same value: keep one
        # pair so the redaction context and the write-back see it once.
        for name, value in used_here:
            if name not in seen:
                seen.add(name)
                used.append((name, value))

    for key, value in args.items():
        if key == "command" and isinstance(value, str):
            text, used_here = await resolve(value, identity=identity, provider=provider)
            if text is not value:
                out[key] = text
                _collect(used_here)
                changed = True
            else:
                out[key] = value
        elif key == "headers" and isinstance(value, dict):
            new_headers: dict[str, str] = {}
            any_changed = False
            for header, header_value in value.items():
                if isinstance(header_value, str) and find_placeholders(header_value):
                    text, used_here = await resolve(
                        header_value, identity=identity, provider=provider
                    )
                    new_headers[header] = text
                    _collect(used_here)
                    any_changed = True
                else:
                    new_headers[header] = header_value
            if any_changed:
                out[key] = new_headers
                changed = True
            else:
                out[key] = value
        else:
            out[key] = value
    if used:
        register_pairs(used)
    return (out if changed else args), used


async def resolve_row(
    row: Any,
    provider: "SecretProvider | None",
    *,
    identity: "Person | None" = None,
    site: str = "provider config",
) -> Any:
    """Resolve placeholders in a row's ``SecretStr`` fields (nested and dict values too) before its provider is built.

    Returns the row itself when ``provider`` is ``None`` or there is no placeholder, else a copy, and registers the
    pairs for redaction. A name this identity may not use (``None`` reads public and env only) is a ``ConfigError``,
    never a literal.
    """
    if provider is None:
        return row
    used: list[tuple[str, str]] = []
    try:
        updates, changed = await _resolve_fields(row, provider, identity, used)
    except SecretNotAvailableError as exc:
        raise ConfigError(f"{site}: {exc}") from exc
    if used:
        register_pairs(used)
    if not changed:
        return row
    return row.model_copy(update=updates)


async def _resolve_fields(
    model: BaseModel,
    provider: "SecretProvider",
    identity: "Person | None",
    used: list[tuple[str, str]],
) -> tuple[dict[str, Any], bool]:
    """One model's fields for :func:`resolve_row`, nested ones first; resolved pairs are appended to ``used``."""
    updates: dict[str, Any] = {}
    changed = False
    # The CLASS's fields: ``model_fields`` on an instance is deprecated since Pydantic 2.11.
    for field_name in type(model).model_fields:
        value = getattr(model, field_name, None)
        if isinstance(value, SecretStr):
            text = value.get_secret_value()
            if find_placeholders(text):
                resolved, used_here = await resolve(
                    text, identity=identity, provider=provider
                )
                updates[field_name] = SecretStr(resolved)
                used.extend(used_here)
                changed = True
        elif isinstance(value, BaseModel):
            child_updates, child_changed = await _resolve_fields(
                value, provider, identity, used
            )
            if child_changed:
                updates[field_name] = value.model_copy(update=child_updates)
                changed = True
        elif (
            isinstance(value, dict)
            and value
            and all(isinstance(v, SecretStr) for v in value.values())
        ):
            new_values: dict[str, SecretStr] = {}
            dict_changed = False
            for key, entry in value.items():
                text = entry.get_secret_value()
                if find_placeholders(text):
                    resolved, used_here = await resolve(
                        text, identity=identity, provider=provider
                    )
                    new_values[key] = SecretStr(resolved)
                    used.extend(used_here)
                    dict_changed = True
                else:
                    new_values[key] = entry
            if dict_changed:
                updates[field_name] = new_values
                changed = True
    return updates, changed
