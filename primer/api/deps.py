"""FastAPI ``Depends`` helpers: ``app.state`` singletons, typed storage handles and the request principal.

The lifespan (or test factory) must set ``app.state.storage_provider`` and ``provider_registry`` before the first
request, or a resolver raises ``ConfigError``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import Depends, HTTPException, Request

from primer.access.person import person_from_request
from primer.api.registries import (
    ProviderRegistry,
    WorkspaceRegistry,
)
from primer.common.entity_checks import EntityCheckError
from primer.model.agent import Agent
from primer.model.model_profile import ModelProfile
from primer.model.collection import Collection, Document
from primer.model.except_ import ConfigError
from primer.model.graph import Graph
from primer.model.internal import IngestFailure, InternalCollectionsConfig
from primer.model.provider import (
    CrossEncoderProvider,
    EmbeddingProvider,
    LLMProvider,
    Toolset,
)
from primer.model.user import User
from primer.model.workspace_session import WorkspaceSession
from primer.model.workspace import (
    Workspace,
    WorkspaceProvider,
    WorkspaceTemplate,
)
from primer.secret.references import (
    check_secret_references,
    referrer_to_record,
    secret_not_usable_error,
    secret_referrer_after_write,
)


if TYPE_CHECKING:
    from pydantic import BaseModel

    from primer.int.claim import ClaimEngine
    from primer.int.event_bus import EventBus
    from primer.int.scheduler import Scheduler
    from primer.int.storage import Storage
    from primer.int.storage_provider import StorageProvider
    from primer.model.secret import Secret
    from primer.api.registries.semantic_search_registry import SemanticSearchRegistry
    from primer.toolset.oauth.service import ToolsetOAuthService
    from primer.worker.pool import WorkerPool


def _assert_app_state_initialized(request: Request) -> None:
    state = request.app.state
    missing = [
        name
        for name in ("storage_provider", "provider_registry")
        if not hasattr(state, name) or getattr(state, name) is None
    ]
    if missing:
        raise ConfigError(
            f"API state not initialised; missing attributes on app.state: "
            f"{', '.join(missing)}. The lifespan handler "
            "must set storage_provider and "
            "provider_registry before any request is served."
        )


def get_storage_provider(request: Request) -> "StorageProvider":
    _assert_app_state_initialized(request)
    return request.app.state.storage_provider


def get_provider_registry(request: Request) -> ProviderRegistry:
    _assert_app_state_initialized(request)
    return request.app.state.provider_registry


def get_semantic_search_registry(request: Request) -> "SemanticSearchRegistry":
    """The per-process SemanticSearchRegistry; 503 ``/errors/subsystem-inactive`` when it was not built."""
    from primer.api.registries.semantic_search_registry import (
        SemanticSearchRegistry,
    )
    reg = getattr(request.app.state, "semantic_search_registry", None)
    if reg is None:
        raise HTTPException(
            status_code=503,
            detail={
                "type": "/errors/subsystem-inactive",
                "message": "The semantic-search registry is not configured on this server.",
            },
        )
    return reg


def get_semantic_search_storage(
    storage_provider=Depends(get_storage_provider),
) -> "Storage":
    from primer.model.provider import SemanticSearchProvider
    return storage_provider.get_storage(SemanticSearchProvider)


def get_optional_artifact_storage_registry(request: Request):
    """The per-process ArtifactStorageRegistry stored on app.state, or ``None`` for routes that need artifacts only
    sometimes.
    """
    return getattr(request.app.state, "artifact_storage_registry", None)


def get_artifact_storage_provider_storage(
    storage_provider=Depends(get_storage_provider),
) -> "Storage":
    from primer.model.provider import ArtifactStorageProvider
    return storage_provider.get_storage(ArtifactStorageProvider)


def get_event_subscription_storage(
    storage_provider=Depends(get_storage_provider),
) -> "Storage":
    from primer.model.event import EventSubscription
    return storage_provider.get_storage(EventSubscription)


def get_oidc_provider_storage(
    storage_provider=Depends(get_storage_provider),
) -> "Storage":
    """Typed storage handle for :class:`OidcProvider` rows."""
    from primer.model.oidc import OidcProvider
    return storage_provider.get_storage(OidcProvider)


def get_user_identity_storage(
    storage_provider: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage":
    """Typed storage handle for :class:`UserIdentity` rows."""
    from primer.model.oidc import UserIdentity
    return storage_provider.get_storage(UserIdentity)


def get_workspace_registry(request: Request) -> WorkspaceRegistry:
    """The live :class:`WorkspaceRegistry`."""
    _assert_app_state_initialized(request)
    registry = getattr(request.app.state, "workspace_registry", None)
    if registry is None:
        raise ConfigError(
            "WorkspaceRegistry not on app.state — lifespan handler "
            "must build one."
        )
    return registry


def get_llm_provider_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage[LLMProvider]":
    return sp.get_storage(LLMProvider)


def get_user_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage[User]":
    """Typed storage handle for :class:`User` rows."""
    return sp.get_storage(User)


def get_embedding_provider_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage[EmbeddingProvider]":
    return sp.get_storage(EmbeddingProvider)


def get_cross_encoder_provider_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage[CrossEncoderProvider]":
    return sp.get_storage(CrossEncoderProvider)


def get_toolset_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage[Toolset]":
    return sp.get_storage(Toolset)


def get_agent_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage[Agent]":
    return sp.get_storage(Agent)


def get_model_profile_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage[ModelProfile]":
    return sp.get_storage(ModelProfile)


def get_graph_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage[Graph]":
    return sp.get_storage(Graph)


def get_collection_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage[Collection]":
    return sp.get_storage(Collection)


def get_document_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage[Document]":
    return sp.get_storage(Document)


def get_secret_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage[Secret]":
    from primer.model.secret import Secret

    return sp.get_storage(Secret)


def get_document_service(request: Request):
    """Request-scoped :class:`DocumentService`, wired to the indexer, unindexer and chunk path rewriter like the tree
    one.
    """
    from primer.api.routers.knowledge import (
        build_document_indexer,
        build_document_path_rewriter,
        build_document_unindexer,
    )
    from primer.knowledge.document_service import DocumentService

    sp = get_storage_provider(request)
    return DocumentService(
        sp,
        indexer=build_document_indexer(request),
        unindexer=build_document_unindexer(request),
        path_rewriter=build_document_path_rewriter(request),
    )


def get_document_tree_service(request: Request):
    """Request-scoped :class:`DocumentTreeService`. Its routes fire no CDC hook, so it gets a best-effort indexer that
    runs AFTER the atomic write commits.
    """
    from primer.api.routers.knowledge import (
        build_document_indexer,
        build_document_path_rewriter,
        build_document_unindexer,
    )
    from primer.knowledge.tree import DocumentTreeService

    sp = get_storage_provider(request)
    return DocumentTreeService(
        sp,
        indexer=build_document_indexer(request),
        unindexer=build_document_unindexer(request),
        path_rewriter=build_document_path_rewriter(request),
    )


def get_workspace_provider_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage[WorkspaceProvider]":
    return sp.get_storage(WorkspaceProvider)


def get_workspace_template_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage[WorkspaceTemplate]":
    return sp.get_storage(WorkspaceTemplate)


def get_workspace_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage[Workspace]":
    return sp.get_storage(Workspace)


def get_session_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage[WorkspaceSession]":
    return sp.get_storage(WorkspaceSession)


def get_external_tool_call_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
):
    """Storage[ExternalToolCall] handle off the app's storage provider."""
    from primer.model.external_tool import ExternalToolCall

    return sp.get_storage(ExternalToolCall)


