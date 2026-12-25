"""What differs between the subprocess-CLI providers: each one's CLI double, its fixtures and the wire it records.

The server's environment is frozen at bring-up, so each vendor's ``env`` must be exported before it starts (the e2e
workflow does); the double reads the fixture paths from there.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tests.llm.antigravity.fake_agy import write_fake_agy_wrapper
from tests.llm.claude_code.fake_claude import write_fake_wrapper
from tests.llm.codex.fake_codex import write_fake_codex_wrapper

# The workspace ``write`` tool a session composes, under its scoped id; the adapters pass it through as the alias.
TOOL = "workspace__write"
PROBE_PATH = "probe.txt"
PROBE_CONTENT = "hello from the probe"
PROBE_ARGS = {"path": PROBE_PATH, "content": PROBE_CONTENT}
INSTRUCTION = f"Create a file at the path '{PROBE_PATH}' with the content '{PROBE_CONTENT}'. Use the write tool."
PROBE_MARK = "You are a test probe agent"
SYSTEM_PROMPT = f"{PROBE_MARK}. When asked to create a file, use the write tool with exactly that path and content."
ANSWER = "Done. Wrote probe.txt with the requested content."

_SCRATCH = Path(__file__).resolve().parents[1] / ".e2e"  # gitignored
_CLAUDE_RECORDING = Path(__file__).resolve().parents[1] / "llm" / "fixtures" / "claude_code" / "parallel_tools.ndjson"


async def _poll(read: Callable[[], Any], done: Callable[[Any], bool], *, timeout_s: float = 60.0) -> Any:
    """Re-read the double's record until ``done``; a half-written file is read again."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    value = None
    while True:
        try:
            value = read()
        except ValueError:
            pass
        if value is not None and done(value):
            return value
        assert loop.time() < deadline, f"the CLI double never recorded it; last: {value}"
        await asyncio.sleep(0.5)


def _jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _write_jsonl(path: Path, objects: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(o, ensure_ascii=False) for o in objects) + "\n", encoding="utf-8")


class _Vendor:
    slug: str
    provider: str
    model: str
    context_length: int
    call_id: str
    env_prefix: str
    suffix = "jsonl"
    record_name = "record.jsonl"

    def __init__(self) -> None:
        folder = _SCRATCH / self.provider
        self.step_one = folder / f"step1.{self.suffix}"
        self.step_two = folder / f"step2.{self.suffix}"
        self.record = folder / self.record_name
        self.env = {
            f"{self.env_prefix}_FIXTURE_SEQ": f"{self.step_one},{self.step_two}",
            f"{self.env_prefix}_RECORD": str(self.record),
        }

    def stage(self, one: list[dict], two: list[dict]) -> None:
        """Write the two fixtures and forget the last run's record and step counter."""
        _write_jsonl(self.step_one, one)
        _write_jsonl(self.step_two, two)
        for stale in (self.record, Path(f"{self.record}.count")):
            stale.unlink(missing_ok=True)


