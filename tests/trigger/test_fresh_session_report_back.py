"""A fresh-session subscription can name the session its fired session reports to.

``AgentFreshSubConfig`` and ``GraphFreshSubConfig`` gain ``report_to_session_id``:
when set, the fired session is created with ``report_back`` true and the target
as its ``parent_session_id`` (the report-back feature: a session started with
report_back messages its target when it ends).

Save (create and update, REST and the trigger tools alike): the target session
must exist and the subscription's owner must be allowed to message it - the
same access check ``workspaces__message_session`` applies (full on the target's
workspace) - otherwise a 422 naming the field, and nothing is stored.

Fire: when the target exists and has not ended, the fired session reports to
it; when the target is gone or has ended, the fire STILL creates the session
(without report-back) and logs one WARNING naming the subscription and the
target. A fire never fails on its report target.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest

from primer.model.access import Access
from primer.model.agent import Agent, AgentModel
from primer.model.except_ import ValidationError
from primer.model.principal import PrincipalRef
from primer.model.trigger import (
    AgentFreshSubConfig,
    DelayedTriggerConfig,
    GraphFreshSubConfig,
    Subscription,
    TriggerKind,
)
from primer.model.workspace import Workspace, WorkspaceRuntimeMeta
from pydantic import SecretStr
from primer.model.workspace_session import (
    AgentSessionBinding,
    SessionStatus,
    WorkspaceSession,
)
from primer.trigger.service import (
    ServiceDeps,
    create_subscription,
    create_trigger,
    update_subscription,
)
from primer.trigger.subscribers import DispatchDeps, TriggerFireMetadata
from primer.trigger.subscribers.agent_fresh_session import (
    AgentFreshSessionDispatcher,
)
from primer.trigger.subscribers.graph_fresh_session import (
    GraphFreshSessionDispatcher,
)
from tests.conftest import _FakeStorageProvider

NOW = datetime(2026, 12, 7, tzinfo=timezone.utc)
OWNER = PrincipalRef.system()
NO_ACCESS = PrincipalRef(type="user", id="u-nobody", display="nobody", source="local", user_id="u-nobody")


def _sub(config, sid: str = "sb-rb") -> Subscription:
    return Subscription(
        owner=OWNER, id=sid, trigger_id="tr-rb", config=config,
        parallelism="skip", enabled=True, created_at=NOW,
    )


def _deps(fake_storage_provider, fake_claim_engine, fake_scheduler, fake_workspace_registry) -> DispatchDeps:
    return DispatchDeps(
        fire_metadata=TriggerFireMetadata("tr-rb", TriggerKind.SCHEDULED, False),
        storage_provider=fake_storage_provider,
        claim_engine=fake_claim_engine,
        scheduler=fake_scheduler,
        workspace_registry=fake_workspace_registry,
    )


async def _seed_target(sp, sid: str, workspace_id: str, status=SessionStatus.WAITING) -> WorkspaceSession:
    row = WorkspaceSession(
        id=sid, workspace_id=workspace_id,
        binding=AgentSessionBinding(agent_id="ag-target"),
        status=status, turn_status="idle",
        created_at=NOW,
    )
    await sp.get_storage(WorkspaceSession).create(row)
    return row


def test_the_configs_carry_the_field():
    """Both fresh-session kinds accept ``report_to_session_id``, default None."""
    agent = AgentFreshSubConfig(workspace_id="w1", agent_id="ag1")
    graph = GraphFreshSubConfig(workspace_id="w1", graph_id="g1")
    assert agent.report_to_session_id is None
    assert graph.report_to_session_id is None
    assert AgentFreshSubConfig(
        workspace_id="w1", agent_id="ag1", report_to_session_id="ses-t",
    ).report_to_session_id == "ses-t"
    assert GraphFreshSubConfig(
        workspace_id="w1", graph_id="g1", report_to_session_id="ses-t",
    ).report_to_session_id == "ses-t"


@pytest.mark.asyncio
async def test_save_refuses_a_target_session_that_does_not_exist():
    """422 naming the field: the target session must exist at save."""
    sp = _FakeStorageProvider()
    deps = ServiceDeps(storage_provider=sp)
    trigger = await create_trigger(
        slug="rb-missing", name="Report back", description=None,
        config=DelayedTriggerConfig(fire_at=NOW + timedelta(hours=1)),
        enabled=True, deps=deps,
    )
    with pytest.raises(ValidationError) as excinfo:
        await create_subscription(
            trigger_id=trigger.id,
            config=AgentFreshSubConfig(
                workspace_id="w1", agent_id="ag1", report_to_session_id="ses-nope",
            ),
            owner=None, deps=deps,
        )
    assert "report_to_session_id" in str(excinfo.value)
    assert list(sp.get_storage(Subscription)._data.values()) == []  # noqa: SLF001


@pytest.mark.asyncio
async def test_save_refuses_a_target_the_owner_cannot_message():
    """422 naming the field: messaging needs full on the target's workspace, the
    access check workspaces__message_session applies. The config's OWN workspace
    is seeded with the owner's access so the save's first check passes and the
    report target's check is the one that refuses."""
    sp = _FakeStorageProvider()
    await sp.get_storage(Workspace).create(Workspace(
        id="w1", template_id="tpl-1", provider_id="local-1", created_at=NOW,
        runtime_meta=WorkspaceRuntimeMeta(url="ws://127.0.0.1:5959", token=SecretStr("stub")),
        access=Access(owners=["u-nobody"]),
    ))
    await _seed_target(sp, "ses-t", "w-target")
    deps = ServiceDeps(storage_provider=sp)
    trigger = await create_trigger(
        slug="rb-out-of-access", name="Report back", description=None,
        config=DelayedTriggerConfig(fire_at=NOW + timedelta(hours=1)),
        enabled=True, deps=deps,
    )
    with pytest.raises(ValidationError) as excinfo:
        await create_subscription(
            trigger_id=trigger.id,
            config=AgentFreshSubConfig(
                workspace_id="w1", agent_id="ag1", report_to_session_id="ses-t",
            ),
            owner=NO_ACCESS, deps=deps,
        )
    assert "report_to_session_id" in str(excinfo.value)
    assert list(sp.get_storage(Subscription)._data.values()) == []  # noqa: SLF001


