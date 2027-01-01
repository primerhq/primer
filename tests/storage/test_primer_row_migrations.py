"""Migrations 50, 51 and 54 to 58: the session report subscriptions go, then the canvases and what names their tools, and an unedited
Primer row learns to hand off work as child sessions, to work in two passes, to put cards and charts in an answer, then
that a live block runs, and no longer hears of a canvas."""

from __future__ import annotations

import uuid
from urllib.parse import urlparse

import pytest
import pytest_asyncio

from primer.bootstrap.primer_defaults import PRIMER_DESCRIPTION, PRIMER_PROMPT, PRIMER_TOOLS
from primer.model.event import EventSubscription
from primer.model.provider import PoolConfig, PostgresConfig, SqliteConfig
from primer.model.storage import OffsetPage
from primer.storage.migrations.m050_drop_session_reports import EventSubscription as StoredSubscription
from primer.storage.migrations.m050_drop_session_reports import M050DropSessionReports
from primer.storage.migrations._primer_row import Agent as StoredAgent
from primer.storage.migrations.m051_primer_child_sessions import M051PrimerChildSessions
from primer.storage.migrations.m054_primer_two_passes import M054PrimerTwoPasses
from primer.storage.migrations.m055_primer_rich_answers import M055PrimerRichAnswers
from primer.storage.migrations.m056_primer_live_blocks import M056PrimerLiveBlocks
from primer.storage.migrations.m057_remove_canvas import (
    M057RemoveCanvas, McpExposure, PendingSessionMessage, ToolApprovalPolicy,
)
from primer.storage.migrations.m058_delete_canvases import CanvasSettings, M058DeleteCanvases, SessionCanvas
from primer.storage.postgres import PostgresStorageProvider
from primer.storage.sqlite import SqliteStorageProvider
from tests.pg_gate import explicit_port, postgres_marks, require_postgres_url

_WHAT = "the primer row migration tests"

#: What migration 57 changes, as (the current text, the text it replaces).
_CHANGED_57 = ((
    " scan as charts and tables, or to click and fill in; the reply",
    " scan as charts and tables, and use the canvas when the person should click or choose; the reply",
),)

#: What migration 56 adds to the prompt it replaces.
_ADDED_56 = ", a code block marked jsx live that runs"

#: What migration 55 adds to the prompt it replaces, with the separator before it.
_ADDED_55 = (
    " The console also draws parts written in an answer: a figure on a card, a chart, a table to sort, a suggested reply "
    "to press. Use a part where it says more than a sentence would, and plain text everywhere else. The wiki page "
    "sessions/rich-answers shows each part with an example: read it before you write your first one."
)

#: What migration 54 adds to the prompt it replaces, each with the separator before it.
_ADDED_54 = (
    "\n\nWork in two passes. The first pass does the whole task. The second pass looks for what is missing: read the "
    "request again from the start, list everything it asks for, and find the proof of each item in the files, the output "
    "or the sources. Your memory of the work is no proof, because late in a task you remember the gist and not the list. "
    "Check the result as the person will get it: read the file back, open the page, call the endpoint. If the second "
    "pass finds anything missing or unproved, it becomes a new first pass: do that work, then make another second pass "
    "over the whole request. The task is done only when a second pass finds nothing missing. A quick question needs one "
    "look back at it before you answer.",
    " A question pauses your work until it is answered, so first do everything that does not depend on it, then ask "
    "once, with the options and the one you recommend.",
    " Asked why something happened or how it stands, report what you found and the change you would make, and change "
    "nothing unasked.",
    " Answer in text. Make a page (the artifacts tools) for a result to keep, share or scan as charts and tables, and "
    "use the canvas when the person should click or choose; the reply still states the result.",
    " Make reads and searches that do not depend on each other in one reply: each extra round trip costs time and "
    "context.",
    "\nWhen a call fails, read the error and change something before you try again. After three failures at one step, "
    "take another route, or report it as stuck with what you tried.",
    " A child does not see this conversation: give it the goal, what done looks like, the limits, its own files to "
    "write, and what to report (the result, the evidence, what it did not check). Sessions in one workspace share its "
    "files, so never overwrite or delete what another one made unless asked.",
    " A refusal, a rejected approval or a missing permission is an answer: never get the same effect another way, such "
    "as through a shell or a child session. Say what was refused and go on with what does not need it.",
)

