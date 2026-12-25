"""A provider row of each kind: what it reads as when made, changed, deleted and made again, searched and referenced."""

from __future__ import annotations

import httpx
import pytest

from tests._support.e2e_bodies import local_workspace_provider_body
from tests._support.problem_answers import problem
from tests._support.smk import smk

_NOT_FOUND = (404, "/errors/not-found")


def _llm(row_id: str, limits: dict) -> dict:
    return {"id": row_id, "provider": "anthropic", "config": {"api_key": "sk-test-placeholder"}, "limits": limits}


def _toolset(row_id: str, stdio: dict) -> dict:
    return {"id": row_id, "provider": "mcp", "config": {"transport": "stdio", "config": stdio}}


def _workspace_provider(row_id: str, config: dict) -> dict:
    return {"id": row_id, "provider": "local", "config": config}


def _local(root: str) -> dict:
    return {"kind": "local", "root_path": root}


@smk("SMK-PRV-01", "SMK-PRV-03")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "plural,make,where,first,second",
    [
        pytest.param(
            "llm_providers", _llm, ("limits",),
            {"max_concurrency": 4}, {"max_concurrency": 16, "request_timeout_seconds": 42.0},
            id="llm",
        ),
        pytest.param(
            "toolsets", _toolset, ("config", "config"),
            {"command": ["echo"]}, {"command": ["echo", "hello"]},
            id="toolset",
        ),
        pytest.param(
            "workspace_providers", _workspace_provider, ("config",),
            _local("/tmp/primer-e2e-first"), _local("/tmp/primer-e2e-second"),
            id="workspace-provider",
        ),
    ],
)
async def test_a_row_reads_as_last_written_through_change_delete_and_remake(
    client: httpx.AsyncClient, unique_suffix: str,
    plural: str, make, where: tuple[str, ...], first: dict, second: dict,
) -> None:
    row_id = f"Row-{unique_suffix}"
    base, url = f"/v1/{plural}", f"/v1/{plural}/{row_id}"
    cached = plural != "workspace_providers"  # these kinds have an /invalidate route

    def written(row: dict, sent: dict) -> None:
        for key in where:
            row = row[key]
        assert {key: row.get(key) for key in sent} == sent

    async def read(sent: dict) -> dict:
        got = await client.get(url)
        assert got.status_code == 200, got.text
        written(got.json(), sent)
        return got.json()

    async def invalidate() -> None:
        answer = await client.post(f"{url}/invalidate")
        assert answer.status_code == 204, answer.text

    made = await client.post(base, json=make(row_id, first))
    assert made.status_code == 201, made.text
    try:
        assert made.json()["id"] == row_id
        before = await read(first)
        listed = await client.get(f"{base}?limit=200")
        assert row_id in [item["id"] for item in listed.json()["items"]], listed.text
        problem(await client.get(f"{base}/{row_id.lower()}"), *_NOT_FOUND)
        if cached:
            await invalidate()
            assert await read(first) == before, "invalidate changed the stored row"

        put = await client.put(url, json=make(row_id, second))
        assert put.status_code == 200, put.text
        written(put.json(), second)
        if cached:
            await invalidate()
        await read(second)

        deleted = await client.delete(url)
        assert deleted.status_code == 204, deleted.text
        problem(await client.get(url), *_NOT_FOUND)
        remade = await client.post(base, json=make(row_id, first))
        assert remade.status_code == 201, remade.text
        await read(first)
    finally:
        await client.delete(url)


@pytest.mark.asyncio
async def test_workspace_providers_are_found_by_backend_and_id_prefix(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    seeded = [f"wp-{unique_suffix}-{i}" for i in range(2)]

    def _compare(op: str, field: str, value: str) -> dict:
        return {
            "kind": "predicate", "op": op,
            "left": {"kind": "field", "name": field}, "right": {"kind": "value", "value": value},
        }

    try:
        for row_id in seeded:
            made = await client.post("/v1/workspace_providers", json=_workspace_provider(row_id, _local("/tmp/wp")))
            assert made.status_code == 201, made.text
        found = await client.post("/v1/workspace_providers/find", json={
            "predicate": {
                "kind": "predicate", "op": "and",
                "left": _compare("=", "provider", "local"), "right": _compare("~=", "id", f"wp-{unique_suffix}%"),
            },
            "page": {"kind": "offset", "offset": 0, "length": 50},
        })
        assert found.status_code == 200, found.text
        assert sorted(item["id"] for item in found.json()["items"]) == seeded
    finally:
        for row_id in seeded:
            await client.delete(f"/v1/workspace_providers/{row_id}")


@pytest.mark.asyncio
async def test_a_workspace_provider_with_templates_is_not_deleted(
    client: httpx.AsyncClient, unique_suffix: str, tmp_path,
) -> None:
    provider_id = f"wp-{unique_suffix}"
    templates = [f"wt-{unique_suffix}-{i}" for i in range(2)]
    url = f"/v1/workspace_providers/{provider_id}"
    made = await client.post("/v1/workspace_providers", json=local_workspace_provider_body(provider_id, tmp_path))
    assert made.status_code == 201, made.text
    try:
        for template_id in templates:
            made = await client.post("/v1/workspace_templates", json={
                "id": template_id, "description": "held", "provider_id": provider_id, "backend": {"kind": "local"},
            })
            assert made.status_code == 201, made.text

        refused = problem(await client.delete(url), 409, "/errors/conflict")
        assert "workspace_template" in refused["detail"], refused
        assert (await client.get(url)).status_code == 200
        for template_id in templates:
            held = await client.get(f"/v1/workspace_templates/{template_id}")
            assert held.status_code == 200, held.text
            assert held.json()["provider_id"] == provider_id
            assert (await client.delete(f"/v1/workspace_templates/{template_id}")).status_code == 204
        deleted = await client.delete(url)
        assert deleted.status_code == 204, deleted.text
    finally:
        for template_id in templates:
            await client.delete(f"/v1/workspace_templates/{template_id}")
        await client.delete(url)
