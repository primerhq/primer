"""Reading tool calls and tool results in end-to-end tests."""

from __future__ import annotations

import asyncio
import json

import pytest

from primer.agent.context_edits import strip_anchor


async def tool_result(registry, model: str, call_id: str, timeout_s: float = 60.0) -> dict:
    """Poll until the captured requests carry the ACTUAL result of ``call_id``.

    The seeded primer's soft compaction anchors every message of its
    requests (tool results included), so the anchor is stripped before
    the envelope parses (the w6 journey's ``_results`` does the same).
    """
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        for req in registry.requests:
            if req.get("model") != model:
                continue
            for message in req.get("messages", []):
                if message.get("role") == "tool" and message.get("tool_call_id") == call_id:
                    try:
                        return json.loads(strip_anchor(message.get("content", "")))
                    except json.JSONDecodeError as exc:
                        pytest.fail(f"Non-JSON result for {model}/{call_id}: {str(message.get('content', ''))[:400]!r} ({exc})")
        await asyncio.sleep(0.25)
    pytest.fail(f"No actual result for {model}/{call_id}")


def call_args(log_items: list[dict]) -> list[tuple[str, dict]]:
    """The (name, arguments) of every TOOL_CALL record in a transcript."""
    out = []
    for item in log_items:
        if item.get("kind") != "tool_call":
            continue
        payload = item.get("payload", {})
        args = payload.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {}
        out.append((payload.get("name") or "", args if isinstance(args, dict) else {}))
    return out


def last_tool_result(req: dict) -> str:
    for m in reversed(req.get("messages") or []):
        if m.get("role") == "tool":
            return str(m.get("content") or "")
    return ""


def scenario_requests(registry, scenario: str) -> list[dict]:
    return [req for req in registry.requests if req.get("model") == scenario]


def canvas_wait_shape(items: list[dict]) -> dict | None:
    """The wait shape from a transcript's ``tool_result`` record, parsed (a detached
    ``canvas_wait`` answers at once; the result is the record's JSON ``output``)."""
    for item in items:
        if item.get("kind") != "tool_result":
            continue
        output = (item.get("payload") or {}).get("output")
        if not isinstance(output, str):
            continue
        try:
            parsed = json.loads(output)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict) and parsed.get("waiting") is True:
            return parsed
    return None
