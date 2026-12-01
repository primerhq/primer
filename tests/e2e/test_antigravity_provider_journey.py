"""E2E: the antigravity provider drives a real park, approval and resume journey (the antigravity plan).

Against the live e2e server (``scripts/e2e/bringup.sh``), a provider whose
``binary_path`` is the shared agy CLI double (``tests/llm/antigravity/
fake_agy.py`` under its shell wrapper) runs an agent whose one workspace
tool is gated by a ``required`` approval policy:

  1. step one's double replays a stream-json fixture (an ACTIVE
     ``call_mcp_tool`` ``step_update`` for the workspace ``write`` tool on
     the bridge's MCP server ``p``, then a ``SUCCESS`` result: the step ends
     with ``Done(tool_use)`` and the group kill is the answer to the held
     bridge call);
  2. the session parks on the approval;
  3. the operator approves;
  4. the workspace tool runs for real and step two's recorded stdin line
     carries the ``[assistant -> tool call]`` and the
     ``[tool result ...]`` rendering of the approved round (the structured
     tail the adapter sends for the pending tool round).

The double's stream answers come from two staged JSONL fixtures
(``tests/.e2e/antigravity/step1.jsonl`` and ``step2.jsonl``) that the test
writes at its start (``FAKE_AGY_FIXTURE_SEQ`` is consumed one fixture per
agy invocation, counting through a ``.count`` file next to
``FAKE_AGY_RECORD``, just like ``fake_codex.py``). The server must be a HOST
process (the double and its fixtures are host paths), and its environment is
frozen at bring-up, so the FAKE_AGY_* values must be exported BEFORE
``scripts/e2e/bringup.sh`` -- they ride the provider's ``pass_env`` names
into the scrubbed child environment. The test itself checks that environment
at its start and fails fast (with this same instruction) if the exports are
missing:

  FAKE_AGY_FIXTURE_SEQ="$PWD/tests/.e2e/antigravity/step1.jsonl,$PWD/tests/.e2e/antigravity/step2.jsonl" \
  FAKE_AGY_RECORD="$PWD/tests/.e2e/antigravity/record.jsonl" \
  scripts/e2e/bringup.sh

then, per AGENTS.md section 5 (the e2e suite is CPU-exclusive, targeted runs
with -n0):

  PRIMER_RUN_E2E=1 PRIMER_E2E_PORT=8765 \
    uv run pytest tests/e2e/test_antigravity_provider_journey.py -q -n0

tearing down with the default NON-destructive ``scripts/e2e/teardown.sh``.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest
from tests._support.model_profiles import agent_model, profile_id_for, seed_llm_provider
from tests.llm.antigravity.fake_agy import write_fake_agy_wrapper


# The scratch dir the bring-up env above points at (gitignored: tests/.e2e/).
_E2E = Path(__file__).resolve().parents[1] / ".e2e" / "antigravity"
_STEP1 = _E2E / "step1.jsonl"
_STEP2 = _E2E / "step2.jsonl"
_RECORD = _E2E / "record.jsonl"
_COUNTER = _E2E / "record.jsonl.count"

MODEL = "gemini-3.8-flash-low"

# The tool the fake is made to call: the workspace ``write`` tool (one of the
# session file tools a workspace session composes, primer/workspace/local/
# tools/), under its scoped id (composed workspace tools run under toolset
# "workspace", primer/agent/tool_manager.py). The antigravity alias rule
# (primer/llm/claude_code/bridge.py alias_for) passes it through unchanged,
# so the wire name is the scoped id.
TOOL_SCOPED = "workspace__write"
# The call id the translator puts on the step-one triple:
# ``call_ag_<conversation id, 8 chars>_<step index>`` for the fixture's
# conversation_id ``conv10ag`` and step_index 2 (primer/llm/antigravity/
# translate.py). It is what the approval record stores and what step two's
# rendered tail rides under.
TOOL_CALL_ID = "call_ag_conv10ag_2"
PROBE_PATH = "probe.txt"
PROBE_CONTENT = "hello from T10ag"
INSTRUCTION = (
    f"Create a file at the path '{PROBE_PATH}' with the content "
    f"'{PROBE_CONTENT}'. Use the write tool."
)
STEP2_TEXT = "Done. Wrote probe.txt with the requested content."


def _write_fixtures() -> None:
    """The two journey fixtures.

    step one: an ACTIVE ``call_mcp_tool`` ``step_update`` for the real
    workspace tool on the bridge's MCP server ``p`` (the tool gate denies
    it inside the CLI and terminates the step; the bridge call is held and
    the group kill is the answer) followed by the ``SUCCESS`` result.
    step two: the final assistant ``text_delta`` and the ``SUCCESS``
    result (the ``Usage`` and the ``Done`` of the turn).
    """
    _E2E.mkdir(parents=True, exist_ok=True)
    _STEP1.write_text(
        "\n".join([
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv10ag",
                    "step_index": 2,
                    "step_type": "tool",
                    "state": "ACTIVE",
                    "tool_info": {
                        "name": "call_mcp_tool",
                        "parameters": {
                            "ServerName": "p",
                            "ToolName": TOOL_SCOPED,
                            "Arguments": {"path": PROBE_PATH, "content": PROBE_CONTENT},
                        },
                    },
                    "usage": {"input_tokens": 40, "output_tokens": 12},
                },
            }),
            json.dumps({
                "event": "result",
                "result": {
                    "conversation_id": "conv10ag",
                    "status": "SUCCESS",
                    "finished_reason": "STOP",
                    "usage": {"input_tokens": 40, "output_tokens": 12},
                },
            }),
        ]) + "\n",
        encoding="utf-8",
    )
    _STEP2.write_text(
        "\n".join([
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv10ag",
                    "step_index": 3,
                    "step_type": "agent_response",
                    "state": "ACTIVE",
                    "text_delta": STEP2_TEXT,
                    "usage": {"input_tokens": 90, "output_tokens": 9},
                },
            }),
            json.dumps({
                "event": "result",
                "result": {
                    "conversation_id": "conv10ag",
                    "status": "SUCCESS",
                    "finished_reason": "STOP",
                    "usage": {"input_tokens": 90, "output_tokens": 9},
                },
            }),
        ]) + "\n",
        encoding="utf-8",
    )
    for stale in (_RECORD, _COUNTER):
        if stale.exists():
            stale.unlink()


def _records() -> list[dict]:
    """The FAKE_AGY_RECORD lines (one per agy step run)."""
    if not _RECORD.is_file():
        return []
    return [
        json.loads(line)
        for line in _RECORD.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


async def _poll_session(
    client: httpx.AsyncClient, session_id: str, *, timeout_s: float, until
) -> dict:
    """Poll the session row until ``until(row)`` is true; the last row on timeout."""
    iters = max(1, int(timeout_s / 0.5))
    last: dict = {}
    for _ in range(iters):
        r = await client.get(f"/v1/sessions/{session_id}")
        if r.status_code == 200:
            last = r.json()
            if until(last):
                return last
        await asyncio.sleep(0.5)
    return last


async def _wait_records(*, timeout_s: float, until) -> list[dict]:
    """Poll the double's record file until ``until(records)`` is true."""
    iters = max(1, int(timeout_s / 0.5))
    last: list[dict] = []
    for _ in range(iters):
        try:
            last = _records()
        except ValueError:
            last = []  # mid-write; retry on the next poll
        if until(last):
            return last
        await asyncio.sleep(0.5)
    return last


