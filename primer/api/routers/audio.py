"""Server-side speech proxy, so browser code never sees provider auth or CORS.

Transcription is multipart in, JSON out; synthesis is JSON in, chunked audio out.
"""

from __future__ import annotations

from primer.api.route_tools import route_tool

import logging
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile

from primer.api.errors import common_responses
from primer.llm._failure import scrubbed_event_text
from primer.api.routers.speech import read_active_speech_config
from primer.model.provider import SpeechToTextProvider
from primer.model.speech import SpeechError
from collections.abc import AsyncIterator
from pydantic import BaseModel, Field
from starlette.responses import StreamingResponse
from primer.model.agent import Agent
from primer.model.provider import TextToSpeechProvider
from primer.speech.resolution import resolve_tts_voice
from fastapi import Query
from primer.speech.discovery import list_models, list_voices
from primer.secret.placeholders import resolve_row
from primer.secret.references import referrer_identity


logger = logging.getLogger(__name__)

audio_router = APIRouter(tags=["audio"])


def _speech_error_http(err: SpeechError) -> HTTPException:
    """Retriable provider states become 503; hard failures become 502."""
    return HTTPException(
        status_code=503 if err.retriable else 502,
        detail={
            "error": err.code,
            "message": err.message,
            "retriable": err.retriable,
        },
    )


async def _stt_context(request: Request):
    """Resolve (row, adapter) for the active speech-to-text provider."""
    active = await read_active_speech_config(request)
    provider_id = active.stt_provider_id
    if not provider_id:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "stt_not_configured",
                "message": (
                    "no speech-to-text provider is active; set one in the "
                    "provider catalog"
                ),
            },
        )
    storage = request.app.state.storage_provider.get_storage(SpeechToTextProvider)
    row = await storage.get(provider_id)
    if row is None:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "stt_not_configured",
                "message": (
                    f"active speech-to-text provider {provider_id!r} no longer "
                    "exists"
                ),
            },
        )
    adapter = await request.app.state.stt_registry.get(provider_id)
    return row, adapter


@audio_router.post(
    "/audio/transcriptions",
    responses=common_responses(502, 503),
    summary=(
        "Transcribe an uploaded audio segment through the active "
        "speech-to-text provider. Multipart in, JSON out."
    ),
)
@route_tool(scoped_id="audio__transcribe_audio")
async def transcribe_audio(
    request: Request,
    file: UploadFile = File(..., description="Audio segment to transcribe."),
    model: str | None = Form(default=None),
    language: str | None = Form(default=None),
) -> dict[str, Any]:
    row, adapter = await _stt_context(request)
    audio = await file.read()
    result = await adapter.transcribe(
        model=model or row.default_model,
        audio=audio,
        filename=file.filename or "audio.wav",
        mimetype=file.content_type or "audio/wav",
        language=language,
    )
    if isinstance(result, SpeechError):
        raise _speech_error_http(result)
    return {"text": result.text}


# Container to media type. mp3 is the browser default because it decodes
# as a chunked stream in every modern <audio> element.
_MEDIA_TYPES = {
    "mp3": "audio/mpeg",
    "opus": "audio/opus",
    "aac": "audio/aac",
    "flac": "audio/flac",
    "wav": "audio/wav",
    "pcm": "audio/pcm",
}


#: Longest ``input`` forwarded, 25x the lowest documented backend limit (OpenAI's 4096): it only bounds abuse.
SPEECH_INPUT_MAX_CHARS = 100_000


class _SpeechBody(BaseModel):
    input: str = Field(..., min_length=1, max_length=SPEECH_INPUT_MAX_CHARS, description="Text to speak.")
    agent_id: str | None = Field(
        default=None,
        description="When set, the agent's tts_voice overrides the default.",
    )
    voice: str | None = Field(
        default=None, description="Explicit voice, beating every default.",
    )
    model: str | None = Field(default=None, description="Synthesis model.")
    response_format: str = Field(default="mp3", description="Audio container.")


class SpeechStreamBroken(Exception):
    """The provider failed after the response started: raised so the chunked response aborts instead of ending
    cleanly.
    """


async def _pump_audio(
    agen: AsyncIterator[bytes | SpeechError], first: bytes,
) -> AsyncIterator[bytes]:
    """Yield provider chunks THROUGH as they arrive; ``first`` was pulled already to choose the HTTP status.

    Collecting the rest would bring back the whole synthesis wait (a test pins this).
    """
    yield first
    async for item in agen:
        if isinstance(item, SpeechError):
            logger.warning(
                "audio.speech: provider error mid-stream: %s: %s",
                item.code,
                item.message,
            )
            raise SpeechStreamBroken(f"speech stream broken mid-response: {item.code}")
        yield item