class Codex(_Vendor):
    slug, provider, env_prefix = "codex", "codex", "FAKE_CODEX"
    model, context_length, call_id = "gpt-6.2-sol", 500_000, "call_probe01"

    def config(self, tmp_path: Path) -> dict:
        # A cold home would make the adapter run a discovery probe first; the catalog keeps the record one line a step.
        home = tmp_path / "cx-home"
        home.mkdir()
        catalog = {"models": [{"slug": self.model, "context_window": self.context_length,
                               "tool_mode": "code_mode_only", "base_instructions": "Built-in Codex prompt"}]}
        (home / "models_cache.json").write_text(json.dumps(catalog), encoding="utf-8")
        return {"binary_path": write_fake_codex_wrapper(tmp_path), "codex_home": str(home), "pass_env": list(self.env)}

    def write_fixtures(self) -> str:
        self.stage(
            [
                {"jsonrpc": "2.0", "id": 100, "method": "item/tool/call",
                 "params": {"tool": TOOL, "callId": self.call_id, "arguments": PROBE_ARGS}},
                {"method": "rawResponse/completed", "params": {"usage": {"input_tokens": 40, "output_tokens": 12}}},
            ],
            [
                {"method": "item/agentMessage/delta", "params": {"delta": ANSWER}},
                {"method": "rawResponse/completed", "params": {"usage": {"input_tokens": 90, "output_tokens": 9}}},
                {"method": "turn/completed", "params": {"turn": {"id": "turn-fake-2", "status": "completed"}}},
            ],
        )
        return ANSWER

    async def check_first_step(self) -> None:
        first = (await _poll(lambda: _jsonl(self.record), lambda r: bool(r) and r[0].get("turn_start") is not None))[0]
        assert first["turn_start"]["input"] == [{"type": "text", "text": INSTRUCTION}], first["turn_start"]
        assert first["inject_items"] is None, first["inject_items"]
        thread = first["thread_start"]
        assert PROBE_MARK in thread["baseInstructions"], thread["baseInstructions"][:200]
        assert (thread["model"], thread["sandbox"]) == (self.model, "read-only"), thread
        assert TOOL in [t["name"] for t in thread["dynamicTools"]], thread["dynamicTools"]
        assert {"config.toml", "models_cache.json"} <= set(first["codex_home_files"]), first["codex_home_files"]
        model = first["catalog_json"]["models"][0]
        assert (model["tool_mode"], model["base_instructions"]) == ("direct", ""), model

    async def check_second_step(self) -> None:
        """The older history is replayed as structure, and a tool tail starts the turn with no new input."""
        records = await _poll(lambda: _jsonl(self.record), lambda r: any(x.get("inject_items") for x in r[1:]))
        second = next(r for r in records[1:] if r.get("inject_items"))
        items = second["inject_items"]
        (call,) = [i for i in items if i.get("type") == "function_call"]
        (output,) = [i for i in items if i.get("type") == "function_call_output"]
        assert (call["name"], call["call_id"], json.loads(call["arguments"])) == (TOOL, self.call_id, PROBE_ARGS), call
        assert output["call_id"] == self.call_id and "wrote" in output["output"], output
        asked = [i for i in items if i.get("type") == "message" and i.get("role") == "user"]
        assert any(INSTRUCTION in json.dumps(i) for i in asked), items
        assert second["turn_start"]["input"] == [], second["turn_start"]


class ClaudeCode(_Vendor):
    slug, provider, env_prefix = "claude-code", "claude_code", "FAKE_CLAUDE"
    model, context_length = "sonnet", 200_000
    call_id = "toolu_01AJbhnkiiDzLZbxxEynCkYp"  # the recording's own
    suffix, record_name = "ndjson", "record.json"
    wire_tool = f"mcp__p__{TOOL}"

    def config(self, tmp_path: Path) -> dict:
        return {"binary_path": write_fake_wrapper(tmp_path), "pass_env": ["FAKE_CLAUDE_FIXTURE", *self.env]}

    def write_fixtures(self) -> str:
        """Cut the unit recording in two: its first tool block, retargeted at ``TOOL``, and the text turn after it."""
        objects = [json.loads(line) for line in _CLAUDE_RECORDING.read_text(encoding="utf-8").splitlines()]

        def event(o: dict) -> dict:
            return o.get("event") or {} if o.get("type") == "stream_event" else {}

        stop = next(i for i, o in enumerate(objects)
                    if event(o).get("type") == "content_block_stop" and event(o).get("index") == 0)
        delta = next(i for i, o in enumerate(objects) if event(o).get("type") == "message_delta"
                     and event(o)["delta"].get("stop_reason") == "tool_use")
        end = next(i for i, o in enumerate(objects) if i > delta and event(o).get("type") == "message_stop")
        one, two = objects[: stop + 1] + [objects[delta], objects[end]], objects[end + 1 :]

        # The arguments go in the block's first two fragments; a stale third one would break the JSON.
        encoded = json.dumps(PROBE_ARGS)
        fragments = [encoded[:10], encoded[10:]]
        for o in one:
            if event(o).get("content_block", {}).get("type") == "tool_use":
                o["event"]["content_block"]["name"] = self.wire_tool
            if event(o).get("delta", {}).get("type") == "input_json_delta":
                o["event"]["delta"]["partial_json"] = fragments.pop(0) if fragments else ""
        answer = "".join(event(o).get("delta", {}).get("text", "") for o in two)
        assert answer and any(o.get("type") == "result" for o in two), "the recording lost its text turn"
        self.stage(one, two)
        return answer

    def _stdin(self) -> list[dict]:
        if not self.record.is_file():
            return []
        stdin = json.loads(self.record.read_text(encoding="utf-8")).get("stdin", "")
        return [json.loads(line) for line in stdin.splitlines() if line.strip()]

    async def check_first_step(self) -> None:
        await _poll(self._stdin, lambda lines: INSTRUCTION in json.dumps(lines))

    async def check_second_step(self) -> None:
        lines = await _poll(self._stdin, lambda ls: '"type": "tool_result"' in json.dumps(ls))
        assert len(lines) == 2, f"one assistant line and one user line: {lines}"
        use, result = (line["message"]["content"][0] for line in lines)
        assert (use["type"], use["id"], use["name"]) == ("tool_use", self.call_id, self.wire_tool), use
        assert use["input"] == PROBE_ARGS, use
        assert (result["type"], result["tool_use_id"]) == ("tool_result", self.call_id), result
        assert not result.get("is_error") and "wrote" in result["content"], result


