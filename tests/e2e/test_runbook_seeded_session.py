"""A session created with ``base_runbook`` starts its system prompt with the runbook page, and keeps it after a steer.

The page text comes from the server's own wiki read, never from this test. A path outside ``runbooks/`` is a 422 and a
missing page a 404. A private server builds the page; needs ``docs/wiki`` fetched.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import httpx
import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_completed,
)
from tests._support.runbook_instance import isolated_config
from tests._support.tool_records import (
    last_tool_result as _last_tool_result,
    scenario_requests as _scenario_requests,
)

REPO = Path(__file__).resolve().parents[2]
RUNBOOK = "runbooks/plan-a-large-task"
# A stretch of the page body tells the two tool results apart in the mock's rules.
PAGE_MARK = "In this session you turn a task"
# The create's result is the session row, which carries base_runbook; a wiki read never does.
CREATE_ECHO = "base_runbook"


def prepare_wiki(root: Path) -> Path:
    """The real loader requires an index for the root and every subfolder."""
    wiki = root / "wiki"
    (wiki / "runbooks").mkdir(parents=True)
    (wiki / "index.md").write_text(
        "---\ntitle: Runbook seed acceptance wiki\nsummary: The runbook-seeded session acceptance wiki.\n---\n"
        "[Runbooks](runbooks)\n"
    )
    (wiki / "runbooks/index.md").write_text(
        "---\ntitle: Runbook seed acceptance runbooks\nsummary: The seeded session acceptance runbook.\n---\n"
        f"[Plan a large task]({RUNBOOK})\n"
    )
    shutil.copyfile(REPO / "docs/wiki" / (RUNBOOK + ".md"), wiki / (RUNBOOK + ".md"))
    return wiki


def start_server(root: Path, port: int, template_id: str, log):
    """The isolated server: prepared wiki, SQLite, auth on, child-only env."""
    wiki = prepare_wiki(root)
    config = isolated_config(root, port)
    config["default_workspace_template"] = template_id
    (root / "config.json").write_text(json.dumps(config))
    # No inherited database, auth or wiki settings; HOME is untouched.
    env = {key: value for key, value in os.environ.items() if not key.startswith("PRIMER_")}
    env.update(PRIMER_WIKI_DIR=str(wiki))
    return subprocess.Popen(
        [sys.executable, "-m", "primer", "api", "--config", str(root / "config.json")],
        cwd=REPO, env=env, stdout=log, stderr=subprocess.STDOUT,
    )


def _system_head(req: dict) -> str:
    for m in req.get("messages") or []:
        if m.get("role") == "system":
            return str(m.get("content") or "")
    raise AssertionError(f"no system message in the captured request: {req!r}")


async def _wait_for_request_with(
    registry, scenario: str, predicate, timeout_s: float = 60.0,
) -> dict:
    """Poll until a captured ``scenario`` request satisfies ``predicate``
    (checked in capture order, so the earliest matching turn wins)."""
    deadline = asyncio.get_event_loop().time() + timeout_s
    while asyncio.get_event_loop().time() < deadline:
        for req in _scenario_requests(registry, scenario):
            if predicate(req):
                return req
        await asyncio.sleep(0.5)
    raise AssertionError(f"no {scenario!r} request matched within {timeout_s}s")


async def _wait_for_new_request(
    registry, scenario: str, before: int, timeout_s: float = 60.0,
) -> dict:
    """Poll until a scenario request lands past ``before`` (count captured
    BEFORE the step that drives it)."""
    deadline = asyncio.get_event_loop().time() + timeout_s
    while asyncio.get_event_loop().time() < deadline:
        reqs = _scenario_requests(registry, scenario)
        if len(reqs) > before:
            return reqs[-1]
        await asyncio.sleep(0.5)
    raise AssertionError(f"no new model request landed within {timeout_s}s (scenario {scenario!r})")


@pytest.mark.asyncio
async def test_a_session_seeded_with_a_runbook_opens_its_prompt_and_survives_a_steer(
    mock_llm, unique_suffix, tmp_path, unused_tcp_port,
) -> None:
    registry, base_url = mock_llm
    scenario_driver = f"scripted:rsdrv-{unique_suffix}"
    scenario_seeded = f"scripted:rsseed-{unique_suffix}"
    template_id = f"tpl-rs{unique_suffix}"
    process = None
    try:
        with (tmp_path / "server.stdout").open("wb") as log:
            process = start_server(tmp_path, unused_tcp_port, template_id, log)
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
                    pytest.fail("isolated runbook-seed server did not become healthy")

                response = await client.post(
                    "/v1/auth/register",
                    json={"username": "rs-admin", "password": "rs-admin-password-123"},
                )
                assert response.status_code in (200, 201), response.text
                response = await client.post(
                    "/v1/auth/login",
                    json={"username": "rs-admin", "password": "rs-admin-password-123"},
                )
                assert response.status_code == 200, response.text

                # First match wins, and the create's result echoes the page text and ref, so the done rule must outrank
                # the create rule.
                wid = await make_local_workspace(
                    client, suffix=f"rs{unique_suffix}", root=tmp_path / "workspaces",
                )
                seeded_agent = await make_scripted_agent(
                    client, registry, base_url,
                    suffix=f"rsseed{unique_suffix}", scenario=scenario_seeded,
                    tools=[], rules=[Rule(emit_text="ready")],
                )
                driver = await make_scripted_agent(
                    client, registry, base_url,
                    suffix=f"rsdrv{unique_suffix}", scenario=scenario_driver,
                    tools=["system__wiki_read", "workspaces__create_workspace_session"],
                    rules=[
                        Rule(
                            when_tool_result=False,
                            emit_tool="system__wiki_read",
                            emit_args={"path": RUNBOOK},
                        ),
                        Rule(when_last_tool_result_contains=CREATE_ECHO, emit_text="done"),
                        Rule(
                            when_last_tool_result_contains=PAGE_MARK,
                            emit_tool="workspaces__create_workspace_session",
                            emit_args={
                                "workspace_id": wid,
                                "binding": {"kind": "agent", "agent_id": seeded_agent["agent_id"]},
                                "base_runbook": RUNBOOK,
                                "initial_instructions": "Say ready.",
                                "auto_start": True,
                            },
                        ),
                    ],
                )
                # The ensure pass seeds the built-in toolsets the driver's
                # tools resolve against.
                response = await client.post("/v1/setup/seed")
                assert response.status_code == 200, response.text
                await start_agent_session(
                    client, workspace_id=wid, agent_id=driver["agent_id"],
                    instructions="Seed the planning session.",
                )

                # The expected text is the body the server's own wiki read returned.
                read_req = await _wait_for_request_with(
                    registry, scenario_driver,
                    lambda req: PAGE_MARK in _last_tool_result(req),
                )
                expected = json.loads(_last_tool_result(read_req))["body"]
                assert PAGE_MARK in expected

                # The created row carries the page text verbatim and the ref.
                create_req = await _wait_for_request_with(
                    registry, scenario_driver,
                    lambda req: CREATE_ECHO in _last_tool_result(req),
                )
                created = json.loads(_last_tool_result(create_req))
                sid = created["id"]
                assert created["base_prompt"] == expected, (
                    "the create must store the page text verbatim as the base prompt"
                )
                assert created["base_runbook"]["path"] == RUNBOOK
                assert created["base_runbook"]["wiki_content_hash"], (
                    "the fetched wiki build stamped this install, so the ref carries its content hash"
                )

                # The first model request opens with the page text.
                launch_req = await _wait_for_request_with(
                    registry, scenario_seeded, lambda req: True,
                )
                head = _system_head(launch_req)
                assert head.startswith(expected + "\n\n"), (
                    f"the seeded launch turn lost the runbook head: {head[:120]!r}"
                )
                await wait_completed(client, sid)

                # A steer keeps the runbook first and leaves the row's fields unchanged.
                before = (await client.get(f"/v1/sessions/{sid}")).json()
                assert before["base_prompt"] == expected
                assert before["base_runbook"]["path"] == RUNBOOK
                n_before_steer = len(_scenario_requests(registry, scenario_seeded))
                r = await client.post(
                    f"/v1/workspaces/{wid}/sessions/{sid}/steer",
                    json={"instruction": "Restate your standing instructions."},
                )
                assert r.status_code == 200, r.text
                steer_req = await _wait_for_new_request(registry, scenario_seeded, n_before_steer)
                head = _system_head(steer_req)
                assert head.startswith(expected + "\n\n"), (
                    f"the steer turn lost the runbook head: {head[:120]!r}"
                )
                await wait_completed(client, sid)
                after = (await client.get(f"/v1/sessions/{sid}")).json()
                assert after["base_prompt"] == before["base_prompt"] == expected
                assert after["base_runbook"] == before["base_runbook"]

                # Outside runbooks/ is a 422, a missing page a 404.
                r = await client.post(
                    f"/v1/workspaces/{wid}/sessions",
                    json={
                        "binding": {"kind": "agent", "agent_id": driver["agent_id"]},
                        "base_runbook": "runbooks/../start-here/x",
                        "auto_start": False,
                    },
                )
                assert r.status_code == 422, r.text
                assert "base_runbook must name a page under runbooks/" in r.text
                r = await client.post(
                    f"/v1/workspaces/{wid}/sessions",
                    json={
                        "binding": {"kind": "agent", "agent_id": driver["agent_id"]},
                        "base_runbook": "runbooks/no-such-page",
                        "auto_start": False,
                    },
                )
                assert r.status_code == 404, r.text
                assert "runbooks/no-such-page" in r.text
    finally:
        if process is not None:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                await asyncio.to_thread(process.wait, timeout=5)
