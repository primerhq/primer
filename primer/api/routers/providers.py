"""Provider entity routers (LLM, Embedding, CrossEncoder, Toolset): CRUD + Find plus per-kind routes.

PUT and DELETE invalidate the cached adapter in ProviderRegistry. The ``_discover_models`` routes probe a draft config
live and persist nothing.
"""

from __future__ import annotations

from primer.api.route_tools import CrudToolDeclaration, route_tool

import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from dataclasses import asdict
from typing import TYPE_CHECKING, Any, NoReturn
from uuid import uuid4

import httpx
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, ValidationError

from primer.access.person import Person, person_from_request
from primer.access.policy import catalogue_predicate, level_of, require, visible_predicate
from primer.common.hf_hub import MAX_MODELS_PER_CHECK, check_hf_models
from primer.llm._failure import describe_failure, scrubbed_event_text
from primer.llm.anthropic import _discover_anthropic_models
from primer.llm.antigravity.status import (
    MINIMUM_VERSION as ANTIGRAVITY_MINIMUM_VERSION,
    discover_models as discover_antigravity_models,
    runtime_status as antigravity_runtime_status,
)
from primer.llm.claude_code.process import child_env
from primer.llm.claude_code.status import (
    MINIMUM_VERSION,
    discover_models as discover_claude_code_models,
    runtime_status,
)
from primer.llm.codex.process import child_env as codex_child_env
from primer.llm.codex.status import (
    MINIMUM_VERSION as CODEX_MINIMUM_VERSION,
    discover_models as discover_codex_models,
    runtime_status as codex_runtime_status,
)
from primer.llm.gemini import _discover_gemini_models
from primer.llm.openrouter import _discover_openrouter_models

from primer.api.deps import (
    check_secret_references_on_write,
    get_cross_encoder_provider_storage,
    get_embedding_provider_storage,
    get_llm_provider_storage,
    get_mcp_oauth,
    get_model_profile_storage,
    get_principal,
    get_provider_registry,
    get_storage_provider,
    get_toolset_storage,
    require_admin,
    stamp_secret_referrer_on_write,
)
from primer.api.errors import common_responses
from primer.api.routers.access import make_access_router
from primer.model.access import AccessLevel
from primer.model.chat import tool_catalogue_flags
from primer.model.mcp_oauth import McpSignInRequiredError
from primer.model.except_ import (
    BadRequestError,
    ConfigError,
    NetworkError,
    NotFoundError,
    PrimerError,
    ToolsetUnreachableError,
)
from primer.api.registries import ProviderRegistry
from primer.api.registries.provider_registry import (
    RESERVED_CROSS_ENCODER_IDS,
    RESERVED_EMBEDDER_IDS,
    RESERVED_LLM_IDS,
    RESERVED_TOOLSET_ROW_IDS,
)
from primer.api.routers._cdc_hooks import register_cdc_kind
from primer.api.routers._crud import make_crud_router, preserve_masked_secrets_on_update
from primer.api.routers._probe_text import draft_error
from primer.api.routers._probe_text import validation_detail as _validation_detail
from primer.common.entity_checks import EntityCheckError
from primer.common.log import redact_credentials, redact_url_secrets
from primer.model.common import preserve_masked_secrets
from primer.toolset.toolset_checks import (
    check_mcp_url_resolves_public,
    check_new_toolset_id,
    check_oauth_resource_uri,
    check_python_toolset,
    oauth_settings_changed,
    own_python_source_version,
    toolset_admin_reason,
)
from primer.model.provider import (
    AntigravityConfig,
    AnthropicConfig,
    ClaudeCodeConfig,
    CodexConfig,
    CrossEncoderProvider,
    CrossEncoderProviderType,
    EmbeddingProvider,
    EmbeddingProviderType,
    GoogleConfig,
    LLMProvider,
    LLMProviderType,
    OpenAIEmbeddingFlavor,
    OpenChatFlavor,
    OpenResponsesFlavor,
    OpenRouterConfig,
    Toolset,
    ToolsetProviderType,
    TransportType,
)
from primer.api.routers._references import ReferenceCheck
from primer.model.storage import OffsetPage
from primer.model.tool_approval import ToolApprovalPolicy
from primer.secret.placeholders import resolve_row

if TYPE_CHECKING:
    from primer.int.secret_provider import SecretProvider


logger = logging.getLogger(__name__)


# ---- Reserved-id protection helpers ---------------------------------------



def _make_reserved_create_guard(reserved_ids: frozenset[str], kind: str):
    """Return an ``on_pre_create`` hook that rejects POST with a reserved id."""
    async def _guard(entity, request: Request) -> None:
        if entity.id in reserved_ids:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "reserved_id",
                    "kind": kind,
                    "reserved": sorted(reserved_ids),
                    "message": (
                        f"id {entity.id!r} is reserved and cannot be "
                        "created via the API"
                    ),
                },
            )
    _guard.__name__ = f"_reject_reserved_{kind}_create"
    return _guard


def _make_reserved_delete_guard(reserved_ids: frozenset[str], kind: str):
    """Return an ``on_pre_delete_id`` hook that rejects DELETE of a reserved id."""
    async def _guard(entity_id: str, request: Request) -> None:
        if entity_id in reserved_ids:
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "reserved_id_protected",
                    "kind": kind,
                    "message": (
                        f"id {entity_id!r} is a reserved {kind} and "
                        "cannot be deleted"
                    ),
                },
            )
    _guard.__name__ = f"_reject_reserved_{kind}_delete"
    return _guard


def _create_with_reference_check(reserved_ids: frozenset[str], kind: str):
    """Create door: refuse a reserved id; a credential field may only name a secret the writer can use (422
    ``secret_not_usable``); stamp the referrer.
    """
    guard = _make_reserved_create_guard(reserved_ids, kind)

    async def _hook(entity, request: Request) -> None:
        await guard(entity, request)
        await check_secret_references_on_write(entity, request)
        stamp_secret_referrer_on_write(entity, None, request)

    _hook.__name__ = f"_reject_reserved_{kind}_create_with_reference_check"
    return _hook


def _update_with_reference_check(kind: str):
    """Update door: restore the served masks first, so a PUT that carries a mask back is checked and stamped on the
    stored value it keeps.
    """
    async def _hook(entity, existing, request: Request) -> None:
        await preserve_masked_secrets_on_update(entity, existing, request)
        await check_secret_references_on_write(entity, request)
        stamp_secret_referrer_on_write(entity, existing, request)

    _hook.__name__ = f"_preserve_masks_and_check_{kind}_update"
    return _hook


# ---- Discovery body shapes -------------------------------------------------


class _DiscoverModelsBody(BaseModel):
    """Body for ``POST /v1/<entity>/_discover_models``.

    A draft provider config -- same shape as a real provider entry but
    without ``id``, ``models``, or ``limits`` (the endpoint synthesizes
    those to satisfy the model validator before constructing the
    transient adapter).
    """

    provider: str = Field(..., description="Provider type discriminator.")
    config: dict[str, Any] = Field(
        ..., description="Provider-specific connection config.",
    )
def _probe_failure(message: str) -> BadRequestError:
    """The 400 a probe raises, URL-borne credentials masked.

    httpx and pydantic print ``user:password@`` URLs, and the message reaches the response, ``last_error`` and
    ``/v1/setup/state``.
    """
    return BadRequestError(redact_url_secrets(message))


def _reraise_masked(exc: BadRequestError, provider: Any) -> NoReturn:
    """Re-raise a probe's 400 with the stub ``provider``'s configured credentials masked too: h11 prints an invalid
    header value (a key with a trailing newline) whole.

    With no stub (``None``) only the URL-borne ones are masked.
    """
    if provider is None:
        text = redact_url_secrets(exc.message)
        if text == exc.message:
            raise exc
        raise type(exc)(text, code=exc.code, status_code=exc.status_code, cause=exc.cause) from exc
    masked = describe_failure(exc, exc, provider)
    if masked is exc:
        raise exc
    raise masked from exc


def _build_stub_provider(
    model_cls: type,
    *,
    provider: str,
    config: dict[str, Any],
    models: list[dict[str, Any]],
) -> Any:
    """A transient provider row for a probe, validated by the real model so a bad config is a 400 with the field
    path.
    """
    try:
        return model_cls.model_validate({
            "id": f"_probe_{uuid4().hex[:8]}",
            "provider": provider,
            "config": config,
            "models": models,
            "limits": {"max_concurrency": 1},
        })
    except ValidationError as e:
        raise _probe_failure(
            "Draft provider failed validation: " + _validation_detail(e),
        ) from e


# ---- cascade-invalidation hooks --------------------------------------------


def _make_invalidator(method_name: str):
    """Build a CRUD-router hook that invalidates the named cache slot
    on the request's :class:`ProviderRegistry`."""
    async def _hook(entity_id: str, request: Request) -> None:
        registry: ProviderRegistry = request.app.state.provider_registry
        await getattr(registry, method_name)(entity_id)
    _hook.__name__ = f"_invalidate_{method_name.removeprefix('invalidate_')}"
    return _hook


_invalidate_llm = _make_invalidator("invalidate_llm")
_invalidate_embedder = _make_invalidator("invalidate_embedder")
_invalidate_cross_encoder = _make_invalidator("invalidate_cross_encoder")
_invalidate_toolset = _make_invalidator("invalidate_toolset")


# ---- LLMProvider router ----------------------------------------------------

# ---------- _types: form metadata for the console's provider form ---------
# Served here because the enums live here. Mount these BEFORE their CRUD siblings (_app_routes.py), or
# ``/{provider_id}`` swallows ``_types``.


def _form_field(
    key: str,
    label: str,
    type_: str,
    *,
    required: bool = False,
    help_: str = "",
    options: list[str] | None = None,
    placeholder: str = "",
) -> dict[str, Any]:
    """One form-field descriptor for the console's parameterized form."""
    field: dict[str, Any] = {
        "key": key,
        "label": label,
        "type": type_,
        "required": required,
    }
    if help_:
        field["help"] = help_
    if options is not None:
        field["options"] = options
    if placeholder:
        field["placeholder"] = placeholder
    return field


def _base_url_field() -> dict[str, Any]:
    return _form_field(
        "url",
        "Base URL",
        "url",
        required=True,
        placeholder="https://api.openai.com/v1",
    )


def _optional_api_key_field() -> dict[str, Any]:
    return _form_field(
        "api_key",
        "API key (optional)",
        "password",
        help_=(
            "Leave blank for unauthenticated endpoints (LM Studio, "
            "self-hosted vLLM); the upstream returns 401 at call time if "
            "it does require auth."
        ),
    )


def _vendor_api_key_field(vendor: str) -> dict[str, Any]:
    return _form_field(
        "api_key",
        "API key (optional)",
        "password",
        help_=(
            f"Required for the real {vendor} API; leave blank only when an "
            "upstream proxy supplies auth."
        ),
    )


def _models_row_field(example: str) -> dict[str, Any]:
    return _form_field(
        "models",
        "Models",
        "model_list",
        required=True,
        help_=(
            f"At least one model name (for example {example}); the row is "
            "rejected without one. Model list comes from the provider row, "
            "not a live introspection of the upstream (T0025): adding a "
            "model here does not check that the provider serves it."
        ),
    )


