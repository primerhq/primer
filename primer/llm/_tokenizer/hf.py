"""HuggingFace ``transformers.AutoTokenizer`` counter for Ollama models.

An exact-ish prompt count, locally, with no network on the turn path; raises
``TokenCounterUnavailable`` whenever it cannot count (``primer.llm.counting``
turns that into a labelled estimate). Rules: only a Hub-repo-id-shaped name
(``org/name``) is tried (an Ollama name such as ``llama3.1:8b`` would be a
failing hub lookup per turn); the tokenizer loads ``local_files_only=True``."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from typing import Any

from primer.model.chat import (
    Message,
    TextPart,
    Tool,
    ToolCallPart,
    ToolResultPart,
)
from primer.model.except_ import TokenCounterUnavailable
from primer.model.media_tokens import media_tokens
from primer.model.token_count import TokenCount


logger = logging.getLogger(__name__)

# ``org/name`` as the Hub spells it. Ollama tags (``llama3.1:8b``) never match.
_REPO_ID = re.compile(r"^[A-Za-z0-9][\w.-]*/[\w.-]+$")

_TOKENIZER_CACHE: dict[str, Any] = {}
# Process-lifetime negative cache: model name -> why it cannot be counted.
_UNAVAILABLE: dict[str, str] = {}


def invalidate_hf_cache() -> None:
    """Forget every loaded tokenizer and remembered failure (tests, a re-pull)."""
    _TOKENIZER_CACHE.clear()
    _UNAVAILABLE.clear()


def _serialise(messages: Sequence[Message], tools: Sequence[Tool] | None) -> str:
    chunks: list[str] = []
    for msg in messages:
        chunks.append(f"<|{msg.role}|>")
        for part in msg.parts:
            if isinstance(part, TextPart):
                chunks.append(part.text)
            elif isinstance(part, ToolCallPart):
                chunks.append(
                    f"{part.name}({json.dumps(part.arguments, ensure_ascii=False)})"
                )
            elif isinstance(part, ToolResultPart):
                chunks.append(f"[result:{part.id}] {part.output}")
    if tools:
        for t in tools:
            chunks.append(
                json.dumps(
                    {
                        "name": t.id,
                        "description": t.description or "",
                        "input_schema": t.args_schema,
                    },
                    sort_keys=True,
                    ensure_ascii=False,
                )
            )
    return "\n".join(chunks)


def _get_tokenizer(model: str) -> Any:
    cached = _TOKENIZER_CACHE.get(model)
    if cached is not None:
        return cached
    if model in _UNAVAILABLE:
        raise TokenCounterUnavailable(_UNAVAILABLE[model])
    if not _REPO_ID.match(model):
        reason = f"hf tokenizer: {model!r} is not a Hub repo id (org/name)"
        _UNAVAILABLE[model] = reason
        raise TokenCounterUnavailable(reason)
    try:
        from transformers import AutoTokenizer
    except ImportError as exc:
        # ImportError, not ModuleNotFoundError: the sys.modules[name]=None
        # idiom used to simulate absence raises the plain base class.
        reason = (
            "hf tokenizer: transformers is not installed "
            "(install 'primer-ai[huggingface]' for local Ollama token counts)"
        )
        _UNAVAILABLE[model] = reason
        raise TokenCounterUnavailable(reason, cause=exc) from exc
    try:
        tok = AutoTokenizer.from_pretrained(model, local_files_only=True)
    except Exception as exc:  # noqa: BLE001 - not cached, a bad repo id, a corrupt file
        reason = (
            f"hf tokenizer: {model!r} is not available locally "
            f"({type(exc).__name__}); not contacting the Hub from a turn"
        )
        _UNAVAILABLE[model] = reason
        logger.warning("%s; native counts disabled for it until restart", reason)
        raise TokenCounterUnavailable(reason, cause=exc) from exc
    _TOKENIZER_CACHE[model] = tok
    return tok


def count_tokens_hf_detailed(
    *,
    model: str,
    messages: Sequence[Message],
    tools: Sequence[Tool] | None = None,
) -> TokenCount:
    """Token count via the model's local HF tokenizer (synchronous, CPU-bound).

    Media blocks are estimated with the shared constants and reported as an
    estimated component."""
    tok = _get_tokenizer(model)
    text = _serialise(messages, tools)
    media = sum(
        estimate
        for msg in messages
        for part in msg.parts
        if (estimate := media_tokens(part)) is not None
    )
    return TokenCount(
        total=len(tok.encode(text)) + media,
        exact=False,
        estimated_components=("media",) if media else (),
        encoding=model,
    )


__all__ = [
    "count_tokens_hf_detailed",
    "invalidate_hf_cache",
    "_TOKENIZER_CACHE",
]
