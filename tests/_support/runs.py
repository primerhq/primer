"""Helpers for run-based SMK tests against the live e2e server.

Build a scripted agent (LLM provider + agent whose model name is the mock
scenario id), materialise a local workspace, start a session, and poll it to
a terminal state. Used by the run-based tests.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx

from primer.model.workspace import DOCKER_RUNTIME_IMAGE
from tests._support.mock_llm import Rule, ScriptRegistry
from tests._support.model_profiles import agent_model, seed_llm_provider

_TERMINAL = {"ended"}


async def make_scripted_agent(
    client: httpx.AsyncClient,
    registry: ScriptRegistry,
    mock_base_url: str,
    *,
    suffix: str,
    scenario: str,
    rules: list[Rule],
    tools: list[str] | None = None,
    system_prompt: list[str] | None = None,
    context_length: int = 8192,
    soft_compaction: dict | None = None,
    max_retries: int | None = None,
) -> dict:
    """Register the script, create an OpenChat provider + agent; return ids.

    The agent's model name IS the scenario id, so the mock keys its rules off
    the request model. The provider lists that scenario id as its only model.
    ``soft_compaction`` (compaction controls) is passed through to the agent
    when given; it must hold a ``trigger_ratio`` below the agent's hard
    trigger or the create is refused.
    """
    registry.register(scenario, rules)
    pid = f"p-{suffix}"
    aid = f"a-{suffix}"
    pr = await seed_llm_provider(
        client,
        {
            "id": pid,
            "provider": "openchat",
            "models": [{"name": scenario, "context_length": context_length}],
            "config": {"url": mock_base_url},
            "limits": {"max_concurrency": 4, **({} if max_retries is None else {"max_retries": max_retries})},
        },
    )
    assert pr.status_code in (200, 201), pr.text
    ar = await client.post(
        "/v1/agents",
        json={
            "id": aid,
            "description": "smk scripted agent",
            "model": agent_model(pid, scenario),
            "tools": tools or [],
            "system_prompt": system_prompt or ["You are a scripted test agent."],
            **({"soft_compaction": soft_compaction} if soft_compaction is not None else {}),
        },
    )
    assert ar.status_code in (200, 201), ar.text
    return {"provider_id": pid, "agent_id": aid, "model": scenario}


async def make_local_workspace(
    client: httpx.AsyncClient, *, suffix: str, root: Path
) -> str:
    wp = f"wp-{suffix}"
    tpl = f"tpl-{suffix}"
    rp = await client.post(
        "/v1/workspace_providers",
        json={"id": wp, "provider": "local", "config": {"kind": "local", "root_path": str(root)}},
    )
    assert rp.status_code in (200, 201), rp.text
    rt = await client.post(
        "/v1/workspace_templates",
        json={"id": tpl, "description": "smk", "provider_id": wp, "backend": {"kind": "local"}},
    )
    assert rt.status_code in (200, 201), rt.text
    rw = await client.post("/v1/workspaces", json={"template_id": tpl})
    assert rw.status_code in (200, 201), rw.text
    return rw.json()["id"]


async def make_container_workspace(client: httpx.AsyncClient, *, suffix: str) -> tuple[str, str, str]:
    """A running workspace in a container of the host's Docker; returns (provider, template, workspace)."""
    wp, tpl = f"wpc-{suffix}", f"tplc-{suffix}"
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
            "id": tpl, "description": "smk container", "provider_id": wp,
            "backend": {"kind": "container", "image": DOCKER_RUNTIME_IMAGE},
        },
    )
    assert rt.status_code in (200, 201), rt.text
    rw = await client.post("/v1/workspaces", json={"template_id": tpl})
    assert rw.status_code in (200, 201), rw.text
    wid = rw.json()["id"]
    phase = None
    for _ in range(120):
        got = await client.get(f"/v1/workspaces/{wid}")
        assert got.status_code == 200, got.text
        phase = got.json().get("phase")
        if phase == "running":
            return wp, tpl, wid
        assert phase not in ("failed", "error"), got.text
        await asyncio.sleep(1.0)
    raise AssertionError(f"the container workspace never reached running: {phase!r}")


async def make_graph(
    client: httpx.AsyncClient, *, suffix: str, nodes: list[dict], edges: list[dict],
    max_iterations: int | None = None,
) -> str:
    gid = f"g-{suffix}"
    body: dict = {"id": gid, "description": "smk graph", "nodes": nodes, "edges": edges}
    if max_iterations is not None:
        body["max_iterations"] = max_iterations
    r = await client.post("/v1/graphs", json=body)
    assert r.status_code in (200, 201), r.text
    return gid


async def start_graph_session(
    client: httpx.AsyncClient,
    *,
    workspace_id: str,
    graph_id: str,
    instructions: str = "go",
    auto_start: bool = True,
) -> str:
    r = await client.post(
        f"/v1/workspaces/{workspace_id}/sessions",
        json={
            "binding": {"kind": "graph", "graph_id": graph_id},
            "initial_instructions": instructions,
            "auto_start": auto_start,
        },
    )
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


