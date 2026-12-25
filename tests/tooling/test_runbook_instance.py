"""The runbook harness checks that could let a journey pass falsely: nothing else would show them weakened."""

from __future__ import annotations

import contextlib
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from primer.model.chat import Message, ToolResultPart
from primer.model.workspace_session import SessionMessageRecord
from tests._support.runbook_instance import Instance, Mcp, Person, read_run


def _event(kind: str, node_id: str | None = None, **payload) -> dict:
    return SessionMessageRecord(
        seq=1, kind=kind, payload=payload, node_id=node_id, created_at=datetime(2026, 1, 1, tzinfo=UTC),
    ).model_dump(mode="json")


def _result(call_id: str, *, error: bool) -> dict:
    return Message(role="tool", parts=[ToolResultPart(id=call_id, output="{}", error=error)]).model_dump(mode="json")


REPLY = [_event("assistant_token", text='RESULT:{"ok": true}'), _event("done", stop_reason="stop")]


def test_a_finished_run_reads_the_parents_answer_and_not_a_childs():
    child = _event("assistant_token", node_id="answer", text="child", delegated=True)
    assert read_run([child, *REPLY]).reply() == {"ok": True}


@pytest.mark.parametrize(("items", "refused_call"), [
    pytest.param([*REPLY, _event("error", message="x", delegated=True)], None, id="a child run's error"),
    pytest.param([*REPLY, _event("cancelled", node_id="answer")], None, id="a graph node's cancel"),
    pytest.param([*REPLY, _result("c", error=True)], None, id="a failed result nobody expected"),
    pytest.param([*REPLY, _event("tool_result", error=True)], None, id="a failed event nobody expected"),
    pytest.param([*REPLY, _result("c", error=False)], "c", id="a refusal that did not refuse"),
    pytest.param([*REPLY, _result("x", error=True), _event("tool_result", error=True)], "c", id="another call refused"),
    pytest.param([REPLY[0], _event("done", stop_reason="tool_use")], None, id="no closing done"),
    pytest.param([REPLY[0], _event("done", stop_reason="stop", delegated=True)], None, id="only a child finished"),
])
def test_the_transcript_reader_does_not_hide(items, refused_call):
    with pytest.raises(AssertionError):
        read_run(items, refused_call=refused_call)


CARD = {
    "tool_name": "create", "approval_type": "required", "policy_id": "p", "arguments": {"slug": "a"},
    "gate_id": "g", "tool_call_id": "t",
}


@pytest.mark.parametrize(("change", "state_now", "refused_because"), [
    pytest.param({}, "same", None, id="the exact card"),
    pytest.param({"tool_name": "delete"}, "same", AssertionError, id="another operation"),
    pytest.param({"arguments": {"slug": "b"}}, "same", AssertionError, id="other arguments"),
    pytest.param({"policy_id": "q"}, "same", AssertionError, id="another policy"),
    pytest.param({"approval_type": "policy"}, "same", AssertionError, id="not a required approval"),
    pytest.param({"gate_id": "used"}, "same", AssertionError, id="a gate seen before"),
    pytest.param({}, "changed", AssertionError, id="an effect before the approval"),
])
async def test_an_approval_is_only_given_to_the_exact_pending_card(change, state_now, refused_because):
    decisions = []

    def serve(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={**CARD, **change})
        decisions.append(json.loads(request.content))
        return httpx.Response(202, json={"status": "accepted"})

    async def state():
        return state_now

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve), base_url="http://runbook") as admin:
        server = Instance("http://runbook", Path("."), admin, "admin", (None, ""), None)
        server._gate_ids.add("used")
        decide = server._decide(
            Person("user", "w", admin), "s", "label", "trigger__create", {"slug": "a"}, "p", "approved", "same", state,
        )
        with pytest.raises(refused_because) if refused_because else contextlib.nullcontext():
            await decide
    assert len(decisions) == (0 if refused_because else 1)


@pytest.mark.parametrize(("envelope", "expected_error"), [
    pytest.param({"ok": True, "output": "{}"}, "tool_failed", id="allowed where a refusal was expected"),
    pytest.param({"ok": False, "error": {"code": "other", "message": ""}}, "tool_failed", id="another refusal"),
    pytest.param({"ok": False, "error": {"code": "tool_failed", "message": ""}}, None, id="refused, success expected"),
])
async def test_the_mcp_caller_does_not_mistake_one_answer_for_another(envelope, expected_error):
    async def call_tool(name, arguments):
        return SimpleNamespace(is_error=not envelope["ok"], content=[SimpleNamespace(text=json.dumps(envelope))])

    with pytest.raises(AssertionError):
        await Mcp(SimpleNamespace(call_tool=call_tool))("system__x", {}, error=expected_error)
