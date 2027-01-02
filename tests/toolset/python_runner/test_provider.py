"""The provider: ToolsetProvider contract over the python runner."""

from __future__ import annotations

import functools
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from primer.model.access import Access
from primer.model.principal import PrincipalRef
from primer.model.providers.toolset import PythonConfig, Toolset, ToolsetProviderType
from primer.model.user import User
from primer.model.yield_ import ToolContext, YieldToWorker
from primer.secret.registry import register_pairs
from primer.toolset.python_runner.provider import (
    PythonToolsetProvider,
    python_tool_resume,
    scoped_tool_name,
)
from primer.toolset.python_runner.protocol import ShimResponse
from primer.toolset.python_runner.runners import LocalHardenedRunner
from primer.worker.yield_resume_registry import ResumeContext, get_resume_hook
from tests._support.fake_secrets import OneReader
from tests.agent.test_inner_dispatch import ADMIN, USER

SRC = '''
@primer_tool()
def greet(name: str) -> str:
    """Greet a person by name.

    Use when you need a friendly greeting.

    Args:
        name: Who to greet.
    """
    return "hello " + name


@primer_tool()
def ask(question: str, ctx) -> str:
    """Ask the operator something.

    Use when a human must decide.

    Args:
        question: What to ask.
    """
    return ask_user(question)


@resumes(ask)
def _ask_resume(payload: dict, meta: dict) -> str:
    """Return the answer.

    Use when resuming.

    Args:
        payload: The response payload.
        meta: The resume metadata.
    """
    return payload["response"]
'''

CTX = ToolContext(tool_call_id="tc-1", session_id="s-1", workspace_id=None)


def _provider(src: str = SRC, version: int = 2, runner=None) -> PythonToolsetProvider:
    return PythonToolsetProvider(
        toolset_id="ts-1",
        config=PythonConfig(source=src, source_version=version),
        runner=runner or LocalHardenedRunner(),
    )


@pytest.mark.asyncio
async def test_list_tools_yields_every_registered_tool() -> None:
    assert {t.id async for t in _provider().list_tools()} == {"greet", "ask"}


@pytest.mark.asyncio
async def test_every_tool_carries_the_provider_toolset_id() -> None:
    async for t in _provider().list_tools():
        assert t.toolset_id == "ts-1"


@pytest.mark.parametrize(
    "ctx", [None, CTX, replace(CTX, workspace_id="ws-1")], ids=["no session", "no workspace", "a workspace"],
)
async def test_calling_a_tool_runs_the_function(ctx: ToolContext | None) -> None:
    res = await _provider().call(tool_name="greet", arguments={"name": "ada"}, ctx=ctx)
    assert res.is_error is False
    assert res.output == "hello ada"


@pytest.mark.asyncio
async def test_a_raising_tool_is_an_error_result_not_an_exception() -> None:
    src = (
        "@primer_tool()\n"
        "def boom(a: str) -> str:\n"
        '    """Explode.\n\n    Use when testing.\n\n    Args:\n        a: A.\n    """\n'
        "    raise ValueError('nope')\n"
    )
    res = await _provider(src).call(tool_name="boom", arguments={"a": "1"})
    assert res.is_error is True
    assert "nope" in res.output
    assert res.extended["traceback"]


@pytest.mark.asyncio
async def test_an_unknown_tool_is_an_error_result() -> None:
    res = await _provider().call(tool_name="nope", arguments={})
    assert res.is_error is True


@pytest.mark.asyncio
async def test_a_timeout_is_an_error_result_not_a_hang() -> None:
    src = (
        "@primer_tool(timeout_seconds=1)\n"
        "def spin(a: str) -> str:\n"
        '    """Spin.\n\n    Use when testing.\n\n    Args:\n        a: A.\n    """\n'
        "    while True:\n"
        "        pass\n"
    )
    res = await _provider(src).call(tool_name="spin", arguments={"a": "1"})
    assert res.is_error is True
    assert "timeout" in res.output.lower()


@pytest.mark.asyncio
async def test_a_yielding_tool_raises_yield_to_worker() -> None:
    with pytest.raises(YieldToWorker) as exc:
        await _provider().call(
            tool_name="ask", arguments={"question": "ship it?"}, ctx=replace(CTX, initiated_by=USER)
        )
    y = exc.value.yielded
    assert y.event_key == "ask_user:s-1:tc-1"
    assert y.tool_name == "ts-1__ask"
    assert y.resume_metadata["source_version"] == 2
    assert y.resume_metadata["toolset_id"] == "ts-1"
    assert y.resume_metadata["tool_id"] == "ask"
    assert PrincipalRef.model_validate(y.resume_metadata["initiated_by"]) == USER
    assert y.resume_metadata["ctx"]["session_id"] == "s-1" and y.resume_metadata["ctx"]["turn_no"] is None


