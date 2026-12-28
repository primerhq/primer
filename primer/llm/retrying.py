"""An :class:`LLM` decorator that replays transport failures.

Applied once, in the provider registry's factory, so every adapter gets
retries. Deliberately NOT applied to the aggregated provider: that one
already fails over across its members."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

from pydantic import BaseModel

from primer.int.llm import LLM, DetailedCountLLM
from primer.llm._retry import stream_with_retry
from primer.model.chat import Message, StreamEvent, Tool, ToolChoice
from primer.model.model_profile import ModelProfileConfig
from primer.model.provider import LLMProvider
from primer.model.token_count import TokenCount


class RetryingLLM(DetailedCountLLM):
    """Wrap an :class:`LLM`, replaying streams that fail in transport."""

    def __init__(self, inner: LLM, provider: LLMProvider) -> None:
        self._inner = inner
        self._provider = provider
        limits = provider.limits
        self._max_retries = getattr(limits, "max_retries", 0)
        self._delay = getattr(limits, "retry_delay_seconds", 5.0)
        self._backoff = getattr(limits, "retry_backoff_seconds", 300.0)

    @property
    def inner(self) -> LLM:
        """The wrapped adapter. Tests and the registry reach through this."""
        return self._inner

    @property
    def retries_transport_failures(self) -> bool:
        """Always True: the agent loop keeps asking after a failed call."""
        return True

    @property
    def max_retries(self) -> int:
        """Read-only view of how many quick retries a stream replays."""
        return self._max_retries

    @property
    def retry_delay_seconds(self) -> float:
        """Wait before each quick retry, drawn uniformly from [delay, 2 * delay]."""
        return self._delay

    @property
    def retry_backoff_seconds(self) -> float:
        """The wait after all quick retries failed, before a new round starts."""
        return self._backoff

    def profile_extended(
        self, config: ModelProfileConfig, *, model: str | None = None,
    ) -> dict[str, Any]:
        # Forwarded explicitly: the ABC default is found on this class before
        # ``__getattr__`` is consulted, and it would drop the wrapped
        # adapter's own reasoning mapping.
        return self._inner.profile_extended(config, model=model)

    async def stream(  # type: ignore[override]
        self,
        *,
        model: str,
        messages: list[Message],
        temperature: float | None = None,
        top_p: float | None = None,
        max_output_tokens: int | None = None,
        stop: list[str] | None = None,
        response_format: type[BaseModel] | dict[str, Any] | None = None,
        tools: list[Tool] | None = None,
        tool_choice: ToolChoice | None = None,
        extended: dict[str, Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        # An async GENERATOR, not a plain def that returns one: the registry's
        # retirement tracker counts async-generator methods in place, and a
        # plain def returning an iterator is invisible to it, so a retire
        # closed the client under every in-flight stream (GX-1).
        if self._max_retries <= 0:
            # aclosing: a consumer's aclose() reaches the inner generator before it returns, so the slot it
            # holds is free for the caller's very next attempt (a bare ``async for`` leaves it to the GC finalizer).
            async with aclosing(self._inner.stream(
                model=model, messages=messages, temperature=temperature,
                top_p=top_p, max_output_tokens=max_output_tokens, stop=stop,
                response_format=response_format, tools=tools,
                tool_choice=tool_choice, extended=extended,
            )) as inner:
                async for event in inner:
                    yield event
            return

        def _open() -> AsyncIterator[StreamEvent]:
            # A fresh iterator per attempt: a retry re-opens the call rather
            # than resuming the exhausted one.
            return self._inner.stream(
                model=model, messages=messages, temperature=temperature,
                top_p=top_p, max_output_tokens=max_output_tokens, stop=stop,
                response_format=response_format, tools=tools,
                tool_choice=tool_choice, extended=extended,
            )

        async with aclosing(stream_with_retry(
            _open,
            provider_id=self._provider.id,
            provider_kind=self._provider.provider.value,
            max_retries=self._max_retries,
            delay_seconds=self._delay,
        )) as retried:
            async for event in retried:
                yield event

    async def count_tokens_detailed(
        self,
        *,
        model: str,
        messages: list[Message],
        tools: list[Tool] | None = None,
    ) -> TokenCount:
        # Forwarded to the inner adapter's detailed count, so what it knows about its own exactness survives. Not
        # retried: primer.llm.counting owns timeout, fallback and negative caching.
        return await self._inner.count_tokens_detailed(
            model=model, messages=messages, tools=tools,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()

    def __getattr__(self, item: str) -> Any:
        # Forward adapter-specific attributes tests and callers reach for
        # (_policy, _config, ...). Only consulted for names this class does
        # not define, so it never shadows the LLM surface above.
        return getattr(self._inner, item)


__all__ = ["RetryingLLM"]
