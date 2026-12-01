"""Gated integration smoke for the antigravity adapter (the antigravity plan).

Skipped unless ``PRIMER_TEST_ANTIGRAVITY=1``: enabling it spends the
operator's REAL Antigravity plan (one status/discovery probe and two short
calls on the ``agy`` CLI logged in on this host), so it is only ever
CONFIRMED TO SKIP -- never run with the variable set. The model comes from
``PRIMER_TEST_ANTIGRAVITY_MODEL`` (default ``gemini-3.8-flash-low``, a model
the ``agy models`` table names).
"""

from __future__ import annotations

import os
from typing import cast

import pytest

from primer.llm.antigravity import AntigravityLLM
from primer.llm.antigravity.status import discover_models, runtime_status
from primer.model.chat import (
    Done,
    Message,
    StreamEvent,
    TextDelta,
    TextPart,
    Tool,
    ToolCallEnd,
    ToolCallStart,
    Usage,
)
from primer.model.provider import (
    AntigravityConfig,
    Limits,
    LLMProvider,
    LLMProviderType,
)

MODEL = os.environ.get("PRIMER_TEST_ANTIGRAVITY_MODEL", "gemini-3.8-flash-low")

pytestmark = pytest.mark.skipif(
    os.environ.get("PRIMER_TEST_ANTIGRAVITY") != "1",
    reason="PRIMER_TEST_ANTIGRAVITY not set (the smoke spends the operator's real Antigravity plan)",
)


def _provider() -> LLMProvider:
    return LLMProvider(
        id="ag-smoke",
        provider=LLMProviderType.ANTIGRAVITY,
        config=AntigravityConfig(binary_path="agy"),
        limits=Limits(max_concurrency=1),
    )


async def test_real_antigravity_runtime_status_and_discovery() -> None:
    st = await runtime_status("agy")
    assert st.installed, f"agy CLI not found on {st.host}"
    assert st.version is not None and st.meets_minimum, (
        f"agy {st.version} on {st.host} is below the minimum"
    )
    assert st.logged_in, f"agy CLI not logged in on {st.host}"
    models, st = await discover_models("agy")
    assert st.installed and st.logged_in, st
    assert models, f"agy model discovery returned no models on {st.host}"
    assert all(isinstance(m.get("name"), str) and m["name"] for m in models), models
    # The CLI reports ids without context lengths: no invented window.
    assert all("context_length" not in m for m in models), models


async def test_real_antigravity_streaming_text() -> None:
    llm = AntigravityLLM(_provider())
    events: list[StreamEvent] = []
    async for event in llm.stream(
        model=MODEL,
        messages=[
            Message(role="user", parts=[TextPart(text="Reply with exactly: OK")])
        ],
    ):
        events.append(cast(StreamEvent, event))
    text = "".join(e.text for e in events if isinstance(e, TextDelta))
    assert "OK" in text, f"no TextDelta carrying 'OK' in: {events!r}"
    assert any(isinstance(e, Usage) for e in events), f"no Usage in: {events!r}"
    assert isinstance(events[-1], Done), f"the stream did not end with Done: {events!r}"


async def test_real_antigravity_single_step_tool_call() -> None:
    llm = AntigravityLLM(_provider())
    tool = Tool(
        id="probe__add",
        toolset_id="probe",
        description="Add two integers and reply with the sum.",
        args_schema={
            "type": "object",
            "properties": {
                "a": {"type": "integer"},
                "b": {"type": "integer"},
            },
            "required": ["a", "b"],
        },
    )
    events: list[StreamEvent] = []
    async for event in llm.stream(
        model=MODEL,
        messages=[
            Message(
                role="user",
                parts=[TextPart(text="Use the probe__add tool to compute 2 + 3.")],
            )
        ],
        tools=[tool],
        tool_choice="required",
    ):
        events.append(cast(StreamEvent, event))
    starts = [e for e in events if isinstance(e, ToolCallStart)]
    ends = [e for e in events if isinstance(e, ToolCallEnd)]
    assert len(starts) == 1 and len(ends) == 1, (
        f"expected exactly one tool call, got: {events!r}"
    )
    start, end = starts[0], ends[0]
    assert start.name == "probe__add", start
    assert start.id == end.id, (start, end)
    assert isinstance(end.arguments, dict) and {"a", "b"} <= set(end.arguments), end
    assert all(isinstance(end.arguments[key], int) for key in ("a", "b")), end
    assert any(isinstance(e, Usage) for e in events), f"no Usage in: {events!r}"
    assert isinstance(events[-1], Done), f"the stream did not end with Done: {events!r}"
    assert events[-1].stop_reason == "tool_use", events[-1]
