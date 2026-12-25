"""The internal collections routes while nothing is configured. No test here creates the server-wide config."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from tests._support.problem_answers import problem

_CONFIG = "/v1/internal_collections/config"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path,detail",
    [
        pytest.param("GET", _CONFIG, "PUT", id="read-config"),
        pytest.param("POST", "/v1/internal_collections/bootstrap", "PUT", id="bootstrap"),
        pytest.param("DELETE", _CONFIG, "nothing to delete", id="delete-config"),
        pytest.param("GET", "/v1/toolsets/_search/tools", "does not exist", id="retired-search-toolset"),
    ],
)
async def test_what_is_not_configured_is_not_found(
    client: httpx.AsyncClient, method: str, path: str, detail: str,
) -> None:
    body = problem(await client.request(method, path), 404, "/errors/not-found")
    assert detail in body["detail"], body


@pytest.mark.asyncio
async def test_two_deletes_at_once_are_both_not_found(client: httpx.AsyncClient) -> None:
    first, second = await asyncio.gather(client.delete(_CONFIG), client.delete(_CONFIG))

    problem(first, 404, "/errors/not-found")
    problem(second, 404, "/errors/not-found")
    problem(await client.get(_CONFIG), 404, "/errors/not-found")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,field",
    [
        pytest.param(
            {"embedding_provider_id": "x", "embedding_model": "", "search_provider_id": "x"}, "embedding_model",
            id="empty-model",
        ),
        pytest.param({"embedding_provider_id": "x", "embedding_model": "m"}, "search_provider_id", id="no-ssp"),
    ],
)
async def test_a_config_with_a_bad_field_is_refused_and_not_stored(
    client: httpx.AsyncClient, body: dict, field: str,
) -> None:
    refused = problem(await client.put(_CONFIG, json=body), 422, "/errors/validation-error")

    assert [error["loc"][-1] for error in refused["extensions"]["errors"]] == [field], refused
    problem(await client.get(_CONFIG), 404, "/errors/not-found")
