"""The build loop end to end: a missing capability is built by a delegated session and then invoked.

Primer consults the system collection and hands the runbook to a session of itself, whose gated create_agent (through
call_tool) parks it; the gate is approved and Primer invokes the new agent. One agent row means one scripted model, so
rules key on the last user message and the preceding call id. A private server builds the real runbook page, as the
shared one has no wiki.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from tests._support.mock_llm import AfterTool, Rule
from tests._support.model_profiles import profile_id_for
from tests._support.runs import enable_gate
from tests._support.runbook_instance import isolated_config
from tests._support.tool_records import call_args as _call_args, tool_result as _tool_result

REPO = Path(__file__).resolve().parents[2]
BUILD_RUNBOOK = "runbooks/build-platform-objects"

#: The core kit the seeded primer carries (source: primer/toolset/core_kit.py).
CORE_KIT_EXPECTED = [
    "system__call_tool",
    "system__wiki_read",
    "system__wiki_search",
    "system__ask_user",
    "misc__inform_user",
]

#: The grants the seeded primer adds on top of the kit (source:
#: PRIMER_EXTRA_TOOLS in primer/bootstrap/primer_defaults.py).
PRIMER_EXTRA_EXPECTED = [
    "system__search_tools",
    "system__describe_tool",
    "workspaces__list_my_sessions",
    "workspaces__message_session",
    "workspaces__list_workspace_files",
    "workspaces__get_workspace_file_info",
    "workspaces__read_workspace_file",
    "workspaces__delete_workspace_file",
    "workspaces__write_workspace_file",
    "web__web_search",
    "web__web_fetch",
]


def prepare_wiki(root: Path) -> Path:
    """The real loader requires an index for the root and every subfolder."""
    wiki = root / "wiki"
    (wiki / "runbooks").mkdir(parents=True)
    (wiki / "index.md").write_text(
        "---\ntitle: S5 acceptance wiki\nsummary: The construction loop acceptance wiki.\n---\n"
        "[Runbooks](runbooks)\n"
    )
    (wiki / "runbooks/index.md").write_text(
        "---\ntitle: S5 acceptance runbooks\nsummary: The construction loop acceptance runbooks.\n---\n"
        f"[Build platform objects]({BUILD_RUNBOOK})\n"
    )
    shutil.copyfile(REPO / "docs/wiki" / (BUILD_RUNBOOK + ".md"), wiki / (BUILD_RUNBOOK + ".md"))
    return wiki


async def _wait_for(client: httpx.AsyncClient, session_id: str, needle: str, timeout_s: float = 120.0) -> dict:
    """Poll the transcript for ``needle``, approving any gate that parks.

    The build session is the one that parks. A gate is answered once: the poller remembers it.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    approvals = 0
    answered: set[tuple[str, str | None]] = set()
    while loop.time() < deadline:
        pending = await client.get(f"/v1/sessions/{session_id}/tool_approval/pending")
        body = pending.json() if pending.status_code == 200 else None
        gate = (body["tool_call_id"], body.get("gate_id")) if body else None
        if body is not None and gate not in answered:
            answered.add(gate)
            resp = await client.post(
                f"/v1/sessions/{session_id}/tool_approval/respond",
                json={"tool_call_id": body["tool_call_id"], "decision": "approved"},
            )
            assert resp.status_code == 202, resp.text
            approvals += 1
        log = await client.get(f"/v1/sessions/{session_id}/messages", params={"limit": 500})
        if log.status_code == 200:
            # Match only the session's own records: its instruction holds the needle too and would return early.
            generated = [item for item in log.json()["items"] if item.get("kind") != "user_input"]
            if needle in json.dumps(generated):
                return {"log": log.json(), "approvals": approvals}
        await asyncio.sleep(0.5)
    pytest.fail(f"{needle!r} never reached the transcript of {session_id} (approvals: {approvals})")


