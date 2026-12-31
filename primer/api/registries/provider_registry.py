"""Lazy, invalidatable adapter registry: one adapter per LLM, embedder, cross-encoder and toolset row."""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Awaitable, Callable, Iterator, Mapping, Set
from typing import TYPE_CHECKING, Any

from primer.common.toolset_ids import canonical_toolset_id
from primer.api.registries.retirement import RETIRE_IDLE_SECONDS, AdapterRetirement
from primer.int.coordinator import InvalidationBus, InvalidationSubscription, RateLimiter
from primer.int.cross_encoder import CrossEncoder
from primer.int.embedder import Embedder
from primer.int.llm import LLM
from primer.int.toolset import ToolsetProvider
from primer.model.except_ import ConfigError, NotFoundError
from primer.model.model_profile import ModelProfile
from primer.model.provider import (
    CrossEncoderProvider,
    CrossEncoderProviderType,
    EmbeddingProvider,
    EmbeddingProviderType,
    LLMProvider,
    LLMProviderType,
    Toolset,
)
from primer.secret.placeholders import resolve_row
from primer.secret.references import referrer_identity


if TYPE_CHECKING:
    from primer.int.secret_provider import SecretProvider
    from primer.int.storage_provider import StorageProvider
    from primer.llm.aggregated import AggregatedLLM
    from primer.toolset.oauth.service import ToolsetOAuthService


logger = logging.getLogger(__name__)

_agent_runtime_sweep_done = False
_agent_runtime_sweep_task: asyncio.Task | None = None


def _sweep_agent_runtime_orphans_once() -> None:
    """The agent-runtime crash sweep, once per process: kills the process groups a crashed worker left and removes its
    temp dirs.

    Runs detached off the loop; with no running loop it waits for the next build.
    """
    global _agent_runtime_sweep_done, _agent_runtime_sweep_task
    if _agent_runtime_sweep_done:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _agent_runtime_sweep_done = True
    from primer.llm.antigravity.process import (
        sweep_orphans as _sweep_antigravity_orphans,
    )
    from primer.llm.claude_code.process import sweep_orphans as cc_sweep
    from primer.llm.codex.process import sweep_orphans as cx_sweep

    async def _sweep_all() -> None:
        await cc_sweep()
        await cx_sweep()
        await _sweep_antigravity_orphans()

    _agent_runtime_sweep_task = loop.create_task(_sweep_all())


def _build_default_llm_factory(
    *,
    rate_limiter: "RateLimiter | None" = None,
    trace_llm_io: bool = False,
) -> Callable[[LLMProvider], LLM]:
    """The default ``llm_factory``; without a ``rate_limiter`` each adapter gets a local in-memory one."""
    def _construct(provider: LLMProvider) -> LLM:  # pragma: no cover
        match provider.provider:
            case LLMProviderType.OPENRESPONSES:
                from primer.llm.openresponses import OpenResponsesLLM
                return OpenResponsesLLM(
                    provider, rate_limiter=rate_limiter, trace_llm_io=trace_llm_io,
                )
            case LLMProviderType.OPENCHAT:
                from primer.llm.openchat import OpenChatLLM
                return OpenChatLLM(
                    provider, rate_limiter=rate_limiter, trace_llm_io=trace_llm_io,
                )
            case LLMProviderType.ANTHROPIC:
                from primer.llm.anthropic import AnthropicLLM
                return AnthropicLLM(
                    provider, rate_limiter=rate_limiter, trace_llm_io=trace_llm_io,
                )
            case LLMProviderType.GEMINI:
                from primer.llm.gemini import GeminiLLM
                return GeminiLLM(
                    provider, rate_limiter=rate_limiter, trace_llm_io=trace_llm_io,
                )
            case LLMProviderType.OLLAMA:
                from primer.llm.ollama import OllamaLLM
                return OllamaLLM(
                    provider, rate_limiter=rate_limiter, trace_llm_io=trace_llm_io,
                )
            case LLMProviderType.OPENROUTER:
                from primer.llm.openrouter import OpenRouterLLM
                return OpenRouterLLM(
                    provider, rate_limiter=rate_limiter, trace_llm_io=trace_llm_io,
                )
            case LLMProviderType.CLAUDE_CODE:
                from primer.llm.claude_code import ClaudeCodeLLM
                _sweep_agent_runtime_orphans_once()
                return ClaudeCodeLLM(
                    provider, rate_limiter=rate_limiter, trace_llm_io=trace_llm_io,
                )
            case LLMProviderType.CODEX:
                from primer.llm.codex import CodexLLM
                _sweep_agent_runtime_orphans_once()
                return CodexLLM(
                    provider, rate_limiter=rate_limiter, trace_llm_io=trace_llm_io,
                )
            case LLMProviderType.ANTIGRAVITY:
                from primer.llm.antigravity import AntigravityLLM
                _sweep_agent_runtime_orphans_once()
                return AntigravityLLM(
                    provider, rate_limiter=rate_limiter, trace_llm_io=trace_llm_io,
                )
            case _:
                raise ConfigError(
                    f"unknown LLM provider type {provider.provider!r}"
                )

    def _factory(provider: LLMProvider) -> LLM:
        adapter = _construct(provider)
        from primer.llm.retrying import RetryingLLM
        return RetryingLLM(adapter, provider)

    return _factory


