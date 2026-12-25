"""The single construction path for LLM-facing tool descriptions.

`render_description` composes the final string (Purpose + When + Examples).
`make_tool` validates every example against the tool's JSON Schema at import
time, so a wrong example crashes on module load rather than in production.
"""
from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, Literal

from jsonschema import Draft202012Validator

from primer.common.preview_paths import missing_paths, path_syntax_error
from primer.model.chat import Tool, ToolExample
from primer.toolset.tool_docs import doc_for, render_doc, validated_examples


def _compact(args: dict[str, Any]) -> str:
    return json.dumps(args, separators=(",", ":"), ensure_ascii=False)


def render_description(body: str, examples: list[ToolExample]) -> str:
    """Compose ``body`` plus one ``Example:`` line per example."""
    lines = [body.rstrip()]
    for ex in examples:
        line = f"Example: {_compact(ex.args)}"
        if ex.returns:
            line += f" -> {ex.returns}"
        if ex.note:
            line += f"  ({ex.note})"
        lines.append(line)
    return "\n".join(lines)


def make_tool(
    *,
    id: str,
    toolset_id: str,
    args_schema: dict[str, Any],
    purpose: str | None = None,
    when: str | None = None,
    examples: list[ToolExample] | None = None,
    yields: bool = False,
    requires_workspace: bool = False,
    required_role: str | None = None,
    tool_class: Literal["standard", "notifying"] = "standard",
    interruptible: bool = True,
    read_only: bool = False,
    independent: bool = False,
    preview_args: Sequence[str] | None = None,
) -> Tool:
    """Build a Tool with validated examples and the standard description anatomy.

    When the tool has a registry doc (``primer.toolset.tool_docs.doc_for``) the doc is the one source, and ``purpose``,
    ``when`` and ``examples`` must stay ``None``. Without one, ``purpose`` is one imperative sentence and ``when``
    starts with "Use when". Each example's ``args`` is validated against ``args_schema``.

    ``yields=True``: the handler can park the agent turn. ``requires_workspace=True``: it needs a live workspace; such
    tools are dropped from chat and are not served over MCP.

    ``interruptible`` says whether a Stop may CANCEL a running call. Declare ``False`` when the handler makes two or
    more durable writes with no transaction, or writes inside a lock that outlives the await: the loop then waits for
    the call and records its real result. When unsure, a mutator is NOT interruptible.

    ``preview_args`` declares the dotted paths into the arguments an approval card may show; every other argument is
    withheld (``None``: only closed-set schema arguments are shown). A path that names nothing in ``args_schema`` is
    refused.
    """
    scoped_id = f"{toolset_id}__{id}"
    doc = doc_for(toolset_id, id)
    if doc is not None:
        if purpose is not None or when is not None or examples is not None:
            raise ValueError(f"tool {scoped_id}: has a registry doc and inline text; keep one")
        description = render_doc(doc)
        examples = validated_examples(doc, args_schema, scoped_id)
    else:
        if purpose is None or when is None:
            raise ValueError(f"tool {scoped_id}: purpose and when are required (no registry doc)")
        examples = examples or []
        validator = Draft202012Validator(args_schema)
        for ex in examples:
            validator.validate(ex.args)
        description = render_description(f"{purpose}\n\n{when}", examples)
    declared: tuple[str, ...] | None = None
    if preview_args is not None:
        declared = tuple(preview_args)
        for path in declared:
            problem = path_syntax_error(path)
            if problem is not None:
                raise ValueError(f"tool {id!r}: {problem}")
        gone = missing_paths(args_schema, declared)
        if gone:
            names = sorted(args_schema.get("properties") or {})
            raise ValueError(f"tool {id!r}: preview_args {gone} name no argument of its schema (top-level arguments: {names})")
    return Tool(
        id=id,
        toolset_id=toolset_id,
        description=description,
        args_schema=args_schema,
        examples=examples,
        yields=yields,
        requires_workspace=requires_workspace,
        required_role=required_role,
        tool_class=tool_class,
        interruptible=interruptible,
        read_only=read_only,
        independent=independent,
        preview_args=declared,
    )
