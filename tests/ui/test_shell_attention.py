"""The attention model's meta-tool unwrap: a gate raised while the model was
calling call_tool / describe_tool names THAT call, with the wrap's arguments
{toolset_id, tool_name, arguments}. The human decides the tool the wrap RUNS,
so every reader unwraps it: the gated tool reads as the toolset-scoped id the
wrap names, and the preview reads as the inner call with the INNER arguments.

The real shell-attention.js runs in V8 (the same bare-context convention as
test_shell_attention_model.py: `var window = globalThis;`, no fixtures needed
for the readers pinned here).
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "ui" / "foundation" / "shell-attention.js"

_WRAP = {
    "id": "tc-1",
    "name": "meta__call_tool",
    "arguments": {
        "toolset_id": "crud",
        "tool_name": "create_agent",
        "arguments": {"agent_id": "a1"},
    },
}


def _ctx():
    from py_mini_racer import MiniRacer

    ctx = MiniRacer()
    ctx.eval("var window = globalThis;")
    ctx.eval(MODULE.read_text(encoding="utf-8"))
    return ctx


def _js(ctx, expr: str):
    return json.loads(ctx.eval("JSON.stringify(" + expr + ")"))


# ---- SH_metaToolUnwrap ---------------------------------------------------------------------------


def test_the_unwrap_reads_the_wrap_as_the_tool_it_runs() -> None:
    ctx = _ctx()
    out = _js(ctx, "SH_metaToolUnwrap(" + json.dumps(_WRAP) + ")")
    assert out == {
        "id": "tc-1",
        "name": "crud__create_agent",
        "arguments": {"agent_id": "a1"},
    }, "the toolset-scoped id the wrap names, with the INNER arguments"


def test_the_unwrap_of_the_meta_tools_scoped_spelling_unwraps_the_same() -> None:
    """The wrap is scoped in whatever toolset the model called it from
    (e.g. system__call_tool); the BARE name is what identifies the wrap."""
    ctx = _ctx()
    call = json.loads(json.dumps(_WRAP))
    call["name"] = "system__describe_tool"
    out = _js(ctx, "SH_metaToolUnwrap(" + json.dumps(call) + ")")
    assert out["name"] == "crud__create_agent"


def test_the_unwrap_of_a_bare_target_keeps_the_bare_name() -> None:
    """A wrap of a directly-named tool (no toolset_id) unwraps to that name."""
    ctx = _ctx()
    call = {"name": "meta__call_tool",
            "arguments": {"tool_name": "write_file", "arguments": {"path": "src/x.ts"}}}
    out = _js(ctx, "SH_metaToolUnwrap(" + json.dumps(call) + ")")
    assert out == {"name": "write_file", "arguments": {"path": "src/x.ts"}}


def test_a_wrap_without_a_usable_target_is_not_a_wrap() -> None:
    """A malformed wrap (no usable tool_name) and every non-wrap call come
    through untouched: the readers fall back to the meta-tool itself,
    exactly as before the unwrap."""
    ctx = _ctx()
    for call in (
        {"name": "meta__call_tool", "arguments": {"toolset_id": "crud"}},
        {"name": "meta__call_tool", "arguments": {"tool_name": ""}},
        {"name": "meta__call_tool", "arguments": {"tool_name": 7}},
        {"name": "meta__call_tool", "arguments": None},
        {"name": "meta__call_tool"},
        {"name": "workspace__grep", "arguments": {"pattern": "x"}},
        {"id": "tc-9", "name": "ask_user"},
        None,
    ):
        out = _js(ctx, "SH_metaToolUnwrap(" + json.dumps(call) + ")")
        assert out == call, (out, call)


# ---- SH_gatedToolOf ------------------------------------------------------------------------------


def test_the_gated_tool_reads_as_the_tool_the_wrap_runs() -> None:
    """The card's tool chip and the inline anchor both key on this: the
    toolset-scoped id the wrap names (the same id the transcript's call row
    carries), not the meta-tool."""
    ctx = _ctx()
    row = {
        "session_id": "s-1",
        "kind": "approval",
        "tool_call_id": "tc-1",
        "resume_metadata": {"original_call": _WRAP},
    }
    assert _js(ctx, "SH_gatedToolOf(" + json.dumps(row) + ")") == "crud__create_agent"


def test_the_gated_tool_of_an_ask_still_wins_and_of_plain_calls_is_unchanged() -> None:
    ctx = _ctx()
    ask = {"kind": "ask_user", "resume_metadata": {"original_call": dict(_WRAP)}}
    assert _js(ctx, "SH_gatedToolOf(" + json.dumps(ask) + ")") == "ask_user"
    plain = {"kind": "approval",
             "resume_metadata": {"original_call": {"name": "workspace__write_file",
                                                   "arguments": {"path": "src/x.ts"}}}}
    assert _js(ctx, "SH_gatedToolOf(" + json.dumps(plain) + ")") == "workspace__write_file"
    assert _js(ctx, "SH_gatedToolOf({kind: 'approval'})") is None


def test_the_gated_tool_of_a_malformed_wrap_reads_as_the_meta_tool_itself() -> None:
    ctx = _ctx()
    row = {"kind": "approval",
           "resume_metadata": {"original_call": {"name": "meta__call_tool",
                                                 "arguments": {"toolset_id": "crud"}}}}
    assert _js(ctx, "SH_gatedToolOf(" + json.dumps(row) + ")") == "meta__call_tool"


# ---- SH_previewOf --------------------------------------------------------------------------------


def test_the_preview_reads_as_the_inner_call_with_the_inner_arguments() -> None:
    """The operator judges the tool the wrap runs: the preview shows the
    inner tool and the INNER arguments, never the wrapper's
    {toolset_id, tool_name, arguments} triple."""
    ctx = _ctx()
    write = {"name": "meta__call_tool",
             "arguments": {"toolset_id": "crud", "tool_name": "write_file",
                           "arguments": {"path": "src/x.ts"}}}
    assert _js(ctx, "SH_previewOf({original_call: " + json.dumps(write) + "})") == \
        "crud__write_file(path=src/x.ts)"
    out = _js(ctx, "SH_previewOf({original_call: " + json.dumps(_WRAP) + "})")
    assert out == "crud__create_agent(agent_id=a1)"


def test_the_preview_of_a_malformed_wrap_falls_back_to_the_meta_tool() -> None:
    ctx = _ctx()
    call = {"name": "meta__call_tool", "arguments": {"toolset_id": "crud"}}
    out = _js(ctx, "SH_previewOf({original_call: " + json.dumps(call) + "})")
    assert out == "meta__call_tool(toolset_id=crud)"


def test_an_explicit_preview_or_prompt_still_wins_over_the_call() -> None:
    ctx = _ctx()
    assert _js(ctx, "SH_previewOf({preview: 'the served preview'})") == "the served preview"
    assert _js(ctx, "SH_previewOf({prompt: 'the served prompt'})") == "the served prompt"


def test_the_preview_of_a_bare_meta_reads_empty_without_crashing() -> None:
    """A meta with no preview, prompt, or original_call (e.g. an approval
    row that has not yet carried resume_metadata) reads "" and does NOT
    throw: SH_metaToolUnwrap(undefined) used to return undefined, and
    reading .name off it was a TypeError."""
    ctx = _ctx()
    assert _js(ctx, "SH_previewOf({})") == ""
    assert _js(ctx, "SH_previewOf(null)") == ""


def test_the_attention_items_of_a_metadataless_approval_row_are_built() -> None:
    """The real-world crash shape: a pending approval row with only
    session_id / kind / tool_call_id. Building the item list must
    succeed and the preview must read "" instead of throwing."""
    ctx = _ctx()
    items = _js(ctx, "SH_toAttentionItems(" + json.dumps(
        {"pending": [{"session_id": "s1", "kind": "approval", "tool_call_id": "tc1"}],
         "records": []}) + ")")
    assert len(items) == 1
    assert items[0]["preview"] == ""
    assert items[0]["id"] == "pending:s1:tc1"
    assert items[0]["resolved"] is False
