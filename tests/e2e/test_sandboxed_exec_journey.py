"""E2E journey: local workspace commands run sandboxed unless the template is privileged.

Spec 2026-12-09 sandboxed workspace exec, section 6 (the e2e bullet): in a
workspace from a non-privileged local template, an exec of `cat` on the
configured home's database file is refused by the platform sandbox, while a
command the sandbox allows (git on the workspace's own .state repo) works;
a workspace from an admin-made privileged template reads the same file,
unwrapped, as before the sandbox existed.

Deterministic: the scripted mock LLM (rules) is the model, the backend is
local, and the only tool the agent ever calls is the workspace-injected
`workspace__exec`. The server is the scripts/e2e/bringup.sh instance, whose
home is pinned to tests/.e2e/home, so the database path is under the user
home the policy denies. The e2e storage is Postgres, so the journey seeds
the database file itself with a sentinel. The server serves no hand-written
wiki (bringup pins the wiki dir to an empty one), so no assertion here can
pass on wiki knowledge.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_local_workspace,
    make_scripted_agent,
    start_agent_session,
    wait_completed,
)

REPO = Path(__file__).resolve().parents[2]
# The e2e server's home (scripts/e2e/bringup.sh pins PRIMER_HOME_DIR there),
# so the database file sits under the user home the policy denies.
DB_FILE = REPO / "tests" / ".e2e" / "home" / "db" / "data.sqlite"

# The platform sandbox's refusal, per platform: EPERM on macOS seatbelt,
# EPERM/EACCES on Linux bwrap, or the path absent from the bwrap namespace.
DENIALS = (
    "operation not permitted",
    "permission denied",
    "no such file or directory",
)


@pytest.mark.asyncio
async def test_local_commands_run_sandboxed_unless_the_template_is_privileged(
    authed_client, mock_llm, unique_suffix, tmp_path,
) -> None:
    registry, mock_url = mock_llm
    suffix = unique_suffix
    sentinel = f"sbx-journey-{suffix}"
    # Seed the configured home's database file. The e2e storage is Postgres,
    # so the server never writes it; the home deny is what refuses the read
    # either way, and the privileged (unwrapped) read needs it to exist.
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    DB_FILE.write_text(sentinel, encoding="utf-8")

    status = await authed_client.get("/v1/auth/status")
    assert status.status_code == 200, status.text
    assert status.json().get("role") == "admin", status.json()

    wid: str | None = None
    pwid: str | None = None
    agent: dict | None = None
    pagent: dict | None = None
    try:
        # 1. The non-privileged template: cat on the home's db is refused, and a
        #    command the sandbox allows (git on the workspace's own state repo)
        #    still works.
        wid = await make_local_workspace(authed_client, suffix=f"sbxnp-{suffix}", root=tmp_path)
        agent = await make_scripted_agent(
            authed_client, registry, mock_url,
            suffix=f"sbxnp-{suffix}",
            scenario=f"scripted:sbx-exec-np-{suffix}",
            rules=[
                Rule(
                    when_tool_result=False,
                    emit_tool="workspace__exec",
                    emit_args={"command": f"cat {DB_FILE}", "description": "read the platform database file"},
                ),
                Rule(
                    when_last_tool_result_contains=str(DB_FILE),
                    emit_tool="workspace__exec",
                    emit_args={"command": "git -C .state status --porcelain", "description": "run git in the workspace state repo"},
                ),
                Rule(when_tool_result=True, emit_text="done"),
            ],
        )
        sid = await start_agent_session(
            authed_client, workspace_id=wid, agent_id=agent["agent_id"],
            instructions="read the database file, then run git status in the state repo",
        )
        final = await wait_completed(authed_client, sid, timeout_s=120.0)
        assert final.get("session_state") == "parked", final

        log = await authed_client.get(f"/v1/sessions/{sid}/messages", params={"limit": 500})
        assert log.status_code == 200, log.text
        results = [m for m in log.json()["items"] if m.get("kind") == "tool_result"]
        assert len(results) == 2, results
        cat_out = str(results[0].get("payload", {}).get("output", ""))
        git_out = str(results[1].get("payload", {}).get("output", ""))

        # The refusal: a non-zero exit and the sandbox's denial, with none of
        # the file's contents in the output.
        assert cat_out.splitlines()[0] == "1", cat_out
        assert any(d in cat_out.lower() for d in DENIALS), cat_out
        assert sentinel not in cat_out, "the sandboxed command read the database file"
        cat_meta = results[0].get("payload", {}).get("metadata") or {}
        if "exit_code" in cat_meta:
            assert cat_meta["exit_code"] == 1, cat_meta

        # The allowed command: git on the workspace's own state repo.
        assert git_out.splitlines()[0] == "0", git_out
        assert not any(d in git_out.lower() for d in DENIALS), git_out
        git_meta = results[1].get("payload", {}).get("metadata") or {}
        if "exit_code" in git_meta:
            assert git_meta["exit_code"] == 0, git_meta

        # 2. The admin-made privileged template: the same read works, unwrapped.
        wp = f"wp-sbxp-{suffix}"
        tpl = f"tpl-sbxp-{suffix}"
        rp = await authed_client.post(
            "/v1/workspace_providers",
            json={"id": wp, "provider": "local", "config": {"kind": "local", "root_path": str(tmp_path / "priv")}},
        )
        assert rp.status_code in (200, 201), rp.text
        rt = await authed_client.post(
            "/v1/workspace_templates",
            json={
                "id": tpl,
                "description": "sandboxed exec journey, privileged",
                "provider_id": wp,
                "backend": {"kind": "local", "privileged": True},
            },
        )
        assert rt.status_code in (200, 201), rt.text
        rw = await authed_client.post("/v1/workspaces", json={"template_id": tpl})
        assert rw.status_code in (200, 201), rw.text
        pwid = rw.json()["id"]

        pagent = await make_scripted_agent(
            authed_client, registry, mock_url,
            suffix=f"sbxp-{suffix}",
            scenario=f"scripted:sbx-exec-p-{suffix}",
            rules=[
                Rule(
                    when_tool_result=False,
                    emit_tool="workspace__exec",
                    emit_args={"command": f"cat {DB_FILE}", "description": "read the platform database file"},
                ),
                Rule(when_tool_result=True, emit_text="done"),
            ],
        )
        psid = await start_agent_session(
            authed_client, workspace_id=pwid, agent_id=pagent["agent_id"],
            instructions="read the database file",
        )
        final = await wait_completed(authed_client, psid, timeout_s=120.0)
        assert final.get("session_state") == "parked", final

        log = await authed_client.get(f"/v1/sessions/{psid}/messages", params={"limit": 500})
        assert log.status_code == 200, log.text
        results = [m for m in log.json()["items"] if m.get("kind") == "tool_result"]
        assert results, "the privileged exec wrote a tool result"
        out = str(results[0].get("payload", {}).get("output", ""))
        assert out.splitlines()[0] == "0", out
        assert sentinel in out, "the privileged (unwrapped) command reads the database file"
        p_meta = results[0].get("payload", {}).get("metadata") or {}
        if "exit_code" in p_meta:
            assert p_meta["exit_code"] == 0, p_meta
    finally:
        for w in (pwid, wid):
            if w is not None:
                await authed_client.delete(f"/v1/workspaces/{w}")
        # The non-privileged pair (ids per make_local_workspace) and the
        # privileged pair; the agent and its provider last.
        await authed_client.delete(f"/v1/workspace_templates/tpl-sbxnp-{suffix}")
        await authed_client.delete(f"/v1/workspace_providers/wp-sbxnp-{suffix}")
        if pwid is not None:
            await authed_client.delete(f"/v1/workspace_templates/{tpl}")
            await authed_client.delete(f"/v1/workspace_providers/{wp}")
        for a in (pagent, agent):
            if a is not None:
                await authed_client.delete(f"/v1/agents/{a['agent_id']}")
                await authed_client.delete(f"/v1/llm_providers/{a['provider_id']}")
