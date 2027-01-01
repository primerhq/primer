"""Setup router: explicit seeding, the primer/builder reset, the reset of prime's agents.md and the protection status.

Every endpoint is admin-only. ``/setup/seed`` is what the first-run wizard calls the moment it has created a model
profile: seeding cannot happen before a profile exists, so completion re-runs the pass rather than waiting for the next
boot.
"""

from __future__ import annotations

from primer.api.route_tools import route_tool

import asyncio
import logging
import os
from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from primer.api.deps import (
    get_llm_provider_storage,
    get_provider_registry,
    get_semantic_search_registry,
    get_storage_provider,
    get_workspace_registry,
)
from primer.api.errors import common_responses
from primer.bootstrap.primer_defaults import SEEDED_AGENT_FACTORIES
from primer.bootstrap.prime import reset_prime_agents_md, resolve_default_workspace_id
from primer.bootstrap.seed import builtin_toolset_providers, default_profile_id, run_ensure_pass
from primer.bootstrap.setup_state import (
    MISSING_DEFAULT_WORKSPACE,
    MISSING_LLM_PROVIDER,
    MISSING_MODEL_PROFILE,
    MISSING_PRIMER_AGENT,
    MISSING_SYSTEM_COLLECTION,
    evaluate_setup_state,
)
from primer.common.log import redact_credentials
from primer.model.agent import Agent, DEFAULT_HARD_TRIGGER_RATIO
from primer.model.except_ import BadRequestError, ConfigError, ConflictError, NotFoundError
from primer.model.model_profile import ModelProfile
from primer.model.provider import LLMProvider
from primer.model.storage import OffsetPage
from primer.model.workspace import ContainerConnectionRemote, ContainerWorkspaceConfig, WorkspaceProvider
from primer.secret.at_rest import EncryptionStatus
from primer.storage.migrations._rows import iter_rows
from primer.storage.postgres import PostgresStorageProvider
from primer.vector.pgvector import PgVectorStoreProvider

# Sibling router import: reuses the EXISTING public live-probe endpoint
# (already used by the provider console's "discovered models" panel)
# rather than re-implementing per-provider-type network calls here.
from primer.api.routers.providers import discover_saved_llm_models


logger = logging.getLogger(__name__)

setup_router = APIRouter(prefix="/setup", tags=["setup"])


@setup_router.post(
    "/seed",
    summary="Ensure the seeded defaults now",
    responses=common_responses(500),
)
@route_tool(scoped_id="setup__seed_now")
async def seed_now(request: Request) -> dict:
    """Idempotently ensure the seeded world, then report setup state."""
    storage_provider = get_storage_provider(request)
    provider_registry = get_provider_registry(request)
    result = await run_ensure_pass(
        storage_provider,
        workspace_registry=get_workspace_registry(request),
        # Every built-in toolset, from the live registry (seed.py): the map
        # used to name only system and crud, so a seed lost the other pages.
        toolset_providers=await builtin_toolset_providers(provider_registry),
        provider_registry=provider_registry,
        semantic_search_registry=get_semantic_search_registry(request),
        # The deployment's declared template, as at boot: without it the pass fell back to the reserved
        # local-default whatever the config said, so a Kubernetes install's re-run seed (the wizard's last step)
        # could put the default workspace on the API pod's own disk.
        default_workspace_template=request.app.state.config.default_workspace_template,
    )
    state = await evaluate_setup_state(storage_provider)
    return {
        "created": result.created,
        "skipped": result.skipped,
        "errors": [
            [name, redact_credentials(str(detail))]
            for name, detail in result.errors
        ],
        "setup_complete": state.complete,
        "setup_missing": state.missing,
    }


