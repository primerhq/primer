"""The Person behind a caller. Access decisions never run against a raw principal.

An ``api_token`` actor is the user who owns the token. ``admin`` and the auth-off ``system`` principal act as ``admin``;
a live request with no actor acts as ``restricted``; a missing or unattributed ref acts as ``user`` with no ``user_id``,
so only public rows read.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import Request

from primer.model.principal import ActorRef, Principal, PrincipalRef
from primer.model.user import User

if TYPE_CHECKING:
    from primer.model.yield_ import ToolContext


@dataclass(frozen=True)
class Person:
    """The user an access decision runs against, plus their role."""

    user_id: str | None
    role: str
    #: The page that acts as them, when one does. It may do less: no secret by name, and nothing :mod:`primer.artifacts.never` lists.
    artifact_id: str | None = None

    @property
    def is_admin(self) -> bool:
        """Admins and the system principal (auth disabled) clear every gate."""
        return self.role in ("admin", "system")

    @property
    def is_full_user(self) -> bool:
        """A user who may read public/shared rows; ``restricted`` may not."""
        return self.role in ("user", "admin", "system")


def person_from_request(request: Request) -> Person:
    """Derive the acting person from a live request's actor principal."""
    actor = getattr(request.state, "actor", None)
    if actor is None:
        # Auth enabled but nobody authenticated: the onboarding gate.
        return Person(None, "restricted")
    if actor.type == "system":
        # Auth-disabled install: the synthetic system principal acts.
        return Person(None, "system", actor.artifact_id)
    return Person(actor.user_id, actor.role or "user", actor.artifact_id)


def person_from_ref(ref: PrincipalRef | None) -> Person:
    """Derive the acting person from a persisted initiator projection."""
    if ref is None or ref.id == "unattributed":
        # The unattributed() stand-in names nobody: no user, no visibility.
        return Person(None, "user")
    if ref.type == "system":
        return Person(None, "system", ref.artifact_id)
    user_id = ref.user_id
    if user_id is None and ref.type == "user":
        # Legacy row persisted before Principal carried user_id: the ref's
        # own id IS the user id.
        user_id = ref.id
    return Person(user_id, ref.role or "user", ref.artifact_id)


def person_for_tool(ctx: "ToolContext | None") -> Person:
    """The person behind a tool call or listing, first match: the ``ToolContext``'s run initiator; an unattributed
    delegated run with no context; the acting person; the MCP request's actor. Nothing known reads only public rows.
    """
    if ctx is not None:
        return person_from_ref(ctx.initiated_by)
    from primer.agent.invoke import _RUN_ID  # lazy: the agent package imports this one
    from primer.access.acting import acting_person
    from primer.mcp.server import current_actor  # lazy: the MCP server module is heavy and optional on this path

    # A subagent started over MCP carries no context, and its run is not the MCP person's act: it is unattributed and
    # reads only public rows. This is checked BEFORE the acting person.
    if _RUN_ID.get() is not None:
        return Person(None, "user")
    acting = acting_person()
    if acting is not None:
        return acting
    actor = current_actor.get()
    if actor is None:
        return Person(None, "user")
    if actor.type == "system":
        return Person(None, "system")
    return Person(actor.user_id, actor.role or "user")


def identity_doc(principal_or_ref: Principal | PrincipalRef | None, actor: ActorRef | None, *, username: str | None = None) -> dict[str, Any]:
    """The ``{user, actor}`` identity an approval input carries.

    ``user`` is the person as :func:`person_from_ref` reads it (``name`` is ``username``, else the ref's display); the
    system principal is ``system`` throughout; ``actor`` is ``None`` when no agent, graph or user acts.
    """
    person = person_from_ref(principal_or_ref)
    if person.role == "system":
        user = {"id": "system", "name": "system", "role": "system"}
    else:
        name = (username or getattr(principal_or_ref, "display", None)) if person.user_id is not None else None
        user = {"id": person.user_id, "name": name, "role": person.role}
    return {"user": user, "actor": actor.model_dump() if actor is not None else None}


def direct_actor(principal: Principal | None) -> ActorRef | None:
    """The actor of a direct (MCP) call: the person themselves (a token's owner), or ``system`` on an auth-disabled install."""
    if principal is None:
        return None
    if principal.type == "system":
        return ActorRef(kind="system", id="system")
    return ActorRef(kind="user", id=principal.user_id or principal.id)


async def gate_identity(principal_or_ref: Principal | PrincipalRef | None, actor: ActorRef | None, storage_provider: Any) -> dict[str, Any]:
    """:func:`identity_doc` for an approval gate that fires: an API token names only itself, so its owner's username is read from the User row."""
    username = None
    if principal_or_ref is not None and principal_or_ref.type == "api_token" and principal_or_ref.user_id and storage_provider is not None:
        row = await storage_provider.get_storage(User).get(principal_or_ref.user_id)
        username = getattr(row, "username", None)
    return identity_doc(principal_or_ref, actor, username=username)


async def tool_identity(ctx: "ToolContext | None", storage_provider: Any) -> dict[str, Any]:
    """:func:`gate_identity` of a tool call, read as :func:`person_for_tool` reads the person: the run's person and actor from the
    ``ToolContext``, else the MCP request's actor acting directly."""
    if ctx is not None:
        return await gate_identity(ctx.initiated_by, ctx.actor, storage_provider)
    from primer.mcp.server import current_actor  # lazy: the MCP server module is heavy and optional on this path

    actor = current_actor.get()
    return await gate_identity(actor, direct_actor(actor), storage_provider)