@pytest.mark.asyncio
async def test_yielding_without_a_session_is_an_error_not_a_crash() -> None:
    res = await _provider().call(tool_name="ask", arguments={"question": "?"})
    assert res.is_error is True
    assert "session" in res.output


@pytest.mark.asyncio
async def test_the_resume_hook_is_registered_under_the_scoped_name() -> None:
    _provider()
    # Scoped because the registry is process-global and tool names are
    # operator-chosen: two toolsets defining 'ask' must not collide.
    assert get_resume_hook(scoped_tool_name("ts-1", "ask")) is python_tool_resume


@pytest.mark.asyncio
async def test_two_toolsets_can_both_define_ask() -> None:
    _provider()
    PythonToolsetProvider(
        toolset_id="ts-2",
        config=PythonConfig(source=SRC, source_version=1),
        runner=LocalHardenedRunner(),
    )
    assert get_resume_hook("ts-1__ask") is get_resume_hook("ts-2__ask")


@pytest.mark.asyncio
async def test_rebuilding_a_provider_does_not_trip_the_registry_guard() -> None:
    # register_resume_hook raises if a DIFFERENT hook claims a name. A closure
    # per tool would do exactly that on every rebuild.
    for _ in range(3):
        _provider()


@pytest.mark.asyncio
async def test_resume_runs_the_companion_and_returns_its_value() -> None:
    provider = _provider()
    res = await provider.resume_tool(
        tool_id="ask",
        payload={"response": "yes"},
        resume_metadata={"source_version": 2, "tool_meta": {}},
    )
    assert res.is_error is False
    assert res.output == "yes"


@pytest.mark.asyncio
async def test_resume_refuses_when_the_source_was_edited() -> None:
    provider = _provider(version=5)
    res = await provider.resume_tool(
        tool_id="ask",
        payload={"response": "yes"},
        resume_metadata={"source_version": 2, "tool_meta": {}},
    )
    assert res.is_error is True
    assert "edited" in res.output


@pytest.mark.parametrize("phase", ["call", "resume"])
@pytest.mark.parametrize(("needs", "confines", "runs"), [(True, False, False), (True, True, True), (False, False, True)])
async def test_code_that_is_no_admins_runs_only_where_it_is_confined(monkeypatch, phase, needs, confines, runs) -> None:
    """The server that runs it may be another one than the one that took it."""
    provider = PythonToolsetProvider(
        toolset_id="ts-1", config=PythonConfig(source=SRC, source_version=2, needs_confinement=needs), runner=LocalHardenedRunner(),
    )
    monkeypatch.setattr("primer.toolset.python_runner.runners.confines_tools", lambda: confines)
    if phase == "call":
        res = await provider.call(tool_name="greet", arguments={"name": "ada"}, ctx=CTX)
    else:
        res = await provider.resume_tool(
            tool_id="ask", payload={"response": "hello ada"}, resume_metadata={"source_version": 2, "tool_meta": {}},
        )
    assert (not res.is_error, res.output == "hello ada", "cannot confine" in res.output) == (runs, runs, not runs)


@pytest.mark.asyncio
async def test_the_shared_hook_routes_through_the_resolver() -> None:
    provider = _provider()

    async def _resolve(tid: str):
        assert tid == "ts-1"
        return provider

    res = await python_tool_resume(
        {"source_version": 2, "tool_meta": {}, "toolset_id": "ts-1", "tool_id": "ask"},
        {"response": "routed"},
        ResumeContext(tool_name="ts-1__ask", tool_call_id="tc-1", resolve_provider=_resolve),
    )
    assert res.output == "routed"


@pytest.mark.asyncio
async def test_the_shared_hook_says_so_when_it_has_no_resolver() -> None:
    # The graph tool_call path passes None; the hook must explain rather than
    # crash on it.
    res = await python_tool_resume(
        {"source_version": 2, "toolset_id": "ts-1", "tool_id": "ask"},
        {"response": "x"},
        ResumeContext(tool_name="ts-1__ask", tool_call_id="tc-1"),
    )
    assert res.is_error is True
    assert "no toolset registry" in res.output


