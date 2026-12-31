"""Ensure pass: idempotent seeding of the agent-first world.

Runs at EVERY startup and again at the setup wizard's completion. Ensure means create-when-absent: a row an operator
edited is never overwritten, and a missing row is repaired on the next boot.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, ClassVar

import logging

from primer.common.toolset_ids import toolset_id_spellings
from primer.model.common import Identifiable
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.provider import Toolset
from primer.model.storage import OffsetPage
from primer.model.tool_approval import ToolApprovalPolicy
from primer.storage import raw_generation
from primer.storage.q import Q
from primer.toolset.crud import CRUD_TOOLSET_ID, DEFAULT_GATED_TOOLS, shipped_approvers, shipped_gate

if TYPE_CHECKING:
    from primer.int.storage import Storage
    from primer.int.toolset import ToolsetProvider


logger = logging.getLogger(__name__)


def default_policy_id(toolset_id: str, tool_name: str) -> str:
    """Deterministic id for the default approval policy of ``toolset_id``'s tool ``tool_name`` (``tool-approval-policy-<toolset>-<tool>``)."""
    return f"tool-approval-policy-{toolset_id}-{tool_name.replace('_', '-')}"


def crud_policy_id(tool_name: str) -> str:
    """Deterministic id for the default approval policy of a crud tool."""
    return default_policy_id(CRUD_TOOLSET_ID, tool_name)


async def policy_rows_for(store, toolset_id: str, tool_name: str, *, length: int = 50) -> list:
    """Every approval policy of ``(toolset_id, tool_name)``, enabled or not, under every spelling of the toolset id: the
    key the gate reads and the uniqueness check refuses a second row for.
    """
    rows: dict[str, object] = {}
    for spelling in toolset_id_spellings(toolset_id):
        predicate = Q(ToolApprovalPolicy).where("toolset_id", spelling).where("tool_name", tool_name).build()
        page = await store.find(predicate, OffsetPage(offset=0, length=length))
        rows.update((row.id, row) for row in page.items)
    return list(rows.values())


async def ensure_crud_approval_policies(storage_provider) -> list[str]:
    """Ensure one approval policy per default-gated tool (``DEFAULT_GATED_TOOLS``), with the gate ``shipped_gate``
    names.

    Every row is created ``enabled=False``: no tool is gated until an operator turns a row on. Covered are the crud
    writes, their system and trigger twins (``system__call_tool`` reaches each of them) and the admin-tier writes, whose
    gates only an admin decides. A row an operator enabled or retuned, or their own under another id, is left alone.
    """
    store = storage_provider.get_storage(ToolApprovalPolicy)
    created: list[str] = []
    for toolset_id, tool_name in DEFAULT_GATED_TOOLS:
        policy_id = default_policy_id(toolset_id, tool_name)
        if await store.get(policy_id) is not None:
            continue
        if await policy_rows_for(store, toolset_id, tool_name, length=1):
            # A tool the operator already has a row for gets no seeded twin: the gate reads a duplicate as unconditional
            # and decided by an admin only.
            continue
        try:
            await store.create(
                ToolApprovalPolicy(
                    id=policy_id,
                    toolset_id=toolset_id,
                    tool_name=tool_name,
                    enabled=False,
                    approval=shipped_gate(toolset_id, tool_name),
                    approvers=shipped_approvers(toolset_id, tool_name),
                )
            )
        except ConflictError:
            # Cross-process boot race: the desired end state holds.
            logger.debug("seed: approval policy %r created concurrently", policy_id)
            continue
        created.append(policy_id)
    if created:
        logger.info("seed: created %d default approval policies", len(created))
    return created


async def ensure_default_workspace(
    storage_provider, *, workspace_registry, template_id: str | None = None,
) -> str | None:
    """Ensure the default workspace exists; the id when THIS call created it, else ``None``.

    A boot that finds another holding the claim warns and returns ``None``; :func:`run_ensure_pass` schedules a retry.
    """
    created, _deferred = await _ensure_default_workspace(storage_provider, workspace_registry=workspace_registry, template_id=template_id)
    return created