#: What migration 51 changes, as (the current text, the text 1.0 seeded).
_CHANGED = (
    (
        "It knows your session id and messages you when it needs a decision. ",
        "In its brief, give it your session id and ask it to message you with workspaces__message_session when it needs a "
        "decision or finishes a milestone. ",
    ),
    (
        "wait results and child session events arrive as messages",
        "the results of sessions and waits arrive as messages",
    ),
    (
        "start the session with autonomous true: it becomes your child session. ",
        "start the session with autonomous true and report_back true: the platform messages you when it ends, with how "
        "it ended and its final answer. ",
    ),
    (
        "Then subscribe to your child sessions' events with system__wait_for_event (the wiki page "
        "sessions/parent-and-child-sessions has the call), look at them once with workspaces__list_my_sessions and "
        "child true, and end your turn, telling the person what is running; you stay free to talk while the work runs. "
        "When an event arrives, check that child's result against your plan and continue, and cancel the subscription "
        "when none is working any more. ",
        "Then end your turn and tell the person what is running; you stay free to talk while the work runs. When a "
        "report arrives, check the result against your plan and continue. ",
    ),
)


@pytest_asyncio.fixture(params=["sqlite", pytest.param("postgres", marks=postgres_marks(_WHAT))])
async def sp(request, tmp_path):
    if request.param == "sqlite":
        provider = SqliteStorageProvider(SqliteConfig(path=tmp_path / "children.sqlite"))
    else:
        url = urlparse(require_postgres_url(_WHAT))
        provider = PostgresStorageProvider(PostgresConfig(
            hostname=url.hostname or "localhost", port=explicit_port(url),
            username=url.username or "primer", password=url.password or "",
            database=(url.path or "/").lstrip("/") or "postgres",
            db_schema=f"m051{uuid.uuid4().hex[:16]}", pool=PoolConfig(min_size=1, max_size=4),
        ))
    await provider.initialize()
    await provider.get_event_store().ensure_schema()
    try:
        yield provider
    finally:
        if request.param == "postgres":
            async with provider.pool.acquire() as conn:
                await conn.execute(f'DROP SCHEMA IF EXISTS "{provider.schema}" CASCADE')
        await provider.aclose()


def _undo(prompt: list[str], changes: tuple[tuple[str, str], ...]) -> list[str]:
    for now, then in changes:
        assert sum(now in part for part in prompt) == 1, now
        prompt = [part.replace(now, then) for part in prompt]
    return prompt


def _primer_before_57() -> list[str]:
    return _undo(list(PRIMER_PROMPT), _CHANGED_57)


def _primer_before_56() -> list[str]:
    return _undo(_primer_before_57(), ((_ADDED_56, ""),))


def _primer_before_55() -> list[str]:
    return _undo(_primer_before_56(), ((_ADDED_55, ""),))


def _primer_before_54() -> list[str]:
    return _undo(_primer_before_55(), tuple((added, "") for added in _ADDED_54))


def _primer_1_0() -> list[str]:
    return _undo(_primer_before_54(), _CHANGED)


def _seed(prompt: list[str], **edit) -> StoredAgent:
    return StoredAgent(**{
        "id": "primer", "description": PRIMER_DESCRIPTION, "system_prompt": prompt, "tools": list(PRIMER_TOOLS),
        "model": {"profile_id": "p"}, "turn_continuation_steps": 1, **edit,
    })


async def test_50_deletes_only_the_session_report_subscriptions(sp):
    stored = sp.get_storage(StoredSubscription)
    events = sp.get_event_store()
    report = {"kind": "session_report", "source_session_id": "s-1", "target_session_id": "s-2"}
    for sub_id, sink in (("report", report), ("log", {"kind": "log"})):
        await stored.create(StoredSubscription(id=sub_id, sink=sink))
        await events.set_cursor(sub_id, 3)

    await M050DropSessionReports().apply(sp)
    await M050DropSessionReports().apply(sp)

    page = await sp.get_storage(EventSubscription).list(OffsetPage(offset=0, length=10))
    assert [s.id for s in page.items] == ["log"]
    assert (await events.get_cursor("report"), await events.get_cursor("log")) == (None, 3)


@pytest.mark.parametrize(("edit", "moves"), [({}, True), ({"description": "mine now"}, False)], ids=["unedited", "edited"])
async def test_51_moves_only_an_unedited_primer_row(sp, edit, moves):
    seeded = _seed(_primer_1_0(), **edit)
    agents = sp.get_storage(StoredAgent)
    await agents.create(seeded)

    await M051PrimerChildSessions().apply(sp)
    await M051PrimerChildSessions().apply(sp)

    row = await agents.get("primer")
    assert row.system_prompt == (list(PRIMER_PROMPT) if moves else seeded.system_prompt)
    assert (row.description, row.model) == (seeded.description, {"profile_id": "p"})


