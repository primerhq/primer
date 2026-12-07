"""Self-repair e2e: diagnose, patch, restart and resume.

A scripted-model session on an isolated server drives the diagnostics
tools through production paths: it reads an error record the test
injected as an older log-file line, applies a verified patch to a
test-only module inside the installed package tree, asks the server to
restart itself, and is resumed after the re-exec before the turn
completes. The server serves this checkout (``sys.executable -m primer``
from the repo root, the same launch the W7 lifecycle test uses), so the
package root is a writable git checkout for both the test and the
server; the test-only module is removed again when the test ends, and
the patch store, restart journal and log file live in the server's own
data dir (the sqlite parent), so no shared state is touched. Only model
responses are scripted. Collection starts no process and no network.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from tests._support.mock_llm import Rule
from tests._support.model_profiles import profile_id_for, seed_llm_provider

REPO = Path(__file__).resolve().parents[2]

TOOLS = (
    "diagnostics__logs",
    "diagnostics__apply_patch",
    "diagnostics__restart",
    "diagnostics__issue_link",
)

# The scripted final answer streams slower than the restart can kill it:
# SIGTERM lands one second after the restart tool returns and the worker
# gives the turn a 2 s drain, while this stream takes ~7.5 s, so the
# process dies mid-stream and the resumed turn re-streams it whole.
FINAL_WORDS = (
    "done: the probe module is patched, the server restarted itself, "
    "and this session resumed the turn after the re-exec."
)


def isolated_config(root: Path, port: int) -> dict:
    return {
        "host": "127.0.0.1",
        "port": port,
        "db": {"provider": "sqlite", "config": {"path": str(root / "data.sqlite")}},
        "auto_bootstrap": False,
        "default_workspace_template": "sr9b-template",
        "auth": {"enabled": True},
        "scheduler": {"provider": "in_memory", "config": {}},
        "worker": {
            "concurrency": 2,
            "poll_interval_seconds": 0.1,
            "drain_timeout_seconds": 2,
            "heartbeat_interval_seconds": 5,
            "lease_ttl_seconds": 15,
        },
        "log_level": "info",
        "log_json": True,
        "log_file": str(root / "logs" / "primer.log"),
    }


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _assistant_text(rows: list[dict]) -> str:
    return "".join(
        row["payload"].get("text", "") for row in rows if row.get("kind") == "assistant_token"
    )


async def _start_server(root: Path, port: int, log: Path) -> subprocess.Popen:
    (root / "logs").mkdir(parents=True, exist_ok=True)
    config = root / "config.json"
    config.write_text(json.dumps(isolated_config(root, port)), encoding="utf-8")
    # Child-only environment: no inherited database/auth/wiki overrides.
    # The sqlite override points the restart journal at this data dir too.
    env = {key: value for key, value in os.environ.items() if not key.startswith("PRIMER_")}
    env["PRIMER_SQLITE_PATH"] = str(root / "data.sqlite")
    return subprocess.Popen(
        [sys.executable, "-m", "primer", "api", "--config", str(config)],
        cwd=REPO,
        env=env,
        stdout=log.open("wb"),
        stderr=subprocess.STDOUT,
    )


async def _wait_healthy(base: str, deadline_s: float, process: subprocess.Popen | None = None, log: Path | None = None) -> None:
    """Poll /v1/health until 200."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + deadline_s
    async with httpx.AsyncClient(base_url=base, timeout=5) as client:
        while loop.time() < deadline:
            if process is not None:
                assert process.poll() is None, (
                    "server process exited: " + (log.read_text()[-6000:] if log is not None else "")
                )
            try:
                if (await client.get("/v1/health")).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.2)
    pytest.fail(f"server did not become healthy at {base} within {deadline_s:.0f}s")


