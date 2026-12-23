"""A remote machine in a deployment of several processes.

Two API processes and one worker over one Postgres, the real ``primer-runner`` with a stand-in for Docker, and a load
balancer between the runner and the APIs. The runner's control connection goes to the first API while it is up and every
stream it opens is taken to the second, so a turn on the worker reaches the machine through all three. Then the first API
stops while a command runs. Its command is stopped, its session is never lost with the workspace, and new work goes on
within 90 s. With the runner back at once the turn finishes, its agent having seen the error. With the runner held off for
longer than a turn waits for its machine, the session ends failed, its row says the machine was offline, and it restarts.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from tests._support.mock_llm import Rule
from tests._support.mock_llm_fixtures import mock_llm  # noqa: F401  (a fixture)
from tests._support.remote_machine import alive, end_group, until
from tests._support.remote_processes import Proxy, Runner
from tests._support.runs import make_scripted_agent, start_agent_session, wait_completed, wait_for_status
from tests.distributed.cluster import TestCluster

pytestmark = pytest.mark.distributed

_PROVIDER = "made-up-machine"
_TEMPLATE = "made-up-template"
_WORKSPACE = "ws-remote-dist"
_LIMIT_SECONDS = 90.0  # how soon work goes on once an API process has stopped and the runner can reach primer
_NOT_BACK_YET = ("/errors/machine-offline", "/errors/workspace-unreachable")  # the refusals to try again after


async def _listening(port: int) -> bool:
    try:
        _, writer = await asyncio.open_connection("127.0.0.1", port)
    except OSError:
        return False
    writer.close()
    return True


async def _turn_done(api: httpx.AsyncClient, session_id: str, *, timeout_s: float = 60.0) -> None:
    """The session's turn is over and did not fail: a plain agent session then rests, it does not end."""
    body = await wait_completed(api, session_id, timeout_s=timeout_s)
    keys = ("initial_instructions", "status", "session_state", "ended_reason", "ended_detail", "last_turn_error", "turn_no")
    assert body.get("session_state") == "parked" and body.get("last_turn_error") is None, {k: body.get(k) for k in keys}


class _Balancer(Proxy):
    """Control and join go to the first API that is up, the runner's streams to the last one."""

    def __init__(self, ports: list[int]) -> None:
        super().__init__(ports[0])
        self.ports = ports
        self.streams_to: list[int] = []
        self.held = False  # while set, the runner cannot reach primer at all

    async def target_for(self, request_line: bytes) -> int:
        up = [] if self.held else [port for port in self.ports if await _listening(port)]
        if not up:
            raise OSError("nothing to forward to")
        if b"/v1/runners/streams" not in request_line:
            return up[0]
        self.streams_to.append(up[-1])
        return up[-1]


@pytest_asyncio.fixture
async def cluster(postgres_container: str, db_schema: str, tmp_path: Path) -> AsyncIterator[TestCluster]:
    home = tmp_path / "home"
    home.mkdir()
    made = TestCluster(
        postgres_url=postgres_container, api_count=2, worker_count=1, start_port=8440, schema=db_schema,
        env_overrides={
            # Loopback, so each API advertises an address the others reach; a home of its own, no cluster, quiet logs.
            "PRIMER_HOST": "127.0.0.1", "PRIMER_LOG_LEVEL": "warning", "HOME": str(home),
            "PRIMER_HOME_DIR": str(home / "primer"), "KUBECONFIG": "/nonexistent/none", "HF_HUB_OFFLINE": "1",
        },
    )
    await made.start()
    try:
        yield made
    finally:
        await made.stop()


@pytest_asyncio.fixture
async def machine(cluster: TestCluster, tmp_path: Path) -> AsyncIterator[tuple[_Balancer, Runner]]:
    """A machine joined through the balancer and online, with its runner process."""
    balancer = _Balancer([handle.port for handle in cluster.apis])
    await balancer.start()
    runner = Runner(tmp_path)
    try:
        await cluster.authenticate()
        async with cluster.client(0) as api:
            row = {"id": _PROVIDER, "provider": "remote", "config": {"kind": "remote", "machine_name": "test machine"}}
            (await api.post("/v1/workspace_providers", json=row)).raise_for_status()
            token = (await api.post(f"/v1/workspace_providers/{_PROVIDER}/join_token")).json()["token"]
            await runner.join(f"http://127.0.0.1:{balancer.port}", token)
            runner.process.start()

            async def online() -> bool:
                if runner.process.ended():
                    raise AssertionError(f"the runner ended:\n{runner.process.text()[-3000:]}")
                body = (await api.get(f"/v1/workspace_providers/{_PROVIDER}/machine")).json()
                kinds = (body.get("report") or {}).get("kinds", [])
                return body.get("status") == "online" and any(k["kind"] == "container" and k["available"] for k in kinds)

            await until(online, 40.0, "the machine to be online")
        yield balancer, runner
    finally:
        with contextlib.suppress(Exception):
            await runner.process.stop(seconds=10)
        await balancer.aclose()
        for record in (runner.docker / "containers").glob("*.json"):
            end_group(json.loads(record.read_text())["pid"])


