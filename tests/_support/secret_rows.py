"""Search and speech provider rows whose credential may name a secret, and a build of each."""

from __future__ import annotations

from typing import Any

from pydantic import SecretStr

from primer.api.registries.semantic_search_registry import SemanticSearchRegistry
from primer.api.registries.speech_registry import SpeechRegistry
from primer.model.provider import (
    Limits,
    PgVectorConfig,
    SemanticSearchProvider,
    SemanticSearchProviderType,
    SpeechToTextProvider,
    TextToSpeechProvider,
)

KINDS = ("search", "stt", "tts")
MODELS = {"search": SemanticSearchProvider, "stt": SpeechToTextProvider, "tts": TextToSpeechProvider}


def credential_row(kind: str, credential: str, *, referrer: str | None = None, row_id: str = "row-1") -> Any:
    """The row of ``kind`` with ``credential`` in its password (search) or api key (speech)."""
    if kind == "search":
        return SemanticSearchProvider(
            id=row_id, provider=SemanticSearchProviderType.PGVECTOR, secret_referrer=referrer,
            config=PgVectorConfig(hostname="db.example", database="d", username="u", password=SecretStr(credential)),
        )
    fields: dict[str, Any] = {
        "id": row_id, "provider": "openai", "default_model": "m", "secret_referrer": referrer,
        "config": {"url": "http://speech.example", "api_key": credential}, "limits": Limits(max_concurrency=1),
    }
    if kind == "stt":
        return SpeechToTextProvider(**fields)
    return TextToSpeechProvider(default_voice="v", **fields)


def credential_of(row: Any) -> str:
    """The row's password or api key, as it is held."""
    config = row.config
    return (config.password if hasattr(config, "password") else config.api_key).get_secret_value()


async def build(kind: str, storage_provider: Any, *, secret_provider: Any, factory: Any, row_id: str = "row-1") -> Any:
    """Build the stored row of ``kind`` through its registry, as the app does."""
    storage = storage_provider.get_storage(MODELS[kind])
    wiring = {"secret_provider": secret_provider, "storage_provider": storage_provider}
    if kind == "search":
        return await SemanticSearchRegistry(storage=storage, factory=factory, **wiring).get_provider(row_id)
    return await SpeechRegistry(storage=storage, factory=factory, label=kind, **wiring).get(row_id)


class Built:
    """A stand-in adapter: a search provider is initialised and closed, a speech adapter only held."""

    async def initialize(self) -> None:
        return None

    async def aclose(self) -> None:
        return None
