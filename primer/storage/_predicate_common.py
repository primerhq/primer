"""What the two predicate translators share word for word; the parts that differ stay in each. Their parity is pinned by
the parametrised predicate contract test.
"""

from __future__ import annotations

import types
from collections.abc import Callable
from typing import Any, Union, get_args, get_origin

from pydantic import BaseModel

from primer.model.except_ import BadRequestError
from primer.model.storage import FieldRef, Op, OrderBy, Predicate


# ``id`` is hoisted out of the document into its own primary key column.
PRIMARY_KEY_COLUMN = "id"


# ---------- Field-type resolution -----------------------------------------


def strip_optional(tp: Any) -> Any:
    """Unwrap ``T | None`` or ``Optional[T]`` to ``T``."""
    origin = get_origin(tp)
    if origin is Union or origin is types.UnionType:
        args = [a for a in get_args(tp) if a is not type(None)]
        if len(args) == 1:
            return args[0]
    return tp


def field_annotation(model_class: type[BaseModel], path: str) -> Any:
    """The annotation of a (possibly dotted) field; a dotted path resolves to ``Any``, so it is not cast."""
    parts = path.split(".")
    if len(parts) > 1:
        return Any
    field = model_class.model_fields.get(parts[0])
    if field is None:
        raise BadRequestError(
            f"field {path!r} is not declared on model {model_class.__name__!r}"
        )
    return field.annotation


# ---------- Operator maps --------------------------------------------------


# Comparison operator -> SQL keyword. Identical in both dialects.
COMPARISON_OPS: dict[Op, str] = {
    Op.EQ: "=",
    Op.NE: "!=",
    Op.LIKE: "LIKE",
    Op.GT: ">",
    Op.LT: "<",
    Op.GE: ">=",
    Op.LE: "<=",
}

# Logical operator -> SQL keyword. Identical in both dialects.
LOGICAL_OPS: dict[Op, str] = {
    Op.AND: "AND",
    Op.OR: "OR",
}


# ---------- Shared renderers ----------------------------------------------


def render_null_check(
    p: Predicate,
    model_class: type[BaseModel],
    render_field_expr: Callable[[type[BaseModel], str], str],
) -> str:
    """``IS NULL`` or ``IS NOT NULL`` on a field, through the dialect's renderer; the right operand is a placeholder."""
    if not isinstance(p.left, FieldRef):
        raise BadRequestError(
            f"operator {p.op.value!r} requires a FieldRef on the left"
        )
    left_sql = render_field_expr(model_class, p.left.name)
    keyword = "IS NULL" if p.op == Op.IS_NULL else "IS NOT NULL"
    return f"({left_sql} {keyword})"


def render_order_by(
    model_class: type[BaseModel],
    order_by: list[OrderBy] | None,
    render_key: Callable[[type[BaseModel], OrderBy], list[str]],
) -> str:
    """Assemble ``ORDER BY`` from each key's dialect terms, with ``id ASC`` appended unless already ordered by it."""
    parts: list[str] = []
    seen_id = False
    for ob in order_by or []:
        if ob.field == PRIMARY_KEY_COLUMN:
            seen_id = True
        parts.extend(render_key(model_class, ob))
    if not seen_id:
        parts.append(f"{PRIMARY_KEY_COLUMN} ASC")
    return "ORDER BY " + ", ".join(parts)


__all__ = [
    "COMPARISON_OPS",
    "LOGICAL_OPS",
    "PRIMARY_KEY_COLUMN",
    "field_annotation",
    "render_null_check",
    "render_order_by",
    "strip_optional",
]
