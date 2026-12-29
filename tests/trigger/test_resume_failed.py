"""A ``resume_failed`` subscription restarts the sessions that ended because something failed, and no other.

``restart_session`` itself has its own tests and an end to end journey; here it is replaced by one that notes the call.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pydantic
import pytest

import primer.trigger.subscribers.resume_failed as rf
from primer.access.person import person_from_ref
from primer.model.access import Access
from primer.model.except_ import ConflictError, ValidationError
from primer.model.principal import PrincipalRef
from primer.model.storage import OffsetPage
from primer.model.trigger import DelayedTriggerConfig, ResumeFailedSubConfig, Subscription
from primer.model.user import User
from primer.model.workspace import Workspace, WorkspaceRuntimeMeta
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from primer.trigger.dispatch import fire_trigger
from primer.trigger.reach import subscriptions_in_reach
from primer.trigger.service import ServiceDeps, create_subscription, create_trigger, update_subscription
from primer.trigger.subscribers import DispatchDeps
from tests.conftest import _FakeStorageProvider

NOW = datetime.now(UTC)
ALICE = PrincipalRef(type="user", id="u-alice", display="alice", role="user", source="local")
BOSS = PrincipalRef(type="user", id="u-boss", display="boss", role="admin", source="local")


class _Stage:
    """Two workspaces, ``ws-1`` of alice and ``ws-2`` of somebody else, and what a fire restarted."""

    def __init__(self) -> None:
        self.sp = _FakeStorageProvider()
        self.sessions = self.sp.get_storage(WorkspaceSession)
        self.restarted: list[str] = []
        self.calls: list[dict] = []
        self.raises: dict[str, Exception] = {}
        self._made = 0

    async def setup(self) -> None:
        for ref in (ALICE, BOSS):
            await self.sp.get_storage(User).create(User(id=ref.id, username=ref.display, created_at=NOW, role=ref.role))
        for wid, owner in (("ws-1", ALICE), ("ws-2", BOSS)):
            await self.sp.get_storage(Workspace).create(Workspace(
                id=wid, template_id="t", provider_id="p", created_at=NOW, access=Access(owners=[owner.id]),
                runtime_meta=WorkspaceRuntimeMeta(url=f"ws://{wid}", token="t"),
            ))

    async def session(
        self, sid: str, *, parent: str | None = None, wid: str = "ws-1", reason: str | None = "failed",
        status: SessionStatus = SessionStatus.ENDED, by: PrincipalRef = ALICE,
    ) -> None:
        self._made += 1
        await self.sessions.create(WorkspaceSession(
            id=sid, workspace_id=wid, binding=AgentSessionBinding(agent_id="ag"), status=status, ended_reason=reason,
            parent_session_id=parent, turn_status="idle", created_at=NOW + timedelta(seconds=self._made), initiated_by=by,
        ))

    async def change(self, sid: str, **fields) -> None:
        row = await self.sessions.get(sid)
        await self.sessions.update(row.model_copy(update=fields))

    async def restart(self, **kw) -> None:
        sid = kw["session_id"]
        if sid in self.raises:
            raise self.raises[sid]
        await self.change(sid, status=SessionStatus.RUNNING, ended_reason=None)
        self.restarted.append(sid)
        self.calls.append(kw)

    async def subscribe(self, owner: PrincipalRef = ALICE, **target: str) -> str:
        """Save a trigger with one subscription on ``target``; the trigger's id."""
        deps = ServiceDeps(storage_provider=self.sp)
        trigger = await create_trigger(
            slug="resume", name="Resume", description=None, config=DelayedTriggerConfig(fire_at=NOW + timedelta(hours=1)),
            enabled=True, owner=owner, person=person_from_ref(owner), deps=deps,
        )
        await create_subscription(trigger_id=trigger.id, config=ResumeFailedSubConfig(**target), owner=owner, deps=deps)
        return trigger.id

    async def fire(self, trigger_id: str) -> dict:
        fired = await fire_trigger(trigger_id=trigger_id, scheduled_for=None, deps=DispatchDeps(
            storage_provider=self.sp, claim_engine=object(), scheduler=object(), workspace_registry=object(),
        ))
        [result] = fired.results
        return result


@pytest.fixture
async def stage(monkeypatch) -> _Stage:
    made = _Stage()
    await made.setup()
    monkeypatch.setattr(rf, "restart_session", made.restart)
    return made


@pytest.mark.parametrize("target", [{}, {"session_id": "s", "workspace_id": "w"}, {"session_id": ""}])
def test_a_config_names_one_target(target):
    with pytest.raises(pydantic.ValidationError):
        ResumeFailedSubConfig(**target)


