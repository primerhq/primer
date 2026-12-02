"""Tests for PromptEnvelope attribution fields."""

from __future__ import annotations

from primer.channel.adapter import PromptEnvelope


def test_attribution_fields_default_none():
    e = PromptEnvelope(kind="ask_user", workspace_id="ws", session_id="s", tool_call_id="tc",
                       prompt="hi", response_schema=None, choices=None, timeout_at_iso=None)
    assert e.workspace_name is None and e.session_label is None


def test_attribution_fields_set():
    e = PromptEnvelope(kind="ask_user", workspace_id="ws", session_id="s", tool_call_id="tc",
                       prompt="hi", response_schema=None, choices=None, timeout_at_iso=None,
                       workspace_name="Ops", session_label="s-1")
    assert e.workspace_name == "Ops" and e.session_label == "s-1"


def test_ask_choices_fields_default_off():
    e = PromptEnvelope(kind="ask_user", workspace_id="ws", session_id="s", tool_call_id="tc",
                       prompt="hi", response_schema=None, choices=None, timeout_at_iso=None)
    assert e.ask_choices is None and e.ask_multiple is False and e.ask_allow_other is True


def test_build_prompt_envelope_carries_the_choices_metadata():
    from primer.worker.yield_runtime import _build_prompt_envelope

    choices = [
        {"label": "Blue", "description": "the safe one"},
        {"label": "Green", "description": None},
    ]
    env = _build_prompt_envelope(
        kind="ask_user", workspace_id="ws", session_id="s", fallback_tool_call_id="tc",
        metadata={
            "prompt": "pick", "response_schema": None,
            "choices": choices, "multiple": True, "allow_other": False,
        },
    )
    assert env.ask_choices == choices
    assert env.ask_multiple is True
    assert env.ask_allow_other is False


def test_build_prompt_envelope_has_no_ask_choices_for_a_plain_question():
    from primer.worker.yield_runtime import _build_prompt_envelope

    env = _build_prompt_envelope(
        kind="ask_user", workspace_id="ws", session_id="s", fallback_tool_call_id="tc",
        metadata={"prompt": "anything?"},
    )
    assert env.ask_choices is None
    assert env.prompt == "anything?"
