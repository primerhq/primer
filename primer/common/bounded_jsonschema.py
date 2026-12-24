"""JSON Schema validation with bounded regex keywords, off the event loop.

Schemas are authored by users and instances come from models, so stdlib ``re`` could stall the loop: inside
:func:`validate_bounded` only, jsonschema's module-level ``re`` is a bounded one. Instance size, depth and total time
are bounded too; every bound raises ``jsonschema.ValidationError``.
"""

from __future__ import annotations

import json
import re
import time
from contextvars import ContextVar
from typing import Any

import jsonschema
from jsonschema import _keywords, _legacy_keywords, _utils

from primer.common.user_regex import MatchBudget, UserRegexTimeout, compile_user_regex, run_interactive

# The total time one validation may spend in its regex keywords, and in the whole validation.
OUTPUT_SCHEMA_MATCH_SECONDS = 1.0

# The largest instance validated: its compact JSON, and how many containers deep it nests.
MAX_INSTANCE_BYTES = 1024 * 1024
MAX_INSTANCE_DEPTH = 64

_BUDGET: ContextVar[MatchBudget | None] = ContextVar("primer_jsonschema_regex_budget", default=None)
# perf_counter() past which a validation stops (GS-17): uniqueItems compares objects pairwise, and a schema that branches at
# every level is exponential in the depth, so a regex budget alone left both unbounded.
_DEADLINE: ContextVar[float | None] = ContextVar("primer_jsonschema_deadline", default=None)


def _check_deadline() -> None:
    deadline = _DEADLINE.get()
    if deadline is not None and time.perf_counter() > deadline:
        raise ValidationTimeout(
            "validation stopped: it used its time budget (uniqueItems over many objects, or a schema that branches "
            "at every level, is slow)"
        )


class ValidationTimeout(jsonschema.ValidationError):
    """The whole-validation deadline expired. A ValidationError subclass, so existing handlers report it.

    Catch it first to tell "schema too slow to run" from "arguments wrong".
    """


class _BoundedRe:
    """The ``re`` module as jsonschema's keyword modules see it: stdlib, except ``search`` inside :func:`validate_bounded`."""

    def __init__(self, real: Any) -> None:
        self._real = real

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def search(self, pattern: Any, string: Any, flags: int = 0) -> Any:
        budget = _BUDGET.get()
        if budget is None or not isinstance(pattern, str) or not isinstance(string, str) or flags:
            return self._real.search(pattern, string, flags)
        if budget.exhausted:
            # Spent: answer before compiling anything.
            raise UserRegexTimeout(
                f"{budget.what} matching used its {budget.seconds:g} s budget", seconds=budget.seconds,
            )
        started = time.perf_counter()
        try:
            # A schema is stored with its graph and runs again: a stored pattern on its match path (cached, verdict included).
            compiled = compile_user_regex(pattern, what=budget.what, stored=True)
        finally:
            # A compile is work done for this validation: it is charged like a search.
            budget.charge(time.perf_counter() - started)
        return budget.search(compiled, string)


_PATCHED_MODULES = (_keywords, _legacy_keywords, _utils)

# Every validator class validate_bounded can pick: each has its own descend, called once per subschema evaluated.
_VALIDATORS = (
    jsonschema.Draft3Validator, jsonschema.Draft4Validator, jsonschema.Draft6Validator, jsonschema.Draft7Validator,
    jsonschema.Draft201909Validator, jsonschema.Draft202012Validator,
)


def _checked(real: Any) -> Any:
    """``real`` that first checks the validation's deadline (only inside :func:`validate_bounded`)."""
    if getattr(real, "_primer_checked", False):
        return real

    def checked(*args: Any, **kwargs: Any) -> Any:
        _check_deadline()
        return real(*args, **kwargs)

    checked._primer_checked = True  # type: ignore[attr-defined]
    return checked


def _install() -> None:
    for module in _PATCHED_MODULES:
        current = getattr(module, "re", None)
        if current is re:
            module.re = _BoundedRe(re)
        elif not isinstance(current, _BoundedRe):
            raise RuntimeError(f"{module.__name__} no longer reads the re module; G6-4's bounded validation needs a new hook")
    # uniq() reaches equal() through _utils' module global, and equal() recurses through it too.
    _utils.equal = _checked(_utils.equal)
    for cls in _VALIDATORS:
        cls.descend = _checked(cls.descend)