@pytest.mark.asyncio
async def test_update_refuses_a_target_the_new_owner_cannot_message():
    """The config is immutable after create, so the update path's rule is the
    new owner: taking over a subscription whose report target the new owner
    cannot message is refused with the save's own answer (422 naming the
    field), before anything is written."""
    sp = _FakeStorageProvider()
    await sp.get_storage(Workspace).create(Workspace(
        id="w1", template_id="tpl-1", provider_id="local-1", created_at=NOW,
        runtime_meta=WorkspaceRuntimeMeta(url="ws://127.0.0.1:5959", token=SecretStr("stub")),
        access=Access(owners=["u-alice"]),
    ))
    await _seed_target(sp, "ses-t", "w-target")
    deps = ServiceDeps(storage_provider=sp)
    trigger = await create_trigger(
        slug="rb-update", name="Report back", description=None,
        config=DelayedTriggerConfig(fire_at=NOW + timedelta(hours=1)),
        enabled=True, deps=deps,
    )
    sub = await create_subscription(
        trigger_id=trigger.id,
        config=AgentFreshSubConfig(
            workspace_id="w1", agent_id="ag1", report_to_session_id="ses-t",
        ),
        owner=None, deps=deps,
    )
    alice = PrincipalRef(type="user", id="u-alice", display="alice", source="local", user_id="u-alice")
    with pytest.raises(ValidationError) as excinfo:
        await update_subscription(
            trigger_id=trigger.id, subscription_id=sub.id,
            owner=alice, deps=deps,
        )
    assert "report_to_session_id" in str(excinfo.value)


@pytest.mark.asyncio
async def test_save_keeps_a_valid_target():
    """The positive control: a target that exists saves with the field (no owner:
    the access check has nobody to check, as everywhere else in the service)."""
    sp = _FakeStorageProvider()
    await _seed_target(sp, "ses-t", "w-target")
    deps = ServiceDeps(storage_provider=sp)
    trigger = await create_trigger(
        slug="rb-valid", name="Report back", description=None,
        config=DelayedTriggerConfig(fire_at=NOW + timedelta(hours=1)),
        enabled=True, deps=deps,
    )
    sub = await create_subscription(
        trigger_id=trigger.id,
        config=AgentFreshSubConfig(
            workspace_id="w1", agent_id="ag1", report_to_session_id="ses-t",
        ),
        owner=None, deps=deps,
    )
    assert sub.config.report_to_session_id == "ses-t"


