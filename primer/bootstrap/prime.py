"""The default workspace: its id, adopting an old install's row, each user's main primer session and ``agents.md``.

The default is the workspace a person meets on first login and is never deleted. Its id is not a constant (``prime`` on
a fresh install, ``primer`` on an older one): ask :func:`resolve_default_workspace_id`, never compare against a literal.

The id is recorded once, so there is never a second default. A boot writes ``agents.md`` only when neither ``agents.md``
nor ``AGENTS.md`` is there, so it never overwrites or shadows a person's file.
"""

from __future__ import annotations

import asyncio
import importlib.resources
import logging
from typing import TYPE_CHECKING, Any

from primer.bootstrap.defaults import (
    LEGACY_DEFAULT_WORKSPACE_ID,
    PRIME_WORKSPACE_NAME,
    RESERVED_PRIMER_AGENT,
)
from primer.model.except_ import AgentNotSeededError, NotFoundError, PrimerError, WorkspaceUnreachableError
from primer.model.user import User
from primer.model.workspace import Workspace
from primer.storage import raw_generation

if TYPE_CHECKING:
    from primer.access.person import Person
    from primer.model.principal import PrincipalRef
    from primer.model.workspace_session import WorkspaceSession
    from primer.workspace.session_factory import SessionFactoryDeps

logger = logging.getLogger(__name__)

_USER_DEFAULT_LOCKS: dict[str, asyncio.Lock] = {}

#: The name prime's shipped instructions are written under: the name the loader reads first (``AGENTS_MD_NAMES[0]``).
PRIME_AGENTS_MD: str = "agents.md"

#: Seconds each backend step of the seed and of the reset may take (reach the workspace and check, then write). The
#: ensure pass runs before the server serves, so a stuck backend must not hold the boot: the seed warns and answers
#: ``False``, the reset raises 503. A write given up on may still land (same bytes). Read at each step, so a test can
#: shorten it.
PRIME_AGENTS_MD_CHECK_TIMEOUT_S: float = 10.0

#: The display name of a created main session.
MAIN_SESSION_NAME: str = "main"

#: The most open primer sessions of ONE caller on one workspace the lookup reads (one query, filtered in storage). A caller has one in
#: practice; the cap only bounds the read.
_MAIN_SESSION_PAGE: int = 200


async def resolve_default_workspace_id(storage_provider: Any, person: "Person | None" = None) -> str | None:
    """The id of the default workspace, or ``None`` when there is none yet.

    For a ``person`` with a ``user_id``: their own ``User.default_workspace_id``, or ``None``. Otherwise the recorded
    ``SystemState.default_workspace_id`` (even when its row is gone), or while unset the legacy ``primer`` row if it
    exists. No other row is ever taken for the default.
    """
    if person is not None and person.user_id is not None:
        user = await storage_provider.get_storage(User).get(person.user_id)
        return getattr(user, "default_workspace_id", None)
    state = await storage_provider.get_system_state()
    recorded = getattr(state, "default_workspace_id", None)
    if recorded:
        return recorded
    if await storage_provider.get_storage(Workspace).get(LEGACY_DEFAULT_WORKSPACE_ID) is not None:
        return LEGACY_DEFAULT_WORKSPACE_ID
    return None


async def is_user_default_workspace(storage_provider: Any, workspace_id: str) -> bool:
    """Whether ``workspace_id`` is some user's default workspace; such a workspace is never deleted."""
    from primer.model.storage import FieldRef, OffsetPage, Op, Predicate, Value

    page = await storage_provider.get_storage(User).find(
        Predicate(left=FieldRef(name="default_workspace_id"), op=Op.EQ, right=Value(value=workspace_id)),
        OffsetPage(offset=0, length=1),
    )
    return bool(page.items)


async def record_default_workspace_id(storage_provider: Any, workspace_id: str) -> None:
    """Record ``workspace_id`` as the default unless one is recorded: a second recorder never replaces it.

    The state is read again here, not taken from the caller's earlier read, to keep the race window small.
    """
    state = await storage_provider.get_system_state()
    if getattr(state, "default_workspace_id", None):
        return
    await storage_provider.set_default_workspace_id(workspace_id)


