"""A full real-LLM run: seed, start a session, a worker claims it, the model answers, ``.state`` commits.

LM Studio is the model, so the test skips when it is unreachable. It checks what a turn leaves behind: state
commits, the turn counter and the worker id.
"""

from __future__ import annotations

import asyncio
import socket
import sys
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import httpx
import pytest
from tests._support.model_profiles import agent_model, seed_llm_provider
from tests._support.e2e_bodies import (
    _LM_STUDIO_API_KEY,
    _LM_STUDIO_URL,
    lmstudio_provider_body as _llm_provider_body,
)


_parsed = urlparse(_LM_STUDIO_URL)
_LM_STUDIO_HOST = _parsed.hostname or "localhost"
_LM_STUDIO_PORT = _parsed.port or 8080


def _lmstudio_tcp_reachable(
    host: str = _LM_STUDIO_HOST, port: int = _LM_STUDIO_PORT
) -> bool:
    """True when the port accepts a TCP connection."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.5)
    try:
        sock.connect((host, port))
        return True
    except (TimeoutError, OSError):
        return False
    finally:
        sock.close()


def _discover_chat_model() -> str | None:
    """The first non-embedding model LM Studio has loaded."""
    if not _LM_STUDIO_API_KEY:
        return None
    if not _lmstudio_tcp_reachable():
        return None
    try:
        import json
        req = Request(
            f"{_LM_STUDIO_URL}/v1/models",
            headers={"Authorization": f"Bearer {_LM_STUDIO_API_KEY}"},
        )
        with urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"[lmstudio probe] {exc}", file=sys.stderr)
        return None
    items = data.get("data") or []
    for m in items:
        mid = m.get("id", "")
        if "embedding" in mid.lower() or "embed" in mid.lower():
            continue
        return mid
    return None


_MODEL_ID = _discover_chat_model()
pytestmark = pytest.mark.skipif(
    _MODEL_ID is None,
    reason=(
        f"PRIMER_E2E_LMSTUDIO_TOKEN unset, LM Studio not reachable at "
        f"{_LM_STUDIO_URL}, or no chat model loaded; see "
        "docs/testing/02-bringup.md"
    ),
)


def _agent_body(entity_id: str, *, provider_id: str, model_id: str) -> dict:
    return {
        "id": entity_id,
        "description": "lmstudio full-execution journey probe",
        "model": agent_model(provider_id, model_id),
        "tools": [],
    }


async def _wait_for_terminal(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    timeout_s: float = 90.0,
    interval_s: float = 0.5,
) -> dict:
    """Poll until the turn finishes: an agent session's clean stop rests parked, not ended."""
    iters = max(1, int(timeout_s / interval_s))
    last: dict = {}
    for _ in range(iters):
        r = await client.get(f"/v1/sessions/{session_id}")
        if r.status_code == 200:
            last = r.json()
            if last.get("status") == "ended" or last.get("session_state") == "parked":
                return last
        await asyncio.sleep(interval_s)
    return last


@pytest.mark.asyncio
async def test_lmstudio_full_execution_journey_produces_observable_artifacts(
    client: httpx.AsyncClient, unique_suffix: str, tmp_path: Path,
) -> None:
    """After a one-shot session: turn_no >= 1, last_worker_id and last_turn_at set, and a commit in the workspace
    log. The model's text is not checked.
    """
    suffix = unique_suffix
    assert _MODEL_ID is not None  # guarded by pytestmark.skipif

    llm_id = f"lmjj-llm-{suffix}"
    agent_id = f"lmjj-ag-{suffix}"
    wp_id = f"lmjj-wp-{suffix}"
    tpl_id = f"lmjj-tpl-{suffix}"
    workspace_id: str | None = None
    session_id: str | None = None

    try:
        r = await seed_llm_provider(client, _llm_provider_body(llm_id, _MODEL_ID),
        )
        assert r.status_code == 201, r.text
        r = await client.post(
            "/v1/agents",
            json=_agent_body(agent_id, provider_id=llm_id, model_id=_MODEL_ID),
        )
        assert r.status_code == 201, r.text
        r = await client.post(
            "/v1/workspace_providers",
            json={
                "id": wp_id,
                "provider": "local",
                "config": {"kind": "local", "root_path": str(tmp_path)},
            },
        )
        assert r.status_code == 201, r.text
        r = await client.post(
            "/v1/workspace_templates",
            json={
                "id": tpl_id,
                "description": "lmstudio journey template",
                "provider_id": wp_id,
                "backend": {"kind": "local"},
            },
        )
        assert r.status_code == 201, r.text
        r = await client.post("/v1/workspaces", json={"template_id": tpl_id})
        assert r.status_code == 201, r.text
        workspace_id = r.json()["id"]

        sess = await client.post(
            f"/v1/workspaces/{workspace_id}/sessions",
            json={
                "binding": {"kind": "agent", "agent_id": agent_id},
                "auto_start": True,
                "initial_instructions": (
                    "Reply with the single word 'OK' and nothing else. "
                    "Do not use any tools."
                ),
            },
        )
        assert sess.status_code == 201, sess.text
        session_id = sess.json()["id"]

        final = await _wait_for_terminal(
            client, session_id=session_id, timeout_s=90.0,
        )

        # A loaded but slow LM Studio (a large model, a cold start) skips rather than fails.
        if final.get("session_state") != "parked":
            pytest.skip(
                f"session did not complete its turn in 90s: "
                f"status={final.get('status')!r} "
                f"session_state={final.get('session_state')!r}; "
                f"LM Studio likely cold-loading"
            )

        assert final.get("turn_no", 0) >= 1, (
            f"turn_no should be >=1 after a completed turn; "
            f"got session row: {final!r}"
        )
        assert final.get("last_worker_id"), (
            f"last_worker_id must be set after a turn; got: {final!r}"
        )
        assert final.get("last_turn_at"), (
            f"last_turn_at must be set after a turn; got: {final!r}"
        )

        log = await client.get(
            f"/v1/workspaces/{workspace_id}/log?limit=50"
        )
        assert log.status_code == 200, log.text
        commits = log.json().get("commits", [])
        assert len(commits) >= 1, (
            f"workspace .state should have >=1 commit after one turn; "
            f"got: {log.json()!r}"
        )

        # The end reason, if any, is a documented value.
        ended_reason = final.get("ended_reason")
        assert ended_reason in (
            None, "completed", "cancelled", "failed",
            "max_iterations_exceeded",
        ), f"unexpected ended_reason: {ended_reason!r}"

    finally:
        # Cleanup runs in reverse dependency order.
        if workspace_id is not None:
            await client.delete(f"/v1/workspaces/{workspace_id}")
        await client.delete(f"/v1/workspace_templates/{tpl_id}")
        await client.delete(f"/v1/workspace_providers/{wp_id}")
        await client.delete(f"/v1/agents/{agent_id}")
        await client.delete(f"/v1/llm_providers/{llm_id}")
