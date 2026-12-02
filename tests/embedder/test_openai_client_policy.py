"""CV-2: the OpenAI embedder's SDK client follows the row's timeout policy, and the SDK itself never retries: the adapter's own loop (``OpenAIEmbedder.embed``) owns the row's ``max_retries``."""

from __future__ import annotations

import httpx

from primer.embedder.openai import OpenAIEmbedder
from primer.model.provider import EmbeddingProvider

KEY = "sk-live-SECRET-0123456789"


def _row(**limits) -> EmbeddingProvider:
    return EmbeddingProvider(
        id="e1", provider="openai", models=[{"name": "m"}],
        config={"url": "http://emb.internal:9000/v1", "api_key": KEY, "flavor": "other"},
        limits={"max_concurrency": 1, **limits},
    )


def test_the_client_never_retries_on_its_own():
    """The client is built with ``max_retries=0`` whatever the row says: the
    row's ``max_retries`` is replayed by ``embed`` itself (with the slot
    released across the backoff), and a second retry policy inside the SDK
    would multiply the attempts (the TTS W50 finding)."""
    assert OpenAIEmbedder(_row(max_retries=0))._get_client().max_retries == 0
    assert OpenAIEmbedder(_row(max_retries=5))._get_client().max_retries == 0
    assert OpenAIEmbedder(_row())._get_client().max_retries == 0, (
        "the adapter owns the row's retry policy; the SDK is never the second one"
    )


def test_the_client_reads_for_the_rows_request_timeout():
    timeout = OpenAIEmbedder(_row(request_timeout_seconds=20))._get_client().timeout
    assert isinstance(timeout, httpx.Timeout) and timeout.read == 20
    assert OpenAIEmbedder(_row())._get_client().timeout.read == 300.0, "the row's default, not the SDK's 600 s"
    # D-A3-04: disabling the bound is a write only while a generation
    # deadline stays on, so the total budget carries it (the embedder
    # client never reads it).
    assert OpenAIEmbedder(_row(request_timeout_seconds=None, total_timeout_seconds=300.0))._get_client().timeout.read is None, "None disables the bound, as the limits document"


def test_the_connect_phase_follows_the_rows_connect_timeout():
    assert OpenAIEmbedder(_row(connect_timeout_seconds=7))._get_client().timeout.connect == 7
