"""E2E: a registered python function reaches the tool catalogue, an edit of the source shows through the runtime route,
and the code of a tool reads a collection, runs an agent and writes a file in the turn that called it. The yield/resume
round trip and the time limit are unit-tested in tests/toolset/python_runner/."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from tests._support.mock_llm import AfterTool, Rule
from tests._support.runs import (
    make_container_workspace, make_local_workspace, make_scripted_agent, start_agent_session, wait_completed,
)
from tests._support.testconfig import requires
from tests._support.tool_records import tool_result

GREET = (
    "@primer_tool()\n"
    "def greet(name: str) -> str:\n"
    '    """Greet a person by name.\n\n'
    "    Use when you need a friendly greeting.\n\n"
    "    Args:\n        name: Who to greet.\n"
    '    """\n'
    "    return 'hello ' + name\n"
)

REPORT = '''@primer_tool()
def report(ctx) -> dict:
    """Write the report.

    Use when someone asks for the report.
    """
    notes = ctx.collections.read("{collection}", "intro")
    print("not a word of this reaches primer")
    text = ctx.agents.invoke("{writer}", "Write the report from: " + notes)
    ctx.files.write("report.md", text)
    ctx.collections.write("{collection}", "report", text)
    try:
        ctx.tools.call("system__ask_user", prompt="Shall I go on?")
    except PrimerError as error:
        return {{"files": [file["path"] for file in ctx.files.list()], "question": error.type}}
'''

async def _create(client: httpx.AsyncClient, tid: str, source: str) -> httpx.Response:
    return await client.post(
        "/v1/toolsets",
        json={
            "id": tid,
            "provider": "python",
            "config": {"source": source, "source_version": 1},
        },
    )


async def _cleanup(client: httpx.AsyncClient, tid: str) -> None:
    await client.delete(f"/v1/toolsets/{tid}")


@pytest.mark.asyncio
async def test_a_python_toolset_registers_and_lists_its_tools(
    client: httpx.AsyncClient, unique_suffix: str
) -> None:
    tid = f"toolset-py-{unique_suffix}"
    try:
        r = await _create(client, tid, GREET)
        assert r.status_code == 201, r.text

        rt = await client.get(f"/v1/toolsets/{tid}/runtime")
        assert rt.status_code == 200, rt.text
        body = rt.json()
        assert [t["id"] for t in body["tools"]] == ["greet"]
        assert body["registration_error"] is None
        # The level is a property of THIS deployment, not a constant.
        assert body["isolation_level"] in {
            "container", "landlock", "seccomp", "sandbox-exec", "rlimit-only",
        }
    finally:
        await _cleanup(client, tid)


@pytest.mark.asyncio
async def test_the_derived_tool_reaches_the_tool_catalogue(
    client: httpx.AsyncClient, unique_suffix: str
) -> None:
    tid = f"toolset-cat-{unique_suffix}"
    try:
        assert (await _create(client, tid, GREET)).status_code == 201
        r = await client.get(f"/v1/toolsets/{tid}/tools")
        assert r.status_code == 200, r.text
        # The route returns {"tools": [...]}. The earlier version of this
        # assertion carried a defensive fallback for a shape it never had,
        # which turned a wrong guess into a TypeError instead of a clear miss.
        ids = [t["id"] for t in r.json()["tools"]]
        assert "greet" in ids
    finally:
        await _cleanup(client, tid)


@pytest.mark.asyncio
async def test_a_bad_docstring_is_rejected_at_registration(
    client: httpx.AsyncClient, unique_suffix: str
) -> None:
    tid = f"toolset-bad-{unique_suffix}"
    r = await _create(
        client, tid, "@primer_tool()\ndef f(a: str) -> str:\n    return a\n"
    )
    assert r.status_code == 422, r.text
    # And nothing was persisted, so the operator does not end up with a
    # toolset that lists nothing.
    assert (await client.get(f"/v1/toolsets/{tid}")).status_code == 404


