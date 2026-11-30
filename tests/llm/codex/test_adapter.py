"""CodexLLM end-to-end against the fake codex double (the codex plan, task 5).

One fresh ``codex app-server`` child per model step; the stream tests run
against the double (``tests.llm.codex.fake_codex``), with the ``FAKE_CODEX_*``
names passed through the row's ``pass_env`` -- which also proves ``pass_env``
works, since the record pins the run. The ``FAKE_CODEX_RECORD`` lines verify
the wire: the thread start (base instructions, dynamic tools), the inject
items and the turn start (input, effort, output schema).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from pathlib import Path

import pytest
from pydantic import BaseModel

from primer.llm.codex import CodexLLM
from primer.llm.codex.process import TEMP_PREFIX
from primer.model.chat import (
    Done,
    Message,
    TextDelta,
    TextPart,
    Tool,
    ToolCallDelta,
    ToolCallEnd,
    ToolCallPart,
    ToolCallStart,
    ToolResultPart,
    Usage,
)
from primer.model.except_ import TokenCounterUnavailable
from primer.model.provider import CodexConfig, Limits, LLMProvider, LLMProviderType

from tests.llm.codex.fake_codex import fake_codex  # noqa: F401  (fixture)

PASS_ENV = [
    "FAKE_CODEX_FIXTURE",
    "FAKE_CODEX_FIXTURE_SEQ",
    "FAKE_CODEX_RECORD",
    "FAKE_CODEX_VERSION",
    "FAKE_CODEX_LOGGED_IN",
]

#: The models_cache.json every test home pre-seeds (a cold home would make the
#: adapter run its one discovery probe first; pre-seeding keeps the record to
#: exactly one line per step).
_CATALOG = {
    "models": [
        {"slug": "gpt-6.2-sol", "context_window": 500000,
         "tool_mode": "code_mode_only", "base_instructions": "Built-in Codex prompt"},
        {"slug": "gpt-6.2-astra", "context_window": 272000,
         "tool_mode": "code_mode_only", "base_instructions": "Built-in Codex prompt"},
    ],
}


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "cxhome"
    home.mkdir()
    (home / "models_cache.json").write_text(json.dumps(_CATALOG), encoding="utf-8")
    return home


def _provider(binary: str, home: Path) -> LLMProvider:
    return LLMProvider(
        id="cx-test",
        provider=LLMProviderType.CODEX,
        config=CodexConfig(
            binary_path=binary, codex_home=str(home), pass_env=PASS_ENV,
        ),
        limits=Limits(max_concurrency=2),
    )


def _records(record: Path) -> list[dict]:
    """The FAKE_CODEX_RECORD lines (one per app-server run with a turn/start)."""
    if not record.is_file():
        return []
    return [
        json.loads(line)
        for line in record.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _user(text: str) -> Message:
    return Message(role="user", parts=[TextPart(text=text)])


def _dropped_keys(caplog: pytest.LogCaptureFixture, provider_id: str) -> set[str]:
    """The extended keys warn_dropped named for one provider (its message names them)."""
    keys: set[str] = set()
    for record in caplog.records:
        if record.levelno != logging.WARNING:
            continue
        message = record.getMessage()
        if provider_id not in message or not message.startswith("dropping extended key "):
            continue
        keys.add(message[len("dropping extended key "):].split(" for provider ", 1)[0])
    return keys


async def test_stream_text_round(fake_codex: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = _home(tmp_path)
    record = tmp_path / "record.jsonl"
    monkeypatch.setenv("FAKE_CODEX_RECORD", str(record))
    llm = CodexLLM(_provider(fake_codex, home))
    events = [e async for e in llm.stream(model="gpt-6.2-sol", messages=[_user("hi")])]
    assert [type(e) for e in events] == [TextDelta, Usage, Done]
    assert events[0] == TextDelta(text="OK", index=0)
    assert (events[1].input_tokens, events[1].output_tokens) == (11, 7)
    assert events[2].stop_reason == "stop"
    # the wire the double saw
    recs = _records(record)
    assert len(recs) == 1, "one app-server run per step (the home was pre-seeded, no probe)"
    rec = recs[0]
    assert rec["argv"][1] == "app-server"
    assert "--listen" in rec["argv"] and rec["argv"][rec["argv"].index("--listen") + 1] == "stdio://"
    assert "--disable" in rec["argv"] and "shell_tool" in rec["argv"]
    assert rec["thread_start"]["model"] == "gpt-6.2-sol"
    assert rec["thread_start"]["baseInstructions"] == ""
    assert rec["thread_start"]["sandbox"] == "read-only"
    assert rec["thread_start"]["dynamicTools"] == []
    assert rec["inject_items"] is None
    assert rec["turn_start"]["threadId"] == "thr-fake-1"
    assert rec["turn_start"]["input"] == [{"type": "text", "text": "hi"}]
    # the staging the run saw: the sanitized catalog plus the staged home files
    assert "config.toml" in rec["codex_home_files"]
    assert "models_cache.json" in rec["codex_home_files"]
    assert "skills/.system/.codex-system-skills.marker" in rec["codex_home_files"]
    catalog = rec["catalog_json"]
    assert catalog["models"][0]["tool_mode"] == "direct"
    assert catalog["models"][0]["base_instructions"] == ""
    assert catalog["models"][0]["supports_parallel_tool_calls"] is True
    # and the staging dir is gone with the step
    leftovers = [
        p for p in Path(tempfile.gettempdir()).iterdir()
        if p.name.startswith(f"{TEMP_PREFIX}-{os.getpid()}-")
    ]
    assert not leftovers


async def test_parallel_tool_calls_kill_the_child_cleanly(
    fake_codex: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = _home(tmp_path)
    fixture = tmp_path / "tools.jsonl"
    fixture.write_text(
        "\n".join([
            json.dumps({
                "jsonrpc": "2.0", "id": 100, "method": "item/tool/call",
                "params": {"tool": "fs__read", "callId": "call-1", "arguments": {"path": "a.txt"}},
            }),
            json.dumps({
                "jsonrpc": "2.0", "id": 101, "method": "item/tool/call",
                "params": {"tool": "fs__write", "callId": "call-2", "arguments": {"path": "b.txt", "body": "x"}},
            }),
            json.dumps({
                "method": "rawResponse/completed",
                "params": {"usage": {"input_tokens": 30, "output_tokens": 12}},
            }),
        ]) + "\n",
        encoding="utf-8",
    )
    record = tmp_path / "record.jsonl"
    monkeypatch.setenv("FAKE_CODEX_FIXTURE", str(fixture))
    monkeypatch.setenv("FAKE_CODEX_RECORD", str(record))
    tools = [
        Tool(
            id="fs__read", description="Read a file.", toolset_id="fs",
            args_schema={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        ),
        Tool(
            id="fs__write", description="Write a file.", toolset_id="fs",
            args_schema={
                "type": "object",
                "properties": {"path": {"type": "string"}, "body": {"type": "string"}},
                "required": ["path", "body"],
            },
        ),
    ]
    llm = CodexLLM(_provider(fake_codex, home))
    events = [
        e async for e in llm.stream(
            model="gpt-6.2-sol", messages=[_user("read a and write b")], tools=tools,
        )
    ]
    assert [type(e) for e in events] == [
        ToolCallStart, ToolCallDelta, ToolCallEnd,
        ToolCallStart, ToolCallDelta, ToolCallEnd,
        Usage, Done,
    ]
    assert events[0].id == "call-1" and events[0].name == "fs__read"
    assert events[2] == ToolCallEnd(id="call-1", name="fs__read", arguments={"path": "a.txt"}, index=0)
    assert events[3].id == "call-2" and events[3].name == "fs__write"
    assert events[5].arguments == {"path": "b.txt", "body": "x"}
    assert (events[6].input_tokens, events[6].output_tokens) == (30, 12)
    assert events[7].stop_reason == "tool_use", "a Primer tool call ends the step"
    # the dynamic tools rode on the thread under their aliases
    rec = _records(record)[0]
    assert [t["name"] for t in rec["thread_start"]["dynamicTools"]] == ["fs__read", "fs__write"]
    # the child is gone: the group kill is the answer to the held tool requests
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and _alive(rec["pid"]):
        await asyncio.sleep(0.05)
    assert not _alive(rec["pid"]), "the app-server child must be dead after the tool round"
    leftovers = [
        p for p in Path(tempfile.gettempdir()).iterdir()
        if p.name.startswith(f"{TEMP_PREFIX}-{os.getpid()}-")
    ]
    assert not leftovers, "the step leaves no staging directory behind"


async def test_multi_turn_history_rides_the_inject_items(
    fake_codex: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = _home(tmp_path)
    record = tmp_path / "record.jsonl"
    monkeypatch.setenv("FAKE_CODEX_RECORD", str(record))
    llm = CodexLLM(_provider(fake_codex, home))
    events = [
        e
        async for e in llm.stream(
            model="gpt-6.2-sol",
            messages=[
                Message(role="system", parts=[TextPart(text="be terse")]),
                _user("first"),
                Message(role="assistant", parts=[
                    TextPart(text="checking"),
                    ToolCallPart(id="c1", name="fs__read", arguments={"path": "x"}),
                ]),
                Message(role="tool", parts=[ToolResultPart(id="c1", output="x contents")]),
                _user("second"),
            ],
        )
    ]
    assert isinstance(events[-1], Done)
    rec = _records(record)[0]
    assert rec["thread_start"]["baseInstructions"] == "be terse"
    assert rec["turn_start"]["input"] == [{"type": "text", "text": "second"}]
    assert rec["inject_items"] == [
        {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "first"}]},
        {"type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "checking"}]},
        {"type": "function_call", "call_id": "c1", "name": "fs__read",
         "arguments": "{\"path\": \"x\"}"},
        {"type": "function_call_output", "call_id": "c1", "output": "x contents"},
    ]


async def test_response_format_rides_the_output_schema(
    fake_codex: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    class _Answer(BaseModel):
        text: str

    home = _home(tmp_path)
    record = tmp_path / "record.jsonl"
    monkeypatch.setenv("FAKE_CODEX_RECORD", str(record))
    llm = CodexLLM(_provider(fake_codex, home))
    events = [
        e async for e in llm.stream(
            model="gpt-6.2-sol", messages=[_user("hi")], response_format=_Answer,
        )
    ]
    assert isinstance(events[-1], Done)
    rec = _records(record)[0]
    assert rec["turn_start"]["outputSchema"] == _Answer.model_json_schema()
    # no extended knobs were sent
    assert "effort" not in rec["turn_start"]
    assert "summary" not in rec["turn_start"]


async def test_extended_effort_and_summary_ride_the_turn(
    fake_codex: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = _home(tmp_path)
    record = tmp_path / "record.jsonl"
    monkeypatch.setenv("FAKE_CODEX_RECORD", str(record))
    llm = CodexLLM(_provider(fake_codex, home))
    events = [
        e
        async for e in llm.stream(
            model="gpt-6.2-sol", messages=[_user("hi")],
            extended={"effort": "high", "summary": "detailed"},
        )
    ]
    assert isinstance(events[-1], Done)
    rec = _records(record)[0]
    assert rec["turn_start"]["effort"] == "high"
    assert rec["turn_start"]["summary"] == "detailed"


async def test_codex_warns_on_unknown_extended_key(
    fake_codex: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.WARNING)
    home = _home(tmp_path)
    record = tmp_path / "record.jsonl"
    monkeypatch.setenv("FAKE_CODEX_RECORD", str(record))
    llm = CodexLLM(_provider(fake_codex, home))
    events = [
        e
        async for e in llm.stream(
            model="gpt-6.2-sol", messages=[_user("hi")],
            extended={"effort": "high", "frobnicate": 1},
        )
    ]
    assert isinstance(events[-1], Done)
    assert _dropped_keys(caplog, "cx-test") == {"frobnicate"}
    rec = _records(record)[0]
    assert rec["turn_start"]["effort"] == "high", "the known key still rides the wire"


async def test_count_tokens_is_unavailable(fake_codex: str, tmp_path: Path):
    llm = CodexLLM(_provider(fake_codex, _home(tmp_path)))
    with pytest.raises(TokenCounterUnavailable):
        await llm.count_tokens(model="gpt-6.2-sol", messages=[_user("hi")])
