"""Anthropic ``messages.count_tokens`` counter.

One network round trip per call, meant to run rarely; this module RAISES (a
mapped provider error or ``TokenCounterUnavailable``), because
``primer.llm.counting`` alone decides what a turn does about it. Rules: the
request is built by the SAME translators the live ``stream()`` uses (the
count API accepts only ``user`` and ``assistant`` roles); media is NOT sent
(estimated with the shared flat constants); bounded twice: a per-phase httpx
``Timeout`` AND an outer ``asyncio.wait_for``, because a trickling server
resets the read timer on every byte."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import Any

import anthropic

from primer.common.anthropic_errors import classify_anthropic_exception
from primer.llm._tokenizer._errors import promote_unclassified_4xx
from primer.model.chat import Message, Tool
from primer.model.except_ import (
    PrimerError,
    ProviderTimeoutError,
    TokenCounterUnavailable,
)
from primer.model.media_tokens import split_media
from primer.model.token_count import TokenCount

COUNT_TIMEOUT_S = 3.0

MessagesToWire = Callable[[list[Message]], "tuple[str | None, list[dict[str, Any]]]"]
ToolsToWire = Callable[[list[Tool] | None], "list[dict[str, Any]] | None"]


def _map_error(exc: Exception) -> PrimerError:
    if isinstance(exc, (anthropic.APITimeoutError, asyncio.TimeoutError, TimeoutError)):
        return ProviderTimeoutError(
            f"anthropic count_tokens timed out ({type(exc).__name__})", cause=exc,
        )
    return promote_unclassified_4xx(classify_anthropic_exception(exc))


async def count_tokens_anthropic_detailed(
    *,
    client: Any,
    model: str,
    messages: Sequence[Message],
    tools: Sequence[Tool] | None = None,
    messages_to_wire: MessagesToWire,
    tools_to_wire: ToolsToWire,
    timeout_s: float = COUNT_TIMEOUT_S,
) -> TokenCount:
    """Prompt-token count via Anthropic's count-tokens endpoint.

    ``exact`` (it is the vendor's own count). Raises a mapped provider error, or
    :class:`TokenCounterUnavailable`."""
    stripped, media = split_media(list(messages))
    system, wire_messages = messages_to_wire(stripped)
    if not wire_messages:
        raise TokenCounterUnavailable(
            "anthropic count_tokens: nothing natively countable in the prompt "
            "(only system text or media), which the endpoint rejects"
        )
    request: dict[str, Any] = {
        "model": model,
        "messages": wire_messages,
        "timeout": timeout_s,
    }
    wire_tools = tools_to_wire(list(tools) if tools else None)
    if wire_tools:
        request["tools"] = wire_tools
    if system is not None:
        request["system"] = system
    scoped = client.with_options(max_retries=0) if hasattr(client, "with_options") else client
    try:
        result = await asyncio.wait_for(scoped.messages.count_tokens(**request), timeout_s)
        counted = int(result.input_tokens)
    except PrimerError:
        raise
    except Exception as exc:
        raise _map_error(exc) from exc
    return TokenCount(
        total=counted + media,
        exact=True,
        estimated_components=("media",) if media else (),
    )


__all__ = ["COUNT_TIMEOUT_S", "count_tokens_anthropic_detailed"]