def _with_limits(types: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """``limits.max_concurrency`` has no default on any model-family row, so a form without the Limits block always gets
    a 422.
    """
    for meta in types.values():
        meta["limits"] = True
    return types


llm_provider_types_router = APIRouter(tags=["providers"])
embedding_provider_types_router = APIRouter(tags=["providers"])
cross_encoder_provider_types_router = APIRouter(tags=["providers"])


@llm_provider_types_router.get(
    "/llm_providers/_types",
    summary=(
        "Provider-type metadata for the console form: the field shape an "
        "operator fills in per LLM provider type."
    ),
)
@route_tool(scoped_id="providers__list_llm_provider_types")
async def list_llm_provider_types() -> dict[str, dict[str, Any]]:
    return _with_limits({
        LLMProviderType.OPENRESPONSES.value: {
            "label": "OpenAI Responses API (openresponses)",
            "config_fields": [
                _base_url_field(),
                _optional_api_key_field(),
                _form_field(
                    "flavor",
                    "Flavor",
                    "enum",
                    options=[f.value for f in OpenResponsesFlavor],
                ),
            ],
            "row_fields": [],
            "discoverable": True,
        },
        LLMProviderType.OPENCHAT.value: {
            "label": "OpenAI-compatible Chat Completions (openchat)",
            "config_fields": [
                _base_url_field(),
                _optional_api_key_field(),
                _form_field(
                    "flavor",
                    "Flavor",
                    "enum",
                    options=[f.value for f in OpenChatFlavor],
                    help_=(
                        "The program that serves the models, also when a gateway sits in front of it. Choose vllm "
                        "for a vLLM server. It decides how reasoning is switched on and off."
                    ),
                ),
            ],
            "row_fields": [],
            "discoverable": True,
        },
        LLMProviderType.GEMINI.value: {
            "label": "Google Gemini",
            "config_fields": [_vendor_api_key_field("Gemini")],
            "row_fields": [],
            "discoverable": True,
        },
        LLMProviderType.ANTHROPIC.value: {
            "label": "Anthropic",
            "config_fields": [_vendor_api_key_field("Anthropic")],
            "row_fields": [],
            "discoverable": True,
        },
        LLMProviderType.OLLAMA.value: {
            "label": "Ollama",
            "config_fields": [
                _form_field(
                    "url",
                    "Base URL",
                    "url",
                    required=True,
                    placeholder="http://localhost:11434",
                ),
                _optional_api_key_field(),
            ],
            "row_fields": [],
            "discoverable": True,
        },
        LLMProviderType.OPENROUTER.value: {
            "label": "OpenRouter",
            "config_fields": [
                _form_field(
                    "api_key",
                    "API key",
                    "password",
                    required=True,
                    help_=(
                        "Required: the OpenRouter upstream is always remote "
                        "and always authenticated."
                    ),
                ),
                _form_field(
                    "app_name",
                    "App name (optional)",
                    "text",
                    placeholder="primer-staging",
                    help_="Sent as X-Title for OpenRouter app attribution.",
                ),
                _form_field(
                    "app_url",
                    "App URL (optional)",
                    "url",
                    placeholder="https://primer.example",
                    help_="Sent as HTTP-Referer for OpenRouter attribution.",
                ),
            ],
            "row_fields": [],
            "discoverable": True,
        },
        LLMProviderType.CLAUDE_CODE.value: {
            "label": "Claude Code",
            "config_fields": [
                _form_field(
                    "binary_path",
                    "CLI path",
                    "text",
                    placeholder="claude",
                    help_="Path or name of the claude CLI on every worker host",
                ),
                _form_field(
                    "pass_env",
                    "Pass-through variables",
                    "text",
                    help_="Comma-separated environment variable names, for example HTTPS_PROXY",
                ),
            ],
            "row_fields": [],
            "discoverable": True,
        },
        LLMProviderType.CODEX.value: {
            "label": "Codex",
            "config_fields": [
                _form_field(
                    "binary_path",
                    "CLI path",
                    "text",
                    placeholder="codex",
                    help_="Path or name of the codex CLI on every worker host",
                ),
                _form_field(
                    "codex_home",
                    "Codex home (optional)",
                    "text",
                    placeholder="~/.codex",
                    help_="Directory holding Codex auth.json on worker hosts; defaults to CODEX_HOME or ~/.codex",
                ),
                _form_field(
                    "pass_env",
                    "Pass-through variables",
                    "text",
                    help_="Comma-separated environment variable names, for example HTTPS_PROXY",
                ),
            ],
            "row_fields": [],
            "discoverable": True,
        },
        LLMProviderType.ANTIGRAVITY.value: {
            "label": "Antigravity",
            "config_fields": [
                _form_field(
                    "binary_path",
                    "CLI path",
                    "text",
                    placeholder="agy",
                    help_="Path or name of the agy CLI on every worker host",
                ),
                _form_field(
                    "gemini_home",
                    "Gemini home (optional)",
                    "text",
                    placeholder="~/.gemini",
                    help_="Directory holding antigravity-cli state on worker hosts; defaults to ~/.gemini",
                ),
                _form_field(
                    "pass_env",
                    "Pass-through variables",
                    "text",
                    help_="Comma-separated environment variable names, for example HTTPS_PROXY",
                ),
            ],
            "row_fields": [],
            "discoverable": True,
        },
    })


@embedding_provider_types_router.get(
    "/embedding_providers/_types",
    summary="Provider-type metadata for the embedding provider form.",
)
@route_tool(scoped_id="providers__list_embedding_provider_types")
async def list_embedding_provider_types() -> dict[str, dict[str, Any]]:
    return _with_limits({
        EmbeddingProviderType.OPENAI.value: {
            "label": "OpenAI / OpenAI-compatible",
            "config_fields": [
                _base_url_field(),
                _optional_api_key_field(),
                _form_field(
                    "flavor",
                    "Flavor",
                    "enum",
                    options=[f.value for f in OpenAIEmbeddingFlavor],
                ),
            ],
            "row_fields": [_models_row_field("text-embedding-3-small")],
            "discoverable": True,
        },
        EmbeddingProviderType.HUGGINGFACE.value: {
            "label": "HuggingFace (local sentence-transformers)",
            "config_fields": [
                _form_field(
                    "token",
                    "API token (optional)",
                    "password",
                    help_=(
                        "Used to pull models from the Hugging Face Hub and "
                        "to check them. Needed only for gated or private "
                        "models."
                    ),
                ),
            ],
            "row_fields": [_models_row_field("BAAI/bge-base-en-v1.5")],
            "discoverable": False,
        },
        EmbeddingProviderType.GEMINI.value: {
            "label": "Google Gemini",
            "config_fields": [_vendor_api_key_field("Gemini")],
            "row_fields": [_models_row_field("gemini-embedding-001")],
            "discoverable": True,
        },
    })


@cross_encoder_provider_types_router.get(
    "/cross_encoder_providers/_types",
    summary="Provider-type metadata for the cross-encoder provider form.",
)
@route_tool(scoped_id="providers__list_cross_encoder_provider_types")
async def list_cross_encoder_provider_types() -> dict[str, dict[str, Any]]:
    return _with_limits({
        CrossEncoderProviderType.HUGGINGFACE.value: {
            "label": "HuggingFace (local sentence-transformers)",
            "config_fields": [
                _form_field(
                    "token",
                    "HF token (optional for public repos)",
                    "password",
                    help_=(
                        "Needed only for gated repositories; BAAI and "
                        "cross-encoder/* rerankers are public."
                    ),
                ),
            ],
            "row_fields": [_models_row_field("BAAI/bge-reranker-v2-m3")],
            "discoverable": False,
        },
    })


# Draft tests: embedding and cross-encoder providers.
#
# ``POST .../_test`` for an unsaved form always answers HTTP 200 ``{ok, ...}`` and stores nothing; the draft is
# validated as the real model, so the message is its own. Route functions are not named ``test_*``: pytest would collect
# them from any test module that imports them.


class _ModelProviderDraft(BaseModel):
    """A half-filled embedding or cross-encoder form, deliberately all-optional and loosely typed.

    The point of ``_test`` is to answer a draft the console has not finished typing. Typing the fields here would make FastAPI reject a wrong shape with a 422 before the
    handler could say WHICH field is wrong, so validation happens inside, against the real row model (the same reason as the speech drafts, ``speech._SttDraft``).
    ``id`` and ``limits`` are accepted and ignored: nothing is stored and nothing is rate limited.
    """

    id: str | None = None
    provider: str | None = None
    config: Any = None
    models: Any = None
    limits: Any = None


def _invalid_draft(text: str) -> dict[str, Any]:
    return {"ok": False, "error": f"invalid draft: {text}"}


def _validated_draft(model_cls: type, draft: dict[str, Any], *, default_provider: str | None = None) -> Any:
    """``draft`` as a transient ``model_cls`` row, the class's own ``ValidationError`` if it cannot be one.

    Missing ``config`` is empty and ``models`` gets a placeholder (a Hub check reads the draft's own); ``id`` and
    ``limits`` are synthesised whatever the draft holds.
    """
    body: dict[str, Any] = {
        "id": f"_probe_{uuid4().hex[:8]}",
        "config": {} if draft.get("config") is None else draft["config"],
        "models": draft.get("models") or [{"name": "_probe"}],
        "limits": {"max_concurrency": 1},
    }
    provider = draft.get("provider") or default_provider
    if provider is not None:
        body["provider"] = provider
    return model_cls.model_validate(body)


def _draft_failure(exc: BaseException, config: Any) -> str:
    """What a failed probe says, with the draft's configured secrets (its key, the password of its Base URL) and any URL credentials masked out of it."""
    text = exc.message if isinstance(exc, BadRequestError) else f"{type(exc).__name__}: {exc}"
    return scrubbed_event_text(text, SimpleNamespace(config=config))


async def _hub_draft_test(draft: dict[str, Any], row: Any) -> dict[str, Any]:
    """The Hub check of a Hugging Face draft (embedding or cross encoder): one verdict per model the DRAFT names."""
    if not draft.get("models"):
        return _invalid_draft("models: give at least one model name to check")
    if len(row.models) > MAX_MODELS_PER_CHECK:
        return _invalid_draft(f"models: at most {MAX_MODELS_PER_CHECK} model names can be checked at once")
    token = row.config.token.get_secret_value() if row.config.token is not None else None
    checks = await check_hf_models([model.name for model in row.models], token=token or None)
    failed = [check for check in checks if not check.ok]
    answer: dict[str, Any] = {
        "ok": not failed,
        "models": [check.name for check in checks if check.ok],
        "checks": [check.model_dump() for check in checks],
    }
    if failed:
        listed = ", ".join(f"{check.name} ({check.status})" for check in failed)
        answer["error"] = f"{len(failed)} of {len(checks)} models failed the Hub check: {listed}"
    return answer


async def _resolve_draft_row(
    row: Any, identity: Person | None, provider: "SecretProvider | None", *, site: str,
) -> Any:
    """Resolve a draft's ``${secret:NAME}`` credentials as the acting identity before the probe.

    A name it may not use raises ``ConfigError``; a ``None`` identity reads only public and env secrets.
    """
    return await resolve_row(row, provider, identity=identity, site=site)


def _draft_resolution_context(
    request: Request | None, identity: Person | None, provider: "SecretProvider | None",
) -> tuple[Person | None, "SecretProvider | None"]:
    """Who resolves a draft probe and with which secret provider: the request's caller and app state for a live request; the identity and provider the tool path passes otherwise."""
    if request is not None:
        return person_from_request(request), getattr(request.app.state, "secret_provider", None)
    return identity, provider


async def embedding_draft_test(
    draft: dict[str, Any], request: Request | None = None, *,
    identity: Person | None = None, provider: "SecretProvider | None" = None,
) -> dict[str, Any]:
    """Test a draft embedding provider; stores nothing.

    Answers ``{ok, models}`` (Hugging Face adds ``checks``) or ``{ok: false, error}`` with secrets masked. Only a secret
    the caller may not use raises (``ConfigError``). With ``request=None`` (system tools) secrets resolve as
    ``identity`` with ``provider``.
    """
    try:
        row = _validated_draft(EmbeddingProvider, draft)
    except ValidationError as exc:
        return _invalid_draft(draft_error(exc))
    ident, prov = _draft_resolution_context(request, identity, provider)
    row = await _resolve_draft_row(row, ident, prov, site="the draft embedding provider")
    if row.provider is EmbeddingProviderType.HUGGINGFACE:
        return await _hub_draft_test(draft, row)
    config = _unwrap_secrets(row.config.model_dump(mode="python"))
    try:
        if row.provider is EmbeddingProviderType.OPENAI:
            found = await _probe_openai_compatible_models(config)
        elif row.provider is EmbeddingProviderType.GEMINI:
            found = await _probe_gemini_models(config, method="embedContent")
        else:
            # A kind added to EmbeddingProviderType without a test arm here: say so instead of probing it as something it is not.
            return {"ok": False, "error": f"a draft test is not available for embedding provider {row.provider.value!r}"}
    except Exception as exc:  # noqa: BLE001 -- a diagnostic that never raises: whatever the probe said is the answer
        return {"ok": False, "error": _draft_failure(exc, row.config)}
    return {"ok": True, "models": [model["name"] for model in found["models"]]}


async def cross_encoder_draft_test(
    draft: dict[str, Any], request: Request | None = None, *,
    identity: Person | None = None, provider: "SecretProvider | None" = None,
) -> dict[str, Any]:
    """Hub check of the models a draft cross-encoder names (answers as :func:`embedding_draft_test`).

    The Hub token resolves as the caller first; ``request=None`` uses ``identity`` and ``provider``.
    """
    try:
        row = _validated_draft(CrossEncoderProvider, draft, default_provider=CrossEncoderProviderType.HUGGINGFACE.value)
    except ValidationError as exc:
        return _invalid_draft(draft_error(exc))
    ident, prov = _draft_resolution_context(request, identity, provider)
    row = await _resolve_draft_row(row, ident, prov, site="the draft cross-encoder provider")
    return await _hub_draft_test(draft, row)


@embedding_provider_types_router.post(
    "/embedding_providers/_test",
    responses=common_responses(500),
    summary=(
        "Test a draft embedding provider before it is saved: list the models an openai or gemini server offers, or check each named Hugging Face model on the Hub. "
        "Returns {ok, models} or {ok=false, error}."
    ),
)
@route_tool(scoped_id="providers__draft_test_embedding_provider")
async def draft_test_embedding_provider(
    body: _ModelProviderDraft, request: Request,
) -> dict[str, Any]:
    return await embedding_draft_test(body.model_dump(), request)


@cross_encoder_provider_types_router.post(
    "/cross_encoder_providers/_test",
    responses=common_responses(500),
    summary=(
        "Test a draft cross-encoder provider before it is saved: check each named Hugging Face model on the Hub with the token. "
        "Returns {ok, models, checks} or {ok=false, error}."
    ),
)
@route_tool(scoped_id="providers__draft_test_cross_encoder_provider")
async def draft_test_cross_encoder_provider(
    body: _ModelProviderDraft, request: Request,
) -> dict[str, Any]:
    return await cross_encoder_draft_test(body.model_dump(), request)


llm_provider_router = make_crud_router(
    model_cls=LLMProvider,
    grantable=True,
    storage_dep=get_llm_provider_storage,
    plural="llm_providers",
    tool_declaration=CrudToolDeclaration(
        resource_id="llm_providers",
        generated_operations=frozenset({"find"}),
        curated_tool_ids={
            "create": ("system__create_llm_provider",),
            "get": ("system__get_llm_provider",),
            "list": ("system__list_llm_providers",),
            "update": ("system__update_llm_provider",),
            "delete": ("system__delete_llm_provider",),
        },
    ),
    tag="llm-providers",
    on_update=_invalidate_llm,
    on_delete=_invalidate_llm,
    on_pre_create=_create_with_reference_check(RESERVED_LLM_IDS, "llm_provider"),
    on_pre_update=_update_with_reference_check("llm_provider"),
    on_pre_delete_id=_make_reserved_delete_guard(RESERVED_LLM_IDS, "llm_provider"),
)


@llm_provider_router.post(
    "/llm_providers/{provider_id}/invalidate",
    status_code=204,
    summary="Invalidate cached LLM adapter",
    responses=common_responses(500),
)
@route_tool(scoped_id="llm_providers__invalidate_llm_provider")
async def invalidate_llm_provider(
    provider_id: str = Path(..., description="LLMProvider id"),
    registry: ProviderRegistry = Depends(get_provider_registry),
) -> None:
    await registry.invalidate_llm(provider_id)


@llm_provider_router.get(
    "/llm_providers/{provider_id}/models",
    summary="List the model names registered on this provider",
    responses=common_responses(404, 500),
)
@route_tool(scoped_id="llm_providers__get_llm_provider_models")
async def get_llm_provider_models(
    provider_id: str = Path(..., description="LLMProvider id"),
    profiles=Depends(get_model_profile_storage),
    providers=Depends(get_llm_provider_storage),
) -> dict:
    """Return the distinct model names this provider can serve.

    Derived from the provider's :class:`ModelProfile` rows rather than the
    adapter: profiles replaced ``LLMProvider.models[]`` as the registry of
    what a provider serves, so this is a storage query and no longer needs
    to construct an adapter. Several profiles may share a model name (that
    is the point of profiles), so names are deduplicated.

    For a LIVE probe of what the upstream actually offers, use
    ``POST /v1/llm_providers/_discover_models`` -- that is what the
    console's Fetch action drives.
    """
    from primer.storage.q import Q
    from primer.model.except_ import NotFoundError
    from primer.model.model_profile import ModelProfile
    from primer.model.storage import OffsetPage

    # No profiles yet ([]) and no such provider (404) are different answers, so check the row.
    if await providers.get(provider_id) is None:
        raise NotFoundError(f"LLMProvider {provider_id!r} does not exist")

    names: list[str] = []
    offset = 0
    while True:
        page = await profiles.find(
            Q(ModelProfile).where("provider_id", provider_id).build(),
            OffsetPage(offset=offset, length=200, want_total=False),
        )
        names.extend(p.model_name for p in page.items)
        if len(page.items) < 200:
            break
        offset += 200
    return {"models": sorted(set(names))}


@llm_provider_router.get(
    "/llm_providers/{provider_id}/model_settings",
    summary="List the model settings this provider's profiles may set",
    responses=common_responses(404, 500),
)
@route_tool(scoped_id="llm_providers__get_llm_provider_model_settings")
async def get_llm_provider_model_settings(
    provider_id: str = Path(..., description="LLMProvider id"),
    providers=Depends(get_llm_provider_storage),
) -> dict:
    """Return the settings catalogue a profile on this provider may set.

    The catalogue is a property of the provider's WIRE (its type, plus its
    flavor where it has one), not of the row, so a provider with no profiles
    yet answers the same object as one with many. The console's Provider
    settings form reads it, and a profile saved with a key it does not name
    is refused at the write door.
    """
    from primer.llm.settings_catalogue import catalogue_for, wire_of
    from primer.model.except_ import NotFoundError
    from primer.model.model_profile import ReasoningLevel

    provider = await providers.get(provider_id)
    if provider is None:
        raise NotFoundError(f"LLMProvider {provider_id!r} does not exist")

    flavor = getattr(provider.config, "flavor", None)
    wire = wire_of(provider.provider.value, flavor.value if flavor is not None else None)
    return {
        "provider_type": provider.provider.value,
        "flavor": flavor.value if flavor is not None else None,
        "reasoning_levels": [level.value for level in ReasoningLevel],
        **catalogue_for(wire).to_dict(),
    }


@llm_provider_router.get(
    "/llm_providers/{provider_id}/runtime_status",
    summary="Check the agent-runtime CLI on the host this worker runs on",
    responses=common_responses(404, 500),
)
@route_tool(scoped_id="llm_providers__get_llm_provider_runtime_status")
async def get_llm_provider_runtime_status(
    provider_id: str = Path(..., description="LLMProvider id"),
    providers=Depends(get_llm_provider_storage),
) -> dict:
    """Live-check the CLI an agent-runtime provider drives, on THIS host.

    The row must exist and be an agent-runtime provider (claude_code,
    codex or antigravity; 404 otherwise). The answer is ``runtime_status``' five fields (host,
    installed, version, logged_in, meets_minimum): the CLI's auth output
    carries account details (email, org) and none of them are read, so none
    can come back here. The CLI runs with a scrubbed environment.
    """
    from primer.model.except_ import NotFoundError

    row = await providers.get(provider_id)
    if row is None:
        raise NotFoundError(f"LLMProvider {provider_id!r} does not exist")
    if row.provider is LLMProviderType.CLAUDE_CODE:
        st = await runtime_status(row.config.binary_path, env=child_env(row.config.pass_env))
    elif row.provider is LLMProviderType.CODEX:
        st = await codex_runtime_status(
            row.config.binary_path,
            codex_home=row.config.codex_home,
            env=codex_child_env(row.config.pass_env),
        )
    elif row.provider is LLMProviderType.ANTIGRAVITY:
        st = await antigravity_runtime_status(
            row.config.binary_path,
            gemini_home=row.config.gemini_home,
            pass_env=row.config.pass_env,
        )
    else:
        raise NotFoundError(
            f"LLMProvider {provider_id!r} is a {row.provider.value} provider; "
            "runtime_status exists only for agent-runtime providers",
        )
    return asdict(st)


@llm_provider_router.post(
    "/llm_providers/_discover_models",
    summary="Probe a draft LLM provider for its model list",
    responses=common_responses(400, 422, 502),
)
@route_tool(scoped_id="llm_providers__discover_llm_models")
async def discover_llm_models(
    request: Request,
    body: _DiscoverModelsBody = Body(...),
) -> dict:
    """Live-probe the upstream provider for its available models.

    Used by the console's "Fetch Models" button before any provider
    has been persisted. Returns ``{"models": [{name, context_length?}, ...]}``.

    For a provider that IS already persisted, use
    ``GET /v1/llm_providers/{id}/discovered_models`` instead: secrets are
    redacted on the wire, so a config round-tripped through a GET cannot
    authenticate a probe.

    ``ollama``, ``openresponses``, ``openchat``, ``openrouter``,
    ``anthropic``, and ``gemini`` expose a live list-models API. Any
    other provider type returns 400; the console then offers to register
    the provider without models.

    A credential typed into the draft may hold ``${secret:NAME}``: it is resolved as the caller before the probe reaches upstream,
    so the upstream gets the key; a name the caller may not use is the
    resolution's ``ConfigError`` (naming the secret), and nothing is sent.
    """
    return await _probe_llm_models(body.provider, body.config, request=request)


@llm_provider_router.get(
    "/llm_providers/{provider_id}/discovered_models",
    summary="Live-probe a saved LLM provider for its upstream model list",
    responses=common_responses(400, 404, 502),
)
@route_tool(scoped_id="llm_providers__discover_saved_llm_models")
async def discover_saved_llm_models(
    provider_id: str = Path(..., description="LLMProvider id"),
    providers=Depends(get_llm_provider_storage),
    registry=Depends(get_provider_registry),
) -> dict:
    """Live-probe a provider that already exists, using its stored config.

    Distinct from ``GET /llm_providers/{id}/models``, which reports what is
    REGISTERED (its ModelProfile rows). This reports what the upstream
    currently OFFERS; the difference is what the console's Fetch action
    turns into new profiles.

    The draft-config variant above cannot serve the provider detail page:
    the row the console holds has its secrets redacted, so replaying that
    config would probe with ``"**********"`` as the API key. Reading the
    stored row server-side keeps the real secret where it belongs.

    Returns the same ``{"models": [...]}`` shape, which the console turns
    into :class:`ModelProfile` rows -- discovery lists what the upstream
    offers; a profile is what this deployment chooses to register.

    This is the one place a REAL, stored
    provider is actually probed (the draft-config sibling above has no
    persisted row to stamp), so success/failure here is stamped onto
    ``last_probe_at``/``last_probe_ok``/``last_error`` before the
    original outcome (result or re-raise) proceeds. The stamp writes those
    three fields and nothing else (:func:`_stamp_saved_probe`).

    The stored credential may hold ``${secret:NAME}``: the row
    is resolved by the registry as its recorded referrer BEFORE the probe -- unwrapping without resolving
    would send the placeholder upstream and answer 401. A referrer who may
    not use a name is the probe's own ``ConfigError`` (naming the secret),
    stamped like any probe failure, and nothing reaches the upstream.
    """
    row = await providers.get(provider_id)
    if row is None:
        raise NotFoundError(f"LLMProvider {provider_id!r} does not exist")
    # ``mode="json"`` would re-mask SecretStr and send ``**********`` upstream: dump in python mode and unwrap.
    now = datetime.now(UTC)
    try:
        resolved = await registry.resolve_llm_row(row)
        config = _unwrap_secrets(resolved.config.model_dump(mode="python"))
        result = await _probe_llm_models(
            str(getattr(resolved.provider, "value", resolved.provider)), config,
        )
    except ConfigError as exc:
        await _stamp_saved_probe(providers, row, at=now, ok=False, error=str(exc))
        raise
    except BadRequestError as exc:
        await _stamp_saved_probe(providers, row, at=now, ok=False, error=str(exc))
        raise
    await _stamp_saved_probe(providers, row, at=now, ok=True, error=None)
    return result


_PROBE_STAMP_FIELDS = frozenset({"last_probe_at", "last_probe_ok", "last_error"})


async def _stamp_saved_probe(providers: Any, row: Any, *, at: datetime, ok: bool, error: str | None) -> None:
    """Write ONLY the probe stamp: a probe takes seconds, and a whole-row write would revert an edit saved meanwhile.

    ``patch_if`` is guarded on the kind and ``url`` probed, so a changed or deleted row is not stamped.
    """
    from primer.model.except_ import NotFoundError
    from primer.storage import raw_generation
    from primer.storage.cas import patch_if_checked

    stamp = row.model_copy(update={"last_probe_at": at, "last_probe_ok": ok, "last_error": error}).model_dump(
        mode="json", include=set(_PROBE_STAMP_FIELDS),
    )
    where: dict[Any, list[Any]] = {"provider": [raw_generation(row, "provider")]}
    config = raw_generation(row, "config")
    if isinstance(config, dict) and "url" in config:
        where[("config", "url")] = [config["url"]]
    try:
        written = await patch_if_checked(providers, row.id, stamp, where=where)
    except NotFoundError:
        logger.info("LLMProvider %s was deleted while it was probed; the probe is not stamped", row.id)
        return
    if written is None:
        logger.info("LLMProvider %s changed kind or URL while it was probed; the probe is not stamped", row.id)


def _unwrap_secrets(value: Any) -> Any:
    """Replace every ``SecretStr`` with its value: probes put config into headers, and a mask sent there looks like a
    bad key.
    """
    from pydantic import SecretStr

    if isinstance(value, SecretStr):
        return value.get_secret_value()
    if isinstance(value, dict):
        return {k: _unwrap_secrets(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_unwrap_secrets(v) for v in value]
    return value


async def _probe_llm_models(
    provider: str, config: dict[str, Any], *, request: Request | None = None,
) -> dict:
    """Live list-models probe by provider type, via the native list endpoint and not the adapter; failures are masked.

    A draft probe (``request`` given) resolves ``${secret:NAME}`` as the caller first; a saved probe's config arrives
    resolved.
    """

    # The stub surfaces config shape errors and is what failure text is masked against; it is never persisted or run.
    stub = _build_stub_provider(
        LLMProvider,
        provider=provider,
        config=config,
        models=[{"name": "_probe", "context_length": 1}],
    )
    if request is not None:
        stub = await resolve_row(
            stub, getattr(request.app.state, "secret_provider", None),
            identity=person_from_request(request),
            site="the draft LLM provider",
        )
        config = _unwrap_secrets(stub.config.model_dump(mode="python"))
    try:
        return await _dispatch_llm_probe(provider, config)
    except BadRequestError as exc:
        _reraise_masked(exc, stub)


async def _dispatch_llm_probe(provider: str, config: dict[str, Any]) -> dict:
    """The live list-models probe of ``provider``, by type; raises the 400 :func:`_probe_failure` builds."""
    if provider == "ollama":
        result = await _probe_ollama_models(config)
    elif provider == "openresponses":
        result = await _probe_openai_compatible_models(config)
    elif provider == "openchat":
        # OpenAI-compatible Chat Completions: same /v1/models probe as
        # openresponses (both carry an OpenAI-style base URL).
        result = await _probe_openai_compatible_models(config)
    elif provider == "openrouter":
        try:
            draft = OpenRouterConfig.model_validate(config)
        except ValidationError as exc:
            raise _probe_failure(
                f"invalid OpenRouter config: {_validation_detail(exc)}",
            ) from exc
        try:
            catalogue = await _discover_openrouter_models(draft)
        except httpx.HTTPStatusError as exc:
            raise _probe_failure(
                f"OpenRouter discover failed: HTTP {exc.response.status_code} "
                f"{exc.response.text}",
            ) from exc
        except httpx.RequestError as exc:
            # Connect / timeout / read errors that are not HTTP responses.
            raise _probe_failure(
                f"OpenRouter discover network error: {type(exc).__name__}: "
                f"{exc}",
            ) from exc
        result = {"models": catalogue}
    elif provider == "anthropic":
        try:
            ant_draft = AnthropicConfig.model_validate(config)
        except ValidationError as exc:
            raise _probe_failure(
                f"invalid Anthropic config: {_validation_detail(exc)}",
            ) from exc
        try:
            catalogue = await _discover_anthropic_models(ant_draft)
        except httpx.HTTPStatusError as exc:
            raise _probe_failure(
                f"Anthropic discover failed: HTTP {exc.response.status_code} "
                f"{exc.response.text}",
            ) from exc
        except httpx.RequestError as exc:
            # Connect / timeout / read errors that are not HTTP responses.
            raise _probe_failure(
                f"Anthropic discover network error: {type(exc).__name__}: "
                f"{exc}",
            ) from exc
        result = {"models": catalogue}
    elif provider == "gemini":
        result = await _probe_gemini_models(config, method="generateContent")
    elif provider == "claude_code":
        # Agent runtime: nothing to list upstream. The list is what the CLI on THIS host (present, new enough, logged
        # in) reports itself, in the scrubbed ``child_env``.
        try:
            cc_draft = ClaudeCodeConfig.model_validate(config)
        except ValidationError as exc:
            raise _probe_failure(
                f"invalid claude_code config: {_validation_detail(exc)}",
            ) from exc
        models, st = await discover_claude_code_models(cc_draft.binary_path, pass_env=cc_draft.pass_env)
        if not st.installed:
            raise _probe_failure(
                f"claude CLI on {st.host}: not installed (looked for "
                f"{cc_draft.binary_path!r})",
            )
        if not st.meets_minimum:
            raise _probe_failure(
                f"claude CLI on {st.host}: version {st.version} is below the "
                f"minimum {'.'.join(str(p) for p in MINIMUM_VERSION)}",
            )
        if not st.logged_in:
            raise _probe_failure(
                f"claude CLI on {st.host}: not logged in (run `claude` on "
                f"that host once)",
            )
        if not models:
            raise _probe_failure(
                f"claude CLI on {st.host}: model discovery returned no models",
            )
        result = {"models": models, "runtime": asdict(st)}
    elif provider == "codex":
        # Agent runtime, as above: the list is the app-server's ``model/list`` (context windows from the operator's
        # models_cache.json), in the scrubbed ``child_env``.
        try:
            cx_draft = CodexConfig.model_validate(config)
        except ValidationError as exc:
            raise _probe_failure(
                f"invalid codex config: {_validation_detail(exc)}",
            ) from exc
        models, st = await discover_codex_models(
            cx_draft.binary_path,
            codex_home=cx_draft.codex_home,
            pass_env=cx_draft.pass_env,
        )
        if not st.installed:
            raise _probe_failure(
                f"codex CLI on {st.host}: not installed (looked for "
                f"{cx_draft.binary_path!r})",
            )
        if not st.meets_minimum:
            raise _probe_failure(
                f"codex CLI on {st.host}: version {st.version} is below the "
                f"minimum {'.'.join(str(p) for p in CODEX_MINIMUM_VERSION)}",
            )
        if not st.logged_in:
            raise _probe_failure(
                f"codex CLI on {st.host}: not logged in (run `codex login` on "
                f"that host once)",
            )
        if not models:
            raise _probe_failure(
                f"codex CLI on {st.host}: model discovery returned no models",
            )
        result = {"models": models, "runtime": asdict(st)}
    elif provider == "antigravity":
        # Agent runtime, as above: the list is the CLI's own ``models`` table, in the scrubbed child env.
        try:
            ag_draft = AntigravityConfig.model_validate(config)
        except ValidationError as exc:
            raise _probe_failure(
                f"invalid antigravity config: {_validation_detail(exc)}",
            ) from exc
        models, st = await discover_antigravity_models(
            ag_draft.binary_path,
            gemini_home=ag_draft.gemini_home,
            pass_env=ag_draft.pass_env,
        )
        if not st.installed:
            raise _probe_failure(
                f"agy CLI on {st.host}: not installed (looked for "
                f"{ag_draft.binary_path!r})",
            )
        if not st.meets_minimum:
            raise _probe_failure(
                f"agy CLI on {st.host}: version {st.version} is below the "
                f"minimum {'.'.join(str(p) for p in ANTIGRAVITY_MINIMUM_VERSION)}",
            )
        if not st.logged_in:
            raise _probe_failure(
                f"agy CLI on {st.host}: not logged in (run `agy` on "
                f"that host once)",
            )
        if not models:
            raise _probe_failure(
                f"agy CLI on {st.host}: model discovery returned no models",
            )
        result = {"models": models, "runtime": asdict(st)}
    else:
        # Unreachable today: a future ``LLMProviderType`` without an ``elif`` must be a 400, not an UnboundLocalError.
        # setup.py's ``_live_llm_provider_check`` matches this exact message.
        raise BadRequestError(
            f"live model discovery is not supported for provider "
            f"{provider!r}; populate the models list manually or "
            f"use the UI's 'Suggest models' fallback.",
        )
    # No default ``context_length``: a probe reports one only when upstream does (Anthropic never), as a made-up value
    # would be served as the real window.
    return result


# ---- EmbeddingProvider router ----------------------------------------------

embedding_provider_router = make_crud_router(
    model_cls=EmbeddingProvider,
    grantable=True,
    storage_dep=get_embedding_provider_storage,
    plural="embedding_providers",
    tool_declaration=CrudToolDeclaration(
        resource_id="embedding_providers",
        generated_operations=frozenset({"find"}),
        curated_tool_ids={
            "create": ("system__create_embedding_provider",),
            "get": ("system__get_embedding_provider",),
            "list": ("system__list_embedding_providers",),
            "update": ("system__update_embedding_provider",),
            "delete": ("system__delete_embedding_provider",),
        },
    ),
    tag="embedding-providers",
    on_update=_invalidate_embedder,
    on_delete=_invalidate_embedder,
    on_pre_create=_create_with_reference_check(RESERVED_EMBEDDER_IDS, "embedding_provider"),
    on_pre_update=_update_with_reference_check("embedding_provider"),
    on_pre_delete_id=_make_reserved_delete_guard(RESERVED_EMBEDDER_IDS, "embedding_provider"),
)


@embedding_provider_router.post(
    "/embedding_providers/{provider_id}/invalidate",
    status_code=204,
    summary="Invalidate cached embedder adapter",
    responses=common_responses(500),
)
@route_tool(scoped_id="embedding_providers__invalidate_embedding_provider")
async def invalidate_embedding_provider(
    provider_id: str = Path(..., description="EmbeddingProvider id"),
    registry: ProviderRegistry = Depends(get_provider_registry),
) -> None:
    await registry.invalidate_embedder(provider_id)


@embedding_provider_router.get(
    "/embedding_providers/{provider_id}/models",
    summary="Fetch live model list from the embedding provider",
    responses=common_responses(404, 500, 502, 504),
)
@route_tool(scoped_id="embedding_providers__get_embedding_provider_models")
async def get_embedding_provider_models(
    provider_id: str = Path(..., description="EmbeddingProvider id"),
    registry: ProviderRegistry = Depends(get_provider_registry),
) -> dict:
    adapter = await registry.get_embedder(provider_id)
    models = await adapter.list_models()
    return {"models": list(models)}


@embedding_provider_router.post(
    "/embedding_providers/_discover_models",
    summary="Probe a draft embedding provider for its model list",
    responses=common_responses(400, 422, 502),
)
@route_tool(scoped_id="embedding_providers__discover_embedding_models")
async def discover_embedding_models(
    request: Request,
    body: _DiscoverModelsBody = Body(...),
) -> dict:
    """Mirror of ``discover_llm_models`` for embedding providers.

    ``openai`` (OpenAI-compatible HTTP) lists whatever the server's
    ``/models`` answers, chat models included, and ``gemini`` lists the
    models of Google's ListModels that support ``embedContent``.
    ``huggingface`` (local sentence-transformers) has no inventory to
    list, because the operator names its models, so it answers 400 here
    and the frontend falls back to curated suggestions.

    A credential typed into the draft may hold ``${secret:NAME}``: it is resolved as the caller before the probe reaches upstream,
    the way ``discover_llm_models`` does; a refused name is the
    resolution's ``ConfigError`` (naming the secret), and nothing is sent.
    """
    stub = _build_stub_provider(
        EmbeddingProvider,
        provider=body.provider,
        config=body.config,
        models=[{"name": "_probe"}],
    )
    stub = await resolve_row(
        stub, getattr(request.app.state, "secret_provider", None),
        identity=person_from_request(request),
        site="the draft embedding provider",
    )
    config = _unwrap_secrets(stub.config.model_dump(mode="python"))
    if body.provider == "openai":
        try:
            return await _probe_openai_compatible_models(config)
        except BadRequestError as exc:
            _reraise_masked(exc, stub)
    if body.provider == "gemini":
        try:
            return await _probe_gemini_models(config, method="embedContent")
        except BadRequestError as exc:
            _reraise_masked(exc, stub)
    raise BadRequestError(
        f"live model discovery is not supported for embedding "
        f"provider {body.provider!r}; populate the models list "
        f"manually or use the UI's 'Suggest models' fallback.",
    )


# ---- Discovery probes ------------------------------------------------------


async def _probe_gemini_models(config: dict[str, Any], *, method: str) -> dict:
    """Models Gemini serves for ``method`` (``generateContent`` or ``embedContent``).

    A refused key is our own 400: HTTP 401/403, or 400 with ``ErrorInfo`` reason ``API_KEY_INVALID``, which is how
    Google answers a bad key.
    """
    try:
        gem_draft = GoogleConfig.model_validate(config)
    except ValidationError as exc:
        raise _probe_failure(
            f"invalid Gemini config: {_validation_detail(exc)}",
        ) from exc
    try:
        catalogue = await _discover_gemini_models(gem_draft, method=method)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in (401, 403) or (status == 400 and _is_google_api_key_invalid(exc.response)):
            raise BadRequestError(
                "Gemini API key invalid or unauthorized (HTTP "
                f"{status}); check the key from Google AI Studio.",
            ) from exc
        raise _probe_failure(
            f"Gemini discover failed: HTTP {status} "
            f"{exc.response.text}",
        ) from exc
    except httpx.RequestError as exc:
        # Connect / timeout / read errors that are not HTTP responses.
        raise _probe_failure(
            f"Gemini discover network error: {type(exc).__name__}: "
            f"{exc}",
        ) from exc
    return {"models": catalogue}


def _is_google_api_key_invalid(response: httpx.Response) -> bool:
    """True when a Google API error body names ``API_KEY_INVALID`` as the reason of one of its ``details`` (``google.rpc.ErrorInfo``)."""
    try:
        body = response.json()
    except ValueError:
        return False
    error = body.get("error") if isinstance(body, dict) else None
    details = error.get("details") if isinstance(error, dict) else None
    if not isinstance(details, list):
        return False
    return any(isinstance(d, dict) and d.get("reason") == "API_KEY_INVALID" for d in details)


# One Ollama request, and the whole probe (the list plus one /api/show per model): a server that accepts and never answers must not hold the
# discovery route or the setup wizard's gate (GS-4).
_OLLAMA_REQUEST_TIMEOUT_S = 10.0
_OLLAMA_PROBE_TIMEOUT_S = 30.0


async def _probe_ollama_models(config: dict[str, Any]) -> dict:
    """List models locally available on an Ollama server."""
    try:
        async with asyncio.timeout(_OLLAMA_PROBE_TIMEOUT_S):
            return await _probe_ollama_models_unbounded(config)
    except TimeoutError as exc:
        raise _probe_failure(f"ollama probe timed out after {_OLLAMA_PROBE_TIMEOUT_S:g}s") from exc


async def _probe_ollama_models_unbounded(config: dict[str, Any]) -> dict:
    import ollama

    headers: dict[str, str] = {}
    api_key = config.get("api_key")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    # ``str()``: the url may be a pydantic ``HttpUrl``, and the ollama SDK calls str methods on ``host``.
    client = ollama.AsyncClient(
        host=str(config["url"]), headers=headers or None, timeout=httpx.Timeout(_OLLAMA_REQUEST_TIMEOUT_S),
    )
    try:
        return await _ollama_models_of(client)
    finally:
        # The SDK client wraps an httpx client; close it so a probe leaks no socket.
        inner = getattr(client, "_client", None)
        if inner is not None:
            await inner.aclose()


async def _ollama_models_of(client: Any) -> dict:
    try:
        resp = await client.list()
    except Exception as exc:  # pragma: no cover -- network paths
        raise _probe_failure(
            f"ollama probe failed: {type(exc).__name__}: {exc}",
        ) from exc
    # ``list()`` has no context length: ``/api/show`` does, under a per-architecture key found by suffix. One call per
    # model, only on an operator's Fetch.
    models = getattr(resp, "models", None) or resp.get("models", [])
    out: list[dict[str, Any]] = []
    for m in models:
        name = getattr(m, "model", None) or (m.get("model") if isinstance(m, dict) else None)
        if not name:
            continue
        entry: dict[str, Any] = {"name": name}
        context_length = await _ollama_model_context_length(client, name)
        if context_length is not None:
            entry["context_length"] = context_length
        out.append(entry)
    return {"models": out}


async def _ollama_model_context_length(client: Any, name: str) -> int | None:
    """The model's context window, or ``None``: one failing ``/api/show`` must not fail the whole probe."""
    try:
        info = await client.show(name)
    except Exception:  # noqa: BLE001 -- network/SDK paths, one model at a time
        return None
    model_info = getattr(info, "modelinfo", None) or {}
    for key, value in model_info.items():
        if key.endswith(".context_length") and isinstance(value, int) and value > 0:
            return value
    return None


async def _probe_openai_compatible_models(config: dict[str, Any]) -> dict:
    """List models from an OpenAI-compatible /v1/models endpoint."""
    import httpx

    url = str(config["url"]).rstrip("/")
    api_key = config.get("api_key") or ""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(f"{url}/models", headers=headers)
            r.raise_for_status()
            data = r.json()
    except Exception as exc:  # pragma: no cover -- network paths
        raise _probe_failure(
            f"openai-compatible probe failed: {type(exc).__name__}: {exc}",
        ) from exc
    items = data.get("data") or []
    # OpenAI itself reports no context length; compatible servers (vLLM, llama.cpp, LM Studio) do, under varying field
    # names.
    out: list[dict[str, Any]] = []
    for m in items:
        if "id" not in m:
            continue
        entry: dict[str, Any] = {"name": m["id"]}
        for key in ("context_length", "max_model_len", "max_context_length"):
            value = m.get(key)
            if isinstance(value, int) and value > 0:
                entry["context_length"] = value
                break
        out.append(entry)
    return {"models": out}


# ---- CrossEncoderProvider router -------------------------------------------

cross_encoder_provider_router = make_crud_router(
    model_cls=CrossEncoderProvider,
    grantable=True,
    storage_dep=get_cross_encoder_provider_storage,
    plural="cross_encoder_providers",
    tool_declaration=CrudToolDeclaration(
        resource_id="cross_encoder_providers",
        generated_operations=frozenset({"find"}),
        curated_tool_ids={
            "create": ("system__create_cross_encoder_provider",),
            "get": ("system__get_cross_encoder_provider",),
            "list": ("system__list_cross_encoder_providers",),
            "update": ("system__update_cross_encoder_provider",),
            "delete": ("system__delete_cross_encoder_provider",),
        },
    ),
    tag="cross-encoder-providers",
    on_update=_invalidate_cross_encoder,
    on_delete=_invalidate_cross_encoder,
    on_pre_create=_create_with_reference_check(RESERVED_CROSS_ENCODER_IDS, "cross_encoder_provider"),
    on_pre_update=_update_with_reference_check("cross_encoder_provider"),
    on_pre_delete_id=_make_reserved_delete_guard(RESERVED_CROSS_ENCODER_IDS, "cross_encoder_provider"),
)


@cross_encoder_provider_router.post(
    "/cross_encoder_providers/{provider_id}/invalidate",
    status_code=204,
    summary="Invalidate cached cross-encoder adapter",
    responses=common_responses(500),
)
@route_tool(scoped_id="cross_encoder_providers__invalidate_cross_encoder_provider")
async def invalidate_cross_encoder_provider(
    provider_id: str = Path(..., description="CrossEncoderProvider id"),
    registry: ProviderRegistry = Depends(get_provider_registry),
) -> None:
    await registry.invalidate_cross_encoder(provider_id)


@cross_encoder_provider_router.get(
    "/cross_encoder_providers/{provider_id}/models",
    summary="Fetch live model list from the cross-encoder provider",
    responses=common_responses(404, 500, 502, 504),
)
@route_tool(scoped_id="cross_encoder_providers__get_cross_encoder_provider_models")
async def get_cross_encoder_provider_models(
    provider_id: str = Path(..., description="CrossEncoderProvider id"),
    registry: ProviderRegistry = Depends(get_provider_registry),
) -> dict:
    adapter = await registry.get_cross_encoder(provider_id)
    models = await adapter.list_models()
    return {"models": list(models)}


# Toolset has no internal-collections index, so no CDC hooks; registered only so ``known_cdc_kinds()`` knows it.
register_cdc_kind("toolset", Toolset)

# Provider kinds emit CRUD events so ``system-cdc`` refreshes the live map without a restart; admin-only, not user-safe
# event kinds.
from primer.model.model_profile import ModelProfile as _ModelProfile  # noqa: E402
from primer.model.provider import SemanticSearchProvider as _SemanticSearchProvider  # noqa: E402

register_cdc_kind("llm_provider", LLMProvider)
register_cdc_kind("model_profile", _ModelProfile)
register_cdc_kind("embedding_provider", EmbeddingProvider)
register_cdc_kind("semantic_search_provider", _SemanticSearchProvider)


# ---- Toolset storage helper (for reference check) --------------------------


def _get_tool_approval_policy_storage(request: Request):
    return request.app.state.storage_provider.get_storage(ToolApprovalPolicy)


# ---- Toolset create connectivity probe -------------------------------------
# An http MCP toolset is rejected only when its server cannot be reached; any answer (401, consent needed, 5xx) passes,
# so an OAuth one can be created and then consented.
# The console matches problem type ``/errors/toolset-unreachable`` and re-POSTs with ``?allow_unreachable=true``.


def _toolset_probe_bypassed(request: Request) -> bool:
    """The console's "Create anyway": ``?allow_unreachable`` as ``1``, ``true`` or ``yes``."""
    raw = request.query_params.get("allow_unreachable")
    return str(raw).strip().lower() in ("1", "true", "yes")


def _toolset_unreachable(
    entity: Toolset, cause: BaseException, *, timed_out: bool = False
) -> ToolsetUnreachableError:
    """Build the single reject error for a failed connectivity probe."""
    if timed_out:
        why = "connection timed out after 8s"
    elif isinstance(cause, PrimerError):
        why = cause.message
    else:
        why = f"{type(cause).__name__}: {cause}"
    return ToolsetUnreachableError(
        f"Could not connect to the MCP endpoint for toolset {entity.id!r}: "
        f"{why}. Fix the URL/headers, or create it anyway to save it despite "
        "being unreachable.",
        cause=cause if isinstance(cause, Exception) else None,
    )


# Per-toolset bound for the ``/v1/tools`` catalogue, which probes every toolset on page load.
_CATALOGUE_PROBE_TIMEOUT_S = 5.0

# Caps how many catalogue rows probe at once; rows are independent and the page waits for all of them.
_CATALOGUE_CONCURRENCY = 8


async def _catalogue_tools(
    registry: Any, tid: str, principal: Any,
) -> tuple[list[dict], str | None]:
    """``(tools, unavailable_reason)`` for one toolset, under a time bound.

    The bound matters: a server that accepts TCP and never replies raises nothing, so ``except`` alone would hang the
    request.
    """
    import asyncio

    async def _drain() -> list[dict]:
        drained: list[dict] = []
        provider = await registry.get_toolset(tid)
        agen = provider.list_tools(principal=principal)
        try:
            async for tool in agen:
                drained.append({
                    "id": tool.id,
                    "scoped_id": f"{tid}__{tool.id}",
                    "description": tool.description or "",
                    "input_schema": tool.args_schema or {},
                    # Capability badges are kept out of ``Tool`` serialisation (never in the LLM schema); each list
                    # route re-adds them here.
                    **tool_catalogue_flags(tool),
                })
        finally:
            # Close the generator HERE: GC finalization runs it in another task, and a failed stdio MCP client's cancel
            # scope then cancels the route task (the whole catalogue 500s).
            try:
                await agen.aclose()
            except BaseException:  # noqa: BLE001 - teardown wreckage
                pass
        return drained

    # ``wait_for`` gives the probe its own task on purpose: a broken stdio MCP server's teardown leaks a cancel or
    # cancel-scope error into the task that entered it.
    try:
        tools = await asyncio.wait_for(_drain(), _CATALOGUE_PROBE_TIMEOUT_S)
    except (KeyboardInterrupt, SystemExit):
        raise
    except asyncio.CancelledError:
        # A broken stdio MCP teardown CANCELS this task and the pending cancel re-fires at every await, so uncancel to
        # zero and report the toolset unavailable.
        # A real outer cancel is absorbed too; that costs at most the remaining probe bounds.
        current = asyncio.current_task()
        if current is not None:
            while current.cancelling() > 0:
                current.uncancel()
        return [], "cancelled during probe (broken toolset teardown)"
    except BaseException as exc:  # noqa: BLE001
        # ``BaseException`` on purpose: the teardown wreck has ``GeneratorExit`` leaves. HTTP MCP errors are leaves of a
        # ``BaseExceptionGroup``, unreadable reported whole.
        leaf = _informative_leaf(exc)
        if isinstance(leaf, TimeoutError):
            return [], (
                f"did not respond within {_CATALOGUE_PROBE_TIMEOUT_S:g}s"
            )
        if isinstance(leaf, McpSignInRequiredError):
            return [], leaf.message
        return [], f"{type(leaf).__name__}: {leaf}"
    return tools, None


def _informative_leaf(exc: BaseException) -> BaseException:
    """The informative leaf of an anyio ``BaseExceptionGroup``: a classified ``PrimerError`` if any, else the first."""
    if not isinstance(exc, BaseExceptionGroup):
        return exc
    leaves: list[BaseException] = []
    pending: list[BaseException] = [exc]
    while pending:
        cur = pending.pop()
        if isinstance(cur, BaseExceptionGroup):
            pending.extend(cur.exceptions)
        else:
            leaves.append(cur)
    for leaf in leaves:
        if isinstance(leaf, PrimerError):
            return leaf
    return leaves[0] if leaves else exc


def _is_connection_failure(leaf: BaseException) -> bool:
    """True only for ``NetworkError`` or ``TimeoutError`` (no response); any answer, auth or 5xx included, is
    reachable.
    """
    return isinstance(leaf, (NetworkError, TimeoutError))


async def _probe_mcp_reachable(entity: Toolset, request: Request) -> None:
    """Drain ``list_tools`` on a transient provider under the probe timeout; raise ``ToolsetUnreachableError`` only if
    it cannot connect.
    """
    import asyncio

    from primer.toolset.mcp import McpEgressRefused, McpToolsetProvider

    principal = getattr(request.state, "principal", None)
    # http only, so no stdio allowlist. The server makes this connection: a caller below admin goes through the egress
    # guard, so cannot scan the internal network.
    provider = McpToolsetProvider(
        toolset_id=entity.id,
        config=entity.config,  # type: ignore[arg-type]  # http => McpConfig set
        allowed_stdio_commands=None,
        egress_guard=not person_from_request(request).is_admin,
    )
    try:
        async with asyncio.timeout(8):
            async for _tool in provider.list_tools(principal=principal):
                pass  # drain fully: connect + handshake + tools/list happen here
    except Exception as exc:
        # asyncio.timeout raises TimeoutError; the mcp transport raises a
        # classified PrimerError (often wrapped in a BaseExceptionGroup).
        leaf = _informative_leaf(exc)
        if isinstance(leaf, McpEgressRefused):
            # Not "create anyway": the row would be guarded at connect time, but nobody below admin points a toolset at an internal address.
            raise HTTPException(
                status_code=403,
                detail={"error": "forbidden_role", "message": f"{leaf.message}. Pointing an MCP toolset at an internal address requires the admin role."},
            ) from exc
        if _is_connection_failure(leaf):
            raise _toolset_unreachable(
                entity, leaf, timed_out=isinstance(leaf, TimeoutError)
            ) from exc
        # Reachable but errored (auth / provider / config / other): allow the
        # create. The post-create TS_ConnectResult probe surfaces the error.
        logger.debug(
            "toolset %r create probe: endpoint reachable but errored (%s); "
            "allowing create",
            entity.id,
            type(leaf).__name__,
        )
        return


def _require_admin_for_toolset(request: Request, reason: str) -> None:
    """``require_admin`` with ``reason`` in the message; the code stays ``forbidden_role`` and a 401 passes through."""
    try:
        require_admin(request)
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        raise HTTPException(status_code=403, detail={"error": "forbidden_role", "message": reason}) from exc


async def _toolset_on_pre_create(entity: Toolset, request: Request) -> None:
    """Admin-only for stdio MCP and python toolsets (they run code on the server), checked first so others learn nothing
    else.

    Then refuse reserved ids (409, even with ``allow_unreachable``), then probe http / sse MCP endpoints before anything
    is stored.
    """
    reason = toolset_admin_reason(entity)
    if reason is not None:
        _require_admin_for_toolset(request, reason)
    if entity.id in RESERVED_TOOLSET_ROW_IDS:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "reserved_id",
                "kind": "toolset",
                "reserved": sorted(RESERVED_TOOLSET_ROW_IDS),
                "message": (
                    f"id {entity.id!r} is reserved and cannot be "
                    "created via the API"
                ),
            },
        )
    try:
        check_new_toolset_id(entity)
    except EntityCheckError as exc:
        raise RequestValidationError([{"type": "value_error", "loc": ("body", "id"), "msg": exc.message, "input": None}]) from exc
    # Secret references are checked on every kind, so before the probe bypasses, and before the outbound probe so a bad
    # name fails fast.
    await check_secret_references_on_write(entity, request)
    stamp_secret_referrer_on_write(entity, None, request)
    _refuse_a_resource_uri_elsewhere(entity)
    await _refuse_a_name_that_resolves_internal(entity, request)
    if _toolset_probe_bypassed(request):
        return
    if entity.provider == ToolsetProviderType.PYTHON:
        _validate_python_toolset(entity)
        return
    if entity.provider != ToolsetProviderType.MCP:
        return
    config = entity.config
    if config is None or config.transport not in (
        TransportType.HTTP,
        TransportType.SSE,
    ):
        return
    await _probe_mcp_reachable(entity, request)