class Antigravity(_Vendor):
    slug, provider, env_prefix = "antigravity", "antigravity", "FAKE_AGY"
    model, context_length = "gemini-3.8-flash-low", 1_000_000
    conversation = "convprob"
    call_id = f"call_ag_{conversation}_2"  # the translator's: conversation id and step index

    def config(self, tmp_path: Path) -> dict:
        # A made-up credential, so the record can show it was staged into the child's HOME.
        home = tmp_path / "ag-home"
        home.mkdir()
        (home / "oauth_creds.json").write_text(json.dumps({"type": "dummy"}), encoding="utf-8")
        return {"binary_path": write_fake_agy_wrapper(tmp_path), "gemini_home": str(home), "pass_env": list(self.env)}

    def write_fixtures(self) -> str:
        def update(index: int, kind: str, usage: tuple[int, int], **fields: Any) -> dict:
            return {"event": "step_update", "step_update": {
                "conversation_id": self.conversation, "step_index": index, "step_type": kind, "state": "ACTIVE",
                "usage": {"input_tokens": usage[0], "output_tokens": usage[1]}, **fields,
            }}

        def success(usage: tuple[int, int]) -> dict:
            return {"event": "result", "result": {
                "conversation_id": self.conversation, "status": "SUCCESS", "finished_reason": "STOP",
                "usage": {"input_tokens": usage[0], "output_tokens": usage[1]},
            }}

        call = {"name": "call_mcp_tool", "parameters": {"ServerName": "p", "ToolName": TOOL, "Arguments": PROBE_ARGS}}
        self.stage(
            [update(2, "tool", (40, 12), tool_info=call), success((40, 12))],
            [update(3, "agent_response", (90, 9), text_delta=ANSWER), success((90, 9))],
        )
        return ANSWER

    async def check_first_step(self) -> None:
        """The headless argv and the staging: the agent file, the tool gate, the bridge and the home."""
        first = (await _poll(lambda: _jsonl(self.record), lambda r: bool(r) and r[0].get("user_line") is not None))[0]
        argv = first["argv"]
        expected_argv = {"--agent", "primer-step", self.model, "--input-format", "--output-format", "stream-json"}
        assert expected_argv <= set(argv), argv
        agent = first["agent_markdown"]
        for expected in ("excludeDefaultComponents: true", "inheritCustomizations: true", "inheritMcp: true",
                         PROBE_MARK, TOOL):
            assert expected in agent, (expected, agent[:400])
        assert {"PreToolUse", "PostInvocation"} <= set(first["hooks_json"]["primer-step-gate"]), first["hooks_json"]
        assert "127.0.0.1" in first["mcp_config"]["mcpServers"]["p"]["url"], first["mcp_config"]
        staged = set(first["gemini_home_files"])
        assert {"oauth_creds.json", "config/mcp_config.json"} <= staged, staged
        line = first["user_line"]
        assert line["event"] == "user" and INSTRUCTION in line["message"]["content"], line

    async def check_second_step(self) -> None:
        """The approved round goes as the one stdin line, rendered as a completed call and its result."""
        records = await _poll(lambda: _jsonl(self.record), lambda r: any(x.get("user_line") for x in r[1:]))
        tail = next(r for r in records[1:] if r.get("user_line"))["user_line"]["message"]["content"]
        for expected in (f"[assistant -> tool call] {TOOL}", json.dumps(PROBE_ARGS, separators=(",", ":")),
                         f"[tool result {TOOL}]", "wrote"):
            assert expected in tail, (expected, tail)
