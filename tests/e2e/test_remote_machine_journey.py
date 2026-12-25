"""E2E journey: a remote machine from join to delete, in real Docker.

One test, in the order a machine's life runs: an admin makes a ``remote`` provider and a join token; a real
``primer-runner`` process joins (token on standard input) and starts; a ``container`` template names the locally
built runtime image; a workspace; a scripted session turn calls ``workspace__exec`` and finishes; the runner is
stopped and an armed turn PAUSES the session (not fails it); the runner starts again, a further message re-reads
the marker to prove the files survived, and the session finishes; delete leaves no container, no volume and an
empty runner record. Gated on ``workspace:container``; everything it makes is removed in ``finally``.

The scripted model is a chain keyed by tool-call id (``AfterTool``), so it terminates and is stable across a pause.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from primer.model.workspace import DOCKER_RUNTIME_IMAGE
from tests._support.mock_llm import AfterTool, Rule
from tests._support.remote_machine import end_group, until
from tests._support.remote_processes import Runner
from tests._support.runs import (
    make_scripted_agent, start_agent_session, wait_completed, wait_turn_advanced,
)
from tests._support.testconfig import requires

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="signals and process groups of a POSIX host")

_IMAGE = DOCKER_RUNTIME_IMAGE
_NAME = "rmj"  # names of everything this test makes: one prefix, easy to ask Docker about


def _docker_names(kind: str, needle: str) -> list[str]:
    """Docker objects (``container`` or ``volume``) whose name holds ``needle``.

    Fails loudly if Docker cannot be asked: this test only runs where Docker is present, so a leak check that
    passed without looking would be worse than no check.
    """
    args = (
        ["docker", "ps", "-a", "--filter", f"name={needle}", "--format", "{{.Names}}"]
        if kind == "container"
        else ["docker", "volume", "ls", "--filter", f"name={needle}", "--format", "{{.Name}}"]
    )
    out = subprocess.run(args, capture_output=True, text=True, timeout=30, check=True)
    return [ln for ln in out.stdout.splitlines() if ln.strip()]


@requires("workspace:container")
@pytest.mark.asyncio
async def test_a_remote_machine_joins_runs_a_container_turn_and_cleans_up_after_it(
    authed_client, mock_llm, unique_suffix, tmp_path: Path,
) -> None:
    suffix = unique_suffix
    provider = f"wp-{_NAME}-{suffix}"
    template_id = f"tpl-{_NAME}-{suffix}"
    machine_name = f"journey machine {suffix}"
    base = tmp_path / "journey"
    base.mkdir()
    runner = Runner(base, real_docker=True)
    runner.folder.mkdir(parents=True, exist_ok=True)
    workspaces_root = base / "machine-workspaces"
    workspaces_root.mkdir()
    # The machine's policy before it joins; ``join`` keeps these keys and writes the primer_url in.
    settings = runner.folder / "runner.yaml"
    settings.write_text(
        json.dumps(
            {
                "primer_url": "http://127.0.0.1:1",  # a valid loopback placeholder; join replaces it
                "root": str(workspaces_root),
                "max_workspaces": 20,
                "container": {"enabled": True, "allowed_mounts": []},
            }
        )
    )

    registry, mock_url = mock_llm
    agent: dict | None = None
    workspace_id: str | None = None
    session_id: str | None = None
    times: dict[str, float] = {}
    try:
        # -- the admin makes the provider and a join token ------------------------------------
        made = await authed_client.post(
            "/v1/workspace_providers",
            json={"id": provider, "provider": "remote", "config": {"kind": "remote", "machine_name": machine_name}},
        )
        assert made.status_code in (200, 201), made.text
        token = (await authed_client.post(f"/v1/workspace_providers/{provider}/join_token")).json()["token"]
        assert token

        # -- a real primer-runner joins (token on standard input) and starts -------------------
        started = time.monotonic()
        await runner.join(f"http://127.0.0.1:{os.environ.get('PRIMER_E2E_PORT', '8765')}", token)
        times["join"] = time.monotonic() - started
        runner.process.start()

        async def online() -> bool:
            if runner.process.ended():
                raise AssertionError(f"the runner ended:\n{runner.process.text()[-3000:]}")
            answer = await authed_client.get(f"/v1/workspace_providers/{provider}/machine")
            body = answer.json() if answer.status_code == 200 else {}
            kinds = (body.get("report") or {}).get("kinds", [])
            return body.get("status") == "online" and any(k["kind"] == "container" and k["available"] for k in kinds)

        await until(online, 60.0, "the machine to be online with its container kind available")
        times["online"] = time.monotonic() - started

        # -- the container template on the machine, the workspace, the session ------------------
        tpl = await authed_client.post(
            "/v1/workspace_templates",
            json={
                "id": template_id,
                "description": "remote machine journey",
                "provider_id": provider,
                "backend": {"kind": "container", "image": _IMAGE},
            },
        )
        assert tpl.status_code in (200, 201), tpl.text

        started = time.monotonic()
        made_ws = await authed_client.post("/v1/workspaces", json={"template_id": template_id}, timeout=600.0)
        assert made_ws.status_code in (200, 201), made_ws.text
        workspace_id = made_ws.json()["id"]
        times["create"] = time.monotonic() - started

        async def running_phase() -> bool:
            got = await authed_client.get(f"/v1/workspaces/{workspace_id}")
            assert got.status_code == 200, got.text
            return got.json().get("phase") == "running"

        await until(running_phase, 120.0, "the workspace to reach running")
        times["running"] = time.monotonic() - started

        # Order matters: a later turn's request still carries earlier turns' tool results, so the rules of a
        # finished turn (keyed on its call ids) come LAST -- they would otherwise answer the new turn's first
        # call. The re-read rule keys on the steer text, which no earlier turn carries. A rule on "any tool
        # result" would re-emit forever instead.
        write_it = "write the marker"
        re_read = "read the marker again"
        rules = [
            Rule(
                when_last_user_contains=write_it,
                when_tool_result=False,
                emit_tool="workspace__exec",
                emit_args={"command": f"echo {suffix} > marker.txt", "description": "write the marker"},
                emit_tool_call_id="call_write",
            ),
            AfterTool(
                "call_write",
                emit_tool="workspace__exec",
                emit_args={"command": "cat marker.txt", "description": "read the marker back"},
                emit_tool_call_id="call_read",
            ),
            AfterTool("call_reread", emit_text="done"),
            Rule(
                when_last_user_contains=re_read,
                emit_tool="workspace__exec",
                emit_args={"command": "cat marker.txt", "description": "read the marker again"},
                emit_tool_call_id="call_reread",
            ),
            AfterTool("call_read", emit_text="done"),
        ]
        agent = await make_scripted_agent(
            authed_client, registry, mock_url,
            suffix=f"{_NAME}-{suffix}", scenario=f"scripted:remote-journey-{suffix}", rules=rules,
        )
        session_id = await start_agent_session(
            authed_client, workspace_id=workspace_id, agent_id=agent["agent_id"],
            instructions=write_it,
        )
        started = time.monotonic()
        first = await wait_completed(authed_client, session_id, timeout_s=180.0)
        times["turn1"] = time.monotonic() - started
        assert first.get("session_state") == "parked", first
        # wait_completed can return the row as it was BEFORE the turn was claimed, so the turn counter is
        # waited for and asserted too: turn 1 must have run.
        first = await wait_turn_advanced(authed_client, session_id, min_turn_no=0, timeout_s=30.0)
        assert first.get("turn_no", 0) > 0, first

        log = await authed_client.get(f"/v1/sessions/{session_id}/messages", params={"limit": 500})
        assert log.status_code == 200, log.text
        results = [m for m in log.json()["items"] if m.get("kind") == "tool_result"]
        assert len(results) == 2, results
        for label, row in zip(("write", "read"), results, strict=True):
            out = str(row.get("payload", {}).get("output", ""))
            assert out.splitlines()[0] == "0", f"the {label} command did not exit 0: {out}"
        # Exec output: the exit-code line, then stdout.
        read_lines = [ln for ln in results[1].get("payload", {}).get("output", "").splitlines() if ln.strip()]
        assert read_lines, f"the read returned nothing: {results[1]}"
        assert read_lines[-1].strip() == suffix, results[1]

        # -- stop the runner, then arm a turn: a claimed turn that meets the offline machine PAUSES the session
        # (refusal on the row, never ended). A steer would only be refused 503 and store nothing.
        await runner.process.stop()
        paused_at = time.monotonic()
        resumed = await authed_client.post(
            f"/v1/workspaces/{workspace_id}/sessions/{session_id}/resume",
        )
        assert resumed.status_code == 200, resumed.text
        paused: dict = {}

        async def paused_now() -> bool:
            nonlocal paused
            got = await authed_client.get(f"/v1/sessions/{session_id}")
            assert got.status_code == 200, got.text
            paused = got.json()
            return paused.get("status") == "paused" and bool(paused.get("workspace_refusal"))

        await until(paused_now, 120.0, "the session to pause on the machine being offline")
        assert paused.get("status") == "paused", paused
        assert paused.get("ended_reason") is None, f"the session failed instead of pausing: {paused}"
        assert machine_name in (paused.get("workspace_refusal") or ""), paused
        times["pause"] = time.monotonic() - paused_at

        # -- start the runner again; the session finishes by itself --------------------------------
        started = time.monotonic()
        runner.process.start()
        connected_at = time.monotonic()

        async def reconnected() -> bool:
            if runner.process.ended():
                raise AssertionError(f"the runner ended:\n{runner.process.text()[-3000:]}")
            return runner.connections() > 1

        await until(reconnected, 120.0, "the runner to connect again")
        times["reconnect"] = time.monotonic() - connected_at

        # Not wait_completed: until the reconnect resumes the session it still reads paused, which that helper takes
        # for a finished turn. A counter past turn 1's says that the resumed turn ran.
        second = await wait_turn_advanced(authed_client, session_id, min_turn_no=first["turn_no"], timeout_s=180.0)
        times["turn2"] = time.monotonic() - started
        assert second["turn_no"] > first["turn_no"], (first["turn_no"], second["turn_no"])
        assert second.get("session_state") == "parked", second
        assert second.get("workspace_refusal") is None, second

        # -- one more message: the machine answers again and the file it wrote earlier is still there.
        steered = await authed_client.post(
            f"/v1/workspaces/{workspace_id}/sessions/{session_id}/steer",
            json={"instruction": re_read},
        )
        assert steered.status_code in (200, 201, 202), steered.text
        third = await wait_completed(authed_client, session_id, timeout_s=180.0)
        assert third.get("session_state") == "parked", third
        third = await wait_turn_advanced(authed_client, session_id, min_turn_no=second["turn_no"], timeout_s=60.0)
        assert third["turn_no"] > second["turn_no"], (second["turn_no"], third["turn_no"])
        log = await authed_client.get(f"/v1/sessions/{session_id}/messages", params={"limit": 500})
        assert log.status_code == 200, log.text
        results = [m for m in log.json()["items"] if m.get("kind") == "tool_result"]
        assert len(results) == 3, results
        reread_lines = [ln for ln in str(results[2].get("payload", {}).get("output", "")).splitlines() if ln.strip()]
        assert reread_lines and reread_lines[0] == "0", f"the re-read did not exit 0: {reread_lines}"
        assert reread_lines[-1].strip() == suffix, f"the marker did not survive: {reread_lines}"
    finally:
        # -- delete, and ask Docker itself what is left, by exact name ------------------------------
        leftover_containers: list[str] = []
        leftover_volumes: list[str] = []
        record_left: str | None = None
        delete_status = None
        try:
            if workspace_id is not None:
                delete_status = (await authed_client.delete(f"/v1/workspaces/{workspace_id}")).status_code
                for _ in range(30):
                    leftover_containers = _docker_names("container", workspace_id)
                    leftover_volumes = _docker_names("volume", workspace_id)
                    record_path = runner.folder / "workspaces.json"
                    records = json.loads(record_path.read_text()) if record_path.exists() else []
                    record_left = next((r["id"] for r in records if r.get("id") == workspace_id), None)
                    if not leftover_containers and not leftover_volumes and record_left is None:
                        break
                    await asyncio.sleep(1.0)
            if agent is not None:
                with contextlib.suppress(Exception):
                    await authed_client.delete(f"/v1/agents/{agent['agent_id']}")
                with contextlib.suppress(Exception):
                    await authed_client.delete(f"/v1/llm_providers/{agent['provider_id']}")
            with contextlib.suppress(Exception):
                await authed_client.delete(f"/v1/workspace_templates/{template_id}")
            with contextlib.suppress(Exception):
                await authed_client.delete(f"/v1/workspace_providers/{provider}")
        finally:  # whatever the clean-up above met, the runner does not outlive the test
            with contextlib.suppress(Exception):
                await runner.process.stop(seconds=10)
            if not runner.process.ended():
                end_group(runner.process.pid)
            shutil.rmtree(base, ignore_errors=True)

    assert leftover_containers == [], f"containers left after the delete: {leftover_containers}"
    assert leftover_volumes == [], f"volumes left after the delete: {leftover_volumes}"
    assert record_left is None, f"the runner's record still holds the workspace: {record_left}"
    assert delete_status == 204, f"the delete answered {delete_status}, not 204"
    # Under pytest-xdist a print is captured per worker, so the timings also go to a file the report can read.
    summary = json.dumps({k: round(v, 1) for k, v in times.items()})
    print(f"journey timings: {summary}")
    (tmp_path / "journey-timings.json").write_text(summary)