async def start_agent_session(
    client: httpx.AsyncClient,
    *,
    workspace_id: str,
    agent_id: str,
    instructions: str = "go",
    auto_start: bool = True,
    base_prompt: str | None = None,
    autonomous: bool | None = None,
) -> str:
    r = await client.post(
        f"/v1/workspaces/{workspace_id}/sessions",
        json={
            "binding": {"kind": "agent", "agent_id": agent_id},
            "initial_instructions": instructions,
            "auto_start": auto_start,
            **({"base_prompt": base_prompt} if base_prompt is not None else {}),
            **({"autonomous": autonomous} if autonomous is not None else {}),
        },
    )
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


async def wait_model_request(registry: ScriptRegistry, model: str, *, timeout_s: float = 60.0) -> None:
    """Return once the scripted model has been asked for ``model``: the turn is then in flight."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not any(r.get("model") == model for r in registry.requests):
        assert loop.time() < deadline, f"no request reached the scripted model for {model}"
        await asyncio.sleep(0.2)


async def wait_for_status(
    client: httpx.AsyncClient,
    session_id: str,
    target: str,
    *,
    timeout_s: float = 30.0,
    interval_s: float = 0.3,
) -> dict:
    """Poll the session until it reaches `target` status (or timeout)."""
    iters = max(1, int(timeout_s / interval_s))
    last: dict = {}
    for _ in range(iters):
        resp = await client.get(f"/v1/sessions/{session_id}")
        if resp.status_code == 200:
            last = resp.json()
            if last.get("status") == target:
                return last
        await asyncio.sleep(interval_s)
    return last


async def wait_terminal(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    timeout_s: float = 60.0,
    interval_s: float = 0.5,
) -> dict:
    """Poll until the session reaches ``status in _TERMINAL`` ("ended").

    A clean stop on a plain INTERACTIVE agent session
    (start_agent_session, no autonomous override) no longer reaches
    "ended" - it rests WAITING/parked instead, so this will burn its
    full timeout_s and return a non-"ended" row for that case. Still
    correct for autonomous sessions (graphs, or an explicit
    autonomous=True), which always end on completion regardless of the
    flag. For a plain agent session, use :func:`wait_completed` instead.
    """
    iters = max(1, int(timeout_s / interval_s))
    last: dict = {}
    for _ in range(iters):
        resp = await client.get(f"/v1/sessions/{session_id}")
        if resp.status_code == 200:
            last = resp.json()
            if last.get("status") in _TERMINAL:
                return last
        await asyncio.sleep(interval_s)
    return last


async def wait_completed(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    timeout_s: float = 60.0,
    interval_s: float = 0.5,
) -> dict:
    """Poll until an interactive agent session's turn cleanly finishes, however it now surfaces.

    Never wait on ``status=="waiting"`` alone: the rest is TWO writes (dispatch stamps status=WAITING, then on_release
    bumps turn_no in a later update), so a status-only poll can stop inside the gap and read a stale session_state.

    A clean stop on a plain interactive (non-autonomous) agent session rests it WAITING (session_state="parked") instead
    of ending it; a genuine failure/internal error still reaches ENDED as before. Use this instead of
    :func:`wait_terminal` for a plain agent session, then read the row's status fields off the result.

    ``session_state="parked"`` is ALSO what a genuinely-yielding-tool park reads transiently. Require ``parked_status is
    None`` too.
    """
    iters = max(1, int(timeout_s / interval_s))
    last: dict = {}
    for _ in range(iters):
        resp = await client.get(f"/v1/sessions/{session_id}")
        if resp.status_code == 200:
            last = resp.json()
            if last.get("status") in _TERMINAL or (
                last.get("session_state") == "parked"
                and last.get("parked_status") is None
            ):
                return last
        await asyncio.sleep(interval_s)
    return last


#: What a message to a session is on its transcript: it opened a turn, or a running turn took it.
MESSAGE_KINDS = ("user_input", "steer")


async def wait_for_records(
    client: httpx.AsyncClient, session_id: str, kind: str | tuple[str, ...], parts: tuple[str, ...],
    *, at_least: int = 1, timeout_s: float = 90.0,
) -> list[str]:
    """Poll the transcript until ``at_least`` records of ``kind`` (or of one of them) hold every one of ``parts``; return
    their texts."""
    kinds = (kind,) if isinstance(kind, str) else kind
    deadline = asyncio.get_event_loop().time() + timeout_s
    found: list[str] = []
    while asyncio.get_event_loop().time() < deadline:
        response = await client.get(f"/v1/sessions/{session_id}/messages", params={"limit": 500})
        assert response.status_code == 200, response.text
        texts = [str((r.get("payload") or {}).get("text", "")) for r in response.json()["items"] if r.get("kind") in kinds]
        found = [text for text in texts if all(part in text for part in parts)]
        if len(found) >= at_least:
            return found
        await asyncio.sleep(0.5)
    raise AssertionError(f"session {session_id}: {len(found)} of {at_least} {kind!r} records hold {parts}")


async def wait_completed_approving(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    timeout_s: float = 60.0,
    interval_s: float = 0.5,
) -> tuple[dict, int]:
    """:func:`wait_completed`, approving every approval gate the session parks on meanwhile; returns the last row and
    how many gates it approved.

    A journey whose scripted agent makes a write whose approval policy is enabled parks on its gate before the write
    runs. A gate is approved through the respond route with its ``gate_id``; a respond that finds the gate already
    decided (404, or 409 for a gate replaced meanwhile) is not counted.

    A gate is answered once: the poller keeps the gates it answered (``tool_call_id`` with ``gate_id``: the provider id
    alone repeats across rounds, a gate id does not) and skips one served again.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    approvals = 0
    answered: set[tuple[str, str | None]] = set()
    last: dict = {}
    while loop.time() < deadline:
        pending = await client.get(f"/v1/sessions/{session_id}/tool_approval/pending")
        gate = pending.json() if pending.status_code == 200 else None
        key = (gate["tool_call_id"], gate.get("gate_id")) if gate else None
        if gate is not None and key not in answered:
            answered.add(key)
            resp = await client.post(
                f"/v1/sessions/{session_id}/tool_approval/respond",
                json={"tool_call_id": gate["tool_call_id"], "gate_id": gate.get("gate_id"), "decision": "approved"},
            )
            assert resp.status_code in (202, 404, 409), resp.text
            approvals += resp.status_code == 202
        else:
            resp = await client.get(f"/v1/sessions/{session_id}")
            if resp.status_code == 200:
                last = resp.json()
                if last.get("status") in _TERMINAL or (
                    last.get("session_state") == "parked"
                    and last.get("parked_status") is None
                ):
                    return last, approvals
        await asyncio.sleep(interval_s)
    return last, approvals


