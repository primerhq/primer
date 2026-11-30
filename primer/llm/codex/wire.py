"""The codex app-server wire: dynamic tools and the conversation encoding.

Three pure builders; the adapter owns everything with a lifetime (the
process, the timeouts):

* :func:`alias_for` / :func:`call_id_for` -- tool and call ids on the wire.
  Codex lists dynamic tools by a name of its own (sanitised to its character
  set, 64 characters) and correlates a ``function_call`` with its
  ``function_call_output`` by ``call_id``: both go through the same alias
  rule, so a long or exotic Primer id is hashed to a safe form once and the
  call and its output always match.
* :func:`build_dynamic_tools` -- the ``dynamicTools`` specs (under the
  aliases), the alias-to-scoped-id map the translator inverts, and the
  developer instruction ``tool_choice`` needs (the app-server has no forced
  tool surface: ``required`` and a named tool become an instruction the
  model must obey).
* :func:`encode_conversation` -- the history split the app-server takes:
  the system text as ``baseInstructions``, the older history as
  ``inject_items`` (``thread/inject_items``) and the pending tail as the
  ``turn/start`` input (the last user message, or nothing when the tail is a
  tool round: its results ride in the inject items).
"""

from __future__ import annotations

import base64
import json
from collections.abc import Sequence
from typing import Any

from primer.llm.agent_runtime.alias import tool_alias
from primer.model.chat import (
    DocumentPart,
    ImagePart,
    Message,
    TextPart,
    Tool,
    ToolCallPart,
    ToolChoice,
    ToolResultPart,
)
from primer.model.except_ import BadRequestError


def alias_for(scoped_id: str) -> str:
    """The name a scoped tool id is listed under on the codex wire.

    A valid ``[A-Za-z0-9_-]{1,64}`` id passes through unchanged; a longer or
    exotic one is hashed to a safe form that still maps back to its id.
    """
    return tool_alias(scoped_id, max_len=64, keep_len=55, sanitize=True)


def call_id_for(raw_id: str) -> str:
    """The ``call_id`` a ``function_call`` rides under, and its
    ``function_call_output`` must ride under: the same alias rule
    (:func:`alias_for`), so the pair always matches."""
    return tool_alias(raw_id, max_len=64, keep_len=55, sanitize=True)


def _tool_spec(tool: Tool) -> dict[str, Any]:
    """One ``dynamicTools`` entry: the tool under its alias, with the schema
    the app-server validates the arguments against."""
    return {
        "type": "function",
        "name": alias_for(tool.id),
        "description": tool.description or "",
        "inputSchema": tool.args_schema or {"type": "object", "properties": {}},
    }


def build_dynamic_tools(
    tools: Sequence[Tool] | None,
    tool_choice: ToolChoice | None,
) -> tuple[list[dict[str, Any]], dict[str, str], str]:
    """The ``dynamicTools`` specs, the alias map and the developer
    instruction.

    ``aliases`` maps every listed alias back to its scoped tool id (the
    translator inverts it to unalias a call); ``dev`` is the
    ``developerInstructions`` text ``tool_choice`` needs -- empty without
    tools, with ``"none"`` or with ``"auto"``; a must-call instruction for
    ``"required"``; a forced-call instruction naming the tool's alias when
    ``tool_choice`` names a specific tool (a name that matches no tool is a
    caller error: :class:`BadRequestError`).
    """
    aliases: dict[str, str] = {alias_for(tool.id): tool.id for tool in (tools or [])}
    if not tools or tool_choice == "none":
        return [], aliases, ""
    if tool_choice is None or tool_choice == "auto":
        selected: Sequence[Tool] = tools
        dev = ""
    elif tool_choice == "required":
        selected = tools
        dev = (
            "You must call at least one of the provided tools in this turn "
            "before giving a final answer."
        )
    else:
        forced = next((tool for tool in tools if tool.id == tool_choice), None)
        if forced is None:
            raise BadRequestError(f"tool_choice names unknown tool {tool_choice!r}")
        selected = [forced]
        dev = f"You must call the tool `{alias_for(forced.id)}` in this turn."
    return [_tool_spec(tool) for tool in selected], aliases, dev


def _image_url(part: ImagePart) -> str | None:
    """The wire URL of an image part: a ``data:`` URI built from raw bytes,
    else the part's own URL (a file-only source has neither: ``None``)."""
    if part.data is not None:
        return (
            f"data:{part.mime_type or 'image/png'};base64,"
            f"{base64.b64encode(part.data).decode('ascii')}"
        )
    return part.url


