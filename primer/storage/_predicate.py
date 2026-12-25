"""Predicate tree and ``OrderBy`` to parametrised Postgres SQL, for :mod:`primer.storage.postgres`.

Fields resolve through the model, so numeric and boolean fields are cast (``->>`` yields text), in predicates and in
sort keys alike.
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


# ---------- Field-type resolution -----------------------------------------


def _sql_cast_for(field_type: Any) -> str | None:
    """The cast for a Python type, or ``None`` to compare as text (str, dotted paths into ``meta``, and the ``id``
    column).
    """
    field_type = _strip_optional(field_type)
    if field_type is bool:
        # Check bool BEFORE int -- bool is a subclass of int in Python.
        return "boolean"
    if field_type is int:
        return "bigint"
    if field_type is float:
        return "double precision"
    return None


# ---------- Field expression renderer -------------------------------------


def _quote_jsonb_key(key: str) -> str:
    """Quote a JSONB path key for inline SQL. Keys are model field names; an embedded quote is still escaped."""
    escaped = key.replace("'", "''")
    return f"'{escaped}'"


def _render_field_expr(model_class: type[BaseModel], path: str) -> str:
    """SQL for the field's value as text: ``id`` is the column, ``"meta.author"`` is ``data->'meta'->>'author'``."""
    if path == _PRIMARY_KEY_COLUMN:
        return _PRIMARY_KEY_COLUMN

    parts = path.split(".")
    # Validate top-level field exists; nested paths reach into JSONB freely.
    if parts[0] not in model_class.model_fields:
        raise BadRequestError(
            f"field {path!r} is not declared on model {model_class.__name__!r}"
        )
    # The storage backstop for secrets: a predicate, order_by or cursor key is compared with the STORED (clear)
    # document, so a field that holds a secret is refused here for internal callers too.
    _refuse_secret_path(model_class, path)
    expr = "data"
    for inner in parts[:-1]:
        expr += f"->{_quote_jsonb_key(inner)}"
    expr += f"->>{_quote_jsonb_key(parts[-1])}"
    return expr


def _render_jsonb_field_expr(model_class: type[BaseModel], path: str) -> str:
    """Like :func:`_render_field_expr` but the last hop is ``->`` (jsonb), so ``CONTAINS`` can apply to it."""
    if path == _PRIMARY_KEY_COLUMN:
        raise BadRequestError("CONTAINS is not supported on the primary key")
    parts = path.split(".")
    if parts[0] not in model_class.model_fields:
        raise BadRequestError(
            f"field {path!r} is not declared on model {model_class.__name__!r}"
        )
    _refuse_secret_path(model_class, path)
    expr = "data"
    for inner in parts[:-1]:
        expr += f"->{_quote_jsonb_key(inner)}"
    expr += f"->{_quote_jsonb_key(parts[-1])}"
    return expr


def _render_typed_field_expr(
    model_class: type[BaseModel], path: str
) -> str:
    """The field expression with its cast, for the comparisons where the type matters."""
    base = _render_field_expr(model_class, path)
    if path == _PRIMARY_KEY_COLUMN:
        return base
    cast = _sql_cast_for(_field_annotation(model_class, path))
    if cast is None:
        return base
    return f"({base})::{cast}"


# ---------- Predicate translator ------------------------------------------


# ``->>`` yields text, and asyncpg rejects a bool, int or float bound where it inferred text, so EQ and NE need the cast
# too. LIKE stays text: a cast there would error.
_TYPED_COMPARISON_OPS = {Op.EQ, Op.NE, Op.GT, Op.LT, Op.GE, Op.LE}


