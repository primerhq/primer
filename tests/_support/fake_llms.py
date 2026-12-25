"""Scripted LLM fakes and the stream turns they replay."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from pydantic import BaseModel

from primer.model.chat import (
    Done,
    Message,
    ReasoningDelta,
    StreamEvent,
    TextDelta,
    ToolCallEnd,
    ToolCallStart,
)


class FailingFakeLLM:
    """LLM stub that raises for the worker whose rendered prompt contains the
    configured failure marker; all other workers echo their input text."""

    def __init__(self, fail_marker: str) -> None:
        self._fail_marker = fail_marker
        self.calls: list[dict[str, Any]] = []

    async def list_models(self):
        return ["m"]

    def stream(
        self,
        *,
        model: str,
        messages: list[Message],
        **kwargs: Any,
    ) -> AsyncIterator[StreamEvent]:
        self.calls.append({"model": model, "messages": list(messages), **kwargs})
        last_user = next(
            (m for m in reversed(messages) if m.role == "user"),
            None,
        )
        text = ""
        if last_user is not None:
            for p in last_user.parts:
                if getattr(p, "type", None) == "text":
                    text = p.text  # type: ignore[union-attr]
                    break
        if self._fail_marker in text:
            return self._stream_fail(text)
        return self._stream_ok(text)

    async def _stream_ok(self, text: str) -> AsyncIterator[StreamEvent]:
        yield TextDelta(text=text, index=0)
        yield Done(stop_reason="stop", raw_reason="stop")

    async def _stream_fail(self, text: str) -> AsyncIterator[StreamEvent]:
        if False:
            yield  # pragma: no cover
        raise RuntimeError(f"simulated worker failure for prompt={text!r}")


class RecordingScriptedLLM:
    def __init__(self, *, scripts: list[list[StreamEvent]]) -> None:
        self._scripts = scripts
        self._cursor = 0
        self.calls: list[dict[str, Any]] = []

    async def list_models(self):
        return ["m"]

    def stream(self, *, model: str, messages: list[Message], **kwargs: Any):
        self.calls.append({"model": model, "messages": list(messages), **kwargs})
        idx = min(self._cursor, len(self._scripts) - 1)
        self._cursor += 1
        return self._stream_impl(self._scripts[idx])

    async def _stream_impl(self, events):
        for ev in events:
            yield ev


class ScriptedTurnsLLM:
    def __init__(self, *, scripts: list[list[StreamEvent]]) -> None:
        self._scripts = scripts
        self._cursor = 0

    async def list_models(self):
        return ["m"]

    def stream(self, *, model, messages, **kwargs):
        idx = min(self._cursor, len(self._scripts) - 1)
        self._cursor += 1
        return self._impl(self._scripts[idx])

    async def _impl(self, events):
        for ev in events:
            yield ev


class RecordingLLM:
    """One fake LLM per node: every execution of its node appends one call."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def list_models(self):
        return ["m"]

    def stream(
        self,
        *,
        model: str,
        messages: list[Message],
        **kwargs: Any,
    ) -> AsyncIterator[StreamEvent]:
        self.calls.append({"model": model, "messages": list(messages), **kwargs})
        return self._stream_impl()

    async def _stream_impl(self) -> AsyncIterator[StreamEvent]:
        yield TextDelta(text="done", index=0)
        yield Done(stop_reason="stop", raw_reason="stop")


def reasoning_only_turn() -> list[StreamEvent]:
    return [
        ReasoningDelta(text="let me think about it", index=0),
        Done(stop_reason="stop", raw_reason="stop"),
    ]


def tool_round(n: int) -> list[StreamEvent]:
    return [
        ToolCallStart(id=f"tc{n}", name="loop_tool", index=0),
        ToolCallEnd(id=f"tc{n}", arguments={}, index=0),
        Done(stop_reason="tool_use", raw_reason="tool_use"),
    ]