def _turn_input(parts: Sequence) -> list[dict[str, Any]]:
    """The last user message as the ``turn/start`` input blocks: text and
    images (a document renders as its one-line placeholder); an empty
    message is one empty text block (the app-server wants at least one)."""
    blocks: list[dict[str, Any]] = []
    for part in parts:
        if isinstance(part, TextPart):
            blocks.append({"type": "text", "text": part.text})
        elif isinstance(part, ImagePart):
            url = _image_url(part)
            if url is not None:
                blocks.append({"type": "image", "url": url})
            else:
                blocks.append({"type": "text", "text": "[image]"})
        elif isinstance(part, DocumentPart):
            blocks.append({"type": "text", "text": f"[document: {part.mime_type or 'file'}]"})
    return blocks or [{"type": "text", "text": ""}]


def _user_inject(message: Message) -> list[dict[str, Any]]:
    """One user message as an inject ``message`` item: text, images (by URL)
    and the document placeholder; an empty message is one empty block."""
    content: list[dict[str, Any]] = []
    for part in message.parts:
        if isinstance(part, TextPart):
            content.append({"type": "input_text", "text": part.text})
        elif isinstance(part, ImagePart):
            url = _image_url(part)
            content.append(
                {"type": "input_image", "image_url": url}
                if url is not None
                else {"type": "input_text", "text": "[image]"}
            )
        elif isinstance(part, DocumentPart):
            content.append({"type": "input_text", "text": f"[document: {part.mime_type or 'file'}]"})
    return [{
        "type": "message",
        "role": "user",
        "content": content or [{"type": "input_text", "text": ""}],
    }]


def _assistant_inject(message: Message) -> list[dict[str, Any]]:
    """One assistant message as inject items: its texts as one
    ``message`` item, then one ``function_call`` per tool call (ids and
    names on the alias wire, arguments as a JSON string)."""
    items: list[dict[str, Any]] = []
    texts = [part.text for part in message.parts if isinstance(part, TextPart)]
    if texts:
        items.append({
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "".join(texts)}],
        })
    for part in message.parts:
        if isinstance(part, ToolCallPart):
            items.append({
                "type": "function_call",
                "call_id": call_id_for(part.id),
                "name": alias_for(part.name),
                "arguments": json.dumps(part.arguments, ensure_ascii=False),
            })
    return items


def _tool_inject(message: Message) -> list[dict[str, Any]]:
    """One tool message as inject items: one ``function_call_output`` per
    result (the failed ones carry the ``[error]`` prefix the model reads)."""
    items: list[dict[str, Any]] = []
    for part in message.parts:
        if isinstance(part, ToolResultPart):
            output = (
                f"[error] {part.output}"
                if part.error and part.output
                else ("[error]" if part.error else part.output)
            )
            items.append({
                "type": "function_call_output",
                "call_id": call_id_for(part.id),
                "output": output,
            })
    return items


def encode_conversation(
    messages: Sequence[Message],
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """The history in the app-server's three surfaces:
    ``(base_instructions, inject_items, turn_input)``.

    * ``base_instructions``: the ``system`` messages' text, in order, joined
      with a blank line (the ``thread/start`` ``baseInstructions``).
    * ``turn_input``: the last message's content when it is a ``user`` one
      (the ``turn/start`` input), else ``[]`` (a ``tool`` tail: its results
      are inject items, the turn starts with no new input). The history
      MUST end with a ``user`` or ``tool`` message (anything else is a
      caller error: :class:`BadRequestError`).
    * ``inject_items``: every message before the tail (or the whole
      conversation for a ``tool`` tail), encoded per role (see
      :func:`_user_inject`, :func:`_assistant_inject`, :func:`_tool_inject`).
    """
    base_instructions = "\n\n".join(
        part.text
        for message in messages
        for part in message.parts
        if message.role == "system" and isinstance(part, TextPart)
    )
    convo = [message for message in messages if message.role != "system"]
    if not convo or convo[-1].role not in ("user", "tool"):
        raise BadRequestError("history must end with a user or tool message")
    if convo[-1].role == "user":
        prior = convo[:-1]
        turn_input = _turn_input(convo[-1].parts)
    else:
        prior = convo
        turn_input: list[dict[str, Any]] = []
    inject_items: list[dict[str, Any]] = []
    for message in prior:
        if message.role == "user":
            inject_items.extend(_user_inject(message))
        elif message.role == "assistant":
            inject_items.extend(_assistant_inject(message))
        elif message.role == "tool":
            inject_items.extend(_tool_inject(message))
    return base_instructions, inject_items, turn_input
