"""Every yielding tool answers a cancel the same way.

The stop-waiting contract: when the operator cancels a parked yield,
the resume hook of every yielding tool returns an ok tool result whose
JSON output carries two stable keys:

    {"cancelled": true, "cancel_reason": <reason>}

plus whatever tool-specific context the tool already reported. An
agent that resumes after a cancel must be able to rely on those two
keys whatever the tool it parked in, so this test pins the contract
once, for every registered hook. A timeout is a different payload
(``YieldTimeout``) with a different result; it is not pinned here.
"""

from __future__ import annotations

import inspect
import json
from datetime import datetime, timezone

import pytest

# Importing a toolset module registers its resume hook at import time; the
# test asserts through the registry, so every module under test must be
# imported for its hook to exist here.
import primer.agent.external_tools
import primer.toolset.canvas
import primer.toolset.events_wait
import primer.toolset.mcp
import primer.toolset.misc
import primer.toolset.system
import primer.toolset.trigger
import primer.toolset.workspaces
from primer.model.chat import ToolCallResult
from primer.model.providers.toolset import PythonConfig
from primer.model.yield_ import YieldCancelled
from primer.toolset.python_runner.provider import (
    PythonToolsetProvider,
    scoped_tool_name,
)
from primer.toolset.python_runner.runners import LocalHardenedRunner
from primer.worker.yield_resume_registry import ResumeContext, get_resume_hook

REASON = "r"

# The built-in hooks are looked up under the name the worker's resume
# path resolves, so this test also pins that each tool registered its
# hook under the right key.
BUILTIN_CASES = [
    pytest.param("wait_for_event", id="wait_for_event"),
    pytest.param("sleep", id="sleep"),
    pytest.param("watch_files", id="watch_files"),
    pytest.param("subscribe_to_trigger", id="subscribe_to_trigger"),
    pytest.param("subscribe_to_channel_event", id="subscribe_to_channel_event"),
    pytest.param("canvas_wait", id="canvas_wait"),
    pytest.param("__mcp_task__", id="mcp_task"),
    pytest.param("_external", id="client_tool"),
    pytest.param("ask_user", id="ask_user"),
]


def _cancelled() -> YieldCancelled:
    return YieldCancelled(
        reason=REASON,
        cancelled_at=datetime.now(timezone.utc),
        elapsed_seconds=1.5,
    )


def _assert_contract(result: ToolCallResult) -> dict:
    """The stop-waiting contract: an ok result naming the cancel reason."""
    assert result.is_error is False, (
        f"the cancel came back as an error: {result.output!r}"
    )
    out = json.loads(result.output)
    assert isinstance(out, dict), f"the result is not a JSON object: {out!r}"
    assert out.get("cancelled") is True, (
        f"the result does not say the wait was cancelled: {out!r}"
    )
    assert out.get("cancel_reason") == REASON, (
        f"the result does not carry the operator's reason under cancel_reason: {out!r}"
    )
    return out


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", BUILTIN_CASES)
async def test_every_builtin_hook_answers_a_cancel(tool_name: str) -> None:
    hook = get_resume_hook(tool_name)
    rctx = ResumeContext(tool_name=tool_name, tool_call_id="call_0")
    result = hook({}, _cancelled(), rctx)
    if inspect.isawaitable(result):
        result = await result
    _assert_contract(result)


# The python-toolset hook relays the payload to the tool's ``@resumes``
# companion; the contract holds for a companion that answers the cancel
# in the contract shape (the payload crosses as
# ``{"kind": "YieldCancelled", "reason": ...}``).
PY_SRC = '''
@primer_tool()
def hold(question: str, ctx) -> str:
    """Hold the turn until the parked event decides.

    Use when a later event decides what the held call returns.

    Args:
        question: What the held call is about.
    """
    return ask_user(question)


@resumes(hold)
def _hold_resume(payload: dict, meta: dict) -> dict:
    """Answer the held call.

    Use when the park it parked for resolves.

    Args:
        payload: The response payload.
        meta: The resume metadata.
    """
    if payload.get("kind") == "YieldCancelled":
        return {"cancelled": True, "cancel_reason": payload.get("reason")}
    return {"value": payload}
'''

TOOLSET_ID = "ts-ycc"


@pytest.mark.asyncio
async def test_a_python_toolset_hook_answers_a_cancel() -> None:
    provider = PythonToolsetProvider(
        toolset_id=TOOLSET_ID,
        config=PythonConfig(source=PY_SRC, source_version=1),
        runner=LocalHardenedRunner(),
    )

    async def resolve(toolset_id: str):
        assert toolset_id == TOOLSET_ID
        return provider

    hook = get_resume_hook(scoped_tool_name(TOOLSET_ID, "hold"))
    rctx = ResumeContext(
        tool_name=scoped_tool_name(TOOLSET_ID, "hold"),
        tool_call_id="call_0",
        resolve_provider=resolve,
    )
    meta = {
        "toolset_id": TOOLSET_ID,
        "tool_id": "hold",
        "source_version": 1,
        "tool_meta": {},
    }
    result = hook(meta, _cancelled(), rctx)
    if inspect.isawaitable(result):
        result = await result
    _assert_contract(result)
