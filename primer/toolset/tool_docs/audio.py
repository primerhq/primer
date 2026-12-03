"""The docs for the ``audio`` toolset: the install-wide speech operations over the active providers.

Written from ``primer/api/routers/audio.py``. The operations use the
providers the active speech config names: with no active provider they
answer ``unavailable`` (a 503), and a provider that fails or answers
nothing maps to a ``provider-error`` (a 502). The two list tools probe
their provider and degrade to an empty list on any failure, so their only
error is an internal one. The error types are the problem slugs the
dispatch answers (``primer/api/errors.py``) in the glossary's words.
Example args validate against the live ``args_schema`` at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

_INTERNAL_500 = (
    "error backend-error: An unexpected error occurred. "
    "The incident has been logged."
)

DOCS: dict[str, ToolDoc] = {
    "synthesize_speech": ToolDoc(
        purpose="Synthesise speech through the active text-to-speech provider.",
        when=(
            "Use when you need spoken audio for a text; the voice is the "
            "one named in the body, else the agent's, else the "
            "install-wide default, else the provider row's; the model is "
            "the one named in the body or the row's default. Set an active "
            "provider with put_active_speech_config first."
        ),
        returns=(
            "the audio bytes of the answer, base64 encoded, with its "
            "media type in content_type: {content_type, body_base64} "
            "(mp3 by default). It is not JSON."
        ),
        errors=(
            ToolErrorDoc(
                type="unavailable",
                meaning=(
                    "no text-to-speech provider is active, or the active "
                    "row no longer exists"
                ),
            ),
            ToolErrorDoc(
                type="provider-error",
                meaning=(
                    "the provider refused the synthesis, or it produced no "
                    "audio at all"
                ),
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the input text is missing, empty, or over 100000 characters",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "input": "Good evening, this is the primer health check.",
                        "voice": "af_heart",
                    }
                },
                returns=(
                    '{"content_type":"audio/mpeg","body_base64":'
                    '"SUQzBAAAAAAAI1VTUFNVVVNQAADIi9bI0dHfAAABSkxh..."}'
                ),
            ),
            ToolExample(
                args={
                    "body": {
                        "input": "Good evening, this is the primer health check.",
                    }
                },
                returns=(
                    "error unavailable: no text-to-speech provider is "
                    "active; set one in the provider catalog"
                ),
            ),
        ),
    ),
    "transcribe_audio": ToolDoc(
        purpose="Transcribe an uploaded audio segment through the active speech-to-text provider.",
        when=(
            "Use when you have audio and need its words; the file is base64 "
            "in the body, and the model is the one named in the body or the "
            "row's default. Set an active provider with "
            "put_active_speech_config first."
        ),
        returns="{text}: the words the provider read from the audio.",
        errors=(
            ToolErrorDoc(
                type="unavailable",
                meaning=(
                    "no speech-to-text provider is active, or the active "
                    "row no longer exists"
                ),
            ),
            ToolErrorDoc(
                type="provider-error",
                meaning="the provider refused the transcription or failed on the audio",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the audio file is missing from the request",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "file": "UklGRiQAAABXQVZFZm10IBAAAAABAAEAgI"
                        "yAIAAxAEAREWQ...",
                    }
                },
                returns='{"text":"Good evening, this is the primer health check."}',
            ),
            ToolExample(
                args={
                    "body": {
                        "file": "UklGRiQAAABXQVZFZm10IBAAAAABAAEAgI"
                        "yAIAAxAEAREWQ...",
                        "language": "en",
                    }
                },
                returns=(
                    "error unavailable: no speech-to-text provider is "
                    "active; set one in the provider catalog"
                ),
            ),
        ),
    ),
    "list_audio_models": ToolDoc(
        purpose="List the models the active speech providers currently offer, per family.",
        when=(
            "Use when you need the model names to pick for the pickers of "
            "the provider catalog; a provider that is down leaves its "
            "family's list empty instead of failing the call."
        ),
        returns=(
            "{stt, tts}: the model names each active provider lists now; "
            "an empty list when a family has no active provider, or when "
            "its probe failed."
        ),
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while running the probes",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns='{"stt":["whisper-1","whisper-large"],"tts":["kokoro"]}',
            ),
            ToolExample(args={}, returns=_INTERNAL_500),
        ),
    ),
    "list_audio_voices": ToolDoc(
        purpose="List the voices a text-to-speech provider offers, defaulting to the active one.",
        when=(
            "Use when you need the voice names for a picker or a default; "
            "pass provider_id to inspect a row that is not the active "
            "one; a provider that is down leaves the list empty instead "
            "of failing the call."
        ),
        returns=(
            "{voices}: the voice names the provider answers; an empty list "
            "when no provider is active, when the named row does not "
            "exist, or when the probe failed."
        ),
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while running the probe",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns='{"voices":["af_heart","af_bella","am_michael"]}',
            ),
            ToolExample(
                args={"provider_id": "tts-provider-c4d5e6"},
                returns='{"voices":["af_heart","af_bella"]}',
            ),
            ToolExample(args={}, returns=_INTERNAL_500),
        ),
    ),
}