@setup_router.post(
    "/reset_agents",
    summary="Restore the default definitions of the seeded agents",
    # ConfigError maps to 503 (primer/api/errors.py:71), not 409; the
    # response map has to name the code the handler can actually produce.
    responses=common_responses(500, 503),
)
@route_tool(scoped_id="setup__reset_agents")
async def reset_agents(request: Request) -> dict:
    """Re-apply the DEFAULT prompt, grants, description and soft compaction of every seeded agent.

    The roster is ``SEEDED_AGENT_FACTORIES``, the one mapping the seed
    iterates too. Explicitly overwrites exactly those
    rows and nothing else. The model profile each row runs under is
    PRESERVED: repointing the primer agent at a better model is a
    configuration choice, not a drift. The soft compaction setting is
    restored only when the row's
    effective hard trigger is above the shipped 0.8 threshold, else the
    stored value stays (one INFO line names the agent and both values).
    """
    storage_provider = get_storage_provider(request)
    agents = storage_provider.get_storage(Agent)
    fallback = await default_profile_id(storage_provider)
    reset: list[str] = []
    for agent_id, factory in SEEDED_AGENT_FACTORIES.items():
        existing = await agents.get(agent_id)
        profile_id = (
            existing.model.profile_id if existing is not None else fallback
        )
        if profile_id is None:
            raise ConfigError(
                "cannot reset the seeded agents: no model profile exists "
                "(finish first-run setup first)"
            )
        default_row = factory(profile_id)
        if existing is None:
            await agents.create(default_row)
        else:
            await _patch_reset_fields(agents, existing, default_row)
        reset.append(agent_id)
    logger.info("setup: reset seeded agents %r", reset)
    return {"reset": reset}


async def _patch_reset_fields(agents, existing: Agent, default_row: Agent) -> None:
    """Write the reset fields, fenced on ``access.rev`` so a share landing since the read is not overwritten.

    The three definition fields always ride; the soft compaction setting
    rides too, but gated: it is written when
    the row's effective hard trigger (``compaction_trigger_ratio``, or
    0.90 when unset) is above the shipped 0.8 threshold, and a row it
    withholds is left as stored (below the threshold the setting would be
    invalid on the row: the agent's validator keeps the soft threshold
    below the hard trigger), one INFO line naming the agent and both values.
    """
    hard = existing.compaction_trigger_ratio or DEFAULT_HARD_TRIGGER_RATIO
    if hard <= 0.8:
        logger.info(
            "setup: reset left the soft compaction of agent %r as it is "
            "(the shipped threshold 0.8 is not below its compaction trigger %s)",
            existing.id, hard,
        )
        patch = default_row.model_dump(mode="json", include={"description", "system_prompt", "tools"})
    else:
        patch = default_row.model_dump(
            mode="json", include={"description", "system_prompt", "tools", "soft_compaction"}
        )
    for _ in range(3):
        rev = existing.access.rev
        written = await agents.patch_if(existing.id, patch, where={("access", "rev"): [rev, None] if rev == 0 else [rev]})
        if written is not None:
            return
        refreshed = await agents.get(existing.id)  # the row moved: patch it as it is now
        if refreshed is None:
            await agents.create(default_row)
            return
        existing = refreshed
    raise ConflictError(f"agent {existing.id!r} kept changing while it was reset; try again")


class PrimeInstructionsReset(BaseModel):
    """What ``POST /v1/setup/reset_prime_instructions`` rewrote."""

    workspace_id: str = Field(
        ..., description="The default workspace's id (`prime` on a fresh install; an older install keeps its own, usually `primer`).",
    )
    path: str = Field(..., description="The file rewritten, relative to the workspace root: always `agents.md`.")
    bytes: int = Field(..., description="The size of the shipped instructions now in the file.")
    shadows: str | None = Field(
        ...,
        description=(
            "`AGENTS.md` when an `AGENTS.md` is beside the written `agents.md`: it stays, but is no longer read while `agents.md` "
            "exists. Null when there is none."
        ),
    )


