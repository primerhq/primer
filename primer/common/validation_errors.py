"""A pydantic validation error without the INPUT: it can hold secrets, and the text reaches responses and logs."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def without_input(errors: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """``errors`` (``ValidationError.errors()``, ``RequestValidationError.errors()``) with the ``input`` of each dropped; ``type``, ``loc``, ``msg``, ``ctx`` and ``url`` stay.
    The argument is not modified."""
    return [{key: value for key, value in error.items() if key != "input"} for error in errors]


__all__ = ["without_input"]
