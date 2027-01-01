"""What primer does with a call from the code of a tool: whose it is, what it may reach, and that it never waits."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from typing import Any

import pytest

from primer.agent.call_scope import current_call_scope, stop_scope
from primer.artifacts import tool_calls
from primer.model.access import Access
from primer.model.chat import Tool, ToolCallResult
from primer.model.except_ import AuthRequiredError
from primer.model.mcp_oauth import McpSignInRequiredError
from primer.model.providers.toolset import PythonConfig, Toolset, ToolsetProviderType
from primer.model.tool_approval import ToolApprovalPolicy
from primer.model.yield_ import ToolContext, YieldCancelled, Yielded, YieldToWorker
from primer.toolset.python_runner import door
from primer.toolset.python_runner.door import MAX_NESTED, call_primer
from primer.toolset.python_runner.provider import PythonToolsetProvider
from primer.toolset.python_runner.runners import LocalHardenedRunner
from primer.toolset.system import build_system_toolset
from primer.worker import yield_resume_registry
from tests._support.fake_secrets import OneReader
from tests._support.toolset_rows import seed_public_toolset_rows
from tests.agent.test_inner_dispatch import ADMIN, USER, _Recorder
from tests.toolset.test_call_tool_door import _ctx, _Registry, _Unlistable, pr, recorder, sp  # noqa: F401 - fixtures
from tests.toolset.test_system import _required_policy


class _Does(_Recorder):
    """The toolset ``does`` with one tool, ``it``, that does ``what`` with its context and arguments."""

    def __init__(self, what: Callable[[ToolContext, dict[str, Any]], Awaitable[ToolCallResult]], **listed: Any) -> None:
        super().__init__({"it": "user"})
        self._what, self._listed = what, listed

    async def list_tools(self, *, principal: str | None = None) -> AsyncIterator[Tool]:
        async for tool in super().list_tools(principal=principal):
            yield tool.model_copy(update={"toolset_id": "does", **self._listed})

    async def call(self, *, tool_name: str, arguments: dict[str, Any], principal=None, ctx=None) -> ToolCallResult:
        await super().call(tool_name=tool_name, arguments=arguments, principal=principal, ctx=ctx)
        return await self._what(ctx, arguments)


@pytest.fixture
async def registry(sp, pr, recorder) -> _Registry:  # noqa: F811 - fixtures
    """The real ``system`` toolset in front of the test toolsets ``rec`` and, for a test that adds it, ``does``."""
    await seed_public_toolset_rows(sp, "does")
    made = _Registry(pr, {"rec": recorder})
    pr._system_toolset_provider = build_system_toolset(storage_provider=sp, provider_registry=made)
    return made


async def _ask(registry: _Registry, tool: str, ctx: ToolContext | None = None, /, **arguments: Any) -> dict[str, Any]:
    return await call_primer(registry, ctx or _ctx(USER), "mine__tool", tool, arguments)


def _error(answer: dict[str, Any]) -> tuple[str, str]:
    assert not answer["ok"], answer
    return answer["error"]["type"], answer["error"]["message"]


# ---- who calls, and what they may reach ----------------------------------------------------------


@pytest.mark.parametrize("person", [USER, ADMIN.model_copy(update={"artifact_id": "page-1"})], ids=["user", "page"])
async def test_a_call_runs_as_the_person_the_tool_runs_for(registry, recorder, person):  # noqa: F811
    ctx = _ctx(person, principal="alice")
    assert await _ask(registry, "rec__user_x", ctx, a=1) == {"ok": True, "text": '{"ran": "user_x"}'}
    assert recorder.calls == [("user_x", {"a": 1}, "alice", replace(ctx, can_wait=False))]


_FROM_A_PAGE = '''
import os

@primer_tool()
def tool(ctx) -> dict:
    """Ask primer.

    Use when a page needs it.
    """
    try:
        ctx.files.list()
    except PrimerError as error:
        return {"files": error.type, "asked": ctx.tools.call("rec__user_x", a=1), "key": os.environ["KEY"]}
'''


@pytest.mark.parametrize(("access", "runs"), [
    (Access(owners=["u-1"]), True),
    (Access(owners=["u-2"], grants={"u-1": "read"}), True),
    (Access(owners=["u-2"], public=True), True),
    (Access(owners=["u-2"], public_tools=["tool"]), True),
    (Access(owners=["u-2"], public_tools=["other"]), False),
    (Access(owners=["u-2"]), False),
], ids=["owner", "shared", "public", "public-tool", "other-tool-public", "stranger"])
async def test_a_page_runs_a_python_tool_that_its_viewer_may_use(registry, sp, recorder, access, runs):  # noqa: F811
    """From the page to the code and back, with the real process, no session and no workspace. The toolset names a secret of
    the viewer's: a page can name none, and sees the mask."""
    registry._real._secret_provider = OneReader("u-1", KEY="made-up-value")
    await sp.get_storage(Toolset).create(Toolset(id="mine", provider=ToolsetProviderType.INTERNAL, access=access))
    registry._extra["mine"] = PythonToolsetProvider(
        toolset_id="mine", config=PythonConfig(source=_FROM_A_PAGE, source_version=1, env={"KEY": "${secret:KEY}"}),
        runner=LocalHardenedRunner(), registry=lambda: registry,
    )
    page = USER.model_copy(update={"artifact_id": "page-1"})
    result = await tool_calls.call(registry, page, "mine__tool", {})
    if not runs:
        assert result.is_error and recorder.calls == [], result.output
        return
    assert not result.is_error, result.output
    assert json.loads(result.output) == {"files": "no-workspace", "asked": {"ran": "user_x"}, "key": "[REDACTED]"}
    assert [call[3].initiated_by for call in recorder.calls] == [page]


