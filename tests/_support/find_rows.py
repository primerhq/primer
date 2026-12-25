"""What the find tables need beyond ``session_rows``: bare operands, ``or``, LIKE on the id and an offset page."""

from __future__ import annotations

from tests._support.session_rows import compare


def field(name: str) -> dict:
    return {"kind": "field", "name": name}


def value(literal: object) -> dict:
    return {"kind": "value", "value": literal}


def pred(op: object, left: dict, right: dict) -> dict:
    return {"kind": "predicate", "op": op, "left": left, "right": right}


def or_(left: dict, right: dict) -> dict:
    return pred("or", left, right)


def like(pattern: object) -> dict:
    return compare("~=", "id", pattern)


def offset_page(length: int = 50) -> dict:
    return {"kind": "offset", "offset": 0, "length": length}