@pytest.mark.asyncio
async def test_antigravity_provider_park_approve_resume(
    client: httpx.AsyncClient, unique_suffix: str, tmp_path: Path
) -> None:
    suffix = unique_suffix
    llm_id = f"t10ag-{suffix}"
    agent_id = f"t10ag-ag-{suffix}"
    wp_id = f"t10ag-wp-{suffix}"
    tpl_id = f"t10ag-tpl-{suffix}"
    policy_id = f"t10ag-pol-{suffix}"
    workspace_id: str | None = None
    session_id: str | None = None

    # The server's env is frozen at bring-up: without the FAKE_AGY_* exports
    # the double has nothing to replay and the park poll would fail 90 s later
    # with "never parked". Fail fast instead (the server must be a HOST
    # process for the exports to reach it at all -- see the docstring).
    expected_seq = f"{_STEP1},{_STEP2}"
    assert os.environ.get("FAKE_AGY_FIXTURE_SEQ") == expected_seq, (
        "export the FAKE_AGY_* names and bring the host-process server up first: "
        f"export FAKE_AGY_FIXTURE_SEQ={expected_seq} "
        f"FAKE_AGY_RECORD={str(_RECORD)} -- then scripts/e2e/bringup.sh -- then "
        "run this test in the SAME shell (the docstring has the full command)"
    )
    assert os.environ.get("FAKE_AGY_RECORD") == str(_RECORD), (
        f"FAKE_AGY_RECORD must be {str(_RECORD)}: export it and re-bring the "
        "host-process server up (the docstring has the command)"
    )
    _write_fixtures()

    # The row's gemini_home, seeded with a dummy credential file so the
    # staging has an ``oauth_creds.json`` to copy (and the record can prove
    # it landed in the child's HOME).
    ag_home = tmp_path / "ag-home"
    ag_home.mkdir()
    (ag_home / "oauth_creds.json").write_text(
        json.dumps({"type": "dummy", "refresh_token": "agy-e2e-fake"}),
        encoding="utf-8",
    )

    try:
        # ----- 1. The antigravity provider on the double (+ its profile) -----
        r = await seed_llm_provider(client, {
            "id": llm_id,
            "provider": "antigravity",
            "config": {
                "binary_path": write_fake_agy_wrapper(tmp_path),
                "gemini_home": str(ag_home),
                "pass_env": ["FAKE_AGY_FIXTURE_SEQ", "FAKE_AGY_RECORD"],
            },
            "models": [{"name": MODEL, "context_length": 1_000_000}],
            "limits": {"max_concurrency": 1},
        })
        assert r.status_code == 201, r.text

        # ----- 2. The agent (workspace tools are composed by the session) -----
        r = await client.post("/v1/agents", json={
            "id": agent_id,
            "description": "T10 antigravity park/approve/resume journey probe",
            "model": agent_model(llm_id, MODEL),
            "tools": [],
            "system_prompt": [
                "You are a test probe agent. When the user asks you to "
                "create a file, use the write tool with the "
                "exact path and content the user specifies."
            ],
        })
        assert r.status_code == 201, r.text

        # ----- 3. The workspace ladder -----
        r = await client.post("/v1/workspace_providers", json={
            "id": wp_id,
            "provider": "local",
            "config": {"kind": "local", "root_path": str(tmp_path)},
        })
        assert r.status_code == 201, r.text
        r = await client.post("/v1/workspace_templates", json={
            "id": tpl_id,
            "description": "T10 template",
            "provider_id": wp_id,
            "backend": {"kind": "local"},
        })
        assert r.status_code == 201, r.text
        r = await client.post("/v1/workspaces", json={"template_id": tpl_id})
        assert r.status_code == 201, r.text
        workspace_id = r.json()["id"]

        # ----- 4. The required approval policy on the workspace write tool -----
        r = await client.post("/v1/tool_approval_policies", json={
            "id": policy_id,
            "toolset_id": "workspace",
            "tool_name": "write",
            "enabled": True,
            "approval": {"type": "required"},
        })
        assert r.status_code == 201, r.text
        r = await client.post("/v1/tool_approval_policies/invalidate")
        assert r.status_code == 202, r.text

        # ----- 5. The session: step one is the fake's tool-call fixture -----
        sess = await client.post(
            f"/v1/workspaces/{workspace_id}/sessions",
            json={
                "binding": {"kind": "agent", "agent_id": agent_id},
                "auto_start": True,
                "initial_instructions": INSTRUCTION,
            },
        )
        assert sess.status_code == 201, sess.text
        session_id = sess.json()["id"]

        # ----- 6. The session parks on the required approval -----
        row = await _poll_session(
            client, session_id, timeout_s=90.0,
            until=lambda row: row.get("parked_status") == "parked",
        )
        assert row.get("parked_status") == "parked", (
            f"the session never parked on the approval; last row: {row}"
        )

        # ----- 7. Step one's recorded run: the staging the double saw -----
        recs = await _wait_records(
            timeout_s=10.0,
            until=lambda recs: bool(recs) and recs[0].get("user_line") is not None,
        )
        assert recs, "step one's agy run never recorded its staging"
        rec1 = recs[0]
        # The headless step argv: the step's agent in print mode on stream-json.
        argv = rec1["argv"]
        assert "--agent" in argv and "primer-step" in argv, argv
        assert MODEL in argv, argv
        assert "--input-format" in argv and "stream-json" in argv, argv
        assert "--output-format" in argv and "stream-json" in argv, argv
        # The staged agent markdown: the fixed frontmatter (default
        # components excluded) over the step's own markdown, which carries
        # primer's system prompt and the step's tools under their aliases.
        agent_md = rec1["agent_markdown"]
        assert "excludeDefaultComponents: true" in agent_md, agent_md
        assert "inheritCustomizations: true" in agent_md, agent_md
        assert "inheritMcp: true" in agent_md, agent_md
        assert "You are a test probe agent" in agent_md, agent_md[:300]
        assert TOOL_SCOPED in agent_md, agent_md[:300]
        # The tool gate: the PreToolUse deny + PostInvocation terminate.
        hooks = rec1["hooks_json"]
        assert "primer-step-gate" in hooks, hooks
        assert "PreToolUse" in hooks["primer-step-gate"], hooks
        assert "PostInvocation" in hooks["primer-step-gate"], hooks
        # The bridge: the CLI's MCP server ``p`` points at this step's bridge.
        mcp = rec1["mcp_config"]
        assert "p" in mcp["mcpServers"], mcp
        assert "127.0.0.1" in mcp["mcpServers"]["p"]["url"], mcp
        # The staged gemini home carries the seeded credential (and only the
        # staged files: the child's HOME is the staging, never the real one).
        files = rec1["gemini_home_files"]
        assert "oauth_creds.json" in files, files
        assert "config/mcp_config.json" in files, files
        # The structured tail: the instruction rode on the one stdin line.
        user_line = rec1["user_line"]
        assert user_line["event"] == "user", user_line
        assert INSTRUCTION in user_line["message"]["content"], user_line

        # ----- 8. The pending approval names the gated call -----
        r = await client.get(f"/v1/sessions/{session_id}/tool_approval/pending")
        assert r.status_code == 200, r.text
        pending = r.json()
        # The pending envelope carries the call's scoped name (the gate's
        # original_call stores ToolCallPart.name, not the bare tool id).
        assert pending["tool_name"] == TOOL_SCOPED, pending
        assert pending["approval_type"] == "required", pending
        assert pending["policy_id"] == policy_id, pending
        assert pending["tool_call_id"] == TOOL_CALL_ID, pending

        # ----- 9. Approve -----
        r = await client.post(
            f"/v1/sessions/{session_id}/tool_approval/respond",
            json={"tool_call_id": pending["tool_call_id"], "decision": "approved"},
        )
        assert r.status_code == 202, r.text
        assert r.json() == {"status": "accepted"}, r.text

        # ----- 10. Step two's recorded tail carries the approved tool round -----
        # The tool runs for real on the approved call, and the next model step
        # sends the pending tool round as its one stdin line: the assistant's
        # tool call and the real tool's output, rendered as completed calls
        # and results the model continues from.
        recs = await _wait_records(
            timeout_s=60.0,
            until=lambda recs: len(recs) >= 2 and recs[1].get("user_line") is not None,
        )
        step2 = next((r for r in recs[1:] if r.get("user_line")), None)
        assert step2 is not None, (
            f"step two's recorded run never carried a stdin line: {recs}"
        )
        tail = step2["user_line"]["message"]["content"]
        assert f"[assistant -> tool call] {TOOL_SCOPED}" in tail, tail
        assert (
            json.dumps({"path": PROBE_PATH, "content": PROBE_CONTENT},
                       ensure_ascii=False, separators=(",", ":"))
            in tail
        ), tail
        assert f"[tool result {TOOL_SCOPED}]" in tail, tail
        assert "wrote" in tail, (
            f"the tool result is not the real tool's answer: {tail}"
        )
        # And the file is actually on disk under the workspace root.
        probe = tmp_path / workspace_id / PROBE_PATH
        assert probe.read_text(encoding="utf-8") == PROBE_CONTENT, (
            "the probe file is missing or wrong under the workspace root"
        )

        # ----- 11. The park clears and the turn ran to its end -----
        row = await _poll_session(
            client, session_id, timeout_s=60.0,
            until=lambda row: row.get("parked_status") != "parked",
        )
        assert row.get("parked_status") != "parked", (
            f"the park never cleared after the approval; last row: {row}"
        )
        assert row.get("status") != "ended", (
            f"the session ended instead of finishing its turn: {row}"
        )
        # The turn's end is the fake's step-two answer in the log (the text
        # delta it streamed; step one carried no text).
        for _ in range(20):  # 10 s: the log lags the session row a write at most
            items = (
                await client.get(
                    f"/v1/sessions/{session_id}/messages", params={"limit": 500}
                )
            ).json()["items"]
            answers = "".join(
                r.get("payload", {}).get("text", "") or ""
                for r in items if r.get("kind") == "assistant_token"
            )
            if STEP2_TEXT in answers:
                break
            await asyncio.sleep(0.5)
        else:
            raise AssertionError(
                f"the turn never delivered step two's answer {STEP2_TEXT!r}; "
                f"last assistant log text: {answers[-200:]!r}"
            )

    finally:
        # Best-effort cleanup, in the order the deletes unblock (T0850's).
        urls = [
            f"/v1/workspaces/{workspace_id}/sessions/{session_id}/cancel"
            if (workspace_id and session_id) else None,
            f"/v1/workspaces/{workspace_id}" if workspace_id else None,
            f"/v1/workspace_templates/{tpl_id}",
            f"/v1/workspace_providers/{wp_id}",
            f"/v1/tool_approval_policies/{policy_id}",
            f"/v1/agents/{agent_id}",
            f"/v1/model_profiles/{profile_id_for(llm_id, MODEL)}",
            f"/v1/llm_providers/{llm_id}",
        ]
        for url in urls:
            if url is None:
                continue
            try:
                if "/cancel" in url:
                    await client.post(url)
                else:
                    await client.delete(url)
            except Exception:  # noqa: BLE001 -- teardown is best-effort
                pass