@pytest.mark.parametrize(("tool", "person", "kind"), [
    ("rec__admin_x", USER, "forbidden"),
    ("rec__gone", ADMIN, "not-found"),
    ("gone__x", ADMIN, "not-found"),
    ("plain", ADMIN, "bad-request"),
    ("system__create_llm_provider", USER, "forbidden"),
    ("system__call_tool", ADMIN, "forbidden"),
    # What can only wait.
    ("system__ask_user", ADMIN, "cannot-wait"),
    ("system__wait_for_event", ADMIN, "cannot-wait"),
])
async def test_a_call_is_refused(registry, recorder, tool, person, kind):  # noqa: F811
    assert _error(await _ask(registry, tool, _ctx(person)))[0] == kind
    assert recorder.calls == []


async def test_code_changes_what_the_person_it_runs_for_may_change(registry, sp):  # noqa: F811
    entity = {"id": "made", "provider": "mcp", "config": {"transport": "stdio", "config": {"command": ["made-up"]}}}
    assert _error(await _ask(registry, "system__create_toolset", entity=entity))[0] == "forbidden"
    answer = await _ask(registry, "system__create_toolset", _ctx(ADMIN), entity=entity)
    assert answer["ok"], answer
    assert await sp.get_storage(Toolset).get("made") is not None


async def test_a_person_without_access_to_the_toolset_is_told_it_does_not_exist(registry, sp, recorder):  # noqa: F811
    rows = sp.get_storage(Toolset)
    await rows.update((await rows.get("rec")).model_copy(update={"access": Access(public=False)}))
    assert _error(await _ask(registry, "rec__user_x"))[0] == "not-found"
    assert recorder.calls == []


async def test_a_call_that_needs_an_approval_does_not_run(registry, sp, recorder):  # noqa: F811
    await sp.get_storage(ToolApprovalPolicy).create(_required_policy("rec", "user_x"))
    kind, message = _error(await _ask(registry, "rec__user_x"))
    assert kind == "approval-required" and "cannot wait for it" in message
    assert recorder.calls == []


# ---- what the code gets back ---------------------------------------------------------------------


async def _says(ctx: ToolContext, arguments: dict[str, Any]) -> ToolCallResult:
    return ToolCallResult(output=arguments["body"], is_error=True)


@pytest.mark.parametrize(("body", "kind", "message"), [
    ('{"type": "conflict", "message": "taken"}', "conflict", "taken"),
    ('{"type": "/errors/conflict", "title": "Conflict", "status": 409, "detail": "taken", "instance": "/v1/x", "used_by": ["a"]}',
     "conflict", 'taken {"used_by": ["a"]}'),
    ("plain words", "tool-error", "plain words"),
    ("[1]", "tool-error", "[1]"),
    ('{"message": "no type"}', "tool-error", '{"message": "no type"}'),
], ids=["tool", "route", "text", "list", "no-type"])
async def test_an_error_has_a_type_and_a_message(registry, body, kind, message):
    registry._extra["does"] = _Does(_says)
    assert _error(await _ask(registry, "does__it", body=body)) == (kind, message)


async def test_a_tool_that_breaks_is_an_error_of_the_call(registry):
    async def breaks(ctx, arguments):
        raise RuntimeError("out of paper")

    registry._extra["does"] = _Does(breaks)
    assert _error(await _ask(registry, "does__it")) == ("tool-error", "out of paper")


@pytest.mark.parametrize("error", [
    AuthRequiredError("sign in", auth_url="https://example.com/consent", state="s"), McpSignInRequiredError("does"),
], ids=["consent", "no-sign-in"])
async def test_a_toolset_that_needs_a_sign_in_says_so(registry, error):
    registry._extra["does"] = _Unlistable(error)
    kind, message = _error(await _ask(registry, "does__user_x"))
    assert kind == "sign-in-required" and "example.com" not in message


# ---- nothing waits -------------------------------------------------------------------------------


