"""The find requests the server refuses, each with its status and error type."""

from __future__ import annotations

import httpx
import pytest

from tests._support.e2e_bodies import toolset_body
from tests._support.find_rows import field, like, offset_page, pred, value
from tests._support.session_rows import all_of, compare, eq

TOOLSETS = "/v1/toolsets/find"
PROVIDERS = "/v1/llm_providers/find"
SESSIONS = "/v1/sessions/find"

BAD = "/errors/bad-request"
INVALID = "/errors/validation-error"
# A literal of the wrong type for the column reaches the database driver, which refuses it.
DRIVER = "/errors/provider-server-error"

# Sent as bytes: the client will not serialise NaN, the server parses it.
NAN = (
    b'{"predicate":{"kind":"predicate","op":">=","left":{"kind":"field","name":"id"},'
    b'"right":{"kind":"value","value":NaN}},"page":{"kind":"offset","offset":0,"length":10}}'
)


def _body(predicate: dict, **extra: object) -> dict:
    return {"predicate": predicate, "page": offset_page(10), **extra}


def _order(*keys: str) -> list[dict]:
    return [{"field": key, "direction": "asc"} for key in keys]


ANY_ROW = eq("id", "x")

# (id, path, body, status, error type, words the detail or the error list holds)
REFUSALS = [
    ("unknown-field", TOOLSETS, _body(eq("nope_xyz_field", "a")), 400, BAD, "nope_xyz_field"),
    ("undeclared-field-eq-null", TOOLSETS, _body(eq("description", None)), 400, BAD, "description"),
    ("undeclared-field-ne-null", TOOLSETS, _body(compare("!=", "description", None)), 400, BAD,
     "description"),
    ("list-item-field", PROVIDERS, _body(all_of(ANY_ROW, compare("~=", "models.name", "%foo%"))), 400, BAD,
     "models.name"),
    ("doubled-dot-in-a-path", SESSIONS, _body(eq("meta..tag", "a")), 400, BAD, "meta..tag"),
    ("order-by-unknown-field", TOOLSETS, _body(like("x%"), order_by=_order("nonexistent_field")), 400, BAD,
     "nonexistent_field"),
    ("order-by-list-item", PROVIDERS, _body(like("x%"), order_by=_order("models.0.name")), 400, BAD, "models.0.name"),
    ("order-by-second-key-unknown", TOOLSETS, _body(like("x%"), order_by=_order("id", "created_at")), 400, BAD,
     "created_at"),
    ("and-with-a-literal-operand", TOOLSETS, _body(all_of(value(True), ANY_ROW)), 400, BAD, "Predicate operands"),
    ("or-with-a-literal-operand", TOOLSETS, _body(pred("or", value("foo"), ANY_ROW)), 400, BAD, "Predicate operands"),
    ("not-a-predicate", TOOLSETS, _body({"this is": "not a valid predicate tree"}), 422, INVALID, ""),
    ("empty-body", TOOLSETS, {}, 422, INVALID, "page"),
    ("no-page", SESSIONS, {"predicate": ANY_ROW}, 422, INVALID, "page"),
    ("operand-without-kind", TOOLSETS, _body(all_of(ANY_ROW, {"name": "id"})), 422, INVALID, ""),
    ("field-without-name", TOOLSETS, _body(pred("=", {"kind": "field"}, value("x"))), 422, INVALID, ""),
    ("empty-field-name", TOOLSETS, _body(eq("", "a")), 422, INVALID, ""),
    ("op-is-the-enum-name", TOOLSETS, _body(compare("LIKE", "id", "ts-%")), 422, INVALID, ""),
    ("op-not", TOOLSETS, _body(compare("not", "id", "a")), 422, INVALID, ""),
    ("op-double-equals", TOOLSETS, _body(compare("==", "id", "a")), 422, INVALID, ""),
    ("op-empty", TOOLSETS, _body(compare("", "id", "a")), 422, INVALID, ""),
    ("op-number", TOOLSETS, _body(pred(42, field("id"), value("x"))), 422, INVALID, ""),
    ("literal-is-an-object", PROVIDERS, _body(eq("config", {"api_key": "sk-test"})), 422, INVALID, ""),
    ("secret-field-eq-null", TOOLSETS, _body(eq("config", None)), 422, INVALID, "holds a secret"),
    ("secret-path-ne-null", TOOLSETS, _body(compare("!=", "config.meta.score", None)), 422, INVALID,
     "holds a secret"),
    ("secret-path-in", TOOLSETS, _body(compare("in", "config.meta.score", [1, "two", None])), 422, INVALID,
     "holds a secret"),
    ("secret-path-four-levels", TOOLSETS, _body(eq("config.a.b.c.d", "a")), 422, INVALID, "holds a secret"),
    ("id-against-an-int", TOOLSETS, _body(eq("id", 42)), 502, DRIVER, ""),
    ("id-against-past-int64", TOOLSETS, _body(eq("id", 2**63)), 502, DRIVER, ""),
    ("id-against-a-float", TOOLSETS, _body(eq("id", 3.14)), 502, DRIVER, ""),
    ("id-against-a-bool", TOOLSETS, _body(eq("id", True)), 502, DRIVER, ""),
    ("id-less-than-an-int", TOOLSETS, _body(compare("<", "id", 42)), 502, DRIVER, ""),
    ("id-against-nan", TOOLSETS, NAN, 502, DRIVER, ""),
    ("id-in-a-mixed-list", TOOLSETS, _body(compare("in", "id", [1, "two", None])), 502, DRIVER, ""),
    ("json-path-against-an-int", SESSIONS,
     _body(all_of(eq("workspace_id", "ws-none"), compare(">", "metadata.score", 0))), 502, DRIVER, ""),
    # Not a find: an id with a percent sign cannot be made, so no row can hold one.
    ("create-id-with-percent", "/v1/toolsets", toolset_body("ft-refused-%pct%"), 422, INVALID, ""),
]


@pytest.mark.parametrize(
    "path, body, status, error, words", [row[1:] for row in REFUSALS], ids=[row[0] for row in REFUSALS],
)
async def test_the_request_is_refused(
    client: httpx.AsyncClient, path: str, body: dict | bytes, status: int, error: str, words: str,
) -> None:
    if isinstance(body, bytes):
        r = await client.post(path, content=body, headers={"Content-Type": "application/json"})
    else:
        r = await client.post(path, json=body)
    assert r.status_code == status, r.text
    envelope = r.json()
    assert (envelope["type"], envelope["status"]) == (error, status), envelope
    assert envelope["title"] and envelope["detail"], envelope
    assert words in f"{envelope['detail']} {envelope.get('extensions', {}).get('errors', '')}", envelope