@pytest.mark.asyncio
async def test_a_bad_source_lists_no_tools_and_keeps_the_error() -> None:
    provider = _provider("def (")
    assert [t async for t in provider.list_tools()] == []
    assert provider.registration_error is not None
    assert provider.registration_error.lineno == 1


@pytest.mark.asyncio
async def test_the_provider_reports_its_isolation_level() -> None:
    assert _provider().isolation_level in {
        "landlock", "seccomp", "sandbox-exec", "rlimit-only",
    }


class _Recording:
    """Keeps what each call would run, and answers with the variables it would get."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def run(self, request: dict[str, Any], *, timeout_seconds: float, answer=None) -> ShimResponse:
        self.calls.append({**request, "answer": answer})
        return ShimResponse(ok=True, value=request["env"])


@pytest.mark.asyncio
async def test_the_code_of_a_wired_toolset_can_call_primer() -> None:
    """The first function's code gets a way to call primer; a wait kept before waits kept their context still has none."""
    runner = _Recording()
    config = PythonConfig(source=SRC, source_version=2)
    wired = PythonToolsetProvider(
        toolset_id="ts-1", config=config, runner=runner, registry=lambda: SimpleNamespace(secret_provider=None),
    )
    ctx = ToolContext(tool_call_id="tc-1", session_id="s-1", workspace_id=None)
    await wired.call(tool_name="ask", arguments={"question": "?"}, ctx=ctx)
    await wired.resume_tool(tool_id="ask", payload={}, resume_metadata={"source_version": 2})
    await wired.resume_tool(
        tool_id="ask", payload={},
        resume_metadata={"source_version": 2, "ctx": {"tool_call_id": "tc-1", "session_id": "s-1", "workspace_id": "ws-1",
                                                       "chat_id": None, "parked_at": None, "turn_no": 3, "agent_id": "a-1",
                                                       "actor": {"kind": "agent", "id": "a-1"}}},
    )
    await _provider(runner=runner).call(tool_name="ask", arguments={"question": "?"}, ctx=ctx)
    await wired.call(tool_name="ask", arguments={"question": "?"}, ctx=None)

    first, second, kept, *without = runner.calls
    assert first["answer"] is not None and "no_calls" not in first
    assert second["answer"] is None and "without a way" in second["no_calls"]
    assert kept["answer"] is not None and "no_calls" not in kept and kept["ctx"]["session_id"] == "s-1"
    assert [(call["answer"], "without a way" in call["no_calls"]) for call in without] == [(None, True)] * 2


async def _stored(storage, access: Access, **people: dict[str, Any]) -> None:
    """The toolset's row and the two users, each with what ``people`` says of them."""
    await storage.get_storage(Toolset).create(
        Toolset(id="ts-1", provider=ToolsetProviderType.PYTHON, config=PythonConfig(source=SRC, source_version=2), access=access)
    )
    for ref in (USER, ADMIN):
        row = {"role": ref.role, **people.get(ref.display, {})}
        await storage.get_storage(User).create(User(id=ref.id, username=ref.display, created_at=datetime.now(UTC), **row))


@pytest.mark.parametrize("phase", ["call", "resume"])
@pytest.mark.parametrize(("person", "runs"), [
    (USER, True), (USER.model_copy(update={"artifact_id": "page-1"}), True), (ADMIN, False), (None, False),
], ids=["reader", "page-of-the-reader", "somebody-else", "nobody"])
async def test_a_secret_that_env_names_is_read_for_the_person_the_tool_runs_for(fake_storage_provider, phase, person, runs) -> None:
    runner, value = _Recording(), 'made-up "value"'
    await _stored(fake_storage_provider, Access(public=True))
    config = PythonConfig(source=SRC, source_version=2, env={"TOKEN": "Bearer ${secret:KEY}", "PLAIN": "as it is"})
    provider = PythonToolsetProvider(
        toolset_id="ts-1", config=config, runner=runner,
        registry=lambda: SimpleNamespace(secret_provider=OneReader(USER.id, KEY=value), storage_provider=fake_storage_provider),
    )
    if phase == "call":
        res = await provider.call(tool_name="greet", arguments={"name": "ada"}, ctx=replace(CTX, initiated_by=person))
    else:
        waited = {"source_version": 2, "initiated_by": person and person.model_dump(mode="json")}
        res = await provider.resume_tool(tool_id="ask", payload={"response": "yes"}, resume_metadata=waited)
    assert res.is_error is not runs, res.output
    if not runs:
        assert "the secret KEY" in res.output and runner.calls == []
        return
    assert [call["env"] for call in runner.calls] == [{"TOKEN": f"Bearer {value}", "PLAIN": "as it is"}]
    # Whoever passes a call on hides the value in its result. Nobody does after a wait, so that is done here.
    assert ("made-up" in res.output) is (phase == "call")