def get_internal_collections_config_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage[InternalCollectionsConfig]":
    return sp.get_storage(InternalCollectionsConfig)


def get_internal_collections_bootstrap_status_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
):
    from primer.model.internal import InternalCollectionsBootstrapStatus
    return sp.get_storage(InternalCollectionsBootstrapStatus)


def get_ingest_failure_storage(
    sp: "StorageProvider" = Depends(get_storage_provider),
) -> "Storage[IngestFailure]":
    return sp.get_storage(IngestFailure)


def get_scheduler(request: Request) -> "Scheduler":
    """The live :class:`Scheduler`; :class:`ConfigError` when absent."""
    sched = getattr(request.app.state, "scheduler", None)
    if sched is None:
        raise ConfigError(
            "Scheduler not on app.state — configure scheduler in "
            "AppConfig and re-launch."
        )
    return sched


def get_event_bus(request: Request) -> "EventBus":
    """The live :class:`EventBus`; :class:`ConfigError` when absent."""
    bus = getattr(request.app.state, "event_bus", None)
    if bus is None:
        raise ConfigError(
            "EventBus not on app.state — the yielding-tool feature "
            "requires a bus. The production lifespan builds one; tests "
            "that hit /v1/sessions/.../ask_user must attach an "
            "InMemoryEventBus to app.state.event_bus."
        )
    return bus


