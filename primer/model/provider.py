"""Re-export facade for the models in :mod:`primer.model.providers`, so ``from primer.model.provider import X`` keeps
working.
"""

from __future__ import annotations

# Old third-party and stdlib re-exports, kept so this module's public names do not change.
from enum import Enum  # noqa: F401
from pathlib import Path  # noqa: F401
from typing import ClassVar, Literal  # noqa: F401

from pydantic import (  # noqa: F401
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    PositiveInt,
    SecretStr,
    model_validator,
)

from primer.model.common import Identifiable  # noqa: F401

# Every name below, private bases included, must stay importable from this module.
from primer.model.providers._shared import (  # noqa: F401
    Limits,
    _HttpApiKeyConfig,
)
from primer.model.providers.artifact import (  # noqa: F401
    ArtifactStorageProvider,
    ArtifactStorageProviderType,
    DbArtifactConfig,
    FilesystemArtifactConfig,
    S3ArtifactConfig,
)
from primer.model.providers.cross_encoder import (  # noqa: F401
    CrossEncoderModel,
    CrossEncoderProvider,
    CrossEncoderProviderType,
    HuggingFaceCrossEncoderConfig,
)
from primer.model.providers.embedding import (  # noqa: F401
    EmbeddingModel,
    EmbeddingProvider,
    EmbeddingProviderType,
    HuggingFaceConfig,
    OpenAIConfig,
    OpenAIEmbeddingFlavor,
)
from primer.model.providers.llm import (  # noqa: F401
    AGENT_RUNTIME_TYPES,
    AntigravityConfig,
    AnthropicConfig,
    ClaudeCodeConfig,
    CodexConfig,
    GoogleConfig,
    LLMProvider,
    LLMProviderType,
    OllamaConfig,
    OpenChatConfig,
    OpenChatFlavor,
    OpenResponsesConfig,
    OpenResponsesFlavor,
    OpenRouterConfig,
)
from primer.model.providers.secret import (  # noqa: F401
    EnvSecretConfig,
    SecretProviderConfig,
    SecretProviderType,
)
from primer.model.providers.speech import (  # noqa: F401
    SpeechToTextConfig,
    SpeechToTextProvider,
    SpeechToTextProviderType,
    TextToSpeechConfig,
    TextToSpeechProvider,
    TextToSpeechProviderType,
)
from primer.model.providers.storage import (  # noqa: F401
    PoolConfig,
    PostgresConfig,
    SqliteConfig,
    StorageProviderConfig,
    StorageProviderType,
    _PostgresBaseConfig,
)
from primer.model.providers.toolset import (  # noqa: F401
    HttpConfig,
    McpConfig,
    OAuthClientCredentials,
    OAuthConfig,
    StdioConfig,
    Toolset,
    ToolsetProviderType,
    TransportType,
)
from primer.model.providers.vector import (  # noqa: F401
    LanceConfig,
    PgVectorConfig,
    PgVectorScaleConfig,
    SemanticSearchProvider,
    SemanticSearchProviderType,
    VectorStoreProviderConfig,
    VectorStoreProviderType,
    _DistanceMetric,
    _PgVectorBaseConfig,
)

__all__ = [
    "AGENT_RUNTIME_TYPES",
    "AntigravityConfig",
    "AnthropicConfig",
    "ArtifactStorageProvider",
    "ArtifactStorageProviderType",
    "ClaudeCodeConfig",
    "CodexConfig",
    "CrossEncoderModel",
    "CrossEncoderProvider",
    "CrossEncoderProviderType",
    "DbArtifactConfig",
    "EmbeddingModel",
    "EmbeddingProvider",
    "EmbeddingProviderType",
    "EnvSecretConfig",
    "FilesystemArtifactConfig",
    "GoogleConfig",
    "HttpConfig",
    "HuggingFaceConfig",
    "HuggingFaceCrossEncoderConfig",
    "LLMProvider",
    "LLMProviderType",
    "LanceConfig",
    "Limits",
    "McpConfig",
    "OAuthClientCredentials",
    "OAuthConfig",
    "OllamaConfig",
    "OpenAIConfig",
    "OpenAIEmbeddingFlavor",
    "OpenChatConfig",
    "OpenChatFlavor",
    "OpenResponsesConfig",
    "OpenResponsesFlavor",
    "OpenRouterConfig",
    "PgVectorConfig",
    "PgVectorScaleConfig",
    "PoolConfig",
    "PostgresConfig",
    "S3ArtifactConfig",
    "SecretProviderConfig",
    "SecretProviderType",
    "SemanticSearchProvider",
    "SemanticSearchProviderType",
    "SpeechToTextConfig",
    "SpeechToTextProvider",
    "SpeechToTextProviderType",
    "SqliteConfig",
    "StdioConfig",
    "StorageProviderConfig",
    "StorageProviderType",
    "TextToSpeechConfig",
    "TextToSpeechProvider",
    "TextToSpeechProviderType",
    "Toolset",
    "ToolsetProviderType",
    "TransportType",
    "VectorStoreProviderConfig",
    "VectorStoreProviderType",
]