@pytest.mark.parametrize(("who", "now", "access", "runs"), [
    (USER, {}, Access(grants={USER.id: "read"}), True),
    (USER, {}, Access(public_tools=["ask"]), True),
    (USER, {}, Access(public_tools=["greet"]), False),
    (USER, {}, Access(), False),
    (USER, {"disabled": True}, Access(public=True), False),
    (ADMIN, {}, Access(), True),
    (ADMIN, {"role": "user"}, Access(), False),
    (ADMIN, {"role": "user"}, Access(grants={ADMIN.id: "read"}), True),
], ids=["shared", "the-tool-is-public", "another-tool-is-public", "shared-no-more", "disabled", "an-admin", "an-admin-no-more",
        "an-admin-no-more-but-shared"])
async def test_the_rest_of_a_tool_that_waited_runs_only_for_who_may_still_use_it(fake_storage_provider, who, now, access, runs) -> None:
    await _stored(fake_storage_provider, access, **{who.display: now})
    runner = _Recording()
    provider = PythonToolsetProvider(
        toolset_id="ts-1", config=PythonConfig(source=SRC, source_version=2), runner=runner,
        registry=lambda: SimpleNamespace(secret_provider=None, storage_provider=fake_storage_provider),
    )
    res = await provider.resume_tool(
        tool_id="ask", payload={"response": "yes"},
        resume_metadata={
            "source_version": 2, "initiated_by": who.model_dump(mode="json"),
            "ctx": {"tool_call_id": "tc-1", "session_id": "s-1", "workspace_id": None, "chat_id": None, "turn_no": 1, "agent_id": None, "actor": None},
        },
    )
    assert (not res.is_error, len(runner.calls), "may not use it any more" in res.output) == (runs, int(runs), not runs)
    if runs:
        answer = runner.calls[0]["answer"]
        assert isinstance(answer, functools.partial)
        assert answer.args[1].initiated_by.id == who.id
        assert answer.args[1].initiated_by.role == (now.get("role") or who.role)


async def test_a_tool_waits_only_once_and_only_where_something_can_wait() -> None:
    """A tool waits once, in its first function, and only where something can wait: a resume or a call that cannot wait is refused."""
    src = (
        "@primer_tool()\n"
        "def ask(question: str, ctx) -> str:\n"
        '    """Ask.\n\n    Use when you must.\n\n    Args:\n        question: What.\n    """\n'
        "    return ask_user(question)\n\n\n"
        "@resumes(ask)\n"
        "def _ask_resume(payload: dict, meta: dict) -> str:\n"
        '    """Ask again.\n\n    Use when resuming.\n\n    Args:\n        payload: P.\n        meta: M.\n    """\n'
        "    return ask_user('again?')\n"
    )
    runner = LocalHardenedRunner()
    provider = PythonToolsetProvider(toolset_id="ts-1", config=PythonConfig(source=src, source_version=1), runner=runner)
    ctx = ToolContext(tool_call_id="tc-1", session_id="s-1", workspace_id=None, initiated_by=USER)
    again = await provider.resume_tool(
        tool_id="ask", payload={},
        resume_metadata={"source_version": 1, "initiated_by": USER.model_dump(mode="json"), "ctx": {
            "tool_call_id": "tc-1", "session_id": "s-1", "workspace_id": None, "chat_id": None,
            "parked_at": None, "turn_no": 3, "agent_id": "a-1", "actor": None}},
    )
    assert again.is_error and "waits once" in again.output
    cannot = await provider.call(tool_name="ask", arguments={"question": "?"}, ctx=replace(ctx, can_wait=False))
    assert cannot.is_error and "nothing here can wait" in cannot.output


async def test_a_question_does_not_show_a_secret() -> None:
    register_pairs([("KEY", "made-up-value")])
    with pytest.raises(YieldToWorker) as parked:
        await _provider().call(tool_name="ask", arguments={"question": "is made-up-value right?"}, ctx=CTX)
    assert parked.value.yielded.resume_metadata["params"]["question"] == "is [REDACTED] right?"
