"""Gated integration smoke for the codex adapter (the codex plan).

Skipped unless ``PRIMER_TEST_CODEX=1``: enabling it spends the operator's
REAL ChatGPT plan (one short call on the codex CLI logged in on this host),
so it is only ever CONFIRMED TO SKIP -- never run with the variable set.
The model comes from ``PRIMER_TEST_CODEX_MODEL`` (default ``gpt-6.2-sol``,
the model the fake double and the sample catalog both name).
"""

from __future__ import annotations

import os
from typing import cast

import pytest

from primer.llm.codex import CodexLLM
from primer.model.chat import (
    Done,
    Message,
    StreamEvent,
    TextDelta,
    TextPart,
    Usage,
)
from primer.model.provider import (
    CodexConfig,
    Limits,
    LLMProvider,
    LLMProviderType,
)

MODEL = os.environ.get("PRIMER_TEST_CODEX_MODEL", "gpt-6.2-sol")


@pytest.mark.skipif(
    os.environ.get("PRIMER_TEST_CODEX") != "1",
    reason="PRIMER_TEST_CODEX not set (the smoke spends the operator's real ChatGPT plan)",
)
async def test_real_codex_smoke() -> None:
    provider = LLMProvider(
        id="cx-smoke",
        provider=LLMProviderType.CODEX,
        config=CodexConfig(binary_path="codex"),
        limits=Limits(max_concurrency=1),
    )
    llm = CodexLLM(provider)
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
