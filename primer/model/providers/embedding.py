"""Embedding (vector-embedding) provider configuration.

Defines :class:`EmbeddingProvider` and the discriminated set of backend
connection configs it can carry. ``GoogleConfig`` (the Gemini connection
shape) is shared with the LLM family and imported from there.
"""

from __future__ import annotations

from enum import Enum
from typing import ClassVar

from pydantic import BaseModel, Field, model_validator

from primer.model.access import Grantable
from primer.model.common import Identifiable
from primer.model.providers._shared import ApiKeySecret, Limits, _HttpApiKeyConfig
from primer.model.providers.llm import GoogleConfig


class EmbeddingProviderType(str, Enum):
    """Supported embedding provider backends.

    The string value is what gets serialized in configuration files, so it
    must remain stable across releases.
    """

    HUGGINGFACE = "huggingface"
    OPENAI = "openai"
    GEMINI = "gemini"


class OpenAIEmbeddingFlavor(str, Enum):
    """Which OpenAI-compatible embedding server is on the other end of the wire.

    The wire protocol is the same across these flavors (the official
    ``openai`` SDK speaks to all of them) but server-side expectations
    differ enough that the adapter benefits from knowing which one it
    is talking to. Examples of flavor-specific behavior:

    * Real OpenAI rejects empty ``api_key`` with 401.
    * LM Studio tolerates empty ``api_key`` (unauthenticated by default)
      but accepts non-empty keys (e.g. for a reverse proxy that enforces
      its own auth).

    Use :attr:`OTHER` for any OpenAI-compatible embedding endpoint that
    is not explicitly modelled — the adapter will treat it conservatively
    and require an api_key.
    """

    OPENAI = "openai"
    LMSTUDIO = "lmstudio"
    VLLM = "vllm"
    OTHER = "other"


class OpenAIConfig(_HttpApiKeyConfig):
    """Connection settings for the OpenAI embedding provider.

    Carries a :attr:`flavor` discriminator so the adapter can apply
    server-specific quirk handling (e.g. tolerate empty ``api_key``
    for LM Studio) without proliferating enum variants on
    :class:`EmbeddingProviderType` for every OpenAI-compatible endpoint.
    """

    flavor: OpenAIEmbeddingFlavor = Field(
        default=OpenAIEmbeddingFlavor.OTHER,
        description=(
            "Identifies which OpenAI-compatible server is on the other "
            "end so the adapter can apply flavor-specific behavior. "
            "Defaults to OTHER, which applies no server-specific "
            "optimisations and does not require an api_key (self-hosted "
            "OpenAI-compatible servers are commonly unauthenticated)."
        ),
    )


class HuggingFaceConfig(BaseModel):
    """Connection settings for the HuggingFace embedding provider."""

    token: ApiKeySecret | None = Field(
        default=None,
        description=(
            "Optional HuggingFace token, needed only for a gated repository. A public local model such as "
            "``sentence-transformers/all-MiniLM-L6-v2`` needs none (as for ``HuggingFaceCrossEncoderConfig``)."
        ),
    )


class EmbeddingModel(BaseModel):
    """A single embedding model exposed by a provider.

    Carries only the provider-side model identifier. Vector
    dimensionality is intentionally NOT recorded here -- it is learned
    by the indexing pipeline at run time from the
    actual length of the first chunk's embedding vector and propagated
    to :meth:`primer.int.VectorStore.create_collection`. Recording the
    dimension twice (registry + actual) was a redundancy that could
    silently drift; deferring the answer to ingestion time keeps the
    registry schema-free.
    """

    name: str = Field(
        ...,
        min_length=1,
        description="Provider-side model identifier (e.g. 'text-embedding-3-small').",
    )


class EmbeddingProvider(Grantable, Identifiable):
    """A configured embedding provider entry.

    One ``EmbeddingProvider`` describes a single vector-embedding backend the
    application can route requests to. The ``id`` (inherited from
    :class:`Identifiable`) is a user-chosen handle; the ``config`` field is
    a discriminated set of provider-specific configurations; the matching
    variant must agree with ``provider``.
    """

    _id_prefix: ClassVar[str] = "embedding-provider"

    provider: EmbeddingProviderType = Field(
        ...,
        description="Which embedding provider backend this entry targets.",
    )
    models: list[EmbeddingModel] = Field(
        ...,
        min_length=1,
        description="Models permitted on this provider; must contain at least one.",
    )
    config: OpenAIConfig | HuggingFaceConfig | GoogleConfig = Field(
        ...,
        description="Backend-specific connection configuration; must match ``provider``.",
    )
    limits: Limits = Field(
        ...,
        description="Rate-limit settings enforced when calling this provider.",
    )
    secret_referrer: str | None = Field(
        default=None,
        description=(
            "The user id of the person who last wrote a ${secret:NAME} reference into this row (spec 5.3). "
            "Server-set by the write hook when a new or changed reference is written (a request body cannot "
            "choose it); shown on read. The row's references resolve as this person's live account, loaded at "
            "every build; None on rows written before this change: they resolve as nobody."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_config_to_provider(cls, data: object) -> object:
        """Pre-validate: ``config`` becomes an instance of the concrete config class the ``provider`` names.

        ``config`` is a plain union and pydantic's smart mode keeps the member that sets the most fields, whatever ``provider`` says: an ``openai`` row with an invalid or
        missing url failed ``OpenAIConfig`` and was left with another member (``GoogleConfig``, the url dropped), so a row with no endpoint could be saved; a
        ``huggingface`` row with only a url validated as an ``OpenAIConfig``. Keyed by the provider, a dict is parsed by the config class's own validation and the error is that
        class's own, at the field (``url``: the ``loc`` of an error raised in a before-validator is the config class's, as ``LLMProvider``'s is). A config OBJECT of
        another class is refused by name: it used to pass through the union as it was. Rows main stored with the wrong shape are repaired by migration 8
        (``primer/storage/migrations/m008_embedding_provider_repair.py``). ``LLMProvider`` has the same validator for the same reason. An unknown provider is left to the
        ``provider`` field's own error.
        """
        if not isinstance(data, dict):
            return data
        config = data.get("config")
        if not isinstance(config, (dict, BaseModel)):
            return data
        provider = data.get("provider")
        try:
            kind = provider if isinstance(provider, EmbeddingProviderType) else EmbeddingProviderType(provider)
        except ValueError:
            return data
        config_cls: type[BaseModel] = {
            EmbeddingProviderType.OPENAI: OpenAIConfig,
            EmbeddingProviderType.HUGGINGFACE: HuggingFaceConfig,
            EmbeddingProviderType.GEMINI: GoogleConfig,
        }[kind]
        if isinstance(config, BaseModel):
            if not isinstance(config, config_cls):
                raise ValueError(f"config for provider {kind.value!r} must be a {config_cls.__name__}, not a {type(config).__name__}")
            return data
        return {**data, "config": config_cls.model_validate(config)}
