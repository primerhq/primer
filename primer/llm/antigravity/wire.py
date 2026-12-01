"""The argv and the replayed-tail stdin of one agy step.

Two pure builders; the adapter owns everything with a lifetime (the
process, the bridge step, the timeouts):

* :func:`build_argv` -- the stripped flag set: the step's agent (the
  markdown staged into the worker's ``.agents`` directory), the model, the
  stream-json in/out contract and the print mode. ``--effort`` and
  ``--json-schema`` are added only when given.
* :func:`encode_step` -- the step's agent markdown (system text, the
  ``<primer_tools>`` listing or the no-tools directive, the json_schema
  directive) and the ONE stdin line that carries the structured tail (the
  last user message, or the one pending tool round rendered as completed
  tool calls and results the model continues from).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from primer.llm.agent_runtime.history import plan_replay
from primer.llm.claude_code.bridge import alias_for
from primer.llm.antigravity.process import STEP_AGENT_NAME
from primer.model.chat import (
    DocumentPart,
    ExtendedPart,
    ImagePart,
    Message,
    TextPart,
    Tool,
    ToolCallPart,
    ToolChoice,
    ToolResultPart,
)
from primer.model.except_ import BadRequestError


def build_argv(
    binary_path: str,
    *,
    model: str,
    effort: str | None = None,
    json_schema: dict[str, Any] | None = None,
) -> list[str]:
    """The child's argv: the step's agent in print mode on stream-json
    stdio, permissions skipped (the tool gate refuses every call anyway),
    slash commands disabled (a message that is a known command name would
    otherwise run it locally, never reaching the model)."""
    argv = [
        binary_path,
        "--agent", STEP_AGENT_NAME,
        "--model", model,
        "--disable-slash-commands",
        "--dangerously-skip-permissions",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "-p=",
    ]
    if effort:
        argv += ["--effort", str(effort)]
    if json_schema is not None:
        argv += ["--json-schema", json.dumps(json_schema)]
    return argv


def _media_placeholder(kind: str, mime_type: str | None) -> str:
    """A media placeholder naming the media type, e.g. ``[image: image/png]``;
    just the kind (``[image]``) when no MIME type is recorded."""
    return f"[{kind}: {mime_type}]" if mime_type else f"[{kind}]"


def _user_prompt(tail: Sequence[Message]) -> str:
    """The stdin prompt of a USER tail: the joined text parts, with an
    ``[image: <mime>]`` / ``[document: <mime>]`` (or ``[audio: ...]`` /
    ``[video: ...]``) placeholder for every non-text part; ``""`` when the
    tail carries no renderable content."""
    renderings: list[str] = []
    for message in tail:
        if message.role != "user":
            continue
        for part in message.parts:
            if isinstance(part, TextPart):
                if part.text:
                    renderings.append(part.text)
            elif isinstance(part, ImagePart):
                renderings.append(_media_placeholder("image", part.mime_type))
            elif isinstance(part, DocumentPart):
                renderings.append(_media_placeholder("document", part.mime_type))
            elif isinstance(part, ExtendedPart):
                kind = "audio" if part.extended.type == "audio" else "video"
                renderings.append(_media_placeholder(kind, part.extended.mime_type))
            # else: a non-renderable part type is dropped (spec 6.4).
    return "\n".join(renderings)


def _tool_round_prompt(tail: Sequence[Message], aliases: Mapping[str, str]) -> str:
    """The stdin prompt of a PENDING TOOL ROUND: the assistant message's
    completed tool calls and the tool results after it, rendered the way
    the history renderer does (call names through the step's aliases, a
    result whose call id is unknown falling back to its raw id), with a
    closing line that asks the model to continue from those results."""
    assistant = tail[0]
    call_names: dict[str, str] = {
        part.id: part.name
        for part in assistant.parts
        if isinstance(part, ToolCallPart)
    }
    lines: list[str] = []
    for part in assistant.parts:
        if isinstance(part, ToolCallPart):
            args = json.dumps(part.arguments, ensure_ascii=False, separators=(",", ":"))
            lines.append(f"[assistant -> tool call] {alias_for(part.name)} {args}")
    for message in tail[1:]:
        if message.role != "tool":
            continue
        for part in message.parts:
            if isinstance(part, ToolResultPart):
                name = call_names.get(part.id)
                label = alias_for(name) if name is not None else part.id
                suffix = " error" if part.error else ""
                lines.append(f"[tool result {label}{suffix}] {part.output}")
    lines.append("The tool results above are complete. Continue from them.")
    return "\n".join(lines)


def encode_step(
    messages: Sequence[Message],
    *,
    tools: Sequence[Tool] | None = None,
    tool_choice: ToolChoice | None = None,
    json_schema: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any], list[Tool], dict[str, str]]:
    """The step's agent markdown and its one stdin line.

    Resolves the step's tools from ``tool_choice``:

    * ``tools`` empty or ``tool_choice == "none"`` -> no tools (the agent
      markdown carries the no-tools directive);
    * ``tool_choice in (None, "auto")`` -> every tool, no directive;
    * ``tool_choice == "required"`` -> every tool, a MUST-call directive;
    * ``tool_choice`` naming a tool -> that tool only, a MUST-call directive
      naming its alias (a name no tool carries raises
      :class:`BadRequestError`).

    Then the replay plan (older history rendered into the system text, the
    structured tail on stdin) is validated (it must end with a user or tool
    message), the agent markdown is built (system text, the
    ``<primer_tools>`` listing or the no-tools directive, the json_schema
    directive) and the stdin line is the tail: the joined user text, or a
    pending tool round rendered as completed calls and results the model
    continues from.

    Returns ``(agent_markdown, user_line, selected, aliases)`` where
    ``aliases`` maps each step alias back to the scoped tool id.
    """
    all_tools = list(tools or [])
    tool_directive: str | None = None
    if not all_tools or tool_choice == "none":
        selected: list[Tool] = []
    elif tool_choice in (None, "auto"):
        selected = list(all_tools)
    elif tool_choice == "required":
        selected = list(all_tools)
        tool_directive = (
            'You MUST call at least one tool on MCP server "p" via '
            "call_mcp_tool in this turn."
        )
    elif isinstance(tool_choice, str):
        forced = next((t for t in all_tools if t.id == tool_choice), None)
        if forced is None:
            raise BadRequestError(f"tool_choice names unknown tool {tool_choice!r}")
        selected = [forced]
        tool_directive = (
            f'You MUST call ToolName="{alias_for(forced.id)}" on '
            'ServerName="p" via call_mcp_tool in this turn.'
        )
    else:
        raise BadRequestError(f"unsupported tool_choice {tool_choice!r}")
    aliases = {alias_for(t.id): t.id for t in selected}

    plan = plan_replay(messages, name_of=alias_for)
    if not plan.tail or plan.tail[-1].role not in ("user", "tool"):
        raise BadRequestError("history must end with a user or tool message")

    sections: list[str] = []
    if plan.system_text:
        sections.append(plan.system_text)
    if selected:
        tool_lines = [
            "<primer_tools>",
            'Only call tools declared below via call_mcp_tool with '
            'ServerName="p", ToolName="<name>", and Arguments=<json object>. '
            "Never call manage_task, list_resources, read_resource, or any "
            "other tool.",
        ]
        for tool in selected:
            schema_text = json.dumps(
                tool.args_schema, ensure_ascii=False, separators=(",", ":")
            )
            tool_lines.append(f"- {alias_for(tool.id)}: {tool.description}")
            tool_lines.append(f"  Parameters JSON Schema: {schema_text}")
        if tool_directive:
            tool_lines.append(tool_directive)
        tool_lines.append("</primer_tools>")
        sections.append("\n".join(tool_lines))
    else:
        sections.append(
            "Do not call any tools in this turn (never call call_mcp_tool, "
            "manage_task, list_resources, or read_resource)."
        )
    if json_schema is not None:
        sections.append(
            "Respond ONLY with raw valid JSON matching this schema (no "
            "markdown code fences or backticks): "
            + json.dumps(json_schema, ensure_ascii=False)
        )
    agent_markdown = "\n\n".join(sections)

    if plan.tail[0].role == "assistant":
        # A pending tool round: the assistant's completed tool calls are
        # followed by the tool results; the model continues from them.
        tail_prompt = _tool_round_prompt(plan.tail, aliases)
    else:
        tail_prompt = _user_prompt(plan.tail)
    user_line: dict[str, Any] = {
        "event": "user",
        "message": {"content": tail_prompt},
    }
    return agent_markdown, user_line, selected, aliases
