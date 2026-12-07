"""LLM (chat / completion) provider configuration.

Defines :class:`LLMProvider` and the discriminated set of backend
connection configs it can carry. ``GoogleConfig`` is defined here (the
Gemini connection shape) and is also reused by the embedding family.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import ClassVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from primer.model.access import Grantable
from primer.model.common import Identifiable
from primer.model.providers._shared import ApiKeySecret, Limits, MaskedUserinfoUrl, _HttpApiKeyConfig


class LLMProviderType(str, Enum):
    """Supported LLM provider backends.

    The string value is what gets serialized in configuration files, so it
    must remain stable across releases.
    """

    OPENRESPONSES = "openresponses"
    OPENCHAT = "openchat"
    GEMINI = "gemini"
    ANTHROPIC = "anthropic"
    OLLAMA = "ollama"
    OPENROUTER = "openrouter"
    CLAUDE_CODE = "claude_code"
    CODEX = "codex"
    ANTIGRAVITY = "antigravity"


# Provider types that run an external, logged-in agent CLI as the model
# backend (the claude_code plan, task 1). The child runs with the
# operator's own CLI login. A runtime chosen at first-run setup is
# published like any seed profile: an install seeded on a runtime is a
# one-person install, so its operator owns the CLI login the plan belongs
# to and no other session can spend a plan that is not its own. A runtime
# added later, like every new provider, stays private until an admin opts
# it in (publish_default_profile runs only during the install's setup,
# primer/bootstrap/seed.py).
AGENT_RUNTIME_TYPES: frozenset[LLMProviderType] = frozenset(
    {LLMProviderType.ANTIGRAVITY, LLMProviderType.CLAUDE_CODE, LLMProviderType.CODEX}
)


class OpenResponsesFlavor(str, Enum):
    """Which OpenAI-compatible server is on the other end of the wire.

    The wire protocol is the same across these flavors (the official
    ``openai`` SDK speaks to all of them) but server-side quirks differ
    enough that the adapter benefits from knowing which one it is talking
    to. Examples of flavor-specific behavior observed in the project's
    research probes:

    * LM Studio suppresses reasoning events when ``store=True``.
    * LM Studio leaves ``encrypted_content`` absent on reasoning items.
    * Real OpenAI requires a non-empty ``api_key``; LM Studio tolerates one.

    Use :attr:`OTHER` for any OpenAI-compatible endpoint that is not
    explicitly modelled (Ollama, vLLM, llama.cpp, Together, OpenRouter,
    etc.) -- the adapter will treat it conservatively and apply no
    flavor-specific optimisations.
    """

    OPENAI = "openai"
    LMSTUDIO = "lmstudio"
    VLLM = "vllm"
    # Strata (Niko1221/Strata), a local inference server that serves both
    # OpenAI wires from one server; its API key is optional.
    STRATA = "strata"
    OTHER = "other"


class OpenChatFlavor(str, Enum):
    """Which OpenAI-compatible Chat Completions server is on the wire.

    The legacy ``/v1/chat/completions`` surface is the dominant one for
    non-OpenAI servers (LM Studio, Ollama's OpenAI shim, vLLM,
    OpenRouter, Together, Fireworks). Distinguishing the flavor lets the
    adapter apply server-specific defaults -- chiefly whether an
    ``api_key`` is required at construction time.

    Use :attr:`OTHER` for any OpenAI-compatible Chat Completions
    endpoint not explicitly modelled.
    """

    OPENAI = "openai"
    LMSTUDIO = "lmstudio"
    OLLAMA = "ollama"
    VLLM = "vllm"
    # Strata (Niko1221/Strata), a local inference server; its API key is
    # optional.
    STRATA = "strata"
    OTHER = "other"


class OpenResponsesConfig(_HttpApiKeyConfig):
    """Connection settings for the ``openresponses`` LLM provider.

    Carries a :attr:`flavor` discriminator so the adapter can apply
    server-specific quirk handling without proliferating provider
    enum values for every OpenAI-compatible endpoint variant.
    """

    flavor: OpenResponsesFlavor = Field(
        default=OpenResponsesFlavor.OTHER,
        description="Identifies which OpenAI-compatible server is on the other end so the adapter can apply flavor-specific behavior. Defaults to OTHER (conservative; no quirk handling applied).",
    )


class OpenChatConfig(_HttpApiKeyConfig):
    """Connection settings for the ``openchat`` LLM provider.

    Targets the legacy OpenAI Chat Completions wire format
    (``/v1/chat/completions``) -- the surface every OpenAI-compatible
    third party (LM Studio, Ollama-OpenAI shim, vLLM, OpenRouter, …)
    supports.
    """

    flavor: OpenChatFlavor = Field(
        default=OpenChatFlavor.OTHER,
        description=(
            "Identifies which OpenAI-compatible Chat Completions server "
            "is on the other end so the adapter can apply flavor-specific "
            "behavior. Defaults to OTHER, which applies no server-specific "
            "optimisations and does not require an api_key (self-hosted "
            "OpenAI-compatible servers are commonly unauthenticated)."
        ),
    )


class GoogleConfig(BaseModel):
    """Connection settings for the Gemini LLM provider.

    Targets the Gemini API (Google AI Studio) -- single api_key auth.
    Vertex AI uses a different auth model (GCP application default
    credentials + project/location) and warrants its own provider type
    if needed.

    ``api_key`` is optional at the schema level so operators can wire a
    proxy that injects auth elsewhere; without one, calls to the real
    Gemini API surface 401 at call time.
    """

    api_key: ApiKeySecret | None = Field(
        default=None,
        description=(
            "Gemini API key from Google AI Studio. Optional -- leave "
            "unset only when the endpoint is fronted by something that "
            "supplies auth."
        ),
    )


class AnthropicConfig(BaseModel):
    """Connection settings for the Anthropic LLM provider.

    Targets the Anthropic API -- single api_key auth. AWS Bedrock and
    GCP Vertex variants warrant their own provider types if needed.

    ``api_key`` is optional at the schema level so operators can wire a
    proxy that injects auth elsewhere; without one, calls to the real
    Anthropic API surface 401 at call time.
    """
    api_key: ApiKeySecret | None = Field(
        default=None,
        description=(
            "Anthropic API key. Optional -- leave unset only when the "
            "endpoint is fronted by something that supplies auth."
        ),
    )


class OllamaConfig(BaseModel):
    """Connection settings for the Ollama LLM provider.

    Targets a local or remote Ollama HTTP server. ``api_key`` is
    optional -- Ollama has no authentication by default but users may
    deploy it behind a reverse proxy that enforces its own auth.
    """
    url: MaskedUserinfoUrl = Field(
        ...,
        description="Base URL of the Ollama HTTP endpoint (e.g. http://localhost:11434).",
    )
    api_key: ApiKeySecret | None = Field(
        default=None,
        description=(
            "Optional bearer token forwarded as the Authorization header. "
            "Useful when running Ollama behind a reverse proxy that enforces auth."
        ),
    )


class OpenRouterConfig(BaseModel):
    """OpenRouter provider configuration.

    OpenRouter is a unified gateway in front of many upstream LLM
    providers (Anthropic, OpenAI, Google, Mistral, ...) exposing a
    drop-in OpenAI-compatible /chat/completions endpoint. The base
    URL is fixed (https://openrouter.ai/api/v1); only the API key is
    required. The two attribution fields are optional; when set, the
    adapter sends them as HTTP-Referer and X-Title on every request
    so the deploy shows up on OpenRouter's app leaderboard.

    Does NOT inherit from ``_HttpApiKeyConfig`` because OpenRouter's
    shape is different: no ``url`` field (hard-coded), and ``api_key``
    is required (the upstream is always remote and always
    authenticated).

    Uses ``extra='forbid'`` so a config dict shaped for a different
    provider (e.g. one carrying a ``url`` field) is rejected by the
    LLMProvider validator instead of silently coercing into an
    OpenRouter config with the extra field dropped. Sibling LLM
    configs do not need this because their ``url``/``flavor`` fields
    already distinguish them; ``OpenRouterConfig``'s only field that
    overlaps with another arm is ``api_key``, which is present on
    every config.
    """

    # extra='forbid': see class docstring. Defends the validator
    # against mismatched-shape config dicts.
    model_config = ConfigDict(extra="forbid")

    api_key: ApiKeySecret = Field(
        ...,
        description=(
            "OpenRouter API key. Required (the OpenRouter base URL is "
            "always remote and always authenticated; a null key is "
            "meaningless)."
        ),
    )
    app_name: str | None = Field(
        default=None,
        description=(
            "Sent as the `X-Title` HTTP header on every request for "
            "OpenRouter app attribution. Optional. When unset the "
            "header is omitted; calls still succeed but do not show "
            "up on OpenRouter's leaderboard surface."
        ),
    )
    app_url: MaskedUserinfoUrl | None = Field(
        default=None,
        description=(
            "Sent as the `HTTP-Referer` HTTP header for OpenRouter "
            "app attribution. Optional. Symmetric to ``app_name``."
        ),
    )


# Environment names a claude_code child must never be handed from the
# worker: PRIMER_* is primer's own plumbing, the rest read like
# credentials. Screened case-insensitively (task 1's global constraint).
_PASS_ENV_DENY_TOKENS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "DATABASE")


def _denied_pass_env_name(name: str) -> bool:
    upper = name.upper()
    return upper.startswith("PRIMER_") or any(token in upper for token in _PASS_ENV_DENY_TOKENS)


def _split_and_screen_pass_env(value: object) -> object:
    """Split the form's comma-separated string and refuse denied names.

    The error names the offending variable so the operator knows which
    entry to fix. Shared by the agent-runtime configs (claude_code, codex).
    """
    if isinstance(value, str):
        value = [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        for name in value:
            if isinstance(name, str) and _denied_pass_env_name(name):
                raise ValueError(
                    f"pass_env name {name!r} is refused: a name must not "
                    "start with PRIMER_ or contain KEY, TOKEN, SECRET, "
                    "PASSWORD or DATABASE (case-insensitive)"
                )
    return value


class ClaudeCodeConfig(BaseModel):
    """Connection settings for the ``claude_code`` LLM provider.

    Drives the operator's logged-in ``claude`` CLI as a model backend, so
    the row carries no credential of its own: just where the CLI lives on
    each worker host and which environment variables the adapter may pass
    through to the child. ``pass_env`` arrives from the console form as a
    comma-separated string; the before-validator splits it and refuses a
    name that looks like a credential or primer-internal plumbing.
    """

    binary_path: str = Field(
        default="claude",
        description="Path or name of the claude CLI on every worker host.",
    )
    pass_env: list[str] = Field(
        default_factory=list,
        description=(
            "Extra environment variable names the adapter passes through "
            "to the child, only when set in the worker. A name that starts "
            "with PRIMER_ or contains KEY, TOKEN, SECRET, PASSWORD or "
            "DATABASE (case-insensitive) is refused."
        ),
    )

    @field_validator("pass_env", mode="before")
    @classmethod
    def _screen_pass_env(cls, value: object) -> object:
        """Split the form's comma-separated string and refuse denied names."""
        return _split_and_screen_pass_env(value)


class CodexConfig(BaseModel):
    """Connection settings for the ``codex`` LLM provider.

    Drives the operator's logged-in ``codex`` CLI as a model backend, so
    the row carries no credential of its own: just where the CLI lives on
    each worker host, which Codex home the child authenticates from, and
    which environment variables the adapter may pass through to the child.
    ``pass_env`` arrives from the console form as a comma-separated string;
    the before-validator splits it and refuses a name that looks like a
    credential or primer-internal plumbing (same rule as claude_code).
    """

    binary_path: str = Field(
        default="codex",
        description="Path or name of the codex CLI on every worker host.",
    )
    codex_home: str | None = Field(
        default=None,
        description=(
            "Optional Codex home directory containing auth.json; defaults "
            "to CODEX_HOME or ~/.codex."
        ),
    )
    pass_env: list[str] = Field(
        default_factory=list,
        description=(
            "Extra environment variable names the adapter passes through "
            "to the child, only when set in the worker. A name that starts "
            "with PRIMER_ or contains KEY, TOKEN, SECRET, PASSWORD or "
            "DATABASE (case-insensitive) is refused."
        ),
    )

    @field_validator("binary_path")
    @classmethod
    def _binary_path_not_blank(cls, value: str) -> str:
        """A blank path would spawn the worker's shell default; refuse it."""
        if not value.strip():
            raise ValueError("binary_path must not be blank")
        return value

    @field_validator("codex_home", mode="before")
    @classmethod
    def _blank_codex_home_is_none(cls, value: object) -> object:
        """An empty or whitespace-only codex_home means "use the default"."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("pass_env", mode="before")
    @classmethod
    def _screen_pass_env(cls, value: object) -> object:
        """Split the form's comma-separated string and refuse denied names."""
        return _split_and_screen_pass_env(value)


class AntigravityConfig(BaseModel):
    """Connection settings for the ``antigravity`` LLM provider.

    Drives the operator's logged-in ``agy`` CLI as a model backend, so
    the row carries no credential of its own: just where the CLI lives on
    each worker host, which gemini home the child authenticates from, and
    which environment variables the adapter may pass through to the child.
    ``pass_env`` arrives from the console form as a comma-separated string;
    the before-validator splits it and refuses a name that looks like a
    credential or primer-internal plumbing (same rule as claude_code and
    codex).
    """

    binary_path: str = Field(
        default="agy",
        description="Path or name of the agy CLI on every worker host.",
    )
    gemini_home: str | None = Field(
        default=None,
        description=(
            "Optional .gemini parent directory holding antigravity-cli "
            "state on worker hosts; defaults to ~/.gemini."
        ),
    )
    pass_env: list[str] = Field(
        default_factory=list,
        description=(
            "Extra environment variable names the adapter passes through "
            "to the child, only when set in the worker. A name that starts "
            "with PRIMER_ or contains KEY, TOKEN, SECRET, PASSWORD or "
            "DATABASE (case-insensitive) is refused."
        ),
    )

    @field_validator("binary_path")
    @classmethod
    def _binary_path_not_blank(cls, value: str) -> str:
        """A blank path would spawn the worker's shell default; refuse it."""
        if not value.strip():
            raise ValueError("binary_path must not be blank")
        return value

    @field_validator("gemini_home", mode="before")
    @classmethod
    def _blank_gemini_home_is_none(cls, value: object) -> object:
        """An empty or whitespace-only gemini_home means "use the default"."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("pass_env", mode="before")
    @classmethod
    def _screen_pass_env(cls, value: object) -> object:
        """Split the form's comma-separated string and refuse denied names."""
        return _split_and_screen_pass_env(value)


class LLMProvider(Grantable, Identifiable):
    """A configured LLM provider entry.

    One ``LLMProvider`` describes a single chat/completion backend the
    application can route requests to. The ``id`` (inherited from
    :class:`Identifiable`) is a user-chosen handle; ``provider`` selects the
    backend implementation; ``config`` carries backend-specific connection
    details; ``models`` and ``limits`` constrain what the application is
    allowed to send.
    """

    _id_prefix: ClassVar[str] = "llm-provider"

    provider: LLMProviderType = Field(
        ...,
        description="Which LLM provider backend this entry targets.",
    )
    # NOTE: the former ``models: list[LLMModel]`` allowlist was removed when
    # ModelProfile became the sole registry of what a provider can serve.
    # A provider row now carries connection config only; which models are
    # reachable through it is expressed by the ModelProfile rows pointing at
    # it. See primer/model/model_profile.py and migration m002.
    config: (
        OpenResponsesConfig
        | OpenChatConfig
        | GoogleConfig
        | AnthropicConfig
        | OllamaConfig
        | OpenRouterConfig
        | ClaudeCodeConfig
        | CodexConfig
        | AntigravityConfig
    ) = Field(
        ...,
        description="Backend-specific connection configuration; must match ``provider``.",
    )
    limits: Limits = Field(
        ...,
        description="Rate-limit settings enforced when calling this provider.",
    )
    last_probe_at: datetime | None = Field(
        default=None,
        description=(
            "UTC instant of the most recent real connectivity probe "
            "(discover_saved_llm_models success or failure). None means "
            "never probed - the console shows no probe badge at all "
            "rather than a stale/misleading one, and this is also what "
            "a row persisted before this field existed reads back as "
            "(platform wave P2, #4/#5)."
        ),
    )
    last_probe_ok: bool = Field(
        default=False,
        description=(
            "Whether last_probe_at's probe succeeded. Meaningless while "
            "last_probe_at is None (never probed); mirrors "
            "Workspace.last_probe_ok's same default-False-until-probed "
            "convention."
        ),
    )
    last_error: str | None = Field(
        default=None,
        description=(
            "The probe failure message from the most recent FAILED "
            "probe. Cleared (set back to None) on the next successful "
            "probe; left stale (not cleared) by a probe that hasn't run "
            "again yet, same as last_probe_ok/last_probe_at."
        ),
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

    @model_validator(mode="after")
    def _last_error_carries_no_configured_key(self) -> "LLMProvider":
        """Mask the row's own configured credentials in ``last_error`` whenever the row is loaded (security ticket 01a11eda-2031).

        A probe failure written before the probes masked the key (a key pasted with trailing whitespace is quoted whole by h11's refusal) is
        served by ``GET /v1/llm_providers/{id}`` until the next probe replaces it. Scrubbed here, with the row's own config, rather than nulled by a
        migration: the row keeps the words of the failure, and nothing has to guess which stored texts held a key. Imported inside: ``primer.llm``
        imports this package.
        """
        if self.last_error:
            from primer.llm._failure import scrub

            masked = scrub(self.last_error, self)
            if masked != self.last_error:
                self.last_error = masked
        return self

    @model_validator(mode="before")
    @classmethod
    def _coerce_config_to_provider(cls, data: object) -> object:
        """Pre-validate: when ``config`` arrives as a dict, parse it with the
        concrete config class matching ``provider`` rather than letting the
        union's first-match-wins behavior pick the wrong subclass.

        ``OpenResponsesConfig`` and ``OpenChatConfig`` share the same
        ``_HttpApiKeyConfig`` shape and overlapping flavor values
        (``openai``, ``other``), so leaving the union to disambiguate
        would silently coerce ``openchat`` configs to
        ``OpenResponsesConfig``.
        """
        if not isinstance(data, dict):
            return data
        provider = data.get("provider")
        config = data.get("config")
        if not isinstance(config, dict):
            return data
        try:
            provider_enum = LLMProviderType(provider) if not isinstance(provider, LLMProviderType) else provider
        except ValueError:
            return data
        config_cls: type[BaseModel] | None = {
            LLMProviderType.OPENRESPONSES: OpenResponsesConfig,
            LLMProviderType.OPENCHAT: OpenChatConfig,
            LLMProviderType.GEMINI: GoogleConfig,
            LLMProviderType.ANTHROPIC: AnthropicConfig,
            LLMProviderType.OLLAMA: OllamaConfig,
            LLMProviderType.OPENROUTER: OpenRouterConfig,
            LLMProviderType.CLAUDE_CODE: ClaudeCodeConfig,
            LLMProviderType.CODEX: CodexConfig,
            LLMProviderType.ANTIGRAVITY: AntigravityConfig,
        }.get(provider_enum)
        if config_cls is None:
            return data
        data = {**data, "config": config_cls.model_validate(config)}
        return data