async def adopt_legacy_default_workspace(storage_provider: Any) -> str | None:
    """Adopt an old install's ``primer`` workspace as the default, once: rename it ``prime``, then record its id.

    Acts only while no id is recorded. The rename is a ``patch_if`` of ``name`` alone, guarded on the name as read (the
    probe task writes other fields of this row, and a person's rename wins). Rename comes first, so a crash between is
    retried. Returns the recorded id, or ``None`` when there is nothing to adopt (or the row was deleted meanwhile).
    """
    state = await storage_provider.get_system_state()
    if getattr(state, "default_workspace_id", None):
        return None
    workspaces = storage_provider.get_storage(Workspace)
    row = await workspaces.get(LEGACY_DEFAULT_WORKSPACE_ID)
    if row is None:
        return None
    if row.name != PRIME_WORKSPACE_NAME:
        try:
            written = await workspaces.patch_if(
                LEGACY_DEFAULT_WORKSPACE_ID,
                {"name": PRIME_WORKSPACE_NAME},
                where={"name": [raw_generation(row, "name")]},
            )
        except NotFoundError:
            logger.info("prime: the legacy default workspace was deleted while it was being adopted; nothing recorded")
            return None
        if written is None:
            logger.info(
                "prime: the legacy default workspace was renamed while it was being adopted; keeping its name",
                extra={"workspace_id": LEGACY_DEFAULT_WORKSPACE_ID},
            )
    await record_default_workspace_id(storage_provider, LEGACY_DEFAULT_WORKSPACE_ID)
    logger.info(
        "prime: adopted the existing default workspace",
        extra={"workspace_id": LEGACY_DEFAULT_WORKSPACE_ID, "display_name": PRIME_WORKSPACE_NAME},
    )
    return LEGACY_DEFAULT_WORKSPACE_ID


def user_default_workspace_id(user_id: str) -> str:
    """The id of a user's private default workspace: ``ws-<user id>``."""
    return f"ws-{user_id}"


async def is_reserved_user_default_id(storage_provider: Any, workspace_id: str) -> bool:
    """Whether a client-chosen workspace id is in the per-user default id space: any ``ws-user-...`` id (this covers
    accounts not created yet) or ``ws-<an existing user's id>``.
    """
    if not workspace_id.startswith("ws-"):
        return False
    return workspace_id.startswith(user_default_workspace_id("user-")) or await storage_provider.get_storage(User).get(workspace_id[3:]) is not None


async def ensure_user_default_workspace(
    storage_provider: Any,
    workspace_registry: Any,
    user: User,
    *,
    template_id: str | None = None,
    session_deps: "SessionFactoryDeps | None" = None,
) -> str:
    """The user's private default workspace id, created with its primer session when they have none.

    Only an enabled ``user`` or ``admin`` has one (others raise ``ValueError``). It is ``ws-<user id>`` from
    ``template_id`` (else ``local-default``), owned by the user and private; the first admin with no default adopts the
    install-wide one if it has no owner. Idempotent, under a per-user lock; a lost create race reads as success. While
    the primer agent is not seeded, only the main session is deferred.
    """
    from primer.access.person import Person
    from primer.auth.user_writes import write_user_fields
    from primer.model.agent import Agent
    from primer.model.principal import PrincipalRef

    if user.role not in ("user", "admin") or user.disabled:
        raise ValueError(f"user {user.id!r} is not a full user and has no default workspace")
    users = storage_provider.get_storage(User)
    async with _USER_DEFAULT_LOCKS.setdefault(user.id, asyncio.Lock()):
        stored = await users.get(user.id)
        workspace_id = (stored.default_workspace_id if stored is not None else None) or user.default_workspace_id
        if workspace_id is None or await storage_provider.get_storage(Workspace).get(workspace_id) is None:
            workspace_id = workspace_id or await _adopt_install_default(storage_provider, user)
            workspace_id = workspace_id or user_default_workspace_id(user.id)
            workspace_id = await _create_user_default(storage_provider, workspace_registry, user, workspace_id, template_id)
        if stored is not None and stored.default_workspace_id != workspace_id:
            await write_user_fields(users, user.id, {"default_workspace_id": workspace_id}, bump_epoch=False)
        # Only the main session waits for the seeded roster: the console creates it on demand, so the workspace may be
        # recorded without it. The ensure still raises AgentNotSeededError if the agent is removed between this check
        # and the create.
        if await storage_provider.get_storage(Agent).get(RESERVED_PRIMER_AGENT) is None:
            logger.info(
                "prime: the primer agent is not seeded yet; user %s's default workspace is recorded without its main session, "
                "which the console creates on demand",
                user.id,
            )
            return workspace_id
        await ensure_main_primer_session(
            storage_provider,
            workspace_id=workspace_id,
            initiated_by=PrincipalRef(
                type="user", id=user.id, display=user.username, role=user.role, source="local", user_id=user.id,
            ),
            session_deps=session_deps,
        )
    return workspace_id


