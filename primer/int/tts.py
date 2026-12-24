"""Text-to-speech providers: :meth:`TTS.stream` yields audio AS IT IS SYNTHESISED (never collect and join, which brings
back the full wait).

Implementations MUST NOT raise on provider failure: they yield one terminal ``SpeechError`` and stop.
"""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator

from primer.model.speech import SpeechError


class TTS(ABC):
    """Provider-agnostic streaming text-to-speech interface."""

    @abstractmethod
    def stream(
        self,
        *,
        model: str,
        text: str,
        voice: str,
        response_format: str = "mp3",
    ) -> AsyncIterator[bytes | SpeechError]:
        """Stream audio chunks for ``text``; implementations are async generators.

        ``voice`` is provider-specific (the caller resolves it); ``mp3`` plays as a chunked stream in browsers, ``pcm``
        suits local devices.
        """

    async def aclose(self) -> None:
        """Release backend resources. Default no-op; implementations
        holding an HTTP pool MUST override. Idempotent."""
        return


__all__ = ["TTS"]