async def test_the_unset_target_is_not_served(stage):
    await stage.session("s-1")
    await stage.subscribe(session_id="s-1")
    [sub] = (await _subs(stage)).values()
    assert sub.model_dump(mode="json")["config"] == {"kind": "resume_failed", "session_id": "s-1"}


async def _subs(stage: _Stage) -> dict[str, Subscription]:
    page = await stage.sp.get_storage(Subscription).find(None, OffsetPage(offset=0, length=10))
    return {row.id: row for row in page.items}


async def test_a_session_and_everything_below_it_is_resumed_without_a_message(stage):
    await stage.session("root", reason="completed")
    await stage.session("child", parent="root")
    await stage.session("grandchild", parent="child")
    await stage.session("elsewhere")
    result = await stage.fire(await stage.subscribe(session_id="root"))
    assert stage.restarted == ["child", "grandchild"]
    assert (result["ok"], result["skipped"], result["artefact_id"]) == (True, False, "child")
    assert all(c["instruction"] is None and c["human_intent"] is False for c in stage.calls)


async def test_a_workspace_resumes_only_its_own_and_reads_every_page(stage, monkeypatch):
    monkeypatch.setattr(rf, "_PAGE", 2)
    for n in range(5):
        await stage.session(f"s-{n}")
    await stage.session("other", wid="ws-2", by=BOSS)
    await stage.fire(await stage.subscribe(workspace_id="ws-1"))
    assert stage.restarted == [f"s-{n}" for n in range(5)]


@pytest.mark.parametrize("target", [{"session_id": "s-1"}, {"workspace_id": "ws-1"}])
@pytest.mark.parametrize(("status", "reason"), [
    (SessionStatus.ENDED, "completed"), (SessionStatus.ENDED, "cancelled"), (SessionStatus.ENDED, "workspace_lost"),
    (SessionStatus.PAUSED, None), (SessionStatus.WAITING, None), (SessionStatus.RUNNING, None), (SessionStatus.CREATED, None),
])
async def test_what_did_not_fail_is_left_alone(stage, target, status, reason):
    await stage.session("s-1", status=status, reason=reason)
    before = await stage.sessions.get("s-1")
    result = await stage.fire(await stage.subscribe(**target))
    assert (result["ok"], result["skipped"], result["error_code"]) == (True, True, "skipped_nothing_failed")
    assert await stage.sessions.get("s-1") == before


async def test_a_second_fire_does_not_restart_what_runs_again(stage):
    await stage.session("s-1")
    trigger_id = await stage.subscribe(session_id="s-1")
    await stage.fire(trigger_id)
    assert (await stage.fire(trigger_id))["error_code"] == "skipped_nothing_failed"
    assert stage.restarted == ["s-1"]


async def test_one_finished_since_it_was_found_is_left_alone(stage, monkeypatch):
    await stage.session("s-1")
    trigger_id = await stage.subscribe(session_id="s-1")
    find = rf._failed_sessions

    async def _then_it_finishes(sub, deps):
        rows = await find(sub, deps)
        await stage.change("s-1", ended_reason="completed")
        return rows

    monkeypatch.setattr(rf, "_failed_sessions", _then_it_finishes)
    assert (await stage.fire(trigger_id))["error_code"] == "skipped_not_resumable"
    assert stage.restarted == []


async def test_a_deleted_session_is_a_skip(stage):
    await stage.session("s-1")
    trigger_id = await stage.subscribe(session_id="s-1")
    await stage.sessions.delete("s-1")
    result = await stage.fire(trigger_id)
    assert (result["ok"], result["error_code"]) == (True, "skipped_session_missing")


async def test_only_what_the_owner_may_drive_is_resumed(stage):
    await stage.session("root")
    await stage.session("not-mine", parent="root", wid="ws-2")
    await stage.session("above-me", parent="root", by=BOSS)
    await stage.session("mine", parent="root")
    assert (await stage.fire(await stage.subscribe(session_id="root")))["ok"] is True
    assert stage.restarted == ["root", "mine"]


@pytest.mark.parametrize("above", ["creator", "asker"])
async def test_a_session_above_the_fire_is_refused(stage, above):
    await stage.session("s-1", by=BOSS if above == "creator" else ALICE)
    if above == "asker":
        await stage.change("s-1", turn_person=BOSS)
    result = await stage.fire(await stage.subscribe(session_id="s-1"))
    assert (result["ok"], result["error_code"], stage.restarted) == (False, "resume_refused", [])


