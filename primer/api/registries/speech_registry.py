"""Per-row speech adapter registry, instantiated as ``app.state.stt_registry`` and ``tts_registry``.

Speech rows take no part in profile or embedder invalidation.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from primer.api.registries._per_row import PerRowRegistry
from primer.api.registries.retirement import RETIRE_IDLE_SECONDS
from primer.int.coordinator import InvalidationTopic
from primer.model.provider import SpeechToTextProvider, TextToSpeechProvider


if TYPE_CHECKING:
    from primer.int.asr import ASR
    from primer.int.coordinator import RateLimiter
    from primer.int.secret_provider import SecretProvider
    from primer.int.storage import Storage
    from primer.int.storage_provider import StorageProvider
    from primer.int.tts import TTS


logger = logging.getLogger(__name__)


class SpeechRegistry(PerRowRegistry[Any]):
    """Cache + lifecycle for per-row speech adapter instances."""

    _logger = logger

    def __init__(
        self,
        *,
        storage: "Storage[Any]",
        factory: Callable[[Any], Any],
        label: str = "speech",
        retire_idle_seconds: float = RETIRE_IDLE_SECONDS,
        secret_provider: "SecretProvider | None" = None,
        storage_provider: "StorageProvider | None" = None,
    ) -> None:
        topics = {"tts": InvalidationTopic.TEXT_TO_SPEECH_PROVIDER, "stt": InvalidationTopic.SPEECH_TO_TEXT_PROVIDER}
        super().__init__(
            topic=topics.get(label), label=label, storage=storage, factory=factory,
            retire_idle_seconds=retire_idle_seconds, secret_provider=secret_provider, storage_provider=storage_provider,
        )
        self._base_factory = factory  # kept unwrapped, so a rebind wraps the original rather than a wrapper

    async def get(self, provider_id: str) -> Any:
        """The row's live adapter, cached per id."""
        return await self._get(provider_id)

    def _log_name(self) -> str:
        return f"SpeechRegistry({self._label})"

    def bind_rate_limiter(self, rate_limiter: "RateLimiter") -> None:
        """Wire the factory to a shared limiter so later adapters enforce the row's ``limits.max_concurrency``
        globally.
        """
        base = self._base_factory
        self._factory = lambda row: base(row, rate_limiter=rate_limiter)


def default_stt_factory(
    provider: SpeechToTextProvider, *, rate_limiter: "RateLimiter | None" = None,
) -> "ASR":
    """Construct the ASR adapter for a speech-to-text row."""
    from primer.speech.openai_asr import OpenAIASR

    return OpenAIASR(provider, rate_limiter=rate_limiter)


def default_tts_factory(
    provider: TextToSpeechProvider, *, rate_limiter: "RateLimiter | None" = None,
) -> "TTS":
    """Construct the TTS adapter for a text-to-speech row."""
    from primer.speech.openai_tts import OpenAITTS

    return OpenAITTS(provider, rate_limiter=rate_limiter)


__all__ = ["SpeechRegistry", "default_stt_factory", "default_tts_factory"]
