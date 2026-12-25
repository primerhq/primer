"""Predicate tree to SQLite SQL, the sibling of :mod:`primer.storage._predicate`: ``json_extract`` for fields, ``CAST``
for numbers, ``?`` binds and ``IN (?, ...)`` expanded inline.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel

from primer.model.except_ import BadRequestError
from primer.model.storage import (
    FieldRef,
    IdsOf,
    Op,
    OrderBy,
    Predicate,
    Value,
)
from primer.storage._predicate_common import (
    COMPARISON_OPS as _COMPARISON_OPS,
    LOGICAL_OPS as _LOGICAL_OPS,
    PRIMARY_KEY_COLUMN as _PRIMARY_KEY_COLUMN,
    field_annotation as _field_annotation,
    render_null_check as _render_null_check_common,
    render_order_by as _render_order_by_common,
    strip_optional as _strip_optional,
)
from primer.storage.secret_fields import refuse_secret_path as _refuse_secret_path


# ---------- Field-type resolution ----------------------------------------


def _sqlite_cast_for(field_type: Any) -> str | None:
    """Map a Python annotation to a SQLite CAST target, or None for TEXT."""
    field_type = _strip_optional(field_type)
    if field_type is bool:
        # SQLite stores bools as 1 and 0 and ``json_extract`` returns int, so no cast is needed.
        return None
    if field_type is int:
        return "INTEGER"
    if field_type is float:
        return "REAL"
    return None


# ---------- Field-expression renderer ------------------------------------


def _render_field_expr(model_class: type[BaseModel], path: str) -> str:
    """SQL expression that yields the field's value (no cast)."""
    if path == _PRIMARY_KEY_COLUMN:
        return _PRIMARY_KEY_COLUMN
    parts = path.split(".")
    if parts[0] not in model_class.model_fields:
        raise BadRequestError(
            f"field {path!r} is not declared on model {model_class.__name__!r}"
        )
    # The storage backstop for secrets: a predicate, order_by or cursor key is compared with the STORED (clear)
    # document, so a field that holds a secret is refused here for internal callers too.
    _refuse_secret_path(model_class, path)
    json_path = "$." + ".".join(parts)
    # Field names are identifiers, safe to inline; a quote is still escaped.
    json_path = json_path.replace("'", "''")
    return f"json_extract(data, '{json_path}')"


def _render_typed_field_expr(model_class: type[BaseModel], path: str) -> str:
    """Field expression with the appropriate CAST applied for ordering ops."""
    base = _render_field_expr(model_class, path)
    if path == _PRIMARY_KEY_COLUMN:
        return base
    cast = _sqlite_cast_for(_field_annotation(model_class, path))
    if cast is None:
        return base
    return f"CAST({base} AS {cast})"


# ---------- Translator ---------------------------------------------------


_TYPED_COMPARISON_OPS = {Op.GT, Op.LT, Op.GE, Op.LE}


