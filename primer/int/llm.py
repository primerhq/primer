"""Streaming chat LLM providers: one adapter per configured provider, ``model`` chosen per call; knobs beyond the
universal ones go in ``extended``.

Adapters MUST turn exceptions into a terminal ``Error`` event with ``fatal=True``, never propagate them.
"""

import json
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Iterable
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from primer.model.chat import Message, StreamEvent, Tool, ToolChoice
from primer.model.token_count import TokenCount

if TYPE_CHECKING:
    from primer.model.model_profile import ModelProfileConfig


def _extract_json_object(text: str) -> dict[str, Any]:
    """The one JSON object in a reply (reasoning models wrap it in prose or fences); raise if there is none, so the
    caller fails closed.
    """
    candidate = text.strip()
    try:
        parsed = json.loads(candidate)
    except ValueError:
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start == -1 or end <= start:
            raise ValueError(
                f"no JSON object in judge output: {candidate[:200]!r}"
            ) from None
        parsed = json.loads(candidate[start:end + 1])
    if not isinstance(parsed, dict):
        raise ValueError(
            f"judge output is JSON but not an object: {candidate[:200]!r}"
        )
    return parsed


class LLM(ABC):
    """Provider-agnostic streaming chat interface. No ``list_models``: model profiles replaced it, and adapters do not
    validate ``model``.
    """


    async def judge_structured(
        self,
        *,
        model: str,
        system_prompt: str,
        user_message: str,
        response_schema: dict[str, Any],
    ) -> dict[str, Any]:
        """One non-interactive structured verdict (the approval gate) via ``stream()`` with a JSON-schema
        ``response_format`` at temperature 0.

        Raises on a fatal stream error or unparseable output; the gate treats any raise as fail-closed.
        """
        from primer.model.chat import Error, Message, TextDelta, TextPart

        messages = [
            Message(role="system", parts=[TextPart(text=system_prompt)]),
            Message(role="user", parts=[TextPart(text=user_message)]),
        ]
        chunks: list[str] = []
        async for event in self.stream(
            model=model,
            messages=messages,
            temperature=0.0,
            response_format=response_schema,
        ):
            if isinstance(event, TextDelta):
                chunks.append(event.text)
            elif isinstance(event, Error) and event.fatal:
                raise RuntimeError(
                    f"judge stream failed: {event.message}"
                )
        return _extract_json_object("".join(chunks))

    def profile_extended(
        self, config: "ModelProfileConfig", *, model: str | None = None,
    ) -> dict[str, Any]:
        """Translate a profile's ``config`` into this adapter's ``extended`` knobs for ``model``; each adapter overrides
        it.

        The default forwards ``config.extended`` and logs an unapplied reasoning level at DEBUG.
        """
        # Deferred: primer.llm's package init imports every adapter, and each
        # adapter imports this module.
        from primer.llm._reasoning import passthrough_extended

        return passthrough_extended(config, adapter=type(self).__name__)

    @abstractmethod
    def stream(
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
        """Stream a reply; async generators that always end with exactly one ``Done`` or ``Error(fatal=True)``.

        The adapter lifts ``system`` messages, ignores unknown ``extended`` keys and may ignore ``stop`` or
        ``tool_choice``.
        """

    @abstractmethod
    async def count_tokens(
        self,
        *,
        model: str,
        messages: list[Message],
        tools: list[Tool] | None = None,
    ) -> int:
        """The prompt tokens from the provider's tokenizer or count API, or raise ``TokenCounterUnavailable``; never
        return a heuristic.

        Turns call :func:`primer.llm.counting.count_prompt_tokens` (timeout, fallback, label), never this. Synchronous
        counters run off the event loop.
        """

    async def count_tokens_detailed(
        self,
        *,
        model: str,
        messages: list[Message],
        tools: list[Tool] | None = None,
    ) -> TokenCount:
        """:meth:`count_tokens` plus how far to trust it: claim ``exact`` only for the model's own tokenizer or a count
        endpoint.

        The default claims nothing, so the count is reported as an estimate.
        """
        total = await self.count_tokens(model=model, messages=messages, tools=tools)
        return TokenCount(total=total, exact=False, declared=False)

    async def aclose(self) -> None:
        """Release pools and sessions; an adapter holding any MUST override this, idempotently."""
        return


class DetailedCountLLM(LLM):
    """An :class:`LLM` that says what its count stands on: ``count_tokens`` is the total of
    :meth:`count_tokens_detailed`, which the adapter supplies.
    """

    async def count_tokens(
        self,
        *,
        model: str,
        messages: list[Message],
        tools: list[Tool] | None = None,
    ) -> int:
        return (await self.count_tokens_detailed(model=model, messages=messages, tools=tools)).total

    @abstractmethod
    async def count_tokens_detailed(
        self,
        *,
        model: str,
        messages: list[Message],
        tools: list[Tool] | None = None,
    ) -> TokenCount:
        """See :meth:`LLM.count_tokens_detailed`."""
