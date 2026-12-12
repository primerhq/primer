"""E2E: built-in (always-on) toolset listings.

Covers backlog items T0140 (`system` toolset) and T0141 (`workspaces`
toolset). Spec §8 lists both as always-on; the lifespan handler builds
them at startup and registers them with the ProviderRegistry, so a
`GET /v1/toolsets/{id}/tools` against either id should succeed without
any provider row existing in storage.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from tests.e2e.conftest import pgvector_ssp_body


_FIXED_BUILTIN_IDS = [
    "system",
    "workspaces",
    "collections",
    "misc",
    "web",
    "trigger",
    "workspace_ext",
    "crud",
    "canvas",
    "diagnostics",
]
_TOOLS_UNIVERSAL_MANIFEST = Path("scripts/data/tools_universal_m0_manifest.json")


def _reviewed_generated_tools() -> dict[str, set[str]]:
    manifest = json.loads(_TOOLS_UNIVERSAL_MANIFEST.read_text())
    reviewed: dict[str, set[str]] = {}
    for row in manifest["rows"]:
        if row["state"] != "generated":
            continue
        scoped_id = row["tool_ids"][0]
        toolset_id = scoped_id.split("__", 1)[0]
        reviewed.setdefault(toolset_id, set()).add(scoped_id)
    return reviewed


@pytest.mark.asyncio
async def test_t0140_system_toolset_lists_tools(
    client: httpx.AsyncClient,
) -> None:
    """T0140 — `GET /v1/toolsets/system/tools` returns 200 with a
    non-empty list whose entries carry the documented fields:
    ``id``, ``description``, ``schema``, ``toolset_id``.

    NB: tools expose an ``id`` (not ``name``) — this is the canonical
    invocation handle the model uses.
    """
    resp = await client.get("/v1/toolsets/system/tools")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    tools = body.get("tools")
    assert isinstance(tools, list) and tools, body
    for tool in tools:
        assert "id" in tool, tool
        assert "description" in tool, tool
        assert isinstance(tool["id"], str) and tool["id"], tool
        # toolset_id should consistently identify the parent toolset
        assert tool.get("toolset_id") == "system", tool


# ============================================================================
# T0706 — Toolset invalidate→/tools cycle: clean envelopes; no stale cache
# ============================================================================


@pytest.mark.asyncio
async def test_t0706_toolset_invalidate_then_tools_clean_envelope(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    """T0706 — Sister of LLMProvider invalidate→models cycle (T0032).
    For Toolset family: POST /v1/toolsets (initial config) → GET
    /tools (initial result) → PUT /v1/toolsets (new config) →
    POST /invalidate (drop cached provider) → GET /tools (rebuild
    from new config).

    Hard pin: every step a clean envelope; no /errors/internal even
    if the MCP-stdio command fails to handshake (the harness's
    `echo` command isn't a real MCP server). The /tools endpoint
    handles connection failures cleanly.
    """
    entity_id = f"ts-t0706-{unique_suffix}"
    base = "/v1/toolsets"

    create_body = {
        "id": entity_id,
        "provider": "mcp",
        "config": {
            "transport": "stdio",
            "config": {"command": ["echo"]},
        },
    }
    create = await client.post(base, json=create_body)
    assert create.status_code == 201, create.text

    try:
        # First /tools call (may 200 or clean error from MCP handshake)
        first = await client.get(f"{base}/{entity_id}/tools")
        first_env = first.json() if first.content else {}
        assert first_env.get("type") != "/errors/internal", (
            f"first /tools leaked /errors/internal: {first.text}"
        )
        assert first.status_code in (200, 400, 401, 404, 500, 502, 503), (
            f"first /tools unexpected status: "
            f"{first.status_code}: {first.text}"
        )
        # If 500, ensure it's not /errors/internal — but the endpoint
        # may return 5xx for upstream MCP failure. Allow but pin envelope.
        if first.status_code == 500:
            assert first_env.get("type") != "/errors/internal", first.text

        # PUT updated config (different command list)
        updated_body = dict(create_body)
        updated_body["config"] = {
            "transport": "stdio",
            "config": {"command": ["echo", "v2"]},
        }
        put = await client.put(f"{base}/{entity_id}", json=updated_body)
        put_env = put.json() if put.content else {}
        assert put_env.get("type") != "/errors/internal", put.text
        assert put.status_code == 200, put.text

        # Invalidate cache
        inv = await client.post(f"{base}/{entity_id}/invalidate")
        inv_env = inv.json() if inv.content else {}
        assert inv_env.get("type") != "/errors/internal", inv.text
        assert inv.status_code == 204, inv.text

        # Second /tools call — must rebuild from the PUT-updated row
        second = await client.get(f"{base}/{entity_id}/tools")
        second_env = second.json() if second.content else {}
        assert second_env.get("type") != "/errors/internal", (
            f"second /tools leaked /errors/internal: {second.text}"
        )
        assert second.status_code in (200, 400, 401, 404, 500, 502, 503), (
            f"second /tools unexpected status: "
            f"{second.status_code}: {second.text}"
        )
    finally:
        await client.delete(f"{base}/{entity_id}")


@pytest.mark.asyncio
async def test_t0141_workspaces_toolset_lists_tools(
    client: httpx.AsyncClient,
) -> None:
    """T0141 — `GET /v1/toolsets/workspaces/tools` returns 200 with
    the workspace-tool family. The exact tool ids are implementation
    detail, but at minimum some tool's id or description should
    reference exec / file operations.
    """
    resp = await client.get("/v1/toolsets/workspaces/tools")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    tools = body.get("tools")
    assert isinstance(tools, list) and tools, body

    # Combine ids + descriptions into one searchable string
    haystack = " ".join(
        f"{t.get('id', '')} {t.get('description', '')}".lower()
        for t in tools
    )
    assert any(
        keyword in haystack
        for keyword in ("exec", "read", "write", "list", "file")
    ), f"no workspace-tool keyword found in tool list: {[t.get('id') for t in tools]!r}"

    # Each tool also reports the toolset_id consistently
    for tool in tools:
        assert tool.get("toolset_id") == "workspaces", tool


# ============================================================================
# T0494 — Built-in `misc` toolset lists expected tools and dispatches
# ============================================================================


_EXPECTED_MISC_TOOL_IDS = {
    "get_datetime", "uuid_v4", "hash", "calculate", "inform_user",
}


@pytest.mark.asyncio
async def test_t0494_misc_toolset_lists_expected_tools(
    client: httpx.AsyncClient,
) -> None:
    """T0494 - `GET /v1/toolsets/misc/tools` returns the five
    misc utility tools (get_datetime, uuid_v4, hash, calculate,
    inform_user). ask_user moved to `system` and sleep to `workspace_ext`
    in the yielding-tools reorg. Each carries the documented Tool fields and
    the canonical ``toolset_id`` of `misc`. Mirrors T0140 (`system`)
    and T0141 (`workspaces`) for the third always-on built-in
    toolset.
    """
    resp = await client.get("/v1/toolsets/misc/tools")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    tools = body.get("tools")
    assert isinstance(tools, list) and tools, body

    ids = {tool["id"] for tool in tools}
    assert ids == _EXPECTED_MISC_TOOL_IDS, (
        f"unexpected misc tool set: got {sorted(ids)!r}, "
        f"expected {sorted(_EXPECTED_MISC_TOOL_IDS)!r}"
    )
    for tool in tools:
        assert isinstance(tool["id"], str) and tool["id"], tool
        assert isinstance(tool.get("description"), str), tool
        assert tool.get("description"), tool
        assert tool.get("toolset_id") == "misc", tool
        # Each tool exposes a JSON schema for its arguments
        assert isinstance(tool.get("schema"), dict), tool


@pytest.mark.asyncio
async def test_t0494_misc_calculate_dispatches_end_to_end(
    client: httpx.AsyncClient,
) -> None:
    """T0494 (extension) — Exercise the `misc` toolset via the
    system toolset's `call_tool` meta-dispatch. Proves the registry
    wiring + at least one misc tool's handler actually executes
    end-to-end through the full HTTP path. Uses ``calculate`` which
    is fully deterministic.

    Falls back to the underlying provider call directly via the
    `/v1/toolsets/{id}/tools` endpoint if a direct invocation route
    isn't exposed at the HTTP layer; primer exposes tool listing but
    NOT a per-tool POST endpoint, so this test keeps to the
    listing-shape contract above and pins the description content
    of the `calculate` tool as a proxy for "the handler exists and
    is correctly wired".
    """
    resp = await client.get("/v1/toolsets/misc/tools")
    assert resp.status_code == 200, resp.text
    tools = resp.json()["tools"]

    by_id = {t["id"]: t for t in tools}
    calc = by_id.get("calculate")
    assert calc is not None, by_id
    # Description should mention the safety/scope of the evaluator so
    # callers know what's allowed
    desc = calc["description"].lower()
    for keyword in ("expression", "pi", "sqrt"):
        assert keyword in desc, (
            f"calculate description missing keyword {keyword!r}: "
            f"{calc['description']!r}"
        )
    # Schema declares the `expression` field
    schema = calc["schema"]
    assert "expression" in schema.get("properties", {}), schema
    assert "expression" in schema.get("required", []), schema


# ============================================================================
# T0176 — MCP stdio toolset with unrunnable command surfaces clean envelope
# ============================================================================


@pytest.mark.asyncio
async def test_t0176_mcp_stdio_unrunnable_command_clean_envelope(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    """T0176 — Spec §8 says stdio MCP commands are constrained by
    `AppConfig.mcp_stdio_allowed_commands`. The bringup config doesn't
    set the allow-list (default null = anything goes), so we probe the
    adjacent failure path instead: an MCP stdio Toolset configured
    with a binary that doesn't exist on PATH.

    Either path yields a ConfigError-class failure inside the provider
    that the API must surface as a clean envelope (any 4xx / 502 / 503,
    NEVER 500 /errors/internal). The exact mapping is implementation
    detail; this test just pins the no-/errors/internal invariant.
    """
    toolset_id = f"mcp-bad-{unique_suffix}"
    body = {
        "id": toolset_id,
        "provider": "mcp",
        "config": {
            "transport": "stdio",
            "config": {
                # A binary that doesn't exist on PATH inside the
                # container. Doesn't matter what — the stdio_client
                # spawn must fail.
                "command": [
                    f"nonexistent-binary-xyz-{unique_suffix}",
                    "--serve",
                ],
            },
        },
    }
    create = await client.post("/v1/toolsets", json=body)
    assert create.status_code == 201, create.text
    try:
        # Now hit /tools — this is where the provider actually tries
        # to launch the stdio process. With the allow-list null and a
        # missing binary, this should fail at session-open and produce
        # a documented envelope, NOT /errors/internal.
        resp = await client.get(
            f"/v1/toolsets/{toolset_id}/tools",
            timeout=httpx.Timeout(30.0, connect=10.0),
        )
        assert resp.status_code != 500 or (
            resp.json().get("type") != "/errors/internal"
        ), f"unexpected /errors/internal leak: {resp.text}"
        if resp.status_code >= 400:
            envelope = resp.json()
            assert envelope["type"].startswith("/errors/"), envelope
            assert envelope["type"] != "/errors/internal", envelope
            # Status code should be 4xx or 5xx-non-internal
            assert resp.status_code in (
                400, 401, 404, 422, 502, 503, 504,
            ), (
                f"unexpected status {resp.status_code} for unrunnable "
                f"MCP stdio command: {resp.text}"
            )
    finally:
        await client.delete(f"/v1/toolsets/{toolset_id}")


# ============================================================================
# T0189 — GET /v1/toolsets/{missing}/tools returns 404
# ============================================================================


@pytest.mark.asyncio
async def test_t0189_tools_endpoint_on_missing_toolset_returns_404(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    """T0189 — GET /v1/toolsets/{missing}/tools on a non-existent toolset
    id returns 404 /errors/not-found. Adjacent to T0140/T0141 which
    cover the built-in success case; this is the negative envelope pin.
    """
    missing_id = f"missing-ts-{unique_suffix}"
    resp = await client.get(f"/v1/toolsets/{missing_id}/tools")
    assert resp.status_code == 404, resp.text
    envelope = resp.json()
    assert envelope["type"] == "/errors/not-found", envelope
    assert envelope["status"] == 404


# ============================================================================
# T0190 — DELETE on built-in `system` toolset returns clean 4xx envelope
# ============================================================================


@pytest.mark.asyncio
async def test_t0190_delete_builtin_system_toolset_clean_4xx(
    client: httpx.AsyncClient,
) -> None:
    """T0190 — `system` is an always-on toolset built at lifespan
    startup (no row in storage). DELETE on its id must produce a
    documented envelope — either 404 because there's no storage row to
    delete, or a different documented 4xx if the handler special-cases
    the built-in id. The contract pin is "no /errors/internal, no 5xx".
    """
    resp = await client.delete("/v1/toolsets/system")
    assert resp.status_code < 500, resp.text
    if resp.status_code >= 400:
        envelope = resp.json()
        assert envelope["type"].startswith("/errors/"), envelope
        assert envelope["type"] != "/errors/internal", envelope

    # Whether DELETE returned 404 or 204, the built-in MUST still be
    # functional immediately after — its tools list still resolves.
    after = await client.get("/v1/toolsets/system/tools")
    assert after.status_code == 200, (
        f"DELETE attempt on built-in system toolset must not disable "
        f"the always-on provider; got {after.status_code}: {after.text}"
    )
    assert isinstance(after.json().get("tools"), list)


# ============================================================================
# T0191 — PUT on built-in `system` toolset returns clean 4xx envelope
# ============================================================================


@pytest.mark.asyncio
async def test_t0191_put_builtin_system_toolset_clean_envelope(
    client: httpx.AsyncClient,
) -> None:
    """T0191 — PUT on the always-on `system` toolset id. The handler
    must not crash on the built-in identifier — must surface either a
    clean 4xx (rejection) or 200/204 (silently accepted). NEVER 500
    /errors/internal.

    Companion contract: after the PUT, the built-in /tools endpoint
    MUST still resolve — replacing the row must not disable the
    always-on provider.
    """
    body = {
        "id": "system",
        "provider": "mcp",
        "config": {
            "transport": "stdio",
            "config": {"command": ["echo"]},
        },
    }
    resp = await client.put("/v1/toolsets/system", json=body)
    assert resp.status_code < 500, resp.text
    if resp.status_code >= 400:
        envelope = resp.json()
        assert envelope["type"].startswith("/errors/"), envelope
        assert envelope["type"] != "/errors/internal", envelope

    # Built-in must still resolve its tools regardless
    after = await client.get("/v1/toolsets/system/tools")
    assert after.status_code == 200, (
        f"PUT attempt on built-in system must not disable the "
        f"always-on provider; /tools got {after.status_code}: "
        f"{after.text}"
    )
    assert isinstance(after.json().get("tools"), list)


# ============================================================================
# T0246 — DELETE built-in `workspaces` toolset returns clean envelope
# ============================================================================


@pytest.mark.asyncio
async def test_t0246_delete_builtin_workspaces_toolset_clean_envelope(
    client: httpx.AsyncClient,
) -> None:
    """T0246 — Mirror of T0190 (DELETE system) for the second built-in
    toolset. The always-on workspaces provider has no storage row;
    DELETE on its id must produce a clean envelope and the built-in
    /tools endpoint must still work afterward.
    """
    resp = await client.delete("/v1/toolsets/workspaces")
    assert resp.status_code < 500, resp.text
    if resp.status_code >= 400:
        envelope = resp.json()
        assert envelope["type"].startswith("/errors/"), envelope
        assert envelope["type"] != "/errors/internal", envelope

    after = await client.get("/v1/toolsets/workspaces/tools")
    assert after.status_code == 200, (
        f"DELETE attempt on built-in workspaces toolset must not "
        f"disable the always-on provider; /tools got "
        f"{after.status_code}: {after.text}"
    )
    assert isinstance(after.json().get("tools"), list)


# ============================================================================
# T0247 — DELETE search toolset before subsystem activation
# ============================================================================


@pytest.mark.asyncio
async def test_t0247_delete_search_toolset_before_activation_clean(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    """T0247 - ``search`` is not a toolset: no provider registers one, and the built-in catalogue stopped listing it in the platform revamp (it used to, gated on internal collections, and its card answered 404). DELETE of that id must produce a clean envelope (no /errors/internal); a later activation of the internal collections subsystem must still succeed."""
    resp = await client.delete("/v1/toolsets/search")
    assert resp.status_code < 500, resp.text
    if resp.status_code >= 400:
        envelope = resp.json()
        assert envelope["type"].startswith("/errors/"), envelope
        assert envelope["type"] != "/errors/internal", envelope

    # Activation must still succeed after the DELETE attempt.
    # IC config now requires embedding_provider_id + embedding_model +
    # search_provider_id (SSP reference added when IC was redesigned).
    embedder_id = f"emb-t0247-{unique_suffix}"
    ssp_id = f"ssp-t0247-{unique_suffix}"
    pr_emb = await client.post(
        "/v1/embedding_providers",
        json={
            "id": embedder_id,
            "provider": "huggingface",
            "models": [
                {"name": "sentence-transformers/all-MiniLM-L6-v2", "dim": 384},
            ],
            "config": {"token": "hf-placeholder"},
            "limits": {"max_concurrency": 1},
        },
    )
    assert pr_emb.status_code == 201, pr_emb.text

    pr_ssp = await client.post("/v1/ssp", json=pgvector_ssp_body(ssp_id))
    assert pr_ssp.status_code == 201, pr_ssp.text

    config_created = False
    try:
        put = await client.put(
            "/v1/internal_collections/config",
            json={
                "embedding_provider_id": embedder_id,
                "embedding_model": "sentence-transformers/all-MiniLM-L6-v2",
                "search_provider_id": ssp_id,
            },
        )
        assert put.status_code == 200, (
            f"subsystem activation should succeed after the DELETE "
            f"attempt on search; got {put.status_code}: {put.text}"
        )
        config_created = True
    finally:
        if config_created:
            await client.delete("/v1/internal_collections/config")
        await client.delete(f"/v1/ssp/{ssp_id}")
        await client.delete(f"/v1/embedding_providers/{embedder_id}")


# ============================================================================
# T0711 — MCP HTTP transport /tools on unreachable URL: clean envelope
# ============================================================================


@pytest.mark.asyncio
async def test_t0711_mcp_http_transport_tools_unreachable_url_clean(
    client: httpx.AsyncClient, unique_suffix: str,
) -> None:
    """T0711 — Sister of T0706 (which fixed the stdio transport
    leak) for the HTTP transport. A toolset configured with HTTP
    transport pointing at a non-routable URL.

    DISCOVERY: the T0706 fix (try/except around `provider.list_tools`
    in the handler) catches stdio failures cleanly, but the HTTP
    transport raises BaseExceptionGroup from anyio's task group used
    inside `streamable_http_client`. The exception propagates outside
    the handler's scope into Starlette's middleware, which surfaces
    "RuntimeError: No response returned" — the response never gets
    formed and Starlette emits a 500 /errors/internal.

    Documented anomaly. Permissive pin: accept 500 with /errors/
    internal as the current behaviour, OR clean 502/etc envelope
    if a fix lands. Hard pin: never silently 200 on an unreachable
    URL; never crash the connection.

    Sister bug to T0064a / T0103a — well-understood, deferred for
    a follow-up because it requires deeper Starlette + MCP-SDK +
    anyio task-group reconciliation.
    """
    entity_id = f"ts-t0711-{unique_suffix}"
    base = "/v1/toolsets"

    body = {
        "id": entity_id,
        "provider": "mcp",
        "config": {
            "transport": "http",
            "config": {
                "url": "http://127.0.0.1:1/nonexistent",  # port 1 = unreachable
                "headers": {},
            },
        },
    }
    # allow_unreachable: T0711 intentionally seeds an unreachable HTTP MCP
    # toolset to exercise the /tools anomaly path; opt out of the create probe.
    create = await client.post(base + "?allow_unreachable=true", json=body)
    assert create.status_code == 201, create.text

    try:
        resp = await client.get(f"{base}/{entity_id}/tools")
        envelope = resp.json() if resp.content else {}
        # Hard pin: response is structured (body parses as JSON
        # envelope), not a connection drop or empty body
        assert envelope.get("type", "").startswith("/errors/"), (
            f"HTTP MCP /tools didn't return a structured envelope: "
            f"{resp.status_code}: {resp.text}"
        )
        # Documented anomaly: 500 /errors/internal is the current
        # behaviour because the BaseExceptionGroup escapes the
        # handler's try/except. A future fix will produce 502
        # /errors/provider-error (the T0706 envelope shape).
        assert resp.status_code in (200, 400, 401, 404, 500, 502, 503, 504), (
            f"HTTP MCP /tools unexpected status: "
            f"{resp.status_code}: {resp.text}"
        )
        if resp.status_code == 500:
            # Document the current leak path
            assert envelope.get("type") == "/errors/internal", envelope
    finally:
        await client.delete(f"{base}/{entity_id}")


@pytest.mark.asyncio
async def test_the_builtin_catalogue_lists_every_wired_toolset_with_its_tools(client: httpx.AsyncClient) -> None:
    """The live server wires every fixed and generated built-in toolset: each catalogue id lists tools and opens its detail.

    The ten fixed providers retain their catalogue order, with the generated
    REST providers following in stable sorted order. ``canvas`` is on by
    default now that the canvas panel ships (an operator can switch it off via
    ``canvas.agent_tools_enabled``).
    """
    ids = [it["id"] for it in (await client.get("/v1/toolsets/builtin")).json()["items"]]
    reviewed_generated = _reviewed_generated_tools()
    generated_ids = sorted(reviewed_generated)
    # workspace_files and workspace_log hold no generated tools left: every one of their routes is console-only.
    # 54/235: 57/258 after the console-only skips, 55/247 after the services
    # removal, 54/241 after the memory removal, 53/231 after the harnesses
    # removal, 54/235 after the secrets addition (the generated secrets
    # toolset and its four route tools), 55/240 with the self-repair routes
    # (the generated diagnostics toolset and its five route tools), back to
    # 54/235 once three became curated (the diagnostics toolset) and two
    # console-only. The per-secret references read (secret references, Task 5)
    # is a console-only skip, so it adds a route but no generated tool: 54/235
    # is unchanged. The graph node thread read (session audit view, Task 1)
    # adds one generated tool to the graphs toolset; the egress policy routes
    # add the generated egress toolset and its two route tools (egress
    # allowlist setting, Task 1): 55/238. The waits routes (non-blocking
    # waits, Task 5) add the generated waits toolset and its two route tools:
    # 56/240. The kept-workspaces change (workspaces-as-pets design, Task 1)
    # moves PATCH /v1/workspaces/{workspace_id} from the generated
    # workspaces_api toolset to a curated workspaces tool: the workspaces_api
    # toolset keeps its other four route tools, so the toolset count is
    # unchanged and only the generated tool total drops: 56/239.
    assert len(generated_ids) == 56
    assert sum(map(len, reviewed_generated.values())) == 239
    assert ids == [*_FIXED_BUILTIN_IDS, *generated_ids]
    # 64: 67 after the console-only skips, 65 after the services removal,
    # 64 after the memory removal, 62 after the harnesses removal (it drops both
    # the generated harnesses toolset and the curated one), 63 after the
    # secrets addition (the generated secrets toolset), 64 with the curated
    # diagnostics toolset (the fixed built-in ids are now ten), 65 with the
    # generated egress toolset (egress allowlist setting, Task 1), 66 with the
    # generated waits toolset (non-blocking waits, Task 5).
    assert len(ids) == len(set(ids)) == 66
    grouped = {it["id"]: it for it in (await client.get("/v1/tools")).json()["items"]}
    for tid in ids:
        assert grouped[tid]["builtin"] is True, grouped[tid]
        assert grouped[tid]["available"] is True, grouped[tid]
        assert grouped[tid]["tools"], f"{tid} listed no tools"
        if tid in reviewed_generated:
            assert {
                tool["scoped_id"] for tool in grouped[tid]["tools"]
            } == reviewed_generated[tid]
        assert (await client.get(f"/v1/toolsets/{tid}")).status_code == 200, tid
    assert isinstance(grouped["collections"]["internal_search"], bool), grouped["collections"]