async def _adopt_install_default(storage_provider: Any, user: User) -> str | None:
    """The install-wide default workspace's id when this admin takes it over (it has no owner and no user's default), else ``None``."""
    if user.role != "admin":
        return None
    install_id = await resolve_default_workspace_id(storage_provider)
    if install_id is None or await is_user_default_workspace(storage_provider, install_id):
        return None
    from primer.model.access import Access

    workspaces = storage_provider.get_storage(Workspace)
    row = await workspaces.get(install_id)
    if row is None or row.access.owners:
        return None
    # rev 0 -> 1 is the claim: a concurrent adopter's guard fails, and it falls through to its own workspace.
    adopted = await workspaces.patch_if(
        install_id,
        patch={"access": Access(owners=[user.id], rev=1).model_dump(mode="json")},
        where={("access", "rev"): [0], ("access", "public"): [False]},
    )
    return install_id if adopted is not None else None


def _is_users_own(row: Workspace, user: User) -> bool:
    return row.access.owners == [user.id] and not row.access.grants and not row.access.public


async def _create_user_default(
    storage_provider: Any, workspace_registry: Any, user: User, workspace_id: str, template_id: str | None,
) -> str:
    """Create ``workspace_id`` and its row owned by ``user``; returns the id used.

    An existing row is adopted only when it is the user's alone and private; otherwise ``-1``, ``-2``... is tried.
    """
    from primer.access.person import Person
    from primer.api.registries.workspace_registry import new_workspace_row
    from primer.bootstrap.defaults import RESERVED_LOCAL_WORKSPACE_TEMPLATE
    from primer.model.access import Access
    from primer.model.except_ import ConflictError
    from primer.model.workspace import WorkspaceTemplate

    workspaces = storage_provider.get_storage(Workspace)
    base, n = workspace_id, 0
    while (row := await workspaces.get(workspace_id)) is not None:
        if _is_users_own(row, user):
            return workspace_id
        logger.warning(
            "prime: a workspace holding the user's default id is not theirs alone; not adopted",
            extra={"workspace_id": workspace_id, "user_id": user.id, "owners": row.access.owners},
        )
        n += 1
        workspace_id = f"{base}-{n}"
    wanted = template_id or RESERVED_LOCAL_WORKSPACE_TEMPLATE
    template = await storage_provider.get_storage(WorkspaceTemplate).get(wanted)
    if template is None:
        raise NotFoundError(f"WorkspaceTemplate {wanted!r} does not exist")
    # As the user the workspace is made for: the template's provider must be usable by them and a document mount is read as them (access-control P4).
    live = await workspace_registry.materialise(
        template=template, workspace_id=workspace_id, person=Person(user.id, user.role),
    )
    try:
        await workspaces.create(
            new_workspace_row(
                workspace_id=workspace_id, template=template, overrides=None, live=live, access=Access.owned_by(user.id),
            )
        )
    except ConflictError:
        row = await workspaces.get(workspace_id)
        if row is None or not _is_users_own(row, user):
            raise
        logger.debug("prime: user default workspace row created concurrently", extra={"workspace_id": workspace_id})
        return workspace_id
    logger.info("prime: created a user's default workspace", extra={"workspace_id": workspace_id, "user_id": user.id})
    return workspace_id