async def _refuse_a_name_that_resolves_internal(entity: Toolset, request: Request) -> None:
    """403 ``forbidden_role`` when a non-admin saves an MCP URL whose name resolves internal.

    Runs on every save: a grantee must not repoint an admin's toolset there.
    """
    try:
        await check_mcp_url_resolves_public(entity, person_from_request(request))
    except EntityCheckError as exc:
        raise HTTPException(status_code=403, detail={"error": "forbidden_role", "message": exc.message}) from exc


def _refuse_a_resource_uri_elsewhere(entity: Toolset) -> None:
    """422 when an OAuth ``resource_uri`` is off the URL's origin, as a validation error on that field (the system tools
    apply the same rule).
    """
    try:
        check_oauth_resource_uri(entity)
    except EntityCheckError as exc:
        loc = ("body", *(exc.field or "").split("."))
        raise RequestValidationError([{"type": "value_error", "loc": loc, "msg": exc.message, "input": None}]) from exc


def _validate_python_toolset(entity: Toolset) -> None:
    """Fail a bad tool at registration, not mid-turn; the problem's extensions carry ``field`` and ``lineno``."""
    # The check is shared with the system tools (primer/toolset/toolset_checks.py); this re-raises exactly what it always raised.
    try:
        check_python_toolset(entity)
    except EntityCheckError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": exc.code,
                "message": exc.message,
                "field": exc.field,
                "lineno": exc.extra["lineno"],
            },
        ) from exc