@setup_router.post(
    "/reset_prime_instructions",
    response_model=PrimeInstructionsReset,
    summary="Rewrite prime's agents.md with the shipped version",
    # 404: no default workspace, or its row or live instance is gone; 400: a directory called agents.md; 409: a workspace this
    # deployment refuses (WorkspaceRefusedError); 503: only the reset's own timeout (WorkspaceUnreachableError) or no workspace
    # registry (ConfigError); 500: anything else the backend raises (a local workspace's RuntimeError for a symlink loop).
    responses=common_responses(400, 404, 409, 500, 503),
)
@route_tool(mapping_state="curated", curated_tool_ids=("system__reset_prime_instructions",))
async def reset_prime_instructions(request: Request) -> PrimeInstructionsReset:
    """Overwrite ``agents.md`` in the default workspace (prime) with the instructions the platform ships.

    A boot only ever writes the file when it is absent, so this is the one way back to
    the shipped text after an edit. Only ``agents.md`` is written; an ``AGENTS.md`` beside it is left in place, and is not read while
    ``agents.md`` exists (``shadows`` names it). Admin only, like every setup route. The tool twin is ``system__reset_prime_instructions``.
    """
    result = await reset_prime_agents_md(
        get_storage_provider(request), workspace_registry=get_workspace_registry(request),
    )
    logger.info("setup: reset prime's agents.md in %r", result["workspace_id"])
    return PrimeInstructionsReset.model_validate(result)


# Live predicate state.
#
# evaluate_setup_state() above is presence-only for all six rows: cheap, no network calls, safe to run on every GET
# /auth/status. Two of the six (llm_provider, default_workspace) are described as LIVE checks ("the provider responds",
# "reachable"), not just "the row exists". A real network/backend call on every auth-status poll would be slow and, for
# the LLM probe, needless upstream load, so the live checks live here behind their own admin-gated endpoint the Setup
# page and first-boot wizard call explicitly, never the hot auth-status path.

_PREDICATE_LABELS: dict[str, str] = {
    MISSING_LLM_PROVIDER: "LLM provider responds",
    MISSING_MODEL_PROFILE: "Model profile registered",
    MISSING_DEFAULT_WORKSPACE: "Default workspace reachable",
    MISSING_PRIMER_AGENT: "Primer agent seeded",
    MISSING_SYSTEM_COLLECTION: "System collection exists",
}

# Wizard order, matching AuthStatus.setup_missing's documented ordering
# (primer/api/routers/auth.py) so the two surfaces read the same list
# the same way.
_PREDICATE_ORDER: list[str] = [
    MISSING_LLM_PROVIDER,
    MISSING_MODEL_PROFILE,
    MISSING_DEFAULT_WORKSPACE,
    MISSING_PRIMER_AGENT,
    MISSING_SYSTEM_COLLECTION,
]


class SetupPredicateOut(BaseModel):
    key: str
    label: str
    ok: bool
    live: bool = Field(
        ...,
        description=(
            "True when this predicate was actually probed live (a "
            "network or backend call), not just checked for row "
            "presence. False on the 4 presence-only predicates, and on "
            "llm_provider/default_workspace when their row is missing "
            "(nothing to probe yet)."
        ),
    )
    detail: str | None = Field(
        default=None,
        description="Failure reason when ok is False; unset when ok.",
    )


class SetupStateResponse(BaseModel):
    complete: bool
    missing: list[str]
    predicates: list[SetupPredicateOut]


# How many providers the live check tries when no default profile names one, and the bound on all of them together.
_LIVE_CHECK_FALLBACK_ROWS = 3
_LIVE_CHECK_FALLBACK_SECONDS = 30.0


