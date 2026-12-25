"""``GET /v1/<kind>/{id}/models`` answers from the stored rows, never from the upstream."""

from __future__ import annotations

import httpx
import pytest

from tests._support.smk import smk

_EMBEDDERS = ["sentence-transformers/all-MiniLM-L6-v2", "sentence-transformers/all-mpnet-base-v2"]


@smk("SMK-PRV-02", status="partial")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "profiles,served",
    [
        pytest.param([], [], id="no-profile"),
        pytest.param(["only-model"], ["only-model"], id="one"),
        pytest.param(["configured-1", "configured-2"], ["configured-1", "configured-2"], id="two"),
        pytest.param(["one-model", "one-model"], ["one-model"], id="two-profiles-of-one-model"),
    ],
)
async def test_an_llm_provider_serves_the_model_names_of_its_profiles(
    client: httpx.AsyncClient, unique_suffix: str, profiles: list[str], served: list[str],
) -> None:
    provider_id = f"llm-{unique_suffix}"
    # Nothing listens on port 1: a 200 shows that the route does not ask the upstream.
    made = await client.post("/v1/llm_providers", json={
        "id": provider_id, "provider": "openresponses", "limits": {"max_concurrency": 1},
        "config": {"url": "http://127.0.0.1:1", "api_key": "sk-not-used", "flavor": "other"},
    })
    assert made.status_code == 201, made.text
    profile_ids = [f"{provider_id}--{i}" for i in range(len(profiles))]
    try:
        for i, (profile_id, name) in enumerate(zip(profile_ids, profiles, strict=True)):
            profile = await client.post("/v1/model_profiles", json={
                "id": profile_id, "description": name, "provider_id": provider_id, "model_name": name,
                "context_length": 4096, "config": {"reasoning": ("off", "high")[i % 2]},
            })
            assert profile.status_code == 201, profile.text
        row = await client.get(f"/v1/llm_providers/{provider_id}")
        assert row.status_code == 200 and "models" not in row.json(), row.text
        got = await client.get(f"/v1/llm_providers/{provider_id}/models")
        assert got.status_code == 200, got.text
        assert sorted(got.json()["models"]) == served
    finally:
        for profile_id in profile_ids:
            await client.delete(f"/v1/model_profiles/{profile_id}")
        await client.delete(f"/v1/llm_providers/{provider_id}")


@smk("SMK-PRV-04")
@pytest.mark.asyncio
async def test_an_embedding_provider_serves_the_models_of_its_row_as_last_written(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    provider_id = f"emb-{unique_suffix}"
    url = f"/v1/embedding_providers/{provider_id}"

    def body(names: list[str]) -> dict:
        return {
            "id": provider_id, "provider": "huggingface", "models": [{"name": name} for name in names],
            "config": {"token": "hf-placeholder"}, "limits": {"max_concurrency": 1},
        }

    async def served() -> list[str]:
        got = await client.get(f"{url}/models")
        assert got.status_code == 200, got.text
        return sorted(got.json()["models"])

    made = await client.post("/v1/embedding_providers", json=body(_EMBEDDERS[:1]))
    assert made.status_code == 201, made.text
    try:
        assert await served() == _EMBEDDERS[:1]
        put = await client.put(url, json=body(_EMBEDDERS))
        assert put.status_code == 200, put.text
        invalidated = await client.post(f"{url}/invalidate")
        assert invalidated.status_code == 204, invalidated.text
        assert await served() == _EMBEDDERS
    finally:
        await client.delete(url)
