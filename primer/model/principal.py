"""Principal: the actor behind one request, put on ``scope.state.actor`` by the auth middleware and never persisted.

``scope.state.principal`` stays the bare username; RBAC reads ``actor``.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Principal(BaseModel):
    """Resolved identity + role behind a request.

    ``source`` records the auth channel that produced this principal:
    ``"local"`` for a password-login cookie session, the OIDC provider id
    (e.g. ``"okta"``) for an SSO-minted cookie session, or ``"internal"``
    for bearer-token / system (auth-disabled) callers. ``role`` is the
    RBAC role the request runs as, or ``None`` when unknown. ``user_id``
    is the user acting behind the actor: the user themselves on the
    cookie path, and the token's owner on the bearer path (access is
    decided by the owner, never by the token); ``None`` for the system
    principal.
    """

    type: Literal["user", "trigger", "api_token", "system"] = Field(
        ..., description="Kind of actor behind the request.",
    )
    id: str = Field(..., description="Stable id of the actor.")
    display: str = Field(..., description="Human-readable label for logs / UI.")
    role: str | None = Field(
        default=None, description="RBAC role the request runs as, when known.",
    )
    source: str = Field(
        ...,
        description=(
            "Auth channel: \"local\" (password login), an OIDC provider id "
            "(SSO login), or \"internal\" (bearer token / system)."
        ),
    )
    user_id: str | None = Field(
        default=None,
        description=(
            "Id of the user acting behind this actor: the user themselves "
            "on the cookie path, the token's owner on the bearer path. "
            "None for the system principal."
        ),
    )
    artifact_id: str | None = Field(
        default=None,
        description="The page the actor's request came from, when a page made it. It acts as the person and may do less.",
    )


class PrincipalRef(BaseModel):
    """Persisted PROJECTION of a :class:`Principal`.

    :class:`Principal` is a per-request value object that is NEVER
    persisted. When a run must record *who initiated it* on a durable
    row (``WorkspaceSession.initiated_by`` / ``Chat.initiated_by``) we
    store this small frozen projection instead, then re-hydrate it into
    ``ctx.identity`` on the async/worker side so the originating identity
    survives the boundary (a trigger-fired run stays a trigger). Carries
    no secrets: these fields are exposed as ``ctx.identity``.
    ``user_id`` is the user acting behind the actor (the token's owner
    for ``api_token`` rows, absent on legacy rows); ``None`` for system
    runs.
    """

    model_config = ConfigDict(frozen=True)

    type: Literal["user", "trigger", "api_token", "system"] = Field(
        ..., description="Kind of actor that initiated the run.",
    )
    id: str = Field(..., description="Stable id of the initiating actor.")
    display: str = Field(..., description="Human-readable label for logs / UI.")
    role: str | None = Field(
        default=None, description="RBAC role the run was initiated under, when known.",
    )
    source: str = Field(
        ..., description='Auth channel: "local" | "<oidc-provider-id>" | "internal".',
    )
    user_id: str | None = Field(
        default=None,
        description=(
            "Id of the user acting behind the actor: the token's owner "
            "for api_token rows, the user themselves for user rows. "
            "Absent on legacy rows; None for system runs."
        ),
    )
    artifact_id: str | None = Field(
        default=None,
        description="The page that started the run, when a page did. What such a run may never do: primer.artifacts.never.",
    )

    @classmethod
    def from_principal(cls, p: "Principal") -> "PrincipalRef":
        """Project a live :class:`Principal` into its persisted form."""
        return cls(
            type=p.type, id=p.id, display=p.display, role=p.role,
            source=p.source, user_id=p.user_id, artifact_id=p.artifact_id,
        )

    @classmethod
    def system(cls) -> "PrincipalRef":
        """The system principal: the fallback for a missing ``initiated_by`` and for auth-disabled or internal runs."""
        return cls(
            type="system", id="system", display="system", role=None,
            source="internal",
        )

    @classmethod
    def unattributed(cls) -> "PrincipalRef":
        """A run nobody can be named for: ranked as ``user``, so it never clears an admin floor as :meth:`system`
        does.
        """
        return cls(
            type="user", id="unattributed", display="unattributed",
            role="user", source="internal",
        )


class ActorRef(BaseModel):
    """The entity acting in a run: the innermost agent or graph, the user calling directly, or the system.

    It never adds access: every decision is the run's person's. It is carried beside the person so approval rules see who acts for them.
    """

    model_config = ConfigDict(frozen=True)

    kind: Literal["agent", "graph", "user", "system"]
    id: str


def person_ref(ref: PrincipalRef | None) -> PrincipalRef | None:
    """``ref`` if it names a person a turn may run as (user or token owner), else None, and callers keep the earlier
    ``turn_person``.
    """
    if ref is None or ref.type not in ("user", "api_token"):
        return None
    unknown = PrincipalRef.unattributed()
    return ref if (ref.type, ref.id) != (unknown.type, unknown.id) else None


__all__ = ["ActorRef", "Principal", "PrincipalRef", "person_ref"]