@pytest.mark.asyncio
async def test_editing_the_source_bumps_the_version_and_the_derived_tools(
    client: httpx.AsyncClient, unique_suffix: str
) -> None:
    tid = f"toolset-edit-{unique_suffix}"
    try:
        assert (await _create(client, tid, GREET)).status_code == 201
        second = GREET + (
            "\n@primer_tool()\n"
            "def shout(text: str) -> str:\n"
            '    """Shout some text.\n\n'
            "    Use when emphasis is needed.\n\n"
            "    Args:\n        text: What to shout.\n"
            '    """\n'
            "    return text.upper()\n"
        )
        r = await client.put(
            f"/v1/toolsets/{tid}",
            json={
                "id": tid,
                "provider": "python",
                "config": {"source": second, "source_version": 1},
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["config"]["source_version"] == 2

        rt = await client.get(f"/v1/toolsets/{tid}/runtime")
        assert sorted(t["id"] for t in rt.json()["tools"]) == ["greet", "shout"]
    finally:
        await _cleanup(client, tid)


@pytest.mark.asyncio
async def test_env_secrets_never_come_back_on_read(
    client: httpx.AsyncClient, unique_suffix: str
) -> None:
    tid = f"toolset-sec-{unique_suffix}"
    try:
        r = await client.post(
            "/v1/toolsets",
            json={
                "id": tid,
                "provider": "python",
                "config": {
                    "source": GREET,
                    "source_version": 1,
                    "env": {"API_KEY": "s3cret-value"},
                },
            },
        )
        assert r.status_code == 201, r.text
        read = await client.get(f"/v1/toolsets/{tid}")
        assert "s3cret-value" not in read.text
    finally:
        await _cleanup(client, tid)


@pytest.mark.parametrize("where", ["local", pytest.param("container", marks=requires("workspace:container"))])
@pytest.mark.asyncio
async def test_the_code_of_a_tool_uses_primer(
    client: httpx.AsyncClient, mock_llm, unique_suffix: str, tmp_path: Path, where: str,
) -> None:
    registry, base_url = mock_llm
    tid, cid = f"toolset-sdk-{unique_suffix}", f"col-sdk-{unique_suffix}"
    if where == "local":
        wid = await make_local_workspace(client, suffix=f"sdk-{unique_suffix}", root=tmp_path)
    else:
        _, _, wid = await make_container_workspace(client, suffix=f"sdk-{unique_suffix}")
    writer = await make_scripted_agent(
        client, registry, base_url, suffix=f"writer-{unique_suffix}", scenario=f"writer:{unique_suffix}",
        rules=[Rule(when_last_user_contains="from: zebras run", emit_text="The zebras ran.")],
    )
    scenario = f"caller:{unique_suffix}"
    try:
        r = await client.post("/v1/collections", json={"id": cid, "description": "notes of the journey"})
        assert r.status_code == 201, r.text
        r = await client.post(f"/v1/collections/{cid}/docs", json={"parent": "", "slug": "intro", "body": "zebras run"})
        assert r.status_code == 201, r.text
        r = await _create(client, tid, REPORT.format(collection=cid, writer=writer["agent_id"]))
        assert r.status_code == 201, r.text
        caller = await make_scripted_agent(
            client, registry, base_url, suffix=f"caller-{unique_suffix}", scenario=scenario, tools=[f"{tid}__report"],
            rules=[
                AfterTool("call_report", emit_text="Here it is."),
                Rule(emit_tool=f"{tid}__report", emit_tool_call_id="call_report"),
            ],
        )
        sid = await start_agent_session(client, workspace_id=wid, agent_id=caller["agent_id"])
        result = await tool_result(registry, scenario, "call_report")
        assert "report.md" in result["files"] and result["question"] == "cannot-wait"
        await wait_completed(client, sid)

        r = await client.get(f"/v1/workspaces/{wid}/files/read", params={"path": "report.md"})
        assert r.status_code == 200 and "The zebras ran." in r.text, r.text
        r = await client.get(f"/v1/collections/{cid}/docs", params={"path": "report"})
        assert r.status_code == 200 and "The zebras ran." in r.text, r.text
    finally:
        await client.delete(f"/v1/workspaces/{wid}")
        await _cleanup(client, tid)
        await client.delete(f"/v1/collections/{cid}")