async def _live_llm_provider_check(storage_provider, provider_registry) -> tuple[bool, str | None]:
    """Probe the provider the DEFAULT profile names for a live response.

    Reuses ``discover_saved_llm_models``. The default profile is what the seeded agents bind to, so a multi-provider
    install is judged by the provider it runs under: a dead first row must not hold the gate out while the deployment's
    default answers. With no profile yet every row is probed, capped, until one answers. A row whose secret references
    fail closed reads the same as a dead upstream: the next candidate is tried.
    """
    providers = storage_provider.get_storage(LLMProvider)
    # The provider the default profile names is read by id: whichever page of the listing it would sit on, it costs one get.
    candidates: list[LLMProvider] = []
    profile_named = False
    default_id = await default_profile_id(storage_provider)
    if default_id is not None:
        profile = await storage_provider.get_storage(ModelProfile).get(default_id)
        if profile is not None:
            named = await providers.get(profile.provider_id)
            candidates = [named] if named is not None else []
            profile_named = bool(candidates)
    if not candidates:
        # No default profile (or it names no stored row): probe the first few rows, under one overall bound.
        page = await providers.list(OffsetPage(offset=0, length=_LIVE_CHECK_FALLBACK_ROWS))
        if not page.items:
            return False, "no LLM provider configured"
        candidates = list(page.items)
    async def probe() -> tuple[bool, str | None]:
        detail = None
        for row in candidates:
            try:
                await discover_saved_llm_models(
                    provider_id=row.id,
                    providers=get_llm_provider_storage(storage_provider),
                    registry=provider_registry,
                )
            except (BadRequestError, ConfigError) as exc:
                if "live model discovery is not supported" in str(exc):
                    # Unreachable today: every current LLMProviderType member has a live probe (_probe_llm_models'
                    # dispatch, see its own comment on the analogous else branch). Kept as a forward-looking fallback
                    # for the same reason _probe_llm_models keeps its match: a future provider type added without a
                    # live-probe path should read as "configured, no live signal either way" here rather than fail the
                    # setup gate outright.
                    return True, None
                detail = str(exc)
                continue
            return True, None
        return False, detail or "no LLM provider configured"

    try:
        async with asyncio.timeout(None if profile_named else _LIVE_CHECK_FALLBACK_SECONDS):
            return await probe()
    except TimeoutError:
        return False, "no provider answered in time"


async def _live_default_workspace_check(request: Request) -> tuple[bool, str | None]:
    """Re-attach the default workspace via its backend.

    Reuses ``WorkspaceRegistry.get_workspace`` rather than writing a new backend-specific stat. Any failure (missing
    row, dead container/pod, unreachable filesystem) reads as "not reachable". The workspace probed is the one system
    state names; with none named there is nothing to probe.
    """
    default_id = await resolve_default_workspace_id(get_storage_provider(request))
    if default_id is None:
        return False, "no default workspace recorded"
    workspace_registry = get_workspace_registry(request)
    try:
        await workspace_registry.get_workspace(default_id)
    except NotFoundError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001 - any backend failure means "not reachable"
        return False, f"{type(exc).__name__}: {exc}"
    return True, None


@setup_router.get(
    "/state",
    response_model=SetupStateResponse,
    summary="Live-evaluate all six setup predicates",
    responses=common_responses(500),
)
@route_tool(scoped_id="setup__get_setup_state")
async def get_setup_state(request: Request) -> SetupStateResponse:
    """The Setup page's six-predicate table and the first-boot wizard's
    gate both read this - not GET /auth/status, which stays presence-only
    for its hot, unauthenticated-probe role."""
    storage_provider = get_storage_provider(request)
    presence = await evaluate_setup_state(storage_provider)
    presence_missing = set(presence.missing)

    predicates: list[SetupPredicateOut] = []
    missing: list[str] = []
    for key in _PREDICATE_ORDER:
        if key == MISSING_LLM_PROVIDER:
            if key in presence_missing:
                ok, detail, live = False, "no LLM provider configured", False
            else:
                ok, detail = await _live_llm_provider_check(
                    storage_provider, get_provider_registry(request),
                )
                live = True
        elif key == MISSING_DEFAULT_WORKSPACE:
            if key in presence_missing:
                ok, detail, live = (
                    False, "default workspace row does not exist", False,
                )
            else:
                ok, detail = await _live_default_workspace_check(request)
                live = True
        else:
            ok = key not in presence_missing
            detail = None if ok else "row does not exist"
            live = False
        if detail is not None:
            detail = redact_credentials(str(detail))
        predicates.append(SetupPredicateOut(
            key=key, label=_PREDICATE_LABELS[key], ok=ok, live=live, detail=detail,
        ))
        if not ok:
            missing.append(key)

    return SetupStateResponse(
        complete=not missing, missing=missing, predicates=predicates,
    )


# What is encrypted on the way to another service.

#: How long one database is asked before its answer is "not known".
_LINK_CHECK_SECONDS = 2.0


