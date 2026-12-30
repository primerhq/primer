"""Docker stopped (or switched off) on a machine that is still connected: the machine counts as away, nothing in primer
changes, and the workspaces answer again by themselves. One workspace whose own container is silent is still a miss.

The primer API, hub, registry, probe, runner control and stream code and the workspace runtime are the real ones.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from primer.api.registries.workspace_registry import WorkspaceRegistry
from primer.model.except_ import ConfigError
from primer.model.workspace import Workspace as WorkspaceRow
from primer.model.workspace_refusal import MachineOfflineError
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.runner.policy import KindUnavailable, PolicyRefusal
from primer.workspace.probe import WorkspaceProbeTask
from primer.workspace.runtime.runtime_client import RuntimeClient

from tests.api._machines import database, eventually
from tests.workspace.remote.test_backend import _deps, _joined, _template

DOCKER_DOWN = "Docker is not running on this machine"
SILENT = "The workspace's container does not answer on this machine"


@pytest.fixture
async def storage(tmp_path):
    async with database(tmp_path) as provider:
        yield provider


@pytest.fixture(autouse=True)
def _short_times(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RuntimeClient, "_RECONNECT_DELAYS", (0.05,))
    monkeypatch.setattr(RuntimeClient, "_HEALTH_TIMEOUT_S", 0.3)


@contextlib.asynccontextmanager
async def _workspace(storage, tmp_path: Path) -> AsyncIterator[Any]:
    """A running workspace on a connected machine, its row and one open session: ``(registry, workspaces, handle)``."""
    async with _joined(storage, tmp_path) as (api, workspaces, root):
        registry = WorkspaceRegistry(storage, remote=_deps(api))
        try:
            template = _template(root)
            handle = await (await registry.get_backend("remote-1")).create(template, workspace_id="ws-1")
            await storage.get_storage(WorkspaceRow).create(
                WorkspaceRow(
                    id="ws-1", provider_id="remote-1", template_id=template.id, template_snapshot=template,
                    phase="running", created_at=datetime.now(UTC), runtime_meta=handle.runtime_meta,
                )
            )
            await storage.get_storage(WorkspaceSession).create(
                WorkspaceSession(
                    id="s-1", workspace_id="ws-1", binding=AgentSessionBinding(agent_id="a"),
                    status=SessionStatus.PAUSED, created_at=datetime.now(UTC),
                )
            )
            yield registry, workspaces, handle
        finally:
            await registry.aclose()


async def _break(workspaces: Any, handle: Any, raises: BaseException) -> None:
    """From now on the machine refuses the workspace's stream, the open one drops, and the refusal has been heard."""
    workspaces.runtime_raises = raises
    before = len(workspaces.asked_for_runtime)
    await handle.sandbox._client._ws.close()

    async def refused() -> bool:
        return len(workspaces.asked_for_runtime) >= before + 2  # the second try: the first answer has come back

    await eventually(refused)


async def _ticks(storage, registry: WorkspaceRegistry, count: int = 5) -> WorkspaceRow:
    probe = WorkspaceProbeTask(storage_provider=storage, registry=registry, start_delay_seconds=0)
    for _ in range(count):
        await probe.tick()
    return await storage.get_storage(WorkspaceRow).get("ws-1")


async def _session(storage) -> WorkspaceSession:
    return await storage.get_storage(WorkspaceSession).get("s-1")


@pytest.mark.parametrize(
    "raised",
    [KindUnavailable(DOCKER_DOWN), PolicyRefusal("container.enabled", "Switched off by the owner of this machine")],
    ids=["docker stopped", "switched off"],
)
async def test_the_probe_leaves_everything_alone_while_the_kind_cannot_be_used(storage, tmp_path, raised) -> None:
    async with _workspace(storage, tmp_path) as (registry, workspaces, handle):
        await _break(workspaces, handle, raised)
        row = await _ticks(storage, registry)
        assert (row.phase, row.failure_reason) == ("running", None)
        assert (await _session(storage)).status == SessionStatus.PAUSED
        with pytest.raises(MachineOfflineError, match=f"cannot be used now: {raised}") as refused:
            await registry.get_workspace("ws-1")
        assert refused.value.workspace_id == "ws-1"


async def test_a_silent_container_still_fails_the_workspace(storage, tmp_path) -> None:
    async with _workspace(storage, tmp_path) as (registry, workspaces, handle):
        await _break(workspaces, handle, ConfigError(SILENT))
        row = await _ticks(storage, registry)
        assert row.phase == "failed"
        assert (await _session(storage)).status == SessionStatus.PAUSED, "the container is there: it may answer again"


async def test_the_workspace_answers_again_when_docker_is_back(storage, tmp_path) -> None:
    async with _workspace(storage, tmp_path) as (registry, workspaces, handle):
        await _break(workspaces, handle, KindUnavailable(DOCKER_DOWN))
        workspaces.runtime_raises = None

        async def back() -> bool:
            try:
                again = await registry.get_workspace("ws-1")
            except MachineOfflineError:
                return False
            return await again.ping()

        await eventually(back)


@pytest.mark.parametrize(
    "raised",
    [KindUnavailable(DOCKER_DOWN), PolicyRefusal("container.enabled", "Switched off by the owner of this machine")],
    ids=["docker stopped", "switched off"],
)
async def test_a_delete_while_the_kind_cannot_be_used_changes_nothing(storage, tmp_path, raised) -> None:
    async with _workspace(storage, tmp_path) as (registry, workspaces, _handle):
        workspaces.destroy_raises = raised
        with pytest.raises(MachineOfflineError, match="cannot be used now"):
            await registry.destroy("ws-1")
        assert (await storage.get_storage(WorkspaceRow).get("ws-1")).phase == "running"
        assert (await _session(storage)).status == SessionStatus.PAUSED


async def test_forget_drops_the_row_when_the_machine_cannot_delete(storage, tmp_path) -> None:
    async with _workspace(storage, tmp_path) as (registry, workspaces, _handle):
        workspaces.destroy_raises = KindUnavailable(DOCKER_DOWN)
        await registry.destroy("ws-1", forget=True)
        assert await storage.get_storage(WorkspaceRow).get("ws-1") is None
        assert await _session(storage) is None
