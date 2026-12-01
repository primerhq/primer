"""S5 ensure pass: the idempotent, marker-independent seeding of the
agent-first world.

Unlike :class:`primer.bootstrap.runner.BootstrapRunner` (which stamps
``system_state.bootstrap_completed_at`` and skips itself afterwards), this
pass runs at EVERY startup and is additionally invoked by the setup
wizard's completion step. Ensure means create-when-absent: a row an
operator has edited is never overwritten, and a row that went missing is
repaired on the next boot.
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
    """Every stored approval policy of ``(toolset_id, tool_name)``, enabled or not, under every spelling of the toolset id (``_system`` is ``system``).

    The key the gate reads (``ApprovalResolver.find``) and the one the uniqueness check refuses a second row for, so a row found here is the tool's
    policy whatever its id: the ensure pass and migrations 14 and 16 seed nothing beside it.
    """
    rows: dict[str, object] = {}
    for spelling in toolset_id_spellings(toolset_id):
        predicate = Q(ToolApprovalPolicy).where("toolset_id", spelling).where("tool_name", tool_name).build()
        page = await store.find(predicate, OffsetPage(offset=0, length=length))
        rows.update((row.id, row) for row in page.items)
    return list(rows.values())


async def ensure_workspace_publisher_policy(storage_provider) -> None:
    """Critical publisher-only seed before any runtime owner is started."""
    store = storage_provider.get_storage(ToolApprovalPolicy)
    if await policy_rows_for(store, "system", "publish_service", length=1):
        return
    policy_id = default_policy_id("system", "publish_service")
    try:
        await store.create(ToolApprovalPolicy(
            id=policy_id, toolset_id="system", tool_name="publish_service", enabled=False,
            approval=shipped_gate("system", "publish_service"),
            approvers=shipped_approvers("system", "publish_service"),
        ))
    except ConflictError:
        # Only a winner on the semantic key establishes a gate. Never overwrite
        # or treat an unrelated deterministic-ID occupant as approval policy.
        if not await policy_rows_for(store, "system", "publish_service", length=1):
            raise


async def require_workspace_publisher_policy(storage_provider) -> None:
    """Refuse startup without an explicit publisher policy after critical seed.

    The schema stamp does not prove fresh seeding succeeded. Disabled/custom
    operator rows are intentional choices and count under either system spelling.
    A read failure also propagates: inability to verify is not permission to run.
    """
    rows = await policy_rows_for(
        storage_provider.get_storage(ToolApprovalPolicy), "system", "publish_service", length=1,
    )
    if not rows:
        raise RuntimeError("workspace publisher approval policy is missing; repair approval seeding before startup")


async def ensure_crud_approval_policies(storage_provider) -> list[str]:
    """Ensure one approval policy per default-gated tool (``DEFAULT_GATED_TOOLS``), the gate ``shipped_gate`` names.

    No tool is approval-gated by default: every row this pass creates is
    seeded ``enabled=False``, so every call is approved until an operator
    turns a row on (the Approvals page, or ``system__update_tool_approval_policy``);
    the stored gate is the tuned one (``shipped_gate``), so an operator who
    enables a row gets the gate the platform tuned for that write. The
    gated tools are the crud writes (every crud tool but the read
    ``list_python_tools``, ``CRUD_GATED_TOOL_NAMES``) AND their twins (``CRUD_TWINS``: the
    system and trigger tools that make the same writes, and delete
    agents, graphs and triggers), because ``system__call_tool`` reaches
    every one of them (audit G6-1), and the admin-tier writes a run at an
    admin's rank could otherwise make (``admin_gates``: the tool
    approval policy writes, the toolset writes whose body runs code on the
    server host, the harness install, sync and uninstall; ticket
    01a16a29). Every gate is ``required`` but the toolset writes', a Rego
    policy that lets an http, sse or internal toolset through, and the
    admin-tier gates are decided by an admin only (``shipped_approvers``). The rows
    are ordinary storage rows, so an operator can enable or retune any
    of them and this pass will leave that choice alone; a tool that
    already has a policy under another id (an operator's own) gets no
    second one.
    """
    store = storage_provider.get_storage(ToolApprovalPolicy)
    created: list[str] = []
    for toolset_id, tool_name in DEFAULT_GATED_TOOLS:
        policy_id = default_policy_id(toolset_id, tool_name)
        if await store.get(policy_id) is not None:
            continue
        if await policy_rows_for(store, toolset_id, tool_name, length=1):
            # The tool's gate is a row the operator wrote: a seeded twin of it would be a duplicate, which the gate reads as
            # unconditional and decided by an admin only (``primer.agent.approval._choose_policy``).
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
    """Ensure the default workspace (prime) exists; the id when THIS call created it, else ``None`` (:func:`_ensure_default_workspace` has the rules).

    A boot that finds another boot holding the claim to create it logs a WARNING and returns ``None``; :func:`run_ensure_pass` then schedules the
    bounded retry (:func:`start_default_workspace_retry`).
    """
    created, _deferred = await _ensure_default_workspace(storage_provider, workspace_registry=workspace_registry, template_id=template_id)
    return created


async def _ensure_default_workspace(
    storage_provider, *, workspace_registry, template_id: str | None = None,
) -> tuple[str | None, bool]:
    """Ensure the default workspace (prime) exists and is recorded in system state.

    Which id it has, in order (the module docstring of :mod:`primer.bootstrap.prime` has the full rule):

    1. the id already recorded in ``SystemState.default_workspace_id``;
    2. else an existing install's ``primer`` row, which is ADOPTED (recorded and named ``prime`` for display, never
       duplicated). This is what a database whose migrations were baselined (``auto_bootstrap: false``) needs, because
       migration 10, which does the same for an upgraded database, never ran there;
    3. else ``prime``, the fresh-install id.

    If the row for that id exists, nothing is created: the id is recorded when it was not (a workspace a person already
    called ``prime`` is adopted, not duplicated) and ``None`` is returned. Otherwise the workspace is materialised from the
    deployment's template (``template_id``, else the reserved ``local-default``) and the durable row is built exactly as
    ``POST /v1/workspaces`` and the ``create_workspace`` tool build theirs
    (:func:`~primer.api.registries.workspace_registry.new_workspace_row`: ``phase`` is ``pending`` until the probe's first good ping,
    ticket 01a16d72 ruling 2).

    **The id is recorded BEFORE the backend is materialised and the row written.** The row is written last, so a record made
    after it would leave an instant in which the row exists and :func:`~primer.bootstrap.prime.resolve_default_workspace_id`
    still answers ``None``: ``WorkspaceRegistry.destroy("prime")`` would not be refused then (the guard names the default
    through that resolver) and a delete landing in the gap could remove the default workspace. A pass that records and then
    fails (the backend is down) leaves a recorded id with no row, and the next pass creates the row under the recorded id.
    A pass that cannot create anything (no registry, template absent) records nothing: it never names a default it could not
    make.

    Returns ``(id, deferred)``: the id only when THIS call created the row (a concurrent creator's ``ConflictError`` is not an error and
    returns ``None``), and ``deferred`` True when another boot holds the claim to create it and this one stepped aside (the row may not exist
    yet: the holder may have died, so the caller retries until the row exists or the claim goes stale). The workspace's main operator session is not seeded here: it is per user, made on request by
    ``POST /v1/workspaces/{id}/main_session`` (see :func:`ensure_main_operator_session`).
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
    # The deployment declares which template the default workspace comes
    # from (config: default_workspace_template). The reserved local
    # template stays the fallback for bare installs, but a k8s deployment
    # must name a durable provider's template or its default workspace
    # dies at the first pod replacement.
    wanted = template_id or RESERVED_LOCAL_WORKSPACE_TEMPLATE
    template = await storage_provider.get_storage(WorkspaceTemplate).get(wanted)
    if template is None:
        logger.info(
            "seed: workspace template %r absent; default workspace deferred",
            wanted,
        )
        return None, False
    await record_default_workspace_id(storage_provider, workspace_id)
    # Claim before materialising: two boots on one fresh database (api and worker on one host) both miss the row, and a local backend ADOPTS an
    # existing directory, so both would run the init commands in it and the loser's failure cleanup could remove the winner's directory. The claim
    # row's create is the claim; only the winner materialises.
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
            # The row every create door writes (the same first phase too); runtime_meta comes straight off the live handle.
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


