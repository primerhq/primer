"""The waits routes: list what can wake a session and cancel one of those.

``GET /v1/sessions/{session_id}/waits`` lists the session's waits oldest first, then the triggers that feed it, and needs
read; ``POST .../cancel`` ends one and needs full.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport
from pydantic import SecretStr

from primer.model.access import Access
from primer.model.session_wait import SessionWait
from primer.model.storage import FieldRef, OffsetPage, Op, Predicate, Value
from primer.model.trigger import DelayedTriggerConfig, ResumeFailedSubConfig, SessionAppendSubConfig, Subscription, Trigger
from primer.model.user import User
from primer.model.workspace import Workspace, WorkspaceRuntimeMeta
from primer.model.workspace_session import (
    AgentSessionBinding,
    SessionStatus,
    WorkspaceSession,
)

WS = "ws-waits"
SID = "sess-waits"
NOW = datetime(2026, 12, 11, 9, 0, 0, tzinfo=UTC)


def _workspace(owners: list[str], grants: dict[str, str]) -> Workspace:
    return Workspace(
        id=WS, template_id="tpl-1", provider_id="local-1", created_at=NOW,
        runtime_meta=WorkspaceRuntimeMeta(url="ws://127.0.0.1:5959", token=SecretStr("stub-token")),
        access=Access(owners=owners, grants=grants),
    )


def _wait(
    wait_id: str, *, session_id: str = SID, state: str = "waiting",
    created_at: datetime = NOW, end_note: str | None = None,
) -> SessionWait:
    return SessionWait(
        id=wait_id, session_id=session_id, workspace_id=WS,
        tool_name="sleep", tool_call_id="tc-" + wait_id,
        event_keys=["timer:" + session_id + ":" + wait_id],
        resume_metadata={"duration_s": 600},
        on="waiting for a timer (sleep)",
        deadline=NOW + timedelta(seconds=3600),
        created_at=created_at, state=state, end_note=end_note,
    )


@pytest_asyncio.fixture
async def cast(app, client):
    """carol owns the workspace, dave holds full on it, erin read, mallory nothing."""
    created: list[httpx.AsyncClient] = []

    async def mk(username: str) -> httpx.AsyncClient:
        pw = username + "pw123"
        r = await client.post("/v1/admin/users", json={"username": username, "password": pw})
        assert r.status_code == 201, r.text
        c = httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        login = await c.post("/v1/auth/login", json={"username": username, "password": pw})
        assert login.status_code == 200, login.text
        created.append(c)
        return c

    users = app.state.storage_provider.get_storage(User)

    async def uid(username: str) -> str:
        page = await users.find(
            Predicate(left=FieldRef(name="username"), op=Op.EQ, right=Value(value=username)),
            OffsetPage(offset=0, length=1),
        )
        return page.items[0].id

    c = SimpleNamespace(
        carol=await mk("carol"), dave=await mk("dave"), erin=await mk("erin"), mallory=await mk("mallory"),
    )
    try:
        c.carol_id = await uid("carol")
        c.dave_id = await uid("dave")
        c.erin_id = await uid("erin")
        c.mallory_id = await uid("mallory")
        yield c
    finally:
        for client_ in created:
            await client_.aclose()


@pytest_asyncio.fixture
async def world(app, cast):
    """The workspace carol owns with dave at full and erin at read, plus the session row."""
    sp = app.state.storage_provider
    await sp.get_storage(Workspace).create(
        _workspace(owners=[cast.carol_id], grants={cast.dave_id: "full", cast.erin_id: "read"}),
    )
    await sp.get_storage(WorkspaceSession).create(WorkspaceSession(
        id=SID, workspace_id=WS, binding=AgentSessionBinding(agent_id="operator"),
        status=SessionStatus.RUNNING, turn_no=1, created_at=NOW,
    ))
    return sp


# ===========================================================================
# List
# ===========================================================================


async def test_list_answers_the_waiting_waits_oldest_first(app, client, world, cast) -> None:
    """The default read is the waiting waits, oldest first, each row the view: nothing the tool stored for itself."""
    await world.get_storage(SessionWait).create(_wait("wait-b", created_at=NOW + timedelta(seconds=1)))
    await world.get_storage(SessionWait).create(_wait("wait-a", created_at=NOW))
    await world.get_storage(SessionWait).create(_wait("wait-f", created_at=NOW, state="fired"))
    resp = await client.get(f"/v1/sessions/{SID}/waits")
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert [w["id"] for w in items] == ["wait-a", "wait-b"]
    assert all(w["state"] == "waiting" for w in items)
    assert items[0]["on"] == "waiting for a timer (sleep)"
    assert items[0]["ends_at"] and items[0]["can_cancel"] is True
    assert not {"resume_metadata", "event_keys", "payload", "result"} & set(items[0])


async def test_a_reader_sees_the_list_and_may_cancel_nothing(app, client, world, cast) -> None:
    await world.get_storage(SessionWait).create(_wait("wait-1", created_at=NOW))
    resp = await cast.erin.get(f"/v1/sessions/{SID}/waits")
    assert resp.status_code == 200, resp.text
    assert [(w["id"], w["can_cancel"]) for w in resp.json()["items"]] == [("wait-1", False)]


@pytest.mark.parametrize("config", [SessionAppendSubConfig(session_id=SID), ResumeFailedSubConfig(session_id=SID)], ids=lambda c: c.kind)
async def test_a_trigger_that_wakes_the_session_is_listed_and_cancelled_under_the_triggers_rule(app, client, world, cast, config) -> None:
    """carol owns the workspace but holds nothing on the trigger; dave holds full on both."""
    await world.get_storage(Trigger).create(Trigger(
        id="tr-nightly", slug="nightly", name="Nightly report", config=DelayedTriggerConfig(fire_at=NOW),
        created_at=NOW, access=Access(owners=[cast.dave_id]),
    ))
    subs = world.get_storage(Subscription)
    await subs.create(Subscription(
        id="sb-feed", trigger_id="tr-nightly", config=config, created_at=NOW,
    ))

    [row] = (await cast.carol.get(f"/v1/sessions/{SID}/waits")).json()["items"]
    assert (row["id"], row["tool_name"], row["on"], row["repeat"], row["can_cancel"]) == (
        "sb-feed", "trigger", "every fire of Nightly report", True, False,
    )
    refused = await cast.carol.post(f"/v1/sessions/{SID}/waits/sb-feed/cancel")
    assert refused.status_code == 404, refused.text
    assert await subs.get("sb-feed") is not None

    [row] = (await cast.dave.get(f"/v1/sessions/{SID}/waits")).json()["items"]
    assert row["can_cancel"] is True
    done = await cast.dave.post(f"/v1/sessions/{SID}/waits/sb-feed/cancel")
    assert done.status_code == 200, done.text
    assert done.json()["state"] == "cancelled"
    assert await subs.get("sb-feed") is None


async def test_list_names_the_state_for_the_record(app, client, world, cast) -> None:
    """``?state=`` one of the other states reads the record of waits that are over."""
    await world.get_storage(SessionWait).create(_wait("wait-f", created_at=NOW, state="fired"))
    await world.get_storage(SessionWait).create(_wait("wait-c", created_at=NOW, state="cancelled", end_note="stopped"))
    await world.get_storage(SessionWait).create(_wait("wait-w", created_at=NOW))
    resp = await client.get(f"/v1/sessions/{SID}/waits", params={"state": "cancelled"})
    assert resp.status_code == 200, resp.text
    assert [w["id"] for w in resp.json()["items"]] == ["wait-c"]
    resp = await client.get(f"/v1/sessions/{SID}/waits", params={"state": "fired"})
    assert [w["id"] for w in resp.json()["items"]] == ["wait-f"]


# ===========================================================================
# Cancel
# ===========================================================================


async def test_cancel_ends_a_waiting_wait_and_keeps_the_reason(app, client, world, cast) -> None:
    """The answer is the wait's record: state cancelled, the reason as its end note."""
    await world.get_storage(SessionWait).create(_wait("wait-1", created_at=NOW))
    resp = await client.post(
        f"/v1/sessions/{SID}/waits/wait-1/cancel", json={"reason": "the event is no longer of interest"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["id"] == "wait-1" and body["state"] == "cancelled"
    assert body["end_note"] == "the event is no longer of interest"


async def test_cancel_works_without_a_reason(app, client, world, cast) -> None:
    """The body is optional: a cancel with no reason ends the wait and keeps none."""
    await world.get_storage(SessionWait).create(_wait("wait-1", created_at=NOW))
    resp = await client.post(f"/v1/sessions/{SID}/waits/wait-1/cancel")
    assert resp.status_code == 200, resp.text
    assert resp.json()["state"] == "cancelled" and resp.json()["end_note"] is None


async def test_cancel_a_wait_that_is_not_waiting_any_more_is_a_conflict(app, client, world, cast) -> None:
    """A fired (or timed out, or already cancelled) wait answers 409, not a silent no-op."""
    for state in ("fired", "timed_out", "cancelled"):
        wait_id = "wait-" + state
        await world.get_storage(SessionWait).create(_wait(wait_id, created_at=NOW, state=state))
        resp = await client.post(f"/v1/sessions/{SID}/waits/{wait_id}/cancel", json={"reason": "late"})
        assert resp.status_code == 409, (state, resp.text)


async def test_cancel_a_wait_of_another_session_answers_not_found(app, client, world, cast) -> None:
    """The cancel's URL scopes the wait to the session: another session's wait is not the session's."""
    await world.get_storage(SessionWait).create(_wait("wait-x", session_id="sess-other", created_at=NOW))
    resp = await client.post(f"/v1/sessions/{SID}/waits/wait-x/cancel", json={"reason": "nope"})
    assert resp.status_code == 404, resp.text


async def test_cancel_an_unknown_wait_answers_not_found(app, client, world, cast) -> None:
    resp = await client.post(f"/v1/sessions/{SID}/waits/wait-none/cancel", json={"reason": "nope"})
    assert resp.status_code == 404, resp.text


# ===========================================================================
# The access rule (the yields cancel rule)
# ===========================================================================


ROUTES = [
    ("get", f"/v1/sessions/{SID}/waits", None),
    ("post", f"/v1/sessions/{SID}/waits/wait-1/cancel", {"reason": "nope"}),
]


async def test_a_reader_may_not_cancel_and_the_level_is_named(app, client, world, cast) -> None:
    """erin holds read: a 403 with the level named."""
    method, path, body = ROUTES[1]
    await world.get_storage(SessionWait).create(_wait("wait-1", created_at=NOW))
    refused = await getattr(cast.erin, method)(path, json=body)
    assert refused.status_code == 403, refused.text
    assert "full" in refused.json()["detail"]


@pytest.mark.parametrize("which", range(len(ROUTES)))
async def test_a_stranger_answers_the_sessions_missing_row(app, client, world, cast, which) -> None:
    """mallory holds nothing: the session's missing-row text, never a 403."""
    method, path, body = ROUTES[which]
    await world.get_storage(SessionWait).create(_wait("wait-1", created_at=NOW))
    refused = await getattr(cast.mallory, method)(path, **({"json": body} if body is not None else {}))
    assert refused.status_code == 404, refused.text
    assert refused.json()["detail"] == f"Session {SID!r} does not exist"


async def test_a_session_that_does_not_exist_answers_not_found(app, client, world, cast) -> None:
    refused = await client.get("/v1/sessions/sess-none/waits")
    assert refused.status_code == 404, refused.text
    assert refused.json()["detail"] == "Session 'sess-none' does not exist"
    refused = await client.post("/v1/sessions/sess-none/waits/wait-1/cancel", json={"reason": "nope"})
    assert refused.status_code == 404, refused.text