async def _ensure_default_workspace(
    storage_provider, *, workspace_registry, template_id: str | None = None,
) -> tuple[str | None, bool]:
    """Ensure the default workspace exists and is recorded. Its id is the recorded one, else an old ``primer`` row's
    (adopted, never duplicated), else ``prime``; an existing row is recorded, not recreated.

    The id is recorded BEFORE the backend is materialised and the row written: otherwise a delete in between would not
    be refused as the default. A pass that cannot create anything records nothing.

    Returns ``(id, deferred)``: ``id`` only when this call created the row, ``deferred`` when another boot holds the
    claim.
    """
    from primer.api.registries.workspace_registry import new_workspace_row
    from primer.bootstrap.defaults import (
        PRIME_WORKSPACE_ID,
        PRIME_WORKSPACE_NAME,
        RESERVED_LOCAL_WORKSPACE_TEMPLATE,
    )
    from primer.bootstrap.prime import adopt_legacy_default_workspace, record_default_workspace_id
    from primer.model.workspace import Workspace, WorkspaceTemplate

    workspaces = storage_provider.get_storage(Workspace)
    state = await storage_provider.get_system_state()
    workspace_id = (
        getattr(state, "default_workspace_id", None)
        or await adopt_legacy_default_workspace(storage_provider)
        or PRIME_WORKSPACE_ID
    )
    if await workspaces.get(workspace_id) is not None:
        await record_default_workspace_id(storage_provider, workspace_id)
        return None, False
    if workspace_registry is None:
        logger.info("seed: no workspace registry; default workspace deferred")
        return None, False
    # The deployment names the default workspace's template (``default_workspace_template``); the reserved local one is
    # the fallback. A Kubernetes deployment must name a durable provider's, or the workspace dies at the first pod
    # replacement.
    wanted = template_id or RESERVED_LOCAL_WORKSPACE_TEMPLATE
    template = await storage_provider.get_storage(WorkspaceTemplate).get(wanted)
    if template is None:
        logger.info(
            "seed: workspace template %r absent; default workspace deferred",
            wanted,
        )
        return None, False
    await record_default_workspace_id(storage_provider, workspace_id)
    # Claim before materialising: two boots on one database both miss the row, and a local backend adopts an existing
    # directory, so both would run the init commands in it and the loser's cleanup could remove the winner's.
    claims = storage_provider.get_storage(SeedMarker)
    claim_id = f"default-workspace-{workspace_id}"
    generation, held_for = await _claim_default_workspace(claims, claim_id)
    if generation is None:
        logger.warning(
            "seed: the default workspace %r is not created yet: another boot has held the claim to create it for %s (a claim older than %s is "
            "taken over); this boot retries in the background",
            workspace_id, "an unknown time" if held_for is None else f"{held_for.total_seconds():.0f}s", DEFAULT_WORKSPACE_CLAIM_TTL,
        )
        return None, True
    try:
        # The winner of an earlier claim may have finished between our row read and our claim.
        if await workspaces.get(workspace_id) is not None:
            return None, False
        live = await workspace_registry.materialise(
            template=template, workspace_id=workspace_id,
        )
        try:
            # The row every create door writes; runtime_meta comes straight off the live handle.
            await workspaces.create(
                new_workspace_row(
                    workspace_id=workspace_id, template=template, overrides=None, live=live, name=PRIME_WORKSPACE_NAME,
                )
            )
        except ConflictError:
            logger.debug("seed: default workspace row created concurrently")
            await _close_live(live)
            return None, False
        except BaseException:
            await _close_live(live)
            raise
    finally:
        await _release_claim(claims, claim_id, generation)
    logger.info("seed: created default workspace %r", workspace_id)
    return workspace_id, False


ROSTER_MARKER_ID = "agent-roster"


class SeedMarker(Identifiable):
    """A one-row record: that an install's seeded agent roster was written once (GI-2; only an install that never was seeded publishes a profile),
    or (``claimed_at`` set) that one boot holds the claim to materialise the default workspace."""

    _id_prefix: ClassVar[str] = "seed-marker"
    claimed_at: datetime | None = None


#: A claim older than this is a boot that died mid-materialise and is taken over. It is longer than init commands should
#: take, so a later boot does not take a live claim.
DEFAULT_WORKSPACE_CLAIM_TTL = timedelta(minutes=10)