@pytest.mark.asyncio
async def test_primer_delegates_construction_and_invokes_the_result(
    mock_llm, unique_suffix, tmp_path, unused_tcp_port,
) -> None:
    registry, mock_url = mock_llm
    op_model = f"s5-op-{unique_suffix}"
    weather_model = f"s5-weather-{unique_suffix}"
    provider_id = f"llm-s5-{unique_suffix}"
    op_profile = profile_id_for(provider_id, op_model)
    weather_profile = profile_id_for(provider_id, weather_model)
    template_id = f"tpl-s5{unique_suffix}"
    target = f"s5-ws-{unique_suffix}"
    new_agent_id = f"agent-weather-{unique_suffix}"
    built = f"BUILT-{unique_suffix}"
    marker = f"CAPABILITY-{unique_suffix}"
    op_instr = "I need something that answers weather questions"
    build_brief = (
        f"Build {built}: create an agent that answers weather questions. "
        f"Done means the agent exists on this install."
    )
    steer2 = f"The build reported {built}: invoke what it made and report its answer."

    # First match wins. Primer is not granted create_workspace_session or search, so each leg goes through call_tool.
    # Post-tool rules key on the call id, since a soft-compaction note may be the last user message.
    registry.register(op_model, [
        # Operator, steer 2 turn 2: the new agent has answered.
        AfterTool("c_invoke", emit_text=f"done {marker}"),
        # Operator, steer 2 turn 1: invoke what the build made.
        Rule(when_last_user_contains=steer2,
             emit_tool="system__call_tool",
             emit_args={"toolset_id": "system", "tool_name": "invoke_agent",
                        "arguments": {"agent_id": new_agent_id, "prompt": "weather?"}},
             emit_tool_call_id="c_invoke"),
        # Operator, turn 3: the build session was created; close the turn.
        AfterTool("c_build_session", emit_text=f"build session launched for {built}"),
        # Operator, turn 2: the index consult came back; delegate the
        # construction to the build-platform-objects runbook.
        AfterTool("c_grep", emit_tool="system__call_tool",
                   emit_args={
                       "toolset_id": "workspaces",
                       "tool_name": "create_workspace_session",
                       "arguments": {
                           "workspace_id": target,
                           "binding": {"kind": "agent", "agent_id": "primer"},
                           "base_runbook": BUILD_RUNBOOK,
                           "initial_instructions": build_brief,
                           "autonomous": True,
                           "auto_start": True,
                       },
                   },
                   emit_tool_call_id="c_build_session"),
        # Operator, turn 1: consult the index first, through the unified
        # search reached via the meta-tool.
        Rule(when_last_user_contains=op_instr, when_tool_result=False,
             emit_tool="system__call_tool",
             emit_args={"toolset_id": "collections", "tool_name": "search",
                        "arguments": {"collection": "system", "query": "weather"}},
             emit_tool_call_id="c_grep"),
        # Build child, turn 2: its create_agent was approved and ran;
        # report what was built.
        AfterTool("c_build", emit_text=built),
        # Build child, turn 1: the inner create_agent carries the approval policy, so this parks the build session.
        Rule(when_last_user_contains=build_brief, when_tool_result=False,
             emit_tool="system__call_tool",
             emit_args={
                 "toolset_id": "crud",
                 "tool_name": "create_agent",
                 "arguments": {
                     "entity": {
                         "id": new_agent_id,
                         "description": "answers weather questions",
                         "model": {"profile_id": weather_profile},
                         "system_prompt": ["Answer weather questions."],
                     }
                 },
             },
             emit_tool_call_id="c_build"),
    ])
    registry.register(weather_model, [Rule(emit_text=marker)])

    process = None
    try:
        with (tmp_path / "server.stdout").open("wb") as log:
            wiki = prepare_wiki(tmp_path)
            config = isolated_config(tmp_path, unused_tcp_port)
            config["default_workspace_template"] = template_id
            (tmp_path / "config.json").write_text(json.dumps(config))
            # No inherited database, auth or wiki settings in the child.
            env = {key: value for key, value in os.environ.items() if not key.startswith("PRIMER_")}
            env.update(PRIMER_WIKI_DIR=str(wiki))
            process = subprocess.Popen(
                [sys.executable, "-m", "primer", "api", "--config", str(tmp_path / "config.json")],
                cwd=REPO, env=env, stdout=log, stderr=subprocess.STDOUT,
            )
            base = f"http://127.0.0.1:{unused_tcp_port}"
            async with httpx.AsyncClient(
                base_url=base, timeout=httpx.Timeout(30.0, connect=10.0),
            ) as client:
                deadline = asyncio.get_running_loop().time() + 45
                while asyncio.get_running_loop().time() < deadline:
                    assert process.poll() is None, (tmp_path / "server.stdout").read_text()[-6000:]
                    try:
                        if (await client.get("/v1/health")).status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.2)
                else:
                    pytest.fail("isolated S5 server did not become healthy")

                response = await client.post(
                    "/v1/auth/register",
                    json={"username": "s5-admin", "password": "s5-admin-password-123"},
                )
                assert response.status_code in (200, 201), response.text
                response = await client.post(
                    "/v1/auth/login",
                    json={"username": "s5-admin", "password": "s5-admin-password-123"},
                )
                assert response.status_code == 200, response.text

                for plural, body in (
                    ("workspace_providers", {"id": "s5-local", "provider": "local",
                                             "config": {"kind": "local", "root_path": str(tmp_path / "workspaces")}}),
                    ("workspace_templates", {"id": template_id, "description": "S5 isolated template",
                                             "provider_id": "s5-local", "backend": {"kind": "local"}}),
                    ("llm_providers", {"id": provider_id, "provider": "openchat",
                                       "config": {"url": mock_url, "flavor": "lmstudio"},
                                       "limits": {"max_concurrency": 4}}),
                    # 64000 keeps the seeded primer's soft compaction (0.8)
                    # out of these small transcripts.
                    ("model_profiles", {"id": op_profile, "description": "S5 scripted profile",
                                        "provider_id": provider_id, "model_name": op_model,
                                        "context_length": 64000}),
                    ("model_profiles", {"id": weather_profile, "description": "S5 weather profile",
                                        "provider_id": provider_id, "model_name": weather_model,
                                        "context_length": 32000}),
                ):
                    response = await client.post(f"/v1/{plural}", json=body)
                    assert response.status_code in (200, 201), response.text

                seeded = await client.post("/v1/setup/seed")
                assert seeded.status_code == 200, seeded.text

                # A known workspace id the static script can name.
                response = await client.post(
                    "/v1/workspaces", json={"id": target, "template_id": template_id},
                )
                assert response.status_code in (200, 201), response.text

                got = await client.get("/v1/agents/primer")
                assert got.status_code == 200, got.text
                primer_row = got.json()
                assert primer_row["tools"] == CORE_KIT_EXPECTED + PRIMER_EXTRA_EXPECTED, (
                    f"primer must carry the core kit plus its extra grants "
                    f"(got {primer_row['tools']})"
                )
                for retired in ("builder", "planner", "explorer", "tool-runner"):
                    gone = await client.get(f"/v1/agents/{retired}")
                    assert gone.status_code == 404, (
                        f"the retired specialist {retired!r} must not be seeded "
                        f"(got {gone.status_code}: {gone.text})"
                    )

                # No tool is gated by default, so gate create_agent. This server is the journey's own, so nothing is
                # restored.
                await enable_gate(client, "crud", "create_agent")
                upd = await client.put(
                    "/v1/agents/primer",
                    json={**primer_row, "model": {"profile_id": op_profile}},
                )
                assert upd.status_code in (200, 201), upd.text

                sess = await client.post(
                    f"/v1/workspaces/{target}/sessions",
                    json={"binding": {"kind": "agent", "agent_id": "primer"}},
                )
                assert sess.status_code in (200, 201), sess.text
                primer_sid = sess.json()["id"]
                steer = await client.post(
                    f"/v1/workspaces/{target}/sessions/{primer_sid}/steer",
                    json={"instruction": op_instr},
                )
                assert steer.status_code in (200, 201, 202), steer.text

                created = await _tool_result(registry, op_model, "c_build_session")
                build_sid = created["id"]
                assert created["base_runbook"]["path"] == BUILD_RUNBOOK
                row = (await client.get(f"/v1/sessions/{build_sid}")).json()
                head = (REPO / "docs/wiki" / (BUILD_RUNBOOK + ".md")).read_text(
                    encoding="utf-8").split("---", 2)[2].strip().splitlines()[0]
                assert head in row["base_prompt"], (
                    f"the seeded head of {BUILD_RUNBOOK} is missing from the base prompt: "
                    f"{str(row['base_prompt'])[:120]!r}"
                )

                outcome = await _wait_for(client, build_sid, built)
                steer = await client.post(
                    f"/v1/workspaces/{target}/sessions/{primer_sid}/steer",
                    json={"instruction": steer2},
                )
                assert steer.status_code in (200, 201, 202), steer.text
                done = await _wait_for(client, primer_sid, f"done {marker}")

                def reached(calls: list[tuple[str, dict]], toolset: str, tool: str) -> bool:
                    return any(
                        name == "system__call_tool"
                        and args.get("toolset_id") == toolset
                        and args.get("tool_name") == tool
                        for name, args in calls
                    )

                op_calls = _call_args(done["log"]["items"])
                assert reached(op_calls, "collections", "search"), (
                    "the index consult must reach collections search through call_tool"
                )
                assert reached(op_calls, "workspaces", "create_workspace_session"), (
                    "the delegation must go through create_workspace_session (base_runbook)"
                )
                assert reached(op_calls, "system", "invoke_agent"), (
                    "the final invocation must reach invoke_agent through call_tool"
                )
                assert "mode_used" in json.dumps(done["log"]), (
                    "the unified search must have run and reported its rung"
                )
                build_calls = _call_args(outcome["log"]["items"])
                assert reached(build_calls, "crud", "create_agent"), (
                    "the construction must reach crud create_agent through call_tool"
                )
                assert built in json.dumps(outcome["log"]), "the build session must report what it created"
                assert outcome["approvals"] >= 1, (
                    "create_agent, reached through call_tool, must have tripped the gate"
                )

                created_agent = await client.get(f"/v1/agents/{new_agent_id}")
                assert created_agent.status_code == 200, created_agent.text
    finally:
        if process is not None:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                await asyncio.to_thread(process.wait, timeout=5)
