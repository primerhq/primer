"""``${secret:NAME}`` placeholders: find, resolve, redact (spec 2.2 and 2.4).

One platform rule governs a secret value: it is substituted at the last
moment, inside the process that needs it, and never handed back. ``resolve``
writes the value into the text that is about to leave for a process (a tool
argument, a provider credential, a template env); ``redact`` writes the
placeholder back into the text that comes back (a tool output). While a
resolution is in flight, :func:`secret_redaction` lets the log filter and
:func:`primer.events.redaction.redact_payload` mask the value wherever it
appears in a log record or an event payload. Every resolution also registers
its pairs in the process-wide registry (:mod:`primer.secret.registry`), and
every redaction point masks against the whole registry: a value resolved at
config time (a provider build, a workspace attach) stays redacted in a later
tool output, error, event or log record that the call's own window no longer
covers.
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


def _write_back(text: str, pairs: Iterable[tuple[str, str]]) -> str:
    """The shared write-back: every value replaced by the placeholder it came
    from, longest value first, so one value that is a prefix of another cannot
    break the other's write-back. A name may carry several values (a rotation
    keeps the old one): every value writes back to the same placeholder."""
    seen: set[str] = set()
    for name, value in sorted(pairs, key=lambda pair: len(pair[1]), reverse=True):
        if value and value not in seen:
            seen.add(value)
            text = text.replace(value, f"${{secret:{name}}}")
    return text


def redact(text: str, used: list[tuple[str, str]]) -> str:
    """Write the placeholder back in place of every resolved value (spec 2.2:
    the value never comes back): this call's ``used`` pairs plus every value
    the process has resolved (the process-wide registry, so a value resolved
    at config time is redacted from a later tool output, not only the call
    that resolved it)."""
    pairs: list[tuple[str, str]] = list(all_pairs())
    for name, value in used:
        if value:
            pairs.append((name, value))
    return _write_back(text, pairs)


def _redact_structure(value: Any, pairs: list[tuple[str, str]]) -> Any:
    """Write the placeholder back into every string at any depth of a
    JSON-shaped value: the items of a list or tuple, the values AND the keys
    of a dict (a value could sit in a key). Non-string leaves (numbers,
    booleans, ``None``) are kept as-is."""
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
    """Write the placeholder back into EVERY string of a tool result (fix
    round 3): ``output`` and every string at any depth of the per-tool extras
    (``metadata`` on a :class:`~primer.model.chat.ToolResultPart`, ``extended``
    on a :class:`~primer.model.chat.ToolCallResult`). A tool that echoes an
    argument into its extras - the workspace exec's ``metadata.command`` -
    would otherwise leak the value unredacted into the model's context, the
    transcript and the events. The same pairs :func:`redact` uses: this call's
    ``used`` plus the process-wide registry. Non-string leaves are kept; a
    no-op (the same object) when nothing changed."""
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


#: The most chain links a scrub walks (the exception's ``__cause__`` and
#: ``__context__``): a bound, so a hand-built cycle or an absurd chain cannot
#: loop the scrub (the seen set below makes a cycle moot anyway).
_CHAIN_LINKS = 32


def _scrub_one(exc: BaseException, pairs: list[tuple[str, str]]) -> None:
    """The message scrub of ONE exception object (the body of
    :func:`redact_exception_message`): a type that keeps its message in
    ``message`` (:class:`primer.model.except_.PrimerError`) is scrubbed there,
    every other type in ``args``, which ``str`` and ``repr`` both render.
    A no-op when the message holds no value."""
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
    """Write the placeholders back into an exception's message, in place (spec 2.4),
    and into the ``__cause__``/``__context__`` chain it carries.

    A tool that raised after its arguments were resolved can carry a resolved
    value in its message; that message reaches the caller's envelope, the log
    records and the events OUTSIDE the redaction context, where the filter no
    longer sees the in-flight set. A failure it wraps (``raise ... from ...``,
    or the ``__context__`` Python sets on an exception raised during handling)
    carries its own message, and a log formatted with ``exc_info`` renders the
    whole chain. Scrubbing the same objects in place keeps their type, their
    traceback and the pinned propagation contract (the caller re-raises or
    envelopes the object it already holds), so every sink that renders a
    message sees the placeholder. The pairs are this call's ``used`` plus the
    process-wide registry (a value resolved at config time is scrubbed too).
    The chain walk is bounded and cycle-safe. A no-op when nothing was
    resolved or a message holds no value."""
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
    """Mask the resolved values in logs and events for the duration of the
    block. Nestable: a nested block adds to the outer's, and the outer's set
    is restored on exit."""
    token = _in_flight.set((_in_flight.get() or frozenset()) | frozenset(values))
    try:
        yield
    finally:
        _in_flight.reset(token)


def mask_values(text: str, *, mask: str = "***") -> str:
    """Replace every resolved value with ``mask``: the in-flight window plus
    the process-wide registry (every resolution registers its pairs, so the
    window is a subset of what is registered). The text is returned untouched
    when nothing is registered. An empty value masks nothing (it would scatter
    the mask through the whole string)."""
    values = {value for value in _in_flight.get() or () if value}
    values.update(value for _name, value in all_pairs())
    if not values:
        return text
    for value in sorted(values, key=len, reverse=True):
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
    A refused name raises :class:`SecretNotAvailableError`. The pairs used
    are registered in the process-wide registry, so the values stay
    redacted where they surface later (fix round 1, C-1).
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
    """Resolve ``${secret:NAME}`` in the ``SecretStr`` fields of a pydantic
    model before the provider it configures is built (spec 2.4).

    Walks the model's own ``SecretStr`` fields, the ``SecretStr`` fields of
    its nested models, and its ``dict[str, SecretStr]`` fields. ``provider``
    of ``None`` (an unwired install or test) and a row without placeholders
    return the row itself; anything else gets a ``model_copy`` with the
    resolved fields. The pairs used are registered in the process-wide
    registry, so the values stay redacted where they surface later (a
    provider error that quotes a credential, a tool output that dumps the
    environment a value was put into) - fix round 1, C-1. A name the process
    may not use (``identity=None`` reads only public and env secrets) is
    refused with a :class:`ConfigError` naming the secret - fail closed,
    never a silent literal.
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
    """The ``model_copy(update=...)`` body of :func:`resolve_row`, one
    model's fields; nested models are resolved bottom-up. Appends the
    ``(name, value)`` pairs it resolves to ``used`` (the caller registers
    them)."""
    updates: dict[str, Any] = {}
    changed = False
    # The CLASS's fields, never the instance's (accessing model_fields on an instance is deprecated since
    # Pydantic 2.11, and a filterwarnings=error test that hits this walk first in its worker process would
    # turn the deprecation into a failure).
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
