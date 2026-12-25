"""The per-tool ``required_role`` floor, shared by MCP dispatch and agent tool execution so the two cannot disagree.

Duck-typed on ``.type`` and ``.role``: a live ``Principal`` and its persisted ``PrincipalRef`` are judged alike.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from primer.model.except_ import PrimerError

if TYPE_CHECKING:
    from primer.model.principal import Principal, PrincipalRef


_ROLE_RANK = {"restricted": 0, "user": 1, "admin": 2}
#: The ``system`` principal's rank: above every role (:func:`principal_rank`).
_SYSTEM_RANK = len(_ROLE_RANK)


def principal_rank(ref: "Principal | PrincipalRef | None") -> int:
    """How far ``ref`` reaches when it acts on a run someone else started: system above admin above user above
    restricted.

    A session runs at its creator's rank, so whoever drives it must rank at least as high. ``None`` ranks as an ordinary
    ``user``, never as the system; a missing or unknown role ranks below ``restricted`` and loses every comparison.
    """
    if ref is None:
        return _ROLE_RANK["user"]
    if ref.type == "system":
        return _SYSTEM_RANK
    return _ROLE_RANK.get(ref.role, -1)


def same_principal(a: "Principal | PrincipalRef | None", b: "Principal | PrincipalRef | None") -> bool:
    """Whether two refs name the same account or API token (type and id; the role is not identity). ``None``, the system
    principal and the unattributed stand-in are never the same as anything.
    """
    if a is None or b is None or a.type not in ("user", "api_token"):
        return False
    if (a.type, a.id) == ("user", "unattributed"):
        return False
    return (a.type, a.id) == (b.type, b.id)


def may_drive(
    actor: "Principal | PrincipalRef | None",
    target_creator: "Principal | PrincipalRef | None",
    *,
    own_session: bool = False,
) -> bool:
    """Whether ``actor`` may act on a session ``target_creator`` started (steer, restart, cancel, resume and the like):
    it must rank at least as high.

    This is a trigger fire's rule; messages and tools from another session ask the caller's level on the workspace
    instead. ``None`` ranks as ``user``, and an admin may act on a session recorded as ``system``. ``own_session`` lets
    a live request, never a run, always act on a session its own account or token started.
    """
    actor_rank = principal_rank(actor)
    if actor_rank == _ROLE_RANK["admin"]:
        actor_rank = _SYSTEM_RANK
    if actor_rank >= principal_rank(target_creator):
        return True
    return own_session and same_principal(actor, target_creator)


#: The refusal a person or an API client reads when :func:`may_drive` says no: fixed, so it names neither the session's creator nor its rank.
OUTRANKED_MESSAGE = (
    "this session runs at a higher rank than you; you may act on a session only when it runs at or below your own rank"
)


#: What a refused run records (the ERROR record's ``message``, and the code): fixed, so it names nobody.
RUN_REFUSED_MESSAGE = "this session's creator can no longer run it"
RUN_REFUSED_CODE = "run_refused"


#: What a run refused because its person lost full access to the session's workspace records (access-control P2): fixed, so it names nobody.
WORKSPACE_ACCESS_REVOKED_MESSAGE = "the person this turn runs as no longer has full access to this workspace"
WORKSPACE_ACCESS_REVOKED_CODE = "workspace_access_revoked"


class RunRefused(PrimerError):
    """A run refused because its creator no longer resolves (user deleted or disabled, token revoked or expired).

    It does not execute at any rank: the turn or resume ends ``failed``, with an ERROR record carrying
    ``record_message`` and ``record_code``.
    """

    record_message: str = RUN_REFUSED_MESSAGE
    record_code: str = RUN_REFUSED_CODE


class WorkspaceAccessRevoked(RunRefused):
    """A run refused because its person no longer holds full on the session's workspace: it stops the next turn and
    every resume, as a deleted account does.
    """

    record_message = WORKSPACE_ACCESS_REVOKED_MESSAGE
    record_code = WORKSPACE_ACCESS_REVOKED_CODE


#: The ``last_turn_error.code`` of a turn refused because its person may not use its model profile.
PROFILE_UNUSABLE_CODE = "model_profile_unusable"


class ProfileUnusable(PrimerError):
    """The turn's model profile (or an LLM provider it resolves to) is not usable by the person the turn runs as.

    It fails the TURN, never the session, so a peer without the grant cannot end the owner's session by steering it: the
    session is paused with its park kept, and ``/resume`` re-runs the turn once use is granted.
    """

    def __init__(self, profile_id: str) -> None:
        super().__init__(
            f"model profile {profile_id!r} is not available to the person this turn runs as; an admin can grant its use",
            code=PROFILE_UNUSABLE_CODE,
        )
        self.profile_id = profile_id


def rank_label(ref: "Principal | PrincipalRef | None") -> str:
    """The rank of ``ref`` in words, never who it is: for text stored on a row or handed to another agent."""
    if ref is None:
        return "user (unattributed)"
    return "system" if ref.type == "system" else str(ref.role)


def _role_allows(actor: "Principal | PrincipalRef | None", need: str) -> bool:
    """Whether ``actor`` may invoke a tool needing role ``need``; keyed on ``type``, never ``source``.

    Only ``system`` always passes. A ``trigger`` or ``api_token`` actor is ranked by role like any other. A missing
    actor, an unknown role or an unknown ``need`` fails closed.
    """
    if actor is None:
        return False
    if actor.type == "system":
        return True
    return _ROLE_RANK.get(actor.role, -1) >= _ROLE_RANK.get(need, 99)


__all__ = ["OUTRANKED_MESSAGE", "PROFILE_UNUSABLE_CODE", "ProfileUnusable", "RUN_REFUSED_CODE", "RUN_REFUSED_MESSAGE", "WORKSPACE_ACCESS_REVOKED_CODE", "WORKSPACE_ACCESS_REVOKED_MESSAGE", "RunRefused", "WorkspaceAccessRevoked", "_ROLE_RANK", "_role_allows", "may_drive", "principal_rank", "rank_label", "same_principal"]
