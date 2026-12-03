"""The docs for the ``speech`` toolset: the singleton active speech config and the draft/type helpers of the STT and TTS forms.

Written from ``primer/api/routers/speech.py``. The active-config GET
synthesises an empty row when nothing is configured (an install with no
speech is a normal steady state), so it never answers not-found. The two
``_test`` routes answer a draft nobody has saved: always HTTP 200,
``{ok: true, ...}`` or ``{ok: false, error}`` in the body, nothing stored.
The error types are the problem slugs the dispatch answers
(``primer/api/errors.py``) in the glossary's words. Example args validate
against the live ``args_schema`` at catalogue build.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

_CONFIG = (
    '{"id":"_active_speech_config","stt_provider_id":"stt-provider-a1b2c3",'
    '"tts_provider_id":"tts-provider-c4d5e6","tts_voice":"af_heart"}'
)

_INTERNAL_500 = (
    "error backend-error: An unexpected error occurred. "
    "The incident has been logged."
)

DOCS: dict[str, ToolDoc] = {
    "get_active_speech_config": ToolDoc(
        purpose="Read the install-wide active speech config: which STT and TTS providers are active and the default voice.",
        when=(
            "Use when you need to know which speech backends calls go "
            "through; to change them, use put_active_speech_config. An "
            "install with no speech configured answers an empty row, not "
            "an error."
        ),
        returns=(
            "{id, stt_provider_id, tts_provider_id, tts_voice}: the "
            "provider ids active for transcription and synthesis (null "
            "when unset) and the install-wide default voice."
        ),
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the row",
            ),
        ),
        examples=(
            ToolExample(args={}, returns=_CONFIG),
            ToolExample(args={}, returns=_INTERNAL_500),
        ),
    ),
    "put_active_speech_config": ToolDoc(
        purpose="Replace the install-wide active speech config in full.",
        when=(
            "Use when you are switching which STT or TTS provider speech "
            "calls go through, or setting the install-wide default voice; "
            "each field may be null to unset it. Admin only."
        ),
        returns=(
            "the stored config: {id, stt_provider_id, tts_provider_id, "
            "tts_voice}."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "a referenced provider id names no saved provider, or "
                    "the body does not match the config's shape"
                ),
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while writing the row",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "stt_provider_id": "stt-provider-a1b2c3",
                        "tts_provider_id": "tts-provider-c4d5e6",
                        "tts_voice": "af_heart",
                    }
                },
                returns=_CONFIG,
            ),
            ToolExample(
                args={
                    "body": {
                        "stt_provider_id": 42,
                        "tts_provider_id": None,
                        "tts_voice": None,
                    }
                },
                returns="error validation-error: One or more request parameters or body fields failed validation.",
            ),
        ),
    ),
    "test_stt_provider": ToolDoc(
        purpose="Test a draft speech-to-text config with a live round trip of its model list.",
        when=(
            "Use when you want to verify a half-filled STT form before "
            "creating the row; the draft needs only config (a url and an "
            "optional api_key), the rest of the row is neither read nor "
            "validated. Admin only."
        ),
        returns=(
            "{ok, models}: the model names the endpoint's model list "
            "answers; a draft without a usable url, or a server that "
            "refuses, answers {ok: false, error}."
        ),
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while running the probe",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body is missing or is not an object",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "provider": "openai",
                        "config": {"url": "http://asr.local:8006/v1"},
                    }
                },
                returns='{"ok":true,"models":["whisper-1","whisper-large"]}',
            ),
            ToolExample(
                args={"body": {"config": {}}},
                returns=(
                    '{"ok":false,"error":"invalid draft: 1 validation error '
                    'for SpeechToTextConfig\\nurl\\n  Field required '
                    '[type=missing, input_type=dict]"}'
                ),
            ),
            ToolExample(
                args={"body": {}},
                returns=_INTERNAL_500,
            ),
        ),
    ),
    "test_tts_provider": ToolDoc(
        purpose="Test a draft text-to-speech config with a live round trip of its voice list, falling back to its model list.",
        when=(
            "Use when you want to verify a half-filled TTS form before "
            "creating the row; the draft needs only config (a url and an "
            "optional api_key), the rest of the row is neither read nor "
            "validated. Admin only."
        ),
        returns=(
            "{ok, voices}: the voice names the endpoint answers; a draft "
            "without a usable url, or a server that refuses, answers "
            "{ok: false, error}."
        ),
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while running the probe",
            ),
            ToolErrorDoc(
                type="validation-error",
                meaning="the body is missing or is not an object",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "body": {
                        "provider": "openai",
                        "config": {"url": "http://tts.local:8004/v1"},
                    }
                },
                returns='{"ok":true,"voices":["af_heart","af_bella","am_michael"]}',
            ),
            ToolExample(
                args={"body": {"config": {}}},
                returns=(
                    '{"ok":false,"error":"invalid draft: 1 validation error '
                    'for TextToSpeechConfig\\nurl\\n  Field required '
                    '[type=missing, input_type=dict]"}'
                ),
            ),
            ToolExample(
                args={"body": {}},
                returns=_INTERNAL_500,
            ),
        ),
    ),
    "list_stt_types": ToolDoc(
        purpose="List the provider-type metadata for the speech-to-text form: one entry per kind and the fields it takes.",
        when=(
            "Use when you are registering a new speech-to-text provider "
            "and need the field shape to fill in (openai is the only "
            "kind); to probe a half-filled config, use test_stt_provider."
        ),
        returns=(
            "one entry per kind: {label, config_fields, row_fields, "
            "discoverable, limits}, each config field with its key, label, "
            "type and required flag; limits flags that every row carries a "
            "limits block."
        ),
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while building the metadata",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"openai":{"label":"OpenAI-compatible",'
                    '"config_fields":[{"key":"url","label":"url",'
                    '"type":"url","required":true},"api_key"],'
                    '"row_fields":[{"key":"default_model","label":"default_model",'
                    '"required":true}],"discoverable":false,"limits":true}}'
                ),
            ),
            ToolExample(args={}, returns=_INTERNAL_500),
        ),
    ),
    "list_tts_types": ToolDoc(
        purpose="List the provider-type metadata for the text-to-speech form: one entry per kind and the fields it takes.",
        when=(
            "Use when you are registering a new text-to-speech provider "
            "and need the field shape to fill in (openai is the only "
            "kind); to probe a half-filled config, use test_tts_provider."
        ),
        returns=(
            "one entry per kind: {label, config_fields, row_fields, "
            "discoverable, limits}, each config field with its key, label, "
            "type and required flag; limits flags that every row carries a "
            "limits block."
        ),
        errors=(
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while building the metadata",
            ),
        ),
        examples=(
            ToolExample(
                args={},
                returns=(
                    '{"openai":{"label":"OpenAI-compatible",'
                    '"config_fields":[{"key":"url","label":"url",'
                    '"type":"url","required":true},"api_key"],'
                    '"row_fields":[{"key":"default_model","label":"default_model",'
                    '"required":true},{"key":"default_voice","label":"default_voice",'
                    '"required":true}],"discoverable":false,"limits":true}}'
                ),
            ),
            ToolExample(args={}, returns=_INTERNAL_500),
        ),
    ),
}
