"""An agent drives a real browser inside a privileged local workspace (the ``browser`` capability).

The wrapper and template env are copied from the wiki runbook ``runbooks/use-a-browser``, so no fetched wiki is
needed. The scripted model chains four agent-browser calls by tool_call_id and relies only on the exec output
form and the snapshot naming the page's button. Gated, since it installs agent-browser and downloads Chrome.
"""

from __future__ import annotations

import pytest

from tests._support.mock_llm import AfterTool, Rule
from tests._support.runs import make_scripted_agent, start_agent_session, wait_completed
from tests._support.testconfig import requires

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# Copied from the runbook's wrapper: HOME, found from the wrapper's path, keeps agent-browser's vault, state
# and config inside the workspace.
WRAPPER = (
    "#!/bin/sh\n"
    "# Runs agent-browser with this workspace's own home, so its vault, saved state and config stay here.\n"
    'here="$(cd "$(dirname "$0")/.." && pwd)"\n'
    'mkdir -p "$here/.browser-home"\n'
    'HOME="$here/.browser-home" exec agent-browser "$@"\n'
)

PAGE = (
    "<!doctype html>\n"
    "<html>\n"
    "<head><title>Browser journey</title></head>\n"
    "<body>\n"
    "<button>Click me</button>\n"
    "</body>\n"
    "</html>\n"
)

# Idle timeout and a short socket directory.
TEMPLATE_ENV = {
    "AGENT_BROWSER_IDLE_TIMEOUT_MS": "600000",
    "AGENT_BROWSER_SOCKET_DIR": "/tmp/ab-sock",
}


@requires("browser")
@pytest.mark.asyncio
async def test_agent_browser_opens_a_page_in_a_privileged_workspace(
    authed_client, mock_llm, unique_suffix, tmp_path,
) -> None:
    registry, mock_url = mock_llm
    suffix = unique_suffix

    status = await authed_client.get("/v1/auth/status")
    assert status.status_code == 200, status.text
    assert status.json().get("role") == "admin", status.json()

    root = tmp_path / "priv"
    wp = f"wp-brwj-{suffix}"
    tpl = f"tpl-brwj-{suffix}"
    wid: str | None = None
    agent: dict | None = None
    try:
        rp = await authed_client.post(
            "/v1/workspace_providers",
            json={"id": wp, "provider": "local", "config": {"kind": "local", "root_path": str(root)}},
        )
        assert rp.status_code in (200, 201), rp.text

        rt = await authed_client.post(
            "/v1/workspace_templates",
            json={
                "id": tpl,
                "description": "browser workspace journey, privileged",
                "provider_id": wp,
                "backend": {"kind": "local", "privileged": True},
                "env": TEMPLATE_ENV,
                "files": [
                    {"path": "bin/agent-browser", "source": {"kind": "inline", "content": WRAPPER}, "mode": "0755"},
                    {"path": "site/index.html", "source": {"kind": "inline", "content": PAGE}},
                ],
                # The wrapper lands before init_commands, so Chrome installs under .browser-home, not the host's home.
                "init_commands": [
                    "npm install -g agent-browser",
                    "bin/agent-browser install",
                ],
            },
        )
        assert rt.status_code in (200, 201), rt.text

        # The create runs npm install and the Chrome download, far past the default timeout.
        rw = await authed_client.post("/v1/workspaces", json={"template_id": tpl}, timeout=600.0)
        assert rw.status_code in (200, 201), rw.text
        wid = rw.json()["id"]
        ws_root = root / wid
        page_url = f"file://{ws_root / 'site' / 'index.html'}"

        rules = [
            Rule(
                when_tool_result=False,
                emit_tool="workspace__exec",
                emit_args={"command": f"bin/agent-browser open {page_url}", "description": "open the local page"},
                emit_tool_call_id="call_open",
            ),
            AfterTool(
                "call_open",
                emit_tool="workspace__exec",
                emit_args={
                    "command": "bin/agent-browser snapshot -i",
                    "description": "read the page's interactive elements",
                    "access": "read",
                },
                emit_tool_call_id="call_snapshot",
            ),
            AfterTool(
                "call_snapshot",
                emit_tool="workspace__exec",
                emit_args={
                    "command": "mkdir -p screenshots/j && bin/agent-browser screenshot screenshots/j/1.png",
                    "description": "save a screenshot of the page",
                    "writes": ["screenshots/"],
                },
                emit_tool_call_id="call_screenshot",
            ),
            AfterTool(
                "call_screenshot",
                emit_tool="workspace__exec",
                emit_args={"command": "bin/agent-browser close", "description": "close the browser"},
                emit_tool_call_id="call_close",
            ),
            AfterTool("call_close", emit_text="done"),
        ]
        agent = await make_scripted_agent(
            authed_client, registry, mock_url,
            suffix=f"brwj-{suffix}",
            scenario=f"scripted:browser-journey-{suffix}",
            rules=rules,
        )
        sid = await start_agent_session(
            authed_client, workspace_id=wid, agent_id=agent["agent_id"],
            instructions="open the page, read it, screenshot it, then close the browser",
        )
        final = await wait_completed(authed_client, sid, timeout_s=180.0)
        assert final.get("session_state") == "parked", final

        log = await authed_client.get(f"/v1/sessions/{sid}/messages", params={"limit": 500})
        assert log.status_code == 200, log.text
        results = [m for m in log.json()["items"] if m.get("kind") == "tool_result"]
        assert len(results) == 4, results
        open_out, snapshot_out, screenshot_out, close_out = (
            str(r.get("payload", {}).get("output", "")) for r in results
        )

        for label, out in (
            ("open", open_out), ("snapshot", snapshot_out),
            ("screenshot", screenshot_out), ("close", close_out),
        ):
            assert out.splitlines()[0] == "0", f"{label} did not exit 0: {out}"

        assert "button" in snapshot_out.lower() and "Click me" in snapshot_out, snapshot_out

        png = ws_root / "screenshots" / "j" / "1.png"
        assert png.is_file(), f"no screenshot written at {png}"
        assert png.read_bytes()[:8] == PNG_SIGNATURE, "the screenshot is not a valid PNG"

        assert (ws_root / ".browser-home" / ".agent-browser").is_dir(), (
            "the wrapper's HOME override left no .agent-browser folder: "
            "agent-browser may have written its state outside the workspace"
        )
    finally:
        if wid is not None:
            await authed_client.delete(f"/v1/workspaces/{wid}")
        await authed_client.delete(f"/v1/workspace_templates/{tpl}")
        await authed_client.delete(f"/v1/workspace_providers/{wp}")
        if agent is not None:
            await authed_client.delete(f"/v1/agents/{agent['agent_id']}")
            await authed_client.delete(f"/v1/llm_providers/{agent['provider_id']}")
