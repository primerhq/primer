"""``${secret:NAME}`` placeholders: find, resolve, redact (spec 2.2 and 2.4).

One platform rule governs a secret value: it is substituted at the last
moment, inside the process that needs it, and never handed back. ``resolve``
writes the value into the text that is about to leave for a process (a tool
argument, a provider credential, a template env); ``redact`` writes the
placeholder back into the text that comes back (a tool output). While a
resolution is in flight, :func:`secret_redaction` lets the log filter and
:func:`primer.events.redaction.redact_payload` mask the value wherever it
appears in a log record or an event payload.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, SecretStr

from primer.model.except_ import ConfigError, PrimerError

if TYPE_CHECKING:
    from primer.access.person import Person
    from primer.int.secret_provider import SecretProvider

__all__ = [
    "ARGUMENT_FIELDS",
    "PLACEHOLDER_RE",
    "SecretNotAvailableError",
    "find_placeholders",
    "mask_values",
    "redact",
    "redact_exception_message",
    "resolve",
    "resolve_arguments",
    "resolve_row",
    "resolved_values",
    "secret_redaction",
]

#: A secret's name (spec 2.1): what a placeholder may carry.
_NAME = r"[A-Za-z_][A-Za-z0-9_]{0,63}"

#: The placeholder syntax (spec 2.2): ``${secret:NAME}``.
PLACEHOLDER_RE = re.compile(r"\$\{secret:(" + _NAME + r")\}")

#: The tool argument fields that accept placeholders (spec 2.2: a fixed list;
#: spec 2.4: the exec command and the web fetch headers).
ARGUMENT_FIELDS = ("command", "headers")

#: The values the current in-flight secret resolution put in flight. ``None``
#: outside a resolution; a nested resolution adds to the outer's.
_in_flight: ContextVar[frozenset[str] | None] = ContextVar(
    "primer_secret_in_flight", default=None
)


class SecretNotAvailableError(Exception):
    """A placeholder named a secret the caller may not use (spec 2.2: a tool
    error naming the secret, never a silent empty string)."""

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
    """``True`` when ``value`` is exactly one ``${secret:NAME}`` placeholder -
    nothing before or after it (spec 2.4: a channel token field may hold one
    whole, resolved at provider build)."""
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
    """Substitute every placeholder in ``text`` for its value.

    ``identity`` is passed to the provider: the run's person, or ``None``
    (public and env secrets only). Returns the substituted text and the
    ``(name, value)`` pairs used, first-appearance order, so :func:`redact`
    can write the placeholders back. A name the provider refuses raises
    :class:`SecretNotAvailableError` before any substitution happens.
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


def redact(text: str, used: list[tuple[str, str]]) -> str:
    """Write the placeholder back in place of every resolved value (spec 2.2:
    the value never comes back). Longest value first, so one value that is a
    prefix of another cannot break the other's write-back."""
    for name, value in sorted(used, key=lambda pair: len(pair[1]), reverse=True):
        if value:
            text = text.replace(value, f"${{secret:{name}}}")
    return text


def redact_exception_message(exc: BaseException, used: list[tuple[str, str]]) -> None:
    """Write the placeholders back into an exception's message, in place (spec 2.4).

    A tool that raised after its arguments were resolved can carry a resolved
    value in its message; that message reaches the caller's envelope, the log
    records and the events OUTSIDE the redaction context, where the filter no
    longer sees the in-flight set. Scrubbing the same exception object in place
    keeps its type, its traceback and the pinned propagation contract (the
    caller re-raises or envelopes the object it already holds), so every sink
    that renders the message sees the placeholder. A no-op when nothing was
    resolved or the message holds no value. A type that keeps its message in
    ``message`` (:class:`primer.model.except_.PrimerError`) is scrubbed there;
    every other type in ``args``, which ``str`` and ``repr`` both render."""
    if not used:
        return
    stored = getattr(exc, "message", None)
    if isinstance(stored, str):
        # Its ``__str__`` renders this attribute, so the scrub belongs here
        # (``args`` is kept in line for a ``repr`` that shows it).
        scrubbed = redact(stored, used)
        exc.message = scrubbed
        exc.args = (scrubbed,)
        return
    try:
        text = str(exc)
    except Exception:  # noqa: BLE001 - an exception whose str() raises keeps its message
        return
    redacted = redact(text, used)
    if redacted != text:
        exc.args = (redacted,)


