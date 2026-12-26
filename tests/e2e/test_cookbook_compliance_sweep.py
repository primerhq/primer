"""An overnight compliance sweep: a scheduled trigger fires a graph that audits each service in a map fan-out.

The unreachable service's audit divides by zero, a tool error fails its node, and ``on_failure: collect`` keeps the
rest. The report renders the survivors and a FAILED marker. Audits are tool calls and only the scope lister is scripted.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests._support.mock_llm import Rule
from tests._support.runs import (
    make_graph,
    make_local_workspace,
    make_scripted_agent,
    wait_terminal,
)
from tests._support.smk import smk
from tests._support.e2e_sessions import dispatched_session_id as _dispatched_session_id

pytestmark = [pytest.mark.asyncio]


# Each service carries its audit expression. ``payments-legacy`` is unreachable: ``1 / 0`` errors, which fails its node.
_SERVICES = [
    {"name": "billing-api", "expr": "90 + 5"},
    {"name": "auth-svc", "expr": "80 + 8"},
    {"name": "payments-legacy", "expr": "1 / 0"},  # unreachable -> fails
    {"name": "search-svc", "expr": "70 + 9"},
]
_N = len(_SERVICES)
_FAIL_INDEX = 2  # payments-legacy


async def _create_scheduled_trigger(client, *, slug: str) -> dict:
    """A scheduled trigger far in the future, so only fire_now runs it."""
    r = await client.post(
        "/v1/triggers",
        json={
            "slug": slug,
            "name": f"E2E compliance sweep {slug}",
            "config": {
                "kind": "scheduled",
                "cron": "0 2 1 1 *",  # 02:00 on Jan 1 -- effectively never
                "timezone": "Asia/Dubai",
                "catchup": "none",
            },
            "enabled": True,
        },
    )
    assert r.status_code in (200, 201), r.text
    return r.json()


async def _create_graph_fresh_sub(
    client, *, trigger_id: str, graph_id: str, workspace_id: str, payload: str,
) -> dict:
    r = await client.post(
        f"/v1/triggers/{trigger_id}/subscriptions",
        json={
            "config": {
                "kind": "graph_fresh_session",
                "graph_id": graph_id,
                "workspace_id": workspace_id,
            },
            "payload_template": payload,
            "parallelism": "skip",
        },
    )
    assert r.status_code in (200, 201), r.text
    return r.json()


def _graph_state(tmp_path: Path, wid: str, sid: str) -> dict:
    p = tmp_path / wid / ".state" / "graphs" / sid / "state.json"
    assert p.exists(), f"graph state.json missing at {p} (the fired graph was stranded)"
    return json.loads(p.read_text(encoding="utf-8"))


def _session_report(tmp_path: Path, wid: str, sid: str) -> str:
    p = tmp_path / wid / ".state" / "sessions" / sid / "messages.jsonl"
    assert p.exists(), f"session transcript missing at {p}"
    return p.read_text(encoding="utf-8")


@smk("SMK-COOKBOOK-11")
async def test_nightly_sweep_collects_failing_branch(
    authed_client, mock_llm, unique_suffix, tmp_path,
):
    registry, base_url = mock_llm
    sfx = f"cmpl-{unique_suffix}"
    cleanup: list[str] = []
    try:
        # The scope lister is scripted to emit the services list verbatim.
        scope = await make_scripted_agent(
            authed_client, registry, base_url, suffix=sfx,
            scenario=f"scripted:{sfx}",
            system_prompt=["Emit the in-scope services as JSON."],
            rules=[Rule(emit_text=json.dumps({"services": _SERVICES}))],
        )

        response_format = {
            "type": "object",
            "required": ["services"],
            "properties": {
                "services": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["name", "expr"],
                        "properties": {
                            "name": {"type": "string"},
                            "expr": {"type": "string"},
                        },
                    },
                }
            },
        }
        nodes = [
            {"kind": "begin", "id": "begin"},
            {
                "kind": "agent", "id": "list_scope",
                "agent_id": scope["agent_id"],
                "input_template": "List the services to audit.",
                "response_format": response_format,
            },
            {
                "kind": "fan_out", "id": "fan",
                "specs": [{
                    "kind": "map",
                    "target_node_id": "audit",
                    "source_node_id": "list_scope",
                    "source_path": "services",
                    "on_failure": "collect",
                }],
            },
            {
                # One audit per service: each map target reads its own fanout_item.
                "kind": "tool_call", "id": "audit",
                "tool_id": "misc__calculate",
                "arguments_template": '{"expression": "{{ fanout_item.expr }}"}',
                "output_schema": {
                    "type": "object",
                    "required": ["expression", "result"],
                    "properties": {
                        "expression": {"type": "string"},
                        "result": {"type": "number"},
                    },
                },
            },
            {
                # Survivors render their score; the collected branch renders FAILED.
                "kind": "fan_in", "id": "report",
                "aggregate_template": (
                    "COMPLIANCE POSTURE REPORT\n"
                    "{% for r in nodes.audit %}"
                    "service #{{ loop.index0 }}: "
                    "{% if r.error %}FAILED ({{ r.ended_detail }})"
                    "{% else %}OK score={{ r.parsed.result }}{% endif %}\n"
                    "{% endfor %}"
                ),
            },
            {"kind": "end", "id": "end", "output_template": "{{ nodes.report.text }}"},
        ]
        edges = [
            {"kind": "static", "from_node": "begin", "to_node": "list_scope"},
            {"kind": "static", "from_node": "list_scope", "to_node": "fan"},
            {"kind": "static", "from_node": "audit", "to_node": "report"},
            {"kind": "static", "from_node": "report", "to_node": "end"},
        ]
        gid = await make_graph(
            authed_client, suffix=sfx, nodes=nodes, edges=edges,
            max_iterations=20,
        )

        wid = await make_local_workspace(authed_client, suffix=sfx, root=tmp_path)

        trigger = await _create_scheduled_trigger(
            authed_client, slug=f"e2e-cmpl-{unique_suffix}",
        )
        cleanup.append(f"/v1/triggers/{trigger['id']}")
        sub = await _create_graph_fresh_sub(
            authed_client, trigger_id=trigger["id"], graph_id=gid,
            workspace_id=wid, payload=json.dumps({"run": "nightly"}),
        )

        # Fire the trigger (stand in for the 02:00 cron).
        r = await authed_client.post(
            f"/v1/triggers/{trigger['id']}/fire_now", json={},
        )
        assert r.status_code == 200, r.text
        fire = r.json()
        assert not fire.get("skipped"), fire
        sid = _dispatched_session_id(fire)
        assert sid is not None, f"fire_now did not dispatch a graph session: {fire}"

        final = await wait_terminal(authed_client, sid, timeout_s=120)

        # The graph ran to completed although a branch failed, and left a transcript.
        assert final.get("status") == "ended", final
        assert final.get("ended_reason") == "completed", (
            f"the fired graph did not complete (collect should keep it alive "
            f"despite the failing branch): {final}"
        )
        assert (final.get("metadata") or {}).get("subscription_id") == sub["id"], (
            f"dispatched session not tagged with the subscription id: {final}"
        )

        state = _graph_state(tmp_path, wid, sid)
        assert state["ended_reason"] == "completed", state
        node_states = state["node_states"]

        audit_states = {
            k: v for k, v in node_states.items() if k.startswith("audit[")
        }
        assert len(audit_states) == _N, (
            f"map should produce {_N} audit instances, got "
            f"{sorted(audit_states)}"
        )
        assert set(audit_states) == {f"audit[{i}]" for i in range(_N)}, (
            f"map instance ids not contiguous 0..{_N - 1}: {sorted(audit_states)}"
        )

        failed = {k for k, v in audit_states.items() if v.get("status") == "failed"}
        ended = {k for k, v in audit_states.items() if v.get("status") == "ended"}
        assert failed == {f"audit[{_FAIL_INDEX}]"}, (
            f"exactly the unreachable branch should be collected as failed; "
            f"failed={sorted(failed)}"
        )
        assert len(ended) == _N - 1, (
            f"the {_N - 1} reachable branches should survive; "
            f"ended={sorted(ended)}"
        )

        report = _session_report(tmp_path, wid, sid)
        assert "COMPLIANCE POSTURE REPORT" in report, report
        assert f"service #{_FAIL_INDEX}: FAILED (tool_execution_failed)" in report, (
            f"the collected branch was not rendered as FAILED in the fan_in "
            f"report: {report!r}"
        )
        assert report.count("OK score=") == _N - 1, (
            f"expected {_N - 1} surviving OK lines in the fan_in report: "
            f"{report!r}"
        )

        # The only assistant content is the rendered report, not a model turn.
        assert '"kind": "assistant_token"' in report or "assistant_token" in report, (
            f"the graph's final assistant output was not committed to the "
            f"transcript: {report!r}"
        )
    finally:
        for url in reversed(cleanup):
            await authed_client.delete(url)
