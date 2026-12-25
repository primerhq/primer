"""The reranker provider routes: what ``/models`` answers, before and after a replace, and for an unknown id."""

from __future__ import annotations

import httpx
import pytest

from tests._support.problem_answers import problem
from tests._support.smk import smk

_BGE = "BAAI/bge-reranker-v2-m3"
_MARCO = "cross-encoder/ms-marco-MiniLM-L-6-v2"


def _provider(entity_id: str, models: list[str], concurrency: int) -> dict:
    return {
        "id": entity_id, "provider": "huggingface", "models": [{"name": name} for name in models],
        "config": {"token": None}, "limits": {"max_concurrency": concurrency},
    }


@smk("SMK-PRV-05")
@pytest.mark.asyncio
async def test_models_lists_the_stored_names_and_follows_a_replace(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    entity_id = f"ce-put-{unique_suffix}"
    url = f"/v1/cross_encoder_providers/{entity_id}"
    created = await client.post("/v1/cross_encoder_providers", json=_provider(entity_id, [_BGE], 1))
    assert created.status_code == 201, created.text
    try:
        before = await client.get(f"{url}/models")
        assert before.status_code == 200 and before.json()["models"] == [_BGE], before.text

        replaced = await client.put(url, json=_provider(entity_id, [_BGE, _MARCO], 2))
        assert replaced.status_code == 200, replaced.text
        assert (await client.post(f"{url}/invalidate")).status_code == 204

        after = await client.get(f"{url}/models")
        assert after.status_code == 200, after.text
        assert sorted(after.json()["models"]) == sorted([_BGE, _MARCO])
    finally:
        await client.delete(url)


@pytest.mark.asyncio
async def test_an_unknown_provider_can_be_invalidated_but_has_no_models(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    url = f"/v1/cross_encoder_providers/missing-ce-{unique_suffix}"

    dropped = await client.post(f"{url}/invalidate")

    assert (dropped.status_code, dropped.content) == (204, b""), dropped.text
    problem(await client.get(f"{url}/models"), 404, "/errors/not-found")
