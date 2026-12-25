"""Opaque cursor encode and decode for every backend; each backend builds its own keyset-seek ``WHERE``."""

from __future__ import annotations

import base64
import datetime
import json
from typing import Any

from pydantic import BaseModel

from primer.model.common import Identifiable
from primer.model.except_ import BadRequestError
from primer.model.storage import OrderBy
from primer.storage._predicate_common import (
    field_annotation as _field_annotation,
    strip_optional as _strip_optional,
)


def _encode_cursor_for(
    entity: Identifiable,
    order_by: list[OrderBy] | None,
) -> str:
    """The cursor that seeks past ``entity``: every ``order_by`` value plus the id, as opaque base64 JSON.

    Only SERVED (JSON-mode) values go in, since a client can decode it. A field whose served form differs from the
    stored one (a secret) is refused as a sort key, so it never reaches a cursor.
    """
    keys: list[dict[str, Any]] = []
    dumped = entity.model_dump(mode="json")
    for ob in order_by or []:
        if ob.field == "id":
            value: Any = dumped.get("id")
        else:
            value = _resolve_dotted(dumped, ob.field)
        keys.append(
            {
                "field": ob.field,
                "value": value,
                "direction": ob.direction,
                # Both backends order by ``(field IS NULL, field, id)``, so the seek compares this flag ahead of the
                # value.
                "is_null": value is None,
            }
        )
    keys.append(
        {"field": "id", "value": dumped["id"], "direction": "asc", "is_null": False}
    )
    payload = json.dumps({"keys": keys}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("utf-8")).rstrip(b"=").decode("ascii")


def _decode_cursor(cursor: str) -> dict[str, Any]:
    """Inverse of :func:`_encode_cursor_for`. Raises on malformed input."""
    try:
        padding = "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(cursor + padding)
        return json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise BadRequestError(f"malformed cursor: {exc}", cause=exc) from exc


_KEY_FIELDS = {"field", "value", "direction", "is_null"}
_NOT_THIS_REQUEST = (
    "cursor does not belong to this request: pass the next_cursor of the previous page, with the same order_by"
)


def _is_seek_value(value: Any, is_null: Any) -> bool:
    if not isinstance(is_null, bool) or is_null != (value is None):
        return False
    return value is None or isinstance(value, (str, int, float))   # bool is an int


def _value_matches_field(model: type[BaseModel], field: str, value: Any) -> bool:
    """Whether ``value`` has the type the backend binds for ``field``; asyncpg answers a mismatch with a server error.

    A declared string type takes a string; a key with no declared scalar type (a dotted path, a union) takes any JSON
    scalar. ``id`` keys are checked by the caller.
    """
    if value is None:
        return True   # a NULL seek key (NULLS LAST); no typed bind
    declared = _strip_optional(_field_annotation(model, field))
    if declared is bool:
        return isinstance(value, bool)
    if declared is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if declared is float:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if isinstance(declared, type) and issubclass(declared, (str, datetime.date, datetime.time)):
        return isinstance(value, str)
    return True   # no declared scalar type to check against


def _decode_cursor_for(
    cursor: str, order_by: list[OrderBy] | None, model: type[BaseModel],
) -> dict[str, Any]:
    """Decode ``cursor`` and accept it only if THIS request could have issued it.

    Its keys must be exactly those :func:`_encode_cursor_for` emits for this ``order_by`` (fields, order, directions,
    then ``id``), each a JSON scalar of the field's type, a string for ``id``; else :class:`BadRequestError`. The keys
    are compared with the STORED document, so a key the client chose would search fields it may not read.
    """
    state = _decode_cursor(cursor)
    expected = [(ob.field, ob.direction) for ob in order_by or []] + [("id", "asc")]
    keys = state.get("keys") if isinstance(state, dict) else None
    if not isinstance(keys, list) or len(keys) != len(expected) or set(state) != {"keys"}:
        raise BadRequestError(_NOT_THIS_REQUEST)
    for key, (field, direction) in zip(keys, expected, strict=True):
        if (
            not isinstance(key, dict)
            or set(key) != _KEY_FIELDS
            or key["field"] != field
            or key["direction"] != direction
            or not _is_seek_value(key["value"], key["is_null"])
            or not (
                # Every id key (the tiebreaker, and an explicit ``id`` sort key)
                # compares against the text id column: a string only.
                isinstance(key["value"], str)
                if field == "id"
                else _value_matches_field(model, field, key["value"])
            )
        ):
            raise BadRequestError(_NOT_THIS_REQUEST)
    return state


def _resolve_dotted(d: dict[str, Any], path: str) -> Any:
    """Walk a dotted path through a dumped model dict."""
    cur: Any = d
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


__all__ = ["_decode_cursor", "_decode_cursor_for", "_encode_cursor_for", "_resolve_dotted"]