async def test_a_refusal_does_not_name_a_workspace_the_reader_may_not_know(stage):
    await stage.session("root", reason="completed")
    await stage.session("not-mine", parent="root", wid="ws-2")
    result = await stage.fire(await stage.subscribe(session_id="root"))
    assert result["error_code"] == "resume_refused"
    assert "ws-2" not in result["error_message"]


async def test_the_turn_stays_the_askers(stage):
    """An admin's trigger on an admin's session does not run a user's message as the admin."""
    await stage.session("s-1", by=BOSS)
    await stage.change("s-1", turn_person=ALICE)
    await stage.fire(await stage.subscribe(owner=BOSS, session_id="s-1"))
    assert [call["by"] for call in stage.calls] == [ALICE]


async def test_one_that_was_reopened_but_not_started_is_failed_again(stage, monkeypatch):
    await stage.session("s-1")
    await stage.change("s-1", turn_person=ALICE)

    async def _wake_breaks(**kw):
        await stage.change("s-1", status=SessionStatus.CREATED, ended_reason=None, turn_person=None)
        raise RuntimeError("secret detail")

    monkeypatch.setattr(rf, "restart_session", _wake_breaks)
    result = await stage.fire(await stage.subscribe(session_id="s-1"))
    row = await stage.sessions.get("s-1")
    assert (row.status, row.ended_reason, row.turn_person) == (SessionStatus.ENDED, "failed", ALICE)
    assert result["error_code"] == "dispatch_failed" and "secret" not in result["error_message"]


@pytest.mark.parametrize("target", [{"session_id": "s-1"}, {"workspace_id": "ws-1"}])
async def test_an_owner_who_lost_the_workspace_resumes_nothing(stage, target):
    await stage.session("s-1")
    trigger_id = await stage.subscribe(**target)
    workspaces = stage.sp.get_storage(Workspace)
    await workspaces.update((await workspaces.get("ws-1")).model_copy(update={"access": Access(owners=[BOSS.id])}))
    result = await stage.fire(trigger_id)
    assert (result["ok"], result["error_code"], stage.restarted) == (False, "target_out_of_reach", [])


async def test_one_that_cannot_restart_does_not_stop_the_others(stage):
    for sid in ("broken", "lost", "fine"):
        await stage.session(sid)
    stage.raises = {"broken": RuntimeError("no disk"), "lost": ConflictError("workspace still gone")}
    result = await stage.fire(await stage.subscribe(workspace_id="ws-1"))
    assert (result["ok"], result["artefact_id"], stage.restarted) == (True, "fine", ["fine"])


@pytest.mark.parametrize(("error", "ok", "code"), [
    (RuntimeError("no disk"), False, "dispatch_failed"), (ConflictError("workspace still gone"), True, "skipped_not_resumable"),
])
async def test_when_nothing_restarts_the_result_tells_a_fault_from_a_wait(stage, error, ok, code):
    await stage.session("s-1")
    stage.raises = {"s-1": error}
    result = await stage.fire(await stage.subscribe(session_id="s-1"))
    assert (result["ok"], result["error_code"]) == (ok, code)
    assert str(error) not in result["error_message"]


async def test_it_takes_no_text(stage):
    await stage.session("s-1")
    deps = ServiceDeps(storage_provider=stage.sp)
    trigger_id = await stage.subscribe(session_id="s-1")
    with pytest.raises(ValidationError, match="payload_template"):
        await create_subscription(
            trigger_id=trigger_id, config=ResumeFailedSubConfig(session_id="s-1"), payload_template="go on", owner=ALICE, deps=deps,
        )
    [sub_id] = await _subs(stage)
    with pytest.raises(ValidationError, match="payload_template"):
        await update_subscription(trigger_id=trigger_id, subscription_id=sub_id, payload_template="go on", owner=ALICE, deps=deps)


async def test_a_list_shows_it_to_whom_the_target_is_open(stage):
    await stage.session("s-1")
    config = ResumeFailedSubConfig(session_id="s-1").model_dump(mode="json")
    rows = [
        Subscription.model_validate({"id": f"sb-{n}", "trigger_id": "t", "config": c, "created_at": NOW})
        for n, c in enumerate((config, {"kind": "resume_failed", "workspace_id": "ws-1"}, {"kind": "resume_failed", "workspace_id": "ws-2"}))
    ]
    seen = await subscriptions_in_reach(stage.sp, person_from_ref(ALICE), rows)
    assert [row.id for row in seen] == ["sb-0", "sb-1"]