async def _toolset_on_pre_update(
    entity: Toolset, existing: Toolset, request: Request
) -> None:
    """The role check (``toolset_admin_reason``) runs first, before masked secrets are restored.

    Then keep unrotated secrets, validate python source, and bump ``source_version`` server-side (the client's is
    advisory). An accepted OAuth change forgets every sign-in.
    """
    reason = toolset_admin_reason(entity, existing)
    if reason is not None:
        _require_admin_for_toolset(request, reason)
    preserve_masked_secrets(entity, existing)
    _refuse_a_resource_uri_elsewhere(entity)
    await _refuse_a_name_that_resolves_internal(entity, request)
    if entity.provider == ToolsetProviderType.PYTHON:
        _validate_python_toolset(entity)
        own_python_source_version(entity, existing)
    if oauth_settings_changed(entity, existing):
        service = getattr(request.app.state, "mcp_oauth", None)
        if service is not None:
            await service.forget(entity.id)
    # Last, on the restored value: check and stamp what will actually be stored.
    await check_secret_references_on_write(entity, request)
    stamp_secret_referrer_on_write(entity, existing, request)


async def _toolset_on_delete(toolset_id: str, request: Request) -> None:
    await _invalidate_toolset(toolset_id, request)
    service = getattr(request.app.state, "mcp_oauth", None)
    if service is not None:
        await service.forget(toolset_id)


