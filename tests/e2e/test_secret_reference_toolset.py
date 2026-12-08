"""A toolset sends a referenced secret (spec 6, the E2E line).

The operator (``ada``) stores a private secret and an http MCP toolset
whose ``Authorization`` header is ``${secret:NAME}`` (an admin, because
the SSRF guard refuses a below-admin caller pointing a toolset at the
loopback fixture server). A call through that toolset reaches the in-repo
streamable-HTTP MCP fixture server (the same server the SMK MCP journeys
mount) and the server sees the header with the RESOLVED value. A read of
the toolset serves the reference as itself (spec 5.5, not masked and not
the value). A second NON-ADMIN user (``bob``) cannot save a toolset that
names ada's secret: the write-time check (spec 5.2) answers 422
``secret_not_usable`` naming the field and the name, never the value.
"""
from __future__ import annotations

import os
import signal
import socket
import subprocess
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_completed,
)

pytestmark = pytest.mark.asyncio

_PASSWORD = "sref-e2e-password-123"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def mcp_http_url_with_header_log(tmp_path):
    """The in-repo streamable-HTTP MCP server with its Authorization-header
    log on (tests/_support/mcp/http_server.py appends one line per request
    when PRIMER_TEST_MCP_HTTP_HEADER_LOG is set). Yields ``(url, log_path)``.

    Same launch as tests/_support/mcp_fixtures.py's ``mcp_http_url`` plus the
    capture env var; the process-group teardown follows test_smk_mcp.py so
    the uvicorn child cannot leak.
    """
    port = _free_port()
    log_path = tmp_path / "mcp_header_log.txt"
    env = dict(
        os.environ,
        PRIMER_TEST_MCP_HTTP_HOST="127.0.0.1",
        PRIMER_TEST_MCP_HTTP_PORT=str(port),
        PRIMER_TEST_MCP_HTTP_HEADER_LOG=str(log_path),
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
                # the MCP endpoint rejects a bare GET, but a connection
                # refusal means it is not up yet; any HTTP response means it is.
                httpx.get(url, timeout=1.0)
                break
            except httpx.ConnectError:
                time.sleep(0.2)
        yield url, log_path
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


@asynccontextmanager
async def _user(
    admin: httpx.AsyncClient, base_url: str, username: str
) -> AsyncIterator[httpx.AsyncClient]:
    """Create a NON-ADMIN user, yield a logged-in client for it, delete it."""
    made = await admin.post(
        "/v1/admin/users",
        json={"username": username, "password": _PASSWORD, "role": "user"},
    )
    assert made.status_code == 201, made.text
    user_id = made.json()["id"]
    try:
        async with httpx.AsyncClient(
            base_url=base_url, timeout=httpx.Timeout(60.0, connect=10.0)
        ) as c:
            login = await c.post(
                "/v1/auth/login", json={"username": username, "password": _PASSWORD}
            )
            assert login.status_code == 200, login.text
            yield c
    finally:
        await admin.delete(f"/v1/admin/users/{user_id}")


async def test_a_toolset_sends_a_referenced_secret(
    client,
    base_url,
    mock_llm,
    mcp_http_url_with_header_log,
    unique_suffix,
    tmp_path,
):
    # ``client`` (the first registered user, the operator) is ``ada``: the
    # SSRF guard lets only an admin point a toolset at the loopback fixture
    # server. ``bob`` is a plain non-admin user.
    ada = client
    mcp_url, header_log = mcp_http_url_with_header_log
    secret_name = f"sref_ada_{unique_suffix}"
    secret_value = f"Bearer sref-e2e-{unique_suffix}"
    reference = f"${{secret:{secret_name}}}"
    tid = f"sref-mcp-{unique_suffix}"
    body = {
        "id": tid,
        "provider": "mcp",
        "config": {
            "transport": "http",
            "config": {"url": mcp_url, "headers": {"Authorization": reference}},
        },
    }

    async with _user(client, base_url, f"sref-bob-{unique_suffix}") as bob:
        # ada stores her private secret and the toolset whose header names it.
        made = await ada.post(
            "/v1/secrets",
            json={"name": secret_name, "description": "sref e2e", "value": secret_value},
        )
        assert made.status_code == 201, made.text
        ts = await ada.post("/v1/toolsets", json=body)
        assert ts.status_code in (200, 201), ts.text
        agent = None
        wid = None
        try:
            # The read serves the reference as itself (spec 5.5): not the
            # mask, and never the value.
            read = await ada.get(f"/v1/toolsets/{tid}")
            assert read.status_code == 200, read.text
            served = read.json()["config"]["config"]["headers"]["Authorization"]
            assert served == reference, read.json()
            assert secret_value not in read.text

            # bob cannot save a toolset naming ada's private secret: the
            # write-time check refuses before anything is stored, naming the
            # field and the name, never the value. The body points at a
            # public endpoint: a loopback URL would be refused by the SSRF
            # role gate (toolset_admin_reason) first, which is an unrelated
            # guard, so the reference check is the only failing one here.
            bob_body = {
                **body,
                "id": f"{tid}-bob",
                "config": {
                    "transport": "http",
                    "config": {
                        "url": "https://mcp.example.com",
                        "headers": {"Authorization": reference},
                    },
                },
            }
            refused = await bob.post("/v1/toolsets", json=bob_body)
            assert refused.status_code == 422, refused.text
            rbody = refused.json()
            assert rbody["type"] == "/errors/secret-not-usable", rbody
            assert "config.config.headers.Authorization" in rbody["detail"], rbody
            assert secret_name in rbody["detail"], rbody
            assert secret_value not in refused.text
            assert (await bob.get(f"/v1/toolsets/{tid}-bob")).status_code == 404

            # A call through the toolset reaches the fixture MCP server with
            # the resolved value in the Authorization header.
            registry, mock_base = mock_llm
            scenario = f"scripted:sref-{unique_suffix}"
            agent = await make_scripted_agent(
                ada,
                registry,
                mock_base,
                suffix=unique_suffix,
                scenario=scenario,
                tools=[f"{tid}__echo"],
                rules=[
                    Rule(
                        when_tool_offered="echo",
                        when_tool_result=False,
                        emit_tool=f"{tid}__echo",
                        emit_args={"text": "sref"},
                    ),
                    Rule(when_tool_result=True, emit_text="done"),
                ],
            )
            wid = await make_local_workspace(
                ada, suffix=f"sref-{unique_suffix}", root=tmp_path
            )
            sid = await start_agent_session(
                ada, workspace_id=wid, agent_id=agent["agent_id"]
            )
            final = await wait_completed(ada, sid, timeout_s=120)
            assert final.get("session_state") == "parked", final
            # the MCP call round-tripped (the tool result came back), and the
            # server saw the header with the resolved value.
            assert header_log.exists(), "the MCP server saw no Authorization header"
            assert secret_value in header_log.read_text(encoding="utf-8")
        finally:
            # Best-effort cleanup, in the order the deletes unblock: the
            # session's workspace, the agent, then the provider the agent's
            # model points at (test_codex_provider_journey.py's pattern).
            urls = [
                f"/v1/workspaces/{wid}" if wid else None,
                f"/v1/agents/{agent['agent_id']}" if agent else None,
                f"/v1/llm_providers/{agent['provider_id']}" if agent else None,
                f"/v1/toolsets/{tid}",
                f"/v1/secrets/{made.json()['id']}",
            ]
            for url in urls:
                if url is None:
                    continue
                try:
                    await ada.delete(url)
                except Exception:  # noqa: BLE001 -- teardown is best-effort
                    pass
