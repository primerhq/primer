"""T104 (GR-6, D16): the per-session cleanup is one helper; destroying a workspace deletes its sessions; an optional, default-off sweep deletes ENDED
sessions past `session_retention_days` in bounded batches."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from primer.api.config import AppConfig
from primer.model.canvas import SessionCanvas
from primer.model.except_ import NotFoundError
from primer.model.workspace_refusal import MachineOfflineError
from primer.model.provider import SqliteConfig
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.storage.sqlite import SqliteStorageProvider

NOW = datetime(2026, 11, 1, tzinfo=UTC)


@pytest.fixture
async def sp(tmp_path):
    provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "s.sqlite"))
    await provider.initialize()
    yield provider
    await provider.aclose()


async def _session(
    sp, sid: str, *, status=SessionStatus.ENDED, ended_days_ago: float | None = 40, workspace="ws-1", parent=None,
):
    row = WorkspaceSession(
        id=sid, workspace_id=workspace, binding=AgentSessionBinding(agent_id="agent-a"), status=status, created_at=NOW - timedelta(days=60),
        ended_at=None if ended_days_ago is None else NOW - timedelta(days=ended_days_ago), parent_session_id=parent,
    )
    await sp.get_storage(WorkspaceSession).create(row)
    await sp.get_storage(SessionCanvas).create(SessionCanvas(id=sid, workspace_id=workspace))


async def _ids(sp) -> set[str]:
    from primer.model.storage import OffsetPage

    return {s.id for s in (await sp.get_storage(WorkspaceSession).list(OffsetPage(offset=0, length=200))).items}


def test_the_config_knob_exists_and_is_off_by_default():
    assert AppConfig.model_fields["session_retention_days"].default is None
    assert AppConfig(session_retention_days=14).session_retention_days == 14
    with pytest.raises(ValueError):
        AppConfig(session_retention_days=0)


async def test_the_helper_removes_the_session_and_what_hangs_off_it(sp):
    from primer.session.purge import delete_session_rows

    await _session(sp, "s-1")
    await delete_session_rows(sp, "s-1")
    assert await _ids(sp) == set()
    assert await sp.get_storage(SessionCanvas).get("s-1") is None


@pytest.mark.parametrize("slot_fails", [False, True])
async def test_the_helper_takes_the_sessions_own_to_do_list_and_no_other_file(sp, slot_fails):
    from primer.session.purge import delete_session_rows

    files = {"todos/s-1.todo", "todos/s-2.todo", "workspace.todo"}

    class _Workspace:
        async def remove_session(self, session_id):
            if slot_fails:
                raise RuntimeError("the slot is stuck")

        async def delete_file(self, path):
            files.remove(path)

    class _Registry:
        async def get_workspace(self, workspace_id):
            return _Workspace()

    await _session(sp, "s-1")
    await delete_session_rows(sp, "s-1", workspace_registry=_Registry(), workspace_id="ws-1")
    assert files == {"todos/s-2.todo", "workspace.todo"}
    assert await _ids(sp) == set()


async def test_the_sweep_deletes_only_ended_sessions_past_the_window(sp):
    from primer.session.purge import sweep_ended_sessions

    await _session(sp, "old", ended_days_ago=40)
    await _session(sp, "recent", ended_days_ago=3)
    await _session(sp, "waiting", status=SessionStatus.WAITING, ended_days_ago=None)
    await _session(sp, "no-end-stamp", ended_days_ago=None)
    assert await sweep_ended_sessions(sp, retention_days=30, batch=50, now=NOW) == 1
    assert await _ids(sp) == {"recent", "waiting", "no-end-stamp"}


async def test_the_sweep_is_bounded_per_tick_and_the_knob_unset_deletes_nothing(sp):
    from primer.session.purge import sweep_ended_sessions

    for i in range(5):
        await _session(sp, f"old-{i}", ended_days_ago=40 + i)
    assert await sweep_ended_sessions(sp, retention_days=None, batch=2, now=NOW) == 0
    assert len(await _ids(sp)) == 5
    assert await sweep_ended_sessions(sp, retention_days=30, batch=2, now=NOW) == 2
    assert len(await _ids(sp)) == 3
    assert await sweep_ended_sessions(sp, retention_days=30, batch=2, now=NOW) == 2
    assert await sweep_ended_sessions(sp, retention_days=30, batch=2, now=NOW) == 1
    assert await _ids(sp) == set()


async def test_the_sweeper_is_a_leader_task_that_ticks_the_sweep(sp):
    from primer.bus.scheduler_tasks import SessionRetentionSweeper
    from primer.int.coordinator import ROLE_SESSION_RETENTION

    await _session(sp, "old", ended_days_ago=40)
    sweeper = SessionRetentionSweeper(storage_provider=sp, retention_days=30, batch=10)
    assert sweeper.role == ROLE_SESSION_RETENTION
    assert await sweeper.sweep_once(now=NOW) == 1


async def test_destroying_a_workspace_deletes_its_sessions_after_ending_them(sp, monkeypatch):
    from primer.workspace import session_reconcile
    from primer.session.purge import purge_workspace_sessions

    await _session(sp, "a", status=SessionStatus.WAITING, ended_days_ago=None, workspace="ws-gone")
    await _session(sp, "b", ended_days_ago=1, workspace="ws-gone")
    await _session(sp, "other", workspace="ws-keep")
    assert await purge_workspace_sessions(sp, "ws-gone") == 2
    assert await _ids(sp) == {"other"}
    assert await sp.get_storage(SessionCanvas).get("a") is None and await sp.get_storage(SessionCanvas).get("other") is not None


@pytest.mark.parametrize("how", ["sweep", "workspace destroy"])
async def test_a_clean_up_moves_the_children_up_and_deletes_none_in_use(sp, how):
    """lead -> a -> b -> kid, with ``a`` and ``b`` removed by the clean-up: ``kid`` stays and hangs under ``lead``."""
    from primer.session.purge import purge_workspace_sessions, sweep_ended_sessions

    await _session(sp, "lead", status=SessionStatus.WAITING, ended_days_ago=None, workspace="ws-keep")
    await _session(sp, "a", workspace="ws-gone", parent="lead")
    await _session(sp, "b", workspace="ws-gone", parent="a")
    await _session(sp, "kid", status=SessionStatus.WAITING, ended_days_ago=None, workspace="ws-keep", parent="b")

    if how == "sweep":
        assert await sweep_ended_sessions(sp, retention_days=30, batch=50, now=NOW) == 2
    else:
        assert await purge_workspace_sessions(sp, "ws-gone") == 2

    assert await _ids(sp) == {"lead", "kid"}
    assert (await sp.get_storage(WorkspaceSession).get("kid")).parent_session_id == "lead"


async def test_a_parent_deleted_at_the_same_time_leaves_no_child_under_it(sp, monkeypatch):
    """The parent goes after this delete read its own row and before it moved its child."""
    from primer.session import purge

    for sid, above in (("top", None), ("parent", "top"), ("s", "parent"), ("kid", "s")):
        await _session(sp, sid, parent=above)
    real, raced = purge._children_of, []

    async def and_the_parent_goes(sessions, ids):
        if ids == ["s"] and not raced:
            raced.append(True)
            await purge.delete_session_rows(sp, "parent")
        return await real(sessions, ids)

    monkeypatch.setattr(purge, "_children_of", and_the_parent_goes)

    await purge.delete_session_rows(sp, "s")

    assert await _ids(sp) == {"top", "kid"}
    assert (await sp.get_storage(WorkspaceSession).get("kid")).parent_session_id == "top"


async def test_destroy_ends_the_sessions_then_deletes_them_and_the_row(sp, monkeypatch):
    """The registry's destroy: reconcile (ends open sessions as ``workspace_lost``, as before), then delete the workspace's sessions, then the row."""
    from primer.api.registries.workspace_registry import WorkspaceRegistry
    from primer.model.workspace import (
        LocalWorkspaceConfig, Workspace, WorkspaceProvider, WorkspaceProviderType, WorkspaceRuntimeMeta,
    )
    from primer.workspace import session_reconcile

    await sp.get_storage(WorkspaceProvider).create(
        WorkspaceProvider(id="local-1", provider=WorkspaceProviderType.LOCAL, config=LocalWorkspaceConfig(root_path="/tmp/primer-t104"))
    )
    await sp.get_storage(Workspace).create(Workspace(
        id="ws-gone", template_id="t", provider_id="local-1", created_at=NOW, runtime_meta=WorkspaceRuntimeMeta(url="ws://x", token="t"),
    ))
    await _session(sp, "open", status=SessionStatus.WAITING, ended_days_ago=None, workspace="ws-gone")
    await _session(sp, "done", workspace="ws-gone")

    class _Backend:
        async def initialize(self) -> None: ...
        async def check_reachable(self) -> None: ...
        async def destroy(self, workspace_id: str) -> None: ...
        async def aclose(self) -> None: ...

    reconciled: list[str] = []
    real = session_reconcile.reconcile_sessions_to_workspace_lost

    async def spy(storage_provider, workspace_id):
        out = await real(storage_provider, workspace_id)
        row = await storage_provider.get_storage(WorkspaceSession).get("open")
        reconciled.append(f"{row.status.value}:{row.ended_reason}")
        return out

    monkeypatch.setattr("primer.api.registries.workspace_registry.reconcile_sessions_to_workspace_lost", spy)
    registry = WorkspaceRegistry(sp, factory=lambda provider: _Backend())
    await registry.destroy("ws-gone")

    assert reconciled == ["ended:workspace_lost"]              # ended with the same reason as before ...
    assert await _ids(sp) == set()                             # ... then deleted with the workspace
    assert await sp.get_storage(Workspace).get("ws-gone") is None


class _Machines:
    """A workspace registry stand-in: the workspaces on an offline machine cannot be reached."""

    def __init__(self, *offline: str) -> None:
        self.offline = set(offline)

    async def check_reachable(self, workspace_id: str) -> None:
        await asyncio.sleep(0)  # yields, so a sweep that never ends can still be timed out
        if workspace_id in self.offline:
            raise MachineOfflineError("mac-mini", last_seen_at=None)

    async def get_workspace(self, workspace_id: str):
        raise NotFoundError(f"workspace {workspace_id!r} not found")


async def test_the_sweep_keeps_sessions_on_an_offline_machine_for_a_later_sweep(sp):
    from primer.session.purge import sweep_ended_sessions

    # More than two pages of kept rows: a sweep that reads a page of them again never ends.
    for n in range(250):
        await _session(sp, f"away-{n}", workspace="ws-away", ended_days_ago=60)
    for n in range(3):
        await _session(sp, f"here-{n}", workspace="ws-here")
    machines = _Machines("ws-away")

    def sweep():
        return asyncio.wait_for(sweep_ended_sessions(sp, retention_days=30, batch=1000, workspace_registry=machines), 30)

    assert await sweep() == 3
    assert await sp.get_storage(WorkspaceSession).get("here-0") is None
    assert await sp.get_storage(WorkspaceSession).get("away-249") is not None

    machines.offline.clear()

    assert await sweep() == 250
    assert await _ids(sp) == set()
