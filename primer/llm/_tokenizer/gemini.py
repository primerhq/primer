"""Gemini ``models.count_tokens`` counter.

One network round trip per call, meant to run rarely; this module RAISES (a
mapped provider error or ``TokenCounterUnavailable``), because
``primer.llm.counting`` alone decides what a turn does about it. Rules:
``CountTokensConfig`` raises ``ValueError`` for ``system_instruction``,
``tools`` and ``generation_config``, so this module never sets them (the
contents count natively; the rest are heuristic estimates); bounded twice,
because google-genai's aiohttp path sleeps up to ten seconds and retries once
after a connection error."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import Any

import aiohttp
import httpx
import httpx2

from primer.common.google_errors import classify_google_exception
from primer.llm._tokenizer._errors import promote_unclassified_4xx
from primer.llm._tokenizer.char_fallback import count_tokens_char_fallback
from primer.model.chat import Message, Tool
from primer.model.except_ import (
    NetworkError,
    PrimerError,
    ProviderTimeoutError,
    TokenCounterUnavailable,
)
from primer.model.media_tokens import split_media
from primer.model.token_count import EstimatedComponent, TokenCount

COUNT_TIMEOUT_S = 3.0

MessagesToContents = Callable[[list[Message]], "tuple[str | None, list[Any]]"]


def _map_error(exc: Exception) -> PrimerError:
    """Map a google-genai failure onto a primer error.

    genai 2.x called through aiohttp (a stalled count raised the builtin
    ``TimeoutError``, an unreachable host ``ClientConnectorError``) and 3.x
    through httpx2; ``classify_google_exception`` knew only plain httpx, so both
    families fell through to a bare ``ProviderError`` (outcome ``fallback_bug``,
    never negative-cached). The classification covers both families."""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException, httpx2.TimeoutException)):
        return ProviderTimeoutError(
            f"gemini count_tokens timed out ({type(exc).__name__})", cause=exc,
        )
    if isinstance(exc, aiohttp.ClientError):
        return NetworkError(
            f"gemini count_tokens network failure: {type(exc).__name__}",
            code="network_error", cause=exc,
        )
    return promote_unclassified_4xx(classify_google_exception(exc))


async def count_tokens_gemini_detailed(
    *,
    client: Any,
    model: str,
    messages: Sequence[Message],
    tools: Sequence[Tool] | None = None,
    messages_to_contents: MessagesToContents,
    timeout_s: float = COUNT_TIMEOUT_S,
) -> TokenCount:
    """Prompt-token count via Gemini's count-tokens endpoint, contents only.

    The contents are built by the live ``stream()`` translator (passed in by the
    adapter). The system prompt, tool schemas and media are estimated, never
    sent. Raises a mapped provider error, or
    :class:`TokenCounterUnavailable`."""
    stripped, media = split_media(list(messages))
    _system, contents = messages_to_contents(stripped)
    if not contents:
        raise TokenCounterUnavailable(
            "gemini count_tokens: no natively countable content (the endpoint "
            "rejects an empty contents list)"
        )

    estimated = 0
    components: list[EstimatedComponent] = []

    system_messages = [m for m in messages if m.role == "system"]
    if system_messages:
        estimated += count_tokens_char_fallback(messages=system_messages)
        components.append("system")
    if tools:
        estimated += count_tokens_char_fallback(messages=[], tools=tools)
        components.append("tools")
    if media:
        estimated += media
        components.append("media")

    try:
        result = await asyncio.wait_for(
            client.aio.models.count_tokens(
                model=model,
                contents=contents,
                config={"http_options": {"timeout": int(timeout_s * 1000)}},
            ),
            timeout_s,
        )
        counted = int(result.total_tokens)
    except PrimerError:
        raise
    except Exception as exc:
        raise _map_error(exc) from exc
    return TokenCount(
        total=counted + estimated,
        exact=True,
        estimated_components=tuple(components),
    )


__all__ = ["COUNT_TIMEOUT_S", "count_tokens_gemini_detailed"]