@pytest.mark.asyncio
async def test_fire_reports_to_the_target(
    fake_storage_provider, fake_claim_engine, fake_scheduler, fake_workspace_registry,
    seeded_workspace, seeded_agent,
):
    """The target exists and has not ended: the fired session carries report_back
    (its row's parent_session_id is the target)."""
    await _seed_target(fake_storage_provider, "ses-t", seeded_workspace.id)
    res = await AgentFreshSessionDispatcher().dispatch(
        _sub(AgentFreshSubConfig(
            workspace_id=seeded_workspace.id, agent_id=seeded_agent.id,
            report_to_session_id="ses-t",
        )),
        rendered_payload="do the thing",
        fire_context={"trigger_id": "tr-rb", "fired_at": NOW.isoformat()},
        fire_id="fire-rb-1",
        deps=_deps(
            fake_storage_provider, fake_claim_engine, fake_scheduler,
            fake_workspace_registry,
        ),
    )
    assert res.ok and not res.skipped, res.error_message
    fired = await fake_storage_provider.get_storage(WorkspaceSession).get(res.artefact_id)
    assert fired.parent_session_id == "ses-t"


@pytest.mark.asyncio
async def test_fire_proceeds_without_the_report_when_the_target_ended(
    fake_storage_provider, fake_claim_engine, fake_scheduler, fake_workspace_registry,
    seeded_workspace, seeded_agent, caplog,
):
    """A target that ended by fire time: the session is still created (no
    report-back), with ONE warning naming the subscription and the target."""
    await _seed_target(
        fake_storage_provider, "ses-t", seeded_workspace.id, status=SessionStatus.ENDED,
    )
    with caplog.at_level(logging.WARNING, logger="primer.trigger.subscribers.agent_fresh_session"):
        res = await AgentFreshSessionDispatcher().dispatch(
            _sub(AgentFreshSubConfig(
                workspace_id=seeded_workspace.id, agent_id=seeded_agent.id,
                report_to_session_id="ses-t",
            ), sid="sb-ended"),
            rendered_payload="do the thing",
            fire_context={"trigger_id": "tr-rb", "fired_at": NOW.isoformat()},
            fire_id="fire-rb-2",
            deps=_deps(
                fake_storage_provider, fake_claim_engine, fake_scheduler,
                fake_workspace_registry,
            ),
        )
    assert res.ok and not res.skipped, res.error_message
    fired = await fake_storage_provider.get_storage(WorkspaceSession).get(res.artefact_id)
    assert fired.parent_session_id is None
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1, [r.message for r in warnings]
    assert "sb-ended" in warnings[0].message and "ses-t" in warnings[0].message


@pytest.mark.asyncio
async def test_fire_proceeds_without_the_report_when_the_target_is_gone(
    fake_storage_provider, fake_claim_engine, fake_scheduler, fake_workspace_registry,
    seeded_workspace, seeded_agent, caplog,
):
    """A target deleted by fire time: the same graceful path - the session is
    created without report-back, one warning names the subscription and the target."""
    with caplog.at_level(logging.WARNING, logger="primer.trigger.subscribers.agent_fresh_session"):
        res = await AgentFreshSessionDispatcher().dispatch(
            _sub(AgentFreshSubConfig(
                workspace_id=seeded_workspace.id, agent_id=seeded_agent.id,
                report_to_session_id="ses-gone",
            ), sid="sb-gone"),
            rendered_payload="do the thing",
            fire_context={"trigger_id": "tr-rb", "fired_at": NOW.isoformat()},
            fire_id="fire-rb-3",
            deps=_deps(
                fake_storage_provider, fake_claim_engine, fake_scheduler,
                fake_workspace_registry,
            ),
        )
    assert res.ok and not res.skipped, res.error_message
    fired = await fake_storage_provider.get_storage(WorkspaceSession).get(res.artefact_id)
    assert fired.parent_session_id is None
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1, [r.message for r in warnings]
    assert "sb-gone" in warnings[0].message and "ses-gone" in warnings[0].message


@pytest.mark.asyncio
async def test_a_graph_fire_reports_to_the_target_too(
    fake_storage_provider, fake_claim_engine, fake_scheduler, fake_workspace_registry,
    seeded_workspace, seeded_graph,
):
    """The graph kind carries the field the same way."""
    await _seed_target(fake_storage_provider, "ses-t", seeded_workspace.id)
    res = await GraphFreshSessionDispatcher().dispatch(
        _sub(GraphFreshSubConfig(
            workspace_id=seeded_workspace.id, graph_id=seeded_graph.id,
            report_to_session_id="ses-t",
        )),
        rendered_payload="{}",
        fire_context={"trigger_id": "tr-rb", "fired_at": NOW.isoformat()},
        fire_id="fire-rb-4",
        deps=_deps(
            fake_storage_provider, fake_claim_engine, fake_scheduler,
            fake_workspace_registry,
        ),
    )
    assert res.ok and not res.skipped, res.error_message
    fired = await fake_storage_provider.get_storage(WorkspaceSession).get(res.artefact_id)
    assert fired.parent_session_id == "ses-t"