async def slow_forever(event: Any) -> AsyncIterator:
    while True:
        await asyncio.sleep(0.005)
        yield event


class _Schema(BaseModel):
    answer: str


class SilentLLM:
    """For graphs that never reach an LLM: the executor only wants one to exist."""

    async def list_models(self):
        return ["m"]

    def stream(self, **kwargs: Any) -> AsyncIterator[StreamEvent]:
        async def _empty() -> AsyncIterator[StreamEvent]:
            if False:
                yield

        return _empty()


class EchoInputLLM:
    """Answers with the text of the last user message, so a test can read what was rendered."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def list_models(self):
        return ["m"]

    def stream(self, *, model: str, messages: list[Message], **kwargs: Any) -> AsyncIterator[StreamEvent]:
        self.calls.append({"model": model, "messages": list(messages), **kwargs})
        last_user = next((m for m in reversed(messages) if m.role == "user"), None)
        text = ""
        if last_user is not None:
            for p in last_user.parts:
                if getattr(p, "type", None) == "text":
                    text = p.text
                    break
        return self._stream_impl(text)

    async def _stream_impl(self, text: str) -> AsyncIterator[StreamEvent]:
        yield TextDelta(text=text, index=0)
        yield Done(stop_reason="stop", raw_reason="stop")


class TextScriptLLM:
    """Answers call N with the Nth string; the last one repeats."""

    def __init__(self, scripts: list[str]) -> None:
        self._scripts = scripts
        self._cursor = 0
        self.calls: list[dict[str, Any]] = []

    async def list_models(self):
        return ["m"]

    def stream(self, *, model: str, messages: list[Message], **kwargs: Any) -> AsyncIterator[StreamEvent]:
        self.calls.append({"model": model, "messages": list(messages), **kwargs})
        idx = min(self._cursor, len(self._scripts) - 1)
        self._cursor += 1
        return self._stream_impl(self._scripts[idx])

    async def _stream_impl(self, text: str) -> AsyncIterator[StreamEvent]:
        yield TextDelta(text=text, index=0)
        yield Done(stop_reason="stop", raw_reason="stop")


class RoundsLLM:
    """One event list per call, in order; keeps the messages of every call."""

    def __init__(self, rounds):
        self._rounds = list(rounds)
        self.sent: list[list[Message]] = []

    def stream(self, *, messages=(), **_kwargs):
        self.sent.append(list(messages))
        events = self._rounds.pop(0)

        async def _gen():
            for ev in events:
                yield ev

        return _gen()


class EventsLLM:
    """The same events on every call."""

    def __init__(self, events: list):
        self._events = events

    def stream(self, **_kwargs):
        async def _gen() -> AsyncIterator:
            for ev in self._events:
                yield ev

        return _gen()


class ReplayLLM:
    """One event list per call, in order; keeps each call's prompt."""

    def __init__(self, *rounds: list[StreamEvent]) -> None:
        self._rounds = list(rounds)
        self.calls = 0
        self.prompts: list[list[Message]] = []

    def stream(self, *, model, messages, **kwargs):
        events = self._rounds[self.calls]
        self.prompts.append(list(messages))
        self.calls += 1

        async def _gen() -> AsyncIterator[StreamEvent]:
            for ev in events:
                yield ev

        return _gen()

    async def aclose(self):
        return None


class RoundsThenStopLLM:
    """One event list per call, then a plain stop; records each call."""

    def __init__(self, rounds: list[list[StreamEvent]]) -> None:
        self._rounds = list(rounds)
        self.calls: list[dict[str, Any]] = []

    def stream(self, *, model: str, messages: list[Message], **kwargs: Any) -> AsyncIterator[StreamEvent]:
        self.calls.append({"messages": list(messages), **kwargs})
        script = self._rounds.pop(0) if self._rounds else [Done(stop_reason="stop", raw_reason="stop")]

        async def _gen() -> AsyncIterator[StreamEvent]:
            for ev in script:
                yield ev

        return _gen()