#: A claim older than this is a boot that died mid-materialise; the next boot takes it over. Longer than any init command's timeout chain is
#: likely to run, and a live claim is never stolen by a boot that merely started later.
DEFAULT_WORKSPACE_CLAIM_TTL = timedelta(minutes=10)


async def _claim_default_workspace(claims: "Storage[SeedMarker]", claim_id: str) -> tuple[Any, timedelta | None]:
    """``(generation, None)`` when this boot now holds the claim, else ``(None, age of the claim that is held)``.

    The create is the claim, and a claim older than the TTL (its holder died) is taken over with one guarded write. ``generation`` is the stored
    spelling of this holder's own ``claimed_at``: :func:`_release_claim` deletes the claim only while it still carries it.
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
    """Id of the profile seeded agents bind to, or None when none exists.

    On a fresh install the wizard has made exactly one profile, so the first row is unambiguous. Once a seeded agent exists the profile is the one
    the install's seeded agents already run on (the ``operator`` agent's, else any seeded agent's): a re-created agent must not land on whichever
    profile an admin added since, which may list first and be private (GI-2).
    """
    from primer.bootstrap.defaults import RESERVED_OPERATOR_AGENT
    from primer.bootstrap.operator_defaults import SEEDED_AGENT_FACTORIES
    from primer.model.agent import Agent
    from primer.model.model_profile import ModelProfile
    from primer.model.storage import OffsetPage

    agents = storage_provider.get_storage(Agent)
    profiles = storage_provider.get_storage(ModelProfile)
    for agent_id in (RESERVED_OPERATOR_AGENT, *[a for a in SEEDED_AGENT_FACTORIES if a != RESERVED_OPERATOR_AGENT]):
        agent = await agents.get(agent_id)
        if agent is not None and agent.model.profile_id and await profiles.get(agent.model.profile_id) is not None:
            return agent.model.profile_id
    page = await profiles.list(OffsetPage(offset=0, length=1))
    return page.items[0].id if page.items else None


async def publish_default_profile(storage_provider, profile_id: str) -> None:
    """Make the profile the public seeded agents run on, and what it resolves to, public (access-control P4 Task 3).

    A new profile or provider is private (an admin opts a costly model in), but the seeded operator and builder are public agents bound
    to this profile: without a public profile a new user's operator session could not run. The ensure pass calls it only while it writes
    the seeded roster for the first time (the install's setup). Only a row no admin ever shared (``rev`` 0) is touched, so it never undoes
    an admin's deliberate choice, and the write is fenced on that rev.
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
    """Ensure the seeded agents' rows, then stamp default_agent_id.

    The roster is ``SEEDED_AGENT_FACTORIES``, the one mapping the
    setup reset and migrations 11 and 15 iterate too. No-op while no
    ModelProfile exists (amendment C3): the wizard creates one, and the
    next pass repairs the agents. Existing rows are NEVER overwritten
    here; POST /v1/setup/reset_agents is the explicit, admin-only way
    back to these defaults.
    """
    from primer.bootstrap.defaults import RESERVED_OPERATOR_AGENT
    from primer.bootstrap.operator_defaults import SEEDED_AGENT_FACTORIES
    from primer.model.agent import Agent

    profile_id = await default_profile_id(storage_provider)
    if profile_id is None:
        logger.info("seed: no model profile yet; agent seeding deferred")
        return []
    agents = storage_provider.get_storage(Agent)
    # Only the install's setup publishes: the pass about to write the whole seeded roster for the first time (a fresh install, the wizard's
    # seed), tracked by a marker the first pass writes, so an admin who deletes the roster to start over publishes nothing (GI-2). A later boot or
    # seed re-run publishes nothing, so a private profile an admin adds (which may list first) stays private (security review 1). An install that
    # was seeded before the marker existed has agents, so it gets the marker without publishing.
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
    if state.default_agent_id != RESERVED_OPERATOR_AGENT:
        await storage_provider.set_default_agent_id(RESERVED_OPERATOR_AGENT)
    if created:
        logger.info("seed: created agents %r", created)
    return created


@dataclass
class EnsureResult:
    """Outcome of one :func:`run_ensure_pass` call.

    ``errors`` carries ``(step, repr(exception))`` pairs. Unlike
    BootstrapRunner there is no marker to withhold: the next boot simply
    runs the pass again.
    """

    created: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)


