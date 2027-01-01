"""The line between the code of a tool and primer: what the code says, what it gets back, and what stands in between."""

from __future__ import annotations

import asyncio
import json
import os
import signal
from typing import Any
from unittest.mock import MagicMock

import pytest
import pytest_asyncio

from primer.toolset.collections import build_collections_toolset
from primer.toolset.python_runner import runners
from primer.toolset.python_runner.protocol import ShimResponse, build_request
from primer.toolset.python_runner.runners import LocalHardenedRunner, SandboxRunner, refusal
from primer.toolset.system import build_system_toolset
from primer.toolset.workspaces import build_workspaces_toolset
from primer.workspace.runtime.ws_sandbox import WSSandbox
from tests._support.fake_sandbox import FakeSandbox
from tests._support.live_runtime import live_runtime
from tests._support.process_probes import gone


@pytest_asyncio.fixture(params=["host", "workspace"])
async def runner(request, tmp_path):
    if request.param == "host":
        yield LocalHardenedRunner()
        return
    async with live_runtime(tmp_path) as client:
        yield SandboxRunner(WSSandbox(runtime_client=client, container_id="c1", workspace_root=str(tmp_path)))


class _Primer:
    """Answers the calls of the code: ``answers`` by tool, else the arguments themselves."""

    def __init__(self, **answers: Any) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.answers = answers

    async def __call__(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((tool, arguments))
        answer = self.answers.get(tool, arguments)
        return answer if "ok" in answer else {"ok": True, "text": json.dumps(answer)}


async def _run(body: str, primer: Any = None, *, seconds: float = 30.0, runner=None, **ctx: Any) -> ShimResponse:
    """Run ``body`` as the code of a tool that has ``ctx``."""
    request = build_request(
        module="import os, sys\ndef tool(ctx):\n" + "".join(f"    {line}\n" for line in body.splitlines()),
        fn="tool", phase="call", args={}, ctx={"tool_call_id": "call-1", "workspace_id": "ws-1", **ctx},
        cpu_seconds=10, address_space_bytes=512 * 1024 * 1024,
    )
    return await (runner or LocalHardenedRunner()).run(request, timeout_seconds=seconds, answer=primer)


def _value(response: ShimResponse) -> Any:
    assert response.ok, response.error
    return response.value


async def test_calls_in_a_loop_are_answered_one_by_one_whatever_is_printed(runner):
    primer = _Primer()
    out = await _run(
        'found = []\n'
        'for n in range(3):\n'
        '    print("in between")\n'
        '    os.write(1, b"{}\\n")\n'      # what a started program would print
        '    found.append(ctx.tools.call("misc__echo", n=n)["n"])\n'
        'return [found, sys.stdin.read(), ctx["tool_call_id"], ctx.get("nothing")]',
        primer, runner=runner,
    )
    assert _value(out) == [[0, 1, 2], "", "call-1", None]
    assert primer.calls == [("misc__echo", {"n": n}) for n in range(3)]


async def test_threads_take_turns(runner):
    out = await _run(
        'from threading import Thread\n'
        'found = {}\n'
        'def ask(n):\n'
        '    found[n] = ctx.tools.call("misc__echo", n=n)["n"]\n'
        'threads = [Thread(target=ask, args=(n,)) for n in range(5)]\n'
        '[t.start() for t in threads]\n'
        '[t.join() for t in threads]\n'
        'return sorted(found.items())',
        _Primer(), runner=runner,
    )
    assert _value(out) == [[n, n] for n in range(5)]


async def test_an_answer_that_is_no_json_comes_as_text():
    assert _value(await _run('return ctx.tools.call("a__b")', _Primer(a__b={"ok": True, "text": "plain words"}))) == "plain words"


_CATCH = 'try:\n    {call}\nexcept PrimerError as error:\n    return [error.type, str(error)]'


@pytest.mark.parametrize(("call", "answers", "said"), [
    ('ctx.tools.call("a__b")', {"a__b": refusal("forbidden", "not for you")}, ["forbidden", "not for you"]),
    ('ctx.tools.call("a__b", x=object())', {}, ["bad-request", "the arguments of a__b must be plain data: "]),
    ('ctx.tools.call(5)', {}, ["bad-request", "this is no call of a tool"]),
], ids=["refused", "no-plain-data", "no-name"])
async def test_a_call_that_fails_raises_and_the_code_goes_on(call, answers, said):
    kind, message = _value(await _run(_CATCH.format(call=call), _Primer(**answers)))
    assert kind == said[0] and message.startswith(said[1])


async def test_an_error_the_code_does_not_catch_is_the_tools_error():
    out = await _run('ctx.tools.call("a__b")', _Primer(a__b=refusal("not-found", "no such thing")))
    assert not out.ok and (out.error["type"], out.error["message"]) == ("PrimerError", "no such thing")


async def test_an_answer_over_the_limit_is_an_error_and_the_line_goes_on(runner, monkeypatch):
    monkeypatch.setattr(runners, "STDOUT_CAP_BYTES", 2000)
    out = await _run(
        'try:\n    ctx.tools.call("a__b")\nexcept PrimerError as error:\n    return [error.type, ctx.tools.call("c__d", n=1)]',
        _Primer(a__b={"ok": True, "text": "x" * 3000}), runner=runner,
    )
    assert _value(out) == ["too-large", {"n": 1}]


async def test_long_lines_arrive_whole(runner):
    out = await _run('return ctx.tools.call("a__b", text="x" * (3 << 20))["text"].count("x")', _Primer(), runner=runner)
    assert _value(out) == 3 << 20


async def test_a_result_past_the_limit_kills_the_tool(runner):
    out = await _run("return 'x' * (40 << 20)", runner=runner)
    assert not out.ok and out.error == {
        "type": "OutputTooLargeError", "message": "the tool wrote more than 16 MiB of output and was killed", "traceback": "",
    }


async def test_a_process_that_dies_after_a_call_is_an_error(runner):
    out = await _run('ctx.tools.call("a__b")\nos._exit(3)', _Primer(), runner=runner)
    assert not out.ok and out.error["type"] == "RunnerError" and "code 3" in out.error["message"]


async def test_a_process_that_dies_while_primer_answers_is_an_error(runner):
    async def primer(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        os.kill(arguments["pid"], signal.SIGKILL)
        assert await gone(arguments["pid"])
        return {"ok": True, "text": "late"}

    out = await _run('return ctx.tools.call("a__b", pid=os.getpid())', primer, runner=runner)
    assert not out.ok and out.error["type"] == "RunnerError", out


async def test_a_stop_ends_the_call_that_runs_and_the_tool(runner):
    begun, ended = asyncio.Event(), []

    async def primer(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        begun.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            ended.append(arguments["pid"])
            raise
        return {"ok": True, "text": "late"}

    run = asyncio.ensure_future(_run('return ctx.tools.call("a__b", pid=os.getpid())', primer, runner=runner))
    await asyncio.wait_for(begun.wait(), 30)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run, 30)
    pid, = ended
    assert await gone(pid, within=10)


async def test_the_time_primer_needs_does_not_count(runner):
    async def primer(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(5.5)
        return {"ok": True, "text": '"at last"'}

    assert _value(await _run('return ctx.tools.call("a__b")', primer, seconds=5.0, runner=runner)) == "at last"


async def test_own_work_after_a_call_still_counts(runner):
    out = await _run('ctx.tools.call("a__b")\nimport time\ntime.sleep(60)', _Primer(), seconds=3.0, runner=runner)
    assert not out.ok and out.error["type"] == "TimeoutError"


async def test_a_workspace_that_cannot_talk_runs_the_tool_and_refuses_its_calls(tmp_path):
    primer = _Primer()
    out = await _run(_CATCH.format(call='ctx.tools.call("a__b")'), primer, runner=SandboxRunner(FakeSandbox(tmp_path)))
    kind, message = _value(out)
    assert kind == "not-available" and "too old" in message and primer.calls == []


async def test_a_call_that_is_ruled_out_is_never_asked():
    primer = _Primer()
    request = build_request(
        module='def tool(ctx):\n    try:\n        ctx.tools.call("a__b")\n    except PrimerError as e:\n        return [e.type, str(e)]\n',
        fn="tool", phase="call", args={}, ctx={}, cpu_seconds=10, address_space_bytes=512 * 1024 * 1024,
    )
    out = await LocalHardenedRunner().run({**request, "no_calls": "not now"}, timeout_seconds=30, answer=primer)
    assert _value(out) == ["not-available", "not now"] and primer.calls == []


# ---- the functions of ctx against the tools behind them ------------------------------------------

_PAGE = {"documents": [{"path": "a"}], "next_after_path": "a"}

#: What the code says, the tool it must reach, and that tool's answer.
_FUNCTIONS = [
    ('ctx.agents.invoke("writer", "Hello")', "system__invoke_agent", {"output": "Hi"}, "Hi"),
    ('ctx.collections.search("notes", "x", limit=5)', "collections__search", {"hits": [{"path": "a"}]}, [{"path": "a"}]),
    ('ctx.collections.read("notes", "a")', "collections__read_document", {"body": "text"}, "text"),
    ('ctx.collections.write("notes", "a", "text")', "system__put_document", {"id": "d"}, None),
    ('ctx.collections.list("notes", "sub")', "system__list_documents", {"documents": [{"path": "sub/a"}]}, [{"path": "sub/a"}]),
    ('ctx.files.read("a.md")', "workspaces__read_workspace_file", {"content": "text"}, "text"),
    ('ctx.files.write("a.md", "text")', "workspaces__write_workspace_file", {"path": "a.md"}, None),
    ('ctx.files.list("sub")', "workspaces__list_workspace_files", {"items": [{"path": "sub/a"}], "total": 1}, [{"path": "sub/a"}]),
]


_TOOLSETS = {
    "collections": lambda: build_collections_toolset(storage_provider=MagicMock()),
    "system": lambda: build_system_toolset(storage_provider=MagicMock(), provider_registry=MagicMock()),
    "workspaces": lambda: build_workspaces_toolset(storage_provider=MagicMock(), workspace_registry=MagicMock()),
}


@pytest.mark.parametrize(("call", "tool", "answer", "value"), _FUNCTIONS, ids=[row[1] for row in _FUNCTIONS])
async def test_a_function_of_ctx_fits_the_tool_behind_it(call, tool, answer, value):
    primer = _Primer(**{tool: answer})
    assert _value(await _run(f"return {call}", primer)) == value
    (asked, arguments), = primer.calls
    assert asked == tool
    toolset_id, _, name = tool.partition("__")
    schema, = [found.args_schema async for found in _TOOLSETS[toolset_id]().list_tools() if found.id == name]
    assert set(arguments) <= set(schema["properties"]), "an argument the tool does not have"
    assert set(schema["required"]) <= set(arguments), "an argument the tool needs is missing"


async def test_lists_are_read_to_the_end():
    async def primer(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if tool == "system__list_documents":
            page = {"documents": [{"path": "b"}]} if arguments["after_path"] else _PAGE
        else:
            page = {"items": [{"path": str(arguments["offset"])}], "total": 3}
        return {"ok": True, "text": json.dumps(page)}

    out = await _run('return [[d["path"] for d in ctx.collections.list("notes")], [f["path"] for f in ctx.files.list()]]', primer)
    assert _value(out) == [["a", "b"], ["0", "1", "2"]]


async def test_files_need_a_workspace():
    primer = _Primer()
    out = await _run(_CATCH.format(call='ctx.files.read("a")'), primer, workspace_id=None)
    assert _value(out)[0] == "no-workspace" and primer.calls == []
