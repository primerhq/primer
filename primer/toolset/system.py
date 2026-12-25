"""Built-in ``system`` toolset: the whole REST surface as agent tools.

Immutable, and its reserved id ``system`` skips the ``Toolset`` row lookup in ``ProviderRegistry``.
``build_system_toolset`` wires the ``_system_*`` modules; what was once imported from here is still re-exported.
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
        # The tool writes into prime, so the caller's person needs full on the default workspace, checked before
        # anything is resolved or written (a call with no session is checked as the token's user).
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
    """Construct the immutable ``_system`` toolset; mutations drop the registries' cached
    adapters as the REST routers do.

    ``approval_resolver`` is the app's own, so ``/invalidate`` reaches the meta-dispatch gate (``None`` builds a private
    one). ``artifact_storage_registry.invalidate`` publishes on the invalidation bus, so every process drops the cached
    store. ``web_registries`` is a getter (those registries are built after this toolset); ``mcp_oauth`` forgets a
    toolset's sign-in on a URL or OAuth change and on delete. ``None`` (standalone builders) leaves that part alone.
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
        # The shared OAuth sign-in is forgotten BEFORE the row goes, so a toolset recreated under this id is never
        # signed in on it. A forget that fails is reported and the toolset stays.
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
        # A policy change stales the gate's cached verdicts in every process; ``approval_resolver`` is set below.
        await approval_resolver.invalidate_everywhere()

    async def _inv_mp(eid: str) -> None:
        # The profile's cached AggregatedLLM is dropped (a no-op if never cached), so the next
        # resolve reads the new members.
        await provider_registry.invalidate_aggregated_llm(eid)

    # Guards the REST routers carry. Imported here: the registries import toolsets, so a module-level import is a cycle.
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
            validate=ssp_save_violation,        # the HNSW settings pgvector refuses
        ),
        "artifact_storage_provider": CrudGuards(
            kind="artifact_storage_provider", reserved_delete_ids=frozenset({DEFAULT_ARTIFACT_PROVIDER_ID}),
        ),
        "channel_provider": CrudGuards(
            kind="channel_provider", references=(ToolReference("channel", Channel, "provider_id"),),
        ),
    }

    # Pre-write checks shared with the REST routers: after the guards, before the write, refused as a typed tool error.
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
            # A credential field may only name a secret the saver can use (the REST create door checks the same).
            await check_secret_references(entity, person=person, provider=secret_provider)
            # A reference entering the row records the saver as accountable.
            entity.secret_referrer = secret_referrer_after_write(entity, None, person.user_id)

    async def _toolset_pre_update(entity: Toolset, existing: Toolset, *, person: Any = None) -> None:
        check_toolset_on_update(entity, existing)
        if person is not None:
            await check_mcp_url_resolves_public(entity, person)
            # The served masks are already restored, so this and the referrer stamp judge the value that will be stored.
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
        # Checked as the REST door does, though the row has no SecretStr field today (credentials are
        # on the ChannelProvider).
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

    # A secret write drops the cached build of every row that names it. The pre-write checks record the names (a rename
    # keeps both; on delete the row is gone before the post-write hook runs) for the post-write hooks, as REST does.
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
        # The update handler has already restored the served masks, so this judges the restored value.
        check_channel_provider_secrets(entity)
        # Judged on the restored value; the referrer stamp diffs it against the stored row.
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
        # The platform arms the schedule pointer from the source and drops a client-set source state,
        # as the REST create does.
        arm_collection_next_fire(entity)
        strip_source_state(entity)

    _collection_pre_create.takes_person = True  # type: ignore[attr-defined]

    async def _collection_pre_update(entity: Collection, existing: Collection) -> None:
        check_collection_system_flag(entity, existing)
        check_wiki_layout_reserved(entity)
        check_collection_search_unchanged(entity, existing)
        # Re-arm the pointer when the refresh period is set or changes, null it when the schedule or source goes,
        # else keep it (a whole-row update that omits it must not null it). The stored source state is kept too,
        # as the REST update does.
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
        # The reserved default must name a kind the factory can build. The location is prepared last, so a refused write
        # prepares nothing (both as in the REST route).
        check_artifact_provider_write(entity)
        if person is not None:
            # A credential may only name a secret the saver can use, checked before the location is prepared.
            await check_secret_references(entity, person=person, provider=secret_provider)
            entity.secret_referrer = secret_referrer_after_write(entity, None, person.user_id)
        await prepare_artifact_provider(entity)

    async def _artifact_provider_pre_update(entity: ArtifactStorageProvider, existing: ArtifactStorageProvider, *, person: Any = None) -> None:
        check_artifact_provider_write(entity)
        if person is not None:
            # On the restored value, before the write moves any store that holds artifacts.
            await check_secret_references(entity, person=person, provider=secret_provider)
            entity.secret_referrer = secret_referrer_after_write(entity, existing, person.user_id)
        await check_artifact_provider_update(storage_provider, entity, existing)
        await prepare_artifact_provider(entity, existing)

    _artifact_provider_pre_create.takes_person = True  # type: ignore[attr-defined]
    _artifact_provider_pre_update.takes_person = True  # type: ignore[attr-defined]

    # The other provider-config rows: a credential field may only name a secret the saver can use. Update hooks run
    # after the masks are restored; the referrer stamp records who put a reference in the row.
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
        # References are looked up before the write, as the REST route does, with the pair the ``crud`` toolset uses; a
        # scoped tool id its toolset does not list is refused.
        "agent": agent_pre_checks(storage_provider, provider_registry),
        "tool_approval_policy": (_policy_pre_create, _policy_pre_update),
        "toolset": (_toolset_pre_create, _toolset_pre_update),
        "model_profile": (_profile_pre_create, _profile_pre_update),
        "llm_provider": (_llm_provider_pre_create, _llm_provider_pre_update),
        "embedding_provider": (_embedding_provider_pre_create, _embedding_provider_pre_update),
        "cross_encoder_provider": (_cross_encoder_pre_create, _cross_encoder_pre_update),
        "channel": (_channel_pre_create, _channel_pre_update),
        "channel_provider": (_channel_provider_pre_create, _channel_provider_pre_update),
        "artifact_storage_provider": (_artifact_provider_pre_create, _artifact_provider_pre_update),
        "secret": (_secret_pre_create, _secret_pre_update_capturing),
    }

    # required_role: provider config rows and tool-approval policies -> admin; user-facing entities (agents, graphs,
    # collections, documents, threads, toolsets, channels) -> user. ``owned`` (last element) turns on the access checks
    # of the REST owned routers. Grantable rows are created private, edits keep the grant, and only admins share them.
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
        # A secret's value is write-only: list/create/update/delete here; get and find are the
        # REST route tools (masked).
        ("secret", "secrets", Secret, None, _secret_updated, _secret_deleted, "user", True),
    ]
    channel_refresh_note = (
        "The API process that owns inbound reconciles listeners from the saved channel and provider configuration. "
        "A successful write confirms the stored row; a platform connection may still be starting or retrying."
    )
    cache_notes_by_label = dict.fromkeys(("channel", "channel_provider"), channel_refresh_note)
    # What a delete does, read by the agent before it acts (the tool still deletes). Do not write "restart" here:
    # test_system_cache_caveats uses that word to prove delete_agent has no warm-adapter caveat.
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
    # Writes that need an admin CALLER though the static role is lower: a stdio MCP or python toolset runs code on the
    # server host, and repointing a toolset while sending masked secrets back would carry them to the new endpoint. The
    # handler checks the run's identity (no identity, as on the MCP endpoint, is refused); REST applies the same rule.
    admin_writes_by_label: dict[str, Any] = {"toolset": toolset_admin_reason}

    # Rules about what a write may set, for the create and update descriptors (the agent reads them before it writes).
    write_notes_by_label: dict[str, str] = {
        "agent": AGENT_WRITE_NOTE,
        # REST probes an http / sse endpoint on create only; a tool never does, it runs inside an
        # agent turn (pinned by test).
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

    # As REST's collection pre-delete: documents, content and the vector namespace go before the row, via the same
    # function (it stops an in-flight backfill first). With search off there is no vector side.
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
    # A document inherits its collection's access: read to get or list, full to write. The write
    # tools are replaced below.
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
            # get and find are the REST route tools, which serve the masked row.
            tools.pop("get_secret", None)
            tools.pop("find_secrets", None)
        registry.update(tools)
    # The agent and graph writes ship seeded-disabled gates like their crud twins, so both show the same approval card.
    # Function-local: primer.toolset.crud builds on this package's modules.
    from primer.toolset.crud import apply_twin_previews

    apply_twin_previews(SYSTEM_TOOLSET_ID, registry)
    # The policy and toolset writes ship a seeded-disabled gate too.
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
        """The refusal when the caller's person lacks full access on the workspace, else ``None``.

        Asked before the workspace and channel are looked up, so a hidden and an unknown workspace answer alike
        (not-found); a level below full gets forbidden.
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
        # A channel the caller holds no level on, or whose provider they may not use, answers
        # exactly like a missing one.
        if await channel_for_binding(storage_provider, person_for_tool(ctx), args.channel_id) is None:
            return _err(
                f"Channel {args.channel_id!r} does not exist",
                error_type="not-found",
            )
        try:
            # Write the binding only: a whole-row write from this read would undo a phase another writer moved.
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
            # Write the binding only: a whole-row write from this read would undo a phase another writer moved.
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

    # A channel binding is a Subscription on a ``channel`` trigger; these go through
    # primer.trigger.service, as REST does.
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
            # The service create is kind-agnostic, so check here, before anything is stored, that the trigger is a
            # channel trigger. Read on a trigger sees its bindings; full adds one.
            trigger = await get_trigger(
                trigger_id=args.trigger_id, person=person_for_tool(ctx), deps=_binding_deps()
            )
            if trigger.config.kind != "channel":
                return _err(
                    "trigger_id: a channel binding needs a channel trigger, "
                    f"not a {trigger.config.kind} trigger",
                    error_type="validation-error",
                )
            # The channel the trigger fires from must be readable by the binder.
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
                # As for trigger subscriptions: the run owns it, else the direct MCP actor;
                # delegated calls record no owner.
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
            # parked_session rows are only created by subscribe_to_trigger; answer that refusal by name.
            return _err(f"config: {exc}", error_type="validation-error")
        except SubscriptionTargetNotFound as exc:
            return _err(str(exc), error_type="not-found")
        except ReplyTargetChannelNotFound as exc:
            # An explicit reply_target that names no channel: the same not-found as set_reply_binding.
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
        # Read on the trigger: a trigger the caller cannot read answers as an unknown one.
        try:
            await get_trigger(trigger_id=args.trigger_id, person=person_for_tool(ctx), deps=deps)
        except TriggerNotFound as exc:
            return _err(str(exc), error_type="trigger_not_found")
        # Bindings targeting a workspace the caller cannot fully access are left out.
        items = await list_subscriptions(
            trigger_id=args.trigger_id, person=person_for_tool(ctx), reach=caller_scope(ctx), deps=deps,
        )
        # A non-manager sees only the owner's display and role, as trigger__list_subscriptions does.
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
                # Out of the caller's reach answers as an unknown binding and deletes nothing.
                reach=caller_scope(ctx),
                # Full on the trigger.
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

    # LLM adapters have no list_models (models live in ModelProfile rows): the saved-provider REST probe reads the
    # stored config and queries upstream. Embedders and cross-encoders list theirs through their adapters.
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

    # Probes store nothing; the draft configs' ${secret:NAME} references resolve as the acting person.
    registry.update(probe_tools(secret_provider=secret_provider))
    registry.update(artifact_store_tools(storage_provider=storage_provider))
    # Sharing: the twins of GET / PUT /v1/{plural}/{id}/access and GET /v1/users/lookup.
    registry.update(access_tools(storage_provider=storage_provider))
    # Twins of GET / PUT /v1/canvas_settings (admin), not in the canvas toolset, which keeps its three tools.
    registry.update(canvas_settings_tools(storage_provider))

    # call_tool applies the agent loop's approval gate, so a resolver is always built. Callers with an app-level
    # one MUST pass it: /tool_approval_policies/invalidate clears only that instance, so a private one keeps
    # stale verdicts for its TTL.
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
    # wiki_read and wiki_search read the system collection; user-role, non-pausing, part of the core kit.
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
    # Web search / web fetch choice: twins of the active-config GET / PUT routes; a set leaves the services' 5 s cache.
    registry.update(web_active_config_tools(storage_provider=storage_provider))
    # Egress allowlist (the stored half, beside the env baseline): twins of GET / PUT /v1/egress_policy; each
    # process refreshes within 5 s.
    registry.update(egress_policy_tools(storage_provider=storage_provider))
    # Profiles a caller below admin may name (twin of GET /v1/model_profiles/choices); the CRUD
    # tools above stay admin-only.
    registry.update(model_profile_choices_tools(storage_provider=storage_provider))

    # ---- Dynamic invocation: invoke_agent ----------------------------
    class _InvokeAgentArgs(BaseModel):
        agent_id: str = Field(..., min_length=1, description="Agent to run.")
        prompt: str = Field(
            ..., min_length=1, description="Input for the subagent."
        )

    async def _workspace_instructions_of(ctx: ToolContext | None) -> str | None:
        """The calling run's workspace ``agents.md`` for the subagent it starts (a tool argument
        never names a workspace).

        ``None`` outside a workspace, without a workspace registry, or when the lookup fails: the
        subagent then runs without it.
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
                    # No ctx (the MCP endpoint) means an unknown caller, ranked as an ordinary user: left None,
                    # run_subagent would use the system principal, which clears every admin floor.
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
            # A subagent stopped at its max_tool_turns: its last text is not a result, so error,
            # with the text in the body.
            return ToolCallResult(output=json.dumps(exc.result_body()), is_error=True)
        except TurnWallClockReached as exc:
            # The subagent stopped at its own max_turn_seconds between rounds: same rule as the tool-turn cap
            # above (the call is an error, the text so far travels in the body).
            return ToolCallResult(output=json.dumps(exc.result_body()), is_error=True)
        except TurnStreamFailure as exc:
            # A failed LLM stream must be an error: returning "" reads to the parent as a successful empty answer.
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
        """Hand the conversation to another agent: the agent-facing name for a session binding
        switch, from the next turn.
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
            # Explicit, as for its switch_binding twin (tests/mcp/test_required_role_completeness.py).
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

        # Checked before the request is stored: a switch to a missing target would fail at the checkpoint, long after
        # the agent could react. An unreadable target answers like a missing one (read = see it, run it).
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

        # The profile is checked before the request is stored too, as the REST switch route does; unknown and unusable
        # profiles answer the same not-found, so existence is never leaked.
        if args.profile_id is not None:
            from primer.model_profile.resolver import require_named_profile
            try:
                await require_named_profile(storage_provider, switcher, args.profile_id)
            except NotFoundError as exc:
                return _err_from_primer(exc, error_type="not-found")

        sessions = storage_provider.get_storage(WorkspaceSession)
        # As the REST twin: write the queued switch alone, under the lifecycle lock, fenced on turn_status and last_seq;
        # a whole-row write from this mid-turn read would erase a Stop, a Cancel or a reserved seq.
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
            # Declared: the fail-closed admin default refused it to every user-role run.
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
            # Declared, not the admin default; a non-admin run waits only on the kinds GET /v1/events shows a non-admin.
            required_role="user",
        ),
        make_wait_for_event_handler(storage_provider),
    )

    # reset_prime_instructions (admin): twin of POST /v1/setup/reset_prime_instructions. Needs the workspace layer, but
    # is not workspace-only (an admin also calls it over MCP).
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

    # Tool twins of the waits routes, with their rule (full on the session's workspace) and answers. cancel_wait takes
    # no session argument: like the route's URL it acts on the calling session's waits only.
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
            # The same gate as the route.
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
    # Exposed so wiring can be asserted: app.state.approval_resolver must be this object for
    # /invalidate to reach call_tool.
    provider.approval_resolver = approval_resolver
    return provider


# The worker's resume path looks hooks up by the BARE tool name, so the key is "ask_user".
from primer.worker.yield_resume_registry import register_resume_hook  # noqa: E402

register_resume_hook("ask_user", ask_user_resume)


__all__ = ["SYSTEM_TOOLSET_ID", "build_system_toolset"]
