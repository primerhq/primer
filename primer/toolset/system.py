"""Built-in ``system`` toolset — exposes the full REST surface as agent tools.

The system toolset is **immutable** (its provider instance is constructed
once at app startup and lives for the process lifetime) and **reserved**
(its toolset id ``system`` short-circuits the normal ``Toolset`` row
lookup in :class:`primer.api.registries.ProviderRegistry`). It dogfoods
the entire primer REST API to agents so they can self-administer the
configuration that drives them.

Tool catalog
------------

Per-entity CRUD set (15 entities × 6 tools = 90 tools) for:
    llm_provider, model_profile, embedding_provider,
    cross_encoder_provider, toolset, agent, graph, collection,
    document, graph_thread, semantic_search_provider,
    artifact_storage_provider, tool_approval_policy,
    channel_provider, channel

Plus entity-specific operations, grouped here by purpose rather than as
an exhaustive count (some tools depend on optional build dependencies):
* ``fetch_llm_provider_models``, ``fetch_embedding_provider_models``,
  ``fetch_cross_encoder_provider_models`` — live model lists.
* ``check_huggingface_models`` - look Hugging Face Hub models up with a token
  before a Hugging Face embedding or cross-encoder provider is registered
  (stores nothing; :mod:`primer.common.hf_hub`).
* ``test_embedding_provider``, ``test_cross_encoder_provider`` - test a draft
  provider before it is created (the models an openai or gemini server lists,
  or the Hub check of a Hugging Face one); they store nothing.
* ``list_toolset_tools`` — enumerate the tools a toolset exposes.
* ``call_tool`` — meta-dispatch: invoke any tool from any toolset.
* ``describe_tool`` - one tool's schema, role, live approval gate and a call example.
* ``search_tools`` - rank the whole tool catalogue for a few query words (the discovery first step).
* Collection extras — ``list_collection_documents``,
  ``find_collection_documents_by_meta``, ``search_collection``,
  ``refresh_collection``.
* Document extras - ``get_document_content``, ``put_document``,
  ``list_documents``, ``move_document`` (all path-addressed; bodies live
  in the content store).
* ``get_/set_web_search_active_config``, ``get_/set_web_fetch_active_config`` -
  the deployment's web search and web fetch choice.
* Provider probes, artifact-store operations, entity-access tools, memory
  tools, canvas settings, model-profile choices, wiki read/search, reply and
  channel bindings, agent delegation and binding switches, and the yielding
  ``ask_user`` / ``wait_for_event`` tools.
* Workspace-backed document-content and prime-instruction reset tools when a
  workspace registry is supplied.

``search_collection`` runs real semantic search over
a collection's indexed document contents (same embedder + vector-store
path the console / ``POST /v1/collections/{id}/search`` route uses).
``refresh_collection`` is stubbed with ``is_error=True`` until the
SearchService ingestion pipeline lands.

Cascade invalidation
--------------------

Mutations on rows backed by a cached adapter (LLMProvider,
EmbeddingProvider, CrossEncoderProvider, Toolset, VectorStoreConfig)
invoke the matching ``invalidate_*`` on the registry so the next
read/call rebuilds the adapter from the new row.

Module layout
-------------

This module is a thin facade over the decomposed implementation:

* :mod:`primer.toolset._system_common` - shared error wrappers,
  argument models, and the page/order-by parsers.
* :mod:`primer.toolset._system_crud` - the generic CRUD-tool factory
  (``_crud_tools_for``), its example-body hint table, and the
  entity-specific extra builders (fetch_models, toolset list/call_tool,
  collection, document).
* :mod:`primer.toolset._system_tools` - the hand-written ``ask_user``
  tool (model, resume hook, handler).
* :mod:`primer.toolset._system_web` - the four web search / web fetch
  active-config tools (they run the PUT routes' check and write).
* :mod:`primer.toolset._system_egress` - the two egress allowlist tools
  (the set runs the PUT route's check and write).
* :mod:`primer.toolset._system_probes` - the tools that probe a provider
  before it is registered and store nothing (the Hugging Face Hub check and
  the draft tests of embedding and cross-encoder providers).

``build_system_toolset`` (below) wires those into one provider and adds
the bespoke tools that close over its per-build dependencies
(reply-binding, channel-binding, invoke_agent, switch_to_agent,
ask_user). Everything historically imported as
``from primer.toolset.system import X`` is re-exported here unchanged.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from primer.access.person import person_for_tool
from primer.access.policy import level_of, readable_parent_filter
from primer.agent.agent_checks import AGENT_WRITE_NOTE, agent_pre_checks, check_graph_node_profiles
from primer.agent.approval import ApprovalResolver
from primer.agent.approval_checks import check_policy
from primer.authz import ProfileUnusable
from primer.agent.tool_schemas import find_tool_schema
from primer.agent.invoke import (
    InvocationDepthExceeded,
    invocation_depth_guard,
    run_subagent,
)
from primer.access.person import person_for_tool
from primer.access.workspaces import require_session, workspace_level
from primer.model.access import AccessLevel, LEVEL_RANK
from primer.model.agent import Agent
from primer.model.model_profile import ModelProfile
from primer.common.log import redact_credentials
from primer.model.chat import Tool, ToolCallResult, ToolExample, ToolTurnCapReached, TurnStreamFailure, TurnWallClockReached
from primer.toolset._describe import make_tool
from primer.toolset._system_access import access_tools
from primer.toolset._system_artifact import artifact_store_tools
from primer.toolset._system_canvas import canvas_settings_tools
from primer.toolset._helpers import err as _err, ok as _ok
from primer.model.collection import Collection, Document
from primer.model.secret import Secret, prepare_secret_write
from primer.model.except_ import (
    AccessDeniedError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    PrimerError,
)
from primer.model.graph import Graph, GraphThread
from primer.model.workspace_session import WorkspaceSession
from primer.model.provider import (
    ArtifactStorageProvider,
    CrossEncoderProvider,
    EmbeddingProvider,
    LLMProvider,
    SemanticSearchProvider,
    Toolset,
)
from primer.model.channel import (
    Channel,
    ChannelProvider,
)
from primer.model.event_matcher import EventMatcher, EventMatcherPatternError
from primer.model.principal import PrincipalRef
from primer.model.trigger import Parallelism, ReplyTargetInput, SubscriptionConfig
from primer.trigger.channel_access import require_channel_trigger_access
from primer.trigger.owner import view_for
from primer.trigger.reach import caller_scope
from primer.trigger.service import (
    ParkedSessionOnlyFromYield,
    ReplyTargetAnchorInvalid,
    ReplyTargetChannelNotFound,
    ServiceDeps,
    SubscriptionNotFound,
    SubscriptionTargetNotFound,
    TriggerNotFound,
    create_subscription,
    delete_subscription,
    get_trigger,
    list_subscriptions,
)
from primer.model.storage import Op
from primer.model.tool_approval import ToolApprovalPolicy
from primer.model.workspace import (
    Workspace,
    WorkspaceChannelLink,
)
from primer.model.yield_ import ToolContext, Yielded
from primer.session.mutation_lock import session_lifecycle_lock
from primer.session.waits import cancel_wait, list_waits
from primer.toolset._system_guards import AGENT_GUARDS, GRAPH_GUARDS, CrudGuards, ToolReference, toolset_guards
from primer.storage.references import MODEL_PROFILE_GRAPH_REFERENCE
from primer.artifact.checks import (
    ARTIFACT_DEFAULT_WRITE_NOTE,
    ARTIFACT_DELETE_NOTE,
    check_artifact_provider_delete,
    check_artifact_provider_update,
    check_artifact_provider_write,
    prepare_artifact_provider,
)
from primer.channel.checks import channel_for_binding, check_channel_on_create, check_channel_on_update, check_channel_provider_secrets
from primer.model_profile.checks import check_profile_on_create, check_profile_on_update
from primer.secret.checks import check_secret_name
from primer.secret.invalidation import invalidate_secret_builds
from primer.secret.references import check_secret_references, secret_referrer_after_write
from primer.knowledge.checks import (
    RESERVED_COLLECTION_ID_PREFIX,
    arm_collection_next_fire,
    check_collection_id,
    check_collection_next_fire,
    check_collection_search_unchanged,
    check_collection_search_use,
    check_collection_system_flag,
    check_graph_id,
    check_wiki_layout_reserved,
    strip_source_state,
)
from primer.knowledge.system_collection import SYSTEM_COLLECTION_ID
from primer.knowledge.lifecycle import purge_collection
from primer.toolset.toolset_checks import (
    check_mcp_url_resolves_public,
    check_toolset_on_create,
    check_toolset_on_update,
    oauth_settings_changed,
    toolset_admin_reason,
)
from primer.toolset.internal import InternalToolsetProvider, ToolHandler
from primer.toolset.trigger import _caller
from primer.workspace.instructions import load_workspace_instructions
from primer.workspace.row_writes import write_workspace_fields

# Re-exported helpers / argument models / parsers (shared surface).
from primer.toolset._system_common import (
    SYSTEM_TOOLSET_ID,
    logger,
    _DeleteByIdArgs,
    _err_from_primer,
    _err_from_validation,
    _FindArgs,
    _GetByIdArgs,
    _PaginationArgs,
    _parse_order_by,
    _parse_page,
)

# Re-exported CRUD generators + entity extras.
from primer.toolset._system_crud import (
    _CallToolArgs,
    _CollectionDocumentsListArgs,
    _CollectionFindByMetaArgs,
    _CollectionIdArgs,
    _CollectionSearchArgs,
    _create_schema,
    _crud_tools_for,
    _document_extras,
    _document_service_factory,
    _document_tree_factory,
    _EntityHint,
    _ENTITY_HINTS,
    _fetch_models_tool,
    _GetDocumentArgs,
    _hint,
    _ListDocumentsArgs,
    _list_toolset_tools_tool,
    _toolset_auth_status_tool,
    _call_tool_tool,
    _describe_tool_tool,
    _search_tools_tool,
    _collection_extras,
    _MoveDocumentArgs,
    _ProviderIdArgs,
    _PutDocumentArgs,
    _ToolsetIdArgs,
    _update_schema,
)

# Provider probes (the Hugging Face Hub check, the draft tests).
from primer.toolset._system_probes import probe_tools

# Re-exported hand-written tools.
from primer.toolset._system_tools import (
    _AskUserArgs,
    _ask_user_handler,
    ask_user_resume,
)
from primer.toolset._system_egress import egress_policy_tools
from primer.toolset._system_model_profile_choices import model_profile_choices_tools
from primer.toolset._system_web import web_active_config_tools
from primer.toolset._system_wiki import (
    _wiki_read_tool,
    _wiki_search_tool,
)


# Told to the agent in the create / update descriptors of the entities in ``admin_writes_by_label`` (and used as the refusal message).
_ADMIN_WRITE_NOTES: dict[str, str] = {
    "toolset": (
        "Creating or changing an MCP toolset on the ``stdio`` transport (it launches a command on the server host) or a python "
        "toolset (its source runs on the server host) requires the admin role, whatever this tool's own role; so does changing a "
        "toolset's URL or OAuth endpoints while sending a secret back masked (re-enter the secrets instead; even an admin keeps a "
        "stored secret only for the same origin (scheme, host and port), else ``type=validation-error``). When the run was not "
        "started by an admin, or carries no identity (a call through the MCP endpoint), it returns ``type=forbidden`` and nothing "
        "is stored. Changing the URL or OAuth settings of a toolset that signs in with OAuth also requires an admin, and an accepted "
        "change signs it out until an admin connects it again. Other http and sse toolset writes are unaffected."
    ),
}


if TYPE_CHECKING:
    from primer.api.registries import ProviderRegistry
    from primer.api.registries.channel_registry import ChannelRegistry
    from primer.api.registries.artifact_storage_registry import ArtifactStorageRegistry
    from primer.api.registries.semantic_search_registry import SemanticSearchRegistry
    from primer.api.registries.workspace_registry import WorkspaceRegistry
    from primer.int.secret_provider import SecretProvider
    from primer.int.storage_provider import StorageProvider
    from primer.knowledge.indexing_jobs import IndexingJobs
    from primer.toolset.oauth.service import ToolsetOAuthService


# ===========================================================================
# reset_prime_instructions
# ===========================================================================


class _ResetPrimeInstructionsArgs(BaseModel):
    """No arguments: the file is always ``agents.md`` in the default workspace and the text is always the shipped one."""

    model_config = ConfigDict(extra="forbid")


def _make_reset_prime_instructions_handler(
    *, storage_provider: "StorageProvider", workspace_registry: "WorkspaceRegistry",
) -> ToolHandler:
    """The handler of ``system__reset_prime_instructions``: :func:`primer.bootstrap.prime.reset_prime_agents_md`, from where it may run."""

    async def _handler(arguments: dict[str, Any], *, ctx: ToolContext | None = None) -> ToolCallResult:
        from primer.bootstrap.prime import reset_prime_agents_md

        try:
            _ResetPrimeInstructionsArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # The tool writes into prime, so the caller's person must hold full on the default workspace (prime) (access-control P2 T6: a
        # session's reach no longer decides this, and a no-calling-session call is checked as the token's user). Refused before
        # anything is resolved or written.
        from primer.bootstrap.prime import resolve_default_workspace_id

        prime_id = await resolve_default_workspace_id(storage_provider)
        if prime_id is not None:
            level = await workspace_level(storage_provider, person_for_tool(ctx), prime_id)
            if level is None or LEVEL_RANK[level] < LEVEL_RANK[AccessLevel.FULL]:
                return _err(
                    "reset_prime_instructions needs full access to the default workspace (prime); nothing was written",
                    error_type="forbidden",
                )
        try:
            result = await reset_prime_agents_md(storage_provider, workspace_registry=workspace_registry)
        except NotFoundError as exc:
            return _err_from_primer(exc, error_type="not-found")
        except BadRequestError as exc:
            return _err_from_primer(exc, error_type="bad-request")
        except ConflictError as exc:  # WorkspaceRefusedError: a workspace this deployment refuses
            return _err_from_primer(exc, error_type="conflict")
        except PrimerError as exc:  # WorkspaceUnreachableError (the reset's own timeout) and any other platform error
            return _err_from_primer(exc, error_type="unavailable")
        except Exception as exc:  # noqa: BLE001 - nothing escapes the handler: a backend's runtime error (a symlink loop)
            return _err(redact_credentials(str(exc) or type(exc).__name__), error_type="unavailable")
        return _ok(result)

    return _handler


# ===========================================================================
# Build the toolset
# ===========================================================================


def build_system_toolset(
    *,
    storage_provider: "StorageProvider",
    provider_registry: "ProviderRegistry",
    semantic_search_registry: "SemanticSearchRegistry | None" = None,
    indexing_jobs: "IndexingJobs | None" = None,
    workspace_registry: "WorkspaceRegistry | None" = None,
    toolset_id: str = SYSTEM_TOOLSET_ID,
    approval_resolver: "ApprovalResolver | None" = None,
    artifact_storage_registry: "ArtifactStorageRegistry | None" = None,
    channel_registry: "ChannelRegistry | None" = None,
    web_registries: "Callable[[], tuple[Any | None, Any | None]] | None" = None,
    mcp_oauth: "ToolsetOAuthService | None" = None,
    secret_provider: "SecretProvider | None" = None,
    secret_box: "SecretBox | None" = None,
) -> InternalToolsetProvider:
    """Construct the immutable ``_system`` toolset.

    Wires every CRUD set, entity-specific extras, and meta tools into
    a single :class:`InternalToolsetProvider`. Mutation cascades are
    threaded into the provider/vector-store registries so the system
    toolset stays consistent with the REST routers.

    ``approval_resolver`` is the app-level :class:`ApprovalResolver` when
    the caller has one (the API lifespan does); the meta-dispatch gate
    shares its cache so an operator ``/invalidate`` takes effect here
    too. ``None`` builds a private resolver (standalone/test builders).

    ``artifact_storage_registry`` is the process's :class:`ArtifactStorageRegistry`. An update or a delete of an artifact-storage provider calls
    its ``invalidate``, which publishes on the invalidation bus the lifespan bound it to, so the cached store is dropped in every process (a tool runs
    in whichever process executes the session). ``None`` (standalone/test builders) leaves the cache alone.

    ``web_registries`` lazily returns the process's ``(web search, web fetch)`` provider registries. The lifespan constructs them after this
    toolset, and the secret-write hooks run at tool-call time, so a getter is the shape: it is evaluated only when a secret write drops caches.
    ``None`` (standalone/test builders) drops nothing for the web kinds.

    ``mcp_oauth`` is the process-wide shared sign-in service. An accepted URL or OAuth settings change through ``update_toolset``, and every
    ``delete_toolset``, forget that toolset's sign-in, matching the REST update and delete paths. ``None`` leaves standalone builders without OAuth
    state.
    """
    registry: dict[str, tuple[Tool, ToolHandler]] = {}

    # ---- Cascade-invalidation hooks -----------------------------------
    async def _inv_llm(eid: str) -> None:
        await provider_registry.invalidate_llm(eid)

    async def _inv_emb(eid: str) -> None:
        await provider_registry.invalidate_embedder(eid)

    async def _inv_ce(eid: str) -> None:
        await provider_registry.invalidate_cross_encoder(eid)

    async def _inv_ts(eid: str) -> None:
        await provider_registry.invalidate_toolset(eid)

    async def _toolset_pre_delete(existing: Toolset) -> Any:
        # The shared OAuth sign-in (its tokens, its registered client and its pending sign-ins) is forgotten BEFORE the row goes (audit G4-02;
        # review L3 of #852), so a toolset created again under this id is never connected on the sign-in of the one deleted here. A forget that
        # fails is reported and leaves the toolset in place, rather than a deleted toolset whose tokens outlive it.
        if mcp_oauth is None or not existing.id:
            return None
        try:
            await mcp_oauth.forget(existing.id)
        except Exception as exc:  # noqa: BLE001 - answered to the caller; the row stays
            logging.getLogger(__name__).warning("delete_toolset %s: the OAuth sign-in could not be forgotten", existing.id, exc_info=True)
            return _err(
                f"Toolset {existing.id!r} was not deleted: its OAuth sign-in could not be forgotten ({type(exc).__name__}); try again",
                error_type="storage-error",
            )
        return None

    async def _inv_ssp(eid: str) -> None:
        if semantic_search_registry is not None:
            await semantic_search_registry.invalidate(eid)

    async def _inv_asp(eid: str) -> None:
        # The registry publishes on the invalidation bus once the lifespan bound it, so this reaches every process; unbound it evicts here.
        if artifact_storage_registry is not None:
            await artifact_storage_registry.invalidate(eid)

    from primer.int.coordinator import InvalidationTopic

    async def _channel_changed(eid: str) -> None:
        if channel_registry is not None:
            await channel_registry.changed(InvalidationTopic.CHANNEL, eid)

    async def _channel_provider_changed(eid: str) -> None:
        if channel_registry is not None:
            await channel_registry.changed(InvalidationTopic.CHANNEL_PROVIDER, eid)

    async def _inv_policy(_eid: str) -> None:
        # The gate's cached verdicts are stale in every process once a policy row changes (GS-28); ``approval_resolver`` is set below.
        await approval_resolver.invalidate_everywhere()

    async def _inv_mp(eid: str) -> None:
        # The ModelProfile REST router drops the profile's cached AggregatedLLM on every update and delete (a no-op when
        # it was never cached), so the next resolve rebuilds it from the row's current members and routing policy.
        await provider_registry.invalidate_aggregated_llm(eid)

    # ---- Guards the REST routers carry (task 01a111d1, D5 phase 1) ------
    # Imported here, not at module level: the registries import toolsets, so a module-level import would be a cycle.
    from primer.api.registries.artifact_storage_registry import DEFAULT_ARTIFACT_PROVIDER_ID
    from primer.api.registries.provider_registry import (
        RESERVED_CROSS_ENCODER_IDS,
        RESERVED_EMBEDDER_IDS,
        RESERVED_LLM_IDS,
        RESERVED_SSP_IDS,
        RESERVED_TOOLSET_IDS,
        RESERVED_TOOLSET_ROW_IDS,
    )
    from primer.model.providers.vector import ssp_save_violation

    guards_by_label: dict[str, CrudGuards] = {
        "agent": AGENT_GUARDS,
        "graph": GRAPH_GUARDS,
        "model_profile": CrudGuards(
            kind="model_profile",
            references=(
                ToolReference("agent", Agent, "model.profile_id"),
                ToolReference("model_profile (aggregate member)", ModelProfile, "members", op=Op.CONTAINS),
                ToolReference.from_spec(MODEL_PROFILE_GRAPH_REFERENCE),
            ),
        ),
        "toolset": toolset_guards(),
        # reserved bootstrap ids (REST: create 409, delete 403)
        "llm_provider": CrudGuards(
            kind="llm_provider", reserved_create_ids=RESERVED_LLM_IDS, reserved_delete_ids=RESERVED_LLM_IDS,
        ),
        "embedding_provider": CrudGuards(
            kind="embedding_provider", reserved_create_ids=RESERVED_EMBEDDER_IDS, reserved_delete_ids=RESERVED_EMBEDDER_IDS,
        ),
        "cross_encoder_provider": CrudGuards(
            kind="cross_encoder_provider",
            reserved_create_ids=RESERVED_CROSS_ENCODER_IDS,
            reserved_delete_ids=RESERVED_CROSS_ENCODER_IDS,
        ),
        "semantic_search_provider": CrudGuards(
            kind="semantic_search_provider", reserved_create_ids=RESERVED_SSP_IDS, reserved_delete_ids=RESERVED_SSP_IDS,
            validate=ssp_save_violation,        # the HNSW settings pgvector refuses (GI-22)
        ),
        "artifact_storage_provider": CrudGuards(
            kind="artifact_storage_provider", reserved_delete_ids=frozenset({DEFAULT_ARTIFACT_PROVIDER_ID}),
        ),
        "channel_provider": CrudGuards(
            kind="channel_provider", references=(ToolReference("channel", Channel, "provider_id"),),
        ),
    }

    # ---- Pre-write validators the REST routers run (task 01a111d1, D5 phase 2b) ----
    # The checks are shared functions over (entity, storage_provider); the router hooks call the same ones. They run after the guards
    # and before the write, and a refusal is a typed tool error.
    async def _tool_schema_of(toolset_id: str, tool_name: str):
        return await find_tool_schema(provider_registry, toolset_id, tool_name)

    async def _policy_pre_create(entity: ToolApprovalPolicy) -> None:
        await check_policy(
            entity,
            storage_provider=storage_provider,
            reserved_toolset_ids=RESERVED_TOOLSET_ROW_IDS,
            tool_schema_of=_tool_schema_of,
        )

    async def _policy_pre_update(entity: ToolApprovalPolicy, existing: ToolApprovalPolicy) -> None:
        await check_policy(
            entity,
            storage_provider=storage_provider,
            skip_id=existing.id,
            reserved_toolset_ids=RESERVED_TOOLSET_ROW_IDS,
            tool_schema_of=_tool_schema_of,
        )

    async def _toolset_pre_create(entity: Toolset, *, person: Any = None) -> None:
        # Not the router's reachability probe (an 8 s outbound call for http / sse MCP toolsets): a tool runs inside an agent turn.
        check_toolset_on_create(entity)
        if person is not None:
            await check_mcp_url_resolves_public(entity, person)  # a name that resolves internal, below admin (the REST route does the same)
            # A credential field (an MCP header, a stdio env value, an OAuth client secret) may only
            # name a secret the saver can use (spec 5.2); the REST create door runs the same check.
            await check_secret_references(entity, person=person, provider=secret_provider)
            # A reference entering the row records the saver as its accountable person (spec 5.4).
            entity.secret_referrer = secret_referrer_after_write(entity, None, person.user_id)

    async def _toolset_pre_update(entity: Toolset, existing: Toolset, *, person: Any = None) -> None:
        check_toolset_on_update(entity, existing)
        if person is not None:
            await check_mcp_url_resolves_public(entity, person)
            # The handler restored the served masks before this ran (the REST twin does the same), so
            # the check judges the value that will be stored (spec 5.2); the referrer stamp (spec 5.4)
            # diffs that restored value against the stored row the same way.
            await check_secret_references(entity, person=person, provider=secret_provider)
            entity.secret_referrer = secret_referrer_after_write(entity, existing, person.user_id)
        if mcp_oauth is not None and oauth_settings_changed(entity, existing):
            await mcp_oauth.forget(entity.id)

    _toolset_pre_create.takes_person = True  # type: ignore[attr-defined]
    _toolset_pre_update.takes_person = True  # type: ignore[attr-defined]

    async def _profile_pre_create(entity: ModelProfile) -> None:
        await check_profile_on_create(entity, storage_provider=storage_provider)

    async def _profile_pre_update(entity: ModelProfile, existing: ModelProfile) -> None:
        await check_profile_on_update(entity, existing, storage_provider=storage_provider)

    async def _channel_pre_create(entity: Channel, *, person: Any = None) -> None:
        await check_channel_on_create(entity, storage_provider=storage_provider, person=person)
        # The spec 2 door the Channel row stands on too: a credential field may only name a secret the
        # saver can use. The row carries no SecretStr field today (the credentials live on the
        # ChannelProvider row), so this walks nothing - checked regardless, as the REST door is -
        # and the referrer stamp (spec 5.4) walks the same no-op.
        if person is not None:
            await check_secret_references(entity, person=person, provider=secret_provider)
            entity.secret_referrer = secret_referrer_after_write(entity, None, person.user_id)

    async def _channel_pre_update(entity: Channel, existing: Channel, *, person: Any = None) -> None:
        # The new pair is what counts (the row is rewritten whole); the saver is asked only about a provider the update adds.
        await check_channel_on_update(entity, storage_provider=storage_provider, person=person, existing=existing)
        if person is not None:
            await check_secret_references(entity, person=person, provider=secret_provider)
            entity.secret_referrer = secret_referrer_after_write(entity, existing, person.user_id)

    _channel_pre_create.takes_person = True  # type: ignore[attr-defined]
    _channel_pre_update.takes_person = True  # type: ignore[attr-defined]

    async def _secret_pre_create(entity: Secret) -> None:
        # Seal the value (a create carrying the served mask, or a sealed value, is refused) and refuse a taken name.
        prepare_secret_write(entity, None, box=secret_box)
        await check_secret_name(entity, storage_provider=storage_provider)

    async def _secret_pre_update(entity: Secret, existing: Secret) -> None:
        # A replace carrying the served mask keeps the stored value; a new plaintext is sealed; the own name never conflicts.
        prepare_secret_write(entity, existing, box=secret_box)
        await check_secret_name(entity, storage_provider=storage_provider, ignore_id=entity.id)

    # Spec 5.7: a secret write drops the cached build of every row that references it (the same
    # registries the REST router drops). The pre-write checks capture the name(s) the write stores or
    # loses (a rename keeps both; on a delete the row is gone before the post-write hook runs), and
    # the post-write hooks run the drop through the shared invalidation, the tool surface's twin of
    # the router's.
    _pending_secret_names: dict[str, set[str]] = {}

    async def _secret_pre_update_capturing(entity: Secret, existing: Secret) -> None:
        await _secret_pre_update(entity, existing)
        _pending_secret_names[entity.id] = {existing.name, entity.name}

    async def _secret_pre_delete_capturing(existing: Secret) -> None:
        _pending_secret_names[existing.id] = {existing.name}

    def _secret_registries() -> tuple:
        web = web_registries() if web_registries is not None else (None, None)
        return (provider_registry, channel_registry, web[0], web[1], artifact_storage_registry, workspace_registry)

    async def _secret_drop(names: set[str]) -> None:
        pr, ch, ws, wf, art, wsp = _secret_registries()
        await invalidate_secret_builds(
            names,
            storage_provider=storage_provider,
            provider_registry=pr,
            channel_registry=ch,
            web_search_registry=ws,
            web_fetch_registry=wf,
            artifact_storage_registry=art,
            workspace_registry=wsp,
        )

    async def _secret_updated(eid: str) -> None:
        names = _pending_secret_names.pop(eid, None)
        if names is None:  # no pre-update ran; the stored name is the only one a row can reference
            row = await storage_provider.get_storage(Secret).get(eid)
            names = {row.name} if row is not None else set()
        if names:
            await _secret_drop(names)

    async def _secret_deleted(eid: str) -> None:
        names = _pending_secret_names.pop(eid, set())
        if names:
            await _secret_drop(names)

    async def _channel_provider_pre_create(entity: ChannelProvider, *, person: Any = None) -> None:
        check_channel_provider_secrets(entity)
        if person is not None:
            await check_secret_references(entity, person=person, provider=secret_provider)
            entity.secret_referrer = secret_referrer_after_write(entity, None, person.user_id)

    async def _channel_provider_pre_update(entity: ChannelProvider, existing: ChannelProvider, *, person: Any = None) -> None:
        # The update handler has already restored the served masks (preserve_masked_secrets); this judges the restored value (audit G2-01).
        check_channel_provider_secrets(entity)
        # On the restored value (spec 5.2): a token field may only name a secret the saver can use,
        # and the referrer stamp (spec 5.4) diffs it against the stored row.
        if person is not None:
            await check_secret_references(entity, person=person, provider=secret_provider)
            entity.secret_referrer = secret_referrer_after_write(entity, existing, person.user_id)

    _channel_provider_pre_create.takes_person = True  # type: ignore[attr-defined]
    _channel_provider_pre_update.takes_person = True  # type: ignore[attr-defined]

    async def _collection_pre_create(entity: Collection, *, person: Any = None) -> None:
        check_collection_id(entity)
        check_collection_system_flag(entity)
        check_wiki_layout_reserved(entity)
        check_collection_next_fire(entity)
        await check_collection_search_use(entity, storage_provider=storage_provider, person=person)
        # The platform arms the schedule pointer from the source, as the REST create door does,
        # and drops a client-set source state (fix round 1, M1): the state is platform-managed.
        arm_collection_next_fire(entity)
        strip_source_state(entity)

    _collection_pre_create.takes_person = True  # type: ignore[attr-defined]

    async def _collection_pre_update(entity: Collection, existing: Collection) -> None:
        check_collection_system_flag(entity, existing)
        check_wiki_layout_reserved(entity)
        check_collection_search_unchanged(entity, existing)
        # Re-arm the schedule pointer when the update sets or changes the refresh period, null it when
        # the schedule or source goes away, and keep the armed pointer otherwise (a whole-row update that
        # omits the field must not null it), as the REST update door does. The stored source state is
        # kept the same way (fix round 1, M1): a client-set copy is not written.
        arm_collection_next_fire(entity, existing)
        strip_source_state(entity, existing)

    async def _graph_pre_create(entity: Graph, *, person: Any = None) -> None:
        check_graph_id(entity)
        await check_graph_node_profiles(entity, storage_provider=storage_provider, person=person)

    async def _graph_pre_update(entity: Graph, existing: Graph, *, person: Any = None) -> None:
        await check_graph_node_profiles(entity, storage_provider=storage_provider, person=person, existing=existing)

    _graph_pre_create.takes_person = True  # type: ignore[attr-defined]
    _graph_pre_update.takes_person = True  # type: ignore[attr-defined]

    async def _artifact_provider_pre_create(entity: ArtifactStorageProvider, *, person: Any = None) -> None:
        # The reserved default must name a kind the factory can build, on a create (its row went missing) as on an update; the REST route
        # runs the same function (ticket 01a1226f). The location (a filesystem root and its marker) is prepared last, as the REST route does,
        # so a refused write prepares nothing.
        check_artifact_provider_write(entity)
        if person is not None:
            # An S3 access key or secret key may only name a secret the saver can use (spec 5.2), before
            # the location is prepared, so a refused write prepares nothing; the referrer stamp
            # (spec 5.4) records the saver when a reference enters the row.
            await check_secret_references(entity, person=person, provider=secret_provider)
            entity.secret_referrer = secret_referrer_after_write(entity, None, person.user_id)
        await prepare_artifact_provider(entity)

    async def _artifact_provider_pre_update(entity: ArtifactStorageProvider, existing: ArtifactStorageProvider, *, person: Any = None) -> None:
        check_artifact_provider_write(entity)
        if person is not None:
            # The handler restored the served masks before this ran (spec 5.2): on the value that will
            # be stored, before the write moves any store holding artifacts; the referrer stamp
            # (spec 5.4) diffs that restored value against the stored row.
            await check_secret_references(entity, person=person, provider=secret_provider)
            entity.secret_referrer = secret_referrer_after_write(entity, existing, person.user_id)
        await check_artifact_provider_update(storage_provider, entity, existing)
        await prepare_artifact_provider(entity, existing)

    _artifact_provider_pre_create.takes_person = True  # type: ignore[attr-defined]
    _artifact_provider_pre_update.takes_person = True  # type: ignore[attr-defined]

    # The provider-config rows the REST routers guard the same way (spec 5.2): a credential field (an
    # API key, a token) may only name a secret the saver can use. The update closures run after the
    # handler restored the served masks, so they judge the value that will be stored. The referrer
    # stamp (spec 5.4) records the saver when a reference enters or changes in the row.
    async def _llm_provider_pre_create(entity: LLMProvider, *, person: Any = None) -> None:
        if person is not None:
            await check_secret_references(entity, person=person, provider=secret_provider)
            entity.secret_referrer = secret_referrer_after_write(entity, None, person.user_id)

    async def _llm_provider_pre_update(entity: LLMProvider, existing: LLMProvider, *, person: Any = None) -> None:
        if person is not None:
            await check_secret_references(entity, person=person, provider=secret_provider)
            entity.secret_referrer = secret_referrer_after_write(entity, existing, person.user_id)

    async def _embedding_provider_pre_create(entity: EmbeddingProvider, *, person: Any = None) -> None:
        if person is not None:
            await check_secret_references(entity, person=person, provider=secret_provider)
            entity.secret_referrer = secret_referrer_after_write(entity, None, person.user_id)

    async def _embedding_provider_pre_update(entity: EmbeddingProvider, existing: EmbeddingProvider, *, person: Any = None) -> None:
        if person is not None:
            await check_secret_references(entity, person=person, provider=secret_provider)
            entity.secret_referrer = secret_referrer_after_write(entity, existing, person.user_id)

    async def _cross_encoder_pre_create(entity: CrossEncoderProvider, *, person: Any = None) -> None:
        if person is not None:
            await check_secret_references(entity, person=person, provider=secret_provider)
            entity.secret_referrer = secret_referrer_after_write(entity, None, person.user_id)

    async def _cross_encoder_pre_update(entity: CrossEncoderProvider, existing: CrossEncoderProvider, *, person: Any = None) -> None:
        if person is not None:
            await check_secret_references(entity, person=person, provider=secret_provider)
            entity.secret_referrer = secret_referrer_after_write(entity, existing, person.user_id)

    for _hook in (
        _llm_provider_pre_create, _llm_provider_pre_update,
        _embedding_provider_pre_create, _embedding_provider_pre_update,
        _cross_encoder_pre_create, _cross_encoder_pre_update,
    ):
        _hook.takes_person = True  # type: ignore[attr-defined]

    pre_checks_by_label: dict[str, tuple[Any, Any]] = {
        "collection": (_collection_pre_create, _collection_pre_update),
        "graph": (_graph_pre_create, _graph_pre_update),
        # The agent's profile and toolset references are looked up before the write, as the REST route does (A-09); the builder's
        # ``crud`` toolset takes the same pair from the same function. The registry resolves the in-process built-in tool lists, so a
        # scoped tool id whose tool name its toolset does not list is refused here too (exec2-01f).
        "agent": agent_pre_checks(storage_provider, provider_registry),
        "tool_approval_policy": (_policy_pre_create, _policy_pre_update),
        "toolset": (_toolset_pre_create, _toolset_pre_update),
        "model_profile": (_profile_pre_create, _profile_pre_update),
        # The provider-config rows (spec 5.2): a credential field may only name a secret the saver can use.
        "llm_provider": (_llm_provider_pre_create, _llm_provider_pre_update),
        "embedding_provider": (_embedding_provider_pre_create, _embedding_provider_pre_update),
        "cross_encoder_provider": (_cross_encoder_pre_create, _cross_encoder_pre_update),
        "channel": (_channel_pre_create, _channel_pre_update),
        "channel_provider": (_channel_provider_pre_create, _channel_provider_pre_update),
        "artifact_storage_provider": (_artifact_provider_pre_create, _artifact_provider_pre_update),
        "secret": (_secret_pre_create, _secret_pre_update_capturing),
    }

    # ---- CRUD sets ----------------------------------------------------
    # Note: VectorStoreConfig was removed from this set when vector
    # store configuration moved into AppConfig (it is no longer a
    # storage row).
    # required_role per §6.2: provider config rows (LLM/embedding/
    # cross-encoder/semantic-search/artifact-storage/channel-provider),
    # tool-approval policies -> admin; user-facing feature entities
    # (agents, graphs, collections/documents, threads, toolsets,
    # channels, and the toolset row itself) -> user. ``owned`` (the
    # last element) turns on the access-control enforcement the REST
    # ``owned=True`` routers apply to the five owned entities.
    # The infrastructure rows that carry a use grant (access-control P4 Task 3): created private, edited without resetting it, shared
    # through ``set_entity_access`` by admins only.
    _GRANTABLE_LABELS = frozenset({
        "llm_provider", "model_profile", "embedding_provider", "cross_encoder_provider", "semantic_search_provider", "channel_provider",
    })
    crud_specs = [
        ("llm_provider", "llm_providers", LLMProvider, None, _inv_llm, _inv_llm, "admin", False),
        # A profile names a provider and its API-level tunables, so it is
        # provider configuration => admin, matching its REST router.
        ("model_profile", "model_profiles", ModelProfile, None, _inv_mp, _inv_mp, "admin", False),
        ("embedding_provider", "embedding_providers", EmbeddingProvider, None, _inv_emb, _inv_emb, "admin", False),
        ("cross_encoder_provider", "cross_encoder_providers", CrossEncoderProvider, None, _inv_ce, _inv_ce, "admin", False),
        ("toolset", "toolsets", Toolset, None, _inv_ts, _inv_ts, "user", True),
        ("agent", "agents", Agent, None, None, None, "user", True),
        ("graph", "graphs", Graph, None, None, None, "user", True),
        ("collection", "collections", Collection, None, None, None, "user", True),
        ("document", "documents", Document, None, None, None, "user", False),
        ("graph_thread", "graph_threads", GraphThread, None, None, None, "user", False),
        ("semantic_search_provider", "semantic_search_providers", SemanticSearchProvider, None, _inv_ssp, _inv_ssp, "admin", False),
        ("artifact_storage_provider", "artifact_storage_providers", ArtifactStorageProvider, None, _inv_asp, _inv_asp, "admin", False),
        ("tool_approval_policy", "tool_approval_policies", ToolApprovalPolicy, None, _inv_policy, _inv_policy, "admin", False),
        ("channel_provider", "channel_providers", ChannelProvider, _channel_provider_changed, _channel_provider_changed, _channel_provider_changed, "admin", False),
        ("channel", "channels", Channel, _channel_changed, _channel_changed, _channel_changed, "user", True),
        # A secret is user-owned like a channel; its value is write-only (the pre-write
        # checks seal it and no read returns it), so the surface is list/create/update/
        # delete only: get and find are the REST router's generated route tools, which
        # serve the masked row (task 1.3).
        ("secret", "secrets", Secret, None, _secret_updated, _secret_deleted, "user", True),
    ]
    channel_refresh_note = (
        "The API process that owns inbound reconciles listeners from the saved channel and provider configuration. "
        "A successful write confirms the stored row; a platform connection may still be starting or retrying."
    )
    cache_notes_by_label = dict.fromkeys(("channel", "channel_provider"), channel_refresh_note)
    # A consequence of deleting a row that the agent reads in the delete descriptor before it acts (ADM-13). The tool still deletes: setup
    # completeness is derived live, so removing the seeded primer reopens setup, and a restart or the seed route restores it
    # (the lead ruled: no refusal, the same facts as the console's prompt). The wording avoids "restart": test_system_cache_caveats uses
    # that word to prove the warm-adapter caveat is absent from delete_agent.
    from primer.bootstrap.defaults import RESERVED_PRIMER_AGENT

    delete_notes_by_label: dict[str, str] = {
        "artifact_storage_provider": ARTIFACT_DELETE_NOTE,
        "collection": (
            "Deleting a collection also deletes its documents, their content and its vector chunks (the vector namespace is dropped first, "
            "then the documents, then the collection). If the vector store cannot be reached the delete is refused with ``type=provider-error`` "
            "and nothing is changed; disable the collection's search first (DELETE /v1/collections/{id}/search always works) to delete it anyway. "
            "A system collection cannot be deleted (``type=forbidden``). If something keeps adding documents while it runs, the delete is "
            "refused with ``type=conflict``: stop the writer and delete again. After a delete fails part-way, search on the collection returns "
            "nothing until you retry (its vectors are dropped first); the documents that remain are intact and deleting again finishes the job."
        ),
        "agent": (
            f"Deleting the seeded ``{RESERVED_PRIMER_AGENT}`` agent marks the install as not set up: "
            "from their next page load admins see the Finish setup screen and every other user waits on a setup screen until the agent is back. "
            "``POST /v1/setup/seed`` (Re-run seed, on the Finish setup screen or in the Setup card's menu on System > Dashboard), "
            "or the next server start, re-creates it with its default "
            "definition, not your edits. That delete is allowed. Any agent delete is refused (``type=conflict``, ``in_use_by``) while "
            "a graph's agent node, a session that is not ended or a trigger subscription still names the agent: remove or end those first. "
            f"It is also refused while the agent is the system default agent (the one a session created without a binding runs), "
            f"except the seeded ``{RESERVED_PRIMER_AGENT}``. No route or tool sets the default, so another agent is the default only if it "
            f"was written to the database directly; ``POST /v1/setup/seed`` (or the next server start) resets the default to "
            f"``{RESERVED_PRIMER_AGENT}``, and then the delete goes through."
        ),
        "graph": (
            "The delete is refused (``type=conflict``, ``in_use_by``) while another graph's sub-graph node, a session that is not ended "
            "or a trigger subscription still names the graph: remove or end those first. A graph that names itself does not block "
            "its own delete."
        ),
        "toolset": (
            "Deleting a toolset that signs in with OAuth also forgets its shared sign-in (its tokens, its registered client and any sign-in "
            "still pending), as the REST delete does: a toolset created again under the same id needs an admin to connect it. The sign-in is "
            "forgotten first; if that fails the delete answers ``type=storage-error`` and the toolset stays."
        ),
    }
    # The writes that need an admin CALLER although the tool's static required_role is lower (architecture review A-02, security
    # sweep AUTHZ-01 / SEC-02): a stdio MCP toolset launches a command on the server host, a python toolset runs its source there,
    # and repointing a toolset while its secrets are sent back masked would carry them to the new endpoint. The tool manager's
    # floor compares only the static role, so the handler checks the run's identity; a call with no identity (the MCP endpoint)
    # is refused. The rule is the one the REST router applies.
    admin_writes_by_label: dict[str, Any] = {"toolset": toolset_admin_reason}

    # Rules about what a write may set, for the create and update descriptors (the agent reads them before it writes).
    write_notes_by_label: dict[str, str] = {
        "agent": AGENT_WRITE_NOTE,
        # The router probes an http / sse MCP endpoint on create only (``_toolset_on_pre_create``, skipped under ``?allow_unreachable``); a PUT
        # does not, and a tool never does: it runs inside an agent turn (ticket 01a16f1d item 9; pinned in tests/toolset/test_system_validators.py).
        "toolset": (
            "Unlike the REST create route (``POST /v1/toolsets``), this tool does not check that an http or sse MCP server is reachable "
            "before saving: a toolset whose server does not answer is stored, and the failure shows when its tools are listed or called."
        ),
        "artifact_storage_provider": ARTIFACT_DEFAULT_WRITE_NOTE,
        "collection": (
            "The ``system`` flag belongs to the platform: a create that sets it and an update that changes it return ``type=forbidden`` "
            "and nothing is stored. When you replace a row, send back the stored value; leaving the field out counts as ``false``. "
            f"A new collection's ``id`` may not start with ``{RESERVED_COLLECTION_ID_PREFIX}`` or be ``{SYSTEM_COLLECTION_ID}``: those ids are "
            "reserved for the platform, and the create returns ``type=validation-error`` naming ``id`` and stores nothing."
        ),
    }

    # What REST does in the collection router's on_pre_delete (ticket 01a1131f "F"): the documents, their content rows and the vector
    # namespace go before the row, through the same function, which also stops an in-flight backfill under the per-collection lock before
    # it drops. With no semantic-search registry in this toolset (search off) there is no vector side to drop.
    async def _collection_pre_delete(existing: Collection) -> Any:
        if existing.system:
            # Read-only through every path (REST's 403, the document tools' forbidden); it is regenerated from platform state, and the
            # cascade below would otherwise empty it.
            return _err(
                f"collection {existing.id!r} is system-owned and read-only; it is regenerated from platform state", error_type="forbidden",
            )
        await purge_collection(
            storage_provider, semantic_search_registry, collection=existing, indexing_jobs=indexing_jobs,
        )
        return None

    async def _artifact_provider_pre_delete(existing: ArtifactStorageProvider) -> None:
        await check_artifact_provider_delete(storage_provider, existing.id)

    pre_deletes_by_label: dict[str, Any] = {
        "artifact_storage_provider": _artifact_provider_pre_delete,
        "collection": _collection_pre_delete,
        "secret": _secret_pre_delete_capturing,
        "toolset": _toolset_pre_delete,
    }
    # A document inherits its collection's access (P3 Decision 6): get needs read on its collection, a write full, and the
    # lists only reach the collections the caller can read. The create/update/delete tools are replaced further down.
    from primer.toolset._collection_access import collection_for, readable_documents

    _collection_rows = storage_provider.get_storage(Collection)

    async def _document_row_guard(row: Document, ctx: ToolContext | None, write: bool) -> Any:
        level = AccessLevel.FULL if write else AccessLevel.READ
        _, denied = await collection_for(
            _collection_rows, person_for_tool(ctx), row.collection_id, level, what=f"Document {row.id!r}", dangling_ok=True)
        return denied

    async def _document_list_filter(ctx: ToolContext | None) -> Any:
        return await readable_documents(_collection_rows, person_for_tool(ctx))

    # A graph run (thread) inherits its graph's access, as the REST graph-run routes ask it: read to see a run, full to change or delete it.
    _graph_rows = storage_provider.get_storage(Graph)

    async def _graph_thread_row_guard(row: GraphThread, ctx: ToolContext | None, write: bool) -> Any:
        _, denied = await collection_for(
            _graph_rows, person_for_tool(ctx), row.graph_id, AccessLevel.FULL if write else AccessLevel.READ,
            what=f"Graph run {row.id!r}", dangling_ok=True,
        )
        return denied

    async def _graph_thread_list_filter(ctx: ToolContext | None) -> Any:
        return await readable_parent_filter(_graph_rows, Graph, person_for_tool(ctx), "graph_id")

    inherited_by_label: dict[str, Any] = {
        "document": (_document_row_guard, _document_list_filter),
        "graph_thread": (_graph_thread_row_guard, _graph_thread_list_filter),
    }
    for label, plural, cls, on_c, on_u, on_d, role, owned in crud_specs:
        pre_create, pre_update = pre_checks_by_label.get(label, (None, None))
        row_guard, list_filter = inherited_by_label.get(label, (None, None))
        tools = _crud_tools_for(
            entity_label=label,
            entity_label_plural=plural,
            model_cls=cls,
            storage_provider=storage_provider,
            on_create=on_c,
            on_update=on_u,
            on_delete=on_d,
            required_role=role,
            owned=owned,
            grantable=label in _GRANTABLE_LABELS,
            guards=guards_by_label.get(label),
            pre_create=pre_create,
            pre_update=pre_update,
            cache_note=cache_notes_by_label.get(label),
            durable_refresh=label in cache_notes_by_label,
            admin_when=admin_writes_by_label.get(label),
            admin_note=_ADMIN_WRITE_NOTES.get(label),
            delete_note=delete_notes_by_label.get(label),
            write_note=write_notes_by_label.get(label),
            pre_delete=pre_deletes_by_label.get(label),

            row_guard=row_guard,
            list_filter=list_filter,
        )
        if label == "secret":
            # The value is never a read payload (spec 2.1): the tool surface is
            # list/create/update/delete; the REST get and find stand on their
            # own as the generated route tools that serve the masked row.
            tools.pop("get_secret", None)
            tools.pop("find_secrets", None)
        registry.update(tools)
    # The agent and graph writes here ship a gate, seeded disabled like the crud tools they twin (audit G6-1), so their approval cards show what the crud
    # tools' cards show. Function-local: primer.toolset.crud builds on this package's modules.
    from primer.toolset.crud import apply_twin_previews

    apply_twin_previews(SYSTEM_TOOLSET_ID, registry)
    # The policy and toolset writes ship a seeded-disabled gate too (ticket 01a16a29): their cards name the row and, for a toolset, what kind it is.
    from primer.toolset.admin_gates import apply_admin_gate_previews

    apply_admin_gate_previews(SYSTEM_TOOLSET_ID, registry)

    # ---- SemanticSearchProvider explicit invalidation tool -----------
    class _InvalidateSSPArgs(BaseModel):
        """Force-expire the cached VectorStoreProvider for one SSP row."""

        id: str = Field(
            ...,
            min_length=1,
            description=(
                "Id of the SemanticSearchProvider row whose cached "
                "VectorStoreProvider instance should be evicted. The "
                "next call that needs the backend will re-resolve the "
                "row from storage and reconstruct the adapter."
            ),
        )

    async def _invalidate_ssp_handler(arguments: dict[str, Any]) -> ToolCallResult:
        try:
            args = _InvalidateSSPArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        if semantic_search_registry is not None:
            await semantic_search_registry.invalidate(args.id)
        return _ok({"invalidated": True, "id": args.id})

    registry["invalidate_semantic_search_provider"] = (
        make_tool(
            id="invalidate_semantic_search_provider",
            toolset_id=SYSTEM_TOOLSET_ID,
            args_schema=_InvalidateSSPArgs.model_json_schema(),
            required_role="admin",
        ),
        _invalidate_ssp_handler,
    )

    # ---- Workspace reply-binding tools -------------------------------
    class _SetReplyBindingArgs(BaseModel):
        workspace_id: str = Field(
            ..., min_length=1, description="Id of the Workspace to update."
        )
        channel_id: str = Field(
            ..., min_length=1, description="Id of the Channel to bind replies to."
        )
        anchor: str | None = Field(
            default=None,
            description=(
                "Optional thread in the channel (a Slack thread ts, a Discord "
                "thread id) that every post of the workspace's sessions goes "
                "into: questions, approvals, inform and final results. Omit it "
                "and each session opens its own thread (Slack, Discord) or "
                "posts into the room (Telegram, which ignores an anchor)."
            ),
        )

    _workspace_storage = storage_provider.get_storage(Workspace)
    _channel_storage = storage_provider.get_storage(Channel)

    async def _workspace_out_of_access(ctx: ToolContext | None, workspace_id: str) -> ToolCallResult | None:
        """The answer to a reply-binding call on a workspace the caller's person does not hold full on, else ``None`` (access-control P2 T6).

        Reply binding is a full-level act (access-control plan T6): a person with no level on the workspace gets the not-found of a workspace
        that does not exist, and a level below full gets forbidden, asked BEFORE the workspace and the channel are looked up, so an existing
        workspace and an unknown one answer alike, whatever the channel id.
        """
        level = await workspace_level(storage_provider, person_for_tool(ctx), workspace_id)
        if level is None:
            return _err(f"Workspace {workspace_id!r} does not exist", error_type="not-found")
        if LEVEL_RANK[level] < LEVEL_RANK[AccessLevel.FULL]:
            return _err(f"Workspace {workspace_id!r} needs full access", error_type="forbidden")
        return None

    async def _set_reply_binding_handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _SetReplyBindingArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        refusal = await _workspace_out_of_access(ctx, args.workspace_id)
        if refusal is not None:
            return refusal
        ws = await _workspace_storage.get(args.workspace_id)
        if ws is None:
            return _err(
                f"Workspace {args.workspace_id!r} does not exist",
                error_type="not-found",
            )
        # The binding reads the channel it names and uses its provider: a channel the caller holds no level on, or on a provider they may
        # not use, answers exactly like a missing one, in the missing-channel words (access spec 9; P4 Task 6).
        if await channel_for_binding(storage_provider, person_for_tool(ctx), args.channel_id) is None:
            return _err(
                f"Channel {args.channel_id!r} does not exist",
                error_type="not-found",
            )
        try:
            # The binding only (round 2 of #917): a whole-row write of the row as read put back a phase another writer had moved since.
            await write_workspace_fields(
                _workspace_storage, ws, {"reply_binding": WorkspaceChannelLink(channel_id=args.channel_id, anchor=args.anchor)},
            )
        except NotFoundError:
            return _err(f"Workspace {args.workspace_id!r} does not exist", error_type="not-found")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        return _ok(
            {
                "ok": True,
                "workspace_id": args.workspace_id,
                "channel_id": args.channel_id,
                "anchor": args.anchor,
            }
        )

    registry["set_reply_binding"] = (
        make_tool(
            id="set_reply_binding",
            toolset_id=SYSTEM_TOOLSET_ID,
            args_schema=_SetReplyBindingArgs.model_json_schema(),
            required_role="user",
        ),
        _set_reply_binding_handler,
    )

    class _ClearReplyBindingArgs(BaseModel):
        workspace_id: str = Field(
            ..., min_length=1, description="Id of the Workspace to update."
        )

    async def _clear_reply_binding_handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _ClearReplyBindingArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        refusal = await _workspace_out_of_access(ctx, args.workspace_id)
        if refusal is not None:
            return refusal
        ws = await _workspace_storage.get(args.workspace_id)
        if ws is None:
            return _err(
                f"Workspace {args.workspace_id!r} does not exist",
                error_type="not-found",
            )
        try:
            # The binding only (round 2 of #917): a whole-row write of the row as read put back a phase another writer had moved since.
            await write_workspace_fields(_workspace_storage, ws, {"reply_binding": None})
        except NotFoundError:
            return _err(f"Workspace {args.workspace_id!r} does not exist", error_type="not-found")
        except PrimerError as exc:
            return _err_from_primer(exc, error_type="storage-error")
        return _ok({"ok": True, "workspace_id": args.workspace_id})

    registry["clear_reply_binding"] = (
        make_tool(
            id="clear_reply_binding",
            toolset_id=SYSTEM_TOOLSET_ID,
            args_schema=_ClearReplyBindingArgs.model_json_schema(),
            required_role="user",
        ),
        _clear_reply_binding_handler,
    )

    # ---- Inbound channel-binding (Subscription) tools ----------------
    # A "binding" is a Subscription on a ``channel`` trigger: a normalized
    # event matcher -> platform action. These delegate to the same
    # primer.trigger.service mutation path the REST router uses, so the
    # toolset stays a thin wrapper.
    class _CreateChannelBindingArgs(BaseModel):
        trigger_id: str = Field(
            ..., min_length=1, description="Id of the channel trigger to bind to."
        )
        event_matcher: EventMatcher | None = Field(
            default=None,
            description=(
                "Predicate gating which channel events fire this binding "
                "(AND of present fields). Omit to match every event on the "
                "trigger."
            ),
        )
        config: SubscriptionConfig = Field(
            ...,
            description=(
                "Action discriminated union: agent_fresh_session / "
                "graph_fresh_session / session_append. A parked_session "
                "config answers a validation-error: those rows are only "
                "created via the subscribe_to_trigger yielding tool."
            ),
        )
        reply_target: ReplyTargetInput | None = Field(
            default=None,
            description=(
                "Where the session the binding starts or feeds posts its "
                "questions, approval requests, updates and answers: "
                "source_thread (the message's thread, else its room), "
                "source_room (its room; a new thread per session on Slack and "
                "Discord), none (nothing is posted) or {channel_id, anchor, "
                "quiet} (that channel and thread; Telegram ignores the "
                "anchor). Omit it for the default: a message in a thread or a "
                "DM is answered there, a room post through the workspace's "
                "reply binding. dm_sender is refused (validation-error)."
            ),
        )
        payload_template: str | None = None
        parallelism: Parallelism = "skip"
        description: str | None = Field(default=None, max_length=2000)
        enabled: bool = True

    def _binding_deps() -> ServiceDeps:
        return ServiceDeps(storage_provider=storage_provider)

    async def _create_channel_binding_handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _CreateChannelBindingArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        try:
            # The service create path is kind-agnostic, so the wrapper enforces the
            # documented precondition: a binding only makes sense on a channel
            # trigger, checked before anything is stored.
            # A binding is a subscription: read on the trigger to see it, full to add one (access P3, decision 3).
            trigger = await get_trigger(
                trigger_id=args.trigger_id, person=person_for_tool(ctx), deps=_binding_deps()
            )
            if trigger.config.kind != "channel":
                return _err(
                    "trigger_id: a channel binding needs a channel trigger, "
                    f"not a {trigger.config.kind} trigger",
                    error_type="validation-error",
                )
            # The channel the trigger fires from must be readable by the binder (access P3, decision 5).
            await require_channel_trigger_access(storage_provider, person_for_tool(ctx), trigger.config)
            sub = await create_subscription(
                trigger_id=args.trigger_id,
                config=args.config,
                event_matcher=args.event_matcher,
                reply_target=args.reply_target,
                payload_template=args.payload_template,
                parallelism=args.parallelism,
                description=args.description,
                enabled=args.enabled,
                # Same identity rule as trigger subscriptions: the explicit
                # run owns it, or the direct MCP actor when no run exists.
                # Delegated/unattributed calls still record no owner.
                owner=_caller(ctx),
                # The saving person's full target access is checked here
                # and the saved owner's access is checked again on fire.
                reach=caller_scope(ctx),
                person=person_for_tool(ctx),
                deps=_binding_deps(),
            )
        except TriggerNotFound as exc:
            return _err(str(exc), error_type="trigger_not_found")
        except EventMatcherPatternError as exc:
            return _err(str(exc), error_type="validation-error")
        except ParkedSessionOnlyFromYield as exc:
            # The service refuses a parked_session config on every public create
            # path (those rows are only created via the subscribe_to_trigger
            # yielding tool); answer it by name instead of letting it escape.
            return _err(f"config: {exc}", error_type="validation-error")
        except SubscriptionTargetNotFound as exc:
            return _err(str(exc), error_type="not-found")
        except ReplyTargetChannelNotFound as exc:
            # An explicit reply_target that names no channel: the same not-found as set_reply_binding (round 2 of #932, item 3).
            return _err(str(exc), error_type="not-found")
        except ReplyTargetAnchorInvalid as exc:
            return _err(str(exc), error_type="validation-error")
        except NotFoundError as exc:
            return _err(str(exc), error_type="not-found")
        except AccessDeniedError as exc:
            return _err(str(exc), error_type="forbidden")
        return _ok(sub)

    registry["create_channel_binding"] = (
        make_tool(
            id="create_channel_binding",
            toolset_id=SYSTEM_TOOLSET_ID,
            args_schema=_CreateChannelBindingArgs.model_json_schema(),
            required_role="user",
        ),
        _create_channel_binding_handler,
    )

    class _ListChannelBindingsArgs(BaseModel):
        trigger_id: str = Field(
            ..., min_length=1, description="Id of the channel trigger."
        )

    async def _list_channel_bindings_handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _ListChannelBindingsArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        deps = _binding_deps()
        # Read on the trigger (access P3, decision 3): a trigger the caller cannot read answers as an unknown one.
        try:
            await get_trigger(trigger_id=args.trigger_id, person=person_for_tool(ctx), deps=deps)
        except TriggerNotFound as exc:
            return _err(str(exc), error_type="trigger_not_found")
        # A binding targeting a workspace the caller cannot fully access is left out (ticket 01a16c22).
        items = await list_subscriptions(
            trigger_id=args.trigger_id, person=person_for_tool(ctx), reach=caller_scope(ctx), deps=deps,
        )
        # A non-manager sees only the owner's display and role (A-20), as trigger__list_subscriptions does.
        caller = _caller(ctx)
        return _ok([await view_for(s, caller, storage_provider) for s in items])

    registry["list_channel_bindings"] = (
        make_tool(
            id="list_channel_bindings",
            toolset_id=SYSTEM_TOOLSET_ID,
            args_schema=_ListChannelBindingsArgs.model_json_schema(),
            required_role="user",
        ),
        _list_channel_bindings_handler,
    )

    class _DeleteChannelBindingArgs(BaseModel):
        trigger_id: str = Field(
            ..., min_length=1, description="Id of the channel trigger."
        )
        subscription_id: str = Field(
            ..., min_length=1, description="Id of the binding (Subscription) to delete."
        )

    async def _delete_channel_binding_handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _DeleteChannelBindingArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        try:
            await delete_subscription(
                trigger_id=args.trigger_id,
                subscription_id=args.subscription_id,
                # Out of the caller's reach answers as an unknown binding and deletes nothing (ticket 01a16c22).
                reach=caller_scope(ctx),
                # Full on the trigger (access P3, decision 3).
                person=person_for_tool(ctx),
                deps=_binding_deps(),
            )
        except TriggerNotFound as exc:
            return _err(str(exc), error_type="trigger_not_found")
        except AccessDeniedError as exc:
            return _err(str(exc), error_type="forbidden")
        except SubscriptionNotFound as exc:
            return _err(str(exc), error_type="subscription_not_found")
        return _ok({"ok": True})

    registry["delete_channel_binding"] = (
        make_tool(
            id="delete_channel_binding",
            toolset_id=SYSTEM_TOOLSET_ID,
            args_schema=_DeleteChannelBindingArgs.model_json_schema(),
            required_role="user",
        ),
        _delete_channel_binding_handler,
    )

    # ---- Provider-specific fetch_models ------------------------------
    # LLM adapters intentionally have no list_models method: registered
    # models live in ModelProfile rows. Reuse the saved-provider REST probe,
    # which reads the unredacted stored config and queries the upstream
    # catalogue. Embedders and cross-encoders still own models on their rows
    # and list them through their adapters.
    async def _fetch_saved_llm_models(provider_id: str) -> dict[str, Any]:
        from primer.api.routers.providers import discover_saved_llm_models

        return await discover_saved_llm_models(
            provider_id=provider_id,
            providers=storage_provider.get_storage(LLMProvider),
            registry=provider_registry,
        )

    name, entry = _fetch_models_tool(
        label="llm_provider",
        pretty="LLM",
        registry=provider_registry,
        fetch_models=_fetch_saved_llm_models,
        registered_models="model-profile rows registered for the provider",
    )
    registry[name] = entry
    for label, pretty, method in (
        ("embedding_provider", "embedding", "get_embedder"),
        ("cross_encoder_provider", "cross-encoder", "get_cross_encoder"),
    ):
        name, entry = _fetch_models_tool(
            label=label, pretty=pretty, registry=provider_registry, fetch_method=method
        )
        registry[name] = entry

    # ---- Provider probes: check a provider's models before it exists ---
    # They read no storage and no registry (nothing is stored), so they carry no per-build dependency.
    # The draft configs' ${secret:NAME} references resolve as the call's acting person (spec 2.4), with the process's secret provider.
    registry.update(probe_tools(secret_provider=secret_provider))
    registry.update(artifact_store_tools(storage_provider=storage_provider))
    # Sharing (access control, Phase 1): the twins of GET / PUT /v1/{plural}/{id}/access and GET /v1/users/lookup.
    registry.update(access_tools(storage_provider=storage_provider))
    # The canvas settings (pivot P5): the tool twins of GET / PUT /v1/canvas_settings, admin-only. Not in the canvas toolset, which keeps the
    # design's three tools.
    registry.update(canvas_settings_tools(storage_provider))

    # ---- Toolset extras ---------------------------------------------
    # call_tool's meta-dispatch path enforces the same approval gate the
    # agent loop applies; without a resolver a gated tool invoked via
    # system__call_tool would run unguarded. Callers with an app-level
    # ApprovalResolver MUST pass it in (01a06610): the operator-facing
    # /tool_approval_policies/invalidate endpoint clears only that
    # instance, so a private one here would keep serving stale verdicts
    # for its full cache TTL after an explicit invalidate.
    if approval_resolver is None:
        approval_resolver = ApprovalResolver(
            storage=storage_provider.get_storage(ToolApprovalPolicy),
        )
    name, entry = _list_toolset_tools_tool(provider_registry)
    registry[name] = entry
    name, entry = _toolset_auth_status_tool(
        storage_provider=storage_provider,
        oauth=mcp_oauth,
        built_in_ids=RESERVED_TOOLSET_IDS,
    )
    registry[name] = entry
    name, entry = _call_tool_tool(provider_registry, approval_resolver)
    registry[name] = entry
    # describe_tool reports the LIVE gate, so it reads the same resolver the meta-dispatch gate does (one cache, one /invalidate).
    name, entry = _describe_tool_tool(provider_registry, approval_resolver)
    registry[name] = entry
    # search_tools ranks the whole catalogue for a query (the discovery first step the seeded prompts name):
    # it reads the same catalogue describe_tool reads, so no second provider path.
    name, entry = _search_tools_tool(provider_registry)
    registry[name] = entry
    # wiki_read and wiki_search read and search the platform wiki (the system
    # collection, task 11): user-role and non-pausing, part of the core kit
    # (primer/toolset/core_kit.py).
    name, entry = _wiki_read_tool(storage_provider)
    registry[name] = entry
    name, entry = _wiki_search_tool(provider_registry)
    registry[name] = entry

    # ---- Collection / Document extras --------------------------------
    registry.update(
        _collection_extras(
            storage_provider=storage_provider,
            provider_registry=provider_registry,
            semantic_search_registry=semantic_search_registry,
            secret_provider=secret_provider,
        )
    )
    # Registered AFTER the generic CRUD loop on purpose: the document create/update/delete tools in here REPLACE the generic
    # row-level ones of the same ids (see ``_document_write_tools``).
    registry.update(
        _document_extras(
            service_factory=_document_service_factory(
                storage_provider=storage_provider,
                provider_registry=provider_registry,
                semantic_search_registry=semantic_search_registry,
            ),
            storage_provider=storage_provider,
            tree_factory=_document_tree_factory(
                storage_provider=storage_provider,
                provider_registry=provider_registry,
                semantic_search_registry=semantic_search_registry,
            ),
        )
    )
    # The deployment's web search and web fetch choice: the tool twins of GET / PUT /v1/web_search_active_config and
    # /v1/web_fetch_active_config. A set runs the PUT route's check and write; it leaves the services' cache to its 5 s TTL.
    registry.update(web_active_config_tools(storage_provider=storage_provider))
    # The egress allowlist setting (the stored half of the guard's allowlist, beside the env
    # baseline): the tool twins of GET / PUT /v1/egress_policy. A set runs the PUT route's check
    # and write; it leaves the guard's process-wide state to every process's 5 s refresh.
    registry.update(egress_policy_tools(storage_provider=storage_provider))
    # The profiles an agent may name, for a caller below admin: the tool twin of GET /v1/model_profiles/choices (audit G3-02). The
    # generic model_profile CRUD tools above stay admin-only.
    registry.update(model_profile_choices_tools(storage_provider=storage_provider))

    # ---- Dynamic invocation: invoke_agent ----------------------------
    class _InvokeAgentArgs(BaseModel):
        agent_id: str = Field(..., min_length=1, description="Agent to run.")
        prompt: str = Field(
            ..., min_length=1, description="Input for the subagent."
        )

    async def _workspace_instructions_of(ctx: ToolContext | None) -> str | None:
        """The agents.md of the workspace the calling run is in, for the subagent it starts.

        ``None`` outside a workspace (a chat, a call with no context), when the toolset was built without a
        workspace registry, or when the lookup fails: the subagent then runs without the file rather than not at all.
        The workspace is the calling run's own (``ctx.workspace_id``); a tool argument never names one.
        """
        workspace_id = getattr(ctx, "workspace_id", None)
        if workspace_id is None or workspace_registry is None:
            return None
        try:
            workspace = await workspace_registry.get_workspace(workspace_id)
        except Exception as exc:  # noqa: BLE001 - a lookup that fails must not stop the subagent
            logger.warning(
                "invoke_agent: workspace %s could not be resolved for its instructions; "
                "the subagent runs without them: %s",
                workspace_id, exc,
            )
            return None
        return await load_workspace_instructions(workspace)

    async def _invoke_agent_handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _InvokeAgentArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        # The calling run's person must be able to read the agent (read = see it, run it): unreadable answers like missing.
        sub_agent = await storage_provider.get_storage(Agent).get(args.agent_id)
        if sub_agent is None or level_of(person_for_tool(ctx), sub_agent.access) is None:
            return _err(f"agent {args.agent_id!r} does not exist", error_type="not-found")
        try:
            with invocation_depth_guard():
                workspace_instructions = await _workspace_instructions_of(ctx)
                text = await run_subagent(
                    agent_id=args.agent_id,
                    prompt=args.prompt,
                    storage_provider=storage_provider,
                    provider_registry=provider_registry,
                    approval_resolver=approval_resolver,
                    session_id=getattr(ctx, "session_id", None),
                    workspace_id=getattr(ctx, "workspace_id", None),
                    chat_id=getattr(ctx, "chat_id", None),
                    invoke_tool_call_id=getattr(ctx, "tool_call_id", None),
                    # No ctx (the MCP endpoint hands handlers none) means no
                    # known caller: the subagent ranks as an ordinary user.
                    # Left None, run_subagent's builder would fall back to the
                    # system principal, which clears every admin floor for a
                    # role=user MCP caller (security review A-20).
                    identity=(
                        getattr(ctx, "initiated_by", None)
                        or PrincipalRef.unattributed()
                    ),
                    turn_no=getattr(ctx, "turn_no", None),
                    workspace_instructions=workspace_instructions,
                )
        except InvocationDepthExceeded as exc:
            return _err(
                f"invocation depth exceeded: {exc}", error_type="bad-request"
            )
        except ValueError as exc:
            return _err(str(exc), error_type="bad-request")
        except ProfileUnusable as exc:
            # The model profile of the sub-agent is not usable by the person this run acts as: the call fails, not the parent session.
            return _err(exc.message, error_type="forbidden")
        except ToolTurnCapReached as exc:
            # 01a1095e: the subagent stopped at its own max_tool_turns. Its last text is not a result: the call is an
            # error, and the text it had so far travels in the body for the parent model to use or discard.
            return ToolCallResult(output=json.dumps(exc.result_body()), is_error=True)
        except TurnWallClockReached as exc:
            # The subagent stopped at its own max_turn_seconds between rounds: same rule as the tool-turn cap
            # above (the call is an error, the text so far travels in the body).
            return ToolCallResult(output=json.dumps(exc.result_body()), is_error=True)
        except TurnStreamFailure as exc:
            # 01a070d6: without this, a subagent whose LLM connection
            # failed returned "" as if it had legitimately said nothing -
            # the parent agent saw a SUCCESSFUL tool result with no signal
            # anywhere that the subagent's LLM call actually failed.
            return _err(
                f"subagent {args.agent_id!r} LLM stream failed: "
                f"{redact_credentials(exc.error.message)}",
                error_type="provider-error",
            )
        return _ok({"output": text})

    registry["invoke_agent"] = (
        make_tool(
            id="invoke_agent",
            toolset_id=toolset_id,
            args_schema=_InvokeAgentArgs.model_json_schema(),
            required_role="user",
        ),
        _invoke_agent_handler,
    )

    # ---- Dynamic invocation: switch_to_agent (chat-only handoff) -----
    class _SwitchToAgentArgs(BaseModel):
        agent_id: str = Field(
            ..., min_length=1, description="Agent to hand off to."
        )
        prompt: str = Field(
            ..., min_length=1, description="Handoff instruction for the new agent."
        )

    async def _switch_to_agent_handler(
        arguments: dict[str, Any], *, ctx: ToolContext,
    ) -> ToolCallResult:
        """Hand the conversation to another agent.

        Kept as the agent-facing name for this capability, delegating to
        the session binding switch. It used to be chat-only and to yield
        into the chat dispatch loop; with chats gone that loop no longer
        exists, so the yield would have parked a session nobody resumes.
        The behaviour it named is unchanged: the rest of THIS
        conversation runs under the new agent, from the next turn.
        """
        try:
            args = _SwitchToAgentArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        return await _switch_binding_handler(
            {
                "kind": "agent",
                "agent_id": args.agent_id,
                "reason": args.prompt,
            },
            ctx=ctx,
        )

    registry["switch_to_agent"] = (
        make_tool(
            id="switch_to_agent",
            toolset_id=toolset_id,
            args_schema=_SwitchToAgentArgs.model_json_schema(),
            yields=False,
            # must be explicit: tests/mcp/test_required_role_completeness.py.
            # It became exposable when the port dropped the chat-era yield,
            # so it needs the same role its switch_binding twin declares.
            required_role="user",
        ),
        _switch_to_agent_handler,
    )

    # ---- switch_binding (session hand-off; never yields) -------------
    class _SwitchBindingArgs(BaseModel):
        kind: Literal["agent", "graph"] = Field(
            ..., description="Whether to hand off to an agent or a graph."
        )
        agent_id: str | None = Field(
            default=None, description="Agent to hand off to (kind='agent')."
        )
        graph_id: str | None = Field(
            default=None, description="Graph to hand off to (kind='graph')."
        )
        profile_id: str | None = Field(
            default=None,
            description="Optional model profile to apply with the switch.",
        )
        reason: str | None = Field(
            default=None,
            description="Why the hand-off is happening, for the transcript.",
        )

    async def _switch_binding_handler(
        arguments: dict[str, Any], *, ctx: ToolContext,
    ) -> ToolCallResult:
        try:
            args = _SwitchBindingArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        if ctx.session_id is None:
            return _err(
                "switch_binding is only available in workspace sessions",
                error_type="bad-request",
            )
        if args.kind == "agent" and not args.agent_id:
            return _err("kind 'agent' requires agent_id",
                        error_type="bad-request")
        if args.kind == "graph" and not args.graph_id:
            return _err("kind 'graph' requires graph_id",
                        error_type="bad-request")

        # Verified before the request is stored: a queued switch to a
        # target that does not exist would fail at the checkpoint, long
        # after the agent that asked for it could react.
        # The calling run's person must be able to read the target (read = see it, run it): unreadable answers like missing.
        switcher = person_for_tool(ctx)
        if args.kind == "graph":
            target = await storage_provider.get_storage(Graph).get(args.graph_id)
            if target is None or level_of(switcher, target.access) is None:
                return _err(f"graph {args.graph_id!r} does not exist",
                            error_type="not-found")
        else:
            target = await storage_provider.get_storage(Agent).get(args.agent_id)
            if target is None or level_of(switcher, target.access) is None:
                return _err(f"agent {args.agent_id!r} does not exist",
                            error_type="not-found")

        # The profile the switch would apply is checked here too, before the
        # request is stored: a queued switch to a profile the person cannot
        # use would fail at the checkpoint, long after the agent that asked
        # for it could react. The REST switch route runs this same gate, and
        # an unknown and an unusable profile answer the same missing-row
        # not-found, so existence is never leaked.
        if args.profile_id is not None:
            from primer.model_profile.resolver import require_named_profile
            try:
                await require_named_profile(storage_provider, switcher, args.profile_id)
            except NotFoundError as exc:
                return _err_from_primer(exc, error_type="not-found")

        sessions = storage_provider.get_storage(WorkspaceSession)
        # As the REST twin (AG-M13): the queued switch ALONE, under the lifecycle lock, fenced on the turn_status and last_seq
        # read inside it. A whole-row write from this mid-turn read erased a Stop, a Cancel or a seq a steer reserved in between.
        async with session_lifecycle_lock().acquire(ctx.session_id):
            row = await sessions.get(ctx.session_id)
            if row is None:
                return _err(f"session {ctx.session_id!r} does not exist",
                            error_type="not-found")
            written = await sessions.patch_if(
                ctx.session_id,
                {"pending_binding_switch": {
                    "kind": args.kind,
                    "agent_id": args.agent_id,
                    "graph_id": args.graph_id,
                    "profile_id": args.profile_id,
                    "actor": "agent",
                    "reason": args.reason,
                }},
                where={"turn_status": [row.turn_status], "last_seq": [row.last_seq]},
            )
        if written is None:
            return _err(
                f"session {ctx.session_id!r} changed while the switch was being queued; nothing was changed, retry",
                error_type="conflict",
            )
        target = args.graph_id if args.kind == "graph" else args.agent_id
        return ToolCallResult(
            output=(
                f"binding switch to {target!r} queued; applies at the end "
                "of this turn"
            ),
            is_error=False,
        )

    registry["switch_binding"] = (
        make_tool(
            id="switch_binding",
            toolset_id=toolset_id,
            args_schema=_SwitchBindingArgs.model_json_schema(),
            yields=False,
            # must be explicit: tests/mcp/test_required_role_completeness.py
            required_role="user",
        ),
        _switch_binding_handler,
    )

    # ---- ask_user (yielding; available everywhere) -------------------
    registry["ask_user"] = (
        make_tool(
            id="ask_user",
            toolset_id=toolset_id,
            args_schema=_AskUserArgs.model_json_schema(),
            yields=True,
            # Declared, not the fail-closed admin default: the tool manager's RBAC floor refused it to every user-role run (pivot P1).
            required_role="user",
        ),
        _ask_user_handler,
    )

    # ---- wait_for_event (yielding; parks on the platform event log) --
    from primer.toolset.events_wait import (
        _WaitForEventArgs,
        make_wait_for_event_handler,
    )

    registry["wait_for_event"] = (
        make_tool(
            id="wait_for_event",
            toolset_id=toolset_id,
            args_schema=_WaitForEventArgs.model_json_schema(),
            yields=True,
            requires_workspace=True,
            # Declared, not the fail-closed admin default (pivot P1). A run whose principal is not an admin waits only on the kinds
            # GET /v1/events shows a non-admin: the handler applies the feed's own rule (primer.events.visibility).
            required_role="user",
        ),
        make_wait_for_event_handler(storage_provider),
    )

    # ---- reset_prime_instructions (admin; prime's shipped agents.md) --
    # The tool twin of POST /v1/setup/reset_prime_instructions (pivot P2 task 10). Wired only with the workspace layer,
    # but NOT workspace-only: an admin calls it over MCP (no calling session) as well as from a session in prime.
    if workspace_registry is not None:
        registry["reset_prime_instructions"] = (
            make_tool(
                id="reset_prime_instructions",
                toolset_id=toolset_id,
                args_schema=_ResetPrimeInstructionsArgs.model_json_schema(),
                yields=False,
                required_role="admin",
                # Workspace.write_file: a local workspace writes in a thread under its scope lock, so a cancel would release the
                # lock while the write still runs (as for workspaces::write_workspace_file).
                interruptible=False,
            ),
            _make_reset_prime_instructions_handler(
                storage_provider=storage_provider,
                workspace_registry=workspace_registry,
            ),
        )

    # ---- session waits (non-blocking waits, Task 5) -------------------
    # The tool twins of the waits routes (GET /v1/sessions/{id}/waits, POST
    # /v1/sessions/{id}/waits/{wait_id}/cancel): the same rule (full on the
    # session's workspace, the yields cancel gate), the same answers (a
    # not-owned or unknown wait is not-found, a non-waiting wait is a
    # conflict). cancel_wait takes no session argument: it acts on the
    # calling session's waits only, as the route's URL scopes it.
    class _ListWaitsArgs(BaseModel):
        session_id: str | None = Field(
            default=None,
            min_length=1,
            description=(
                "The session whose waits to list; defaults to the calling "
                "session."
            ),
        )

    class _CancelWaitArgs(BaseModel):
        wait_id: str = Field(
            ..., min_length=1, description="The wait's id (list_waits shows them)."
        )
        reason: str | None = Field(
            default=None,
            max_length=1024,
            description=(
                "Why the wait is stopped; carried to the wait's record as its "
                "end note."
            ),
        )

    async def _list_waits_handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _ListWaitsArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        session_id = args.session_id or (ctx.session_id if ctx is not None else None)
        if not session_id:
            return _err(
                "list_waits needs a session: pass session_id or call it from a session",
                error_type="bad-request",
            )
        try:
            # The same gate as the route (the yields cancel rule, P2 Task 3).
            await require_session(storage_provider, person_for_tool(ctx), session_id, AccessLevel.FULL)
        except NotFoundError as exc:
            return _err(str(exc), error_type="not-found")
        except AccessDeniedError as exc:
            return _err(str(exc), error_type="forbidden")
        waits = await list_waits(storage_provider, session_id=session_id)
        return _ok({"items": [wait.model_dump(mode="json") for wait in waits]})

    async def _cancel_wait_handler(
        arguments: dict[str, Any], *, ctx: ToolContext | None = None,
    ) -> ToolCallResult:
        try:
            args = _CancelWaitArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        if ctx is None or ctx.session_id is None:
            return _err(
                "cancel_wait is only available in workspace sessions",
                error_type="bad-request",
            )
        try:
            await require_session(storage_provider, person_for_tool(ctx), ctx.session_id, AccessLevel.FULL)
        except NotFoundError as exc:
            return _err(str(exc), error_type="not-found")
        except AccessDeniedError as exc:
            return _err(str(exc), error_type="forbidden")
        try:
            wait = await cancel_wait(
                storage_provider, session_id=ctx.session_id, wait_id=args.wait_id,
                reason=args.reason,
            )
        except NotFoundError as exc:
            return _err(str(exc), error_type="not-found")
        except ConflictError as exc:
            return _err(str(exc), error_type="conflict")
        return _ok(wait.model_dump(mode="json"))

    registry["list_waits"] = (
        make_tool(
            id="list_waits",
            toolset_id=toolset_id,
            args_schema=_ListWaitsArgs.model_json_schema(),
            required_role="user",
            read_only=True,
        ),
        _list_waits_handler,
    )
    registry["cancel_wait"] = (
        make_tool(
            id="cancel_wait",
            toolset_id=toolset_id,
            args_schema=_CancelWaitArgs.model_json_schema(),
            required_role="user",
        ),
        _cancel_wait_handler,
    )

    logger.info(
        "system toolset assembled with %d tools (id=%s)",
        len(registry),
        toolset_id,
    )


    provider = InternalToolsetProvider(toolset_id=toolset_id, registry=registry)
    # The resolver the call_tool/invoke_agent closures captured -- exposed
    # so wiring can be asserted (app.state.approval_resolver must be this
    # same object for the /invalidate endpoint to reach meta-dispatch).
    provider.approval_resolver = approval_resolver
    return provider


# Register the ask_user yielding-tool resume hook at import time. The
# worker's resume path looks up hooks by the BARE tool name from this
# central registry - the bare name is unchanged by the move from misc
# to system, so the key stays "ask_user".
from primer.worker.yield_resume_registry import register_resume_hook  # noqa: E402

register_resume_hook("ask_user", ask_user_resume)


__all__ = ["SYSTEM_TOOLSET_ID", "build_system_toolset"]
