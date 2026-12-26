"""An agent runs untrusted code in a container workspace and returns the result.

The container backend confines it, unlike the local one, so this checks the computed result, a different hostname, no
host docker socket, the written file and a clean teardown. The LLM is scripted. Needs the ``workspace:container``
capability.
"""
from __future__ import annotations

import asyncio
import shutil
import socket
import subprocess

import pytest

from primer.model.workspace import DOCKER_RUNTIME_IMAGE
from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_scripted_agent,
    start_agent_session,
    wait_completed,
)
from tests._support.smk import smk
from tests._support.testconfig import requires

pytestmark = pytest.mark.asyncio

_HOST_HOSTNAME = socket.gethostname()

# The untrusted snippet computes 6*7, records its hostname and probes the docker socket. It writes all three to files in
# /workspace, which the file API reads back.
_SNIPPET = (
    "import socket, os\n"
    "print('RESULT', 6 * 7)\n"
    "open('/workspace/out.txt', 'w').write(str(6 * 7))\n"
    "open('/workspace/sandbox_host.txt', 'w').write(socket.gethostname())\n"
    "open('/workspace/host_sock.txt', 'w').write(\n"
    "    str(os.path.exists('/var/run/docker.sock')))\n"
)


def _docker_names(kind: str, name: str) -> list[str]:
    """Matching docker containers/volumes for ``name`` ([] when docker absent)."""
    if shutil.which("docker") is None:
        return []
    args = (
        ["docker", "ps", "-a", "--filter", f"name={name}", "--format", "{{.Names}}"]
        if kind == "container"
        else ["docker", "volume", "ls", "--filter", f"name={name}", "--format", "{{.Name}}"]
    )
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    return [ln for ln in out.stdout.splitlines() if ln.strip()]


async def _make_container_workspace(client, suffix: str) -> tuple[str, str, str]:
    """Create a container provider, template and workspace and wait for running; the server picks the id."""
    wp = f"ci-wp-{suffix}"
    tpl = f"ci-tpl-{suffix}"

    rp = await client.post(
        "/v1/workspace_providers",
        json={
            "id": wp,
            "provider": "container",
            "config": {
                "kind": "container",
                "runtime": "docker",
                "connection": {"kind": "socket", "socket_path": "/var/run/docker.sock"},
                "reachability": {"kind": "host_port", "bind_host": "127.0.0.1"},
            },
        },
    )
    assert rp.status_code in (200, 201), rp.text

    rt = await client.post(
        "/v1/workspace_templates",
        json={
            "id": tpl,
            "description": "cookbook code interpreter sandbox",
            "provider_id": wp,
            "backend": {"kind": "container", "image": DOCKER_RUNTIME_IMAGE},
        },
    )
    assert rt.status_code in (200, 201), rt.text

    rw = await client.post("/v1/workspaces", json={"template_id": tpl})
    assert rw.status_code in (200, 201), rw.text
    wid = rw.json()["id"]
    assert wid and wid.startswith("ws-"), wid

    phase = None
    for _ in range(120):
        got = await client.get(f"/v1/workspaces/{wid}")
        assert got.status_code == 200, got.text
        phase = got.json().get("phase")
        if phase == "running":
            break
        assert phase not in ("failed", "error"), got.text
        await asyncio.sleep(1.0)
    assert phase == "running", f"container workspace never reached running: phase={phase!r}"
    return wp, tpl, wid


@smk("SMK-COOKBOOK-15")
@requires("workspace:container")
async def test_code_interpreter_runs_untrusted_code_in_sandbox(
    authed_client, mock_llm, unique_suffix,
):
    registry, base_url = mock_llm

    # Write, exec, report: the script picks its step by which tool results are present. Workspace tools are injected by
    # the binding, so ``tools`` stays empty: listing them would fail the executor build.
    agent = await make_scripted_agent(
        authed_client, registry, base_url,
        suffix=f"ci-{unique_suffix}",
        scenario=f"scripted:code-runner-{unique_suffix}",
        system_prompt=[
            "You run untrusted user code in the sandbox. Write the snippet to "
            "snippet.py, exec `python snippet.py`, and report its stdout.",
        ],
        rules=[
            Rule(
                when_tool_result=False,
                emit_tool="workspace__write",
                emit_args={"path": "snippet.py", "content": _SNIPPET},
            ),
            Rule(
                when_tool_result=True,
                when_last_tool_result_contains="snippet.py",
                emit_tool="workspace__exec",
                emit_args={
                    "command": "python snippet.py",
                    "description": "run the untrusted snippet",
                },
            ),
            Rule(
                when_tool_result=True,
                when_last_tool_result_contains="RESULT",
                emit_text="The snippet computed 42.",
            ),
            # Fallback so the loop always ends.
            Rule(when_tool_result=True, emit_text="done"),
        ],
    )

    wp, tpl, wid = await _make_container_workspace(authed_client, unique_suffix)

    try:
        sid = await start_agent_session(
            authed_client, workspace_id=wid, agent_id=agent["agent_id"],
            instructions="Run this code: print(6*7)",
        )

        # Container boot takes longer. A failed session also reports ended and a clean one rests parked, so both are
        # waited for.
        final = await wait_completed(authed_client, sid, timeout_s=180.0, interval_s=1.0)
        assert final.get("session_state") == "parked", (
            f"session did not complete cleanly: {final}"
        )

        async def _read(path: str) -> str:
            rd = await authed_client.get(
                f"/v1/workspaces/{wid}/files/read",
                params={"path": path, "encoding": "text"},
            )
            assert rd.status_code == 200, f"{path}: {rd.status_code} {rd.text}"
            return rd.json()["content"].strip()

        # The file is read back from the container's volume, so the code ran in the sandbox.
        assert await _read("out.txt") == "42", "snippet did not compute 42 in the sandbox"

        # The container has its own hostname.
        sandbox_host = await _read("sandbox_host.txt")
        assert sandbox_host and sandbox_host != _HOST_HOSTNAME, (
            f"in-container hostname {sandbox_host!r} should differ from host "
            f"{_HOST_HOSTNAME!r} (namespace isolation)"
        )

        # The host docker socket is absent in the sandbox.
        assert await _read("host_sock.txt") == "False", (
            "host docker.sock should be ABSENT inside the sandbox"
        )
    finally:
        if wid is not None:
            d = await authed_client.delete(f"/v1/workspaces/{wid}")
            assert d.status_code in (204, 404), d.text
            gone = await authed_client.get(f"/v1/workspaces/{wid}")
            assert gone.status_code == 404, gone.text
            assert _docker_names("container", f"workspace-{wid}") == []
            assert _docker_names("volume", f"workspace-{wid}-data") == []
        await authed_client.delete(f"/v1/workspace_templates/{tpl}")
        await authed_client.delete(f"/v1/workspace_providers/{wp}")
        await authed_client.delete(f"/v1/agents/{agent['agent_id']}")
        await authed_client.delete(f"/v1/llm_providers/{agent['provider_id']}")
