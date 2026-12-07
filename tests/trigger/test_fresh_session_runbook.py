"""A trigger's fresh session carries a runbook and a priority (spec 7.9).

``AgentFreshSubConfig`` may name a system runbook page and a priority. On
save, the runbook path is validated the way a session create validates it
(422 outside runbooks/, 404 for a missing page), so a schedule cannot fail
every night on a typo. On fire, the fresh session is seeded with the page
text verbatim and the priority rides the fire as an override of the agent
default; an omitted priority keeps the agent's default. A page removed
after save fails the fire with an error naming the page, visible in the
trigger's last fire error, and the trigger is not disabled.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from primer.model.agent import Agent, AgentModel
from primer.model.access import Access
from primer.model.collection import Document
from primer.model.except_ import NotFoundError, ValidationError
from primer.model.principal import PrincipalRef
from primer.model.trigger import (
    AgentFreshSubConfig,
    DelayedTriggerConfig,
    Subscription,
    Trigger,
    TriggerKind,
)
from primer.model.wiki import WIKI_STAMP_ID, WikiStamp
from primer.model.workspace_session import WorkspaceSession
from primer.trigger.dispatch import fire_trigger
from primer.trigger.service import (
    ServiceDeps,
    create_subscription,
    create_trigger,
)
from primer.trigger.subscribers import DispatchDeps, TriggerFireMetadata
from primer.trigger.subscribers.agent_fresh_session import (
    AgentFreshSessionDispatcher,
)
from tests.conftest import _FakeStorageProvider

PAGE = "runbooks/harvest-memories"
BODY = (
    "Harvest what primer has learned about a person.\n\n"
    "# Harvest memories\n\n"
    "1. Read the watermark.\n"
)
STAMP_HASH = "ef" * 32
NOW = datetime(2026, 12, 7, tzinfo=timezone.utc)
_OWNER = PrincipalRef.system()


async def _seed_page(sp, path: str, body: str) -> Document:
    """One document entity + content row at the page path (the wiki's write shape)."""
    slug = path.rsplit("/", 1)[1]
    doc = Document(
        collection_id="system",
        slug=slug,
        path=path,
        title=slug,
        meta={"kind": "page", "summary": "seed"},
    )
    await sp.get_storage(Document).create(doc)
    await sp.get_content_store().upsert(
        document_id=doc.id, collection_id="system", path=path, content=body,
    )
    return doc


async def _seed_stamp(sp, content_hash: str = STAMP_HASH) -> None:
    await sp.get_storage(WikiStamp).create(
        WikiStamp(
            id=WIKI_STAMP_ID, app_version="0.0-test", content_hash=content_hash,
            written_at=NOW,
        ),
    )


def _sub(workspace_id, agent_id, **config_over) -> Subscription:
    return Subscription(
        owner=_OWNER,
        id="sb-hv",
        trigger_id="tr-hv",
        config=AgentFreshSubConfig(
            workspace_id=workspace_id, agent_id=agent_id, **config_over,
        ),
        parallelism="skip",
        enabled=True,
        created_at=NOW,
    )


def _deps(
    fake_storage_provider, fake_claim_engine, fake_scheduler,
    fake_workspace_registry,
) -> DispatchDeps:
    return DispatchDeps(
        fire_metadata=TriggerFireMetadata("tr-hv", TriggerKind.SCHEDULED, False),
        storage_provider=fake_storage_provider,
        claim_engine=fake_claim_engine,
        scheduler=fake_scheduler,
        workspace_registry=fake_workspace_registry,
    )


@pytest.mark.asyncio
async def test_fire_seeds_the_runbook_and_records_the_ref(
    fake_storage_provider, fake_claim_engine, fake_scheduler,
    fake_workspace_registry, seeded_workspace, seeded_agent,
):
    """The fresh session opens with the page text and records path + hash."""
    await _seed_page(fake_storage_provider, PAGE, BODY)
    await _seed_stamp(fake_storage_provider)
    res = await AgentFreshSessionDispatcher().dispatch(
        _sub(seeded_workspace.id, seeded_agent.id, base_runbook=PAGE),
        rendered_payload="harvest the week",
        fire_context={"trigger_id": "tr-hv", "fired_at": NOW.isoformat()},
        fire_id="fire-tr-hv-1",
        deps=_deps(
            fake_storage_provider, fake_claim_engine, fake_scheduler,
            fake_workspace_registry,
        ),
    )
    assert res.ok and not res.skipped, res.error_message
    sess = await fake_storage_provider.get_storage(WorkspaceSession).get(
        res.artefact_id,
    )
    assert sess is not None
    assert sess.base_prompt.startswith(BODY[:60])
    assert sess.base_runbook is not None
    assert sess.base_runbook.path == PAGE
    assert sess.base_runbook.wiki_content_hash == STAMP_HASH


@pytest.mark.asyncio
async def test_fire_priority_lands_on_the_session(
    fake_storage_provider, fake_claim_engine, fake_scheduler,
    fake_workspace_registry, seeded_workspace, seeded_agent,
):
    """The config's priority overrides the agent default on the fired session."""
    res = await AgentFreshSessionDispatcher().dispatch(
        _sub(seeded_workspace.id, seeded_agent.id, priority=7),
        rendered_payload="harvest the week",
        fire_context={"trigger_id": "tr-hv"},
        fire_id="fire-tr-hv-2",
        deps=_deps(
            fake_storage_provider, fake_claim_engine, fake_scheduler,
            fake_workspace_registry,
        ),
    )
    assert res.ok and not res.skipped, res.error_message
    sess = await fake_storage_provider.get_storage(WorkspaceSession).get(
        res.artefact_id,
    )
    assert sess.priority == 7


@pytest.mark.asyncio
async def test_fire_without_priority_keeps_the_agent_default(
    fake_storage_provider, fake_claim_engine, fake_scheduler,
    fake_workspace_registry, seeded_workspace,
):
    """An omitted priority keeps today's behaviour (the agent default)."""
    agent = Agent(
        access=Access(public=True),
        id="ag-default",
        description="seeded agent with a default priority",
        model=AgentModel(profile_id="p--m"),
        default_priority=5,
    )
    await fake_storage_provider.get_storage(Agent).create(agent)
    res = await AgentFreshSessionDispatcher().dispatch(
        _sub(seeded_workspace.id, agent.id),
        rendered_payload="harvest the week",
        fire_context={"trigger_id": "tr-hv"},
        fire_id="fire-tr-hv-3",
        deps=_deps(
            fake_storage_provider, fake_claim_engine, fake_scheduler,
            fake_workspace_registry,
        ),
    )
    assert res.ok and not res.skipped, res.error_message
    sess = await fake_storage_provider.get_storage(WorkspaceSession).get(
        res.artefact_id,
    )
    assert sess.priority == agent.default_priority == 5


async def test_save_refuses_a_path_outside_runbooks():
    """422: a path outside runbooks/ is refused at save, nothing is stored."""
    sp = _FakeStorageProvider()
    deps = ServiceDeps(storage_provider=sp)
    trigger = await create_trigger(
        slug="hv-bad-path",
        name="Harvest",
        description=None,
        config=DelayedTriggerConfig(fire_at=NOW + timedelta(hours=1)),
        enabled=True,
        deps=deps,
    )
    with pytest.raises(ValidationError):
        await create_subscription(
            trigger_id=trigger.id,
            config=AgentFreshSubConfig(
                workspace_id="w1", agent_id="ag1", base_runbook="runbooks/../x",
            ),
            owner=None,
            deps=deps,
        )
    subs = list(sp.get_storage(Subscription)._data.values())  # noqa: SLF001
    assert subs == []


async def test_save_refuses_a_missing_page():
    """404: a well-formed path with no stored page is refused at save."""
    sp = _FakeStorageProvider()
    deps = ServiceDeps(storage_provider=sp)
    trigger = await create_trigger(
        slug="hv-missing-page",
        name="Harvest",
        description=None,
        config=DelayedTriggerConfig(fire_at=NOW + timedelta(hours=1)),
        enabled=True,
        deps=deps,
    )
    with pytest.raises(NotFoundError):
        await create_subscription(
            trigger_id=trigger.id,
            config=AgentFreshSubConfig(
                workspace_id="w1", agent_id="ag1",
                base_runbook="runbooks/never-written",
            ),
            owner=None,
            deps=deps,
        )
    subs = list(sp.get_storage(Subscription)._data.values())  # noqa: SLF001
    assert subs == []


async def test_save_keeps_a_valid_runbook_and_priority():
    """The positive control: a stored page saves, and both fields ride along."""
    sp = _FakeStorageProvider()
    await _seed_page(sp, PAGE, BODY)
    deps = ServiceDeps(storage_provider=sp)
    trigger = await create_trigger(
        slug="hv-valid-save",
        name="Harvest",
        description=None,
        config=DelayedTriggerConfig(fire_at=NOW + timedelta(hours=1)),
        enabled=True,
        deps=deps,
    )
    sub = await create_subscription(
        trigger_id=trigger.id,
        config=AgentFreshSubConfig(
            workspace_id="w1", agent_id="ag1", base_runbook=PAGE, priority=42,
        ),
        owner=None,
        deps=deps,
    )
    assert sub.config.base_runbook == PAGE
    assert sub.config.priority == 42


@pytest.mark.asyncio
async def test_fire_fails_naming_the_page_when_it_is_removed_after_save(
    fake_storage_provider, fake_claim_engine, fake_scheduler,
    fake_workspace_registry, seeded_workspace, seeded_agent,
):
    """A page gone after save fails the fire, naming the page; nothing is
    created and the subscription is not disabled."""
    doc = await _seed_page(fake_storage_provider, PAGE, BODY)
    await fake_storage_provider.get_storage(Subscription).create(
        _sub(seeded_workspace.id, seeded_agent.id, base_runbook=PAGE),
    )
    await fake_storage_provider.get_storage(Document).delete(doc.id)
    res = await AgentFreshSessionDispatcher().dispatch(
        _sub(seeded_workspace.id, seeded_agent.id, base_runbook=PAGE),
        rendered_payload="harvest the week",
        fire_context={"trigger_id": "tr-hv"},
        fire_id="fire-tr-hv-4",
        deps=_deps(
            fake_storage_provider, fake_claim_engine, fake_scheduler,
            fake_workspace_registry,
        ),
    )
    assert res.ok is False
    assert res.error_code == "dispatch_failed"
    assert PAGE in (res.error_message or "")
    sessions = list(
        fake_storage_provider.get_storage(WorkspaceSession)._data.values()
    )  # noqa: SLF001
    assert sessions == []
    sub = await fake_storage_provider.get_storage(Subscription).get("sb-hv")
    assert sub is not None and sub.enabled is True


@pytest.mark.asyncio
async def test_removed_page_surfaces_in_the_trigger_last_fire_error(
    fake_storage_provider, fake_claim_engine, fake_scheduler,
    fake_workspace_registry, seeded_workspace, seeded_agent,
):
    """The fire failure is visible in the trigger's last fire error."""
    doc = await _seed_page(fake_storage_provider, PAGE, BODY)
    deps = ServiceDeps(storage_provider=fake_storage_provider)
    trigger = await create_trigger(
        slug="hv-fired",
        name="Harvest",
        description=None,
        config=DelayedTriggerConfig(fire_at=NOW + timedelta(hours=1)),
        enabled=True,
        deps=deps,
    )
    await create_subscription(
        trigger_id=trigger.id,
        config=AgentFreshSubConfig(
            workspace_id=seeded_workspace.id, agent_id=seeded_agent.id,
            base_runbook=PAGE,
        ),
        owner=_OWNER,
        deps=deps,
    )
    await fake_storage_provider.get_storage(Document).delete(doc.id)
    await fire_trigger(
        trigger_id=trigger.id,
        scheduled_for=None,
        deps=DispatchDeps(
            storage_provider=fake_storage_provider,
            claim_engine=fake_claim_engine,
            scheduler=fake_scheduler,
            workspace_registry=fake_workspace_registry,
        ),
    )
    trigger = await fake_storage_provider.get_storage(Trigger).get(trigger.id)
    assert trigger.last_fire_error is not None
    assert PAGE in trigger.last_fire_error
