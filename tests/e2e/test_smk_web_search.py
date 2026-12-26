"""Web search and tool safety against REAL DuckDuckGo, the keyless backend testconfig enables.

Provider CRUD, the active config, the ``_test`` probe and the ``web`` toolset run end to end; the search backend
is never mocked. Live results vary, so agent journeys use a scripted model and assert that the search made the
round trip (a second turn fired on a real tool result), not exact titles. Gated on ``web:duckduckgo``.
"""
from __future__ import annotations

import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_completed,
    wait_for_status,
)
from tests._support.smk import smk
from tests._support.testconfig import requires
from tests._support.yield_journeys import wait_for_resume

pytestmark = [pytest.mark.asyncio, requires("web:duckduckgo")]


# The internal `web` toolset and its search tool's scoped id.
_WEB_TOOLSET_ID = "web"
_WEB_SEARCH_TOOL = "web_search"
_SCOPED_WEB_SEARCH = f"{_WEB_TOOLSET_ID}__{_WEB_SEARCH_TOOL}"

# A query unlikely to return nothing.
_STABLE_QUERY = "python programming language"


async def _create_ddg_provider(authed_client, pid: str) -> dict:
    """Create a DuckDuckGo provider row and return it."""
    r = await authed_client.post(
        "/v1/web_search_providers",
        json={
            "id": pid,
            "provider_type": "duckduckgo",
            "config": {"type": "duckduckgo"},
        },
    )
    assert r.status_code in (200, 201), r.text
    return r.json()


async def _set_active_single(authed_client, provider_id: str) -> None:
    r = await authed_client.put(
        "/v1/web_search_active_config",
        json={"config": {"mode": "single", "provider_id": provider_id}},
    )
    assert r.status_code == 200, r.text


async def _set_active_aggregated(authed_client, provider_ids: list[str]) -> None:
    r = await authed_client.put(
        "/v1/web_search_active_config",
        json={"config": {"mode": "aggregated", "provider_ids": provider_ids}},
    )
    assert r.status_code == 200, r.text


async def _restore_default_active(authed_client) -> None:
    """Point the active config back at the bootstrap provider so it does not leak into other tests."""
    try:
        await _set_active_single(authed_client, "DuckDuckGo")
    except Exception:  # noqa: BLE001 — best-effort cleanup
        pass


async def _drive_web_search_agent(
    authed_client, mock_llm, *, suffix: str, tmp_path,
    safe_search: str = "moderate",
) -> tuple[str, dict]:
    """A scripted agent makes one real ``web__web_search`` call and ends once the result returns.

    Returns (session_id, final).
    """
    registry, base_url = mock_llm
    scenario = f"scripted:web-{suffix}"
    agent = await make_scripted_agent(
        authed_client, registry, base_url, suffix=suffix, scenario=scenario,
        tools=[_SCOPED_WEB_SEARCH],
        rules=[
            # First turn: call the real search tool.
            Rule(when_tool_result=False, emit_tool=_SCOPED_WEB_SEARCH,
                 emit_args={"query": _STABLE_QUERY, "count": 3,
                            "safe_search": safe_search}),
            # Fires only because the live result came back.
            Rule(when_tool_result=True, emit_text="search complete"),
        ],
    )
    wid = await make_local_workspace(authed_client, suffix=suffix, root=tmp_path)
    sid = await start_agent_session(
        authed_client, workspace_id=wid, agent_id=agent["agent_id"])
    final = await wait_completed(authed_client, sid, timeout_s=120)
    return sid, final


async def _assert_search_roundtripped(authed_client, sid: str, final: dict) -> None:
    """The turn finished (an agent session rests parked, not ended) after at least two turns: the second needs a
    real tool result.
    """
    assert final.get("session_state") == "parked", final
    tl = await authed_client.get(f"/v1/sessions/{sid}/turn_log")
    assert tl.status_code == 200, tl.text
    assert tl.json().get("total", 0) >= 2, tl.json()