def _build_default_embedder_factory(
    *,
    rate_limiter: "RateLimiter | None" = None,
) -> Callable[[EmbeddingProvider], Embedder]:
    """The default ``embedder_factory``; ``rate_limiter`` as for the LLM factory."""
    def _factory(provider: EmbeddingProvider) -> Embedder:  # pragma: no cover
        match provider.provider:
            case EmbeddingProviderType.HUGGINGFACE:
                from primer.common.optional import require_extra

                require_extra("huggingface", "the HuggingFace embedder")
                from primer.embedder.huggingface import HuggingFaceEmbedder
                return HuggingFaceEmbedder(provider, rate_limiter=rate_limiter)
            case EmbeddingProviderType.OPENAI:
                from primer.embedder.openai import OpenAIEmbedder
                return OpenAIEmbedder(provider, rate_limiter=rate_limiter)
            case EmbeddingProviderType.GEMINI:
                from primer.embedder.gemini import GeminiEmbedder
                return GeminiEmbedder(provider, rate_limiter=rate_limiter)
            case _:
                raise ConfigError(
                    f"unknown embedding provider type {provider.provider!r}"
                )
    return _factory


def _build_default_cross_encoder_factory(
    *,
    rate_limiter: "RateLimiter | None" = None,
) -> Callable[[CrossEncoderProvider], CrossEncoder]:
    """The default ``cross_encoder_factory``; ``rate_limiter`` as for the LLM factory."""
    def _factory(provider: CrossEncoderProvider) -> CrossEncoder:  # pragma: no cover
        match provider.provider:
            case CrossEncoderProviderType.HUGGINGFACE:
                from primer.common.optional import require_extra

                require_extra("huggingface", "the HuggingFace cross-encoder")
                from primer.cross_encoder.huggingface import (
                    HuggingFaceCrossEncoder,
                )
                return HuggingFaceCrossEncoder(provider, rate_limiter=rate_limiter)
            case _:
                raise ConfigError(
                    f"unknown cross-encoder provider type {provider.provider!r}"
                )
    return _factory


_SYSTEM_TOOLSET_ID = "system"
_WORKSPACES_TOOLSET_ID = "workspaces"
_MISC_TOOLSET_ID = "misc"
# `web` has always been prefix-less; unchanged.
_WEB_TOOLSET_ID = "web"
_TRIGGER_TOOLSET_ID = "trigger"
_WORKSPACE_EXT_TOOLSET_ID = "workspace_ext"
_COLLECTIONS_TOOLSET_ID = "collections"
_CRUD_TOOLSET_ID = "crud"
# The session canvas (pivot P5, design 8.3): canvas_get, canvas_apply and canvas_wait.
_CANVAS_TOOLSET_ID = "canvas"
# Files kept with a workspace in the object store. Not "files": an install may have a tool server of its own by that name.
_STORED_FILES_TOOLSET_ID = "stored_files"
# Web pages made from files, that people open in the browser.
_ARTIFACTS_TOOLSET_ID = "artifacts"
# The self-repair diagnostics toolset.
_DIAGNOSTICS_TOOLSET_ID = "diagnostics"

# Ids the live registry always resolves (built-ins), so reference checks need no Toolset storage lookup.
_FIXED_RESERVED_TOOLSET_IDS: frozenset[str] = frozenset({
    _SYSTEM_TOOLSET_ID,
    _WORKSPACES_TOOLSET_ID,
    _MISC_TOOLSET_ID,
    _WEB_TOOLSET_ID,
    _TRIGGER_TOOLSET_ID,
    _WORKSPACE_EXT_TOOLSET_ID,
    _COLLECTIONS_TOOLSET_ID,
    _CRUD_TOOLSET_ID,
    _CANVAS_TOOLSET_ID,
    _STORED_FILES_TOOLSET_ID,
    _ARTIFACTS_TOOLSET_ID,
    _DIAGNOSTICS_TOOLSET_ID,
})

_GENERATED_API_TOOLSET_IDS: frozenset[str] = frozenset()


class _ReservedToolsetIds(Set[str]):
    """Stable public view of fixed plus generated in-process providers."""

    @classmethod
    def _from_iterable(cls, values):
        return frozenset(values)

    def __contains__(self, value: object) -> bool:
        return value in _FIXED_RESERVED_TOOLSET_IDS or value in _GENERATED_API_TOOLSET_IDS

    def __iter__(self) -> Iterator[str]:
        return iter(_FIXED_RESERVED_TOOLSET_IDS | _GENERATED_API_TOOLSET_IDS)

    def __len__(self) -> int:
        return len(_FIXED_RESERVED_TOOLSET_IDS | _GENERATED_API_TOOLSET_IDS)


RESERVED_TOOLSET_IDS: Set[str] = _ReservedToolsetIds()


def register_generated_api_toolset_ids(provider_ids: Set[str]) -> None:
    """Publish the generated-provider half of the one reserved-ID union."""

    global _GENERATED_API_TOOLSET_IDS
    generated = frozenset(provider_ids)
    collision = generated & _FIXED_RESERVED_TOOLSET_IDS
    if collision:
        raise ConfigError(
            f"generated API provider ids collide with fixed built-ins: {sorted(collision)}"
        )
    _GENERATED_API_TOOLSET_IDS = _GENERATED_API_TOOLSET_IDS | generated


async def toolsets_off_by_design(storage_provider: "StorageProvider") -> frozenset[str]:
    """The reserved toolsets switched off on purpose (``canvas`` with agent tools off): readers leave them out rather
    than report them missing.

    Raises what ``read_canvas_settings`` raises for an undecodable row.
    """
    from primer.canvas.settings import read_canvas_settings

    if (await read_canvas_settings(storage_provider)).agent_tools_enabled:
        return frozenset()
    return frozenset({_CANVAS_TOOLSET_ID})


