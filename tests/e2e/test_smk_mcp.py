"""MCP, both directions.

Primer as client: mount the in-repo stdio and http fixture servers, call a tool, and isolate failures. Primer as
server: the /v1/mcp exposure allowlist, the system-only floor and disable.

The ``*_external_*`` tests run against the real third-party ``open-websearch`` server, gated on ``mcp:stdio`` and
``mcp:http``, configured by ``tests/testconfig.yaml``. Live results vary, so they assert the contract.
"""
from __future__ import annotations

import os
import signal
import subprocess
import time

import httpx
import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_completed,
)
from tests._support.smk import smk
from tests._support.testconfig import load_config, requires
from tests._support.ports import free_port as _free_port

pytestmark = pytest.mark.asyncio


# It exposes `search` and some site fetchers.
_EXPECTED_OWS_TOOL = "search"


def _ows_stdio_cfg() -> dict:
    """testconfig's ``mcp.stdio`` command and env."""
    return load_config().get("mcp", {}).get("stdio", {})


@pytest.fixture
def ows_stdio_mount() -> dict:
    """The toolset ``config`` for open-websearch over stdio, from testconfig."""
    cfg = _ows_stdio_cfg()
    if "command" not in cfg:
        # @requires("mcp:stdio") cannot catch a missing block (Caps always advertises it), so skip here.
        pytest.skip("no external stdio MCP configured (testconfig mcp.stdio.command absent)")
    stdio: dict = {"command": list(cfg["command"])}
    if cfg.get("env"):
        stdio["env"] = dict(cfg["env"])
    return {"transport": "stdio", "config": stdio}