@pytest.mark.parametrize(
    ("edit", "moves", "steps"),
    [
        ({}, True, 10),
        ({"turn_continuation_steps": 0}, True, 0),
        ({"turn_continuation_steps": 3}, True, 3),
        ({"system_prompt": ["mine now"]}, False, 1),
    ],
    ids=["unedited", "no-checks", "own-steps", "edited-prompt"],
)
async def test_54_moves_an_unedited_prompt_and_only_the_default_steps(sp, edit, moves, steps):
    seeded = _seed(_primer_before_54(), **edit)
    agents = sp.get_storage(StoredAgent)
    await agents.create(seeded)

    await M054PrimerTwoPasses().apply(sp)
    await M054PrimerTwoPasses().apply(sp)

    row = await agents.get("primer")
    assert row.system_prompt == (list(PRIMER_PROMPT) if moves else seeded.system_prompt)
    assert (row.turn_continuation_steps, row.model) == (steps, {"profile_id": "p"})


async def test_a_1_0_row_reaches_the_new_prompt_and_ten_steps_through_51_then_54(sp):
    agents = sp.get_storage(StoredAgent)
    await agents.create(_seed(_primer_1_0()))

    await M051PrimerChildSessions().apply(sp)
    await M054PrimerTwoPasses().apply(sp)

    row = await agents.get("primer")
    assert (row.system_prompt, row.turn_continuation_steps) == (list(PRIMER_PROMPT), 10)


@pytest.mark.parametrize(("edit", "moves"), [({}, True), ({"system_prompt": ["mine now"]}, False)], ids=["unedited", "edited"])
@pytest.mark.parametrize(
    ("migration", "before"),
    [(M055PrimerRichAnswers, _primer_before_55), (M056PrimerLiveBlocks, _primer_before_56), (M057RemoveCanvas, _primer_before_57)],
    ids=["55", "56", "57"],
)
async def test_a_prompt_migration_moves_only_an_unedited_row_and_leaves_the_steps(sp, migration, before, edit, moves):
    seeded = _seed(before(), **{"turn_continuation_steps": 3, **edit})
    agents = sp.get_storage(StoredAgent)
    await agents.create(seeded)

    await migration().apply(sp)
    await migration().apply(sp)

    row = await agents.get("primer")
    assert row.system_prompt == (list(PRIMER_PROMPT) if moves else seeded.system_prompt)
    assert (row.turn_continuation_steps, row.model) == (3, {"profile_id": "p"})


async def _ids(sp, model) -> list[str]:
    return sorted(row.id for row in (await sp.get_storage(model).list(OffsetPage(offset=0, length=20))).items)


async def test_57_takes_the_canvas_out_of_grants_rules_and_queued_messages(sp):
    kept = ["system__ask_user", "artifacts__create_artifact", "my_canvas__draw", "system__get_egress_policy"]
    gone = ["canvas__canvas_apply", "canvas", "canvas_api__get", "system__get_canvas_settings", "system__update_canvas_settings"]
    agents, exposures = sp.get_storage(StoredAgent), sp.get_storage(McpExposure)
    await agents.create(StoredAgent(id="mine", description="mine", tools=[kept[0], *gone, *kept[1:]], temperature=0.5))
    await exposures.create(McpExposure(id="mcp", allowed_tools=[*gone, *kept], enabled=True))
    rules = sp.get_storage(ToolApprovalPolicy)
    await rules.create(ToolApprovalPolicy(id="canvas-rule", toolset_id="canvas", tool_name="canvas_apply"))
    await rules.create(ToolApprovalPolicy(id="settings-rule", toolset_id="system", tool_name="update_canvas_settings"))
    await rules.create(ToolApprovalPolicy(id="kept-rule", toolset_id="system", tool_name="set_egress_policy"))
    queued = sp.get_storage(PendingSessionMessage)
    await queued.create(PendingSessionMessage(id="click", attribution={"canvas_event": {"id": "e1"}}))
    await queued.create(PendingSessionMessage(id="typed", attribution={"user_id": "u1"}))
    await queued.create(PendingSessionMessage(id="plain"))

    await M057RemoveCanvas().apply(sp)
    await M057RemoveCanvas().apply(sp)

    agent, exposure = await agents.get("mine"), await exposures.get("mcp")
    assert (agent.tools, agent.model_extra["temperature"]) == (kept, 0.5)
    assert (exposure.allowed_tools, exposure.model_extra["enabled"]) == (kept, True)
    assert await _ids(sp, ToolApprovalPolicy) == ["kept-rule"]
    assert await _ids(sp, PendingSessionMessage) == ["plain", "typed"]


async def test_58_deletes_every_saved_canvas_and_the_settings(sp):
    canvases, settings = sp.get_storage(SessionCanvas), sp.get_storage(CanvasSettings)
    for n in range(3):
        await canvases.create(SessionCanvas(id=f"sess-{n}", workspace_id="w1", elements={"root": {"type": "Stack"}}))
    await settings.create(CanvasSettings(id="_canvas_settings", max_elements=50))

    await M058DeleteCanvases().apply(sp)
    await M058DeleteCanvases().apply(sp)

    assert (await _ids(sp, SessionCanvas), await _ids(sp, CanvasSettings)) == ([], [])