# ---- Toolset router --------------------------------------------------------

# The access sub-resource (GET/PUT /toolsets/{id}/access) is mounted
# BEFORE the CRUD router (route-order rule in _crud.py).
toolset_access_router = make_access_router(
    model_cls=Toolset,
    plural="toolsets",
    storage_dep=get_toolset_storage,
    tag="toolsets",
    allow_public_tools=True,
    tool_resource_id="toolsets",
)


toolset_router = make_crud_router(
    model_cls=Toolset,
    storage_dep=get_toolset_storage,
    plural="toolsets",
    tool_declaration=CrudToolDeclaration(
        resource_id="toolsets",
        generated_operations=frozenset({"find"}),
        curated_tool_ids={
            "create": ("system__create_toolset",),
            "get": ("system__get_toolset",),
            "list": ("system__list_toolsets",),
            "update": ("system__update_toolset",),
            "delete": ("system__delete_toolset",),
        },
    ),
    tag="toolsets",
    on_update=_invalidate_toolset,
    on_delete=_toolset_on_delete,
    on_pre_create=_toolset_on_pre_create,
    on_pre_update=_toolset_on_pre_update,
    references=[
        ReferenceCheck(
            child_kind="tool_approval_policy",
            child_storage=_get_tool_approval_policy_storage,
            child_field="toolset_id",
        ),
    ],
    owned=True,
)