async def _claim_default_workspace(claims: "Storage[SeedMarker]", claim_id: str) -> tuple[Any, timedelta | None]:
    """``(generation, None)`` when this boot now holds the claim, else ``(None, age of the held claim)``.

    The create is the claim; one older than the TTL is taken over with one guarded write. ``generation`` is the stored
    spelling of this holder's ``claimed_at``, and :func:`_release_claim` deletes only a claim that still carries it.
    """
    try:
        created = await claims.create(SeedMarker(id=claim_id, claimed_at=datetime.now(timezone.utc)))
        return raw_generation(created, "claimed_at"), None
    except ConflictError:
        pass
    held = await claims.get(claim_id)
    if held is None:
        return await _claim_default_workspace(claims, claim_id)      # released between the two reads
    age = None if held.claimed_at is None else datetime.now(timezone.utc) - held.claimed_at
    if age is not None and age < DEFAULT_WORKSPACE_CLAIM_TTL:
        return None, age
    # Stale (or malformed): one guarded write on the exact stale value, so two takers cannot both win.
    try:
        taken = await claims.patch_if(
            claim_id, {"claimed_at": datetime.now(timezone.utc).isoformat()}, where={"claimed_at": [raw_generation(held, "claimed_at")]},
        )
    except NotFoundError:
        return None, age
    return (None, age) if taken is None else (raw_generation(taken, "claimed_at"), None)


async def _release_claim(claims: "Storage[SeedMarker]", claim_id: str, generation: Any) -> None:
    """Delete the claim only while it still carries THIS holder's stamp: a holder that outlived the TTL must not delete the claim a taker now holds."""
    try:
        await claims.delete_if(claim_id, where={"claimed_at": [generation]})
    except Exception:  # noqa: BLE001 - a stuck claim expires on its own
        logger.warning("seed: could not release the default workspace claim %r", claim_id, exc_info=True)


async def _close_live(live: Any) -> None:
    """Release the loser's live handle (the files it adopted are the winner's and stay)."""
    closer = getattr(live, "aclose", None)
    if closer is None:
        return
    try:
        await closer()
    except Exception:  # noqa: BLE001 - best effort
        logger.warning("seed: could not close a live workspace handle", exc_info=True)


async def default_profile_id(storage_provider) -> str | None:
    """Id of the profile seeded agents bind to, or ``None`` when there is none.

    Once a seeded agent exists it is theirs (the ``primer`` agent's first), so a re-created agent never lands on a
    profile an admin added since, which may be private.
    """
    from primer.bootstrap.defaults import RESERVED_PRIMER_AGENT
    from primer.bootstrap.primer_defaults import SEEDED_AGENT_FACTORIES
    from primer.model.agent import Agent
    from primer.model.model_profile import ModelProfile
    from primer.model.storage import OffsetPage

    agents = storage_provider.get_storage(Agent)
    profiles = storage_provider.get_storage(ModelProfile)
    for agent_id in (RESERVED_PRIMER_AGENT, *[a for a in SEEDED_AGENT_FACTORIES if a != RESERVED_PRIMER_AGENT]):
        agent = await agents.get(agent_id)
        if agent is not None and agent.model.profile_id and await profiles.get(agent.model.profile_id) is not None:
            return agent.model.profile_id
    page = await profiles.list(OffsetPage(offset=0, length=1))
    return page.items[0].id if page.items else None


async def publish_default_profile(storage_provider, profile_id: str) -> None:
    """Make the seeded agents' profile, and what it resolves to, public: the public primer agent could not run on a
    private one. Called only while the roster is first written, and only on a row no admin shared (``rev`` 0), fenced on
    that rev.
    """
    from primer.model.access import Access
    from primer.model.model_profile import ModelProfile
    from primer.model.providers.llm import LLMProvider

    profiles = storage_provider.get_storage(ModelProfile)
    providers = storage_provider.get_storage(LLMProvider)

    async def _public(storage, row_id: str) -> Any:
        row = await storage.get(row_id)
        if row is None or row.access.rev != 0 or row.access.public:
            return row
        public = Access(owners=list(row.access.owners), grants=dict(row.access.grants), public=True, rev=1)
        return await storage.patch_if(
            row_id, {"access": public.model_dump(mode="json")}, where={("access", "rev"): [0, None]},
        ) or await storage.get(row_id)

    top = await _public(profiles, profile_id)
    if top is None:
        return
    for profile in [top, *[m for mid in (top.members or []) if (m := await _public(profiles, mid)) is not None]]:
        if profile.provider_id:
            await _public(providers, profile.provider_id)