@pytest.mark.parametrize(("waits_for", "key", "about", "kind", "said"), [
    ("ask_user", "ask_user:s:c", {"prompt": "Ship it?"}, "needs-a-person", "asked a person: Ship it?"),
    ("_approval", "tool_approval:s:c", {"original_call": {"name": "rec__user_x"}}, "needs-a-person", "needs an approval for rec__user_x"),
    ("sleep", "timer:s:c", {}, "cannot-wait", "waited for sleep"),
])
async def test_an_agent_that_waits_is_let_go_and_the_code_is_told(registry, monkeypatch, waits_for, key, about, kind, said):
    """What the wait left behind is cleared as by a cancel: its hook is told."""
    told: list[tuple[Any, Any]] = []

    async def hook(metadata, payload, context):
        told.append((metadata, payload))
        return ToolCallResult(output="", is_error=True)

    async def parks(ctx, arguments):
        raise YieldToWorker(Yielded(tool_name=waits_for, event_key=key, resume_metadata=about), tool_call_id="inner-1")

    monkeypatch.setitem(yield_resume_registry._registry, waits_for, hook)
    registry._extra["does"] = _Does(parks)
    found, message = _error(await _ask(registry, "does__it"))
    assert found == kind and f"does__it {said}." in message
    (metadata, payload), = told
    assert metadata == about and isinstance(payload, YieldCancelled)


async def test_the_second_function_of_a_waiting_python_tool_does_not_run(registry, monkeypatch):
    """It is its author's code and would act on a cancel nobody made."""
    ran: list[Any] = []

    async def second(metadata, payload, context):
        ran.append(payload)

    async def parks(ctx, arguments):
        about = {"params": {"question": "Ship it?"}}
        raise YieldToWorker(Yielded(tool_name="does__it", event_key="ask_user:s:c", resume_metadata=about), tool_call_id="inner-1")

    monkeypatch.setattr("primer.toolset.python_runner.provider.python_tool_resume", second)
    monkeypatch.setitem(yield_resume_registry._registry, "does__it", second)
    registry._extra["does"] = _Does(parks)
    kind, message = _error(await _ask(registry, "does__it"))
    assert kind == "needs-a-person" and "asked a person: Ship it?" in message and ran == []


async def test_a_wait_that_cannot_be_cleared_still_gives_an_answer(registry, monkeypatch):
    def hook(metadata, payload, context):
        raise RuntimeError("the store is down")

    async def parks(ctx, arguments):
        raise YieldToWorker(Yielded(tool_name="sleep", event_key="timer:s:c"), tool_call_id="inner-1")

    monkeypatch.setitem(yield_resume_registry._registry, "sleep", hook)
    registry._extra["does"] = _Does(parks)
    assert _error(await _ask(registry, "does__it"))[0] == "cannot-wait"


async def test_calls_inside_each_other_end_at_the_limit(registry):
    """A tool runs an agent that uses the tool again, and so on. The next call from outside counts from nothing."""
    async def again(ctx, arguments):
        return ToolCallResult(output=json.dumps(await _ask(registry, "does__it", ctx)), is_error=False)

    registry._extra["does"] = tool = _Does(again)
    for _ in range(2):
        tool.calls.clear()
        answer = await _ask(registry, "does__it")
        for _ in range(MAX_NESTED):
            assert answer["ok"], answer
            answer = json.loads(answer["text"])
        assert _error(answer)[0] == "too-deep" and len(tool.calls) == MAX_NESTED


@pytest.mark.parametrize("interruptible", [False, True])
async def test_a_stop_waits_for_a_write_and_cuts_the_rest(registry, interruptible):
    begun, go, ended = asyncio.Event(), asyncio.Event(), []

    async def works(ctx, arguments):
        begun.set()
        await go.wait()
        ended.append("whole")
        return ToolCallResult(output="{}", is_error=False)

    registry._extra["does"] = _Does(works, interruptible=interruptible)
    call = asyncio.ensure_future(_ask(registry, "does__it"))
    await begun.wait()
    call.cancel()
    await asyncio.sleep(0.05)
    assert call.done() is interruptible
    go.set()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert ended == ([] if interruptible else ["whole"])


@pytest.mark.parametrize("how", ["stopped", "given up on"])
async def test_the_code_does_not_go_on_after_a_stop_that_its_tool_swallowed(registry, how):
    stop = asyncio.Event()

    async def works(ctx, arguments):
        if how == "stopped":
            stop.set()
        else:
            current_call_scope().abandon()
        return ToolCallResult(output="{}", is_error=False)

    registry._extra["does"] = _Does(works)
    with stop_scope(stop), pytest.raises(asyncio.CancelledError):
        await _ask(registry, "does__it")


# ---- what stays on record ------------------------------------------------------------------------


async def test_each_call_is_on_record_without_its_arguments(registry, monkeypatch):
    events: list[tuple[str, dict[str, Any]]] = []

    class _Events:
        async def emit(self, kind: str, **rest: Any) -> None:
            events.append((kind, rest))

    monkeypatch.setattr(door, "recorder_for", lambda storage: _Events())
    await _ask(registry, "rec__user_x", note="private")
    await _ask(registry, "rec__admin_x")
    assert events == [
        ("tool.called", {"session_id": "sess-1", "workspace_id": "ws-1", "payload": {"tool": tool, "ok": ok, "via": "mine__tool"}})
        for tool, ok in (("rec__user_x", True), ("rec__admin_x", False))
    ]
