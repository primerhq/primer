"""``Q[ModelT]``, a predicate builder that checks every field name against the model.

Field names are interpolated into SQL (values are bound), so a caller of ``Q`` cannot inject one. A dotted JSONB path
needs a model field first and plain identifiers after it.

Usage: ``Q(WorkspaceSession).where("workspace_id", wid).where("status", "active").build()``.
"""

from __future__ import annotations

import re
from typing import Any
from collections.abc import Sequence

from pydantic import BaseModel

from primer.model.storage import FieldRef, Op, Predicate, Value

# Regex for safe JSONB path segments (Python identifier characters only).
_SAFE_SEGMENT: re.Pattern[str] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class Q[ModelT: BaseModel]:
    """Type-safe predicate builder: an unknown field fails at ``where`` time, not at SQL time, and values are bound."""

    def __init__(self, model_cls: type[ModelT]) -> None:
        self._model_cls = model_cls
        self._fields: frozenset[str] = frozenset(model_cls.model_fields)
        self._predicates: list[Predicate] = []

    def _check_field(self, field: str) -> None:
        """Check a field or dotted path: ``KeyError`` for an unknown top field, ``ValueError`` for an unsafe later
        segment.
        """
        parts = field.split(".")
        top = parts[0]
        if top not in self._fields:
            raise KeyError(
                f"unknown field {top!r} on {self._model_cls.__name__}; "
                f"known: {sorted(self._fields)}"
            )
        for segment in parts[1:]:
            if not _SAFE_SEGMENT.fullmatch(segment):
                raise ValueError(
                    f"dotted path segment {segment!r} in field {field!r} "
                    "contains characters outside [A-Za-z_][A-Za-z0-9_]*; "
                    "this is rejected to prevent JSONB-key injection"
                )

    def where(self, field: str, value: Any, op: Op = Op.EQ) -> "Q[ModelT]":
        """Add ``field <op> value``; the field is checked and ``op`` defaults to ``EQ``."""
        self._check_field(field)
        self._predicates.append(
            Predicate(left=FieldRef(name=field), op=op, right=Value(value=value))
        )
        return self

    def where_in(self, field: str, values: Sequence[Any]) -> "Q[ModelT]":
        """Add an ``IN`` predicate (field value is one of *values*)."""
        self._check_field(field)
        self._predicates.append(
            Predicate(
                left=FieldRef(name=field),
                op=Op.IN,
                right=Value(value=list(values)),
            )
        )
        return self

    def where_null(self, field: str) -> "Q[ModelT]":
        """Add ``IS NULL``: ``= NULL`` is always UNKNOWN in SQL. The ``Value(None)`` right operand is a placeholder."""
        self._check_field(field)
        self._predicates.append(
            Predicate(left=FieldRef(name=field), op=Op.IS_NULL, right=Value(value=None))
        )
        return self

    def where_not_null(self, field: str) -> "Q[ModelT]":
        """Add ``IS NOT NULL``: ``!= NULL`` is always UNKNOWN in SQL."""
        self._check_field(field)
        self._predicates.append(
            Predicate(
                left=FieldRef(name=field), op=Op.IS_NOT_NULL, right=Value(value=None)
            )
        )
        return self

    def where_op(self, field: str, op: Op, value: Any) -> "Q[ModelT]":
        """Add a predicate with an explicit operator (``LT``, ``LIKE``, ...), checked like :meth:`where`."""
        self._check_field(field)
        self._predicates.append(
            Predicate(left=FieldRef(name=field), op=op, right=Value(value=value))
        )
        return self

    @classmethod
    def or_(cls, *qs: "Q[ModelT]") -> "Q[ModelT]":
        """OR two or more ``Q``s of the same ``model_cls`` into a left-leaning tree; a mismatch raises ``TypeError``."""
        if len(qs) < 2:
            raise ValueError("Q.or_() requires at least two Q instances")
        model_cls = qs[0]._model_cls
        for q in qs[1:]:
            if q._model_cls is not model_cls:
                raise TypeError(
                    f"Q.or_() received Q instances with different model classes: "
                    f"{model_cls.__name__!r} vs {q._model_cls.__name__!r}"
                )
        # Build a synthetic Q that holds the combined OR predicate.
        combined: Q[ModelT] = cls.__new__(cls)
        combined._model_cls = model_cls
        combined._fields = frozenset(model_cls.model_fields)
        # Fold left-to-right into an OR tree.
        result: Predicate = qs[0].build()
        for q in qs[1:]:
            result = Predicate(left=result, op=Op.OR, right=q.build())
        combined._predicates = [result]
        return combined

    def build(self) -> Predicate:
        """The one predicate, or a left-leaning AND tree of them; ``ValueError`` when there is no ``where``."""
        if not self._predicates:
            raise ValueError(
                "Q.build() called on an empty Q; "
                "add at least one where() / where_in() / where_null() / where_not_null() call"
            )
        if len(self._predicates) == 1:
            return self._predicates[0]
        result = self._predicates[0]
        for p in self._predicates[1:]:
            result = Predicate(left=result, op=Op.AND, right=p)
        return result