async def enable_gate(client: httpx.AsyncClient, toolset_id: str, tool_name: str):
    """Turn a tool's approval gate on; return an async restore.

    No tool is gated by default, so a test that needs the write to park, be refused over MCP, or an approval
    decided enables the gate itself: the tool's existing policy row, whatever its id and enabled state, is
    put on with a ``required`` gate, and if no row exists one is created at the default id. The resolver cache
    is invalidated either way. ``await restore()`` puts the previous row body back (or deletes the created
    row) and invalidates again.
    """
    from primer.bootstrap.seed import default_policy_id
    from primer.common.toolset_ids import toolset_id_spellings

    base = "/v1/tool_approval_policies"
    listed = await client.get(base, params={"limit": 200})
    assert listed.status_code == 200, listed.text
    matches = [
        row for row in listed.json().get("items", [])
        if row["tool_name"] == tool_name and row["toolset_id"] in toolset_id_spellings(toolset_id)
    ]
    matches.sort(key=lambda row: (row["toolset_id"] != toolset_id, row["id"]))
    if matches:
        previous = matches[0]
        put = await client.put(f"{base}/{previous['id']}", json={**previous, "enabled": True, "approval": {"type": "required"}})
        assert put.status_code == 200, put.text
        policy_id, created = previous["id"], False
    else:
        policy_id = default_policy_id(toolset_id, tool_name)
        post = await client.post(base, json={"id": policy_id, "toolset_id": toolset_id, "tool_name": tool_name,
                                             "enabled": True, "approval": {"type": "required"}})
        assert post.status_code in (200, 201), post.text
        previous, created = None, True
    assert (await client.post(base + "/invalidate")).status_code == 202

    async def restore() -> None:
        if created:
            await client.delete(f"{base}/{policy_id}")
        else:
            await client.put(f"{base}/{policy_id}", json=previous)
        await client.post(base + "/invalidate")

    return restore


async def wait_turn_advanced(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    min_turn_no: int = 0,
    timeout_s: float = 10.0,
    interval_s: float = 0.25,
) -> dict:
    """Poll until the session's ``turn_no`` exceeds ``min_turn_no``.

    ``turn_no`` is bumped by the claim engine's ``on_release`` hook, which
    commits in a transaction landing just AFTER the terminal-status write — so
    a freshly-completed session can momentarily read ``status=ended`` with
    ``turn_no`` not yet incremented. Use this (after :func:`wait_terminal`)
    when asserting a turn actually ran, to avoid a read-after-write race.
    Returns the latest row seen (caller asserts on it).
    """
    iters = max(1, int(timeout_s / interval_s))
    last: dict = {}
    for _ in range(iters):
        resp = await client.get(f"/v1/sessions/{session_id}")
        if resp.status_code == 200:
            last = resp.json()
            if last.get("turn_no", 0) > min_turn_no:
                return last
        await asyncio.sleep(interval_s)
    return last


async def wait_turn_end(client: httpx.AsyncClient, session_id: str, *, timeout_s: float = 10.0) -> dict:
    """The newest ``completed`` line of a session's turn log. The server writes it just after the session row says that
    the turn is over, so a single read after :func:`wait_completed` can miss it."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        resp = await client.get(f"/v1/sessions/{session_id}/turn_log", params={"limit": 1000})
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        completed = [row for row in items if row.get("kind") == "completed"]
        if completed:
            return completed[-1]
        assert loop.time() < deadline, f"no completed turn record: {items[-3:]}"
        await asyncio.sleep(0.2)