@smk("SMK-WEB-01")
@requires("web:duckduckgo")
async def test_web_provider_crud_duckduckgo(authed_client, unique_suffix):
    """DuckDuckGo rows create, read, change and delete, and ``_types`` lists every backend, keyed ones included."""
    pid = f"ws-ddg-{unique_suffix}"

    # _types lists each backend with its config fields.
    types = await authed_client.get("/v1/web_search_providers/_types")
    assert types.status_code == 200, types.text
    tbody = types.json()
    assert set(tbody) >= {"duckduckgo", "tavily", "exa", "firecrawl"}, tbody
    assert tbody["duckduckgo"]["config_fields"] == [], tbody
    assert "api_key" in tbody["tavily"]["config_fields"], tbody

    created = await _create_ddg_provider(authed_client, pid)
    assert created["id"] == pid, created
    assert created["provider_type"] == "duckduckgo", created

    try:
        got = await authed_client.get(f"/v1/web_search_providers/{pid}")
        assert got.status_code == 200, got.text
        assert got.json()["provider_type"] == "duckduckgo", got.json()

        lst = await authed_client.get("/v1/web_search_providers")
        assert lst.status_code == 200, lst.text
        assert pid in {it["id"] for it in lst.json()["items"]}, lst.json()

        # A replace with the same shape.
        put = await authed_client.put(
            f"/v1/web_search_providers/{pid}",
            json={"id": pid, "provider_type": "duckduckgo",
                  "config": {"type": "duckduckgo"}},
        )
        assert put.status_code == 200, put.text
    finally:
        d = await authed_client.delete(f"/v1/web_search_providers/{pid}")
        assert d.status_code in (200, 204), d.text
        gone = await authed_client.get(f"/v1/web_search_providers/{pid}")
        assert gone.status_code == 404, gone.text


