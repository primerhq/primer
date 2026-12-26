"""Speech round trip through the real routers against a stub provider speaking the OpenAI audio shape on localhost."""

from __future__ import annotations

import asyncio
import contextlib
import json

import pytest
import uvicorn
from fastapi import FastAPI, Request
from starlette.responses import JSONResponse, StreamingResponse


# Per-chunk payload for the streaming stub; see _chunks below.
_CHUNK_BYTES = 64 * 1024


def _stub_app() -> FastAPI:
    app = FastAPI()

    @app.get("/v1/models")
    async def models() -> dict:
        return {"data": [{"id": "stub-asr"}, {"id": "stub-tts"}]}

    @app.get("/v1/audio/voices")
    async def voices() -> dict:
        return {"voices": ["stub_voice"]}

    @app.post("/v1/audio/transcriptions")
    async def transcriptions(request: Request) -> JSONResponse:
        form = await request.form()
        upload = form["file"]
        return JSONResponse({"text": f"heard {upload.filename}"})

    @app.post("/v1/audio/speech")
    async def speech(request: Request) -> StreamingResponse:
        body = json.loads(await request.body())
        assert body["response_format"] == "mp3"

        async def _chunks():
            # Each chunk must be its own delivery: small chunks coalesce into one TCP segment and hide a buffering
            # proxy.
            for index in range(3):
                await asyncio.sleep(0.05)
                yield b"ID3" + bytes([index]) + b"\0" * _CHUNK_BYTES

        return StreamingResponse(_chunks(), media_type="audio/mpeg")

    return app


@pytest.fixture
async def stub_provider():
    config = uvicorn.Config(_stub_app(), host="127.0.0.1", port=8791, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)
    try:
        yield "http://127.0.0.1:8791/v1"
    finally:
        server.should_exit = True
        with contextlib.suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_transcription_round_trip(client, api_prefix, stub_provider) -> None:
    await client.post(
        f"{api_prefix}/stt_providers",
        json={
            "id": "e2e-stt",
            "provider": "openai",
            "default_model": "stub-asr",
            "config": {"url": stub_provider},
            "limits": {"max_concurrency": 1},
        },
    )
    await client.put(
        f"{api_prefix}/speech_active_config", json={"stt_provider_id": "e2e-stt"},
    )

    r = await client.post(
        f"{api_prefix}/audio/transcriptions",
        files={"file": ("clip.wav", b"RIFFdata", "audio/wav")},
    )
    assert r.status_code == 200, r.text
    assert r.json()["text"] == "heard clip.wav"


@pytest.mark.asyncio
async def test_speech_round_trips_and_declares_no_buffering(
    client, api_prefix, stub_provider
) -> None:
    """The synthesis round trip keeps every byte, and the response tells intermediaries not to buffer it.

    Chunk timing is not asserted: the transport may coalesce.
    """
    await client.post(
        f"{api_prefix}/tts_providers",
        json={
            "id": "e2e-tts",
            "provider": "openai",
            "default_model": "stub-tts",
            "default_voice": "stub_voice",
            "config": {"url": stub_provider},
            "limits": {"max_concurrency": 1},
        },
    )
    await client.put(
        f"{api_prefix}/speech_active_config", json={"tts_provider_id": "e2e-tts"},
    )

    body = b""
    async with client.stream(
        "POST", f"{api_prefix}/audio/speech", json={"input": "hello"},
    ) as response:
        assert response.status_code == 200
        assert response.headers["x-accel-buffering"] == "no"
        async for chunk in response.aiter_bytes():
            body += chunk

    assert body.startswith(b"ID3")
    # Every chunk, in order and unchanged.
    assert len(body) == 3 * (4 + _CHUNK_BYTES), len(body)
    for index in range(3):
        at = index * (4 + _CHUNK_BYTES)
        assert body[at:at + 4] == b"ID3" + bytes([index]), index


@pytest.mark.asyncio
async def test_capabilities_reports_both_families(client, api_prefix, stub_provider) -> None:
    r = await client.get(f"{api_prefix}/capabilities")
    assert r.status_code == 200, r.text
    assert set(r.json()["speech"]) == {"stt_configured", "tts_configured"}


@pytest.mark.asyncio
async def test_a_partial_draft_is_tested_from_its_connection_fields(
    client, api_prefix, stub_provider
) -> None:
    """The Register overlay's Next posts only the endpoint; the routers probe the stub and nothing is stored."""
    asr = await client.post(
        f"{api_prefix}/stt_providers/_test", json={"config": {"url": stub_provider}},
    )
    assert asr.status_code == 200, asr.text
    assert asr.json() == {"ok": True, "models": ["stub-asr", "stub-tts"]}

    tts = await client.post(
        f"{api_prefix}/tts_providers/_test", json={"config": {"url": stub_provider}},
    )
    assert tts.status_code == 200, tts.text
    assert tts.json() == {"ok": True, "voices": ["stub_voice"]}

    # With no endpoint the answer names the missing field and probes nothing.
    bare = await client.post(f"{api_prefix}/stt_providers/_test", json={"config": {}})
    assert bare.status_code == 200, bare.text
    assert bare.json()["ok"] is False
    assert "invalid draft" in bare.json()["error"] and "url" in bare.json()["error"]
