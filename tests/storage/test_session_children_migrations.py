"""Migrations 50 and 51: the session report subscriptions go, and an unedited Primer row learns to hand off work as
child sessions."""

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
from primer.storage.migrations.m051_primer_child_sessions import Agent as StoredAgent
from primer.storage.migrations.m051_primer_child_sessions import M051PrimerChildSessions
from primer.storage.postgres import PostgresStorageProvider
from primer.storage.sqlite import SqliteStorageProvider
from tests.pg_gate import explicit_port, postgres_marks, require_postgres_url

_WHAT = "the child-session migration tests"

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


def _primer_1_0() -> list[str]:
    prompt = list(PRIMER_PROMPT)
    for now, then in _CHANGED:
        assert sum(now in part for part in prompt) == 1, now
        prompt = [part.replace(now, then) for part in prompt]
    return prompt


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
    seeded = {
        "id": "primer", "description": PRIMER_DESCRIPTION, "system_prompt": _primer_1_0(),
        "tools": list(PRIMER_TOOLS), "model": {"profile_id": "p"}, **edit,
    }
    agents = sp.get_storage(StoredAgent)
    await agents.create(StoredAgent(**seeded))

    await M051PrimerChildSessions().apply(sp)
    await M051PrimerChildSessions().apply(sp)

    row = await agents.get("primer")
    assert row.system_prompt == (list(PRIMER_PROMPT) if moves else seeded["system_prompt"])
    assert (row.description, row.model) == (seeded["description"], {"profile_id": "p"})