# Tool-manager SCOPES, not providers: none may be a stored Toolset row, which would be a second toolset behind the
# scope.
RESERVED_TOOLSET_SCOPE_IDS: frozenset[str] = frozenset({"external", "workspace", "workspace_ext", "client"})

# Every id a stored Toolset row may not take: built-in providers (such a row is a ghost nothing runs) plus the scopes.
# The REST hook and ``create_toolset`` share this one definition.
class _ReservedToolsetRowIds(Set[str]):
    @classmethod
    def _from_iterable(cls, values):
        return frozenset(values)

    def __contains__(self, value: object) -> bool:
        return value in RESERVED_TOOLSET_IDS or value in RESERVED_TOOLSET_SCOPE_IDS

    def __iter__(self) -> Iterator[str]:
        return iter(set(RESERVED_TOOLSET_IDS) | RESERVED_TOOLSET_SCOPE_IDS)

    def __len__(self) -> int:
        return len(set(RESERVED_TOOLSET_IDS) | RESERVED_TOOLSET_SCOPE_IDS)


RESERVED_TOOLSET_ROW_IDS: Set[str] = _ReservedToolsetRowIds()

# Reserved ids for auto-bootstrap provider kinds, protected at the API (POST 409, DELETE 403). The rows come from
# :mod:`primer.bootstrap.defaults` at first boot; these sets are only for the router guards.

# Embedding providers: id "huggingface" is the local sentence-transformers
# provider and must not be overwritten by operator POST.
RESERVED_EMBEDDER_IDS: frozenset[str] = frozenset({"huggingface"})

# Semantic-search providers: id "lance" is the local LanceDB backend.
RESERVED_SSP_IDS: frozenset[str] = frozenset({"lance", "pgvector"})

# Cross-encoder providers: id "huggingface-ce" is the local reranker.
RESERVED_CROSS_ENCODER_IDS: frozenset[str] = frozenset({"huggingface-ce"})

# No reserved LLM ids (they always need operator keys); defined so router guards import a uniform name.
RESERVED_LLM_IDS: frozenset[str] = frozenset()

# Workspace providers: id "local" is the local-filesystem backend.
RESERVED_WORKSPACE_PROVIDER_IDS: frozenset[str] = frozenset({"local"})

# Retired ``_*`` toolset ids live in primer/common/toolset_ids.py (which imports nothing); ``get_toolset`` resolves
# them.


def _build_default_toolset_factory(
    *,
    allowed_stdio_commands: frozenset[str] | None = None,
    oauth: "ToolsetOAuthService | None" = None,
    storage_provider: Any = None,
    workspace_registry: Any = None,
) -> Callable[[Toolset], ToolsetProvider]:
    """The default ``toolset_factory``.

    ``allowed_stdio_commands`` restricts MCP stdio launches (None: no check). ``workspace_registry`` gives python
    toolsets a per-call sandbox runner. With a ``storage_provider``, http/sse MCP providers connect through the egress
    guard unless an admin authored the toolset; without one nothing is guarded.
    """
    def _factory(toolset: Toolset) -> ToolsetProvider:  # pragma: no cover
        from primer.model.provider import ToolsetProviderType

        if toolset.provider == ToolsetProviderType.MCP:
            from primer.toolset.mcp import McpToolsetProvider
            guard: Any = False
            if storage_provider is not None:
                from primer.toolset.mcp_egress import author_is_trusted

                async def guard() -> bool:  # noqa: F811 - the per-dispatch decision: guard unless an admin authored it
                    return not await author_is_trusted(storage_provider, toolset.id, toolset)

            return McpToolsetProvider(
                toolset_id=toolset.id,
                config=toolset.config,
                oauth=oauth,
                allowed_stdio_commands=allowed_stdio_commands,
                egress_guard=guard,
            )
        if toolset.provider == ToolsetProviderType.PYTHON:
            from primer.toolset.python_runner.provider import PythonToolsetProvider
            from primer.toolset.python_runner.runners import LocalHardenedRunner

            env = {
                k: v.get_secret_value()
                for k, v in (toolset.config.env or {}).items()
            }
            return PythonToolsetProvider(
                toolset_id=toolset.id,
                config=toolset.config,
                runner=LocalHardenedRunner(env=env),
                sandbox_runner_for=(
                    _sandbox_runner_for(workspace_registry, env)
                    if workspace_registry is not None
                    else None
                ),
            )
        if toolset.provider == ToolsetProviderType.INTERNAL:
            raise ConfigError(
                f"toolset {toolset.id!r} declares provider='internal' "
                "but internal toolsets are constructed by the app "
                "lifespan, not from a row. Reserved internal toolset "
                "ids are: system, workspaces, search, misc, web."
            )
        raise ConfigError(
            f"unknown toolset provider type {toolset.provider!r}"
        )

    return _factory


def _sandbox_runner_for(workspace_registry: Any, env: dict[str, str]):
    """The CALLING workspace's sandbox runner for a python toolset; None for a local workspace.

    A sandbox that cannot be resolved RAISES, so the call fails rather than downgrading to the host.
    """

    from primer.toolset.python_runner.runners import SandboxRunner

    async def resolve(workspace_id: str) -> Any:
        workspace = await workspace_registry.get_workspace(workspace_id)
        sandbox = getattr(workspace, "sandbox", None)
        if sandbox is None:
            return None
        return SandboxRunner(sandbox, env=env)

    return resolve