@pytest.mark.timeout(240)
@pytest.mark.parametrize("held_off", [False, True], ids=["runner-back-at-once", "runner-held-off"])
async def test_work_goes_on_when_the_api_holding_the_machine_stops(
    cluster: TestCluster, machine: tuple[_Balancer, Runner], mock_llm, tmp_path: Path, held_off: bool,  # noqa: F811
) -> None:
    balancer, runner = machine
    registry, llm_url = mock_llm
    suffix = uuid.uuid4().hex[:8]
    scenario = f"scripted:{suffix}"
    files = tmp_path / "machine-workspace"

    def _exec(command: str) -> dict:
        return {"emit_tool": "workspace__exec", "emit_args": {"command": command, "description": "scripted"}}

    cut_off = "before the command finished"  # what an agent is told about a command whose connection dropped
    rules = [
        # A restarted session still holds the cut-off call's result, so its new input has to be told apart from it.
        Rule(when_last_user_contains="again", when_last_tool_result_contains=cut_off, **_exec("echo four > again.txt")),
        Rule(when_tool_result=True, emit_text="done"),
        Rule(when_last_user_contains="first", **_exec("echo one > first.txt")),
        Rule(when_last_user_contains="slow", **_exec("echo $$ > started && exec sleep 600")),  # outlives the test
        Rule(when_last_user_contains="after", **_exec("echo three > after.txt")),
        Rule(when_last_user_contains="again", **_exec("echo four > again.txt")),
    ]
    started = files / "started"
    async with cluster.client(0) as api:
        api.timeout = httpx.Timeout(60.0)
        agent = await make_scripted_agent(api, registry, llm_url, suffix=suffix, scenario=scenario, rules=rules)
        backend = {"kind": "container", "workdir": str(files)}
        template = {"id": _TEMPLATE, "description": "on the machine", "provider_id": _PROVIDER, "backend": backend}
        (await api.post("/v1/workspace_templates", json=template)).raise_for_status()
        (await api.post("/v1/workspaces", json={"template_id": _TEMPLATE, "id": _WORKSPACE})).raise_for_status()

        opened = len(balancer.streams_to)
        first = await start_agent_session(api, workspace_id=_WORKSPACE, agent_id=agent["agent_id"], instructions="first")
        await _turn_done(api, first)
        assert (files / "first.txt").read_text() == "one\n"
        # The worker's stream to the workspace was taken to the second API, which passed it to the first.
        assert set(balancer.streams_to[opened:]) == {cluster.apis[1].port}, balancer.streams_to

        slow = await start_agent_session(api, workspace_id=_WORKSPACE, agent_id=agent["agent_id"], instructions="slow")
        await until(lambda: started.exists() and started.read_text().strip(), 60.0, "the slow command to start")
        command = int(started.read_text())
        assert alive(command)  # the control for the check that it is stopped

    balancer.held = held_off
    stopped_at = reachable_at = time.monotonic()
    await cluster.kill(cluster.apis[0].name, signal.SIGTERM)

    async with cluster.client(1) as api:
        api.timeout = httpx.Timeout(30.0)
        await until(lambda: not alive(command), 30.0, "the cut-off command to be stopped")
        if held_off:
            # The machine is still away when the turn's records are written, and after the turn has waited for it.
            body = await wait_for_status(api, slow, "ended", timeout_s=_LIMIT_SECONDS)
            assert (body.get("ended_reason"), body.get("ended_detail")) == ("failed", "machine_offline"), body
            assert (body.get("last_turn_error") or {}).get("code") == "machine_offline", body
            balancer.held = False
            reachable_at = time.monotonic()  # the runner still sleeps out its redial pause after this
        else:
            # The turn waited for its machine and finished: its agent was told why the command was cut off, not
            # given an exit code.
            await _turn_done(api, slow, timeout_s=_LIMIT_SECONDS)
            told = [
                str(message["content"])
                for request in registry.requests
                if request.get("model") == scenario
                for message in request.get("messages", [])
                if message.get("role") == "tool"
            ]
            assert any(cut_off in content for content in told), told

        binding = {"kind": "agent", "agent_id": agent["agent_id"]}
        new_session = {"binding": binding, "initial_instructions": "after", "auto_start": True}
        after: list[str] = []

        async def took_a_session() -> bool:
            # Refused as offline or unreachable until the runner is connected to the second API.
            made = await api.post(f"/v1/workspaces/{_WORKSPACE}/sessions", json=new_session)
            if made.status_code == 503 and made.json()["type"] in _NOT_BACK_YET:
                return False
            assert made.status_code == 201, made.text
            after.append(made.json()["id"])
            return True

        await until(took_a_session, _LIMIT_SECONDS, "the machine to take a new session")
        await until((files / "after.txt").exists, _LIMIT_SECONDS, "a new turn to run a command on the machine")
        recovered = time.monotonic() - reachable_at
        since_stop = time.monotonic() - stopped_at
        print(f"work went on {since_stop:.1f} s after the API stopped, {recovered:.1f} s after it could (held off: {held_off})")
        assert recovered < _LIMIT_SECONDS
        await _turn_done(api, after[0], timeout_s=_LIMIT_SECONDS)

        if held_off:
            restart = f"/v1/workspaces/{_WORKSPACE}/sessions/{slow}/restart"
            (await api.post(restart, json={"input": "again"})).raise_for_status()
            await until((files / "again.txt").exists, _LIMIT_SECONDS, "the restarted session to run a command")
            await _turn_done(api, slow, timeout_s=_LIMIT_SECONDS)
            assert (files / "again.txt").read_text() == "four\n"