async def _wait_reexec(base: str, process: subprocess.Popen, log: Path, deadline_s: float = 90.0) -> None:
    """The re-exec window: health must go down (the SIGTERM plus the shutdown)
    and come back, on the same process (os.execv keeps the PID). A 200 before
    the SIGTERM is the pre-restart server answering, not the re-exec."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + deadline_s
    saw_down = False
    async with httpx.AsyncClient(base_url=base, timeout=5) as client:
        while loop.time() < deadline:
            assert process.poll() is None, (
                "server process exited instead of re-executing: "
                + (log.read_text()[-6000:] if log is not None else "")
            )
            try:
                if (await client.get("/v1/health")).status_code == 200:
                    if saw_down:
                        return
                else:
                    saw_down = True
            except httpx.HTTPError:
                saw_down = True
            await asyncio.sleep(0.2)
    pytest.fail(f"server never came back healthy after the re-exec at {base} (saw_down={saw_down})")


@pytest.mark.asyncio
async def test_diagnose_patch_restart_and_resume(
    mock_llm, unique_suffix, tmp_path, unused_tcp_port
) -> None:
    registry, mock_url = mock_llm
    sfx = unique_suffix
    model = f"sr9b-model-{sfx}"
    provider_id = f"sr9b-llm-{sfx}"
    profile = profile_id_for(provider_id, model)
    agent_id = f"sr9b-agent-{sfx}"
    ws_provider = f"sr9b-local-{sfx}"
    template_id = "sr9b-template"
    ws_id = f"sr9b-ws-{sfx}"
    base = f"http://127.0.0.1:{unused_tcp_port}"
    log = tmp_path / "server.stdout"
    journal = tmp_path / "self-repair" / "restarts.jsonl"
    probe_rel = f"zz_self_repair_e2e_{sfx}.py"
    probe_path = REPO / "primer" / probe_rel
    before = 'MARKER = "before"\n'
    after = 'MARKER = "after"\n'
    error_marker = f"sr9b-{sfx}-injected-error"
    restart_reason = f"sr9b-{sfx}-applied-patch"
    issue_title = f"sr9b-{sfx}-probe-fix"
    final_text = f"SR9B {sfx} " + FINAL_WORDS
    verification = {
        "workspace_id": ws_id,
        "command": f'python -c "import {probe_rel[:-3]}; assert {probe_rel[:-3]}.MARKER == \'after\'"',
        "result": "1 passed",
    }
    diff = (
        f"--- a/{probe_rel}\n"
        f"+++ b/{probe_rel}\n"
        f"@@ -1 +1 @@\n"
        f'-MARKER = "before"\n'
        f'+MARKER = "after"\n'
    )
    process: subprocess.Popen | None = None
    try:
        # The one file the patch touches: created inside the package tree for
        # this run and removed in `finally`, whatever happens.
        probe_path.write_text(before, encoding="utf-8")
        (tmp_path / "logs").mkdir(parents=True, exist_ok=True)
        # The error the session's log read finds: written as an older log-file
        # line (a full hour before this process started, so it is older than
        # anything the buffer holds and only the file scan can return it).
        record = {
            "timestamp": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
            "level": "ERROR",
            "logger": "primer.e2e.self_repair_probe",
            "message": f"{error_marker}: the probe module failed its sanity check",
        }
        with (tmp_path / "logs" / "primer.log").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

        registry.register(model, [
            Rule(
                when_tool_result=False,
                emit_tool="diagnostics__logs",
                emit_args={"min_level": "ERROR", "contains": error_marker, "include_file": True},
                emit_tool_call_id="sr_logs",
            ),
            Rule(
                when_last_tool_result_contains=error_marker,
                emit_tool="diagnostics__apply_patch",
                emit_args={"diff": diff, "verification": verification},
                emit_tool_call_id="sr_patch",
            ),
            Rule(
                when_last_tool_result_contains=probe_rel,
                emit_tool="diagnostics__restart",
                emit_args={"reason": restart_reason},
                emit_tool_call_id="sr_restart",
            ),
            Rule(
                when_last_tool_result_contains=restart_reason,
                emit_tool="diagnostics__issue_link",
                emit_args={"title": issue_title, "body": "e2e self-repair: probe module patched and verified; restart requested."},
                emit_tool_call_id="sr_issue",
            ),
            Rule(
                when_last_tool_result_contains=issue_title,
                emit_text=final_text,
                text_chunk_words=2,
                chunk_delay_s=0.75,
            ),
        ])

        process = await _start_server(tmp_path, unused_tcp_port, log)
        await _wait_healthy(base, 60, process, log)
        async with httpx.AsyncClient(base_url=base, timeout=10) as admin:
            response = await admin.post(
                "/v1/auth/register", json={"username": "sr9b-admin", "password": "sr9b-admin-password-123"}
            )
            assert response.status_code in (200, 201), response.text
            response = await admin.post(
                "/v1/auth/login", json={"username": "sr9b-admin", "password": "sr9b-admin-password-123"}
            )
            assert response.status_code == 200, response.text

            response = await admin.post(
                "/v1/workspace_providers",
                json={"id": ws_provider, "provider": "local", "config": {"kind": "local", "root_path": str(tmp_path / "workspaces")}},
            )
            assert response.status_code == 201, response.text
            response = await admin.post(
                "/v1/workspace_templates",
                json={"id": template_id, "description": "self-repair journey template", "provider_id": ws_provider, "backend": {"kind": "local"}},
            )
            assert response.status_code == 201, response.text
            response = await seed_llm_provider(
                admin,
                {
                    "id": provider_id,
                    "provider": "openchat",
                    "models": [{"name": model}],
                    "config": {"url": mock_url, "flavor": "lmstudio"},
                    "limits": {"max_concurrency": 1},
                },
            )
            assert response.status_code in (200, 201), response.text
            response = await admin.post(
                "/v1/agents",
                json={
                    "id": agent_id,
                    "description": "self-repair journey agent",
                    "model": {"profile_id": profile},
                    "tools": list(TOOLS),
                    "system_prompt": ["You are the self-repair agent; work only with the diagnostics tools."],
                },
            )
            assert response.status_code == 201, response.text
            response = await admin.post("/v1/workspaces", json={"id": ws_id, "template_id": template_id})
            assert response.status_code in (200, 201), response.text

            started = await admin.post(
                f"/v1/workspaces/{ws_id}/sessions",
                json={
                    "binding": {"kind": "agent", "agent_id": agent_id},
                    "initial_instructions": (
                        "Find the injected error in the logs, apply the verified fix to the "
                        "probe module, restart the server, then draft the upstream issue link."
                    ),
                    "auto_start": True,
                },
            )
            assert started.status_code in (200, 201), started.text
            sid = started.json()["id"]

            # 1. The restart lands: the journal gains one durable line (the
            # ticket itself only lives in the process that made it).
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 90
            while loop.time() < deadline and not (journal.is_file() and journal.read_text(encoding="utf-8").strip()):
                assert process.poll() is None, log.read_text()[-6000:]
                await asyncio.sleep(0.2)
            assert journal.is_file() and journal.read_text(encoding="utf-8").strip(), (
                "the restart was never requested; " + log.read_text()[-6000:]
            )

            # 2. The re-exec: the server is down (port refused) and back, on
            # the same process (os.execv keeps the PID). A 200 before the
            # SIGTERM is the pre-restart server, so the wait must see a
            # down-then-up, not the first 200.
            await _wait_reexec(base, process, log)

            # 3. The mid-turn session resumes and completes.
            deadline = loop.time() + 120
            info = {}
            while loop.time() < deadline:
                got = await admin.get(f"/v1/sessions/{sid}")
                assert got.status_code == 200, got.text
                info = got.json()
                if info["turn_status"] == "idle":
                    break
                await asyncio.sleep(0.5)
            assert info["turn_status"] == "idle", info
            # An interactive session after a clean stop rests WAITING with no
            # ended_reason; only autonomous sessions end ENDED/completed. The
            # transcript asserts below (a done record after the resume, the
            # whole final answer after it) are the proof of completion.
            assert info["status"] == "waiting", info
            assert info["ended_reason"] is None, info

            # 4. The turn log: the pre-restart turn was cut mid-flight, and the
            # post-re-exec turn completed. The cut takes no park (parked_at
            # stays unset, so no resumed record is due); the deterministic
            # witnesses are the missing terminal of the first turn and the
            # completed terminal after the re-exec's second started.
            got = await admin.get(f"/v1/sessions/{sid}/turn_log", params={"limit": 1000})
            assert got.status_code == 200, got.text
            turns = got.json()["items"]
            started = [row["seq"] for row in turns if row["kind"] == "started"]
            assert len(started) >= 2, turns[-8:]
            cut_terminals = [
                row for row in turns
                if row["kind"] in ("completed", "failed")
                and started[0] <= row["seq"] < started[1]
            ]
            assert not cut_terminals, turns[-8:]
            completed = [row["seq"] for row in turns if row["kind"] == "completed"]
            assert completed and completed[-1] > started[1], turns[-8:]

            # And the messages log: the whole final answer after the restart
            # results, a final done, no cancellation. (The log also carries
            # legacy role/parts rows without a kind; filter them out.) The
            # tokens end with the final answer rather than equal it, because
            # a pre-restart partial stream that flushed before the cut may
            # keep its tokens in front of the re-streamed answer.
            got = await admin.get(f"/v1/sessions/{sid}/messages", params={"limit": 1000})
            assert got.status_code == 200, got.text
            rows = [row for row in got.json()["items"] if "kind" in row]
            assert _assistant_text(rows).endswith(final_text), rows[-8:]
            tool_result_seqs = [row["seq"] for row in rows if row["kind"] == "tool_result"]
            done_rows = [row for row in rows if row["kind"] == "done"]
            assert done_rows and done_rows[-1]["seq"] > max(tool_result_seqs), rows[-8:]
            assert not any(row["kind"] == "cancelled" for row in rows), rows[-8:]

            # 5. Every tool result the server fed back to the model.
            results: dict[str, dict] = {}
            for request in registry.requests:
                if request.get("model") == model:
                    for message in request.get("messages", []):
                        if message.get("role") == "tool":
                            results[message["tool_call_id"]] = json.loads(message["content"])
            assert {"sr_logs", "sr_patch", "sr_restart", "sr_issue"} <= set(results), sorted(results)
            hits = [
                row for row in results["sr_logs"]["records"]
                if row.get("level") == "ERROR" and error_marker in row.get("message", "")
            ]
            assert hits, results["sr_logs"]
            patch_result = results["sr_patch"]
            assert patch_result["files"] == [probe_rel] and patch_result["state"] == "live", patch_result
            assert isinstance(patch_result["patch_id"], str) and patch_result["patch_id"], patch_result
            assert results["sr_restart"]["reason"] == restart_reason, results["sr_restart"]
            url = results["sr_issue"]["url"]
            assert url.startswith("https://github.com/primerhq/primer/issues/new?title="), url
            assert issue_title in url, url

            # 6. The store and the install agree with the tool results.
            got = await admin.get("/v1/self_repair/patches")
            assert got.status_code == 200, got.text
            patches = got.json()["patches"]
            assert len(patches) == 1, patches
            store_record = patches[0]
            assert store_record["id"] == patch_result["patch_id"], store_record
            assert store_record["state"] == "live", store_record
            assert store_record["session_id"] == sid, store_record
            assert store_record["verification"] == verification, store_record
            assert store_record["files"] == [
                {
                    "path": probe_rel,
                    "sha256_before": sha256_text(before),
                    "sha256_after": sha256_text(after),
                }
            ], store_record
            assert probe_path.read_text(encoding="utf-8") == after
            backup = tmp_path / "self-repair" / "patches" / store_record["id"] / "originals" / probe_rel
            assert backup.read_text(encoding="utf-8") == before
            ticket = json.loads(journal.read_text(encoding="utf-8").splitlines()[-1])
            assert ticket["reason"] == restart_reason, ticket
            assert ticket["pid"] == process.pid == results["sr_restart"]["pid"], (ticket, process.pid)

            got = await admin.get("/v1/self_repair/status")
            assert got.status_code == 200, got.text
            installation = got.json()["installation"]
            assert installation["package_root"] == str(REPO / "primer"), installation
            assert installation["data_dir"] == str(tmp_path), installation
    finally:
        probe_path.unlink(missing_ok=True)
        if process is not None:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                await asyncio.to_thread(process.wait, timeout=5)