@toolset_router.post(
    "/toolsets/{toolset_id}/invalidate",
    status_code=204,
    summary="Invalidate cached toolset provider",
    responses=common_responses(500),
)
@route_tool(scoped_id="toolsets__invalidate_toolset_provider")
async def invalidate_toolset_provider(
    request: Request,
    toolset_id: str = Path(..., description="Toolset id"),
    registry: ProviderRegistry = Depends(get_provider_registry),
    toolsets=Depends(get_toolset_storage),
) -> None:
    # invalidating the provider is a write to the toolset's runtime state: full level.
    # Reserved ids (system, workspaces, ...) are not rows, so the gate sees no row and skips.
    row = await toolsets.get(toolset_id)
    if row is not None:
        require(person_from_request(request), row.access, AccessLevel.FULL, what=f"Toolset {toolset_id!r}")
    await registry.invalidate_toolset(toolset_id)


@toolset_router.get(
    "/toolsets/{toolset_id}/tools",
    summary="List tools currently exposed by a toolset",
    responses=common_responses(401, 404, 409, 500, 502, 504),
)
@route_tool(mapping_state="curated", curated_tool_ids=("system__list_toolset_tools",))
async def list_toolset_tools(
    request: Request,
    toolset_id: str = Path(..., description="Toolset id"),
    principal: str | None = Depends(get_principal),
    registry: ProviderRegistry = Depends(get_provider_registry),
    toolsets=Depends(get_toolset_storage),
) -> dict:
    """Enumerate the toolset's tools from the live provider.

    An MCP toolset that signs in with OAuth and has no usable sign-in for the
    caller (a browser sign-in is each person's own; client credentials are
    shared: never connected, signed out, its settings changed) answers 409
    ``/errors/mcp-sign-in-required`` with ``extensions.toolset_id`` and
    ``extensions.reason``: the caller connects a browser sign-in for
    themselves from the console, someone with full access connects client
    credentials (``POST /v1/toolsets/{toolset_id}/oauth/start``). No consent
    URL is served here.
    """
    from primer.model.except_ import ProviderError

    # the tool list reveals the toolset's contents: read level. Reserved ids are
    # not rows, so the gate skips them and the registry short-circuits as before.
    row = await toolsets.get(toolset_id)
    if row is not None:
        require(person_from_request(request), row.access, AccessLevel.READ, what=f"Toolset {toolset_id!r}")
    provider = await registry.get_toolset(toolset_id)
    tools = []
    try:
        async for tool in provider.list_tools(principal=principal):
            entry = tool.model_dump(mode="json")
            # Capability badges, re-added as in ``_catalogue_tools``.
            entry.update(tool_catalogue_flags(tool))
            tools.append(entry)
    except BaseExceptionGroup as group:
        # Unwrap the anyio group to the informative leaf and map it to the same ``ProviderError`` envelope.
        from primer.model.except_ import PrimerError
        # Surface a documented PrimerError if any sub-exception is one
        for sub in group.exceptions:
            if isinstance(sub, PrimerError):
                raise sub from group
        # Otherwise, take the first sub-exception's type+message
        first = group.exceptions[0] if group.exceptions else group
        raise ProviderError(
            redact_credentials(
                f"toolset {toolset_id!r} provider failed to enumerate tools: "
                f"{type(first).__name__}: {first}"
            )
        ) from group
    except Exception as exc:
        # Primer errors pass through, so the mapper picks the right status.
        from primer.model.except_ import PrimerError
        if isinstance(exc, PrimerError):
            raise
        # Third-party MCP errors (``McpError``) become a 502 ``provider-error``, not a 500.
        raise ProviderError(
            redact_credentials(
                f"toolset {toolset_id!r} provider failed to enumerate tools: "
                f"{type(exc).__name__}: {exc}"
            )
        ) from exc
    return {"tools": tools}


