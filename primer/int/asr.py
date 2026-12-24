"""Speech-to-text providers: bound to one provider row, ``model`` chosen per call.

Implementations MUST NOT raise on provider failure: they RETURN a ``SpeechError``, whose ``retriable`` tells warming up
from a hard failure.
"""

from abc import ABC, abstractmethod

from primer.model.speech import SpeechError, Transcription


class ASR(ABC):
    """Provider-agnostic speech-to-text interface."""

    @abstractmethod
    async def transcribe(
        self,
        *,
        model: str,
        audio: bytes,
        filename: str,
        mimetype: str,
        language: str | None = None,
    ) -> Transcription | SpeechError:
        """Transcribe one audio segment (the caller cuts long recordings).

        Send the file part as a ``(filename, fileobj, mimetype)`` triple, or some servers reject it or guess the
        container wrong.
        """

    async def aclose(self) -> None:
        """Release backend resources. Default no-op; implementations
        holding an HTTP pool MUST override. Idempotent."""
        return


__all__ = ["ASR"]