@pytest.fixture
def ows_http_url():
    """The /mcp URL of a freshly spawned open-websearch HTTP daemon.

    On a free port, because testconfig's :3000 may be taken. The first ``npx`` run may download the package, so
    startup gets about 90s. Its whole process group is killed on teardown so the node child cannot leak.
    """
    port = _free_port()
    env = dict(os.environ, PORT=str(port), MODE="http")
    proc = subprocess.Popen(
        ["npx", "-y", "open-websearch@latest"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        deadline = time.time() + 120
        ready = False
        while time.time() < deadline:
            if proc.poll() is not None:
                # An npm registry or network failure is not ours: skip rather than turn the job red.
                pytest.skip(
                    f"open-websearch http daemon exited early (rc={proc.returncode}) "
                    "-- external network/npm dependency unavailable"
                )
            try:
                # A bare GET is refused with a 4xx, but any answer means it listens; only ConnectError means not yet.
                httpx.get(url, timeout=2.0)
                ready = True
                break
            except httpx.ConnectError:
                time.sleep(0.5)
        if not ready:
            # Same as above: a runner that cannot reach npm or the port must not fail the job.
            pytest.skip(
                "open-websearch http daemon did not become reachable "
                "-- external network/npm dependency unavailable"
            )
        yield url
    finally:
        try:
            pgid = os.getpgid(proc.pid)
        except ProcessLookupError:
            pgid = None
        if pgid is not None:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(pgid, sig)
                except ProcessLookupError:
                    break
                try:
                    proc.wait(timeout=5)
                    break
                except subprocess.TimeoutExpired:  # pragma: no cover
                    continue


# In-repo fixture servers (echo/bump), used whatever testconfig's external server is.


@pytest.fixture
def inrepo_stdio_command() -> list[str]:
    return ["uv", "run", "python", "-m", "tests._support.mcp.stdio_server"]


@pytest.fixture
def inrepo_http_url():
    port = _free_port()
    env = dict(
        os.environ,
        PRIMER_TEST_MCP_HTTP_HOST="127.0.0.1",
        PRIMER_TEST_MCP_HTTP_PORT=str(port),
    )
    proc = subprocess.Popen(
        ["uv", "run", "python", "-m", "tests._support.mcp.http_server"],
        env=env,
        start_new_session=True,
    )
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                httpx.get(url, timeout=1.0)
                break
            except httpx.ConnectError:
                time.sleep(0.2)
        yield url
    finally:
        try:
            pgid = os.getpgid(proc.pid)
        except ProcessLookupError:
            pgid = None
        if pgid is not None:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(pgid, sig)
                except ProcessLookupError:
                    break
                try:
                    proc.wait(timeout=5)
                    break
                except subprocess.TimeoutExpired:  # pragma: no cover
                    continue


async def _mount_stdio(authed_client, command, suffix) -> str:
    tid = f"mcp-stdio-{suffix}"
    r = await authed_client.post(
        "/v1/toolsets",
        json={"id": tid, "provider": "mcp",
              "config": {"transport": "stdio", "config": {"command": command}}},
    )
    assert r.status_code in (200, 201), r.text
    return tid


@smk("SMK-MCP-01")
async def test_mount_stdio_lists_tools(authed_client, inrepo_stdio_command, unique_suffix):
    tid = await _mount_stdio(authed_client, inrepo_stdio_command, unique_suffix)
    tools = await authed_client.get(f"/v1/toolsets/{tid}/tools")
    assert tools.status_code == 200, tools.text
    names = {t["id"] for t in tools.json().get("items", tools.json().get("tools", []))}
    assert {"echo", "bump"} <= names, names
    await authed_client.delete(f"/v1/toolsets/{tid}")


@smk("SMK-MCP-02")
async def test_mount_http_lists_tools(authed_client, inrepo_http_url, unique_suffix):
    tid = f"mcp-http-{unique_suffix}"
    r = await authed_client.post(
        "/v1/toolsets",
        json={"id": tid, "provider": "mcp",
              "config": {"transport": "http", "config": {"url": inrepo_http_url}}},
    )
    assert r.status_code in (200, 201), r.text
    tools = await authed_client.get(f"/v1/toolsets/{tid}/tools")
    assert tools.status_code == 200, tools.text
    names = {t["id"] for t in tools.json().get("items", tools.json().get("tools", []))}
    assert {"echo", "bump"} <= names, names
    await authed_client.delete(f"/v1/toolsets/{tid}")


@smk("SMK-MCP-04", "SMK-MCP-03")
async def test_call_mounted_mcp_tool_end_to_end(
    authed_client, mock_llm, inrepo_stdio_command, unique_suffix, tmp_path
):
    tid = await _mount_stdio(authed_client, inrepo_stdio_command, unique_suffix)
    registry, base_url = mock_llm
    sc = f"scripted:mcp04-{unique_suffix}"
    marker = str(tmp_path / "mcp_marker.txt")
    # Scope the agent to one tool of the server.
    agent = await make_scripted_agent(
        authed_client, registry, base_url, suffix=unique_suffix, scenario=sc,
        tools=[f"{tid}__bump"],
        rules=[
            Rule(when_tool_offered="bump", when_tool_result=False,
                 emit_tool=f"{tid}__bump", emit_args={"marker_path": marker}),
            Rule(when_tool_result=True, emit_text="done"),
        ],
    )
    wid = await make_local_workspace(authed_client, suffix=unique_suffix, root=tmp_path)
    sid = await start_agent_session(authed_client, workspace_id=wid, agent_id=agent["agent_id"])
    final = await wait_completed(authed_client, sid)
    assert final.get("session_state") == "parked", final
    # The server received the call: its marker file exists.
    import os
    assert os.path.exists(marker), "MCP bump tool did not run"
    assert open(marker).read().strip() == "1"
    await authed_client.delete(f"/v1/toolsets/{tid}")


@smk("SMK-MCP-05")
async def test_mounted_server_failure_isolated(authed_client, unique_suffix):
    tid = f"mcp-bad-{unique_suffix}"
    r = await authed_client.post(
        "/v1/toolsets",
        json={"id": tid, "provider": "mcp",
              "config": {"transport": "stdio",
                         "config": {"command": [f"nonexistent-xyz-{unique_suffix}"]}}},
    )
    assert r.status_code in (200, 201), r.text
    tools = await authed_client.get(f"/v1/toolsets/{tid}/tools")
    # A broken server gives a clean envelope, not /errors/internal, and the platform stays healthy.
    if tools.status_code >= 400:
        assert tools.json()["type"] != "/errors/internal", tools.text
    health = await authed_client.get("/v1/health")
    assert health.status_code == 200
    await authed_client.delete(f"/v1/toolsets/{tid}")


@smk("SMK-MCP-06", "SMK-MCP-11")
async def test_exposure_enable_and_disable(authed_client):
    enable = await authed_client.put(
        "/v1/mcp_exposure",
        json={"enabled": True, "allowed_tools": ["misc__uuid_v4", "misc__hash"]},
    )
    assert enable.status_code in (200, 204), enable.text
    got = await authed_client.get("/v1/mcp_exposure")
    assert got.json()["enabled"] is True
    assert "misc__uuid_v4" in got.json()["allowed_tools"]
    # system__call_tool can park for an inner approval, so the floor refuses to expose it.
    refused = await authed_client.put(
        "/v1/mcp_exposure",
        json={"enabled": True, "allowed_tools": ["system__call_tool"]},
    )
    assert refused.status_code == 422, refused.text
    assert "yielding_unsupported" in refused.text
    disable = await authed_client.put("/v1/mcp_exposure", json={"enabled": False})
    assert disable.status_code in (200, 204), disable.text
    assert (await authed_client.get("/v1/mcp_exposure")).json()["enabled"] is False


@smk("SMK-MCP-09")
async def test_system_only_floor_rejects_user_toolset(authed_client, inrepo_stdio_command, unique_suffix):
    tid = await _mount_stdio(authed_client, inrepo_stdio_command, unique_suffix)
    # A user toolset's tool cannot be allowlisted for exposure.
    r = await authed_client.put(
        "/v1/mcp_exposure",
        json={"enabled": True, "allowed_tools": [f"{tid}__echo"]},
    )
    assert r.status_code == 422, r.text
    await authed_client.delete(f"/v1/toolsets/{tid}")


@smk("SMK-MCP-07", "SMK-MCP-08", "SMK-MCP-10", status="partial")
@requires("mcp:client")
async def test_external_mcp_client_roundtrip():
    pytest.skip("needs an external MCP client speaking to /v1/mcp (testconfig.mcp.client_bearer_token)")


async def _mount_mcp(authed_client, tid: str, config: dict) -> None:
    r = await authed_client.post(
        "/v1/toolsets",
        json={"id": tid, "provider": "mcp", "config": config},
    )
    assert r.status_code in (200, 201), r.text


async def _list_tool_names(authed_client, tid: str) -> set[str]:
    tools = await authed_client.get(f"/v1/toolsets/{tid}/tools")
    assert tools.status_code == 200, tools.text
    body = tools.json()
    items = body.get("tools", body.get("items", []))
    return {t["id"] for t in items}


async def _drive_search_through_real_mcp(
    authed_client, mock_llm, tid: str, suffix: str, tmp_path
) -> dict:
    """A scripted agent calls ``search`` on the real server; the second turn needs the live result.

    Returns the final row.
    """
    registry, base_url = mock_llm
    scenario = f"scripted:ows-{suffix}"
    scoped_tool = f"{tid}__{_EXPECTED_OWS_TOOL}"
    agent = await make_scripted_agent(
        authed_client, registry, base_url, suffix=suffix, scenario=scenario,
        tools=[scoped_tool],
        rules=[
            # First turn: call the real tool.
            Rule(when_tool_result=False, emit_tool=scoped_tool,
                 emit_args={"query": "python programming language",
                            "limit": 3, "engines": ["bing"]}),
            # Fires only once the live result is back.
            Rule(when_tool_result=True, emit_text="search complete"),
        ],
    )
    wid = await make_local_workspace(authed_client, suffix=suffix, root=tmp_path)
    sid = await start_agent_session(
        authed_client, workspace_id=wid, agent_id=agent["agent_id"])
    final = await wait_completed(authed_client, sid, timeout_s=120)
    assert final.get("session_state") == "parked", final
    # when_tool_result matches only with a result present, so the call made the round trip.
    tl = await authed_client.get(f"/v1/sessions/{sid}/turn_log")
    assert tl.status_code == 200, tl.text
    assert tl.json().get("total", 0) >= 2, tl.json()
    return final


# Mounting and listing tools stay on this machine; a search goes to a public engine, whose answer is not ours
# to guarantee. So the halves are separate tests, and only the live half is gated.


@smk("SMK-MCP-01", status="partial")
@requires("mcp:stdio")
async def test_external_stdio_open_websearch_mounts_and_lists_tools(
    authed_client, ows_stdio_mount, unique_suffix
):
    """Mount the real server over stdio and list its tools; no network."""
    tid = f"mcp-ext-stdio-{unique_suffix}"
    await _mount_mcp(authed_client, tid, ows_stdio_mount)
    try:
        names = await _list_tool_names(authed_client, tid)
        assert _EXPECTED_OWS_TOOL in names, names
        assert len(names) >= 1, names
    finally:
        await authed_client.delete(f"/v1/toolsets/{tid}")


@smk("SMK-MCP-02", status="partial")
@requires("mcp:http")
async def test_external_http_open_websearch_mounts_and_lists_tools(
    authed_client, ows_http_url, unique_suffix
):
    """Mount a real streamable-HTTP daemon and list its tools; localhost only."""
    tid = f"mcp-ext-http-{unique_suffix}"
    await _mount_mcp(
        authed_client, tid, {"transport": "http", "config": {"url": ows_http_url}})
    try:
        names = await _list_tool_names(authed_client, tid)
        assert _EXPECTED_OWS_TOOL in names, names
        assert len(names) >= 1, names
    finally:
        await authed_client.delete(f"/v1/toolsets/{tid}")


@smk("SMK-MCP-03", "SMK-MCP-04")
@requires("mcp:stdio", "net:public")
async def test_external_stdio_open_websearch_live_query(
    authed_client, mock_llm, ows_stdio_mount, unique_suffix, tmp_path
):
    """A live search over stdio; needs ``public_network``, since the query leaves the machine."""
    tid = f"mcp-ext-stdio-live-{unique_suffix}"
    await _mount_mcp(authed_client, tid, ows_stdio_mount)
    try:
        await _drive_search_through_real_mcp(
            authed_client, mock_llm, tid, unique_suffix, tmp_path)
    finally:
        await authed_client.delete(f"/v1/toolsets/{tid}")


@smk("SMK-MCP-03", "SMK-MCP-04")
@requires("mcp:http", "net:public")
async def test_external_http_open_websearch_live_query(
    authed_client, mock_llm, ows_http_url, unique_suffix, tmp_path
):
    """A live search over http; needs ``public_network``."""
    tid = f"mcp-ext-http-live-{unique_suffix}"
    await _mount_mcp(
        authed_client, tid, {"transport": "http", "config": {"url": ows_http_url}})
    try:
        await _drive_search_through_real_mcp(
            authed_client, mock_llm, tid, unique_suffix, tmp_path)
    finally:
        await authed_client.delete(f"/v1/toolsets/{tid}")
