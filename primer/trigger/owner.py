"""Who a trigger-fired run runs as: the subscription's ``owner``, ranked by the LOWER of its role and the trigger owner's.

Roles are re-read at fire time, capped by the recorded one (a later promotion needs a re-save). An unresolvable trigger owner
ranks at most ``user``; an unresolvable subscription owner refuses the fire. A row with no owner ranks ``user``; ``system``
stays ``system``. Details: docs/dev/subsystems/triggers.md.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from primer.authz import _ROLE_RANK, may_drive, principal_rank, rank_label
from primer.events.redaction import MASK
from primer.model.principal import PrincipalRef
from primer.model.trigger import Subscription, Trigger

logger = logging.getLogger(__name__)

#: The rank an owner that cannot be resolved (or a row with no owner) is held to.
_FAIL_CLOSED_ROLE = "user"


def _lower(a: str | None, b: str | None) -> str | None:
    """The lower-ranked of two roles; an unranked role (``None`` or unknown) is the lowest of all."""
    return a if _ROLE_RANK.get(a, -1) <= _ROLE_RANK.get(b, -1) else b


async def resolve_current_role(owner: PrincipalRef, storage_provider: Any) -> str | None:
    """The role ``owner`` holds now, capped by the recorded one; ``None`` if unresolvable, ``"system"`` for a system owner.

    The recorded role is a ceiling: a later promotion never raises a row. ``None``: deleted or disabled user, revoked or expired
    token, or a token whose user is gone. A session's creator is re-ranked by this at every run.
    """
    if owner.type == "system":
        return "system"
    user_id: str | None = None
    if owner.type == "user":
        user_id = owner.id
    elif owner.type == "api_token":
        from primer.model.api_token import ApiToken

        token = await storage_provider.get_storage(ApiToken).get(owner.id)
        expires = token.expires_at if token is not None else None
        if expires is not None and expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if token is not None and token.revoked_at is None and (expires is None or expires > datetime.now(timezone.utc)):
            user_id = token.user_id
    if user_id is not None:
        from primer.model.user import User

        user = await storage_provider.get_storage(User).get(user_id)
        if user is not None and not user.disabled:
            # The recorded role is a ceiling: never rank above what the owner held when the row was saved.
            return _lower(owner.role, user.role)
    return None


async def _current_role(owner: PrincipalRef | None, storage_provider: Any) -> str | None:
    """Like :func:`resolve_current_role`, capped at :data:`_FAIL_CLOSED_ROLE` when there is no owner or it cannot be resolved."""
    if owner is None:
        return _FAIL_CLOSED_ROLE
    role = await resolve_current_role(owner, storage_provider)
    if role is not None:
        return role
    logger.info(
        "trigger owner %s:%s could not be resolved; the fired run ranks at most %r",
        owner.type, owner.id, _FAIL_CLOSED_ROLE,
    )
    return _lower(owner.role, _FAIL_CLOSED_ROLE)


#: The ``error_code`` of a fresh-session fire refused because its subscription owner is gone.
OWNER_UNRESOLVABLE = "owner_unresolvable"


async def principal_is_gone(ref: PrincipalRef | None, storage_provider: Any) -> bool:
    """Whether a ``user`` or ``api_token`` principal can no longer be resolved. None, ``system`` and unattributed are not gone."""
    if ref is None or ref.type not in ("user", "api_token") or _unattributed(ref):
        return False
    return await resolve_current_role(ref, storage_provider) is None


async def unresolvable_subscription_owner(sub: Subscription, storage_provider: Any) -> str | None:
    """A reason to refuse a fresh-session fire whose subscription owner is gone, else ``None`` (no owner and ``system`` pass).

    The run would be theirs and be refused at its first turn, so no session is made and the subscription records the failure.
    """
    owner = sub.owner
    if not await principal_is_gone(owner, storage_provider):
        return None
    logger.warning(
        "trigger %s subscription %s: its owner %s can no longer be resolved; the fire starts no session",
        sub.trigger_id, sub.id, owner.type,
    )
    return (
        "the subscription's owner is deleted or disabled, or its API token was revoked or has expired; "
        "the fire starts no session (re-save the subscription as a current account)"
    )


async def principal_for_fire(sub: Subscription, storage_provider: Any) -> PrincipalRef:
    """The ``initiated_by`` of a run ``sub`` fires: its owner, ranked by the lower of its owner's and its trigger owner's roles.

    A page that made either of the two stays named, so the run may do no more than one the page starts itself.
    """
    trigger = await storage_provider.get_storage(Trigger).get(sub.trigger_id)
    trigger_owner = trigger.owner if trigger is not None else None
    artifact_id = next((o.artifact_id for o in (sub.owner, trigger_owner) if o is not None and o.artifact_id is not None), None)
    trigger_role = await _current_role(trigger_owner, storage_provider)
    sub_role = await _current_role(sub.owner, storage_provider)
    if sub_role == "system" and trigger_role == "system":
        return PrincipalRef.system().model_copy(update={"artifact_id": artifact_id})
    # A system side imposes no cap of its own; the other side decides.
    role = trigger_role if sub_role == "system" else sub_role if trigger_role == "system" else _lower(sub_role, trigger_role)
    owner = sub.owner
    if owner is None or owner.type == "system":
        return PrincipalRef(
            type="trigger", id=sub.trigger_id, display=sub.trigger_id, role=role, source="internal", artifact_id=artifact_id,
        )
    return owner.model_copy(update={"role": role, "artifact_id": artifact_id})


def _rank(ref: PrincipalRef | None) -> int:
    """How far ``ref`` reaches through the role floors (:func:`primer.authz.principal_rank`)."""
    return principal_rank(ref)


async def refuse_steer_above_fire(sub: Subscription, session: Any, storage_provider: Any) -> str | None:
    """A reason to refuse when the session ``sub`` would steer outranks the fire, else None.

    ``session_append`` and ``parked_session`` text runs at the session's own ``initiated_by``, so a lower fire must not drive it.
    """
    fire = await principal_for_fire(sub, storage_provider)
    target = getattr(session, "initiated_by", None)
    if may_drive(fire, target):
        return None
    reason = (
        f"the target session's rank ({_rank_label(target)}) outranks this fire's ({_rank_label(fire)}); "
        "a fire may only steer a session at or below its owners' rank"
    )
    logger.warning(
        "trigger %s subscription %s refused to steer session %s: %s", sub.trigger_id, sub.id, session.id, reason,
    )
    return reason


def _rank_label(ref: PrincipalRef | None) -> str:
    """The rank of ``ref`` in words, without naming who it is (the reason is stored on the subscription row)."""
    return rank_label(ref)


# Who may fire, change, delete or share a trigger is its ACCESS (primer.trigger.service), not the owners' rank; a fire still
# runs as the owners above, capped by their roles.


# Who may see or change a webhook trigger's token

#: What a caller who may not manage a webhook trigger sees in place of its token. A ``PUT`` body that sends it back keeps
#: the stored token.
WEBHOOK_TOKEN_MASK = MASK


def _unattributed(ref: PrincipalRef) -> bool:
    """``PrincipalRef.unattributed()`` stands for "nobody known", not for an identity: two of them are not the same actor."""
    unknown = PrincipalRef.unattributed()
    return (ref.type, ref.id) == (unknown.type, unknown.id)


async def _user_id_of(ref: PrincipalRef, storage_provider: Any) -> str | None:
    if _unattributed(ref):
        return None
    if ref.type == "user":
        return ref.id
    if ref.type == "api_token":
        from primer.model.api_token import ApiToken

        token = await storage_provider.get_storage(ApiToken).get(ref.id)
        return token.user_id if token is not None else None
    return None


async def may_manage_trigger(trigger: Trigger, caller: PrincipalRef | None, storage_provider: Any) -> bool:
    """True when ``caller`` may see and change ``trigger``'s secrets: an admin, system, or its owner.

    The token is the webhook's only credential and a POST drives runs at the owners' rank. The owner matches by underlying user at
    no lower role than recorded; no identity or unattributed may not. The role is the one the caller carries, so a long-running
    session keeps its start role.
    """
    return await _may_manage_owner(trigger.owner, caller, storage_provider)


async def _may_manage_owner(owner: PrincipalRef | None, caller: PrincipalRef | None, storage_provider: Any) -> bool:
    if caller is None or caller.artifact_id is not None:    # a page reads a trigger, never what opens it
        return False
    if caller.type == "system" or _ROLE_RANK.get(caller.role, -1) >= _ROLE_RANK["admin"]:
        return True
    if owner is None or owner.type == "system":
        return False
    if _ROLE_RANK.get(caller.role, -1) < _ROLE_RANK.get(owner.role, -1):
        return False
    caller_user = await _user_id_of(caller, storage_provider)
    return caller_user is not None and caller_user == await _user_id_of(owner, storage_provider)


async def view_for(row: Trigger | Subscription, caller: PrincipalRef | None, storage_provider: Any) -> dict:
    """The JSON a read serves ``caller``: unless they may manage the row, the token is masked and the owner is ``display``/``role``."""
    body = row.model_dump(mode="json")
    if await _may_manage_owner(row.owner, caller, storage_provider):
        return body
    if isinstance(row, Trigger) and row.config.kind == "webhook":
        body["config"]["token"] = WEBHOOK_TOKEN_MASK
    if body.get("owner") is not None:
        body["owner"] = {"display": body["owner"]["display"], "role": body["owner"]["role"]}
    return body


async def same_owner(a: PrincipalRef | None, b: PrincipalRef | None, storage_provider: Any) -> bool:
    """Whether two owner refs name the same actor: the same type and id, or the same underlying user (a token resolves to
    its user). The role is not identity."""
    if a is None or b is None or _unattributed(a) or _unattributed(b):
        return False
    if (a.type, a.id) == (b.type, b.id):
        return True
    user_a = await _user_id_of(a, storage_provider)
    return user_a is not None and user_a == await _user_id_of(b, storage_provider)


__all__ = [
    "OWNER_UNRESOLVABLE",
    "WEBHOOK_TOKEN_MASK",
    "principal_is_gone",
    "unresolvable_subscription_owner",
    "resolve_current_role",
    "may_manage_trigger",
    "principal_for_fire",
    "view_for",
    "refuse_steer_above_fire",
    "same_owner",
]
