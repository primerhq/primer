"""A session's result is relayed to its channel binding, opening the thread only on the first post.

A stub executor runs one turn offline against a captured adapter: exactly one post, the final text, and no start ack,
which would open an empty thread for every bound session.
"""

from __future__ import annotations

import os
from typing import Any

import pytest
from pydantic import SecretStr

from primer.bus.in_memory import InMemoryEventBus
from primer.channel.dispatcher import ChannelDispatcher
from primer.channel.reply_binding import SESSION_REPLY_BINDING_KEY
from primer.int.claim import ClaimKind, Lease
from primer.model.chat import Done, TextDelta
from primer.model.workspace import (
    Workspace,
    WorkspaceChannelLink,
    WorkspaceRuntimeMeta,
)
from primer.model.workspace_session import (
    AgentSessionBinding,
    SessionStatus,
    WorkspaceSession,
)
from primer.session.dispatch import SessionDispatchDeps, run_one_session_turn
from tests._support.channel_offline import OfflineChannelRegistry
from tests._support.clock import utc_now as _now
from tests._support.fake_workspaces import AppendOnlyWorkspaceIO as _FakeWorkspaceIO


pytestmark = pytest.mark.skipif(
    not os.getenv("PRIMER_RUN_E2E"),
    reason="in-process e2e journey; set PRIMER_RUN_E2E=1 to run",
)


def _make_lease(session_id: str) -> Lease:
    now = _now()
    return Lease(
        kind=ClaimKind.SESSION, entity_id=session_id, claimed_by="worker-1",
        claimed_at=now, expires_at=now, attempt_count=1, last_error=None,
    )


class _FakeWorkspace:
    """The registry's workspace as the relay reads it: ``read_file`` over ``state_path``, like every real backend."""

    state_path = ".state"

    def __init__(self, io: _FakeWorkspaceIO) -> None:
        self._io = io

    async def read_file(self, path: str) -> bytes:
        session_id = path.split("/")[-2]
        return self._io._data.get((session_id, "messages.jsonl"), b"")  # noqa: SLF001


class _WorkspaceRegistry:
    def __init__(self, workspace: _FakeWorkspace) -> None:
        self._workspace = workspace

    async def get_workspace(self, workspace_id: str) -> _FakeWorkspace:
        return self._workspace


class _StreamingExecutor:
    """Streams a short assistant message then ends with a clean stop."""

    last_done_reason = "stop"

    async def invoke(self, messages: list[Any], **kwargs: Any):
        yield TextDelta(text="All ", index=0)
        yield TextDelta(text="finished.", index=0)
        yield Done(stop_reason="stop", raw_reason="stop")


class _SilentExecutor:
    """Completes cleanly and says nothing, like a background session."""

    last_done_reason = "stop"

    async def invoke(self, messages: list[Any], **kwargs: Any):
        if False:  # pragma: no cover - generator with no yields
            yield None
        yield Done(stop_reason="stop", raw_reason="stop")


@pytest.mark.asyncio
async def test_channel_session_lifecycle_relay_journey() -> None:
    from tests.conftest import _FakeStorageProvider

    sp = _FakeStorageProvider()

    # No standing binding on the workspace, so the session's own binding is the only path.
    ws = Workspace(
        id="ws-lr",
        template_id="tpl-lr",
        provider_id="wp-lr",
        created_at=_now(),
        runtime_meta=WorkspaceRuntimeMeta(
            url="ws://localhost:5959",
            token=SecretStr("runtime-token"),
        ),
    )
    await sp.get_storage(Workspace).create(ws)

    # The session carries the session-scoped reply binding the inbound router
    # would stamp on a channel-triggered session.
    session = WorkspaceSession(
        id="s-lr",
        workspace_id="ws-lr",
        binding=AgentSessionBinding(agent_id="ag-lr"),
        status=SessionStatus.RUNNING,
        created_at=_now(),
        turn_status="running",
        turn_no=0,
        metadata={SESSION_REPLY_BINDING_KEY: {"channel_id": "ch-sess"}},
    )
    await sp.get_storage(WorkspaceSession).create(session)

    registry = OfflineChannelRegistry(sp)
    dispatcher = ChannelDispatcher(registry=registry)

    bus = InMemoryEventBus()
    await bus.initialize()
    try:
        async def _build_executor(_session: WorkspaceSession):
            return _StreamingExecutor()

        io = _FakeWorkspaceIO()
        deps = SessionDispatchDeps(
            storage_provider=sp,
            workspace_io=io,
            event_bus=bus,
            build_executor=_build_executor,
            channel_dispatcher=dispatcher,
            workspace_registry=_WorkspaceRegistry(_FakeWorkspace(io)),
        )

        outcome = await run_one_session_turn(_make_lease(session.id), deps)
    finally:
        await bus.aclose()

    assert outcome.success is True
    assert outcome.park is None

    adapter = registry.adapters["ch-sess"]
    posted = adapter.posted
    # Exactly one post, the final result; no ack before it.
    assert len(posted) == 1, [p.prompt for p in posted]
    assert posted[-1].kind == "inform"
    assert posted[-1].prompt == "All finished."


@pytest.mark.asyncio
async def test_silent_session_in_bound_workspace_opens_no_thread() -> None:
    """A silent background session in a workspace with a standing binding opens no thread."""
    from tests.conftest import _FakeStorageProvider

    sp = _FakeStorageProvider()

    # Workspace-standing binding: shared by every session in this workspace.
    ws = Workspace(
        id="ws-silent",
        template_id="tpl-s",
        provider_id="wp-s",
        created_at=_now(),
        runtime_meta=WorkspaceRuntimeMeta(
            url="ws://localhost:5959",
            token=SecretStr("runtime-token"),
        ),
        reply_binding=WorkspaceChannelLink(channel_id="ch-standing"),
    )
    await sp.get_storage(Workspace).create(ws)

    # An ordinary background session: NO session-scoped reply binding.
    session = WorkspaceSession(
        id="s-silent",
        workspace_id="ws-silent",
        binding=AgentSessionBinding(agent_id="ag-s"),
        status=SessionStatus.RUNNING,
        created_at=_now(),
        turn_status="running",
        turn_no=0,
        metadata={},
    )
    await sp.get_storage(WorkspaceSession).create(session)

    registry = OfflineChannelRegistry(sp)
    dispatcher = ChannelDispatcher(registry=registry)

    bus = InMemoryEventBus()
    await bus.initialize()
    try:
        async def _build_executor(_session: WorkspaceSession):
            return _SilentExecutor()

        io = _FakeWorkspaceIO()
        deps = SessionDispatchDeps(
            storage_provider=sp,
            workspace_io=io,
            event_bus=bus,
            build_executor=_build_executor,
            channel_dispatcher=dispatcher,
            workspace_registry=_WorkspaceRegistry(_FakeWorkspace(io)),
        )

        outcome = await run_one_session_turn(_make_lease(session.id), deps)
    finally:
        await bus.aclose()

    assert outcome.success is True
    assert outcome.park is None

    assert registry.adapters == {}