class _SqlitePredicateTranslator:
    """Walks a :class:`Predicate` and emits SQLite SQL + bind params."""

    def __init__(self, model_class: type[BaseModel], tables: Callable[[type[BaseModel]], str] | None = None) -> None:
        self._model = model_class
        self._params: list[Any] = []
        # ``tables(model)``: the quoted table of a model an IN subquery reads; ``joined``: those models, for the caller to create first.
        self._tables = tables
        self.joined: list[type[BaseModel]] = []

    def translate(self, predicate: Predicate) -> tuple[str, list[Any]]:
        sql = self._render_predicate(predicate)
        return sql, self._params

    def append_param(self, value: Any) -> str:
        """Register a bind param; returns ``?``."""
        self._params.append(value)
        return "?"

    # ----- internals -----------------------------------------------------

    def _render_predicate(self, p: Predicate) -> str:
        if p.op in _LOGICAL_OPS:
            if not isinstance(p.left, Predicate) or not isinstance(p.right, Predicate):
                raise BadRequestError(
                    f"operator {p.op.value!r} requires Predicate operands on both sides"
                )
            return (
                f"({self._render_predicate(p.left)} "
                f"{_LOGICAL_OPS[p.op]} "
                f"{self._render_predicate(p.right)})"
            )
        if p.op == Op.IN:
            return self._render_in(p)
        if p.op == Op.CONTAINS:
            return self._render_contains(p)
        if p.op in (Op.IS_NULL, Op.IS_NOT_NULL):
            return self._render_null_check(p)
        if p.op == Op.ILIKE:
            return self._render_ilike(p)
        if p.op in _COMPARISON_OPS:
            return self._render_comparison(p)
        raise BadRequestError(f"unsupported operator {p.op.value!r}")

    def _render_ilike(self, p: Predicate) -> str:
        """``LIKE`` is case-sensitive here (``PRAGMA case_sensitive_like = ON``), so lower-case both sides to get
        ``ILIKE`` for ASCII; ``LOWER`` leaves the ``%``, ``_`` and ``\\`` metacharacters alone.
        """
        if isinstance(p.left, FieldRef):
            left_sql = _render_field_expr(self._model, p.left.name)
        elif isinstance(p.left, Value):
            left_sql = self.append_param(p.left.value)
        else:
            raise BadRequestError("ILIKE left side must be FieldRef or Value")
        if isinstance(p.right, FieldRef):
            right_sql = _render_field_expr(self._model, p.right.name)
        elif isinstance(p.right, Value):
            right_sql = self.append_param(p.right.value)
        else:
            raise BadRequestError("ILIKE right side must be FieldRef or Value")
        return f"(LOWER({left_sql}) LIKE LOWER({right_sql}) ESCAPE '\\')"

    def _render_null_check(self, p: Predicate) -> str:
        # ``json_extract`` yields NULL for a JSON null and for a missing path alike, as intended for an unset Optional.
        return _render_null_check_common(p, self._model, _render_field_expr)

    def _render_in(self, p: Predicate) -> str:
        if not isinstance(p.left, FieldRef):
            raise BadRequestError("IN requires a FieldRef on the left")
        if isinstance(p.right, IdsOf):
            return self._render_in_subquery(p.left.name, p.right)
        if not isinstance(p.right, Value) or not isinstance(p.right.value, list):
            raise BadRequestError("IN requires a Value with a list on the right")
        values = p.right.value
        if not values:
            return "FALSE"
        field_type = _field_annotation(self._model, p.left.name)
        cast = _sqlite_cast_for(field_type)
        if cast is None:
            left_sql = _render_field_expr(self._model, p.left.name)
        else:
            left_sql = f"CAST({_render_field_expr(self._model, p.left.name)} AS {cast})"
        placeholders = ", ".join(self.append_param(v) for v in values)
        return f"({left_sql} IN ({placeholders}))"

    def _render_in_subquery(self, field: str, ids: IdsOf) -> str:
        """``field IN (SELECT id FROM <model table> WHERE ...)``: no id is bound, so no bound-variable limit; its ``?``
        binds land in text order.
        """
        if self._tables is None:
            raise BadRequestError("an IN subquery needs the storage's table names")
        inner = _SqlitePredicateTranslator(ids.model, self._tables)
        inner._params = self._params
        where_sql = inner._render_predicate(ids.where) if ids.where is not None else "1=1"
        self.joined += [ids.model, *inner.joined]
        return f"({_render_field_expr(self._model, field)} IN (SELECT id FROM {self._tables(ids.model)} WHERE {where_sql}))"

    def _render_contains(self, p: Predicate) -> str:
        """Array membership via ``json_each`` (SQLite has no jsonb existence operator); a missing path matches
        nothing.
        """
        if not isinstance(p.left, FieldRef):
            raise BadRequestError("CONTAINS requires a FieldRef on the left")
        if not isinstance(p.right, Value) or isinstance(p.right.value, list):
            raise BadRequestError(
                "CONTAINS requires a scalar Value on the right"
            )
        parts = p.left.name.split(".")
        if parts[0] not in self._model.model_fields:
            raise BadRequestError(
                f"field {p.left.name!r} is not declared on model "
                f"{self._model.__name__!r}"
            )
        _refuse_secret_path(self._model, p.left.name)
        json_path = ("$." + ".".join(parts)).replace("'", "''")
        placeholder = self.append_param(p.right.value)
        return (
            f"(EXISTS (SELECT 1 FROM json_each(data, '{json_path}') "
            f"WHERE value = {placeholder}))"
        )

    def _render_comparison(self, p: Predicate) -> str:
        sql_op = _COMPARISON_OPS[p.op]
        if isinstance(p.left, FieldRef) and p.op in _TYPED_COMPARISON_OPS:
            left_sql = _render_typed_field_expr(self._model, p.left.name)
        elif isinstance(p.left, FieldRef):
            left_sql = _render_field_expr(self._model, p.left.name)
        elif isinstance(p.left, Value):
            left_sql = self.append_param(p.left.value)
        else:
            raise BadRequestError(
                "comparison left side must be FieldRef or Value"
            )
        if isinstance(p.right, FieldRef):
            right_sql = _render_field_expr(self._model, p.right.name)
        elif isinstance(p.right, Value):
            right_sql = self.append_param(p.right.value)
        else:
            raise BadRequestError(
                "comparison right side must be FieldRef or Value"
            )
        return f"({left_sql} {sql_op} {right_sql})"


# ---------- Order-by renderer --------------------------------------------


def render_order_by_sqlite(
    model_class: type[BaseModel],
    order_by: list[OrderBy] | None,
) -> str:
    """The ``ORDER BY`` clause. ``id`` is always appended so cursor seeks are deterministic, and NULLs sort LAST as on
    Postgres, so keyset pagination holds across NULLs.
    """
    return _render_order_by_common(model_class, order_by, _order_key_terms)


def _order_key_terms(model_class: type[BaseModel], ob: OrderBy) -> list[str]:
    """Sort terms for one key: numbers are cast, and non-id keys lead with ``(<field> IS NULL) ASC`` so NULLs come last
    in both directions.
    """
    annotation = _field_annotation(model_class, ob.field)
    cast = _sqlite_cast_for(annotation)
    if ob.field == _PRIMARY_KEY_COLUMN or cast is None:
        expr = _render_field_expr(model_class, ob.field)
    else:
        expr = f"CAST({_render_field_expr(model_class, ob.field)} AS {cast})"
    direction = "ASC" if ob.direction == "asc" else "DESC"
    terms: list[str] = []
    if ob.field != _PRIMARY_KEY_COLUMN:
        null_expr = _render_field_expr(model_class, ob.field)
        terms.append(f"({null_expr} IS NULL) ASC")
    terms.append(f"{expr} {direction}")
    return terms


__all__ = [
    "_PRIMARY_KEY_COLUMN",
    "_SqlitePredicateTranslator",
    "_render_field_expr",
    "_render_typed_field_expr",
    "render_order_by_sqlite",
]