# ---------- Built-in toolsets registry --------------------------------------
# Every id in ``RESERVED_TOOLSET_IDS``, in catalogue order; a test pins the two together.

_BUILTIN_TOOLSETS: list[dict] = [
    {"id": "system", "tagline": "Operator + diagnostic tools", "icon": "settings", "always_on": True},
    {"id": "workspaces", "tagline": "File ops + exec inside the bound workspace", "icon": "box", "always_on": True},
    {"id": "collections", "tagline": "Browse, read, search and edit collection documents", "icon": "collection", "always_on": True},
    {"id": "misc", "tagline": "Datetime, UUID, hashing, arithmetic and inform_user", "icon": "wrench", "always_on": True},
    {"id": "web", "tagline": "Web search, page fetch, HTTP requests and downloads", "icon": "external", "always_on": True},
    {"id": "trigger", "tagline": "Trigger + subscription CRUD and fire_now", "icon": "clock", "always_on": True},
    {"id": "workspace_ext", "tagline": "Workspace-session waits: sleep, watch_files, invoke_graph, subscribe_to_trigger, subscribe_to_channel_event", "icon": "zap", "always_on": True},
    {"id": "crud", "tagline": "Create and update agents, graphs, triggers and Python toolsets, behind approval policies", "icon": "edit", "always_on": True},
    {"id": "canvas", "tagline": "Show controls, media and HTML above the chat, and read the user's clicks", "icon": "layout", "always_on": True},
    {"id": "diagnostics", "tagline": "Self-repair: installation facts, logs, metrics, traces, verified patches, restart and the upstream actions", "icon": "wrench", "always_on": True},
]


def _all_builtin_toolsets() -> list[dict]:
    """Catalogue specs for the one live reserved-provider union."""

    from primer.api.registries.provider_registry import RESERVED_TOOLSET_IDS

    fixed = {spec["id"] for spec in _BUILTIN_TOOLSETS}
    generated = [
        {
            "id": provider_id,
            "tagline": "Generated tools backed by the matching Primer REST resource",
            "icon": "api",
            "always_on": True,
        }
        for provider_id in sorted(set(RESERVED_TOOLSET_IDS) - fixed)
    ]
    return [*_BUILTIN_TOOLSETS, *generated]

async def _internal_search_on(storage_provider) -> bool | None:
    """Is internal search configured? ``None`` if the read fails.

    Served here because ``GET /v1/tools`` is open while the config route is admin-only.
    """
    from primer.model.internal import InternalCollectionsConfig

    try:
        page = await storage_provider.get_storage(InternalCollectionsConfig).find(
            None, OffsetPage(offset=0, length=1),
        )
        return len(page.items) > 0
    except Exception:
        return None


async def _canvas_tools_on(storage_provider) -> bool:
    """Whether ``CanvasSettings.agent_tools_enabled`` exposes the built-in ``canvas`` toolset."""
    from primer.canvas.settings import read_canvas_settings

    try:
        return (await read_canvas_settings(storage_provider)).agent_tools_enabled
    except Exception:
        return False


# Mounted before ``toolset_router``, or ``/toolsets/builtin`` reads as a toolset id.
builtin_toolsets_router = APIRouter()


@builtin_toolsets_router.get(
    "/toolsets/builtin",
    summary="List the built-in toolsets an agent can bind",
)
@route_tool(scoped_id="toolsets__list_builtin_toolsets")
async def list_builtin_toolsets(
    storage_provider=Depends(get_storage_provider),
) -> dict:
    """Every listed id is answered by ``ProviderRegistry.get_toolset``
    without storage, so every card opens its detail. The ``collections``
    item also carries ``internal_search`` (tri-state, see
    :func:`_internal_search_on`)."""
    ic = await _internal_search_on(storage_provider)
    canvas_on = await _canvas_tools_on(storage_provider)
    items = []
    for spec in _all_builtin_toolsets():
        if spec["id"] == "canvas" and not canvas_on:
            continue
        entry = {**spec, "available": True}
        if spec["id"] == "collections":
            entry["internal_search"] = ic
        items.append(entry)
    return {"items": items}


@builtin_toolsets_router.get(
    "/toolsets/{toolset_id}",
    summary="Get a toolset (built-in synthesised, user-defined from storage)",
    responses=common_responses(404, 500),
)
@route_tool(scoped_id="toolsets__get_toolset_with_builtin_shim")
async def get_toolset_with_builtin_shim(
    request: Request,
    toolset_id: str = Path(..., description="Toolset id"),
    storage_provider=Depends(get_storage_provider),
) -> dict:
    """GET /v1/toolsets/{id}.

    Reserved (built-in) toolsets don't have rows in the ``Toolset``
    storage backend -- they're singletons on the ProviderRegistry -- so
    a naive CRUD .get() returns 404 for them, breaking the console's
    detail page. This shim synthesises a Toolset-shaped response for
    every id in ``RESERVED_TOOLSET_IDS`` and falls back to the
    storage row for everything else.

    Registered on ``builtin_toolsets_router`` which is included BEFORE
    the CRUD-generated ``toolset_router`` in ``primer/api/app.py``, so
    this route shadows the CRUD GET-by-id. User-defined ids fall
    through here too (we delegate to storage), so the CRUD route is
    effectively never hit for GET-by-id; that's intentional.
    """
    from primer.api.registries.provider_registry import RESERVED_TOOLSET_IDS
    from primer.model.provider import Toolset

    if toolset_id == "canvas" and not await _canvas_tools_on(storage_provider):
        from primer.model.except_ import NotFoundError
        raise NotFoundError(
            f"Toolset {toolset_id!r} does not exist"
        )

    if toolset_id in RESERVED_TOOLSET_IDS:
        spec = next(
            (s for s in _all_builtin_toolsets() if s["id"] == toolset_id),
            None,
        )
        tagline = spec["tagline"] if spec else f"Built-in {toolset_id!r} toolset."
        return {
            "id": toolset_id,
            "provider": "internal",
            "config": None,
            "description": tagline,
            "tagline": tagline,
            "icon": spec["icon"] if spec else "box",
            "builtin": True,
        }

    row = await storage_provider.get_storage(Toolset).get(toolset_id)
    if row is None:
        from primer.model.except_ import NotFoundError
        raise NotFoundError(
            f"Toolset {toolset_id!r} does not exist"
        )
    # This GET-by-id shadows the CRUD one, so it enforces the same access level (reserved ids are answered above).
    require(person_from_request(request), row.access, AccessLevel.READ, what=f"Toolset {toolset_id!r}")
    body = row.model_dump(mode="json")
    body["builtin"] = False
    return body