async def ensure_seeded_agents(storage_provider) -> list[str]:
    """Ensure the seeded agents' rows, then stamp ``default_agent_id``.

    No-op while no ModelProfile exists (the wizard creates one). Existing rows are never overwritten here; ``POST
    /v1/setup/reset_agents`` is the explicit, admin-only way back to the defaults.
    """
    from primer.bootstrap.defaults import RESERVED_PRIMER_AGENT
    from primer.bootstrap.primer_defaults import SEEDED_AGENT_FACTORIES
    from primer.model.agent import Agent

    profile_id = await default_profile_id(storage_provider)
    if profile_id is None:
        logger.info("seed: no model profile yet; agent seeding deferred")
        return []
    agents = storage_provider.get_storage(Agent)
    # Publish only when the roster is first written (tracked by a marker), so a later boot or seed, or an admin who
    # deleted the roster, publishes nothing and a private profile stays private. An older install gets the marker
    # without publishing.
    markers = storage_provider.get_storage(SeedMarker)
    if await markers.get(ROSTER_MARKER_ID) is None:
        if all([await agents.get(agent_id) is None for agent_id in SEEDED_AGENT_FACTORIES]):
            await publish_default_profile(storage_provider, profile_id)
        try:
            await markers.create(SeedMarker(id=ROSTER_MARKER_ID))
        except ConflictError:
            pass
    created: list[str] = []
    for agent_id, factory in SEEDED_AGENT_FACTORIES.items():
        if await agents.get(agent_id) is not None:
            continue
        try:
            await agents.create(factory(profile_id))
        except ConflictError:
            logger.debug("seed: agent %r created concurrently", agent_id)
            continue
        created.append(agent_id)
    state = await storage_provider.get_system_state()
    if state.default_agent_id != RESERVED_PRIMER_AGENT:
        await storage_provider.set_default_agent_id(RESERVED_PRIMER_AGENT)
    if created:
        logger.info("seed: created agents %r", created)
    return created


@dataclass
class EnsureResult:
    """Outcome of one :func:`run_ensure_pass`; ``errors`` holds ``(step, repr(exception))`` pairs, retried next boot."""

    created: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)


#: How often a boot that stepped aside from the default workspace's claim looks again.
DEFAULT_WORKSPACE_RETRY_INTERVAL = timedelta(seconds=30)

_retry_tasks: set["asyncio.Task[None]"] = set()