_install()


def _deeper_than(value: Any, limit: int) -> bool:
    stack = [(value, 0)]
    while stack:
        node, depth = stack.pop()
        children = node.values() if isinstance(node, dict) else node if isinstance(node, list) else None
        if children is None:
            continue
        if depth >= limit:
            return True
        stack.extend((child, depth + 1) for child in children)
    return False


# The size check sums ``iterencode`` chunks, never building the whole JSON string.
_COMPACT = json.JSONEncoder(separators=(",", ":"), ensure_ascii=False)


def _compact_json_size(instance: Any, max_bytes: int) -> int | None:
    """The UTF-8 length of the compact JSON, summed chunk by chunk; None as soon as it passes ``max_bytes``.

    A lone surrogate counts 3 bytes; serialization errors propagate.
    """
    total = 0
    for chunk in _COMPACT.iterencode(instance):
        total += len(chunk) if chunk.isascii() else len(chunk.encode("utf-8", errors="surrogatepass"))
        if total > max_bytes:
            return None
    return total


def validate_bounded(
    instance: Any,
    schema: dict[str, Any],
    *,
    seconds: float = OUTPUT_SCHEMA_MATCH_SECONDS,
    label: str = "output_schema pattern",
    max_instance_bytes: int = MAX_INSTANCE_BYTES,
) -> None:
    """``jsonschema.validate`` with its regex keywords under one budget and the whole validation under ``seconds``.

    ``label`` names the schema in errors; ``max_instance_bytes`` bounds the instance's real UTF-8 JSON. Raises
    ``ValidationError`` (also over size or depth; :class:`ValidationTimeout`), ``UserRegexError`` (pattern over the caps)
    or ``UserRegexTimeout``.
    """
    try:
        # surrogatepass: a lone surrogate (json.loads accepts a \\ud800 escape) is a string to jsonschema, 3 bytes here, never an encode error.
        if _compact_json_size(instance, max_instance_bytes) is None:
            raise jsonschema.ValidationError(
                f"the value is larger than {max_instance_bytes >> 20} MiB of JSON, the most a schema validates"
            )
        if _deeper_than(instance, MAX_INSTANCE_DEPTH):
            raise jsonschema.ValidationError(
                f"the value nests deeper than {MAX_INSTANCE_DEPTH} levels, the most a schema validates"
            )
        token = _BUDGET.set(MatchBudget(seconds, what=label))
        try:
            # jsonschema.validate, with the deadline on the instance's validation (the schema check is linear in the schema).
            cls = jsonschema.validators.validator_for(schema)
            cls.check_schema(schema)
            deadline = _DEADLINE.set(time.perf_counter() + seconds)
            try:
                error = jsonschema.exceptions.best_match(cls(schema).iter_errors(instance))
            finally:
                _DEADLINE.reset(deadline)
            if error is not None:
                raise error
        finally:
            _BUDGET.reset(token)
    except RecursionError:
        raise jsonschema.ValidationError("the schema or the value nests too deeply to validate") from None


async def validate_bounded_off_loop(
    instance: Any, schema: dict[str, Any], *, seconds: float | None = None,
    label: str = "output_schema pattern", max_instance_bytes: int = MAX_INSTANCE_BYTES,
) -> None:
    """:func:`validate_bounded` in a worker thread (the regex engine releases the GIL while it matches)."""
    bound = OUTPUT_SCHEMA_MATCH_SECONDS if seconds is None else seconds
    await run_interactive(
        validate_bounded, instance, schema,
        seconds=bound, label=label, max_instance_bytes=max_instance_bytes,
    )


__all__ = [
    "MAX_INSTANCE_BYTES", "MAX_INSTANCE_DEPTH", "OUTPUT_SCHEMA_MATCH_SECONDS",
    "ValidationTimeout", "validate_bounded", "validate_bounded_off_loop",
]