class _PredicateTranslator:
    """Walks a predicate tree and emits SQL plus ``$N`` bind params; one instance per query."""

    def __init__(self, model_class: type[BaseModel], tables: Callable[[type[BaseModel]], str] | None = None) -> None:
        self._model = model_class
        self._params: list[Any] = []
        # ``tables(model)``: the quoted table of a model an IN subquery reads; ``joined``: those models, for the caller to create first.
        self._tables = tables
        self.joined: list[type[BaseModel]] = []

    def translate(self, predicate: Predicate) -> tuple[str, list[Any]]:
        """Compile the tree to ``(sql, params)``: a parenthesised expression and the positional binds for ``$1..$N``."""
        sql = self._render_predicate(predicate)
        return sql, self._params

    def append_param(self, value: Any) -> str:
        """Register a bind and return its ``$N`` placeholder; the caller adds cursor seeks and LIMIT this way."""
        self._params.append(value)
        return f"${len(self._params)}"

    # ---------- internals -------------------------------------------------

    def _render(self, node: Predicate | FieldRef | Value) -> str:
        if isinstance(node, Predicate):
            return self._render_predicate(node)
        if isinstance(node, FieldRef):
            return _render_field_expr(self._model, node.name)
        if isinstance(node, Value):
            return self.append_param(node.value)
        raise BadRequestError(f"unknown predicate operand type {type(node).__name__!r}")

    def _render_predicate(self, p: Predicate) -> str:
        if p.op in _LOGICAL_OPS:
            if not isinstance(p.left, Predicate) or not isinstance(p.right, Predicate):
                raise BadRequestError(
                    f"operator {p.op.value!r} requires Predicate operands on both sides"
                )
            left_sql = self._render_predicate(p.left)
            right_sql = self._render_predicate(p.right)
            return f"({left_sql} {_LOGICAL_OPS[p.op]} {right_sql})"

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
        """Native ``ILIKE`` with ``ESCAPE '\\'``, so ``?q=`` search can escape ``%`` and ``_``; compares as text."""
        if isinstance(p.left, FieldRef):
            left_sql = _render_field_expr(self._model, p.left.name)
        elif isinstance(p.left, Value):
            left_sql = self._render(p.left)
        else:
            raise BadRequestError("ILIKE left side must be FieldRef or Value")
        right_sql = self._render(p.right)
        return f"({left_sql} ILIKE {right_sql} ESCAPE '\\')"

    def _render_null_check(self, p: Predicate) -> str:
        # Shared boilerplate (see _predicate_common.render_null_check); the
        # only dialect input is this backend's field-expression renderer.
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
            # Empty IN list is always false in standard SQL semantics.
            return "FALSE"

        # Cast the array to match the field's expected scalar type so
        # the planner can use a B-tree / GIN index where one exists.
        field_type = _field_annotation(self._model, p.left.name)
        scalar_cast = _sql_cast_for(field_type) or "text"
        # Choose left-side expression with matching cast.
        if scalar_cast == "text":
            left_sql = _render_field_expr(self._model, p.left.name)
        else:
            left_sql = f"({_render_field_expr(self._model, p.left.name)})::{scalar_cast}"
        placeholder = self.append_param(values)
        return f"({left_sql} = ANY({placeholder}::{scalar_cast}[]))"

    def _render_in_subquery(self, field: str, ids: IdsOf) -> str:
        """``field IN (SELECT id FROM <model table> WHERE ...)``: the id set stays in the database; its binds continue
        ``$N``.
        """
        if self._tables is None:
            raise BadRequestError("an IN subquery needs the storage's table names")
        inner = _PredicateTranslator(ids.model, self._tables)
        inner._params = self._params
        where_sql = inner._render_predicate(ids.where) if ids.where is not None else "TRUE"
        self.joined += [ids.model, *inner.joined]
        return f"({_render_field_expr(self._model, field)} IN (SELECT id FROM {self._tables(ids.model)} WHERE {where_sql}))"

    def _render_contains(self, p: Predicate) -> str:
        """JSON-array membership, ``data->'field' ? $n`` (asyncpg uses ``$n``, so the literal ``?`` is unambiguous)."""
        if not isinstance(p.left, FieldRef):
            raise BadRequestError("CONTAINS requires a FieldRef on the left")
        if not isinstance(p.right, Value) or isinstance(p.right.value, list):
            raise BadRequestError(
                "CONTAINS requires a scalar Value on the right"
            )
        left_sql = _render_jsonb_field_expr(self._model, p.left.name)
        placeholder = self.append_param(p.right.value)
        return f"({left_sql} ? {placeholder})"

    def _render_comparison(self, p: Predicate) -> str:
        sql_op = _COMPARISON_OPS[p.op]

        if isinstance(p.left, FieldRef) and p.op in _TYPED_COMPARISON_OPS:
            left_sql = _render_typed_field_expr(self._model, p.left.name)
        elif isinstance(p.left, FieldRef):
            left_sql = _render_field_expr(self._model, p.left.name)
        else:
            left_sql = self._render(p.left)

        right_sql = self._render(p.right)
        return f"({left_sql} {sql_op} {right_sql})"


# ---------- Order-by translator -------------------------------------------


def render_order_by(
    model_class: type[BaseModel],
    order_by: list[OrderBy] | None,
) -> str:
    """The full ``ORDER BY`` clause. ``id`` is always appended so cursor seeks are deterministic, and other keys sort
    ``NULLS LAST`` as on SQLite, so keyset pagination holds across NULLs.
    """
    return _render_order_by_common(model_class, order_by, _order_key_terms)


def _order_key_terms(model_class: type[BaseModel], ob: OrderBy) -> list[str]:
    """Sort terms for one key: numeric fields are cast, and non-id keys carry ``NULLS LAST``."""
    # Use the typed expression so numeric fields sort numerically.
    annotation = _field_annotation(model_class, ob.field)
    cast = _sql_cast_for(annotation)
    if ob.field == _PRIMARY_KEY_COLUMN or cast is None:
        expr = _render_field_expr(model_class, ob.field)
    else:
        expr = f"({_render_field_expr(model_class, ob.field)})::{cast}"
    direction = "ASC" if ob.direction == "asc" else "DESC"
    if ob.field == _PRIMARY_KEY_COLUMN:
        return [f"{expr} {direction}"]
    return [f"{expr} {direction} NULLS LAST"]