def get_mcp_oauth(request: Request) -> "ToolsetOAuthService":
    """Resolve the process-wide MCP toolset OAuth service."""
    service = getattr(request.app.state, "mcp_oauth", None)
    if service is None:
        raise ConfigError(
            "MCP OAuth service not on app.state; the lifespan handler "
            "must build one."
        )
    return service


def get_worker_pool(request: Request) -> "WorkerPool":
    """The live :class:`WorkerPool`; :class:`ConfigError` when absent."""
    pool = getattr(request.app.state, "worker_pool", None)
    if pool is None:
        raise ConfigError(
            "WorkerPool not on app.state — set runtime_mode to "
            "'worker' or 'api+worker' to start it."
        )
    return pool


def get_approval_resolver(request: Request):
    """Dependency: the singleton ApprovalResolver wired in lifespan."""
    resolver = getattr(request.app.state, "approval_resolver", None)
    if resolver is None:
        raise ConfigError(
            "approval_resolver not initialised on app.state"
        )
    return resolver


def get_channel_registry(request: Request):
    reg = getattr(request.app.state, "channel_registry", None)
    if reg is None:
        raise ConfigError("channel_registry not initialised")
    return reg


def get_channel_dispatcher(request: Request):
    d = getattr(request.app.state, "channel_dispatcher", None)
    if d is None:
        raise ConfigError("channel_dispatcher not initialised")
    return d


def get_channel_inbox(request: Request):
    i = getattr(request.app.state, "channel_inbox", None)
    if i is None:
        raise ConfigError("channel_inbox not initialised")
    return i


def get_claim_engine(request: Request) -> "ClaimEngine | None":
    """The live :class:`ClaimEngine`, or None, which callers treat as a no-op."""
    return getattr(request.app.state, "claim_engine", None)


def get_principal(request: Request) -> str | None:
    """The end-user identity from the session cookie, None when unauthenticated; :func:`require_auth` enforces."""
    return getattr(request.state, "principal", None)


def require_auth(request: Request = None) -> User | None:  # type: ignore[assignment]
    """A valid session on HTTP routes, else 401.

    For a WebSocket scope FastAPI passes ``request=None`` and this returns None: WS handlers call
    :func:`require_auth_ws` themselves. ``/metrics`` is outside every router and gated by ``MetricsGate``.
    """
    if request is None:
        # WebSocket scope — no Request to verify. WS handlers MUST call
        # require_auth_ws() to enforce auth.
        return None
    user = getattr(request.state, "user", None)
    if not isinstance(user, User):
        raise HTTPException(
            status_code=401,
            detail={
                "error": "auth_required",
                "message": "Your session has ended; sign in again.",
            },
        )
    return user


def require_user(request: Request = None) -> User | None:  # type: ignore[assignment]
    """Like :func:`require_auth`, plus a role gate: a ``restricted`` user gets 403 ``forbidden_role``."""
    if request is None:
        # WebSocket scope — WS handlers call require_user_ws() instead.
        return None
    user = getattr(request.state, "user", None)
    if not isinstance(user, User):
        raise HTTPException(
            status_code=401,
            detail={
                "error": "auth_required",
                "message": "Your session has ended; sign in again.",
            },
        )
    if user.role not in ("user", "admin"):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "forbidden_role",
                "message": "Your role does not allow this.",
            },
        )
    return user


async def serve_global_settings(request: Request):
    """Global-settings reads: a non-admin gets every API key without trailing characters and every URL without
    userinfo.
    """
    from primer.model.common import SERVING_NON_ADMIN

    user = getattr(request.state, "user", None)
    token = SERVING_NON_ADMIN.set(isinstance(user, User) and user.role != "admin")
    try:
        yield
    finally:
        SERVING_NON_ADMIN.reset(token)


def require_admin(request: Request = None) -> User | None:  # type: ignore[assignment]
    """Like :func:`require_auth`, plus ``role == "admin"``, else 403 ``forbidden_role``."""
    if request is None:
        return None
    user = getattr(request.state, "user", None)
    if not isinstance(user, User):
        raise HTTPException(
            status_code=401,
            detail={
                "error": "auth_required",
                "message": "Your session has ended; sign in again.",
            },
        )
    if user.role != "admin":
        raise HTTPException(
            status_code=403,
            detail={
                "error": "forbidden_role",
                "message": "Your role does not allow this.",
            },
        )
    return user


