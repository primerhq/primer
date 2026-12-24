"""The keys a wait parks on. Outside a tool job they are what they always were; inside one they carry the job's scope."""

from __future__ import annotations

from primer.canvas.wait import canvas_wait_event_key
from primer.model.yield_ import ToolContext, gate_scoped, scoped_event_key, timer_event_key, wait_key
from primer.toolset.python_runner.yielding import to_yielded


def _ctx() -> ToolContext:
    return ToolContext(session_id="s-1", tool_call_id="call_0", workspace_id="ws-1")


def _keys(node_id: str | None) -> list[str]:
    ctx = _ctx()
    return [
        wait_key("tool_approval", "s-1", node_id, "call_0"),
        wait_key("ask_user", "s-1", node_id, "call_0"),
        scoped_event_key("watch", ctx, node_id),
        scoped_event_key("evwait", ctx, node_id),
        timer_event_key(ctx, node_id),
        canvas_wait_event_key(ctx, node_id),
        to_yielded({"kind": "ask_user"}, tool_name="t", ctx=ctx, source_version=1).event_key,
    ]


def test_outside_a_job_every_key_is_what_it_always_was():
    assert _keys(None) == [
        "tool_approval:s-1:call_0",
        "ask_user:s-1:call_0",
        "watch:s-1:call_0",
        "evwait:s-1:call_0",
        "timer:s-1:call_0",
        "canvaswait:s-1:call_0",
        "ask_user:s-1:call_0",
    ]
    assert wait_key("tool_approval", "s-1", "worker[0]", "call_0") == "tool_approval:s-1:worker[0]:call_0"
    assert timer_event_key(ToolContext(tool_call_id="call_0", session_id=None, workspace_id=None), None) == "timer:call_0"


def test_inside_a_job_the_key_carries_the_job_scope_and_still_ends_with_the_call_id():
    with gate_scoped("x:tool:0:1:abcd1234"):
        keys = _keys(None)
        in_a_node = wait_key("tool_approval", "s-1", "worker[0]", "call_0")

    assert keys == [
        "tool_approval:s-1:x:tool:0:1:abcd1234:call_0",
        "ask_user:s-1:x:tool:0:1:abcd1234:call_0",
        "watch:s-1:x:tool:0:1:abcd1234:call_0",
        "evwait:s-1:x:tool:0:1:abcd1234:call_0",
        "timer:s-1:x:tool:0:1:abcd1234:call_0",
        "canvaswait:s-1:x:tool:0:1:abcd1234:call_0",
        "ask_user:s-1:x:tool:0:1:abcd1234:call_0",
    ]
    assert in_a_node == "tool_approval:s-1:x:tool:0:1:abcd1234:worker[0]:call_0"
    assert timer_event_key(_ctx(), None) == "timer:s-1:call_0", "the scope ends with the job"
