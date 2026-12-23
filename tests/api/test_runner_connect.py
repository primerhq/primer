"""The control connection, ``WS /v1/runners/connect`` (spec 2026-12-22-remote-workspace-provider-design, 5.3 and 5.5)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

import aiohttp
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import SecretStr

from primer.api.app import create_app
from primer.api.config import AppConfig, AuthConfig
from primer.model.runner import (
    PROTOCOL,
    AliveMessage,
    DestroyParams,
    HelloMessage,
    ReportMessage,
    ResultMessage,
    RunnerMachine,
    RunnerReport,
)
from primer.model.scheduler import (
    InMemorySchedulerConfig,
    RuntimeMode,
    SchedulerProviderConfig,
    SchedulerProviderType,
)
from primer.model.workspace import (
    ContainerTemplateConfig,
    Workspace as WorkspaceRow,
    WorkspaceRuntimeMeta,
    WorkspaceTemplate,
)
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.workspace.remote import hub as hub_module
from primer.workspace.remote.hub import MachineCallError
from primer.workspace.remote.proof import mint_internal_ticket, public_key_text, sign_challenge
from primer.workspace.remote.resume import resume_workspace_after_outage

from tests.api._machines import REPORT, Runner, database, eventually, machine, primer, serving

PARAMS = DestroyParams(workspace_id="ws-1")


@pytest.fixture
async def storage(tmp_path):
    async with database(tmp_path) as provider:
        yield provider


@pytest.fixture
async def session():
    async with aiohttp.ClientSession() as http:
        yield http


def _hello(key, nonce: str, **changes) -> str:
    fields = {
        "provider_id": "remote-1",
        "protocol": PROTOCOL,
        "signature": sign_challenge(key, "remote-1", nonce),
        "report": REPORT.model_dump(mode="json"),
        "type": "hello",
        **changes,
    }
    return json.dumps(fields)


async def test_a_good_hello_is_welcomed_and_written(storage, session) -> None:
    key = await machine(storage)
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        row = await api.row()
    assert runner.welcome.connection_id == row.connection_id
    assert row.owner_url == api.url
    assert datetime.now(UTC) - row.last_seen_at < timedelta(seconds=5)
    assert row.report == REPORT
    assert row.online(datetime.now(UTC))


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("wrong key", 4401),
        ("unknown machine", 4401),
        ("signature for another challenge", 4401),
        ("machine without a key", 4401),
        ("other protocol", 4426),
        ("protocol out of range", 4400),
        ("not a hello", 4400),
        ("not json", 4400),
        ("binary", 4400),
        ("too large", 4400),
    ],
)
async def test_each_bad_hello_closes_with_its_code(storage, session, case, code) -> None:
    key = await machine(storage)
    if case == "machine without a key":
        await storage.get_storage(RunnerMachine).patch_if(
            "remote-1", {"public_key": None}, where={"public_key": [public_key_text(key)]}
        )
    async with primer(storage) as api:
        runner, challenge = await Runner.dial(session, api.url)
        nonce = challenge.nonce
        if case == "wrong key":
            await runner.ws.send_str(_hello(Ed25519PrivateKey.generate(), nonce))
        elif case == "unknown machine":
            await runner.ws.send_str(
                _hello(key, nonce, provider_id="remote-2", signature=sign_challenge(key, "remote-2", nonce))
            )
        elif case == "signature for another challenge":
            await runner.ws.send_str(_hello(key, "another-nonce"))
        elif case == "machine without a key":
            await runner.ws.send_str(_hello(key, nonce))
        elif case == "other protocol":
            await runner.ws.send_str(_hello(key, nonce, protocol=PROTOCOL + 1))
        elif case == "protocol out of range":
            await runner.ws.send_str(_hello(key, nonce, protocol=5000))
        elif case == "not a hello":
            await runner.send(AliveMessage())
        elif case == "not json":
            await runner.ws.send_str("{")
        elif case == "binary":
            await runner.ws.send_bytes(_hello(key, nonce).encode())
        else:
            await runner.ws.send_str(_hello(key, nonce) + " " * (1024 * 1024))
        assert await runner.closed() == code
        assert (await api.storage.get_storage(RunnerMachine).get("remote-1")).connection_id is None
        assert not api.hub.connected("remote-1")


async def test_no_hello_in_time_closes(storage, session) -> None:
    await machine(storage)
    async with primer(storage, hello_seconds=0.2) as api:
        runner, _ = await Runner.dial(session, api.url)
        assert await runner.closed() == 4400


@pytest.mark.parametrize("frame", ["second hello", "welcome", "bad report", "too large"])
async def test_a_bad_frame_after_the_welcome_closes_with_4400(storage, session, frame) -> None:
    key = await machine(storage)
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        if frame == "second hello":
            await runner.ws.send_str(_hello(key, "n"))
        elif frame == "welcome":
            await runner.send(runner.welcome)
        elif frame == "bad report":
            await runner.ws.send_str('{"type": "report", "report": {"surprise": 1}}')
        else:
            await runner.ws.send_str('{"type": "alive"}' + " " * (1024 * 1024))
        assert await runner.closed() == 4400


async def test_a_call_answers_with_the_runners_value(storage, session) -> None:
    key = await machine(storage)
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        calling = asyncio.create_task(api.hub.call("remote-1", "destroy", PARAMS, timeout=5))
        call = await runner.call()
        assert (call.method, call.params) == ("destroy", {"workspace_id": "ws-1"})
        # An answer to a call nobody made changes nothing.
        await runner.send(ResultMessage(id="made-up", ok=True))
        await runner.answer(call, {"instance_id": "c-1"})
        assert await calling == {"instance_id": "c-1"}


@pytest.mark.parametrize("code", ["not_found", "refused", "unavailable", "failed"])
async def test_a_refused_call_carries_the_runners_code(storage, session, code) -> None:
    key = await machine(storage)
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        calling = asyncio.create_task(api.hub.call("remote-1", "destroy", PARAMS, timeout=5))
        await runner.refuse(await runner.call(), code, "the machine says no")
        with pytest.raises(MachineCallError) as refused:
            await calling
    assert (refused.value.code, refused.value.message) == (code, "the machine says no")


async def test_a_call_to_a_machine_that_cannot_answer_is_unreachable(storage, session) -> None:
    key = await machine(storage)
    async with primer(storage) as api:
        with pytest.raises(MachineCallError) as none:
            await api.hub.call("remote-1", "destroy", PARAMS, timeout=5)
        runner = await Runner.connect(session, api.url, key)
        with pytest.raises(MachineCallError) as silent:
            await api.hub.call("remote-1", "destroy", PARAMS, timeout=0.2)
        await runner.call()
        calling = asyncio.create_task(api.hub.call("remote-1", "destroy", PARAMS, timeout=30))
        await runner.call()
        await runner.ws.close()
        with pytest.raises(MachineCallError) as dropped:
            async with asyncio.timeout(5):  # at once, not at the call's own 30 s
                await calling
    assert {error.value.code for error in (none, silent, dropped)} == {"unreachable"}


async def test_the_owner_keeps_the_row_true(storage, session) -> None:
    key = await machine(storage)
    address = ["http://first.example"]
    async with primer(storage, owner_url=lambda _url: address[0], heartbeat_seconds=0.05) as api:
        runner = await Runner.connect(session, api.url, key)
        first = await api.row()
        assert first.owner_url == "http://first.example"
        address[0] = "http://second.example"

        async def moved() -> bool:
            await runner.send(AliveMessage())
            row = await api.row()
            return row.owner_url == "http://second.example" and row.last_seen_at > first.last_seen_at

        await eventually(moved)
        changed = RunnerReport(runner_version="1.0.0", os="Linux 6", arch="x86_64", workspace_ids=["ws-1"])
        await runner.send(ReportMessage(report=changed))

        async def reported() -> bool:
            return (await api.row()).report == changed

        await eventually(reported)


async def test_a_quiet_connection_stops_counting_as_seen(storage, session) -> None:
    key = await machine(storage)
    async with primer(storage, heartbeat_seconds=0.05, quiet_seconds=0.15) as api:
        runner = await Runner.connect(session, api.url, key)
        await asyncio.sleep(0.4)
        seen = (await api.row()).last_seen_at
        await asyncio.sleep(0.3)
        assert (await api.row()).last_seen_at == seen
        assert api.hub.connected("remote-1") and not runner.ws.closed


async def test_a_clean_close_clears_the_connection(storage, session) -> None:
    key = await machine(storage)
    async with primer(storage) as api:
        runner = await Runner.connect(session, api.url, key)
        await runner.ws.close()

        async def cleared() -> bool:
            return (await api.row()).connection_id is None

        await eventually(cleared)
        assert not api.hub.connected("remote-1")


async def test_a_newer_connection_supersedes_the_older_one(storage, session) -> None:
    key = await machine(storage)
    async with primer(storage) as api:
        older = await Runner.connect(session, api.url, key)
        newer = await Runner.connect(session, api.url, key)
        assert await older.closed() == 4409
        assert (await api.row()).connection_id == newer.welcome.connection_id
        calling = asyncio.create_task(api.hub.call("remote-1", "destroy", PARAMS, timeout=5))
        await newer.answer(await newer.call())
        assert await calling == {}


async def test_across_two_processes_the_newer_connection_wins(storage, session) -> None:
    key = await machine(storage)
    async with primer(storage, heartbeat_seconds=0.05) as first, primer(storage, heartbeat_seconds=0.05) as second:
        older = await Runner.connect(session, first.url, key)
        waiting = asyncio.create_task(first.hub.call("remote-1", "destroy", PARAMS, timeout=30))
        await older.call()
        newer = await Runner.connect(session, second.url, key)
        assert await older.closed() == 4409
        with pytest.raises(MachineCallError):
            async with asyncio.timeout(5):
                await waiting
        row = await second.row()
    assert (row.connection_id, row.owner_url) == (newer.welcome.connection_id, second.url)


async def test_a_removed_key_closes_the_connection_with_4410(storage, session) -> None:
    key = await machine(storage)
    async with primer(storage, heartbeat_seconds=0.05) as api:
        runner = await Runner.connect(session, api.url, key)
        await storage.get_storage(RunnerMachine).patch_if(
            "remote-1", {"public_key": None, "connection_id": None}, where={"public_key": [public_key_text(key)]}
        )
        assert await runner.closed() == 4410


async def test_drop_closes_at_once_and_fails_what_waits(storage, session) -> None:
    key = await machine(storage)
    async with primer(storage) as api:  # the heartbeat is 15 s: this is not it
        runner = await Runner.connect(session, api.url, key)
        calling = asyncio.create_task(api.hub.call("remote-1", "destroy", PARAMS, timeout=30))
        await runner.call()
        await api.hub.drop("remote-1", 4410)
        assert await runner.closed() == 4410
        with pytest.raises(MachineCallError):
            async with asyncio.timeout(5):
                await calling


async def test_shutting_down_closes_every_connection_at_once(storage, session, monkeypatch) -> None:
    """A peer that is slow to close costs its time once, not once for each machine."""
    keys = [await machine(storage, f"remote-{n}") for n in range(4)]
    closing = hub_module._close

    async def slow(websocket, code, reason="") -> None:
        await asyncio.sleep(0.5)
        await closing(websocket, code, reason)

    async with primer(storage) as api:
        runners = [await Runner.connect(session, api.url, key, f"remote-{n}") for n, key in enumerate(keys)]
        monkeypatch.setattr(hub_module, "_close", slow)
        started = asyncio.get_running_loop().time()
        await api.hub.aclose()
        assert asyncio.get_running_loop().time() - started < 1.5
        assert [await runner.closed() for runner in runners] == [1001] * 4


async def test_on_connected_hears_of_each_connection(storage, session) -> None:
    key = await machine(storage)
    heard: list[str] = []

    async def connected(provider_id: str) -> None:
        heard.append(provider_id)

    async with primer(storage) as api:
        api.hub.on_connected = connected
        runner = await Runner.connect(session, api.url, key)

        async def told() -> bool:
            return heard == ["remote-1"]

        await eventually(told)
        assert not runner.ws.closed


async def test_with_login_off_and_an_encryption_key_a_call_still_works(tmp_path, session, monkeypatch) -> None:
    """A ticket needs a signing secret, which the lifespan used to skip resolving in exactly this setup."""
    async with database(tmp_path) as storage:
        monkeypatch.setattr("primer.api.app._build_storage_provider", lambda _cfg: storage)
        config = AppConfig(
            runtime_mode=RuntimeMode.API_PLUS_WORKER,
            scheduler=None,
            auth=AuthConfig(enabled=False),
            encryption_key=SecretStr("made-up-encryption-key-0123456789"),
        )
        app = create_app(config)
        async with app.router.lifespan_context(app):
            assert app.state.session_secret is None, "what app.state holds does not change"
            key = await machine(storage)
            async with serving(app) as url:
                app.state.machine_hub.owner_url = lambda: url
                runner = await Runner.connect(session, url, key)
                ticket = mint_internal_ticket(app.state.machine_hub.secret, "remote-1", "ws-1", "destroy")

                async def destroy() -> tuple[int, dict]:
                    async with session.post(
                        f"{url}/v1/internal/runners/remote-1/calls",
                        headers={"Authorization": f"Bearer {ticket}"},
                        json={"method": "destroy", "params": {"workspace_id": "ws-1"}, "timeout": 5},
                    ) as answer:
                        return answer.status, await answer.json()

                asking = asyncio.create_task(destroy())
                await runner.answer(await runner.call())
                assert await asking == (200, {"ok": True, "value": {}})
                await runner.ws.close()


async def test_a_machine_that_returns_resumes_the_sessions_it_paused(tmp_path, session, monkeypatch) -> None:
    """The lifespan wires the hub's connect callback to ``resume_after_outage``, and the health check's to the
    per-workspace half of it."""
    async with database(tmp_path) as storage:
        monkeypatch.setattr("primer.api.app._build_storage_provider", lambda _cfg: storage)
        config = AppConfig(
            runtime_mode=RuntimeMode.API,
            scheduler=SchedulerProviderConfig(
                provider=SchedulerProviderType.IN_MEMORY, config=InMemorySchedulerConfig(),
            ),
            auth=AuthConfig(enabled=False),
            encryption_key=SecretStr("made-up-encryption-key-0123456789"),
        )
        app = create_app(config)
        async with app.router.lifespan_context(app):
            assert app.state.workspace_probe._on_remote_answered.func is resume_workspace_after_outage
            key = await machine(storage)
            template = WorkspaceTemplate(
                id="t-1", provider_id="remote-1", description="t", backend=ContainerTemplateConfig(),
            )
            await storage.get_storage(WorkspaceRow).create(
                WorkspaceRow(
                    id="ws-1", provider_id="remote-1", template_id="t-1", template_snapshot=template,
                    phase="running", created_at=datetime.now(UTC),
                    runtime_meta=WorkspaceRuntimeMeta(url="remote://remote-1/ws-1", token=""),
                )
            )
            sessions = storage.get_storage(WorkspaceSession)
            await sessions.create(
                WorkspaceSession(
                    id="s-1", workspace_id="ws-1", binding=AgentSessionBinding(agent_id="a"),
                    status=SessionStatus.PAUSED, workspace_refusal="machine 'office-pc' is offline",
                    created_at=datetime.now(UTC),
                )
            )
            async with serving(app) as url:
                app.state.machine_hub.owner_url = lambda: url
                runner = await Runner.connect(session, url, key)

                async def resumed() -> bool:
                    return (await sessions.get("s-1")).status == SessionStatus.RUNNING

                await eventually(resumed)
                await runner.ws.close()


async def test_a_connect_callback_that_fails_is_logged_and_the_machine_stays(storage, session, caplog) -> None:
    key = await machine(storage)

    async def broken(provider_id: str) -> None:
        raise ConnectionError("made up")

    async with primer(storage) as api:
        api.hub.on_connected = broken
        runner = await Runner.connect(session, api.url, key)

        async def logged() -> bool:
            return "a task of the machine hub ended with ConnectionError" in caplog.text

        await eventually(logged)
        assert not runner.ws.closed
