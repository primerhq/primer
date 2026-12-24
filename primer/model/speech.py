"""Speech value types and the install-wide default-providers row (:class:`ActiveSpeechConfig`).

ASR and TTS adapters report provider failure by returning (or yielding) a :class:`SpeechError`, never by raising.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from primer.model.common import Identifiable


# Reserved, non-CRUD singleton row id (underscore prefix).
ACTIVE_SPEECH_CONFIG_ID = "_active_speech_config"

# The provider is up but its model is still loading: retriable (ASR returns 503 for ~10 s, vLLM-class services for
# minutes).
WARMING_UP_CODE = "warming_up"


class Transcription(BaseModel):
    """One transcription result. ``text`` is the whole record; audio is
    ephemeral and never persisted."""

    text: str = Field(default="", description="Transcribed text.")


class SpeechError(BaseModel):
    """Terminal error value returned or yielded by a speech adapter."""

    code: str = Field(..., description="Stable machine-readable error code.")
    message: str = Field(..., description="Human-readable detail.")
    retriable: bool = Field(
        default=False,
        description=(
            "True when the caller should back off and try again, e.g. the "
            "provider is still loading its model."
        ),
    )


class ActiveSpeechConfig(Identifiable):
    """Singleton row at id :data:`ACTIVE_SPEECH_CONFIG_ID`.

    ``GET /v1/speech_active_config`` reads it and ``PUT`` replaces it.
    Every field is optional: an install with no speech providers is a
    normal steady state, not a broken bootstrap, so the GET synthesises
    an empty row rather than reporting 503.
    """

    stt_provider_id: str | None = Field(
        default=None,
        description="Default SpeechToTextProvider id, or None when unset.",
    )
    tts_provider_id: str | None = Field(
        default=None,
        description="Default TextToSpeechProvider id, or None when unset.",
    )
    tts_voice: str | None = Field(
        default=None,
        description=(
            "Install-wide default voice. Overridden per agent by "
            "``Agent.tts_voice``; falls back to the provider row's "
            "``default_voice`` when unset."
        ),
    )


__all__ = [
    "ACTIVE_SPEECH_CONFIG_ID",
    "ActiveSpeechConfig",
    "SpeechError",
    "Transcription",
    "WARMING_UP_CODE",
]
