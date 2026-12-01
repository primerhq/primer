"""AntigravityLLM end-to-end against the fake agy double (the antigravity plan, task 4).

One fresh ``agy`` child per model step; the stream tests run against the
double (``tests.llm.antigravity.fake_agy``), with the ``FAKE_AGY_*`` names
passed through the row's ``pass_env`` -- which also proves ``pass_env``
works, since the record pins the run. The ``FAKE_AGY_RECORD`` lines verify
the wire: the argv (agent, model, flags), the staging the run saw (the
bridge's ``mcp_config.json``, the step's ``agent.md`` and the tool gate)
and the one stdin line.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path

import pytest
from pydantic import BaseModel

from primer.llm.antigravity import AntigravityLLM
from primer.llm.antigravity.process import TEMP_PREFIX, build_step_hooks
from primer.model.chat import (
    Done,
    Message,
    TextDelta,
    TextPart,
    Tool,
    ToolCallDelta,
    ToolCallEnd,
    ToolCallStart,
    Usage,
)
from primer.model.except_ import (
    AuthenticationError,
    RateLimitError,
    TokenCounterUnavailable,
)
from primer.model.model_profile import ModelProfileConfig, ReasoningLevel
from primer.model.provider import AntigravityConfig, Limits, LLMProvider, LLMProviderType

from tests.llm.antigravity.fake_agy import fake_agy  # noqa: F401  (fixture)

PASS_ENV = [
    "FAKE_AGY_FIXTURE",
    "FAKE_AGY_FIXTURE_SEQ",
    "FAKE_AGY_RECORD",
    "FAKE_AGY_VERSION",
    "FAKE_AGY_LOGGED_IN",
    "FAKE_AGY_NOT_LOGGED_IN",
    "FAKE_AGY_MODELS",
]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _provider(binary: str, home: Path) -> LLMProvider:
    return LLMProvider(
        id="ag-test",
        provider=LLMProviderType.ANTIGRAVITY,
        config=AntigravityConfig(
            binary_path=binary,
            gemini_home=str(home / "aghome"),
            pass_env=PASS_ENV,
        ),
        limits=Limits(max_concurrency=2),
    )


def _records(record: Path) -> list[dict]:
    """The FAKE_AGY_RECORD lines (one per step run)."""
    if not record.is_file():
        return []
    return [
        json.loads(line)
        for line in record.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _user(text: str) -> Message:
    return Message(role="user", parts=[TextPart(text=text)])


def _no_leftovers() -> None:
    leftovers = [
        p for p in Path(tempfile.gettempdir()).iterdir()
        if p.name.startswith(f"{TEMP_PREFIX}-{os.getpid()}-")
    ]
    assert not leftovers, "the step leaves no staging directory behind"


async def test_stream_text_round(fake_agy: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    record = tmp_path / "record.jsonl"
    monkeypatch.setenv("FAKE_AGY_RECORD", str(record))
    llm = AntigravityLLM(_provider(fake_agy, tmp_path))
    events = [e async for e in llm.stream(model="gemini-4-neon-high", messages=[_user("hi")])]
    assert [type(e) for e in events] == [TextDelta, Usage, Done]
    assert events[0] == TextDelta(text="OK", index=0)
    assert (events[1].input_tokens, events[1].output_tokens) == (11, 7)
    assert events[2].stop_reason == "stop"
    # the wire the double saw
    recs = _records(record)
    assert len(recs) == 1, "one agy run per step"
    rec = recs[0]
    assert rec["argv"][1:3] == ["--agent", "primer-step"]
    assert rec["argv"][rec["argv"].index("--model") + 1] == "gemini-4-neon-high"
    for flag in (
        "--disable-slash-commands",
        "--dangerously-skip-permissions",
        "--input-format",
        "--output-format",
        "-p=",
    ):
        assert flag in rec["argv"], flag
    assert rec["user_line"] == {"event": "user", "message": {"content": "hi"}}
    assert "Do not call any tools in this turn" in rec["agent_markdown"], "no tools, no listing"
    assert rec["mcp_config"] == {"mcpServers": {}}, "no tools, no bridge"
    assert rec["hooks_json"] == build_step_hooks()
    _no_leftovers()


async def test_tool_call_turn_carries_the_bridge_and_the_tools(
    fake_agy: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fixture = tmp_path / "tools.jsonl"
    fixture.write_text(
        "\n".join([
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-fake-1",
                    "step_index": 1,
                    "step_type": "tool",
                    "state": "ACTIVE",
                    "usage": {"input_tokens": 30, "output_tokens": 12},
                    "tool_info": {
                        "name": "call_mcp_tool",
                        "parameters": {
                            "ServerName": "p",
                            "ToolName": "fs__read",
                            "Arguments": {"path": "x.txt"},
                        },
                    },
                },
            }),
            json.dumps({
                "event": "result",
                "result": {
                    "conversation_id": "conv-fake-1",
                    "status": "SUCCESS",
                    "finished_reason": "STOP",
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            }),
        ]) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FAKE_AGY_FIXTURE", str(fixture))
    record = tmp_path / "record.jsonl"
    monkeypatch.setenv("FAKE_AGY_RECORD", str(record))
    tools = [
        Tool(
            id="fs__read",
            description="Read a file.",
            toolset_id="fs",
            args_schema={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        ),
    ]
    llm = AntigravityLLM(_provider(fake_agy, tmp_path))
    events = [
        e async for e in llm.stream(
            model="gemini-4-neon-high", messages=[_user("read x")], tools=tools,
        )
    ]
    assert [type(e) for e in events] == [
        ToolCallStart, ToolCallDelta, ToolCallEnd, Usage, Done,
    ]
    assert events[0].name == "fs__read"
    assert events[2] == ToolCallEnd(id=events[0].id, name="fs__read", arguments={"path": "x.txt"}, index=0)
    assert (events[3].input_tokens, events[3].output_tokens) == (30, 12), "the zeroed result keeps the step usage"
    assert events[4].stop_reason == "tool_use", "a Primer tool call ends the step"
    # the bridge and the tool listing rode the staging
    rec = _records(record)[0]
    url = rec["mcp_config"]["mcpServers"]["p"]["url"]
    assert url.startswith("http://127.0.0.1:") and url.endswith("/mcp"), "the ToolBridge URL of the step"
    assert "<primer_tools>" in rec["agent_markdown"]
    assert "- fs__read: Read a file." in rec["agent_markdown"]
    assert "excludeDefaultComponents: true" in rec["agent_markdown"]
    assert "inheritMcp: true" in rec["agent_markdown"]
    # the child is gone with the step
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and _alive(rec["pid"]):
        await asyncio.sleep(0.05)
    assert not _alive(rec["pid"]), "the agy child must be dead after the step"
    _no_leftovers()


async def test_response_format_rides_the_json_schema_flag(
    fake_agy: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    class _Answer(BaseModel):
        text: str

    record = tmp_path / "record.jsonl"
    monkeypatch.setenv("FAKE_AGY_RECORD", str(record))
    llm = AntigravityLLM(_provider(fake_agy, tmp_path))
    events = [
        e async for e in llm.stream(
            model="gemini-4-neon-high", messages=[_user("hi")], response_format=_Answer,
        )
    ]
    assert isinstance(events[-1], Done)
    rec = _records(record)[0]
    assert rec["argv"][rec["argv"].index("--json-schema") + 1] == json.dumps(_Answer.model_json_schema())
    assert "Respond ONLY with raw valid JSON matching this schema" in rec["agent_markdown"]


async def test_response_format_dict_schema_rides_the_json_schema_flag(
    fake_agy: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}
    record = tmp_path / "record.jsonl"
    monkeypatch.setenv("FAKE_AGY_RECORD", str(record))
    llm = AntigravityLLM(_provider(fake_agy, tmp_path))
    events = [
        e async for e in llm.stream(
            model="gemini-4-neon-high", messages=[_user("hi")], response_format=schema,
        )
    ]
    assert isinstance(events[-1], Done)
    rec = _records(record)[0]
    assert rec["argv"][rec["argv"].index("--json-schema") + 1] == json.dumps(schema)


async def test_pre_event_failure_raises_the_typed_error(
    fake_agy: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A failing result before any event raises the CLASSIFIED exception (never a yielded Error)."""
    auth_fixture = tmp_path / "auth.jsonl"
    auth_fixture.write_text(
        json.dumps({
            "event": "result",
            "result": {
                "conversation_id": "conv-fake-1",
                "status": "ERROR",
                "error": "authentication required: not logged in",
                "finished_reason": "STOP",
            },
        }) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FAKE_AGY_FIXTURE", str(auth_fixture))
    llm = AntigravityLLM(_provider(fake_agy, tmp_path))
    with pytest.raises(AuthenticationError) as excinfo:
        [e async for e in llm.stream(model="gemini-4-neon-high", messages=[_user("hi")])]
    assert excinfo.value.code == "antigravity_not_authenticated"

    rate_fixture = tmp_path / "rate.jsonl"
    rate_fixture.write_text(
        json.dumps({
            "event": "result",
            "result": {
                "conversation_id": "conv-fake-1",
                "status": "ERROR",
                "error": "rate limit exceeded (429)",
                "finished_reason": "STOP",
            },
        }) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FAKE_AGY_FIXTURE", str(rate_fixture))
    with pytest.raises(RateLimitError) as excinfo:
        [e async for e in llm.stream(model="gemini-4-neon-high", messages=[_user("hi")])]
    assert excinfo.value.code == "antigravity_rate_limited"


async def test_count_tokens_is_unavailable(fake_agy: str, tmp_path: Path):
    llm = AntigravityLLM(_provider(fake_agy, tmp_path))
    with pytest.raises(TokenCounterUnavailable):
        await llm.count_tokens(model="gemini-4-neon-high", messages=[_user("hi")])


def test_profile_extended_maps_reasoning_to_effort(fake_agy: str, tmp_path: Path):
    llm = AntigravityLLM(_provider(fake_agy, tmp_path))
    assert llm.profile_extended(ModelProfileConfig(reasoning=ReasoningLevel.HIGH)) == {"effort": "high"}
    assert llm.profile_extended(ModelProfileConfig()) == {}