def main_session_id(workspace_id: str, n: int) -> str:
    """``sess-<workspace id>-main-<n>``: never a route-made id, and concurrent callers pick the same one, so only one
    wins the create and the other's ``ConflictError`` says the slot is taken.
    """
    return f"sess-{workspace_id}-main-{n}"


async def ensure_main_primer_session(
    storage_provider: Any,
    *,
    workspace_id: str,
    initiated_by: "PrincipalRef",
    session_deps: "SessionFactoryDeps | None" = None,
) -> tuple["WorkspaceSession", bool]:
    """The caller's own open primer session on the workspace, created as the caller when they have none.

    Returns ``(row, created)``; raises :class:`AgentNotSeededError` (404) while the primer agent is not seeded.

    * "The caller" is the principal's type and id only; of their open primer sessions the most recently active wins.
    * A role change keeps the session, and its runs execute at the current role, which caps the recorded rank.
    * A new session is named ``main`` and ``initiated_by`` the caller with their role, so it clears exactly their rank.
    * The create of :func:`main_session_id` is the claim: a concurrent loser re-reads and takes the next free ``n``.
    """
    from primer.model.agent import Agent
    from primer.model.except_ import ConflictError
    from primer.model.storage import FieldRef, OffsetPage, Op, Predicate, Value
    from primer.model.workspace_session import (
        AgentSessionBinding,
        SessionStatus,
        WorkspaceSession,
    )
    from primer.workspace.session_factory import (
        SessionFactoryDeps,
        create_session,
    )

    def _is_callers_open_primer(row: WorkspaceSession) -> bool:
        return (
            row.workspace_id == workspace_id
            and row.status is not SessionStatus.ENDED
            and row.initiated_by is not None
            and (row.initiated_by.type, row.initiated_by.id) == (initiated_by.type, initiated_by.id)
            and getattr(row.binding, "agent_id", None) == RESERVED_PRIMER_AGENT
        )

    def _eq(field: str, value: str) -> Predicate:
        return Predicate(left=FieldRef(name=field), op=Op.EQ, right=Value(value=value))

    sessions = storage_provider.get_storage(WorkspaceSession)
    predicate = _eq("workspace_id", workspace_id)
    for part in (
        _eq("initiated_by.id", initiated_by.id),
        _eq("binding.agent_id", RESERVED_PRIMER_AGENT),
        Predicate(left=FieldRef(name="status"), op=Op.NE, right=Value(value=SessionStatus.ENDED.value)),
    ):
        predicate = Predicate(left=predicate, op=Op.AND, right=part)
    page = await sessions.find(predicate, OffsetPage(offset=0, length=_MAIN_SESSION_PAGE))
    candidates = [row for row in page.items if _is_callers_open_primer(row)]
    if candidates:
        newest = max(
            candidates, key=lambda row: (row.last_turn_at or row.created_at, row.created_at),
        )
        return newest, False

    if await storage_provider.get_storage(Agent).get(RESERVED_PRIMER_AGENT) is None:
        raise AgentNotSeededError(f"Agent {RESERVED_PRIMER_AGENT!r} does not exist")

    deps = session_deps or SessionFactoryDeps(
        storage_provider=storage_provider, claim_engine=None, scheduler=None, workspace_registry=None,
    )
    n = 1
    while True:
        candidate_id = main_session_id(workspace_id, n)
        try:
            row = await create_session(
                workspace_id=workspace_id,
                binding=AgentSessionBinding(agent_id=RESERVED_PRIMER_AGENT),
                initial_instructions=None,
                graph_input=None,
                auto_start=False,
                metadata=None,
                name=MAIN_SESSION_NAME,
                session_id=candidate_id,
                initiated_by=initiated_by,
                deps=deps,
            )
            logger.info(
                "prime: created the caller's main primer session",
                extra={"session_id": candidate_id, "workspace_id": workspace_id},
            )
            await _allocate_main_slot(storage_provider, deps, row)
            return row, True
        except ConflictError:
            existing = await sessions.get(candidate_id)
            if existing is not None and _is_callers_open_primer(existing):
                return existing, False
            n += 1


