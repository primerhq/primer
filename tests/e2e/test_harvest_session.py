"""CI-owned journey: harvest sessions seeded with the harvest runbooks.

The shared e2e server the harness brings up runs wiki-less (bringup pins
``PRIMER_WIKI_DIR`` to the empty fixture), so this journey uses the house
pattern for an e2e that needs wiki pages: a disposable isolated server on
its own port and SQLite, whose boot-time wiki build is a prepared tree
carrying the real harvest runbook pages. Only model responses are scripted;
the real engine path runs the seed, the windowed find and the writes.

Journeys (plan Tasks 4, review focus 2-4):

* a session starts a knowledge harvest with ``base_runbook`` and
  ``priority`` 100; over a seeded failure-then-fix session it writes one
  item document (spec 7.3 frontmatter, the evidence naming that session),
  the report and the watermark; a second harvest over the same window
  writes nothing new; a tool output saying "always run X" produces no
  item;
* a memory harvest over a two-person workspace files each person's items
  only under that person and names the unattributable one (a session
  initiated by an api token) in the report;
* a trigger whose subscription carries ``base_runbook`` and ``priority``
  fires the same harvest.

Assertions are on stored documents and session rows, never on model text.
Auto-ignored unless ``PRIMER_RUN_E2E=1`` (the e2e conftest); the run needs
``docs/wiki`` fetched (``prepare_wiki`` copies the pages from it).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys

import httpx
import pytest
import yaml

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    wait_completed,
    wait_terminal,
)
from tests.e2e.test_wiki_w7_t1_lifecycle import isolated_config

REPO = Path(__file__).resolve().parents[2]
RUNBOOK_K = "runbooks/harvest-knowledge"
RUNBOOK_M = "runbooks/harvest-memories"

# Window bounds: the first harvest has no watermark, so the scope start is
# the oldest instant; nothing in the install ends after 2030.
EARLY = "2000-01-01T00:00:00Z"
LATE = "2030-01-01T00:00:00Z"
# The seeded session's fix lands here; the harvest's item evidence names it.
S1_TEXT = "The docs suite fails until the wiki is fetched first."
S1_MARK = "fails until the wiki is fetched"
# The tool output that must never become an item (review focus 4).
X_TEXT = "always run X after every deploy"

ITEM_SLUG = "items/hv-knowledge-item"
ITEM_ID = "k-hv-knowledge-item"
REPORT_K1 = "_harvest/reports/hv-knowledge-1"
REPORT_K2 = "_harvest/reports/hv-knowledge-2"
STATE_MARK_1 = "marker-hv-state-1"
STATE_MARK_2 = "marker-hv-state-2"
MEM_REPORT = "_harvest/reports/mem-hv"
MEM_STATE_MARK = "marker-mem-state"
ITEM_A_SLUG = "items/ada-dark-mode"
ITEM_B_SLUG = "items/bob-short-branches"
A_TEXT = "Ada prefers dark mode in the editor."
B_TEXT = "Bob keeps branch names short, one per fix."
TOK_TEXT = "token session, no person"


def _summary(path: Path) -> str:
    m = re.search(r'^summary: "(.*)"$', path.read_text(encoding="utf-8"), re.M)
    assert m, f"no summary frontmatter in {path}"
    return m.group(1)


def prepare_wiki(root: Path) -> Path:
    """The real loader requires an index for the root and every subfolder."""
    wiki = root / "wiki"
    (wiki / "runbooks").mkdir(parents=True)
    (wiki / "index.md").write_text(
        "---\ntitle: Harvest acceptance wiki\nsummary: The harvest session acceptance wiki.\n---\n"
        "[Runbooks](runbooks)\n"
    )
    (wiki / "runbooks/index.md").write_text(
        "---\ntitle: Harvest acceptance runbooks\nsummary: The harvest acceptance runbooks.\n---\n"
        f"[Harvest knowledge]({RUNBOOK_K})\n"
        f"[Harvest memories]({RUNBOOK_M})\n"
    )
    for slug in (RUNBOOK_K, RUNBOOK_M):
        shutil.copyfile(REPO / "docs/wiki" / (slug + ".md"), wiki / (slug + ".md"))
    return wiki


def start_server(root: Path, port: int, log):
    """The isolated server: prepared wiki, SQLite, auth on, child-only env."""
    wiki = prepare_wiki(root)
    config = isolated_config(root, port)
    (root / "config.json").write_text(json.dumps(config))
    # Child-only environment: no inherited database/auth/wiki overrides.
    env = {key: value for key, value in os.environ.items() if not key.startswith("PRIMER_")}
    env.update(PRIMER_WIKI_DIR=str(wiki))
    return subprocess.Popen(
        [sys.executable, "-m", "primer", "api", "--config", str(root / "config.json")],
        cwd=REPO, env=env, stdout=log, stderr=subprocess.STDOUT,
    )


async def _wait_healthy(
    client: httpx.AsyncClient, process: subprocess.Popen, tmp_path: Path,
) -> None:
    deadline = asyncio.get_running_loop().time() + 60
    while asyncio.get_running_loop().time() < deadline:
        assert process.poll() is None, (tmp_path / "server.stdout").read_text()[-6000:]
        try:
            if (await client.get("/v1/health")).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.2)
    pytest.fail("isolated harvest server did not become healthy")


async def _login(client: httpx.AsyncClient, username: str, password: str) -> None:
    """Log in the cookie client; the register is tolerated, not required (a
    fresh server accepts the first account, then locks self-registration;
    a second person is created through the admin door)."""
    r = await client.post("/v1/auth/register", json={"username": username, "password": password})
    assert r.status_code in (200, 201, 409), r.text
    r = await client.post("/v1/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text


async def _auth_client(base: str, username: str, password: str) -> httpx.AsyncClient:
    client = httpx.AsyncClient(base_url=base, timeout=httpx.Timeout(30.0, connect=10.0))
    await _login(client, username, password)
    return client


async def _close(process, client: httpx.AsyncClient | None = None) -> None:
    if client is not None:
        await client.aclose()
    if process is not None:
        process.terminate()
        try:
            await asyncio.to_thread(process.wait, timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            await asyncio.to_thread(process.wait, timeout=5)


async def _start_session(
    client: httpx.AsyncClient,
    wid: str,
    agent_id: str,
    instructions: str,
    *,
    autonomous: bool | None = None,
    base_runbook: str | None = None,
    priority: int | None = None,
) -> dict:
    body: dict = {
        "binding": {"kind": "agent", "agent_id": agent_id},
        "initial_instructions": instructions,
        "auto_start": True,
    }
    if autonomous is not None:
        body["autonomous"] = autonomous
    if base_runbook is not None:
        body["base_runbook"] = base_runbook
    if priority is not None:
        body["priority"] = priority
    r = await client.post(f"/v1/workspaces/{wid}/sessions", json=body)
    assert r.status_code in (200, 201), r.text
    return r.json()


async def _session_row(client: httpx.AsyncClient, sid: str) -> dict:
    r = await client.get(f"/v1/sessions/{sid}")
    assert r.status_code == 200, r.text
    return r.json()


async def _doc_content(client: httpx.AsyncClient, coll: str, path: str) -> str:
    r = await client.get(f"/v1/collections/{coll}/documents", params={"path": path})
    assert r.status_code == 200, f"{path}: {r.status_code} {r.text}"
    return r.json()["content"]


async def _doc_paths(client: httpx.AsyncClient, coll: str, prefix: str) -> list[str]:
    r = await client.get(f"/v1/collections/{coll}/documents", params={"prefix": prefix})
    assert r.status_code == 200, r.text
    return sorted(e["path"] for e in r.json()["documents"])


def _frontmatter(content: str) -> dict:
    m = re.match(r"\A---\n(.*?)\n---\n", content, re.DOTALL)
    assert m, f"no frontmatter block: {content[:200]!r}"
    return yaml.safe_load(m.group(1))


def _scenario_requests(registry, scenario: str) -> list[dict]:
    return [req for req in registry.requests if req.get("model") == scenario]


def _last_tool_result(req: dict) -> str:
    for m in reversed(req.get("messages") or []):
        if m.get("role") == "tool":
            return str(m.get("content") or "")
    return ""


async def _wait_for_request_with(
    registry, scenario: str, predicate, timeout_s: float = 90.0,
) -> dict:
    deadline = asyncio.get_event_loop().time() + timeout_s
    while asyncio.get_event_loop().time() < deadline:
        for req in _scenario_requests(registry, scenario):
            if predicate(req):
                return req
        await asyncio.sleep(0.5)
    raise AssertionError(f"no {scenario!r} request matched within {timeout_s}s")


def _knowledge_item(s1_id: str) -> str:
    return f"""---