def require_auth_ws(websocket) -> User | None:
    """WebSocket counterpart to :func:`require_auth`; None when unauthenticated (the handler closes with 4401)."""
    user = getattr(websocket.state, "user", None)
    return user if isinstance(user, User) else None


def require_user_ws(websocket) -> User | None:
    """WebSocket counterpart to :func:`require_user`; None when unauthenticated (4401) or ``restricted`` (4403)."""
    user = getattr(websocket.state, "user", None)
    if not isinstance(user, User):
        return None
    return user if user.role in ("user", "admin") else None


def require_role_ws(websocket, min_role: str) -> User | None:
    """The user when its role ranks at least ``min_role``, else None; unknown values fail closed."""
    rank = {"restricted": 0, "user": 1, "admin": 2}
    user = getattr(websocket.state, "user", None)
    if not isinstance(user, User):
        return None
    have = rank.get(user.role, -1)
    need = rank.get(min_role, 99)
    return user if have >= need else None


def require_scope(scope: str):
    """Require a bearer-token ``scope`` (403 ``scope_required``); a cookie session carries full authority and passes."""
    async def _dep(request: Request) -> None:
        api_token = getattr(request.state, "api_token", None)
        if api_token is None:
            return  # cookie session: bypass scope check
        if scope not in api_token.scopes:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "scope_required",
                    "scope": scope,
                    "message": "This API token lacks the required scope.",
                },
            )
    return Depends(_dep)


async def check_secret_references_on_write(entity: "BaseModel", request: Request) -> None:
    """The REST pre-write door of the shared secret reference check: 422 ``secret_not_usable`` for a secret the writer
    may not use.

    A no-op without a wired app or secret provider.
    """
    app = getattr(request, "app", None)
    provider = getattr(getattr(app, "state", None), "secret_provider", None) if app is not None else None
    if provider is None:
        return
    try:
        await check_secret_references(entity, person=person_from_request(request), provider=provider)
    except EntityCheckError as exc:
        raise secret_not_usable_error(exc) from exc


def stamp_secret_referrer_on_write(entity: "BaseModel", existing: "BaseModel | None", request: Request) -> None:
    """The REST twin of the referrer stamp: a new or changed secret reference records the writer; the server always sets
    the field, so a value in the body never survives.
    """
    entity.secret_referrer = secret_referrer_after_write(entity, existing, person_from_request(request).user_id)


async def check_admin_row_references_on_write(
    entity: "BaseModel", existing: "BaseModel | None", request: Request,
) -> None:
    """The door of the admin-only credential rows: check, stamp, and record the writer where the recorded person cannot
    use the secrets the row names.
    """
    await check_secret_references_on_write(entity, request)
    stamp_secret_referrer_on_write(entity, existing, request)
    referrer = await referrer_to_record(
        entity, person_from_request(request), request.app.state.storage_provider,
        getattr(request.app.state, "secret_provider", None),
    )
    if referrer is not None:
        entity.secret_referrer = referrer


__all__ = [
    "check_admin_row_references_on_write",
    "check_secret_references_on_write",
    "stamp_secret_referrer_on_write",
    "get_approval_resolver",
    "get_agent_storage",
    "get_channel_dispatcher",
    "get_channel_inbox",
    "get_channel_registry",
    "get_claim_engine",
    "get_collection_storage",
    "get_cross_encoder_provider_storage",
    "get_document_service",
    "get_document_tree_service",
    "get_document_storage",
    "get_embedding_provider_storage",
    "get_event_bus",
    "get_graph_storage",
    "get_ingest_failure_storage",
    "get_internal_collections_bootstrap_status_storage",
    "get_internal_collections_config_storage",
    "get_llm_provider_storage",
    "get_oidc_provider_storage",
    "get_user_storage",
    "get_principal",
    "get_provider_registry",
    "require_admin",
    "require_auth",
    "require_auth_ws",
    "require_role_ws",
    "require_user",
    "require_user_ws",
    "require_scope",
    "get_scheduler",
    "get_secret_storage",
    "get_semantic_search_registry",
    "get_semantic_search_storage",
    "get_session_storage",
    "get_storage_provider",
    "get_toolset_storage",
    "get_user_identity_storage",
    "get_worker_pool",
    "get_workspace_provider_storage",
    "get_workspace_registry",
    "get_workspace_storage",
    "get_workspace_template_storage",
]
