"""The conductor loop end to end: primer delegates to sessions of itself.

Rescripted for the primer-only roster (the four specialist agents were
retired by the removal): the conductor no longer invokes seeded
specialists inline - it starts a session of ITSELF seeded with the
runbook for the job (`base_runbook`) and drives the work there. This
journey proves the new loop against a live server:

* the seeded roster is the primer alone (the retired ids are gone);
* the operator's primer delegates a multi-step task by creating a
  planning session seeded with `runbooks/plan-a-large-task` and an
  executing session seeded with `runbooks/run-a-tool-for-a-request`;
* the seeded page opens each child's base prompt verbatim;
* every role reaches capability through `system__call_tool` meta-dispatch
  (the core kit), and the nested calls land on the unified search with a
  `mode_used` report.

Only model responses are scripted. The shared e2e server runs wiki-less,
so this journey uses the house pattern for an e2e that needs wiki pages
(a `tests/e2e/test_wiki_w7_t1_lifecycle.py`-style isolated server): a
disposable server on its own port and SQLite, whose boot-time wiki build
is a prepared tree carrying the real runbook pages. The seeded primer is
one agent row, so all roles share one scripted model; the rules
disambiguate by the request's last user message (each session is driven
by its own instruction text) and, for the operator's chain, by the
preceding call id.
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
from tests.e2e.test_wiki_w7_t1_lifecycle import isolated_config

REPO = Path(__file__).resolve().parents[2]
PLAN_RUNBOOK = "runbooks/plan-a-large-task"
RUN_RUNBOOK = "runbooks/run-a-tool-for-a-request"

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
        "---\ntitle: Conductor acceptance wiki\nsummary: The conductor loop acceptance wiki.\n---\n"
        "[Runbooks](runbooks)\n"
    )
    (wiki / "runbooks/index.md").write_text(
        "---\ntitle: Conductor acceptance runbooks\nsummary: The conductor loop acceptance runbooks.\n---\n"
        f"[Plan a large task]({PLAN_RUNBOOK})\n"
        f"[Run a tool for a request]({RUN_RUNBOOK})\n"
    )
    for name in (PLAN_RUNBOOK, RUN_RUNBOOK):
        shutil.copyfile(REPO / "docs/wiki" / (name + ".md"), wiki / (name + ".md"))
    return wiki


def _page_body(page: str) -> str:
    """The stored body of a runbook page (the fixture file minus frontmatter)."""
    return (REPO / "docs/wiki" / (page + ".md")).read_text(encoding="utf-8").split("---", 2)[2].strip()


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


async def _transcript(client: httpx.AsyncClient, session_id: str, needle: str, timeout_s: float = 120.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        response = await client.get(f"/v1/sessions/{session_id}/messages", params={"limit": 500})
        if response.status_code == 200 and needle in json.dumps(response.json()):
            return
        await asyncio.sleep(0.5)
    state = await client.get(f"/v1/sessions/{session_id}")
    pytest.fail(f"{needle!r} never reached the transcript of {session_id}: {state.text}")


@pytest.mark.asyncio
async def test_primer_conducts_through_runbook_sessions(
    mock_llm, unique_suffix, tmp_path, unused_tcp_port,
) -> None:
    registry, mock_url = mock_llm
    op_model = f"cd-op-{unique_suffix}"
    provider_id = f"llm-cd-{unique_suffix}"
    op_profile = profile_id_for(provider_id, op_model)
    template_id = f"tpl-cd{unique_suffix}"
    target = f"cd-run-{unique_suffix}"
    op_instr = f"CONDUCT-{unique_suffix}: I need a digest of this install's agents; plan it first."
    plan_brief = (
        f"Plan CONDUCT-{unique_suffix}: produce a short plan to digest this install's agents. "
        f"Ground the plan in the system collection before you write it."
    )
    run_brief = (
        f"Run CONDUCT-{unique_suffix}: fetch the agents digest. "
        f"Reach the capability through the tool you find; no direct grant."
    )
    plan_text = f"PLAN-{unique_suffix}: 1. runbook run-a-tool-for-a-request: fetch the agents digest"
    ran_text = f"RAN-{unique_suffix}: the agents digest is fetched"
    marker = f"CONDUCTED-{unique_suffix}"

    # ----- The scripts. ONE model for every role; FIRST-MATCH-WINS ------
    # Primer is not directly granted create_workspace_session, so the
    # operator reaches it through the meta-tool, as it reaches everything.
    registry.register(op_model, [
        # Operator, turn 3: both sessions were launched; conclude.
        _AfterTool("c_run_create", when_last_user_contains=op_instr,
                   emit_text=f"done {marker} - planned and run through sessions seeded with the runbooks"),
        # Operator, turn 2: the planning session was created; launch the
        # executing one.
        _AfterTool("c_plan_create", when_last_user_contains=op_instr,
                   emit_tool="system__call_tool",
                   emit_args={
                       "toolset_id": "workspaces",
                       "tool_name": "create_workspace_session",
                       "arguments": {
                           "workspace_id": target,
                           "binding": {"kind": "agent", "agent_id": "primer"},
                           "base_runbook": RUN_RUNBOOK,
                           "initial_instructions": run_brief,
                           "autonomous": True,
                           "auto_start": True,
                       },
                   },
                   emit_tool_call_id="c_run_create"),
        # Operator, turn 1: multi-step work is delegated to the planning
        # runbook first.
        Rule(when_last_user_contains=op_instr, when_tool_result=False,
             emit_tool="system__call_tool",
             emit_args={
                 "toolset_id": "workspaces",
                 "tool_name": "create_workspace_session",
                 "arguments": {
                     "workspace_id": target,
                     "binding": {"kind": "agent", "agent_id": "primer"},
                     "base_runbook": PLAN_RUNBOOK,
                     "initial_instructions": plan_brief,
                     "autonomous": True,
                     "auto_start": True,
                 },
             },
             emit_tool_call_id="c_plan_create"),
        # Planning child, turn 2: grounded; emit the plan as the final answer.
        Rule(when_last_user_contains=plan_brief, when_tool_result=True, emit_text=plan_text),
        # Planning child, turn 1: ground in the system collection first,
        # through the unified search reached via the meta-tool.
        Rule(when_last_user_contains=plan_brief, when_tool_result=False,
             emit_tool="system__call_tool",
             emit_args={"toolset_id": "collections", "tool_name": "search",
                        "arguments": {"collection": "system", "query": "agents digest"}},
             emit_tool_call_id="c_plan_ground"),
        # Executing child, turn 2: its nested call returned; report.
        Rule(when_last_user_contains=run_brief, when_tool_result=True, emit_text=ran_text),
        # Executing child, turn 1: reach the capability through the
        # meta-tool (the seeded primer is not directly granted the unified
        # search), so the transcript must carry a mode_used from a call
        # nobody is granted.
        Rule(when_last_user_contains=run_brief, when_tool_result=False,
             emit_tool="system__call_tool",
             emit_args={"toolset_id": "collections", "tool_name": "search",
                        "arguments": {"collection": "system", "query": "agents"}},
             emit_tool_call_id="c_run_exec"),
    ])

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
                    pytest.fail("isolated conductor server did not become healthy")

                response = await client.post(
                    "/v1/auth/register",
                    json={"username": "cd-admin", "password": "cd-admin-password-123"},
                )
                assert response.status_code in (200, 201), response.text
                response = await client.post(
                    "/v1/auth/login",
                    json={"username": "cd-admin", "password": "cd-admin-password-123"},
                )
                assert response.status_code == 200, response.text

                for plural, body in (
                    ("workspace_providers", {"id": "cd-local", "provider": "local",
                                             "config": {"kind": "local", "root_path": str(tmp_path / "workspaces")}}),
                    ("workspace_templates", {"id": template_id, "description": "Conductor isolated template",
                                             "provider_id": "cd-local", "backend": {"kind": "local"}}),
                    ("llm_providers", {"id": provider_id, "provider": "openchat",
                                       "config": {"url": mock_url, "flavor": "lmstudio"},
                                       "limits": {"max_concurrency": 4}}),
                    # 64000 keeps the seeded primer's soft compaction (0.8)
                    # out of these small transcripts.
                    ("model_profiles", {"id": op_profile, "description": "conductor scripted profile",
                                        "provider_id": provider_id, "model_name": op_model,
                                        "context_length": 64000}),
                ):
                    response = await client.post(f"/v1/{plural}", json=body)
                    assert response.status_code in (200, 201), response.text

                seeded = await client.post("/v1/setup/seed")
                assert seeded.status_code == 200, seeded.text

                # A known-id workspace the scripted creates can name
                # (the script is static; a dynamic default id is not).
                response = await client.post(
                    "/v1/workspaces", json={"id": target, "template_id": template_id},
                )
                assert response.status_code in (200, 201), response.text

                # ----- The roster: the primer alone, and its grants -----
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

                # Repoint the seeded primer at the script.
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
                op_sid = sess.json()["id"]
                steer = await client.post(
                    f"/v1/workspaces/{target}/sessions/{op_sid}/steer",
                    json={"instruction": op_instr},
                )
                assert steer.status_code in (200, 201, 202), steer.text

                # The two runbook-seeded children, from the ACTUAL create
                # results the operator's turn produced.
                created_plan = await _tool_result(registry, op_model, "c_plan_create")
                created_run = await _tool_result(registry, op_model, "c_run_create")
                plan_sid = created_plan["id"]
                run_sid = created_run["id"]
                assert created_plan["base_runbook"]["path"] == PLAN_RUNBOOK
                assert created_run["base_runbook"]["path"] == RUN_RUNBOOK

                await _transcript(client, plan_sid, plan_text)
                await _transcript(client, run_sid, ran_text)
                await _transcript(client, op_sid, f"done {marker}")

                # ----- The loop's shape, not just its ending -------------
                plan_row = (await client.get(f"/v1/sessions/{plan_sid}")).json()
                run_row = (await client.get(f"/v1/sessions/{run_sid}")).json()
                assert plan_row["binding"]["agent_id"] == "primer"
                assert run_row["binding"]["agent_id"] == "primer"
                for row, page in ((plan_row, PLAN_RUNBOOK), (run_row, RUN_RUNBOOK)):
                    assert row["base_runbook"]["path"] == page
                    head = _page_body(page).splitlines()[0]
                    assert head in row["base_prompt"], (
                        f"the seeded head of {page} is missing from the base prompt: "
                        f"{str(row['base_prompt'])[:120]!r}"
                    )

                # Each child reached the unified search through the meta-tool
                # (the core kit), with a mode_used report from the nested call.
                for call_id, brief in (("c_plan_ground", plan_brief), ("c_run_exec", run_brief)):
                    found = False
                    deadline = asyncio.get_running_loop().time() + 60
                    while asyncio.get_running_loop().time() < deadline and not found:
                        for req in registry.requests:
                            if req.get("model") != op_model or "mode_used" not in json.dumps(req):
                                continue
                            last_user = next(
                                (m.get("content", "") for m in reversed(req.get("messages", []))
                                 if m.get("role") == "user"), ""
                            )
                            has_call = any(
                                m.get("role") == "tool" and m.get("tool_call_id") == call_id
                                for m in req.get("messages", [])
                            )
                            if brief in str(last_user) and has_call:
                                assert "system__call_tool" in json.dumps(req)
                                found = True
                                break
                        await asyncio.sleep(0.25)
                    assert found, f"no mode_used request for {brief!r} / {call_id}"

                op_log = (await client.get(f"/v1/sessions/{op_sid}/messages", params={"limit": 500})).json()
                op_calls = _call_args(op_log["items"])
                assert any(
                    name == "system__call_tool"
                    and args.get("toolset_id") == "workspaces"
                    and args.get("tool_name") == "create_workspace_session"
                    and (args.get("arguments") or {}).get("base_runbook")
                    for name, args in op_calls
                ), "the delegation must go through create_workspace_session (base_runbook)"
    finally:
        if process is not None:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                await asyncio.to_thread(process.wait, timeout=5)