async def _resolve_voice(request: Request, body: _SpeechBody, row) -> str | None:
    if body.voice:
        return body.voice
    agent_voice: str | None = None
    if body.agent_id:
        storage = request.app.state.storage_provider.get_storage(Agent)
        agent = await storage.get(body.agent_id)
        agent_voice = getattr(agent, "tts_voice", None) if agent is not None else None
    active = await read_active_speech_config(request)
    return resolve_tts_voice(
        agent_tts_voice=agent_voice,
        active_voice=active.tts_voice,
        provider_default_voice=row.default_voice,
    )


@audio_router.post(
    "/audio/speech",
    responses=common_responses(502, 503),
    summary=(
        "Synthesise speech through the active text-to-speech provider. "
        "JSON in, chunked audio out as it is synthesised."
    ),
)
@route_tool(scoped_id="audio__synthesize_speech")
async def synthesize_speech(
    request: Request, body: _SpeechBody,
) -> StreamingResponse:
    active = await read_active_speech_config(request)
    provider_id = active.tts_provider_id
    if not provider_id:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "tts_not_configured",
                "message": (
                    "no text-to-speech provider is active; set one in the "
                    "provider catalog"
                ),
            },
        )
    storage = request.app.state.storage_provider.get_storage(TextToSpeechProvider)
    row = await storage.get(provider_id)
    if row is None:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "tts_not_configured",
                "message": (
                    f"active text-to-speech provider {provider_id!r} no longer "
                    "exists"
                ),
            },
        )
    adapter = await request.app.state.tts_registry.get(provider_id)
    voice = await _resolve_voice(request, body, row)

    agen = adapter.stream(
        model=body.model or row.default_model,
        text=body.input,
        voice=voice or row.default_voice,
        response_format=body.response_format,
    ).__aiter__()

    # Pull exactly one item, so a failure before the stream can still choose a status code.
    first: bytes | SpeechError | None = None
    async for item in agen:
        first = item
        break
    if isinstance(first, SpeechError):
        raise _speech_error_http(first)
    if first is None:
        raise HTTPException(
            status_code=502,
            detail={
                "error": "empty_synthesis",
                "message": "the provider returned no audio",
                "retriable": False,
            },
        )

    return StreamingResponse(
        _pump_audio(agen, first),
        media_type=_MEDIA_TYPES.get(
            body.response_format, "application/octet-stream",
        ),
        headers={
            # A reverse proxy or ASGI layer that buffers erases streaming
            # entirely; this is the pair that turns it off.
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


def _api_key_of(config) -> str | None:
    secret = getattr(config, "api_key", None)
    return secret.get_secret_value() if secret is not None else None


async def _probe(request: Request, coro_factory, row, label: str) -> list[str]:
    """One advisory enumeration probe, ``[]`` on any failure; logged with the row's credentials masked."""
    url = str(row.config.url)
    site = f"{label} provider {row.id!r}"
    try:
        # As the adapter is built: the row's references resolve as its recorded person. Rebound, so the log masks them.
        identity = await referrer_identity(row, request.app.state.storage_provider, site=site)
        row = await resolve_row(row, getattr(request.app.state, "secret_provider", None), identity=identity, site=site)
        return await coro_factory(url=url, api_key=_api_key_of(row.config))
    except Exception as exc:  # noqa: BLE001 -- advisory path
        logger.warning("audio enumeration probe failed: %s", scrubbed_event_text(f"{url}: {exc}", row))
        return []


@audio_router.get(
    "/audio/models",
    summary=(
        "List the models the active speech providers currently offer, per "
        "family. Feeds the catalog's model pickers."
    ),
)
@route_tool(scoped_id="audio__list_audio_models")
async def list_audio_models(request: Request) -> dict[str, list[str]]:
    active = await read_active_speech_config(request)
    out: dict[str, list[str]] = {"stt": [], "tts": []}
    sp = request.app.state.storage_provider
    if active.stt_provider_id:
        row = await sp.get_storage(SpeechToTextProvider).get(active.stt_provider_id)
        if row is not None:
            out["stt"] = await _probe(request, list_models, row, "stt")
    if active.tts_provider_id:
        row = await sp.get_storage(TextToSpeechProvider).get(active.tts_provider_id)
        if row is not None:
            out["tts"] = await _probe(request, list_models, row, "tts")
    return out


@audio_router.get(
    "/audio/voices",
    summary=(
        "List the voices a text-to-speech provider offers. Defaults to the "
        "active provider; pass provider_id to inspect another row."
    ),
)
@route_tool(scoped_id="audio__list_audio_voices")
async def list_audio_voices(
    request: Request,
    provider_id: str | None = Query(default=None),
) -> dict[str, list[str]]:
    target = provider_id
    if target is None:
        active = await read_active_speech_config(request)
        target = active.tts_provider_id
    if not target:
        return {"voices": []}
    storage = request.app.state.storage_provider.get_storage(TextToSpeechProvider)
    row = await storage.get(target)
    if row is None:
        return {"voices": []}
    return {
        "voices": await _probe(request, list_voices, row, "tts")
    }


__all__ = ["audio_router"]