@smk("SMK-WEB-02")
@requires("web:duckduckgo")
async def test_web_provider_connectivity_probe_real_ddg(authed_client):
    """``_test`` runs one live search on a draft and answers ``{ok, hits}``, or ``{ok: false, error}``, never a 500."""
    r = await authed_client.post(
        "/v1/web_search_providers/_test",
        json={"id": "probe", "provider_type": "duckduckgo",
              "config": {"type": "duckduckgo"}},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.get("ok") is True, body
    assert isinstance(body.get("hits"), list), body
    # The hit count is not fixed: check only the shape of any hits.
    for hit in body["hits"]:
        assert set(hit) >= {"title", "url", "snippet"}, hit


@smk("SMK-WEB-03", "SMK-WEB-05")
@requires("web:duckduckgo")
async def test_active_single_mode_agent_search_real_ddg(
    authed_client, mock_llm, unique_suffix, tmp_path
):
    """With a new DuckDuckGo provider as the single active config, the agent's ``web-search`` reaches the real
    backend and the result returns.
    """
    pid = f"ws-single-{unique_suffix}"
    await _create_ddg_provider(authed_client, pid)
    try:
        await _set_active_single(authed_client, pid)

        ac = await authed_client.get("/v1/web_search_active_config")
        assert ac.status_code == 200, ac.text
        assert ac.json()["config"] == {"mode": "single", "provider_id": pid}, ac.json()

        sid, final = await _drive_web_search_agent(
            authed_client, mock_llm, suffix=unique_suffix, tmp_path=tmp_path)
        await _assert_search_roundtripped(authed_client, sid, final)
    finally:
        # Point the config elsewhere first: the active reference blocks the delete, and others expect the default.
        await _restore_default_active(authed_client)
        await authed_client.delete(f"/v1/web_search_providers/{pid}")


@smk("SMK-WEB-04")
@requires("web:duckduckgo")
async def test_aggregated_fallback_chain_real_ddg(
    authed_client, mock_llm, unique_suffix, tmp_path
):
    """An aggregated config with a broken provider first (Tavily with a bogus key) and DuckDuckGo second: the chain
    falls through and the search still returns.
    """
    broken = f"ws-broken-{unique_suffix}"
    working = f"ws-working-{unique_suffix}"

    # A bogus key makes the upstream call raise an error the chain catches and skips.
    rb = await authed_client.post(
        "/v1/web_search_providers",
        json={"id": broken, "provider_type": "tavily",
              "config": {"type": "tavily", "api_key": "tvly-bogus-key-xyz"}},
    )
    assert rb.status_code in (200, 201), rb.text
    await _create_ddg_provider(authed_client, working)

    try:
        await _set_active_aggregated(authed_client, [broken, working])
        ac = await authed_client.get("/v1/web_search_active_config")
        assert ac.json()["config"]["mode"] == "aggregated", ac.json()
        assert ac.json()["config"]["provider_ids"] == [broken, working], ac.json()

        sid, final = await _drive_web_search_agent(
            authed_client, mock_llm, suffix=unique_suffix, tmp_path=tmp_path)
        # The second turn needs a non-error result, which proves the fall-through.
        await _assert_search_roundtripped(authed_client, sid, final)
    finally:
        await _restore_default_active(authed_client)
        await authed_client.delete(f"/v1/web_search_providers/{broken}")
        await authed_client.delete(f"/v1/web_search_providers/{working}")


@smk("SMK-WEB-06")
@requires("web:duckduckgo")
async def test_web_search_required_approval_park_resume_real_ddg(
    authed_client, mock_llm, unique_suffix, tmp_path
):
    """A required approval parks before the search runs; approving it over REST runs the real search and the
    session ends.
    """
    # Require approval for the web toolset's search tool.
    pol = f"pol-web06-{unique_suffix}"
    existing = await authed_client.get("/v1/tool_approval_policies", params={"limit": 200})
    if existing.status_code == 200:
        for it in existing.json().get("items", []):
            if (it.get("toolset_id") == _WEB_TOOLSET_ID
                    and it.get("tool_name") == _WEB_SEARCH_TOOL):
                await authed_client.delete(
                    f"/v1/tool_approval_policies/{it['id']}")
    r = await authed_client.post(
        "/v1/tool_approval_policies",
        json={
            "id": pol,
            "toolset_id": _WEB_TOOLSET_ID,
            "tool_name": _WEB_SEARCH_TOOL,
            "enabled": True,
            "approval": {"type": "required"},
        },
    )
    assert r.status_code in (200, 201), r.text
    r = await authed_client.post("/v1/tool_approval_policies/invalidate")
    assert r.status_code == 202, r.text

    registry, base_url = mock_llm
    scenario = f"scripted:web06-{unique_suffix}"
    agent = await make_scripted_agent(
        authed_client, registry, base_url, suffix=unique_suffix, scenario=scenario,
        tools=[_SCOPED_WEB_SEARCH],
        rules=[
            Rule(when_tool_result=False, emit_tool=_SCOPED_WEB_SEARCH,
                 emit_args={"query": _STABLE_QUERY, "count": 3}),
            Rule(when_tool_result=True, emit_text="search complete"),
        ],
    )
    wid = await make_local_workspace(authed_client, suffix=unique_suffix, root=tmp_path)
    sid = await start_agent_session(
        authed_client, workspace_id=wid, agent_id=agent["agent_id"])

    try:
        parked = await wait_for_status(
            authed_client, sid, "parked", timeout_s=30.0)
        # parked_status is the field that tells: status may stay the engine's state.
        if parked.get("parked_status") != "parked":
            # Poll parked_status.
            import asyncio
            deadline = asyncio.get_event_loop().time() + 20.0
            while asyncio.get_event_loop().time() < deadline:
                rr = await authed_client.get(f"/v1/sessions/{sid}")
                if rr.status_code == 200:
                    parked = rr.json()
                    if parked.get("parked_status") == "parked":
                        break
                    if parked.get("status") == "ended":
                        raise AssertionError(
                            f"session ended before parking on approval: {parked!r}")
                await asyncio.sleep(0.25)
        assert parked.get("parked_status") == "parked", parked
        initial_turn_no = parked["turn_no"]

        pend = await authed_client.get(f"/v1/sessions/{sid}/tool_approval/pending")
        assert pend.status_code == 200, pend.text
        pj = pend.json()
        # Pending names the scoped id (``web__web_search``); the policy keys on the bare name.
        assert pj.get("tool_name") in (_WEB_SEARCH_TOOL, _SCOPED_WEB_SEARCH), pj
        assert _WEB_SEARCH_TOOL in str(pj.get("tool_name", "")), pj
        assert pj.get("approval_type") in ("required", None), pj
        assert "tool_call_id" in pj, pj
        tool_call_id = pj["tool_call_id"]

        resp = await authed_client.post(
            f"/v1/sessions/{sid}/tool_approval/respond",
            json={"tool_call_id": tool_call_id, "decision": "approved"},
        )
        assert resp.status_code == 202, resp.text

        await wait_for_resume(
            authed_client, sid, min_turn_no=initial_turn_no + 1, timeout_s=120.0)
        final = await wait_completed(authed_client, sid, timeout_s=120)
        assert final.get("session_state") == "parked", final
        # The scripted when_tool_result rule saw the live result, so the search ran after approval.
        tl = await authed_client.get(f"/v1/sessions/{sid}/turn_log")
        assert tl.status_code == 200, tl.text
        assert tl.json().get("total", 0) >= 2, tl.json()
    finally:
        await authed_client.delete(f"/v1/tool_approval_policies/{pol}")
        await authed_client.post("/v1/tool_approval_policies/invalidate")


@smk("SMK-WEB-10")
@requires("web:duckduckgo")
async def test_tool_approval_policy_crud_and_disable(authed_client, unique_suffix):
    """The policy reads, changes and deletes, and ``enabled: false`` is accepted."""
    pol = f"pol-web10-{unique_suffix}"
    # Clear a leftover policy on the same pair.
    existing = await authed_client.get("/v1/tool_approval_policies", params={"limit": 200})
    if existing.status_code == 200:
        for it in existing.json().get("items", []):
            if (it.get("toolset_id") == _WEB_TOOLSET_ID
                    and it.get("tool_name") == _WEB_SEARCH_TOOL):
                await authed_client.delete(
                    f"/v1/tool_approval_policies/{it['id']}")

    r = await authed_client.post(
        "/v1/tool_approval_policies",
        json={"id": pol, "toolset_id": _WEB_TOOLSET_ID,
              "tool_name": _WEB_SEARCH_TOOL, "enabled": True,
              "approval": {"type": "required"}},
    )
    assert r.status_code in (200, 201), r.text
    try:
        got = await authed_client.get(f"/v1/tool_approval_policies/{pol}")
        assert got.status_code == 200, got.text
        assert got.json()["enabled"] is True, got.json()
        assert got.json()["tool_name"] == _WEB_SEARCH_TOOL, got.json()

        # Disable.
        put = await authed_client.put(
            f"/v1/tool_approval_policies/{pol}",
            json={"id": pol, "toolset_id": _WEB_TOOLSET_ID,
                  "tool_name": _WEB_SEARCH_TOOL, "enabled": False,
                  "approval": {"type": "required"}},
        )
        assert put.status_code == 200, put.text
        assert put.json()["enabled"] is False, put.json()
    finally:
        d = await authed_client.delete(f"/v1/tool_approval_policies/{pol}")
        assert d.status_code in (200, 204), d.text
        gone = await authed_client.get(f"/v1/tool_approval_policies/{pol}")
        assert gone.status_code == 404, gone.text
        await authed_client.post("/v1/tool_approval_policies/invalidate")


# The Rego, LLM-judged and timeout strategies apply to every tool, so they are tested elsewhere
# (tests/api/test_tool_approval_policies.py, tests/e2e/test_park_answers.py); marked partial for the coverage map.


@smk("SMK-WEB-07", "SMK-WEB-08", "SMK-WEB-09", status="partial")
@requires("web:duckduckgo")
async def test_web_approval_strategy_variants_covered_elsewhere():
    pytest.skip(
        "Rego / LLM-judged / timeout approval strategies are tool-agnostic and "
        "covered by tests/api/test_tool_approval_policies.py and "
        "test_park_answers.py; not duplicated against the "
        "web toolset."
    )