@builtin_toolsets_router.get(
    "/tools",
    summary=(
        "List every tool currently exposed by every registered "
        "toolset (built-in + user-defined)."
    ),
)
@route_tool(scoped_id="tools__list_all_tools")
async def list_all_tools(
    request: Request,
    principal: str | None = Depends(get_principal),
    registry: ProviderRegistry = Depends(get_provider_registry),
    storage_provider=Depends(get_storage_provider),
    mcp_oauth=Depends(get_mcp_oauth),
) -> dict:
    """Fan out across every reachable toolset and return a single
    flat catalogue keyed by toolset.

    Powers the operator console's per-tool agent picker -- without
    this, the UI would have to issue one ``/toolsets/{id}/tools``
    request per toolset to populate the search box.

    Failure tolerance: a toolset that 401s, 5xxs, or just times out
    is reported with ``available: false`` and the failure reason
    instead of bringing down the whole catalogue. The UI shows the
    rest of the picker so one broken MCP server doesn't block the
    operator from configuring an agent.
    """
    from primer.model.provider import Toolset

    out: list[dict] = []

    # 1. Built-in toolsets; probes overlap under the bound, output keeps list order.
    ic = await _internal_search_on(storage_provider)
    canvas_on = await _canvas_tools_on(storage_provider)
    sem = asyncio.Semaphore(_CATALOGUE_CONCURRENCY)

    async def _builtin_entry(spec: dict) -> dict:
        tid = spec["id"]
        entry: dict = {
            "id": tid,
            "builtin": True,
            "label": spec.get("label", tid),
            "tagline": spec.get("tagline", ""),
            "available": True,
            "tools": [],
        }
        if tid == "collections":
            entry["internal_search"] = ic
        async with sem:
            tools, reason = await _catalogue_tools(registry, tid, principal)
        if reason is None:
            entry["tools"] = tools
        else:
            entry["available"] = False
            entry["unavailable_reason"] = reason
        return entry

    specs = [
        spec for spec in _all_builtin_toolsets()
        if not (spec["id"] == "canvas" and not canvas_on)
    ]
    out.extend(await asyncio.gather(*(_builtin_entry(spec) for spec in specs)))

    # 2. User-defined rows, paged past the 200 cap and filtered in storage, not in Python; admins get no predicate.
    person = person_from_request(request)
    # Plus rows with public tools: without a level on the row, only those tools show, and no auth status.
    access_pred = catalogue_predicate(person)
    ts_storage = storage_provider.get_storage(Toolset)
    seen_user_ids: set[str] = set()
    offset = 0
    page_size = 200
    # OAuth status and probe run inside the bound; output keeps storage order.
    from primer.toolset.oauth.service import OAuthTarget

    async def _user_entry(row: Toolset) -> dict | None:
        if row.id in seen_user_ids:
            return None
        seen_user_ids.add(row.id)
        entry = {
            "id": row.id,
            "builtin": False,
            "label": row.id,
            # ``Toolset`` has no ``description`` field.
            "tagline": getattr(row, "description", "") or "",
            "available": True,
            "tools": [],
        }
        readable = level_of(person, row.access) is not None
        async with sem:
            # The caller's sign-in (shared for client credentials): a public tool needs their own token too.
            if (readable or row.access.public_tools) and OAuthTarget.from_toolset(row, person) is not None:
                status = await mcp_oauth.status(row, person)
                entry["auth"] = status.model_dump(
                    mode="json",
                    include={"mode", "state", "reason", "expires_at", "per_user"},
                )
            tools, reason = await _catalogue_tools(
                registry, row.id, principal,
            )
        if reason is None:
            entry["tools"] = tools if readable else [t for t in tools if t["id"] in row.access.public_tools]
        else:
            entry["available"] = False
            entry["unavailable_reason"] = reason
        return entry

    while True:
        page = await ts_storage.find(
            access_pred,
            OffsetPage(offset=offset, length=page_size, want_total=False),
        )
        out.extend(
            entry
            for entry in await asyncio.gather(
                *(_user_entry(row) for row in page.items)
            )
            if entry is not None
        )
        if len(page.items) < page_size:
            break
        offset += page_size

    return {"items": out}


__all__ = [
    "builtin_toolsets_router",
    "cross_encoder_provider_router",
    "embedding_provider_router",
    "llm_provider_router",
    "toolset_router",
]


class ValidatePythonSourceBody(BaseModel):
    """Candidate source, not yet saved."""

    source: str = Field(
        ..., description="Python module source to analyse without persisting.",
    )


@toolset_router.post(
    "/toolsets/{toolset_id}/validate",
    summary="Dry-run: what would this source register, and what is wrong with it",
    responses=common_responses(404, 413, 500),
)
@route_tool(scoped_id="toolsets__validate_python_source")
async def validate_python_source(
    request: Request,
    toolset_id: str = Path(..., description="Toolset id"),
    body: ValidatePythonSourceBody = Body(...),
    storage_provider=Depends(get_storage_provider),
) -> dict:
    """Analyse candidate source WITHOUT saving it.

    The editor needs the registrar's verdict while the operator is still
    typing. Until this existed the only way to learn that a docstring was
    malformed was to save, which meant every mistake round-tripped through a
    write to the stored toolset.

    Always 200: a source that cannot register is the normal case here, not an
    HTTP error. ``ok`` distinguishes them. (The PUT path still 422s -- there,
    invalid source is a rejected write.) A source over the registrar's
    :data:`MAX_PYTHON_TOOLSET_SOURCE_BYTES` cap is refused with a 413 before
    anything is parsed; the parse itself runs off the event loop.

    Safe by construction: :func:`register_module_report` walks the AST and
    never imports or executes the module, which is the same property that
    lets the save path validate untrusted source.

    Per-tool, not first-failure: a module with 2 bad functions and 3 good
    ones reports all 5 verdicts. Top-level ``error`` is reserved for
    MODULE-level problems (bad syntax, a dangling ``@resumes`` reference)
    that abort before any function-level analysis is possible; a
    per-function failure instead shows up as ``ok: false`` on that one
    entry in ``tools``, alongside the others.
    """
    from primer.model.payload_too_large import PayloadTooLargeError
    from primer.model.providers.toolset import PythonConfig
    from primer.toolset.python_runner.registration import (
        MAX_PYTHON_TOOLSET_SOURCE_BYTES,
        RegisteredTool,
        RegistrationError,
        SourceTooLargeError,
        register_module_report,
    )

    # The per-tool default only affects reported timeouts, so a missing or
    # non-python toolset is not worth a 404 here -- fall back and analyse.
    default_timeout = 30.0
    storage = storage_provider.get_storage(Toolset)
    row = await storage.get(toolset_id)
    # validating runs the registrar on the stored toolset's context: full level.
    # A missing row (reserved ids included) still falls back and analyses, as before.
    if row is not None:
        require(person_from_request(request), row.access, AccessLevel.FULL, what=f"Toolset {toolset_id!r}")
    if row is not None and isinstance(row.config, PythonConfig):
        default_timeout = row.config.default_timeout_seconds

    # Parse off the event loop; the source cap is enforced before ``ast.parse``, shared with the save path.
    try:
        registered = await asyncio.to_thread(
            register_module_report, body.source, toolset_id, default_timeout,
        )
    except SourceTooLargeError as exc:
        raise PayloadTooLargeError(
            str(exc), limit_bytes=MAX_PYTHON_TOOLSET_SOURCE_BYTES,
        ) from exc
    except RegistrationError as exc:
        return {
            "ok": False,
            "tools": [],
            "error": {
                "message": str(exc),
                "field": exc.field,
                "lineno": exc.lineno,
            },
        }

    tools: list[dict] = []
    all_ok = True
    for reg in registered:
        if isinstance(reg, RegisteredTool):
            tools.append({
                "id": reg.tool.id,
                "fn_name": reg.fn_name,
                "ok": True,
                # Capability badges, re-added through the one seam.
                **tool_catalogue_flags(reg.tool),
                "timeout_seconds": reg.timeout_seconds,
                "description": reg.tool.description or "",
                "args": sorted(
                    (reg.tool.args_schema or {}).get("properties", {}).keys()
                ),
                # Where the function sits, so the outline can jump to it.
                "lineno": reg.lineno,
            })
        else:
            all_ok = False
            tools.append({
                "id": reg.fn_name,
                "fn_name": reg.fn_name,
                "ok": False,
                "lineno": reg.lineno,
                "error": {
                    "message": reg.message,
                    "field": reg.field,
                    "lineno": reg.lineno,
                },
            })

    return {
        "ok": all_ok,
        "error": None,
        "tools": tools,
    }


@toolset_router.get(
    "/toolsets/{toolset_id}/runtime",
    summary="Runtime facts about a toolset: isolation level and derived tools",
    responses=common_responses(404, 500),
)
@route_tool(scoped_id="toolsets__toolset_runtime")
async def toolset_runtime(
    request: Request,
    toolset_id: str = Path(..., description="Toolset id"),
    registry: ProviderRegistry = Depends(get_provider_registry),
    toolsets=Depends(get_toolset_storage),
) -> dict:
    """What a python toolset actually is at runtime.

    ``isolation_level`` is what a call from a LOCAL workspace ENFORCES
    (not what the strongest backend could): ``rlimit-only`` bounds CPU and
    memory but stops neither filesystem reads nor egress, and the console
    shows that rather than a generic "sandboxed" badge.

    A call from a container/k8s workspace runs in that workspace's own
    sandbox instead: ``container_isolation`` is true where this deployment
    wires the per-call sandbox resolver, and ``image`` is the runner image
    the toolset names (informational: the running workspace's image comes
    from its template).
    """
    # the runtime facts reveal the toolset's derived tools: read level.
    # Reserved ids are not rows, so the gate skips them as before.
    row = await toolsets.get(toolset_id)
    if row is not None:
        require(person_from_request(request), row.access, AccessLevel.READ, what=f"Toolset {toolset_id!r}")
    provider = await registry.get_toolset(toolset_id)
    # Capability badges, re-added through the one seam.
    tools = []
    async for t in provider.list_tools():
        entry = t.model_dump(mode="json")
        entry.update(tool_catalogue_flags(t))
        tools.append(entry)
    error = getattr(provider, "registration_error", None)
    image = None
    if row is not None and row.provider == ToolsetProviderType.PYTHON:
        from primer.model.providers.toolset import PythonConfig

        if isinstance(row.config, PythonConfig):
            image = row.config.image
    return {
        "toolset_id": toolset_id,
        "isolation_level": getattr(provider, "isolation_level", None),
        "container_isolation": getattr(provider, "container_isolation", None),
        "image": image,
        "tools": tools,
        "registration_error": (
            {
                "message": str(error),
                "field": error.field,
                "lineno": error.lineno,
            }
            if error is not None
            else None
        ),
    }