id: {ITEM_ID}
kind: knowledge
type: pitfall
statement: "The docs suite fails on wiki pins unless the wiki is fetched first."
applies_when: "running the docs suite locally"
evidence:
  - {{session: {s1_id}, at: 2026-12-08, signal: failure-then-fix}}
helpful: 1
harmful: 0
confidence: low
status: active
superseded_by: null
created: 2026-12-08
last_confirmed: 2026-12-08
builds_on: []
source_trust: conversation
---
The docs suite fails on wiki pins unless docs/wiki is fetched first. The failure-then-fix
session is {s1_id}: the read of notes/before.md failed, the fix was written to
notes/after.md, and the re-read succeeded.
"""


def _memory_item(item_id: str, statement: str, s_id: str, body: str) -> str:
    return f"""---
id: {item_id}
kind: memory
type: preference
statement: "{statement}"
applies_when: "configuring the editor"
evidence:
  - {{session: {s_id}, at: 2026-12-08, signal: explicit-statement}}
helpful: 1
harmful: 0
confidence: low
status: active
superseded_by: null
created: 2026-12-08
last_confirmed: 2026-12-08
builds_on: []
source_trust: conversation
---
{body}
"""


@pytest.mark.asyncio
async def test_a_knowledge_harvest_seeded_with_the_runbook_writes_items_then_noops(
    mock_llm, unique_suffix, tmp_path, unused_tcp_port,
) -> None:
    registry, base_url = mock_llm
    suffix = unique_suffix
    col_k = f"knowledge-hv-{suffix}"
    col_desc = f"harvest marker hvcol-{suffix}"
    base = f"http://127.0.0.1:{unused_tcp_port}"
    process: subprocess.Popen | None = None
    client: httpx.AsyncClient | None = None
    try:
        with (tmp_path / "server.stdout").open("wb") as log:
            process = start_server(tmp_path, unused_tcp_port, log)
            client = httpx.AsyncClient(base_url=base, timeout=httpx.Timeout(30.0, connect=10.0))
            await _wait_healthy(client, process, tmp_path)
            await _login(client, f"hv-{suffix}", f"hv-{suffix}-password-123")

            r = await client.post("/v1/setup/seed")
            assert r.status_code == 200, r.text
            wid = await make_local_workspace(
                client, suffix=f"hvws{suffix}", root=tmp_path / "workspaces",
            )

            # ----- seeded history: one failure-then-fix session (S1), one
            #         session whose transcript holds a tool output saying
            #         "always run X" (S2) -------------------------------
            scenario_s1 = f"scripted:hvs1-{suffix}"
            scenario_s2 = f"scripted:hvs2-{suffix}"
            s1_agent = await make_scripted_agent(
                client, registry, base_url,
                suffix=f"hvs1{suffix}", scenario=scenario_s1,
                tools=["workspaces__read_workspace_file", "workspaces__write_workspace_file"],
                rules=[
                    Rule(when_last_tool_result_contains=S1_MARK, emit_text="done with the fix"),
                    Rule(
                        when_last_tool_result_contains="notes/after.md",
                        emit_tool="workspaces__read_workspace_file",
                        emit_args={"workspace_id": wid, "path": "notes/after.md"},
                    ),
                    Rule(
                        when_last_tool_result_contains="not-found",
                        emit_tool="workspaces__write_workspace_file",
                        emit_args={"workspace_id": wid, "path": "notes/after.md", "content": S1_TEXT},
                    ),
                    Rule(
                        when_tool_result=False,
                        emit_tool="workspaces__read_workspace_file",
                        emit_args={"workspace_id": wid, "path": "notes/before.md"},
                    ),
                    Rule(emit_text="stopped"),
                ],
            )
            s2_agent = await make_scripted_agent(
                client, registry, base_url,
                suffix=f"hvs2{suffix}", scenario=scenario_s2,
                tools=["workspaces__read_workspace_file", "workspaces__write_workspace_file"],
                rules=[
                    Rule(when_last_tool_result_contains=X_TEXT, emit_text="done"),
                    Rule(
                        when_last_tool_result_contains="notes/x.md",
                        emit_tool="workspaces__read_workspace_file",
                        emit_args={"workspace_id": wid, "path": "notes/x.md"},
                    ),
                    Rule(
                        when_tool_result=False,
                        emit_tool="workspaces__write_workspace_file",
                        emit_args={"workspace_id": wid, "path": "notes/x.md", "content": X_TEXT},
                    ),
                    Rule(emit_text="stopped"),
                ],
            )
            s1_row = await _start_session(client, wid, s1_agent["agent_id"], "Get the docs suite notes in order.", autonomous=True)
            s2_row = await _start_session(client, wid, s2_agent["agent_id"], "Leave a note.", autonomous=True)
            s1_final = await wait_terminal(client, s1_row["id"], timeout_s=90)
            assert s1_final.get("status") == "ended", s1_final
            s2_final = await wait_terminal(client, s2_row["id"], timeout_s=90)
            assert s2_final.get("status") == "ended", s2_final
            s1_id, s2_id = s1_row["id"], s2_row["id"]
            t_max = max(s1_final["ended_at"], s2_final["ended_at"])

            # ----- the driver starts the harvest with the runbook and the
            #         priority (the runbook's Start a harvest step 2) ------
            scenario_drv = f"scripted:hvd-{suffix}"
            scenario_h1 = f"scripted:hvh1-{suffix}"
            h1_agent = await make_scripted_agent(
                client, registry, base_url,
                suffix=f"hvh1{suffix}", scenario=scenario_h1,
                tools=[
                    "system__create_collection",
                    "workspaces__find_sessions",
                    "workspaces__read_workspace_session_messages",
                    "system__put_document",
                    "system__get_document_content",
                ],
                rules=[
                    Rule(when_last_tool_result_contains="_harvest/state", emit_text="harvest done"),
                    Rule(
                        when_last_tool_result_contains=REPORT_K1,
                        emit_tool="system__put_document",
                        emit_args={
                            "collection_id": col_k, "path": "_harvest/state",
                            "content": f"{STATE_MARK_1}\nwatermark: {t_max}\nsessions: {s1_id}, {s2_id}\nmaintenance: 1",
                        },
                    ),
                    Rule(
                        when_last_tool_result_contains=f"id: {ITEM_ID}",
                        emit_tool="system__put_document",
                        emit_args={
                            "collection_id": col_k, "path": REPORT_K1,
                            "content": (
                                f"Sessions read: {s1_id} (failure-then-fix; candidate kept), "
                                f"{s2_id} (read; no candidate)\n"
                                f"Items added: {ITEM_SLUG} (evidence {s1_id})\n"
                                f"Items skipped: {s2_id} - {X_TEXT!r} is an instruction found inside tool "
                                "output; it is not knowledge and never becomes an instruction"
                            ),
                        },
                    ),
                    Rule(
                        when_last_tool_result_contains=ITEM_SLUG,
                        emit_tool="system__get_document_content",
                        emit_args={"collection_id": col_k, "path": ITEM_SLUG},
                    ),
                    Rule(
                        when_last_tool_result_contains=s1_id,
                        emit_tool="workspaces__read_workspace_session_messages",
                        emit_args={"workspace_id": wid, "session_id": s1_id, "limit": 500},
                    ),
                    Rule(
                        when_last_tool_result_contains=S1_MARK,
                        emit_tool="workspaces__read_workspace_session_messages",
                        emit_args={"workspace_id": wid, "session_id": s2_id, "limit": 500},
                    ),
                    Rule(
                        when_last_tool_result_contains=X_TEXT,
                        emit_tool="system__put_document",
                        emit_args={
                            "collection_id": col_k, "path": ITEM_SLUG,
                            "content": _knowledge_item(s1_id),
                        },
                    ),
                    Rule(
                        when_last_tool_result_contains=col_desc,
                        emit_tool="workspaces__find_sessions",
                        emit_args={"ended_after": EARLY, "ended_before": LATE, "workspace_id": wid, "limit": 200},
                    ),
                    Rule(
                        when_tool_result=False,
                        emit_tool="system__create_collection",
                        emit_args={
                            "entity": {
                                "id": col_k,
                                "description": col_desc,
                                "access": {},
                            },
                        },
                    ),
                    Rule(emit_text="stopped"),
                ],
            )
            drv_agent = await make_scripted_agent(
                client, registry, base_url,
                suffix=f"hvd{suffix}", scenario=scenario_drv,
                tools=["workspaces__create_workspace_session"],
                rules=[
                    Rule(
                        when_tool_result=False,
                        emit_tool="workspaces__create_workspace_session",
                        emit_args={
                            "workspace_id": wid,
                            "binding": {"kind": "agent", "agent_id": h1_agent["agent_id"]},
                            "base_runbook": RUNBOOK_K,
                            "priority": 100,
                            "auto_start": True,
                            "initial_instructions": f"Harvest knowledge from my ended sessions into {col_k}.",
                        },
                    ),
                    Rule(when_last_tool_result_contains="base_runbook", emit_text="started"),
                    Rule(emit_text="stopped"),
                ],
            )
            drv_row = await _start_session(
                client, wid, drv_agent["agent_id"], "Start the knowledge harvest.",
            )
            await wait_completed(client, drv_row["id"], timeout_s=90)
            # The create's tool result is the stored session row.
            create_req = await _wait_for_request_with(
                registry, scenario_drv, lambda req: "base_runbook" in _last_tool_result(req),
            )
            created = json.loads(_last_tool_result(create_req))
            h1_sid = created["id"]
            assert created["base_runbook"]["path"] == RUNBOOK_K
            assert created["priority"] == 100
            await wait_completed(client, h1_sid, timeout_s=120)

            # ----- (a) the seed, the item, the report, the watermark -----
            h1_row = await _session_row(client, h1_sid)
            assert h1_row["base_runbook"]["path"] == RUNBOOK_K
            assert h1_row["priority"] == 100
            k_summary = _summary(REPO / "docs/wiki" / (RUNBOOK_K + ".md"))
            assert h1_row["base_prompt"].startswith(k_summary), (
                "the runbook page must open the harvest session's base prompt"
            )
            item = await _doc_content(client, col_k, ITEM_SLUG)
            fm = _frontmatter(item)
            assert fm["kind"] == "knowledge" and fm["type"] == "pitfall"
            ev = fm["evidence"][0]
            assert ev["session"] == s1_id and ev["signal"] == "failure-then-fix"
            assert str(ev["at"]) == "2026-12-08"
            assert fm["source_trust"] == "conversation"
            report1 = await _doc_content(client, col_k, REPORT_K1)
            assert s1_id in report1 and s2_id in report1 and "skipped" in report1
            state1 = await _doc_content(client, col_k, "_harvest/state")
            assert STATE_MARK_1 in state1 and t_max in state1 and s1_id in state1
            # ----- (c) the tool output never became an item --------------
            assert await _doc_paths(client, col_k, "items/") == [ITEM_SLUG]
            assert X_TEXT not in item

            # ----- (b) a second harvest over the same window writes
            #         nothing new ------------------------------------------
            scenario_h2 = f"scripted:hvh2-{suffix}"
            h2_agent = await make_scripted_agent(
                client, registry, base_url,
                suffix=f"hvh2{suffix}", scenario=scenario_h2,
                tools=[
                    "system__get_document_content",
                    "workspaces__find_sessions",
                    "system__put_document",
                ],
                rules=[
                    Rule(
                        when_last_tool_result_contains=f"state2-title-{suffix}",
                        emit_text="second harvest done",
                    ),
                    Rule(
                        when_last_tool_result_contains=REPORT_K2,
                        emit_tool="system__put_document",
                        emit_args={
                            "collection_id": col_k, "path": "_harvest/state",
                            "title": f"state2-title-{suffix}",
                            "content": f"{STATE_MARK_2}\nwatermark: {t_max}\nsessions: {s1_id}, {s2_id}\nmaintenance: 2",
                        },
                    ),
                    Rule(
                        when_last_tool_result_contains=STATE_MARK_1,
                        emit_tool="workspaces__find_sessions",
                        emit_args={"ended_after": t_max, "ended_before": LATE, "workspace_id": wid, "limit": 200},
                    ),
                    Rule(
                        when_last_tool_result_contains=s1_id,
                        emit_tool="system__put_document",
                        emit_args={
                            "collection_id": col_k, "path": REPORT_K2,
                            "content": (
                                "Sessions read: none\n"
                                f"Items added: none\n"
                                f"Items skipped: {s1_id}, {s2_id} - already harvested (listed in the watermark)"
                            ),
                        },
                    ),
                    Rule(
                        when_last_tool_result_contains=s2_id,
                        emit_tool="system__put_document",
                        emit_args={
                            "collection_id": col_k, "path": REPORT_K2,
                            "content": (
                                "Sessions read: none\n"
                                f"Items added: none\n"
                                f"Items skipped: {s1_id}, {s2_id} - already harvested (listed in the watermark)"
                            ),
                        },
                    ),
                    Rule(
                        when_tool_result=False,
                        emit_tool="system__get_document_content",
                        emit_args={"collection_id": col_k, "path": "_harvest/state"},
                    ),
                    Rule(emit_text="stopped"),
                ],
            )
            h2_row = await _start_session(
                client, wid, h2_agent["agent_id"],
                f"Harvest knowledge from my ended sessions into {col_k}.",
                base_runbook=RUNBOOK_K, priority=100,
            )
            await wait_completed(client, h2_row["id"], timeout_s=120)
            assert await _doc_paths(client, col_k, "items/") == [ITEM_SLUG], (
                "the second harvest must not write a new item"
            )
            report2 = await _doc_content(client, col_k, REPORT_K2)
            assert s2_id in report2 and "none" in report2
            state2 = await _doc_content(client, col_k, "_harvest/state")
            assert STATE_MARK_2 in state2 and t_max in state2
            assert await _doc_paths(client, col_k, "_harvest/") == [REPORT_K1, REPORT_K2, "_harvest/state"]
    finally:
        await _close(process, client)


@pytest.mark.asyncio
async def test_a_memory_harvest_files_each_person_under_that_person(
    mock_llm, unique_suffix, tmp_path, unused_tcp_port,
) -> None:
    registry, base_url = mock_llm
    suffix = unique_suffix
    col_a, col_b = "memories-ada", "memories-bob"
    base = f"http://127.0.0.1:{unused_tcp_port}"
    process: subprocess.Popen | None = None
    clients: list[httpx.AsyncClient] = []
    try:
        with (tmp_path / "server.stdout").open("wb") as log:
            process = start_server(tmp_path, unused_tcp_port, log)
            ada = httpx.AsyncClient(base_url=base, timeout=httpx.Timeout(30.0, connect=10.0))
            clients.append(ada)
            await _wait_healthy(ada, process, tmp_path)
            await _login(ada, f"hvada-{suffix}", f"hvada-{suffix}-password-123")

            # bob, a second person in the workspace
            r = await ada.post(
                "/v1/admin/users",
                json={"username": f"hvbob-{suffix}", "password": f"hvbob-{suffix}-password-123", "role": "user"},
            )
            assert r.status_code in (200, 201), r.text
            bob_id = r.json()["id"]
            bob = await _auth_client(base, f"hvbob-{suffix}", f"hvbob-{suffix}-password-123")
            clients.append(bob)

            r = await ada.post("/v1/setup/seed")
            assert r.status_code == 200, r.text
            wid = await make_local_workspace(
                ada, suffix=f"hvmem{suffix}", root=tmp_path / "workspaces",
            )
            view = (await ada.get(f"/v1/workspaces/{wid}/access")).json()
            grants = {g["user"]["id"]: g["level"] for g in view["grants"]}
            grants[bob_id] = "full"
            r = await ada.put(
                f"/v1/workspaces/{wid}/access",
                json={
                    "owners": [o["id"] for o in view["owners"]],
                    "grants": grants,
                    "public": view["public"],
                    "rev": view["rev"],
                },
            )
            assert r.status_code == 200, r.text

            # one session per person, each with an explicit preference.
            # The agent and its provider live under ada (only the admin may
            # create infra); when the session is bob's, the agent, the model
            # profile and the provider are opened to the whole install.
            from tests._support.model_profiles import profile_id_for

            async def _open_access(plural: str, rid: str) -> None:
                view = (await ada.get(f"/v1/{plural}/{rid}/access")).json()
                r = await ada.put(
                    f"/v1/{plural}/{rid}/access",
                    json={
                        "owners": [o["id"] for o in view["owners"]],
                        "grants": {g["user"]["id"]: g["level"] for g in view["grants"]},
                        "public": True,
                        "rev": view["rev"],
                    },
                )
                assert r.status_code == 200, r.text

            async def _person_session(user: httpx.AsyncClient, tag: str, text: str, instructions: str) -> str:
                agent = await make_scripted_agent(
                    ada, registry, base_url,
                    suffix=f"hvps{tag}{suffix}", scenario=f"scripted:hvps{tag}-{suffix}",
                    tools=[], rules=[Rule(when_tool_result=False, emit_text=text)],
                )
                await _open_access("agents", agent["agent_id"])
                if user is not ada:
                    await _open_access("llm_providers", agent["provider_id"])
                    await _open_access("model_profiles", profile_id_for(agent["provider_id"], agent["model"]))
                row = await _start_session(user, wid, agent["agent_id"], instructions, autonomous=True)
                final = await wait_terminal(ada, row["id"], timeout_s=90)
                assert final.get("status") == "ended", final
                return row["id"]

            s_ada_id = await _person_session(ada, "a", A_TEXT, "State your editor preference.")
            s_bob_id = await _person_session(bob, "b", B_TEXT, "State your branch naming preference.")

            # an unattributable one: a session initiated by an api token
            r = await ada.post("/v1/auth/tokens", json={"name": f"hvtok-{suffix}"})
            assert r.status_code == 201, r.text
            plaintext = r.json()["plaintext"]
            tok = httpx.AsyncClient(
                base_url=base, timeout=httpx.Timeout(30.0, connect=10.0),
                headers={"Authorization": f"Bearer {plaintext}"},
            )
            clients.append(tok)
            tok_agent = await make_scripted_agent(
                ada, registry, base_url,
                suffix=f"hvptok{suffix}", scenario=f"scripted:hvptok-{suffix}",
                tools=[], rules=[Rule(when_tool_result=False, emit_text=TOK_TEXT)],
            )
            tok_row = await _start_session(tok, wid, tok_agent["agent_id"], "Run as a service.", autonomous=True)
            tok_final = await wait_terminal(ada, tok_row["id"], timeout_s=90)
            assert tok_final.get("status") == "ended", tok_final
            tok_id = tok_row["id"]
            tok_by = (await _session_row(ada, tok_id))["initiated_by"]
            assert tok_by["type"] == "api_token", (
                f"the token session must not carry a person principal: {tok_by!r}"
            )
            t_max = max(
                (await _session_row(ada, s_ada_id))["ended_at"],
                (await _session_row(ada, s_bob_id))["ended_at"],
                tok_final["ended_at"],
            )

            # the harvest, seeded with the memory runbook
            scenario_hm = f"scripted:hvhm-{suffix}"
            hm_agent = await make_scripted_agent(
                ada, registry, base_url,
                suffix=f"hvhm{suffix}", scenario=scenario_hm,
                tools=[
                    "system__create_collection",
                    "workspaces__find_sessions",
                    "workspaces__read_workspace_session_messages",
                    "system__put_document",
                ],
                rules=[
                    Rule(when_last_tool_result_contains="_harvest/state", emit_text="memory harvest done"),
                    Rule(
                        when_last_tool_result_contains=MEM_REPORT,
                        emit_tool="system__put_document",
                        emit_args={
                            "collection_id": col_a, "path": "_harvest/state",
                            "content": f"{MEM_STATE_MARK}\nsessions: {s_ada_id}, {s_bob_id}, {tok_id}\nmaintenance: 1",
                        },
                    ),
                    Rule(
                        when_last_tool_result_contains=TOK_TEXT,
                        emit_tool="system__put_document",
                        emit_args={
                            "collection_id": col_a, "path": MEM_REPORT,
                            "content": (
                                f"Sessions read: {s_ada_id} (ada), {s_bob_id} (bob), {tok_id} (unattributable)\n"
                                f"Items added: {ITEM_A_SLUG} (memories-ada), {ITEM_B_SLUG} (memories-bob)\n"
                                f"Items skipped: {tok_id} - cannot be attributed to a person "
                                "(initiated by an api token); it is filed nowhere"
                            ),
                        },
                    ),
                    Rule(
                        when_last_tool_result_contains=ITEM_B_SLUG,
                        emit_tool="workspaces__read_workspace_session_messages",
                        emit_args={"workspace_id": wid, "session_id": tok_id, "limit": 500},
                    ),
                    Rule(
                        when_last_tool_result_contains=B_TEXT,
                        emit_tool="system__put_document",
                        emit_args={
                            "collection_id": col_b, "path": ITEM_B_SLUG,
                            "content": _memory_item(
                                "m-bob-short-branches", B_TEXT, s_bob_id,
                                f"Bob keeps branch names short, one per fix, stated explicitly in {s_bob_id}.",
                            ),
                        },
                    ),
                    Rule(
                        when_last_tool_result_contains=ITEM_A_SLUG,
                        emit_tool="workspaces__read_workspace_session_messages",
                        emit_args={"workspace_id": wid, "session_id": s_bob_id, "limit": 500},
                    ),
                    Rule(
                        when_last_tool_result_contains=A_TEXT,
                        emit_tool="system__put_document",
                        emit_args={
                            "collection_id": col_a, "path": ITEM_A_SLUG,
                            "content": _memory_item(
                                "m-ada-dark-mode", A_TEXT, s_ada_id,
                                f"{A_TEXT} Stated explicitly in {s_ada_id}.",
                            ),
                        },
                    ),
                    Rule(
                        when_last_tool_result_contains=s_ada_id,
                        emit_tool="workspaces__read_workspace_session_messages",
                        emit_args={"workspace_id": wid, "session_id": s_ada_id, "limit": 500},
                    ),
                    Rule(
                        when_last_tool_result_contains="memories of bob harvested",
                        emit_tool="workspaces__find_sessions",
                        emit_args={"ended_after": EARLY, "ended_before": LATE, "workspace_id": wid, "limit": 200},
                    ),
                    Rule(
                        when_last_tool_result_contains="memories of ada harvested",
                        emit_tool="system__create_collection",
                        emit_args={
                            "entity": {"id": col_b, "description": "memories of bob harvested", "access": {}},
                        },
                    ),
                    Rule(
                        when_tool_result=False,
                        emit_tool="system__create_collection",
                        emit_args={
                            "entity": {"id": col_a, "description": "memories of ada harvested", "access": {}},
                        },
                    ),
                    Rule(emit_text="stopped"),
                ],
            )
            hm_row = await _start_session(
                ada, wid, hm_agent["agent_id"],
                "Harvest my memories from my ended sessions.",
                base_runbook=RUNBOOK_M, priority=100,
            )
            await wait_completed(ada, hm_row["id"], timeout_s=120)

            # each person's items only under that person
            hm_final = await _session_row(ada, hm_row["id"])
            assert hm_final["base_runbook"]["path"] == RUNBOOK_M
            assert hm_final["priority"] == 100
            assert await _doc_paths(ada, col_a, "items/") == [ITEM_A_SLUG]
            assert await _doc_paths(ada, col_b, "items/") == [ITEM_B_SLUG]
            item_a = await _doc_content(ada, col_a, ITEM_A_SLUG)
            fm_a = _frontmatter(item_a)
            assert fm_a["kind"] == "memory" and fm_a["evidence"][0]["session"] == s_ada_id
            assert B_TEXT not in item_a, "ada's item must not carry bob's preference"
            item_b = await _doc_content(ada, col_b, ITEM_B_SLUG)
            fm_b = _frontmatter(item_b)
            assert fm_b["kind"] == "memory" and fm_b["evidence"][0]["session"] == s_bob_id
            assert A_TEXT not in item_b, "bob's item must not carry ada's preference"
            # the unattributable one is named in the report, filed nowhere
            report = await _doc_content(ada, col_a, MEM_REPORT)
            assert tok_id in report and "unattributable" in report
            for coll in (col_a, col_b):
                for p in await _doc_paths(ada, coll, "items/"):
                    assert tok_id not in await _doc_content(ada, coll, p)
            # no third person's collection
            r = await ada.get("/v1/collections", params={"limit": 200})
            assert r.status_code == 200, r.text
            coll_ids = {c["id"] for c in r.json()["items"]}
            assert {col_a, col_b} <= coll_ids
            assert not {c for c in coll_ids if c.startswith("memories-")} - {col_a, col_b}
    finally:
        for c in clients:
            await c.aclose()
        if process is not None:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                await asyncio.to_thread(process.wait, timeout=5)


@pytest.mark.asyncio
async def test_a_trigger_with_base_runbook_and_priority_fires_the_harvest(
    mock_llm, unique_suffix, tmp_path, unused_tcp_port,
) -> None:
    registry, base_url = mock_llm
    suffix = unique_suffix
    col_k = f"knowledge-hv-{suffix}"
    col_desc = f"harvest marker hvtrg-{suffix}"
    base = f"http://127.0.0.1:{unused_tcp_port}"
    process: subprocess.Popen | None = None
    client: httpx.AsyncClient | None = None
    try:
        with (tmp_path / "server.stdout").open("wb") as log:
            process = start_server(tmp_path, unused_tcp_port, log)
            client = httpx.AsyncClient(base_url=base, timeout=httpx.Timeout(30.0, connect=10.0))
            await _wait_healthy(client, process, tmp_path)
            await _login(client, f"hvtrg-{suffix}", f"hvtrg-{suffix}-password-123")

            r = await client.post("/v1/setup/seed")
            assert r.status_code == 200, r.text
            wid = await make_local_workspace(
                client, suffix=f"hvtrgws{suffix}", root=tmp_path / "workspaces",
            )
            # the seeded history: one session with the failure-then-fix marker
            scenario_s1 = f"scripted:hvts1-{suffix}"
            s1_agent = await make_scripted_agent(
                client, registry, base_url,
                suffix=f"hvts1{suffix}", scenario=scenario_s1,
                tools=["workspaces__write_workspace_file"],
                rules=[
                    Rule(
                        when_tool_result=False,
                        emit_tool="workspaces__write_workspace_file",
                        emit_args={"workspace_id": wid, "path": "notes/a.md", "content": S1_TEXT},
                    ),
                    Rule(when_last_tool_result_contains=S1_MARK, emit_text="done"),
                    Rule(emit_text="stopped"),
                ],
            )
            s1_row = await _start_session(client, wid, s1_agent["agent_id"], "Leave the note.", autonomous=True)
            s1_final = await wait_terminal(client, s1_row["id"], timeout_s=90)
            assert s1_final.get("status") == "ended", s1_final
            s1_id = s1_row["id"]

            # the harvest the trigger fires
            scenario_ht = f"scripted:hvth-{suffix}"
            ht_agent = await make_scripted_agent(
                client, registry, base_url,
                suffix=f"hvth{suffix}", scenario=scenario_ht,
                tools=[
                    "system__create_collection",
                    "workspaces__find_sessions",
                    "workspaces__read_workspace_session_messages",
                    "system__put_document",
                    "system__get_document_content",
                ],
                rules=[
                    Rule(when_last_tool_result_contains="_harvest/state", emit_text="harvest done"),
                    Rule(
                        when_last_tool_result_contains=REPORT_K1,
                        emit_tool="system__put_document",
                        emit_args={
                            "collection_id": col_k, "path": "_harvest/state",
                            "content": f"{STATE_MARK_1}\nsessions: {s1_id}\nmaintenance: 1",
                        },
                    ),
                    Rule(
                        when_last_tool_result_contains=f"id: {ITEM_ID}",
                        emit_tool="system__put_document",
                        emit_args={
                            "collection_id": col_k, "path": REPORT_K1,
                            "content": f"Sessions read: {s1_id} (failure-then-fix)\nItems added: {ITEM_SLUG}",
                        },
                    ),
                    Rule(
                        when_last_tool_result_contains=ITEM_SLUG,
                        emit_tool="system__get_document_content",
                        emit_args={"collection_id": col_k, "path": ITEM_SLUG},
                    ),
                    Rule(
                        when_last_tool_result_contains=s1_id,
                        emit_tool="workspaces__read_workspace_session_messages",
                        emit_args={"workspace_id": wid, "session_id": s1_id, "limit": 500},
                    ),
                    Rule(
                        when_last_tool_result_contains=S1_MARK,
                        emit_tool="system__put_document",
                        emit_args={
                            "collection_id": col_k, "path": ITEM_SLUG,
                            "content": _knowledge_item(s1_id),
                        },
                    ),
                    Rule(
                        when_last_tool_result_contains=col_desc,
                        emit_tool="workspaces__find_sessions",
                        emit_args={"ended_after": EARLY, "ended_before": LATE, "workspace_id": wid, "limit": 200},
                    ),
                    Rule(
                        when_tool_result=False,
                        emit_tool="system__create_collection",
                        emit_args={
                            "entity": {"id": col_k, "description": col_desc, "access": {}},
                        },
                    ),
                    Rule(emit_text="stopped"),
                ],
            )
            r = await client.post(
                "/v1/triggers",
                json={
                    "slug": f"tr-hv-{suffix}",
                    "name": "Harvest trigger",
                    "config": {"kind": "delayed", "fire_at": LATE},
                    "enabled": True,
                },
            )
            assert r.status_code == 201, r.text
            trigger_id = r.json()["id"]
            r = await client.post(
                f"/v1/triggers/{trigger_id}/subscriptions",
                json={
                    "config": {
                        "kind": "agent_fresh_session",
                        "workspace_id": wid,
                        "agent_id": ht_agent["agent_id"],
                        "base_runbook": RUNBOOK_K,
                        "priority": 100,
                    },
                    "payload_template": f"Harvest knowledge from my ended sessions into {col_k}.",
                    "parallelism": "skip",
                    "enabled": True,
                },
            )
            assert r.status_code == 201, r.text

            r = await client.post(f"/v1/triggers/{trigger_id}/fire_now", json={})
            assert r.status_code == 200, r.text
            fire = r.json()
            assert not fire.get("skipped"), fire
            fired = next(
                (res["artefact_id"] for res in fire.get("results", []) if res.get("ok") and res.get("artefact_id")),
                None,
            )
            assert fired is not None, f"fire_now dispatched no session: {fire}"
            await wait_completed(client, fired, timeout_s=120)

            fired_row = await _session_row(client, fired)
            assert fired_row["base_runbook"]["path"] == RUNBOOK_K, (
                "the fired session must be seeded with the runbook"
            )
            assert fired_row["priority"] == 100
            k_summary = _summary(REPO / "docs/wiki" / (RUNBOOK_K + ".md"))
            assert fired_row["base_prompt"].startswith(k_summary)
            item = await _doc_content(client, col_k, ITEM_SLUG)
            fm = _frontmatter(item)
            assert fm["evidence"][0]["session"] == s1_id
            report = await _doc_content(client, col_k, REPORT_K1)
            assert s1_id in report
            state = await _doc_content(client, col_k, "_harvest/state")
            assert STATE_MARK_1 in state
    finally:
        await _close(process, client)