async def _allocate_main_slot(storage_provider: Any, deps: Any, row: Any) -> None:
    """Give the new main session its on-disk slot now. Not fatal: with no registry or an unreachable workspace, the slot
    is allocated when its first turn is built.
    """
    from primer.model.agent import Agent
    from primer.workspace.session_factory import ensure_agent_slot

    if deps.workspace_registry is None:
        return
    try:
        agent = await storage_provider.get_storage(Agent).get(RESERVED_PRIMER_AGENT)
        workspace = await deps.workspace_registry.get_workspace(row.workspace_id)
        if agent is not None and workspace is not None:
            await ensure_agent_slot(workspace, row, agent)
    except Exception:  # noqa: BLE001 - the row is made; the first turn allocates the slot if this could not
        logger.warning("prime: could not allocate the on-disk slot of %s now; its first turn will", row.id, exc_info=True)


def shipped_prime_agents_md() -> bytes:
    """The bytes of the instructions the platform ships for prime (``primer/bootstrap/prime_agents.md``, packaged with the code)."""
    return importlib.resources.files("primer.bootstrap").joinpath("prime_agents.md").read_bytes()


async def _has_instructions_file(workspace: Any) -> bool:
    """Whether ``agents.md`` or ``AGENTS.md`` is at the root, as any kind of entry. Only :class:`NotFoundError` means
    absent; other failures propagate, since writing beside an unseen ``AGENTS.md`` would shadow it.
    """
    from primer.workspace.instructions import AGENTS_MD_NAMES

    for name in AGENTS_MD_NAMES:
        try:
            await workspace.file_info(name)
        except NotFoundError:
            continue
        return True
    return False


async def ensure_prime_agents_md(storage_provider: Any, *, workspace_registry: Any) -> bool:
    """Write the shipped instructions as the default workspace's ``agents.md`` when it has neither instructions file.

    ``True`` only when this call wrote it. ``False``, with nothing written, when there is no registry, default
    workspace, row or backend, when either file is there, and on a platform error or timeout (one WARNING; the next boot
    tries again). Other exceptions propagate. A check that fails or times out never reads as "absent". Each step is
    bounded by :data:`PRIME_AGENTS_MD_CHECK_TIMEOUT_S`.
    """
    if workspace_registry is None:
        return False
    workspace_id = await resolve_default_workspace_id(storage_provider)
    if workspace_id is None:
        return False
    if await storage_provider.get_storage(Workspace).get(workspace_id) is None:
        return False
    timeout = PRIME_AGENTS_MD_CHECK_TIMEOUT_S
    try:
        async with asyncio.timeout(timeout) as bound:
            workspace = await workspace_registry.get_workspace(workspace_id)
            present = await _has_instructions_file(workspace)
    except NotFoundError as exc:
        logger.warning(
            "prime: the default workspace could not be reached; its agents.md is seeded at a later boot: %s", exc,
            extra={"workspace_id": workspace_id},
        )
        return False
    except PrimerError as exc:
        logger.warning(
            "prime: checking the default workspace %r for agents.md or AGENTS.md failed; nothing was written, the next boot tries "
            "again: %s: %s", workspace_id, type(exc).__name__, exc,
        )
        return False
    except TimeoutError:
        if not bound.expired():
            raise
        logger.warning(
            "prime: reaching the default workspace %r and checking it for agents.md or AGENTS.md took longer than %g seconds; "
            "nothing was written, the next boot tries again", workspace_id, timeout,
        )
        return False
    if present:
        return False
    try:
        async with asyncio.timeout(timeout) as bound:
            await workspace.write_file(PRIME_AGENTS_MD, shipped_prime_agents_md())
    except PrimerError as exc:
        logger.warning(
            "prime: writing agents.md to the default workspace %r failed; the next boot tries again: %s: %s",
            workspace_id, type(exc).__name__, exc,
        )
        return False
    except TimeoutError:
        if not bound.expired():
            raise
        logger.warning(
            "prime: writing agents.md to the default workspace %r took longer than %g seconds; the write may still land (with "
            "the same shipped bytes), and the next boot checks again", workspace_id, timeout,
        )
        return False
    logger.info("prime: wrote the shipped agents.md to the default workspace", extra={"workspace_id": workspace_id})
    return True


