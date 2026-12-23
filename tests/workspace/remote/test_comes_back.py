"""Sessions come back by themselves after an outage (spec 5.9): the handle asks the machine again at once, and the
health check resumes what paused while the machine stayed connected.

The primer API, hub, registry, probe, runner control and stream code and the workspace runtime are the real ones.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from primer.api.registries.workspace_registry import WorkspaceRegistry
from primer.model.workspace import (
    ContainerWorkspaceConfig,
    ContainerConnectionSocket,
    ContainerReachabilityHostPort,
    LocalWorkspaceConfig,
    Workspace as WorkspaceRow,
    WorkspaceProvider,
    WorkspaceProviderType,
    WorkspaceRuntimeMeta,
)
from primer.model.workspace_refusal import MachineOfflineError
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.runner.policy import KindUnavailable
from primer.workspace.probe import WorkspaceProbeTask
from primer.workspace.remote.resume import resume_after_outage, resume_workspace_after_outage
from primer.workspace.runtime.runtime_client import RuntimeClient

from tests._support.remote_machine import MachineStandIn, runtime_server
from tests.api._machines import database, eventually, machine, primer, running
from tests.workspace.remote.test_backend import _deps, _template

DOWN = "Docker is not running on this machine"


@pytest.fixture
async def storage(tmp_path):
    async with database(tmp_path) as provider:
        yield provider


class _Scheduler:
    def __init__(self) -> None:
        self.enqueued: list[str] = []

    async def enqueue(self, session_id: str) -> None:
        self.enqueued.append(session_id)


@contextlib.asynccontextmanager
async def _setup(storage, tmp_path: Path) -> AsyncIterator[Any]:
    """A primer API, a joined machine that is not connected yet, and a registry: ``(api, key, stand_in, registry)``."""
    root = tmp_path / "ws"
    root.mkdir()
    async with runtime_server(root) as url, primer(storage) as api:
        key = await machine(storage)
        registry = WorkspaceRegistry(storage, remote=_deps(api))
        try:
            yield api, key, MachineStandIn(url), registry
        finally:
            await registry.aclose()


async def _workspace(storage, registry: WorkspaceRegistry, tmp_path: Path) -> Any:
    """A running workspace on the connected machine, with its row; the registry holds its handle."""
    template = _template(tmp_path / "ws")
    handle = await (await registry.get_backend("remote-1")).create(template, workspace_id="ws-1")
    await storage.get_storage(WorkspaceRow).create(
        WorkspaceRow(
            id="ws-1", provider_id="remote-1", template_id=template.id, template_snapshot=template, phase="running",
            created_at=datetime.now(UTC), runtime_meta=handle.runtime_meta,
        )
    )
    return handle


async def _paused(storage, session_id: str, workspace_id: str = "ws-1", **changes: Any) -> None:
    """A session as a turn leaves it when its workspace was refused."""
    row = WorkspaceSession(
        id=session_id, workspace_id=workspace_id, binding=AgentSessionBinding(agent_id="a"),
        status=SessionStatus.PAUSED, workspace_refusal="machine 'mac-mini' is offline", created_at=datetime.now(UTC),
    )
    await storage.get_storage(WorkspaceSession).create(row.model_copy(update=changes))


async def _status(storage, session_id: str) -> SessionStatus:
    return (await storage.get_storage(WorkspaceSession).get(session_id)).status


async def _refused(registry: WorkspaceRegistry) -> str | None:
    """What ``get`` refuses the workspace with now, or None."""
    try:
        await registry.get_workspace("ws-1")
    except MachineOfflineError as exc:
        return exc.message
    return None


async def _drop_and_be_refused(registry: WorkspaceRegistry, handle: Any) -> None:
    await handle.sandbox._client._ws.close()

    async def refused() -> bool:
        return await _refused(registry) is not None

    await eventually(refused)


def _probe(storage, registry: Any, resume: Any) -> WorkspaceProbeTask:
    return WorkspaceProbeTask(
        storage_provider=storage, registry=registry, start_delay_seconds=0, on_remote_answered=resume
    )


def _resume(storage, scheduler: _Scheduler) -> Any:
    return partial(resume_workspace_after_outage, storage_provider=storage, scheduler=scheduler)


async def test_a_machine_that_comes_back_is_used_at_once_by_the_sessions_it_resumes(storage, tmp_path) -> None:
    """With the real reconnect delays: the handle must not go on refusing until its next try is due."""
    async with _setup(storage, tmp_path) as (api, key, stand_in, registry):
        scheduler = _Scheduler()
        turns: list[object] = []

        async def on_connected(provider_id: str) -> None:
            await resume_after_outage(provider_id, storage_provider=storage, scheduler=scheduler)
            try:  # the resumed turn asks for its workspace at once
                turns.append(await (await registry.get_workspace("ws-1")).ping())
            except MachineOfflineError as exc:
                turns.append(exc.message)

        async with running(api, key, tmp_path, stand_in):
            handle = await _workspace(storage, registry, tmp_path)
        await _drop_and_be_refused(registry, handle)  # the machine is gone
        await _paused(storage, "s-1")
        await asyncio.sleep(3.5)  # the real back-off has tried at 1 s and 3 s; the next try is due at 7 s
        api.hub.on_connected = on_connected
        async with running(api, key, tmp_path, stand_in):
            async with asyncio.timeout(2):
                while not turns:
                    await asyncio.sleep(0.02)
            assert turns == [True]
            assert await _status(storage, "s-1") == SessionStatus.RUNNING


async def test_docker_back_resumes_its_sessions_at_the_next_health_check(storage, tmp_path) -> None:
    async with _setup(storage, tmp_path) as (api, key, stand_in, registry):
        async with running(api, key, tmp_path, stand_in):
            handle = await _workspace(storage, registry, tmp_path)
            stand_in.runtime_raises = KindUnavailable(DOWN)
            await _drop_and_be_refused(registry, handle)
            await _paused(storage, "s-1")
            stand_in.runtime_raises = None  # Docker is back: the machine never reconnected and reported nothing new
            scheduler = _Scheduler()
            await _probe(storage, registry, _resume(storage, scheduler)).tick()
            assert scheduler.enqueued == ["s-1"]
            assert await _status(storage, "s-1") == SessionStatus.RUNNING


async def test_many_callers_while_refused_ask_the_machine_once(
    storage, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(RuntimeClient, "_RECONNECT_DELAYS", (0.05, 3600.0))  # one try by itself, then no more
    async with _setup(storage, tmp_path) as (api, key, stand_in, registry):
        async with running(api, key, tmp_path, stand_in):
            handle = await _workspace(storage, registry, tmp_path)
            stand_in.runtime_raises = KindUnavailable(DOWN)
            await _drop_and_be_refused(registry, handle)
            await asyncio.sleep(0.3)  # past the client's own try
            for raises in (KindUnavailable(DOWN), None):
                stand_in.runtime_raises = raises
                stand_in.runtime_waits.clear()
                before = len(stand_in.asked_for_runtime)
                asking = [asyncio.create_task(_refused(registry)) for _ in range(10)]
                await asyncio.sleep(0.3)  # every caller is waiting on the answer
                stand_in.runtime_waits.set()
                answers = await asyncio.gather(*asking)
                assert len(stand_in.asked_for_runtime) == before + 1
                assert all(answer is None for answer in answers) if raises is None else all(DOWN in a for a in answers)


async def test_a_kind_that_stays_down_is_asked_once_a_time_and_says_why_it_is_down_now(
    storage, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(RuntimeClient, "_RECONNECT_DELAYS", (0.05, 3600.0))
    async with _setup(storage, tmp_path) as (api, key, stand_in, registry):
        async with running(api, key, tmp_path, stand_in):
            handle = await _workspace(storage, registry, tmp_path)
            stand_in.runtime_raises = KindUnavailable(DOWN)
            await _drop_and_be_refused(registry, handle)
            await asyncio.sleep(0.3)
            for why in ("the first reason", "another reason"):
                stand_in.runtime_raises = KindUnavailable(why)
                assert why in await _refused(registry)
            before = len(stand_in.asked_for_runtime)
            probe = _probe(storage, registry, _resume(storage, _Scheduler()))
            for _ in range(5):
                await probe.tick()
            await asyncio.sleep(0.3)
            assert len(stand_in.asked_for_runtime) == before + 5


class _Answering:
    """A registry whose every workspace answers its health check."""

    async def get_workspace(self, workspace_id: str) -> "_Answering":
        return self

    async def ping(self) -> bool:
        return True


async def _rows(storage) -> None:
    """One running workspace each on a remote, a local and a container provider."""
    await machine(storage)
    others = {
        "local-1": (WorkspaceProviderType.LOCAL, LocalWorkspaceConfig(root_path="/nowhere")),
        "docker-1": (
            WorkspaceProviderType.CONTAINER,
            ContainerWorkspaceConfig(
                runtime="docker", connection=ContainerConnectionSocket(socket_path=""),
                reachability=ContainerReachabilityHostPort(bind_host="127.0.0.1"),
            ),
        ),
    }
    for provider_id, (kind, config) in others.items():
        await storage.get_storage(WorkspaceProvider).create(
            WorkspaceProvider(id=provider_id, provider=kind, config=config)
        )
    for workspace_id, provider_id in (("ws-remote", "remote-1"), ("ws-local", "local-1"), ("ws-docker", "docker-1")):
        await storage.get_storage(WorkspaceRow).create(
            WorkspaceRow(
                id=workspace_id, provider_id=provider_id, template_id="t", phase="running",
                created_at=datetime.now(UTC), runtime_meta=WorkspaceRuntimeMeta(url="ws://127.0.0.1:1/", token="t"),
            )
        )


async def test_only_remote_workspaces_are_looked_at_and_a_persons_pause_stays(storage) -> None:
    await _rows(storage)
    await _paused(storage, "s-person", "ws-remote", pause_requested=True)
    await _paused(storage, "s-local", "ws-local")
    looked: list[str] = []
    scheduler = _Scheduler()
    resume = _resume(storage, scheduler)

    async def counted(workspace_id: str) -> None:
        looked.append(workspace_id)
        await resume(workspace_id)

    await _probe(storage, _Answering(), counted).tick()
    assert looked == ["ws-remote"]
    assert scheduler.enqueued == []
    assert await _status(storage, "s-person") == SessionStatus.PAUSED


async def test_a_resume_that_fails_is_logged_and_is_no_miss(storage, caplog: pytest.LogCaptureFixture) -> None:
    await _rows(storage)

    async def broken(workspace_id: str) -> None:
        raise ConnectionError("made up")

    probe = _probe(storage, _Answering(), broken)
    with caplog.at_level(logging.WARNING, logger="primer.workspace.probe"):
        for _ in range(4):
            await probe.tick()
    row = await storage.get_storage(WorkspaceRow).get("ws-remote")
    assert (row.phase, row.last_probe_ok) == ("running", True)
    assert "ws-remote" in caplog.text and "made up" in caplog.text
