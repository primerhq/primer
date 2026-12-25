"""Shared helpers for the OpenAI-backed LLM adapters (``openresponses`` and
``openchat`` wrap the ``openai.AsyncOpenAI`` SDK)."""

from __future__ import annotations

import json
import logging
from typing import Any, Literal

from primer.llm._reasoning import debug_once, openai_has_none, openai_reasons

logger = logging.getLogger(__name__)


SamplingTarget = Literal["responses", "chat_completions"]


def parse_tool_arguments(raw: str) -> dict[str, Any]:
    """A tool call's streamed arguments as the object ``ToolCallEnd`` requires.

    Invalid JSON and a non-object become ``{}`` instead of failing the whole
    stream; a string holding a JSON object (a double-encoded call) is decoded
    once more."""
    try:
        parsed = json.loads(raw or "{}")
        if isinstance(parsed, str):
            parsed = json.loads(parsed)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def build_sampling_params(
    *,
    temperature: float | None,
    top_p: float | None,
    max_output_tokens: int | None,
    stop: list[str] | None,
    target: SamplingTarget,
) -> dict[str, Any]:
    """Forward the universal sampling knobs to a target wire format.

    ``stop`` is accepted natively only by Chat Completions; on Responses it is
    dropped with a warning."""
    params: dict[str, Any] = {}
    if temperature is not None:
        params["temperature"] = temperature
    if top_p is not None:
        params["top_p"] = top_p
    if max_output_tokens is not None:
        if target == "chat_completions":
            params["max_tokens"] = max_output_tokens
        else:
            params["max_output_tokens"] = max_output_tokens
    if stop is not None:
        if target == "chat_completions":
            params["stop"] = stop
        else:
            logger.warning(
                "OpenAI Responses API does not support 'stop' parameter; "
                "ignoring stop=%r",
                stop,
            )
    return params


# The call's own sampling knobs an OpenAI reasoning model refuses at every effort except a true ``none``, which exists
# only on gpt-5.1 to 5.x (:func:`primer.llm._reasoning.openai_has_none`). Only the call's own knobs are fitted here: a
# refused ``extended`` key is the profile's, and the stream-open guard retries without it.
_REASONING_REFUSED_SAMPLING: tuple[str, ...] = ("temperature", "top_p")


def fit_openai_reasoning_request(
    request: dict[str, Any],
    *,
    flavor: str,
    target: SamplingTarget,
    adapter: str,
    provider_id: str,
    model: str,
    log: logging.Logger | None = None,
) -> None:
    """Fit, in place, a request for an OpenAI reasoning model to what OpenAI accepts.

    Only for the ``openai`` flavor, decided from whether the model reasons
    (:func:`primer.llm._reasoning.openai_reasons`). For a reasoning model: Chat
    Completions ``max_tokens`` is sent as ``max_completion_tokens``;
    ``temperature`` and ``top_p`` are dropped on both wires, unless the effort is
    ``none`` on a model with a true ``none``."""
    if flavor != "openai":
        return
    reasons = openai_reasons(model)
    if reasons is False:
        return
    if target == "chat_completions":
        effort = request.get("reasoning_effort")
    else:
        reasoning = request.get("reasoning")
        effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
    changed: list[str] = []
    if reasons is None:
        if target != "chat_completions" or effort in (None, "none"):
            return
    elif target == "chat_completions" and "max_tokens" in request:
        request["max_completion_tokens"] = request.pop("max_tokens")
        changed.append("max_tokens sent as max_completion_tokens")
    if effort != "none" or not openai_has_none(model):
        dropped = [key for key in _REASONING_REFUSED_SAMPLING if key in request]
        for key in dropped:
            del request[key]
        if dropped:
            changed.append(", ".join(dropped) + " dropped")
    if changed:
        debug_once(
            ("openai-reasoning-fit", adapter, provider_id, model, "; ".join(changed)),
            "%s provider %s: OpenAI reasoning model %s; %s",
            adapter,
            provider_id,
            model,
            "; ".join(changed),
            log=log or logger,
        )
