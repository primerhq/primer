"""Deleting and reading a session with sessions below it, at any depth and across workspaces.

``carol`` owns both workspaces, ``dave`` holds full on the first one only, ``erin`` reads the first one.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from primer.access.person import Person
from primer.model.except_ import AccessDeniedError, ConflictError
from primer.model.storage import OffsetPage
from primer.model.workspace import Workspace
from primer.model.workspace_session import AgentSessionBinding, PendingSessionMessage, SessionStatus, WorkspaceSession
from tests.api.test_session_access_routes import NOW, WS, _workspace, cast, world  # noqa: F401 (fixtures)

WS2 = "ws-2"
#: parent of each, four levels deep: root -> a -> a1 -> a2, and root -> b. ``a1`` lives in the second workspace.
TREE = {"root": None, "a": "root", "a1": "a", "a2": "a1", "b": "root"}


async def _workspaces(sp, cast: SimpleNamespace) -> None:
    await sp.get_storage(Workspace).create(
        _workspace(owners=[cast.carol_id], grants={cast.dave_id: "full", cast.erin_id: "read"}),
    )
    await sp.get_storage(Workspace).create(
        _workspace(owners=[cast.carol_id], grants={}).model_copy(update={"id": WS2, "name": "Reading room"}),
    )


async def _seed(sp, cast: SimpleNamespace, *, running: str | None = None, **rows: Any) -> None:
    await _workspaces(sp, cast)
    for index, (sid, parent) in enumerate(TREE.items()):
        await _row(
            sp, sid, parent, workspace=WS2 if sid == "a1" else WS, age=len(TREE) - index,
            status=SessionStatus.RUNNING if sid == running else SessionStatus.WAITING,
        )


async def _row(sp, sid: str, parent: str | None, *, workspace: str = WS, age: int = 0, **fields: Any) -> None:
    fields.setdefault("status", SessionStatus.WAITING)
    await sp.get_storage(WorkspaceSession).create(WorkspaceSession(
        id=sid, workspace_id=workspace, parent_session_id=parent, binding=AgentSessionBinding(agent_id="operator"),
        created_at=NOW - timedelta(minutes=age), **fields,
    ))


async def _tree(sp) -> dict[str, str | None]:
    page = await sp.get_storage(WorkspaceSession).list(OffsetPage(offset=0, length=200))
    return {row.id: row.parent_session_id for row in page.items}


@pytest.mark.parametrize(
    ("who", "sid", "choice", "code", "expected"),
    [
        pytest.param("carol", "root", None, 409, TREE, id="no choice is refused"),
        pytest.param("carol", "root", "cascade", 204, {}, id="cascade takes all four levels"),
        pytest.param("carol", "b", None, 204, {k: v for k, v in TREE.items() if k != "b"}, id="a leaf needs no choice"),
        pytest.param("carol", "a", "keep", 204, {"root": None, "a1": "root", "a2": "a1", "b": "root"}, id="keep under a parent"),
        pytest.param("carol", "root", "keep", 204, {"a": None, "a1": "a", "a2": "a1", "b": None}, id="keep at a root"),
        pytest.param("dave", "root", "cascade", 403, TREE, id="cascade into a workspace dave holds nothing on"),
        pytest.param("dave", "a", "keep", 204, {"root": None, "a1": "root", "a2": "a1", "b": "root"}, id="keep moves only"),
    ],
)
async def test_delete_with_sessions_below(world, app, client, cast, who, sid, choice, code, expected):  # noqa: F811
    sp = app.state.storage_provider
    await _seed(sp, cast)
    params = {} if choice is None else {"children": choice}

    answered = await getattr(cast, who).delete(f"/v1/workspaces/{WS}/sessions/{sid}", params=params)

    assert answered.status_code == code, answered.text
    assert await _tree(sp) == expected


async def test_the_refusals_name_the_counts(world, app, client, cast):  # noqa: F811
    sp = app.state.storage_provider
    await _seed(sp, cast)

    plain = await cast.carol.delete(f"/v1/workspaces/{WS}/sessions/root")
    denied = await cast.dave.delete(f"/v1/workspaces/{WS}/sessions/root", params={"children": "cascade"})

    assert plain.json()["type"] == "/errors/has-children", plain.text
    assert "4 sessions below it, 0 of them working" in plain.json()["detail"], plain.text
    assert "1 of the 5 sessions" in denied.json()["detail"], denied.text


@pytest.mark.parametrize("force", [False, True])
async def test_a_cascade_with_a_running_child_needs_force(world, app, client, cast, monkeypatch, force):  # noqa: F811
    import primer.session.delete as session_delete

    # Nothing runs the fake session, so there is no worker to wait for.
    monkeypatch.setattr(session_delete, "CANCEL_WAIT_SECONDS", 0)
    real = session_delete.cancel_session
    cancelled: list[str] = []

    async def and_note_it(**kwargs):
        cancelled.append(kwargs["session_id"])
        return await real(**kwargs)

    monkeypatch.setattr(session_delete, "cancel_session", and_note_it)
    sp = app.state.storage_provider
    await _seed(sp, cast, running="a2")

    answered = await cast.carol.delete(
        f"/v1/workspaces/{WS}/sessions/root", params={"children": "cascade", "force": force},
    )

    assert answered.status_code == (204 if force else 409), answered.text
    assert await _tree(sp) == ({} if force else TREE)
    assert cancelled == (["a2"] if force else [])


async def test_an_interrupted_cascade_is_finished_by_sending_it_again(world, app, client, cast, monkeypatch):  # noqa: F811
    import primer.session.delete as session_delete

    sp = app.state.storage_provider
    await _seed(sp, cast)
    real = session_delete.delete_session
    done: list[str] = []

    async def stops_after_one(storage_provider, **kwargs):
        if done:
            raise ConflictError("stopped in the middle")
        await real(storage_provider, **kwargs)
        done.append(kwargs["session_id"])

    monkeypatch.setattr(session_delete, "delete_session", stops_after_one)
    first = await cast.carol.delete(f"/v1/workspaces/{WS}/sessions/root", params={"children": "cascade"})
    assert first.status_code == 409 and len(await _tree(sp)) == 4, first.text

    monkeypatch.setattr(session_delete, "delete_session", real)
    again = await cast.carol.delete(f"/v1/workspaces/{WS}/sessions/root", params={"children": "cascade"})

    assert again.status_code == 204, again.text
    assert await _tree(sp) == {}


async def test_a_session_cannot_cascade_delete_a_group_it_is_part_of(world, app, client, cast, monkeypatch):  # noqa: F811
    import primer.api.route_tools as route_tools

    sp = app.state.storage_provider
    await _seed(sp, cast)
    # What the route tool adapter says when the call comes from a session's own tool.
    monkeypatch.setattr(route_tools, "calling_session_id", lambda request: "a2")

    answered = await cast.carol.delete(
        f"/v1/workspaces/{WS}/sessions/root", params={"children": "cascade", "force": True},
    )

    assert answered.status_code == 409 and "part of" in answered.text, answered.text
    assert await _tree(sp) == TREE


async def test_a_child_started_during_a_cascade_is_deleted_too(world, app, client, cast, monkeypatch):  # noqa: F811
    import primer.session.delete as session_delete

    sp = app.state.storage_provider
    await _seed(sp, cast)
    real = session_delete.close_waits_and_calls
    started: list[str] = []

    async def and_a_child_appears(storage_provider, session_id, **kwargs):
        await real(storage_provider, session_id, **kwargs)
        if session_id == "a2" and not started:
            started.append("late")
            await _row(storage_provider, "late", "a2")

    monkeypatch.setattr(session_delete, "close_waits_and_calls", and_a_child_appears)
    answered = await cast.carol.delete(f"/v1/workspaces/{WS}/sessions/root", params={"children": "cascade"})

    assert answered.status_code == 204 and started, answered.text
    assert await _tree(sp) == {}


async def test_a_delete_that_stops_partway_does_not_say_nothing_changed(world, app, client, cast, monkeypatch):  # noqa: F811
    import primer.session.delete as session_delete
    from primer.session.groups import SessionActionDeps

    sp = app.state.storage_provider
    await _workspaces(sp, cast)
    await _row(sp, "root", None)
    await _row(sp, "a", "root")
    real = session_delete.close_waits_and_calls

    async def and_a_child_out_of_reach_appears(storage_provider, session_id, **kwargs):
        await real(storage_provider, session_id, **kwargs)
        if session_id == "a":
            await _row(storage_provider, "late", "a", workspace=WS2)

    monkeypatch.setattr(session_delete, "close_waits_and_calls", and_a_child_out_of_reach_appears)
    root = await sp.get_storage(WorkspaceSession).get("root")

    with pytest.raises(AccessDeniedError, match="stopped partway"):
        await session_delete.delete_group(
            sp, root, force=False, person=Person(cast.dave_id, "user"), caller_session_id=None,
            deps=SessionActionDeps(workspace_registry=app.state.workspace_registry),
        )

    assert await _tree(sp) == {"root": None, "a": "root", "late": "a"}


async def _sessions(sp) -> list[WorkspaceSession]:
    return (await sp.get_storage(WorkspaceSession).list(OffsetPage(offset=0, length=200))).items


async def _act(who, verb: str):
    return await who.post(f"/v1/workspaces/{WS}/sessions/root/{verb}", params={"with_children": True})


async def _states(sp) -> dict[str, tuple]:
    return {row.id: (row.status, row.interrupt_requested) for row in await _sessions(sp)}


@pytest.mark.parametrize(
    ("verb", "running", "after"),
    [
        pytest.param("pause", None, SessionStatus.PAUSED, id="pause"),
        pytest.param("cancel", None, SessionStatus.ENDED, id="cancel"),
        pytest.param("interrupt", "a2", SessionStatus.WAITING, id="stop flags the member that runs"),
    ],
)
async def test_a_verb_with_children_takes_every_level(world, app, client, cast, verb, running, after):  # noqa: F811
    sp = app.state.storage_provider
    await _seed(sp, cast, running=running)
    before = await _states(sp)

    refused = await _act(cast.dave, verb)
    assert refused.status_code == 403 and "1 of the 5 sessions" in refused.text, refused.text
    assert await _states(sp) == before

    answered = await _act(cast.carol, verb)

    assert answered.status_code in (200, 204), answered.text
    # A stopped turn is only flagged here: the worker that runs it rests the session.
    assert await _states(sp) == {
        sid: (SessionStatus.RUNNING, True) if sid == running else (after, False) for sid in TREE
    }


async def test_stop_with_children_tries_a_row_that_moved_once_more(world, app, client, cast, monkeypatch):  # noqa: F811
    import primer.session.groups as groups

    sp = app.state.storage_provider
    await _seed(sp, cast, running="a2")
    real = groups.interrupt_session
    refused: list[str] = []

    async def moves_under_the_first_write(**kwargs):
        if kwargs["session_id"] == "a2" and not refused:
            refused.append("a2")
            raise ConflictError("changed while it was being interrupted")
        return await real(**kwargs)

    monkeypatch.setattr(groups, "interrupt_session", moves_under_the_first_write)

    answered = await _act(cast.carol, "interrupt")

    assert answered.status_code == 200 and refused, answered.text
    assert (await sp.get_storage(WorkspaceSession).get("a2")).interrupt_requested


async def test_a_member_that_turns_up_late_and_out_of_reach_is_reported_skipped(world, app, client, cast, monkeypatch):  # noqa: F811
    import primer.session.groups as groups

    sp = app.state.storage_provider
    await _workspaces(sp, cast)
    await _row(sp, "root", None)
    real = groups.pause_session

    async def and_a_child_appears(**kwargs):
        paused = await real(**kwargs)
        await _row(sp, "late", "root", workspace=WS2)
        return paused

    monkeypatch.setattr(groups, "pause_session", and_a_child_appears)
    root = await sp.get_storage(WorkspaceSession).get("root")

    results = await groups.pause_group(sp, root, person=Person(cast.dave_id, "user"), deps=groups.SessionActionDeps())

    assert [(row.session_id, row.result) for row in results] == [("root", "done"), ("late", "skipped")]
    assert (await sp.get_storage(WorkspaceSession).get("late")).status == SessionStatus.WAITING


async def test_resume_with_children_starts_a_turn_only_where_a_message_waits(world, app, client, cast):  # noqa: F811
    sp = app.state.storage_provider
    await _seed(sp, cast)
    assert (await _act(cast.carol, "pause")).status_code == 204
    # "b" got a message while paused; "a2" runs a turn and only has the pause requested.
    await sp.get_storage(PendingSessionMessage).create(PendingSessionMessage(
        id="queued", session_id="b", parts=[{"type": "text", "text": "go on"}], enqueued_at=NOW, created_at=NOW,
    ))
    await sp.get_storage(WorkspaceSession).patch_if(
        "a2", {"status": SessionStatus.RUNNING.value, "pause_requested": True},
        where={"status": [SessionStatus.PAUSED.value]},
    )

    answered = await _act(cast.carol, "resume")

    assert answered.status_code == 200, answered.text
    assert {row.id: (row.status, row.pause_requested) for row in await _sessions(sp)} == {
        sid: (SessionStatus.RUNNING if sid in ("a2", "b") else SessionStatus.CREATED, False) for sid in TREE
    }


def _rows(body: dict) -> dict[str, tuple]:
    return {row["session_id"]: (row["depth"], row["parent_session_id"]) for row in body["items"]}


async def test_the_descendants_route_counts_what_it_cannot_name(world, app, client, cast):  # noqa: F811
    sp = app.state.storage_provider
    await _seed(sp, cast)
    sessions = sp.get_storage(WorkspaceSession)
    await sessions.patch_if(
        "a2", {"parked_status": "parked", "parked_event_key": "ask_user:a2:tc"}, where={"status": [SessionStatus.WAITING.value]},
    )
    await sessions.patch_if(
        "b", {"status": SessionStatus.ENDED.value, "ended_reason": "failed"}, where={"status": [SessionStatus.WAITING.value]},
    )

    full = await cast.carol.get("/v1/sessions/root/descendants")
    partial = await cast.dave.get("/v1/sessions/root/descendants")

    assert full.status_code == 200, full.text
    body = full.json()
    assert _rows(body) == {"a": (1, "root"), "a1": (2, "a"), "a2": (3, "a1"), "b": (1, "root")}
    assert (body["total"], body["needs_person"], body["hidden"]) == (4, 1, 0)
    by_id = {row["session_id"]: row for row in body["items"]}
    assert by_id["b"]["ended_reason"] == "failed"
    assert by_id["a"]["below"] == {"total": 2, "running": 0, "needs_person": 1}
    assert (by_id["a1"]["workspace_name"], by_id["a2"]["needs_person"], by_id["a2"]["deletable"]) == ("Reading room", True, True)

    body = partial.json()
    assert _rows(body) == {"a": (1, "root"), "a2": (2, "a"), "b": (1, "root")}, "what is below a1 hangs under a"
    assert (body["total"], body["hidden"]) == (4, 1)
    assert {row["session_id"]: row for row in body["items"]}["a"]["below"]["total"] == 2


async def test_a_reader_may_read_the_tree_and_delete_none_of_it(world, app, client, cast):  # noqa: F811
    await _seed(app.state.storage_provider, cast)

    answered = await cast.erin.get("/v1/sessions/root/descendants")
    stranger = await cast.mallory.get("/v1/sessions/root/descendants")

    assert answered.status_code == 200 and not any(row["deletable"] for row in answered.json()["items"]), answered.text
    assert stranger.status_code == 404, stranger.text


async def test_the_workspace_tree_reaches_an_old_root_from_a_new_session(world, app, client, cast):  # noqa: F811
    """The root is older than the 50 newest sessions; the grandchild that is not brings the whole tree."""
    sp = app.state.storage_provider
    await sp.get_storage(Workspace).create(_workspace(owners=[cast.carol_id], grants={}))
    await sp.get_storage(Workspace).create(
        _workspace(owners=[cast.carol_id], grants={}).model_copy(update={"id": WS2, "name": "Reading room"}),
    )
    await _row(sp, "old-root", None, age=1000)
    for index in range(55):
        await _row(sp, f"filler-{index:02}", None, age=500 - index)
    await _row(sp, "child", "old-root", workspace=WS2, age=10)
    await _row(sp, "grandchild", "child", age=1)

    answered = await cast.carol.get(f"/v1/workspaces/{WS}/session_tree")
    other = await cast.carol.get(f"/v1/workspaces/{WS2}/session_tree")

    assert answered.status_code == 200, answered.text
    body = answered.json()
    assert [row["session_id"] for row in body["items"]][:3] == ["old-root", "child", "grandchild"], "newest tree first"
    assert _rows(body)["grandchild"] == (2, "child")
    assert {row["session_id"]: row for row in body["items"]}["child"]["workspace_name"] == "Reading room"
    assert body["more"] == {}
    # The newest 50 are grandchild, which brings old-root, and 49 of the 55 fillers.
    assert body["older"] == 6
    top = other.json()["items"][0]
    assert (top["session_id"], top["depth"], top["parent_session_id"]) == ("child", 0, "old-root"), other.text
    assert (top["parent_workspace_id"], top["parent_workspace_name"]) == (WS, WS), "its parent runs elsewhere"
    assert other.json()["older"] == 0
    assert body["items"][1]["parent_workspace_id"] is None, "only a top row says where its parent runs"


async def test_the_workspace_tree_says_how_many_children_it_left_out(world, app, client, cast, monkeypatch):  # noqa: F811
    import primer.api.routers.sessions as sessions_router

    monkeypatch.setattr(sessions_router, "TREE_ROWS", 3)
    await _seed(app.state.storage_provider, cast)

    body = (await cast.carol.get(f"/v1/workspaces/{WS}/session_tree")).json()

    assert [row["session_id"] for row in body["items"]] == ["root", "a", "b"], body
    assert body["more"] == {"a": 1}
    assert {row["session_id"]: row for row in body["items"]}["root"]["below"]["total"] == 4, "the counts are of all"


async def test_the_workspace_tree_hides_a_parent_you_cannot_read(world, app, client, cast):  # noqa: F811
    sp = app.state.storage_provider
    await sp.get_storage(Workspace).create(_workspace(owners=[cast.carol_id], grants={cast.dave_id: "read"}))
    await sp.get_storage(Workspace).create(
        _workspace(owners=[cast.carol_id], grants={}).model_copy(update={"id": WS2}),
    )
    await _row(sp, "secret-lead", None, workspace=WS2, age=2)
    await _row(sp, "kid", "secret-lead", age=1)

    body = (await cast.dave.get(f"/v1/workspaces/{WS}/session_tree")).json()

    assert body["items"][0]["session_id"] == "kid", body
    assert (body["items"][0]["parent_session_id"], body["items"][0]["parent_name"]) == (None, None)
    assert (body["items"][0]["parent_workspace_id"], body["items"][0]["parent_workspace_name"]) == (None, None)