def _default_toolset_factory(toolset: Toolset) -> ToolsetProvider:  # pragma: no cover
    """No-allowlist default for tests; the lifespan passes the AppConfig allowlist."""
    return _build_default_toolset_factory()(toolset)


class ProviderRegistry:
    """Lazy adapter cache keyed by provider row id."""

    def __init__(
        self,
        storage_provider: "StorageProvider",
        *,
        llm_factory: Callable[[LLMProvider], LLM] | None = None,
        embedder_factory: Callable[[EmbeddingProvider], Embedder] | None = None,
        cross_encoder_factory: (
            Callable[[CrossEncoderProvider], CrossEncoder] | None
        ) = None,
        toolset_factory: Callable[[Toolset], ToolsetProvider] | None = None,
        system_toolset_provider: ToolsetProvider | None = None,
        workspaces_toolset_provider: ToolsetProvider | None = None,
        misc_toolset_provider: ToolsetProvider | None = None,
        collections_toolset_provider: ToolsetProvider | None = None,
        web_toolset_provider: ToolsetProvider | None = None,
        trigger_toolset_provider: ToolsetProvider | None = None,
        workspace_ext_toolset_provider: ToolsetProvider | None = None,
        crud_toolset_provider: ToolsetProvider | None = None,
        canvas_toolset_provider: ToolsetProvider | None = None,
        stored_files_toolset_provider: ToolsetProvider | None = None,
        artifacts_toolset_provider: ToolsetProvider | None = None,
        diagnostics_toolset_provider: ToolsetProvider | None = None,
        generated_api_toolset_providers: Mapping[str, ToolsetProvider] | None = None,
        rate_limiter: RateLimiter | None = None,
        trace_llm_io: bool = False,
        retire_idle_seconds: float = RETIRE_IDLE_SECONDS,
        secret_provider: "SecretProvider | None" = None,
    ) -> None:
        self._sp = storage_provider
        self._rate_limiter: RateLimiter | None = rate_limiter
        self._secret_provider = secret_provider
        self._trace_llm_io = trace_llm_io
        self._llm_factory = llm_factory or _build_default_llm_factory(
            rate_limiter=rate_limiter,
            trace_llm_io=trace_llm_io,
        )
        self._embedder_factory = embedder_factory or _build_default_embedder_factory(
            rate_limiter=rate_limiter,
        )
        self._cross_encoder_factory = (
            cross_encoder_factory or _build_default_cross_encoder_factory(
                rate_limiter=rate_limiter,
            )
        )
        self._toolset_factory = toolset_factory or _default_toolset_factory
        # One canonical table owns every immutable provider. Tests may leave
        # a fixed provider absent to exercise the historical storage fallback.
        fixed_toolsets = {
            _SYSTEM_TOOLSET_ID: system_toolset_provider,
            _WORKSPACES_TOOLSET_ID: workspaces_toolset_provider,
            _MISC_TOOLSET_ID: misc_toolset_provider,
            _COLLECTIONS_TOOLSET_ID: collections_toolset_provider,
            _WEB_TOOLSET_ID: web_toolset_provider,
            _TRIGGER_TOOLSET_ID: trigger_toolset_provider,
            _WORKSPACE_EXT_TOOLSET_ID: workspace_ext_toolset_provider,
            _CRUD_TOOLSET_ID: crud_toolset_provider,
            _CANVAS_TOOLSET_ID: canvas_toolset_provider,
            _STORED_FILES_TOOLSET_ID: stored_files_toolset_provider,
            _ARTIFACTS_TOOLSET_ID: artifacts_toolset_provider,
            _DIAGNOSTICS_TOOLSET_ID: diagnostics_toolset_provider,
        }
        generated_toolsets = dict(generated_api_toolset_providers or {})
        collisions = set(fixed_toolsets) & set(generated_toolsets)
        if collisions:
            raise ConfigError(
                f"generated API providers collide with fixed built-ins: {sorted(collisions)}"
            )
        # One canonical mapping owns every immutable provider; aliases are canonicalised before the lookup.
        self._builtin_toolset_providers: dict[str, ToolsetProvider] = {
            provider_id: provider
            for provider_id, provider in fixed_toolsets.items()
            if provider is not None
        }
        self._builtin_toolset_providers.update(generated_toolsets)
        # Provenance: only entries installed through the generated-provider seam may be replaced by the next app build.
        self._generated_api_toolset_ids = set(generated_toolsets)

        self._retirement = AdapterRetirement(retire_idle_seconds)
        self._llm_cache: dict[str, LLM] = {}
        self._embedder_cache: dict[str, Embedder] = {}
        self._cross_encoder_cache: dict[str, CrossEncoder] = {}
        self._toolset_cache: dict[str, ToolsetProvider] = {}
        # Keyed by ModelProfile id, apart from _llm_cache, so AggregatedLLM's round-robin cursor persists across calls.
        self._aggregated_llm_cache: dict[str, "AggregatedLLM"] = {}
        self._lock = asyncio.Lock()
        # Bumped by every flush: a ``get_*`` suspended at its storage read must not cache an adapter built from an older
        # row.
        self._cache_generation = 0
        # One lock per (cache, id) being built; a hit takes none. Weak values: a lock lives while a lookup holds it.
        self._build_locks: weakref.WeakValueDictionary[tuple[str, str], asyncio.Lock] = weakref.WeakValueDictionary()
        self._invalidation_bus: InvalidationBus | None = None
        self._invalidation_subs: list[InvalidationSubscription] = []

    def install_generated_api_toolsets(
        self, providers: Mapping[str, ToolsetProvider]
    ) -> None:
        """Replace one app's generated providers; fixed built-ins and other occupants stay collision errors."""

        incoming = dict(providers)
        incoming_ids = set(incoming)
        fixed_collisions = incoming_ids & _FIXED_RESERVED_TOOLSET_IDS
        if fixed_collisions:
            raise ConfigError(
                "generated API providers collide with fixed built-ins: "
                f"{sorted(fixed_collisions)}"
            )
        foreign_collisions = (
            incoming_ids
            & set(self._builtin_toolset_providers)
            - self._generated_api_toolset_ids
        )
        if foreign_collisions:
            raise ConfigError(
                "generated API providers collide with unrelated installed "
                f"providers: {sorted(foreign_collisions)}"
            )

        for provider_id in self._generated_api_toolset_ids - incoming_ids:
            self._builtin_toolset_providers.pop(provider_id, None)
        self._builtin_toolset_providers.update(incoming)
        self._generated_api_toolset_ids = incoming_ids

    def builtin_toolset_providers(self) -> Mapping[str, ToolsetProvider]:
        """Fixed built-ins plus generated providers AS INSTALLED, for the curated-route guard (a switched-off toolset
        counts).
        """

        return dict(self._builtin_toolset_providers)

    def _set_fixed_toolset(self, provider_id: str, provider: ToolsetProvider | None) -> None:
        """Wire a late-built fixed provider into the canonical table."""

        self._generated_api_toolset_ids.discard(provider_id)
        if provider is None:
            self._builtin_toolset_providers.pop(provider_id, None)
        else:
            self._builtin_toolset_providers[provider_id] = provider

    # These private properties preserve the existing lifespan/test wiring
    # seams while keeping lookup ownership in one canonical mapping.
    @property
    def _system_toolset_provider(self) -> ToolsetProvider | None:
        return self._builtin_toolset_providers.get(_SYSTEM_TOOLSET_ID)

    @_system_toolset_provider.setter
    def _system_toolset_provider(self, provider: ToolsetProvider | None) -> None:
        self._set_fixed_toolset(_SYSTEM_TOOLSET_ID, provider)

    @property
    def _workspaces_toolset_provider(self) -> ToolsetProvider | None:
        return self._builtin_toolset_providers.get(_WORKSPACES_TOOLSET_ID)

    @_workspaces_toolset_provider.setter
    def _workspaces_toolset_provider(self, provider: ToolsetProvider | None) -> None:
        self._set_fixed_toolset(_WORKSPACES_TOOLSET_ID, provider)

    @property
    def _misc_toolset_provider(self) -> ToolsetProvider | None:
        return self._builtin_toolset_providers.get(_MISC_TOOLSET_ID)

    @_misc_toolset_provider.setter
    def _misc_toolset_provider(self, provider: ToolsetProvider | None) -> None:
        self._set_fixed_toolset(_MISC_TOOLSET_ID, provider)

    @property
    def _collections_toolset_provider(self) -> ToolsetProvider | None:
        return self._builtin_toolset_providers.get(_COLLECTIONS_TOOLSET_ID)

    @_collections_toolset_provider.setter
    def _collections_toolset_provider(self, provider: ToolsetProvider | None) -> None:
        self._set_fixed_toolset(_COLLECTIONS_TOOLSET_ID, provider)

    @property
    def _web_toolset_provider(self) -> ToolsetProvider | None:
        return self._builtin_toolset_providers.get(_WEB_TOOLSET_ID)

    @_web_toolset_provider.setter
    def _web_toolset_provider(self, provider: ToolsetProvider | None) -> None:
        self._set_fixed_toolset(_WEB_TOOLSET_ID, provider)

    @property
    def _trigger_toolset_provider(self) -> ToolsetProvider | None:
        return self._builtin_toolset_providers.get(_TRIGGER_TOOLSET_ID)

    @_trigger_toolset_provider.setter
    def _trigger_toolset_provider(self, provider: ToolsetProvider | None) -> None:
        self._set_fixed_toolset(_TRIGGER_TOOLSET_ID, provider)

    @property
    def _workspace_ext_toolset_provider(self) -> ToolsetProvider | None:
        return self._builtin_toolset_providers.get(_WORKSPACE_EXT_TOOLSET_ID)

    @_workspace_ext_toolset_provider.setter
    def _workspace_ext_toolset_provider(self, provider: ToolsetProvider | None) -> None:
        self._set_fixed_toolset(_WORKSPACE_EXT_TOOLSET_ID, provider)

    @property
    def _crud_toolset_provider(self) -> ToolsetProvider | None:
        return self._builtin_toolset_providers.get(_CRUD_TOOLSET_ID)

    @_crud_toolset_provider.setter
    def _crud_toolset_provider(self, provider: ToolsetProvider | None) -> None:
        self._set_fixed_toolset(_CRUD_TOOLSET_ID, provider)

    @property
    def _canvas_toolset_provider(self) -> ToolsetProvider | None:
        return self._builtin_toolset_providers.get(_CANVAS_TOOLSET_ID)

    @_canvas_toolset_provider.setter
    def _canvas_toolset_provider(self, provider: ToolsetProvider | None) -> None:
        self._set_fixed_toolset(_CANVAS_TOOLSET_ID, provider)

    @property
    def _stored_files_toolset_provider(self) -> ToolsetProvider | None:
        return self._builtin_toolset_providers.get(_STORED_FILES_TOOLSET_ID)

    @_stored_files_toolset_provider.setter
    def _stored_files_toolset_provider(self, provider: ToolsetProvider | None) -> None:
        self._set_fixed_toolset(_STORED_FILES_TOOLSET_ID, provider)

    @property
    def _artifacts_toolset_provider(self) -> ToolsetProvider | None:
        return self._builtin_toolset_providers.get(_ARTIFACTS_TOOLSET_ID)

    @_artifacts_toolset_provider.setter
    def _artifacts_toolset_provider(self, provider: ToolsetProvider | None) -> None:
        self._set_fixed_toolset(_ARTIFACTS_TOOLSET_ID, provider)

    @property
    def _diagnostics_toolset_provider(self) -> ToolsetProvider | None:
        return self._builtin_toolset_providers.get(_DIAGNOSTICS_TOOLSET_ID)

    @_diagnostics_toolset_provider.setter
    def _diagnostics_toolset_provider(self, provider: ToolsetProvider | None) -> None:
        self._set_fixed_toolset(_DIAGNOSTICS_TOOLSET_ID, provider)

    # ---- Lookups ----------------------------------------------------------


    @property
    def storage_provider(self) -> "StorageProvider":
        """The storage the registry resolves rows from (read access checks on a toolset row use it)."""
        return self._sp

    async def _cached(
        self, kind: str, cache: dict[str, Any], key: str, build: Callable[[], Awaitable[Any]], *, retire_uncached: bool = False,
    ) -> Any:
        """``cache[key]`` or what ``build`` makes; not cached if an eviction or flush landed while building.

        ``retire_uncached`` (kinds tracked for in-flight calls) also retires it; an untracked kind would close under a
        caller.
        """
        cached = cache.get(key)
        if cached is not None:
            return cached
        lock = self._build_locks.setdefault((kind, key), asyncio.Lock())
        async with lock:
            cached = cache.get(key)
            if cached is not None:
                return cached
            generation = self._cache_generation
            adapter = await build()
            if self._cache_generation == generation:
                cache[key] = adapter
            elif retire_uncached:
                self._retirement.retire(adapter, f"{kind} {key}")
            return adapter

    @property
    def secret_provider(self) -> "SecretProvider | None":
        """The secret provider that built credentials resolve against."""
        return self._secret_provider

    async def resolve_llm_row(self, row: LLMProvider) -> LLMProvider:
        """Resolve a fetched LLM row's secret references as its recorded referrer; a disabled referrer fails closed."""
        return await resolve_row(
            row, self._secret_provider,
            identity=await referrer_identity(row, self._sp, site=f"llm provider {row.id!r}"),
            site=f"llm provider {row.id!r}",
        )

    async def llm_row(self, provider_id: str) -> LLMProvider:
        """The stored LLM row with secret references resolved, without building an adapter."""
        row = await self._sp.get_storage(LLMProvider).get(provider_id)
        if row is None:
            raise NotFoundError(
                f"LLMProvider {provider_id!r} does not exist"
            )
        return await self.resolve_llm_row(row)

    async def get_llm(self, provider_id: str) -> LLM:
        async def build() -> LLM:
            row = await self.llm_row(provider_id)
            return self._retirement.track(self._llm_factory(row))

        return await self._cached("llm", self._llm_cache, provider_id, build, retire_uncached=True)

    async def get_aggregated_llm(
        self,
        profile_id: str,
        *,
        resolve_member: "Callable[[str], Any]",
    ) -> "AggregatedLLM":
        """The cached :class:`AggregatedLLM` for a ``kind="aggregated"`` profile, so its round-robin cursor persists.

        Re-fetches the row AFTER sampling the cache generation, as :meth:`get_llm` does: a row the caller fetched
        earlier could hide an invalidation. ``resolve_member`` is used only on a miss.
        """
        async def build() -> "AggregatedLLM":
            row = await self._sp.get_storage(ModelProfile).get(profile_id)
            if row is None:
                raise NotFoundError(
                    f"ModelProfile {profile_id!r} does not exist"
                )
            from primer.llm.aggregated import AggregatedLLM
            return self._retirement.track(AggregatedLLM(row, resolve_member=resolve_member))

        return await self._cached("aggregated_llm", self._aggregated_llm_cache, profile_id, build, retire_uncached=True)

    async def get_embedder(self, provider_id: str) -> Embedder:
        async def build() -> Embedder:
            row = await self._sp.get_storage(EmbeddingProvider).get(provider_id)
            if row is None:
                raise NotFoundError(
                    f"EmbeddingProvider {provider_id!r} does not exist"
                )
            row = await resolve_row(
                row, self._secret_provider,
                identity=await referrer_identity(row, self._sp, site=f"embedding provider {provider_id!r}"),
                site=f"embedding provider {provider_id!r}",
            )
            return self._retirement.track(self._embedder_factory(row))

        return await self._cached("embedder", self._embedder_cache, provider_id, build, retire_uncached=True)

    async def get_cross_encoder(self, provider_id: str) -> CrossEncoder:
        async def build() -> CrossEncoder:
            row = await self._sp.get_storage(CrossEncoderProvider).get(provider_id)
            if row is None:
                raise NotFoundError(
                    f"CrossEncoderProvider {provider_id!r} does not exist"
                )
            row = await resolve_row(
                row, self._secret_provider,
                identity=await referrer_identity(row, self._sp, site=f"cross-encoder provider {provider_id!r}"),
                site=f"cross-encoder provider {provider_id!r}",
            )
            return self._retirement.track(self._cross_encoder_factory(row))

        return await self._cached("cross_encoder", self._cross_encoder_cache, provider_id, build, retire_uncached=True)

    async def toolsets_off_by_design(self) -> frozenset[str]:
        """The reserved toolsets this install has switched off on purpose (module :func:`toolsets_off_by_design`)."""
        return await toolsets_off_by_design(self._sp)

    async def get_toolset(self, toolset_id: str) -> ToolsetProvider:
        # Transparently resolve old `_*` ids to new prefix-less ids so
        # agent rows persisted before the rename continue to work.
        toolset_id = canonical_toolset_id(toolset_id)
        builtin = self._builtin_toolset_providers.get(toolset_id)
        if builtin is not None:
            # Only canvas may be disabled by an operator; CanvasSettings is not read for every lookup, or a broken row
            # would take the whole catalogue out.
            if (
                toolset_id == _CANVAS_TOOLSET_ID
                and toolset_id in await self.toolsets_off_by_design()
            ):
                raise NotFoundError(
                    f"Toolset {toolset_id!r} does not exist"
                )
            return builtin
        async def build() -> ToolsetProvider:
            row = await self._sp.get_storage(Toolset).get(toolset_id)
            if row is None:
                raise NotFoundError(
                    f"Toolset {toolset_id!r} does not exist"
                )
            # MCP header, env and OAuth client_secret values may hold ${secret:NAME}, resolved as the row's recorded
            # referrer; a disabled referrer fails closed.
            row = await resolve_row(
                row, self._secret_provider,
                identity=await referrer_identity(row, self._sp, site=f"toolset {toolset_id!r}"),
                site=f"toolset {toolset_id!r}",
            )
            return self._toolset_factory(row)

        return await self._cached("toolset", self._toolset_cache, toolset_id, build)

    # ---- Invalidation (private local helpers) ----------------------------

    async def _invalidate_llm_local(self, provider_id: str) -> None:
        async with self._lock:
            self._cache_generation += 1           # a build in flight for it must not cache what it read before
            adapter = self._llm_cache.pop(provider_id, None)
        if adapter is not None:
            self._retirement.retire(adapter)     # closed once its in-flight calls are done (GX-1)

    async def _invalidate_aggregated_llm_local(self, profile_id: str) -> None:
        async with self._lock:
            self._cache_generation += 1           # a build in flight for it must not cache what it read before
            adapter = self._aggregated_llm_cache.pop(profile_id, None)
        if adapter is not None:
            self._retirement.retire(adapter)     # closed once its in-flight calls are done (GX-1)

    async def _invalidate_embedder_local(self, provider_id: str) -> None:
        async with self._lock:
            self._cache_generation += 1           # a build in flight for it must not cache what it read before
            adapter = self._embedder_cache.pop(provider_id, None)
        if adapter is not None:
            self._retirement.retire(adapter)     # closed once its in-flight calls are done (GX-1)

    async def _invalidate_cross_encoder_local(self, provider_id: str) -> None:
        async with self._lock:
            self._cache_generation += 1           # a build in flight for it must not cache what it read before
            adapter = self._cross_encoder_cache.pop(provider_id, None)
        if adapter is not None:
            self._retirement.retire(adapter)     # closed once its in-flight calls are done (GX-1)

    async def _invalidate_toolset_local(self, toolset_id: str) -> None:
        # Transparently resolve old `_*` ids to new prefix-less ids.
        toolset_id = canonical_toolset_id(toolset_id)
        # Reserved internal toolsets are immutable: invalidation is a no-op.
        if toolset_id in RESERVED_TOOLSET_IDS:
            return
        async with self._lock:
            self._cache_generation += 1           # a build in flight for it must not cache what it read before
            adapter = self._toolset_cache.pop(toolset_id, None)
        if adapter is not None:
            try:
                await adapter.aclose()
            except Exception as exc:  # noqa: BLE001 -- best-effort
                logger.warning(
                    "ProviderRegistry: aclose failed on Toolset %r: %s",
                    toolset_id,
                    exc,
                )

    # ---- Invalidation (public -- routes through bus when bound) -----------

    async def invalidate_llm(self, provider_id: str) -> None:
        if self._invalidation_bus is not None:
            from primer.int.coordinator import InvalidationTopic
            await self._invalidation_bus.publish(
                InvalidationTopic.LLM_PROVIDER, provider_id,
            )
        else:
            await self._invalidate_llm_local(provider_id)

    async def invalidate_aggregated_llm(self, profile_id: str) -> None:
        if self._invalidation_bus is not None:
            from primer.int.coordinator import InvalidationTopic
            await self._invalidation_bus.publish(
                InvalidationTopic.AGGREGATED_MODEL_PROFILE, profile_id,
            )
        else:
            await self._invalidate_aggregated_llm_local(profile_id)

    async def invalidate_embedder(self, provider_id: str) -> None:
        if self._invalidation_bus is not None:
            from primer.int.coordinator import InvalidationTopic
            await self._invalidation_bus.publish(
                InvalidationTopic.EMBEDDING_PROVIDER, provider_id,
            )
        else:
            await self._invalidate_embedder_local(provider_id)

    async def invalidate_cross_encoder(self, provider_id: str) -> None:
        if self._invalidation_bus is not None:
            from primer.int.coordinator import InvalidationTopic
            await self._invalidation_bus.publish(
                InvalidationTopic.CROSS_ENCODER_PROVIDER, provider_id,
            )
        else:
            await self._invalidate_cross_encoder_local(provider_id)

    async def invalidate_toolset(self, toolset_id: str) -> None:
        if self._invalidation_bus is not None:
            from primer.int.coordinator import InvalidationTopic
            await self._invalidation_bus.publish(
                InvalidationTopic.TOOLSET, toolset_id,
            )
        else:
            await self._invalidate_toolset_local(toolset_id)

    # ---- Bus wiring -------------------------------------------------------

    async def bind_rate_limiter(self, rate_limiter: RateLimiter) -> None:
        """Wire the registry's adapter construction to the rate limiter.
        Idempotent."""
        self._rate_limiter = rate_limiter
        self._llm_factory = _build_default_llm_factory(
            rate_limiter=rate_limiter, trace_llm_io=self._trace_llm_io,
        )
        self._embedder_factory = _build_default_embedder_factory(rate_limiter=rate_limiter)
        self._cross_encoder_factory = _build_default_cross_encoder_factory(rate_limiter=rate_limiter)

    def _flush_caches_local(self) -> None:
        """Drop every cached adapter WITHOUT closing it, on a bus reconnect (invalidations may have been dropped).

        No lock (synchronous, no await). Not closed: one may serve an in-flight request. The generation bump stops a
        suspended ``get_*`` re-caching.
        """
        self._cache_generation += 1
        # The flushed adapters are retired, not dropped: an in-flight request keeps working on its own, and the adapter is closed once it is idle.
        for cache in (self._llm_cache, self._aggregated_llm_cache, self._embedder_cache, self._cross_encoder_cache):
            for adapter in cache.values():
                self._retirement.retire(adapter)
            cache.clear()
        self._toolset_cache.clear()

    async def bind_invalidation_bus(self, bus: InvalidationBus) -> None:
        """Wire the registry's cache eviction to the bus. Idempotent."""
        if self._invalidation_bus is not None:
            return
        from primer.int.coordinator import InvalidationTopic

        self._invalidation_bus = bus

        async def _llm(key: str) -> None:
            await self._invalidate_llm_local(key)

        async def _agg_llm(key: str) -> None:
            await self._invalidate_aggregated_llm_local(key)

        async def _embed(key: str) -> None:
            await self._invalidate_embedder_local(key)

        async def _cross(key: str) -> None:
            await self._invalidate_cross_encoder_local(key)

        async def _tool(key: str) -> None:
            await self._invalidate_toolset_local(key)

        # All topics share one broadcast channel, so a reconnect on any subscription flushes every cache.
        self._invalidation_subs.append(
            await bus.subscribe(
                InvalidationTopic.LLM_PROVIDER, _llm,
                on_reconnect=self._flush_caches_local,
            )
        )
        self._invalidation_subs.append(
            await bus.subscribe(
                InvalidationTopic.AGGREGATED_MODEL_PROFILE, _agg_llm,
                on_reconnect=self._flush_caches_local,
            )
        )
        self._invalidation_subs.append(
            await bus.subscribe(
                InvalidationTopic.EMBEDDING_PROVIDER, _embed,
                on_reconnect=self._flush_caches_local,
            )
        )
        self._invalidation_subs.append(
            await bus.subscribe(
                InvalidationTopic.CROSS_ENCODER_PROVIDER, _cross,
                on_reconnect=self._flush_caches_local,
            )
        )
        self._invalidation_subs.append(
            await bus.subscribe(
                InvalidationTopic.TOOLSET, _tool,
                on_reconnect=self._flush_caches_local,
            )
        )

    # ---- Lifecycle --------------------------------------------------------

    async def aclose(self) -> None:
        """Close every cached adapter and clear all caches."""
        for sub in self._invalidation_subs:
            try:
                await sub.aclose()
            except Exception:  # noqa: BLE001 -- best-effort
                pass
        self._invalidation_subs.clear()
        async with self._lock:
            adapters: list[Any] = (
                list(self._llm_cache.values())
                + list(self._aggregated_llm_cache.values())
                + list(self._embedder_cache.values())
                + list(self._cross_encoder_cache.values())
                + list(self._toolset_cache.values())
            )
            self._llm_cache.clear()
            self._aggregated_llm_cache.clear()
            self._embedder_cache.clear()
            self._cross_encoder_cache.clear()
            self._toolset_cache.clear()
        for adapter in adapters:
            try:
                await adapter.aclose()
            except Exception as exc:  # noqa: BLE001 -- best-effort
                logger.warning(
                    "ProviderRegistry: aclose failed on %s: %s",
                    type(adapter).__name__,
                    exc,
                )
        try:
            # The process-wide agent-runtime tool bridge (claude_code steps);
            # a no-op when no bridge was started on this process's loop.
            from primer.llm.claude_code.bridge import aclose_bridge

            await aclose_bridge()
        except Exception as exc:  # noqa: BLE001 -- best-effort
            logger.warning(
                "ProviderRegistry: aclose failed on the agent-runtime bridge: %s",
                exc,
            )
        await self._retirement.close_all()


__all__ = [
    "ProviderRegistry",
    "RESERVED_CROSS_ENCODER_IDS",
    "RESERVED_EMBEDDER_IDS",
    "RESERVED_LLM_IDS",
    "RESERVED_SSP_IDS",
    "RESERVED_TOOLSET_IDS",
    "RESERVED_TOOLSET_ROW_IDS",
    "RESERVED_TOOLSET_SCOPE_IDS",
    "RESERVED_WORKSPACE_PROVIDER_IDS",
    "canonical_toolset_id",
    "register_generated_api_toolset_ids",
    "toolsets_off_by_design",
]