def resolved_values() -> frozenset[str] | None:
    """The in-flight resolved values, or ``None`` outside a resolution."""
    return _in_flight.get()


@contextmanager
def secret_redaction(values: Iterable[str]) -> Iterator[None]:
    """Mask the resolved values in logs and events for the duration of the
    block. Nestable: a nested block adds to the outer's, and the outer's set
    is restored on exit."""
    token = _in_flight.set((_in_flight.get() or frozenset()) | frozenset(values))
    try:
        yield
    finally:
        _in_flight.reset(token)


def mask_values(text: str, *, mask: str = "***") -> str:
    """Replace every in-flight resolved value with ``mask``; the text is
    returned untouched outside a resolution. An empty value masks nothing
    (it would scatter the mask through the whole string)."""
    values = _in_flight.get()
    if not values:
        return text
    for value in sorted(values, key=len, reverse=True):
        if value:
            text = text.replace(value, mask)
    return text


#: The listed tool argument fields (spec 2.2): a ``command`` string and the
#: string values of a ``headers`` dict.


async def resolve_arguments(
    args: dict[str, Any],
    *,
    identity: "Person | None",
    provider: "SecretProvider",
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    """Resolve the listed argument fields of a tool call (spec 2.4).

    Returns the input dict unchanged (the same object) when nothing in it
    carries a placeholder; otherwise a new dict with the resolved fields.
    A refused name raises :class:`SecretNotAvailableError`.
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
    return (out if changed else args), used


async def resolve_row(
    row: Any,
    provider: "SecretProvider | None",
    *,
    identity: "Person | None" = None,
    site: str = "provider config",
) -> Any:
    """Resolve ``${secret:NAME}`` in the ``SecretStr`` fields of a pydantic
    model before the provider it configures is built (spec 2.4).

    Walks the model's own ``SecretStr`` fields, the ``SecretStr`` fields of
    its nested models, and its ``dict[str, SecretStr]`` fields. ``provider``
    of ``None`` (an unwired install or test) and a row without placeholders
    return the row itself; anything else gets a ``model_copy`` with the
    resolved fields. A name the process may not use (``identity=None`` reads
    only public and env secrets) is refused with a :class:`ConfigError`
    naming the secret - fail closed, never a silent literal.
    """
    if provider is None:
        return row
    try:
        updates, changed = await _resolve_fields(row, provider, identity)
    except SecretNotAvailableError as exc:
        raise ConfigError(f"{site}: {exc}") from exc
    if not changed:
        return row
    return row.model_copy(update=updates)


async def _resolve_fields(
    model: BaseModel, provider: "SecretProvider", identity: "Person | None"
) -> tuple[dict[str, Any], bool]:
    """The ``model_copy(update=...)`` body of :func:`resolve_row`, one
    model's fields; nested models are resolved bottom-up."""
    updates: dict[str, Any] = {}
    changed = False
    for field_name in model.model_fields:
        value = getattr(model, field_name, None)
        if isinstance(value, SecretStr):
            text = value.get_secret_value()
            if find_placeholders(text):
                resolved, _used = await resolve(
                    text, identity=identity, provider=provider
                )
                updates[field_name] = SecretStr(resolved)
                changed = True
        elif isinstance(value, BaseModel):
            child_updates, child_changed = await _resolve_fields(
                value, provider, identity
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
                    resolved, _used = await resolve(
                        text, identity=identity, provider=provider
                    )
                    new_values[key] = SecretStr(resolved)
                    dict_changed = True
                else:
                    new_values[key] = entry
            if dict_changed:
                updates[field_name] = new_values
                changed = True
    return updates, changed