#: How often a boot that stepped aside from the default workspace's claim looks again.
DEFAULT_WORKSPACE_RETRY_INTERVAL = timedelta(seconds=30)

_retry_tasks: set["asyncio.Task[None]"] = set()


async def _retry_default_workspace(storage_provider, *, workspace_registry, template_id: str | None, interval: timedelta) -> None:
    """Re-run the default-workspace ensure until the row exists or the claim has had time to go stale and be taken over (then give up, loudly).

    Covers a boot that died holding the claim, and a holder whose materialise failed (it released the claim, but this boot had already stepped
    aside). Bounded: the claim TTL plus two intervals.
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
    """Seed (and repair) the two system event subscriptions.

    * ``system-cdc``: converges the system collection on every agent /
      graph / collection event - exactly the kinds ``converge_entity``
      handles, so page writes (document events) never re-enter the sink.
    * ``system-logger``: one structured log line per platform event,
      minus the high-volume ``tool.called``.

    Same contract as the seeded agents: absent rows are recreated,
    present rows are left alone (operators may pause them).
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
                    # The provider pages and the agent pages that name a profile (GI-16).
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
            # Converge system-owned config (filter / sink / description)
            # so a shipped default change reaches existing installs;
            # the operator's paused switch is theirs and is preserved.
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
    """Run every S5 ensure step. Idempotent, marker-independent.

    Called at every startup AND explicitly by the setup wizard's completion
    step, which is what closes amendment C3's ordering hole: the agents
    need a model profile that only exists after the wizard, so the wizard
    re-runs the pass the moment it has created one.

    Each step is independent: a failure is recorded and the others still
    run, mirroring :class:`primer.bootstrap.runner.BootstrapRunner`.

    Reduced-surface worker/serving lifespans opt out of the system collection:
    their partial generated catalog must not replace the shared API wiki.
    All other ensure steps still run. Full API and explicit setup callers keep
    the default, including normal version/stamp and degraded-build guards.
    """
    from primer.bootstrap.defaults import (
        RESERVED_BUILDER_AGENT,
        RESERVED_OPERATOR_AGENT,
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

    created_policies = await _step(
        "crud_approval_policies",
        lambda: ensure_crud_approval_policies(storage_provider),
    )
    result.created.extend(created_policies or [])

    created_agents = await _step(
        "seeded_agents", lambda: ensure_seeded_agents(storage_provider),
    )
    result.created.extend(created_agents or [])
    # `skipped` means DEFERRED, not "nothing to do": an already-seeded
    # install creates nothing and is not skipped. The only deferral is
    # amendment C3's, and its cause is the absent profile.
    if await default_profile_id(storage_provider) is None:
        result.skipped.extend(
            [RESERVED_OPERATOR_AGENT, RESERVED_BUILDER_AGENT]
        )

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

    # Prime's shipped instructions, written only when the default workspace has neither agents.md nor AGENTS.md (pivot P2):
    # after the workspace step, which may have just created the workspace, so a fresh install gets the file on its first boot.
    from primer.bootstrap.prime import ensure_prime_agents_md

    await _step(
        "prime_agents_md",
        lambda: ensure_prime_agents_md(storage_provider, workspace_registry=workspace_registry),
    )

    # The registries let regeneration re-index the documents it rewrites,
    # so a platform change shows up in search without a re-bootstrap. It
    # writes only what actually differs, so the cost tracks the diff.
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
    """The toolset providers of every built-in toolset, from the live registry.

    The S5 world is regenerated in two places - the boot ensure pass and the
    setup seed route - and both must cover every built-in toolset, so the map
    is built here, once, instead of each caller carrying its own copy. A
    toolset the registry cannot build raises a PrimerError; it is logged with
    its id and skipped so one missing toolset does not drop the rest. A
    toolset the install has switched off on purpose (``canvas`` while
    ``canvas.agent_tools_enabled`` is off, audit G8-02) is left out at INFO:
    it is not a failure, and the wiki build expects it absent too.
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
]
