"""OpenAI embedder adapter — wraps the OpenAI Embeddings API.

Subclasses :class:`primer.int.Embedder` and translates the universal
embedding interface (:mod:`primer.model.embedding`) onto the OpenAI
embeddings wire format. Supports both real OpenAI and LM Studio's
OpenAI-compatible endpoint via the :class:`OpenAIEmbeddingFlavor`
discriminator on the provider config.

See the design spec at
``docs/superpowers/specs/2026-04-26-openai-embedder-design.md`` for
the per-Part input mapping, response translation, and flavor policy
details.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import httpx
from openai import AsyncOpenAI

from primer.common.openai_errors import classify_openai_exception
from primer.int.coordinator import RateLimiter
from primer.int.embedder import Embedder
from primer.llm._retry import _with_attempts_suffix, backoff_delay, is_retryable
from primer.model.chat import (
    AudioPart,
    DocumentPart,
    ImagePart,
    VideoPart,
)
from primer.model.embedding import (
    EmbedResponse,
    Embedding,
    EmbeddingPart,
    EmbeddingUsage,
    ExtendedEmbeddingConfig,
    ExtendedEmbeddingPart,
    TextPart,
    TokensPart,
)
from primer.model.except_ import (
    ConfigError,
    ModelNotFoundError,
    ProviderTimeoutError,
    UnsupportedContentError,
)
from primer.model.provider import (
    EmbeddingProvider,
    EmbeddingProviderType,
    OpenAIConfig,
    OpenAIEmbeddingFlavor,
)


logger = logging.getLogger(__name__)

#: The TCP connect bound when the row sets none, as the speech adapters use.
_DEFAULT_CONNECT_SECONDS = 5.0


# --------------------------------------------------------------------------- #
# Flavor policy                                                                #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _FlavorPolicy:
    """Per-flavor behavioural knobs for the OpenAI embedder.

    Resolved once at construction time from
    :class:`OpenAIConfig.flavor` and consulted at the divergence sites.

    Attributes
    ----------
    require_api_key
        When True, an empty ``api_key`` raises :class:`ConfigError` in
        ``__init__``. LM Studio sets this to False because LM Studio
        accepts unauthenticated requests by default — but if the user
        provides a key (e.g. for a reverse proxy), it is still passed
        through to AsyncOpenAI.
    """

    require_api_key: bool


_POLICY_BY_FLAVOR: dict[OpenAIEmbeddingFlavor, _FlavorPolicy] = {
    OpenAIEmbeddingFlavor.OPENAI: _FlavorPolicy(require_api_key=True),
    OpenAIEmbeddingFlavor.LMSTUDIO: _FlavorPolicy(require_api_key=False),
    # vLLM serves embeddings unauthenticated by default.
    OpenAIEmbeddingFlavor.VLLM: _FlavorPolicy(require_api_key=False),
    # OTHER is the catch-all for self-hosted OpenAI-compatible embedding
    # servers, which are commonly unauthenticated; a missing key surfaces
    # as an upstream 401 at call time rather than blocking registration.
    OpenAIEmbeddingFlavor.OTHER: _FlavorPolicy(require_api_key=False),
}


# --------------------------------------------------------------------------- #
# Input mapping: primer.model.embedding.EmbeddingPart -> OpenAI input element  #
# --------------------------------------------------------------------------- #


def _part_to_openai_input(part: EmbeddingPart) -> str | list[int]:
    """Translate one universal :class:`EmbeddingPart` into one OpenAI
    embeddings ``input`` element.

    Pure function, no I/O. OpenAI embeddings are text-only and
    pre-tokenised-only; every other modality raises
    :class:`UnsupportedContentError`.
    """
    if isinstance(part, TextPart):
        return part.text

    if isinstance(part, ImagePart):
        raise UnsupportedContentError(
            "OpenAI embeddings are text-only; got image"
        )

    if isinstance(part, ExtendedEmbeddingPart):
        ext = part.extended
        if isinstance(ext, TokensPart):
            return list(ext.tokens)
        if isinstance(ext, AudioPart):
            raise UnsupportedContentError(
                "OpenAI embeddings do not accept audio"
            )
        if isinstance(ext, VideoPart):
            raise UnsupportedContentError(
                "OpenAI embeddings do not accept video"
            )
        if isinstance(ext, DocumentPart):
            raise UnsupportedContentError(
                "OpenAI embeddings do not accept documents; "
                "pre-extract text"
            )
        raise UnsupportedContentError(  # pragma: no cover
            f"OpenAI embeddings do not support extended part type {ext.type!r}"
        )

    raise UnsupportedContentError(  # pragma: no cover
        f"unexpected part type {type(part).__name__}"
    )


def _inputs_to_openai_list(
    inputs: list[EmbeddingPart],
    *,
    prompt: str | None = None,
) -> list[str | list[int]]:
    """Walk the universal ``inputs`` list and produce a heterogeneous
    list suitable for OpenAI's ``client.embeddings.create(input=...)``.

    Order is preserved; index correspondence is the caller's contract.
    The first part that is not embeddable raises immediately —
    short-circuit, no partial batch sent.

    ``prompt`` (when supplied) is prepended to every text input so
    asymmetric-retrieval models (nomic-embed-text, E5, BGE served via
    LM Studio / Ollama / vLLM proxies) see the family-appropriate
    ``search_query: ``, ``query: ``, etc. prefix on the wire. The prompt
    is NOT applied to token-list inputs (pre-tokenised already).
    """
    converted = [_part_to_openai_input(part) for part in inputs]
    if not prompt:
        return converted
    return [
        (prompt + entry) if isinstance(entry, str) else entry
        for entry in converted
    ]


# --------------------------------------------------------------------------- #
# Response translation: OpenAI response -> primer.model.embedding types        #
# --------------------------------------------------------------------------- #


def _translate_response(resp: Any) -> EmbedResponse:
    """Translate an OpenAI embeddings response into the universal
    :class:`EmbedResponse`.

    Pure function. Callers zip ``response.embeddings`` to their inputs by
    position, so the vectors must come back in input order: sort on the
    explicit ``index`` field rather than trusting ``data`` order (batched
    OpenAI-compatible backends may answer out of order, KN-19c). OpenAI
    does not surface per-input metadata, so :attr:`Embedding.extended` is
    always ``None`` for this adapter. Request-level usage is taken from
    ``resp.usage.prompt_tokens`` (defensive ``getattr`` so a future SDK
    rename leaves ``input_tokens=None`` rather than crashing).
    """
    embeddings = [
        Embedding(
            index=item.index,
            vector=list(item.embedding),
            extended=None,
        )
        for item in sorted(resp.data, key=lambda i: i.index)
    ]
    usage: EmbeddingUsage | None = None
    if getattr(resp, "usage", None) is not None:
        usage = EmbeddingUsage(
            input_tokens=getattr(resp.usage, "prompt_tokens", None),
            input_characters=None,
        )
    return EmbedResponse(
        model=resp.model,
        embeddings=embeddings,
        usage=usage,
    )


# --------------------------------------------------------------------------- #
# Adapter                                                                      #
# --------------------------------------------------------------------------- #


class OpenAIEmbedder(Embedder):
    """Embedding adapter for the OpenAI Embeddings API."""

    def __init__(
        self,
        provider: EmbeddingProvider,
        *,
        rate_limiter: RateLimiter | None = None,
    ) -> None:
        if provider.provider != EmbeddingProviderType.OPENAI:
            raise ConfigError(
                f"OpenAIEmbedder requires provider type OPENAI; "
                f"got {provider.provider}"
            )
        if not isinstance(provider.config, OpenAIConfig):
            raise ConfigError(
                "OpenAIEmbedder requires OpenAIConfig in provider.config"
            )

        self._provider = provider
        self._config: OpenAIConfig = provider.config
        self._policy = _POLICY_BY_FLAVOR[provider.config.flavor]

        key_present = (
            provider.config.api_key is not None
            and bool(provider.config.api_key.get_secret_value())
        )
        if self._policy.require_api_key and not key_present:
            raise ConfigError(
                f"api_key is required for flavor={provider.config.flavor.value}"
            )

        self._client: AsyncOpenAI | None = None
        if rate_limiter is None:
            from primer.coordinator.in_memory import InMemoryRateLimiter
            rate_limiter = InMemoryRateLimiter()
        self._rate_limiter = rate_limiter
        self._rate_limit_key = f"embedder:{provider.id}"
        self._max_concurrency = provider.limits.max_concurrency
        self._connect_timeout_seconds = provider.limits.connect_timeout_seconds

        logger.info(
            "OpenAI embedder initialized",
            extra={
                "provider_id": provider.id,
                "flavor": provider.config.flavor.value,
                "models": [m.name for m in provider.models],
                "max_concurrency": provider.limits.max_concurrency,
            },
        )

    async def list_models(self) -> Iterable[str]:
        return [m.name for m in self._provider.models]

    def _get_client(self) -> AsyncOpenAI:
        """Construct the AsyncOpenAI client lazily on first use.

        Whatever ``api_key`` the user configured (including empty
        string for unauthenticated LM Studio, or a reverse-proxy key)
        is passed straight through.
        """
        if self._client is None:
            # AsyncOpenAI rejects api_key=None outright; pass a sentinel
            # placeholder so unauthenticated endpoints (LM Studio, vLLM)
            # work without forcing a junk key on the operator.
            key = (
                self._config.api_key.get_secret_value()
                if self._config.api_key is not None
                else ""
            ) or "no-key-required"
            limits = self._provider.limits
            # The SDK never retries: embed() owns the row's retry policy
            # (max_retries 0 here, the loop in embed), and a stalled
            # endpoint fails after the row's request timeout (None
            # disables the read bound).
            connect = limits.connect_timeout_seconds or _DEFAULT_CONNECT_SECONDS
            read = limits.request_timeout_seconds
            self._client = AsyncOpenAI(
                base_url=str(self._config.url),
                api_key=key,
                max_retries=0,
                timeout=httpx.Timeout(connect=connect, read=read, write=read, pool=connect),
            )
        return self._client

    async def embed(  # type: ignore[override]
        self,
        *,
        model: str,
        inputs: list[EmbeddingPart],
        output_dimensions: int | None = None,
        config: ExtendedEmbeddingConfig | None = None,
    ) -> EmbedResponse:
        allowed = {m.name for m in self._provider.models}
        if model not in allowed:
            raise ModelNotFoundError(
                f"model {model!r} is not configured for provider "
                f"{self._provider.id!r}; configured models: {sorted(allowed)}"
            )

        # Apply the model-family prompt prefix when the caller has
        # declared a retrieval task type. The shared mapping covers
        # nomic-embed-text (search_query:/search_document:), E5
        # (query:/passage:), and BGE (asymmetric query prefix only);
        # unknown families pass through unchanged. Matters for
        # LM Studio / Ollama / vLLM proxies that serve these models
        # via the OpenAI-compatible /v1/embeddings surface.
        from primer.embedder._prompts import select_prompt
        task_type = config.task_type if config is not None else None
        raw = (config.raw or {}) if config is not None else {}
        prompt = select_prompt(task_type=task_type, model_name=model, raw=raw)

        request: dict[str, Any] = {
            "model": model,
            "input": _inputs_to_openai_list(inputs, prompt=prompt),
        }
        if output_dimensions is not None:
            request["dimensions"] = output_dimensions
        if config is not None and config.user is not None:
            request["user"] = config.user

        logger.info(
            "OpenAI embed starting",
            extra={
                "provider_id": self._provider.id,
                "model": model,
                "input_count": len(inputs),
                "output_dimensions": output_dimensions,
                "task_type": task_type,
                "prompt_applied": bool(prompt),
            },
        )

        from primer.llm._timeout import _open_with_connect_timeout

        # The row's retry policy, replayed here: no wrapper sits above an
        # embedder (RetryingLLM is the LLM side's). A concurrency slot is
        # held ONLY for the attempt itself - released before the backoff
        # sleep - so a max_concurrency=1 provider can retry on its own
        # slot.
        limits = self._provider.limits
        max_retries = limits.max_retries
        attempt = 0
        while True:
            attempt += 1
            async with await self._rate_limiter.acquire(
                self._rate_limit_key, max_concurrency=self._max_concurrency,
            ):
                client = self._get_client()
                try:
                    resp = await _open_with_connect_timeout(
                        lambda: client.embeddings.create(**request),
                        self._connect_timeout_seconds,
                        provider_id=self._provider.id,
                        model=model,
                    )
                except Exception as exc:  # noqa: BLE001 -- classified below
                    err = (
                        exc
                        if isinstance(exc, ProviderTimeoutError)
                        else classify_openai_exception(exc)
                    )
                    if not is_retryable(err) or attempt > max_retries:
                        logger.error(
                            "OpenAI embed failed",
                            extra={
                                "provider_id": self._provider.id,
                                "model": model,
                                "exception": type(exc).__name__,
                                "attempt": attempt,
                            },
                        )
                        final = (
                            _with_attempts_suffix(err, attempt)
                            if attempt > 1
                            else err
                        )
                        if final is exc:
                            raise
                        raise final from exc
                    # A transport failure (connect, timeout, 5xx, 429):
                    # replay it. The slot releases on the `async with` exit,
                    # before the sleep below.
                    logger.warning(
                        "OpenAI embed hit a transport error; retrying",
                        extra={
                            "provider_id": self._provider.id,
                            "model": model,
                            "exception": type(err).__name__,
                            "attempt": attempt,
                        },
                    )
                else:
                    # No exception: the slot releases on the `async with`
                    # exit while the response is translated.
                    return _translate_response(resp)
            await asyncio.sleep(
                backoff_delay(
                    attempt,
                    base=limits.retry_backoff_seconds,
                    cap=limits.retry_backoff_max_seconds,
                )
            )