async def _retry_default_workspace(storage_provider, *, workspace_registry, template_id: str | None, interval: timedelta) -> None:
    """Re-run the default-workspace ensure until the row exists or the claim could have gone stale, then give up loudly.
    Bounded by the claim TTL plus two intervals.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + (DEFAULT_WORKSPACE_CLAIM_TTL + 2 * interval).total_seconds()
    while loop.time() < deadline:
        await asyncio.sleep(interval.total_seconds())
        try:
            created, deferred = await _ensure_default_workspace(
                storage_provider, workspace_registry=workspace_registry, template_id=template_id,
            )
        except Exception:  # noqa: BLE001 - the next attempt may succeed (the backend may be coming up)
            logger.warning("seed: the default workspace retry failed", exc_info=True)
            continue
        if not deferred:
            logger.info("seed: the default workspace retry finished (%s)", "created it" if created else "it exists")
            return
    logger.warning("seed: gave up waiting for the default workspace: a claim is still held; a restart or POST /v1/setup/seed will take it over once stale")


def start_default_workspace_retry(
    storage_provider, *, workspace_registry, template_id: str | None = None, interval: timedelta = DEFAULT_WORKSPACE_RETRY_INTERVAL,
) -> "asyncio.Task[None]":
    """Start the bounded background retry of a deferred default workspace; the caller cancels it at shutdown with :func:`cancel_default_workspace_retries`."""
    task = asyncio.create_task(
        _retry_default_workspace(storage_provider, workspace_registry=workspace_registry, template_id=template_id, interval=interval),
        name="default-workspace-retry",
    )
    _retry_tasks.add(task)
    task.add_done_callback(_retry_tasks.discard)
    return task


async def cancel_default_workspace_retries() -> None:
    """Cancel and await every retry still running (lifespan shutdown)."""
    tasks = list(_retry_tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


SYSTEM_CDC_SUBSCRIPTION = "system-cdc"
SYSTEM_LOGGER_SUBSCRIPTION = "system-logger"
SYSTEM_FLIP_SUBSCRIPTION = "system-session-flip"


async def ensure_system_event_subscriptions(storage_provider) -> list[str]:
    """Seed and repair the two system event subscriptions: ``system-cdc`` (exactly the kinds ``converge_entity``
    handles, so page writes never re-enter the sink) and ``system-logger`` (every event but ``tool.called``).

    Absent rows are recreated. Present ones get the shipped config, and keep the operator's paused switch.
    """
    from primer.model.event import (
        ConvergeSink,
        EventFilter,
        EventSubscription,
        FlipSink,
        LogSink,
    )

    subs = storage_provider.get_storage(EventSubscription)
    wanted = [
        EventSubscription(
            id=SYSTEM_CDC_SUBSCRIPTION,
            description=(
                "Converges the system collection page of every mutated "
                "agent, graph, collection and workspace, and the provider pages "
                "when a provider or a model profile changes (the CDC path)."
            ),
            filter=EventFilter(
                # The workspace CRUD verbs, not ``workspace.*``: that would also converge on every file change.
                event_types=[
                    "agent.*", "graph.*", "collection.*",
                    "workspace.created", "workspace.updated", "workspace.deleted",
                    # The provider pages and the agent pages that name a profile.
                    "llm_provider.*", "model_profile.*", "embedding_provider.*", "semantic_search_provider.*",
                ],
            ),
            sink=ConvergeSink(),
            managed_by="system",
        ),
        EventSubscription(
            id=SYSTEM_LOGGER_SUBSCRIPTION,
            description=(
                "Default system logger: one structured log line per "
                "platform event (tool.called excluded for volume)."
            ),
            filter=EventFilter(
                event_types=["*"],
                exclude_types=[
                    "tool.called", "llm.called", "workspace.file_changed",
                ],
            ),
            sink=LogSink(),
            managed_by="system",
        ),
        EventSubscription(
            id=SYSTEM_FLIP_SUBSCRIPTION,
            description=(
                "Replays durable session.wake events into parked-session "
                "flips (the volatile bus keeps the fast path; this closes "
                "the lost-publish window)."
            ),
            filter=EventFilter(event_types=["session.wake"]),
            sink=FlipSink(),
            managed_by="system",
        ),
    ]
    created: list[str] = []
    for row in wanted:
        existing = await subs.get(row.id)
        if existing is not None:
            # Converge the system-owned filter, sink and description so a shipped change reaches installs; ``paused`` is
            # the operator's and is kept.
            if (
                existing.filter != row.filter
                or existing.sink != row.sink
                or existing.description != row.description
            ):
                await subs.update(row.model_copy(
                    update={"paused": existing.paused},
                ))
            continue
        try:
            await subs.create(row)
            created.append(row.id)
        except ConflictError:
            pass  # concurrent seeder won the race; converged either way
    return created


async def warn_of_hidden_toolsets(storage_provider) -> None:
    """Name each stored toolset that has the id of a built-in one. It was made before primer had that one, and nothing runs it now."""
    from primer.api.registries.provider_registry import RESERVED_TOOLSET_IDS

    for toolset_id, _ in await storage_provider.get_storage(Toolset).find_ids(None):
        if toolset_id in RESERVED_TOOLSET_IDS:
            logger.warning(
                "the toolset %r has the name of a built-in one, so its tools are not used any more; make it again under another name",
                toolset_id,
            )


async def run_ensure_pass(
    storage_provider,
    *,
    workspace_registry=None,
    toolset_providers: dict | None = None,
    provider_registry=None,
    semantic_search_registry=None,
    default_workspace_template: str | None = None,
    seed_system_collection: bool = True,
) -> EnsureResult:
    """Run every ensure step; idempotent. Called at every startup and by the setup wizard's completion, since the agents
    need a model profile that exists only after it.

    A failing step is recorded and the others still run. ``seed_system_collection=False`` (reduced-surface worker and
    serving lifespans) skips the system collection: their partial tool catalogue must not replace the shared API wiki.
    """
    from primer.bootstrap.defaults import (
        RESERVED_PRIMER_AGENT,
    )
    from primer.knowledge.system_collection import regenerate_system_collection

    result = EnsureResult()

    async def _step(name: str, coro_factory):
        try:
            return await coro_factory()
        except Exception as exc:  # noqa: BLE001 - one bad step must not stop the rest
            logger.exception("seed: step %s failed: %s", name, exc)
            result.errors.append((name, repr(exc)))
            return None

    await _step("hidden_toolsets", lambda: warn_of_hidden_toolsets(storage_provider))

    created_policies = await _step(
        "crud_approval_policies",
        lambda: ensure_crud_approval_policies(storage_provider),
    )
    result.created.extend(created_policies or [])

    created_agents = await _step(
        "seeded_agents", lambda: ensure_seeded_agents(storage_provider),
    )
    result.created.extend(created_agents or [])
    # ``skipped`` means deferred, not "nothing to do": the only deferral is an absent model profile.
    if await default_profile_id(storage_provider) is None:
        result.skipped.extend([RESERVED_PRIMER_AGENT])

    created_subs = await _step(
        "system_event_subscriptions",
        lambda: ensure_system_event_subscriptions(storage_provider),
    )
    result.created.extend(created_subs or [])

    workspace_deferred = False

    async def _default_workspace():
        nonlocal workspace_deferred
        created, workspace_deferred = await _ensure_default_workspace(
            storage_provider, workspace_registry=workspace_registry, template_id=default_workspace_template,
        )
        return created

    created_workspace = await _step("default_workspace", _default_workspace)
    if created_workspace:
        result.created.append(created_workspace)
    if workspace_deferred:
        start_default_workspace_retry(storage_provider, workspace_registry=workspace_registry, template_id=default_workspace_template)

    # After the workspace step, which may just have created it, so a fresh install gets ``agents.md`` on its first boot.
    from primer.bootstrap.prime import ensure_prime_agents_md

    await _step(
        "prime_agents_md",
        lambda: ensure_prime_agents_md(storage_provider, workspace_registry=workspace_registry),
    )

    # The registries let regeneration re-index the documents it rewrites; it writes only what differs.
    if seed_system_collection:
        written = await _step(
            "system_collection",
            lambda: regenerate_system_collection(
                storage_provider,
                toolset_providers=toolset_providers or {},
                provider_registry=provider_registry,
                semantic_search_registry=semantic_search_registry,
            ),
        )
        if written:
            logger.info("seed: system collection wrote %d documents", written)
    else:
        logger.info("seed: system collection left to full API processes")
    return result


async def builtin_toolset_providers(provider_registry) -> dict[str, ToolsetProvider]:
    """The providers of every built-in toolset, built once here for the boot pass and the setup seed route, which must
    both cover all of them. One the registry cannot build is logged and skipped; one switched off on purpose
    (``canvas``) is left out at INFO.
    """
    from primer.api.registries.provider_registry import RESERVED_TOOLSET_IDS
    from primer.model.except_ import PrimerError

    try:
        off = await provider_registry.toolsets_off_by_design()
    except PrimerError as err:
        # An undecodable canvas settings row: nothing is "off by design", so the canvas is tried below and skipped with a WARNING.
        logger.warning("seed: could not read which built-in toolsets are switched off: %s", err)
        off = frozenset()
    providers: dict[str, ToolsetProvider] = {}
    for tid in sorted(RESERVED_TOOLSET_IDS):
        if tid in off:
            logger.info("seed: the built-in toolset %r is switched off on this install; its tools are not seeded", tid)
            continue
        try:
            providers[tid] = await provider_registry.get_toolset(tid)
        except PrimerError as err:
            logger.warning("seed: skipping built-in toolset %r: %s", tid, err)
    return providers


__all__ = [
    "builtin_toolset_providers",
    "crud_policy_id",
    "default_policy_id",
    "policy_rows_for",
    "ensure_crud_approval_policies",
    "cancel_default_workspace_retries",
    "ensure_default_workspace",
    "start_default_workspace_retry",
    "ensure_seeded_agents",
    "ensure_system_event_subscriptions",
    "default_profile_id",
    "EnsureResult",
    "run_ensure_pass",
    "warn_of_hidden_toolsets",
]