class LinkStatus(BaseModel):
    """One connection of this deployment."""

    name: str = Field(..., description="'database', 'between primer processes', or the id of the provider that makes the connection.")
    kind: Literal["postgres", "docker", "process"]
    encrypted: bool | None = Field(..., description="None when it is not known, as for a database that did not answer.")
    verified: bool = Field(..., description="The other side's certificate and name are checked.")


class ProtectionResponse(BaseModel):
    links: list[LinkStatus]
    stored_secrets: EncryptionStatus | None = Field(..., description="None when this process has not looked.")


def _uses_tls(conn: Any) -> bool | None:
    """Whether primer's own end of this connection is TLS; the server's own view is wrong behind a pooler. asyncpg
    keeps the transport private, so None (not known) when it is not where it was.
    """
    get_extra_info = getattr(getattr(conn, "_transport", None), "get_extra_info", None)
    return None if get_extra_info is None else get_extra_info("ssl_object") is not None


async def _postgres_link(name: str, pool: Any, tls: str | None = None) -> LinkStatus:
    try:
        async with asyncio.timeout(_LINK_CHECK_SECONDS):
            async with pool.acquire(timeout=_LINK_CHECK_SECONDS) as conn:
                encrypted = _uses_tls(conn)
    except Exception:  # noqa: BLE001 - a database that does not answer is "not known", never an error page
        encrypted = None
    verified = (tls or os.environ.get("PGSSLMODE")) == "verify-full"
    return LinkStatus(name=name, kind="postgres", encrypted=encrypted, verified=verified)


async def _postgres_links(storage_provider: Any, vector_stores: Any) -> list[LinkStatus]:
    """The main database and each vector store this process has open. Opens no store."""
    checks = []
    if isinstance(storage_provider, PostgresStorageProvider):
        tls = storage_provider._config.tls  # noqa: SLF001 - the provider has no public accessor
        checks.append(_postgres_link("database", storage_provider.pool, tls))
    if vector_stores is not None:
        checks += [
            _postgres_link(row_id, provider.pool, provider.config.tls)
            for row_id, provider in vector_stores.open_providers().items()
            if isinstance(provider, PgVectorStoreProvider)
        ]
    return list(await asyncio.gather(*checks))


async def _docker_links(storage_provider: Any) -> list[LinkStatus]:
    """One entry per provider that reaches a remote Docker, read from its row."""
    links = []
    async for row in iter_rows(storage_provider.get_storage(WorkspaceProvider)):
        config = row.config
        if not isinstance(config, ContainerWorkspaceConfig) or config.runtime != "docker":
            continue
        if isinstance(config.connection, ContainerConnectionRemote):
            # TLS checks the CA and the host name, ssh the known hosts.
            secure = config.connection.encrypted
            links.append(LinkStatus(name=row.id, kind="docker", encrypted=secure, verified=secure))
    return links


def _process_links(hub: Any) -> list[LinkStatus]:
    """Known only once a primer process on another machine has reached this one."""
    encrypted = getattr(hub, "peers_encrypted", None)
    if encrypted is None:
        return []
    return [LinkStatus(name="between primer processes", kind="process", encrypted=encrypted, verified=encrypted)]


@setup_router.get(
    "/protection",
    response_model=ProtectionResponse,
    summary="Which connections and stored secrets are encrypted",
    responses=common_responses(500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def get_protection(request: Request) -> ProtectionResponse:
    """The connections to Postgres, to a remote Docker and between primer processes, and whether each is encrypted, and
    how the stored secrets are. The console's Protection card draws it. Admin only, like every setup route.
    """
    storage_provider = get_storage_provider(request)
    vector_stores = getattr(request.app.state, "semantic_search_registry", None)
    return ProtectionResponse(
        links=[
            *await _postgres_links(storage_provider, vector_stores),
            *await _docker_links(storage_provider),
            *_process_links(getattr(request.app.state, "machine_hub", None)),
        ],
        stored_secrets=getattr(request.app.state, "stored_secrets", None),
    )


__all__ = ["setup_router"]
