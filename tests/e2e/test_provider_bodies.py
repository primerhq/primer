"""What a create body may carry, what the row keeps of it, and what no answer shows."""

from __future__ import annotations

import json
import re

import httpx
import pytest

from tests._support.problem_answers import problem

_SECRET = "sk-test-PLAINTEXT-MUST-NEVER-LEAK"
_BIG_KEY = "sk-" + "X" * (16 * 1024 * 1024)
_UNKNOWN = "this-should-be-dropped"
_EMBEDDER = "sentence-transformers/all-MiniLM-L6-v2"
# Replaced in the sent bytes by 200 JSON escapes, which no encoder would write by itself.
_ESCAPES = "ESCAPES"


def _llm(api_key: str = "sk-test-placeholder", config: dict | None = None, **extra) -> dict:
    return {
        "provider": "anthropic", "config": {"api_key": api_key, **(config or {})},
        "limits": {"max_concurrency": 1}, **extra,
    }


def _stdio(row_id: str) -> dict:
    return {"id": row_id, "provider": "mcp", "config": {"transport": "stdio", "config": {"command": ["echo"]}}}


def _row(row_id: str, plural: str, body: dict, kept: dict, *gone: str):
    """``kept``: dotted path of the read row to its value. ``gone``: text neither answer may hold."""
    return pytest.param(plural, body, kept, gone, id=row_id)


def _mcp_url(row_id: str, url: str):
    body = {"provider": "mcp", "config": {"transport": "http", "config": {"url": url}}}
    # allow_unreachable: these check that the URL is stored as sent, not that anything answers on it.
    return _row(f"mcp-url-{row_id}", "toolsets?allow_unreachable=true", body, {"config.config.url": url})


_ROWS = [
    _row("llm-unknown-field", "llm_providers", _llm(x_unknown=_UNKNOWN), {}, "x_unknown", _UNKNOWN),
    _row(
        "llm-unknown-nested-config", "llm_providers",
        _llm(config={"__extra_top": _UNKNOWN, "__extra_obj": {"deeper": {"x_nested": "even-deeper"}}}),
        {}, "__extra_top", "__extra_obj", "x_nested", _UNKNOWN, "even-deeper",
    ),
    _row("llm-16MiB-key", "llm_providers", _llm(_BIG_KEY), {}, _BIG_KEY),
    _row("llm-key-of-unicode-escapes", "llm_providers", _llm(f"sk-{_ESCAPES}-end"), {}),
    _row("toolset-empty-id", "toolsets", _stdio(""), {"id": re.compile(r"toolset-[0-9a-f]{12}")}),
    _row("toolset-id-is-the-word-null", "toolsets", _stdio("null"), {"id": "null"}),
    _mcp_url("trailing-slash", "https://example.invalid/"),
    _mcp_url("query", "https://example.invalid/mcp?api=v1&debug=true"),
    _mcp_url("port-only", "http://127.0.0.1:9999"),
    _mcp_url("fragment", "https://example.invalid/mcp#frag"),
    _mcp_url("encoded-spaces", "https://example.invalid/path%20with%20spaces"),
    _row(
        "workspace-provider-local", "workspace_providers",
        {"provider": "local", "config": {"kind": "local", "root_path": "/tmp/primer-e2e-local"}},
        {"config": {"kind": "local", "root_path": "/tmp/primer-e2e-local"}},
    ),
    _row(
        "workspace-provider-container", "workspace_providers",
        {
            "provider": "container",
            "config": {
                "kind": "container", "runtime": "docker",
                "connection": {"kind": "socket", "socket_path": "/var/run/docker.sock"},
                "reachability": {"kind": "host_port", "bind_host": "127.0.0.1"},
                "image_pull_secrets": [],
            },
        },
        {"provider": "container"},
    ),
    _row(
        "workspace-provider-kubernetes", "workspace_providers",
        {
            "provider": "kubernetes",
            "config": {
                "kind": "kubernetes", "variant": "system", "connection": {"kind": "in_cluster"},
                "namespace": "primer", "reachability": {"kind": "in_cluster"}, "image_pull_secrets": [],
            },
        },
        {"provider": "kubernetes"},
    ),
    _row(
        "embedding-model-has-no-dim", "embedding_providers",
        {
            "provider": "huggingface", "models": [{"name": _EMBEDDER, "dim": 384}],
            "config": {"token": "hf-placeholder"}, "limits": {"max_concurrency": 1},
        },
        {"models": [{"name": _EMBEDDER}]},
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("plural,body,kept,gone", _ROWS)
async def test_the_body_is_accepted_and_the_row_keeps_what_it_should(
    client: httpx.AsyncClient, unique_suffix: str, plural: str, body: dict, kept: dict, gone: tuple[str, ...],
) -> None:
    base = f"/v1/{plural.split('?')[0]}"
    sent = json.dumps({"id": f"row-{unique_suffix}", **body}).replace(_ESCAPES, "\\u005c\\u0075" * 100)
    made = await client.post(
        f"/v1/{plural}", content=sent.encode(), headers={"content-type": "application/json"}, timeout=120.0,
    )
    assert made.status_code == 201, made.text[:500]
    url = f"{base}/{made.json()['id']}"
    try:
        got = await client.get(url)
        assert got.status_code == 200, got.text[:500]
        for path, expected in kept.items():
            value = got.json()
            for key in path.split("."):
                value = value[key]
            if isinstance(expected, re.Pattern):
                assert expected.fullmatch(value), value
            else:
                assert value == expected, path
        for text in gone:
            assert text not in made.text and text not in got.text, text[:40]
    finally:
        await client.delete(url)


@pytest.mark.asyncio
async def test_an_api_key_is_shown_by_no_answer(client: httpx.AsyncClient, unique_suffix: str) -> None:
    provider_id = f"llm-{unique_suffix}"
    made = await client.post("/v1/llm_providers", json={"id": provider_id, **_llm(_SECRET)})
    assert made.status_code == 201, made.text
    try:
        got = await client.get(f"/v1/llm_providers/{provider_id}")
        listed = await client.get("/v1/llm_providers?limit=200")
        for answer in (made, got, listed):
            assert answer.status_code in (200, 201), answer.text
            assert _SECRET not in answer.text
        assert provider_id in [item["id"] for item in listed.json()["items"]], listed.text
        # The field is still there, masked, and not silently dropped.
        assert got.json()["config"]["api_key"] not in (None, _SECRET), got.text
    finally:
        await client.delete(f"/v1/llm_providers/{provider_id}")


@pytest.mark.asyncio
async def test_a_path_shaped_toolset_id_is_refused_and_stores_nothing(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    row_id = f"../foo-{unique_suffix}"
    problem(await client.post("/v1/toolsets", json=_stdio(row_id)), 422, "/errors/validation-error")
    found = await client.post("/v1/toolsets/find", json={
        "predicate": {
            "kind": "predicate", "op": "=",
            "left": {"kind": "field", "name": "id"}, "right": {"kind": "value", "value": row_id},
        },
        "page": {"kind": "offset", "offset": 0, "length": 10},
    })
    assert found.status_code == 200, found.text
    assert found.json()["items"] == []
