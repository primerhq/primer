"""E2E: the codex provider drives a real park, approval and resume journey (the codex plan).

Against the live e2e server (``scripts/e2e/bringup.sh``), a provider whose
``binary_path`` is the shared codex CLI double (``tests/llm/codex/fake_codex.
py`` under its shell wrapper) runs an agent whose one workspace tool is
gated by a ``required`` approval policy:

  1. step one's double replays an app-server fixture (an ``item/tool/call``
     ServerRequest for the workspace ``write`` tool, then
     ``rawResponse/completed``: after a Primer tool call the step ends with
     ``Done(tool_use)`` and the group kill is the answer to the held
     request);
  2. the session parks on the approval;
  3. the operator approves;
  4. the workspace tool runs for real and step two's recorded
     ``thread/inject_items`` carries the ``function_call`` and the
     ``function_call_output`` (the structured replay the adapter sends for
     the older history, the turn starting with no new input).

The double's stream answers come from two staged JSONL fixtures
(``tests/.e2e/codex/step1.jsonl`` and ``step2.jsonl``) that the test writes
at its start (``FAKE_CODEX_FIXTURE_SEQ`` is consumed one fixture per
app-server invocation, counting through a ``.count`` file next to the
record). The server must be a HOST process (the double and its fixtures are
host paths), and its environment is frozen at bring-up, so the FAKE_CODEX_*
values must be exported BEFORE ``scripts/e2e/bringup.sh`` -- they ride the
provider's ``pass_env`` names into the scrubbed child environment. The test
itself checks that environment at its start and fails fast (with this same
instruction) if the exports are missing:

  FAKE_CODEX_FIXTURE_SEQ="$PWD/tests/.e2e/codex/step1.jsonl,$PWD/tests/.e2e/codex/step2.jsonl" \
  FAKE_CODEX_RECORD="$PWD/tests/.e2e/codex/record.jsonl" \
  scripts/e2e/bringup.sh

then, per AGENTS.md section 5 (the e2e suite is CPU-exclusive, targeted runs
with -n0):

  PRIMER_RUN_E2E=1 PRIMER_E2E_PORT=8765 \
    uv run pytest tests/e2e/test_codex_provider_journey.py -q -n0

tearing down with the default NON-destructive ``scripts/e2e/teardown.sh``.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest
from tests._support.model_profiles import agent_model, seed_llm_provider
from tests.llm.codex.fake_codex import write_fake_codex_wrapper


# The scratch dir the bring-up env above points at (gitignored: tests/.e2e/).
_E2E = Path(__file__).resolve().parents[1] / ".e2e" / "codex"
_STEP1 = _E2E / "step1.jsonl"
_STEP2 = _E2E / "step2.jsonl"
_RECORD = _E2E / "record.jsonl"
_COUNTER = _E2E / "record.jsonl.count"

MODEL = "gpt-6.2-sol"

# The tool the fake is made to call: the workspace ``write`` tool (one of the
# session file tools a workspace session composes, primer/workspace/local/
# tools/), under its scoped id (composed workspace tools run under toolset
# "workspace", primer/agent/tool_manager.py). The codex alias rule
# (primer/llm/codex/wire.py alias_for) passes it through unchanged, so the
# wire name is the scoped id.
TOOL_SCOPED = "workspace__write"
# The call id the step-one fixture's ``item/tool/call`` carries: it is what
# the translator puts on the ToolCallPart, what the approval record stores
# and what step two's ``function_call`` / ``function_call_output`` pair rides
# under (call_id_for passes it through unchanged too).
TOOL_CALL_ID = "call_T10cx01"
PROBE_PATH = "probe.txt"
PROBE_CONTENT = "hello from T10"
INSTRUCTION = (
    f"Create a file at the path '{PROBE_PATH}' with the content "
    f"'{PROBE_CONTENT}'. Use the write tool."
)
STEP2_TEXT = "Done. Wrote probe.txt with the requested content."

# The models_cache.json the test stages into the row's codex_home (a cold home
# would make the adapter run its one discovery probe before step one;
# pre-seeding keeps the record to exactly one line per step).
_CATALOG = {
    "models": [
        {"slug": "gpt-6.2-sol", "context_window": 500_000,
         "tool_mode": "code_mode_only", "base_instructions": "Built-in Codex prompt"},
        {"slug": "gpt-6.2-astra", "context_window": 272_000,
         "tool_mode": "code_mode_only", "base_instructions": "Built-in Codex prompt"},
    ],
}


def _write_fixtures() -> None:
    """The two journey fixtures.

    step one: an ``item/tool/call`` ServerRequest for the real workspace
    tool (the double blocks on stdin afterwards, the real app-server waits
    for the answer to the tool request the adapter never sends) followed by
    ``rawResponse/completed`` (the usage; after a Primer tool call it ends
    the step with ``Done(tool_use)`` and the kill is the answer to the held
    request). step two: the final assistant text, ``rawResponse/completed``
    and ``turn/completed`` (the ``Usage`` and the ``Done`` of the turn).
    """
    _E2E.mkdir(parents=True, exist_ok=True)
    _STEP1.write_text(
        "\n".join([
            json.dumps({
                "jsonrpc": "2.0", "id": 100, "method": "item/tool/call",
                "params": {
                    "tool": TOOL_SCOPED, "callId": TOOL_CALL_ID,
                    "arguments": {"path": PROBE_PATH, "content": PROBE_CONTENT},
                },
            }),
            json.dumps({
                "method": "rawResponse/completed",
                "params": {"usage": {"input_tokens": 40, "output_tokens": 12}},
            }),
        ]) + "\n",
        encoding="utf-8",
    )
    _STEP2.write_text(
        "\n".join([
            json.dumps({
                "method": "item/agentMessage/delta", "params": {"delta": STEP2_TEXT},
            }),
            json.dumps({
                "method": "rawResponse/completed",
                "params": {"usage": {"input_tokens": 90, "output_tokens": 9}},
            }),
            json.dumps({
                "method": "turn/completed",
                "params": {"turn": {"id": "turn-fake-2", "status": "completed"}},
            }),
        ]) + "\n",
        encoding="utf-8",
    )
    for stale in (_RECORD, _COUNTER):
        if stale.exists():
            stale.unlink()


def _records() -> list[dict]:
    """The FAKE_CODEX_RECORD lines (one per app-server run with a turn/start)."""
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
async def test_codex_provider_park_approve_resume(
    client: httpx.AsyncClient, unique_suffix: str, tmp_path: Path
) -> None:
    suffix = unique_suffix
    llm_id = f"t10cx-{suffix}"
    agent_id = f"t10cx-ag-{suffix}"
    wp_id = f"t10cx-wp-{suffix}"
    tpl_id = f"t10cx-tpl-{suffix}"
    policy_id = f"t10cx-pol-{suffix}"
    workspace_id: str | None = None
    session_id: str | None = None

    # The server's env is frozen at bring-up: without the FAKE_CODEX_* exports
    # the double has nothing to replay and the park poll would fail 90 s later
    # with "never parked". Fail fast instead (the server must be a HOST
    # process for the exports to reach it at all -- see the docstring).
    expected_seq = f"{_STEP1},{_STEP2}"
    assert os.environ.get("FAKE_CODEX_FIXTURE_SEQ") == expected_seq, (
        "export the FAKE_CODEX_* names and bring the host-process server up first: "
        f"export FAKE_CODEX_FIXTURE_SEQ={expected_seq} "
        f"FAKE_CODEX_RECORD={str(_RECORD)} -- then scripts/e2e/bringup.sh -- then "
        "run this test in the SAME shell (the docstring has the full command)"
    )
    assert os.environ.get("FAKE_CODEX_RECORD") == str(_RECORD), (
        f"FAKE_CODEX_RECORD must be {str(_RECORD)}: export it and re-bring the "
        "host-process server up (the docstring has the command)"
    )
    _write_fixtures()

    # The row's codex_home, staged with the catalog so the step reads its
    # context windows from it (and the run's record stays one line per step).
    cx_home = tmp_path / "cx-home"
    cx_home.mkdir()
    (cx_home / "models_cache.json").write_text(json.dumps(_CATALOG), encoding="utf-8")

    try:
        # ----- 1. The codex provider on the double (+ its gpt-6.2-sol profile) -----
        r = await seed_llm_provider(client, {
            "id": llm_id,
            "provider": "codex",
            "config": {
                "binary_path": write_fake_codex_wrapper(tmp_path),
                "codex_home": str(cx_home),
                "pass_env": ["FAKE_CODEX_FIXTURE_SEQ", "FAKE_CODEX_RECORD"],
            },
            "models": [{"name": MODEL, "context_length": 500_000}],
            "limits": {"max_concurrency": 1},
        })
        assert r.status_code == 201, r.text

        # ----- 2. The agent (workspace tools are composed by the session) -----
        r = await client.post("/v1/agents", json={
            "id": agent_id,
            "description": "T10 codex park/approve/resume journey probe",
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

        # ----- 7. Step one's recorded turn: the wire the double saw -----
        # The instruction rode on the turn input; the first step has no older
        # history, so there is nothing to inject.
        recs = await _wait_records(
            timeout_s=10.0,
            until=lambda recs: bool(recs) and recs[0].get("turn_start") is not None,
        )
        assert recs, "step one's app-server run never recorded a turn/start"
        rec1 = recs[0]
        assert rec1["turn_start"]["input"] == [{"type": "text", "text": INSTRUCTION}], (
            rec1["turn_start"]
        )
        assert rec1["inject_items"] is None, rec1["inject_items"]
        # primer's system prompt is the thread's base instructions.
        assert "You are a test probe agent" in rec1["thread_start"]["baseInstructions"], (
            rec1["thread_start"]["baseInstructions"][:200]
        )
        assert rec1["thread_start"]["model"] == MODEL, rec1["thread_start"]["model"]
        assert rec1["thread_start"]["sandbox"] == "read-only", rec1["thread_start"]
        # the step's tools ride on the dynamicTools list under their aliases
        tool_names = [t["name"] for t in rec1["thread_start"]["dynamicTools"]]
        assert TOOL_SCOPED in tool_names, tool_names
        # and the staging the run saw: the sanitised direct-tool catalog
        # alongside the staged home files
        assert "config.toml" in rec1["codex_home_files"]
        assert "models_cache.json" in rec1["codex_home_files"]
        catalog = rec1["catalog_json"]
        assert catalog["models"][0]["tool_mode"] == "direct", catalog
        assert catalog["models"][0]["base_instructions"] == "", catalog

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

        # ----- 10. Step two's recorded inject items carry the tool round -----
        # The tool runs for real on the approved call, and the next model step
        # replays the older history as thread/inject_items structure: the
        # user instruction, the assistant function_call and the real tool
        # output; a tool tail starts the turn with no new input.
        recs = await _wait_records(
            timeout_s=60.0,
            until=lambda recs: any(
                any(i.get("type") == "function_call" for i in (r.get("inject_items") or []))
                for r in recs[1:]
            ),
        )
        step2 = next(
            (r for r in recs[1:] if r.get("inject_items")), None,
        )
        assert step2 is not None, (
            f"step two's recorded turn never carried inject items: {recs}"
        )
        inject = step2["inject_items"]
        calls = [i for i in inject if i.get("type") == "function_call"]
        outputs = [i for i in inject if i.get("type") == "function_call_output"]
        assert len(calls) == 1 and len(outputs) == 1, inject
        call = calls[0]
        assert call["name"] == TOOL_SCOPED, call
        assert call["call_id"] == TOOL_CALL_ID, call
        assert json.loads(call["arguments"]) == {"path": PROBE_PATH, "content": PROBE_CONTENT}, call
        out = outputs[0]
        assert out["call_id"] == TOOL_CALL_ID, out
        assert "wrote" in out["output"], (
            f"the function_call_output is not the real tool's answer: {out}"
        )
        # the instruction rides back as the user message item
        user_items = [i for i in inject if i.get("type") == "message" and i.get("role") == "user"]
        assert any(INSTRUCTION in json.dumps(i) for i in user_items), inject
        # and a tool tail starts the turn with no new input
        assert step2["turn_start"]["input"] == [], step2["turn_start"]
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
            f"/v1/model_profiles/{llm_id}--{MODEL}",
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
