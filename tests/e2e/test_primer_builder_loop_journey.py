"""E2E: the S5 vision loop, end to end against a live server.

Rescripted for the primer-only roster (the builder specialist was retired
by the removal): the user asks for a capability that does not exist;
primer consults the system collection, delegates the construction to a
session of ITSELF seeded with the `runbooks/build-platform-objects`
runbook (`base_runbook`), the session's `create_agent` call - reached
through `system__call_tool` - trips the seeded approval gate and parks
the build session, the gate is approved, the session reports what it
built, and primer finally invokes the freshly created agent and reports
its output.

The call_tool -> crud__create_agent leg pins the same gate semantics as
before: the meta-dispatch resolves the INNER tool's shipped approval
policy and parks the session that made the call - now the build session,
not primer's own session.

Core-kit topology: the seeded primer carries the core kit
(`system__call_tool` plus the wiki, ask, and inform tools) plus its extra
grants, so no capability is reached by a direct grant: the index
consult, the delegation and the construction all go through
`system__call_tool` meta-dispatch. The seeded primer is one agent row,
so primer's own roles share one scripted model; the rules disambiguate by
the request's last user message (each session is driven by its own
instruction text) and, for the operator's chain, by the preceding call id.

Only model responses are scripted. The shared e2e server runs wiki-less,
so this journey uses the house pattern for an e2e that needs wiki pages
(a `tests/e2e/test_wiki_w7_t1_lifecycle.py`-style isolated server): a
disposable server on its own port and SQLite, whose boot-time wiki build
is a prepared tree carrying the real runbook page.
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

from primer.agent.context_edits import strip_anchor
from tests._support.mock_llm import Rule
from tests._support.model_profiles import profile_id_for
from tests._support.runs import enable_gate
from tests.e2e.test_wiki_w7_t1_lifecycle import isolated_config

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


class _AfterTool(Rule):
    """Select the next scripted answer by the actual preceding call id."""

    def __init__(self, after: str, **kwargs):
        super().__init__(**kwargs)
        self.after = after

    def matches(self, request: dict) -> bool:
        last = next((m for m in reversed(request.get("messages", [])) if m.get("role") == "tool"), {})
        return super().matches(request) and last.get("tool_call_id") == self.after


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

    The build session's gated create_agent - reached through call_tool,
    which resolves the inner tool's policy - parks the BUILD session;
    there is one session id to watch and one to approve on.

    A gate is answered once: the poller keeps the gates it answered
    (``tool_call_id`` with ``gate_id``) and skips one served again.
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
            # The needle must appear in the session's own generated records: the build
            # report's needle (the BUILT-<suffix> word) is also inside the session's
            # initial instruction, so a user_input match returned before turn 1's tool
            # call had been logged and the shape assertions raced the run (primer#1124).
            generated = [item for item in log.json()["items"] if item.get("kind") != "user_input"]
            if needle in json.dumps(generated):
                return {"log": log.json(), "approvals": approvals}
        await asyncio.sleep(0.5)
    pytest.fail(f"{needle!r} never reached the transcript of {session_id} (approvals: {approvals})")


async def _tool_result(registry, model: str, call_id: str, timeout_s: float = 60.0) -> dict:
    """Poll until the captured requests carry the ACTUAL result of ``call_id``.

    The seeded primer's soft compaction anchors every message of its
    requests (tool results included), so the anchor is stripped before
    the envelope parses (the w6 journey's ``_results`` does the same).
    """
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        for req in registry.requests:
            if req.get("model") != model:
                continue
            for message in req.get("messages", []):
                if message.get("role") == "tool" and message.get("tool_call_id") == call_id:
                    try:
                        return json.loads(strip_anchor(message.get("content", "")))
                    except json.JSONDecodeError as exc:
                        pytest.fail(f"Non-JSON result for {model}/{call_id}: {str(message.get('content', ''))[:400]!r} ({exc})")
        await asyncio.sleep(0.25)
    pytest.fail(f"No actual result for {model}/{call_id}")


def _call_args(log_items: list[dict]) -> list[tuple[str, dict]]:
    """The (name, arguments) of every TOOL_CALL record in a transcript."""
    out = []
    for item in log_items:
        if item.get("kind") != "tool_call":
            continue
        payload = item.get("payload", {})
        args = payload.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {}
        out.append((payload.get("name") or "", args if isinstance(args, dict) else {}))
    return out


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

    # ----- The scripts. One model for the seeded primer's roles; -------
    # FIRST-MATCH-WINS. Primer is not directly granted create_workspace
    # _session or the unified search, so every leg runs through the
    # meta-tool, as the core kit dictates.
    registry.register(op_model, [
        # Operator, steer 2 turn 2: the new agent has answered.
        _AfterTool("c_invoke", when_last_user_contains=steer2, emit_text=f"done {marker}"),
        # Operator, steer 2 turn 1: invoke what the build made.
        Rule(when_last_user_contains=steer2,
             emit_tool="system__call_tool",
             emit_args={"toolset_id": "system", "tool_name": "invoke_agent",
                        "arguments": {"agent_id": new_agent_id, "prompt": "weather?"}},
             emit_tool_call_id="c_invoke"),
        # Operator, turn 3: the build session was created; close the turn.
        _AfterTool("c_build_session", when_last_user_contains=op_instr,
                   emit_text=f"build session launched for {built}"),
        # Operator, turn 2: the index consult came back; delegate the
        # construction to the build-platform-objects runbook.
        _AfterTool("c_grep", when_last_user_contains=op_instr,
                   emit_tool="system__call_tool",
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
        Rule(when_last_user_contains=build_brief, when_tool_result=True, emit_text=built),
        # Build child, turn 1: construct through the meta-tool. The inner
        # crud__create_agent carries the shipped approval policy, so this
        # call parks the BUILD session for approval.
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
            # Child-only environment: no inherited database/auth/wiki
            # overrides, no changes to the parent process's configuration.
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

                # ----- Seed the world, then repoint the seeded primer ---
                seeded = await client.post("/v1/setup/seed")
                assert seeded.status_code == 200, seeded.text

                # A known-id workspace the scripted creates can name
                # (the script is static; a dynamic default id is not).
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

                # No tool is gated by default; the park this journey proves
                # (the build session's create_agent tripping the gate) is
                # put on first. No restore: the server is this journey's
                # own disposable SQLite instance, torn down in the finally.
                await enable_gate(client, "crud", "create_agent")
                upd = await client.put(
                    "/v1/agents/primer",
                    json={**primer_row, "model": {"profile_id": op_profile}},
                )
                assert upd.status_code in (200, 201), upd.text

                # ----- Drive the loop -----------------------------------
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

                # ----- The loop's shape, not just its ending ------------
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
