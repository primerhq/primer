"""The OpenAPI document the server publishes: the routes it lists and the shapes it declares."""

from __future__ import annotations

import json

import httpx
import pytest

_CRUD_ENTITIES = (
    "llm_providers", "embedding_providers", "cross_encoder_providers", "toolsets", "agents", "graphs",
    "collections", "documents", "workspace_templates",
)
_ROUTERS = tuple(f"/v1/{name}" for name in _CRUD_ENTITIES) + (
    "/v1/health", "/v1/workers", "/v1/workspaces", "/v1/workspace_providers", "/v1/sessions",
    "/v1/internal_collections/config", "/v1/internal_collections/bootstrap",
)


@pytest.fixture(scope="module")
def document(shared_client: httpx.Client) -> dict:
    response = shared_client.get("/v1/openapi.json")
    assert response.status_code == 200, response.text
    return response.json()


def test_every_router_is_listed(document: dict) -> None:
    missing = [route for route in _ROUTERS if not any(path.startswith(route) for path in document["paths"])]
    assert not missing, (missing, sorted(document["paths"]))


@pytest.mark.parametrize("entity", _CRUD_ENTITIES)
def test_a_crud_entity_lists_its_operations(document: dict, entity: str) -> None:
    paths = document["paths"]
    assert {"get", "post"} <= set(paths[f"/v1/{entity}"])
    assert "post" in paths[f"/v1/{entity}/find"]
    # Some entities declare two parameterised paths for different verbs: take the one with the most.
    instance = max(
        (p for p in paths if p.startswith(f"/v1/{entity}/") and "{" in p and p.count("/") == 3),
        key=lambda p: len(paths[p]),
    )
    assert {"get", "put", "delete"} <= set(paths[instance]), (instance, list(paths[instance]))


def test_a_problem_schema_is_referenced_by_404_and_422_responses(document: dict) -> None:
    schemas = document["components"]["schemas"]
    problems = [
        name for name, schema in schemas.items()
        if {"type", "title", "status", "detail"} <= set(schema.get("properties", {}))
    ]
    assert problems, sorted(schemas)
    referenced = {
        code
        for methods in document["paths"].values()
        for operation in methods.values() if isinstance(operation, dict)
        for code, response in operation.get("responses", {}).items()
        if any(name in str(response) for name in problems)
    }
    assert {"404", "422"} <= referenced, referenced


@pytest.mark.parametrize(
    "name,fields",
    [("offsetpageresponse", {"offset", "length", "total"}), ("cursorpageresponse", {"next_cursor"})],
    ids=["offset", "cursor"],
)
def test_a_page_envelope_is_declared(document: dict, name: str, fields: set[str]) -> None:
    schemas = document["components"]["schemas"]
    assert any(
        name in schema_name.lower() and fields <= set(schema.get("properties", {}))
        for schema_name, schema in schemas.items()
    ), sorted(schemas)


def test_no_schema_is_left_unreferenced(document: dict) -> None:
    text = json.dumps(document)
    orphans = [n for n in document["components"]["schemas"] if f'#/components/schemas/{n}"' not in text]
    assert not orphans, sorted(orphans)


def test_two_reads_of_the_document_are_byte_identical(shared_client: httpx.Client) -> None:
    first, second = shared_client.get("/v1/openapi.json"), shared_client.get("/v1/openapi.json")
    assert first.status_code == second.status_code == 200, (first.text, second.text)
    assert first.content == second.content