async def _upper_case_beside(workspace: Any) -> str | None:
    """``"AGENTS.md"`` when such an entry is at the root (one the backend refuses to describe counts too), else
    ``None``. Other failures propagate, so a reset that cannot tell writes nothing.
    """
    from primer.model.except_ import BadRequestError
    from primer.workspace.instructions import AGENTS_MD_NAMES

    name = AGENTS_MD_NAMES[1]
    try:
        await workspace.file_info(name)
    except NotFoundError:
        return None
    except BadRequestError:
        return name
    return name


async def reset_prime_agents_md(storage_provider: Any, *, workspace_registry: Any) -> dict[str, object]:
    """Overwrite the default workspace's ``agents.md`` with the shipped instructions: the one path that rewrites it.

    Admin-only at the callers (the tool also refuses a session outside the default workspace). Only the shipped bytes
    and only ``agents.md`` are written. Both backend steps are bounded; past that it raises
    :class:`WorkspaceUnreachableError` (503).

    Returns ``{"workspace_id", "path", "bytes", "shadows"}``; ``shadows`` names an ``AGENTS.md`` the loader now ignores.
    Raises :class:`NotFoundError` when there is no default workspace; other backend errors propagate.
    """
    workspace_id = await resolve_default_workspace_id(storage_provider)
    if workspace_id is None:
        raise NotFoundError("no default workspace is recorded")
    timeout = PRIME_AGENTS_MD_CHECK_TIMEOUT_S
    try:
        async with asyncio.timeout(timeout) as bound:
            workspace = await workspace_registry.get_workspace(workspace_id)
            shadows = await _upper_case_beside(workspace)
    except TimeoutError:
        if not bound.expired():
            raise
        raise WorkspaceUnreachableError(
            f"the default workspace {workspace_id!r} did not answer within {timeout:g} seconds; nothing was written"
        ) from None
    shipped = shipped_prime_agents_md()
    try:
        async with asyncio.timeout(timeout) as bound:
            await workspace.write_file(PRIME_AGENTS_MD, shipped)
    except TimeoutError:
        if not bound.expired():
            raise
        raise WorkspaceUnreachableError(
            f"writing agents.md to the default workspace {workspace_id!r} did not finish within {timeout:g} seconds; the write "
            "may still land (with the same shipped bytes)"
        ) from None
    logger.info("prime: reset agents.md to the shipped version", extra={"workspace_id": workspace_id})
    return {"workspace_id": workspace_id, "path": PRIME_AGENTS_MD, "bytes": len(shipped), "shadows": shadows}


__all__ = [
    "MAIN_SESSION_NAME",
    "PRIME_AGENTS_MD",
    "PRIME_AGENTS_MD_CHECK_TIMEOUT_S",
    "adopt_legacy_default_workspace",
    "ensure_main_primer_session",
    "ensure_prime_agents_md",
    "main_session_id",
    "record_default_workspace_id",
    "reset_prime_agents_md",
    "resolve_default_workspace_id",
    "shipped_prime_agents_md",
]
