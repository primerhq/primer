"""Which sessions a trigger subscription may start or feed: its owner must hold full on the target's workspace.

Checked at save (refused as a missing target, so ids are not confirmed) and at every fire (``target_out_of_reach``). No owner:
nothing is checked at save and the fire is refused. Trigger tools answer a trigger or subscription that targets a workspace
the caller holds no full on as unknown. Details: docs/dev/subsystems/triggers.md.
"""

from __future__ import annotations

import logging
from typing import Any

from primer.access.person import Person, person_for_tool, person_from_ref
from primer.access.policy import level_of
from primer.access.workspaces import workspace_level
from primer.model.access import LEVEL_RANK, AccessLevel
from primer.model.principal import PrincipalRef
from primer.model.storage import OffsetPage
from primer.model.trigger import Trigger
from primer.model.trigger import (
    AgentFreshSubConfig,
    GraphFreshSubConfig,
    ParkedSessionSubConfig,
    ResumeFailedSubConfig,
    SessionAppendSubConfig,
    Subscription,
)
from primer.model.workspace import Workspace
from primer.model.workspace_session import WorkspaceSession
from primer.storage.q import Q

logger = logging.getLogger(__name__)

#: The ``error_code`` of a fire refused because its target is outside the reach recorded on its subscription.
TARGET_OUT_OF_REACH = "target_out_of_reach"

# The most rows one storage query can return (OffsetPage.length is capped at 200); a longer list is read in chunks.
_PAGE = 200


def _full(level: AccessLevel | None) -> bool:
    return level is not None and LEVEL_RANK[level] >= LEVEL_RANK[AccessLevel.FULL]


def _reach_target(config: Any) -> tuple[str | None, str | None] | None:
    """``(workspace_id, session_id)`` a subscription config is checked on: a workspace target acts as the fresh-session
    kinds, a session target as ``session_append``. ``None`` for a kind with no rule (refused, fail closed).
    """
    if isinstance(config, AgentFreshSubConfig | GraphFreshSubConfig):
        return config.workspace_id, None
    if isinstance(config, SessionAppendSubConfig | ParkedSessionSubConfig):
        return None, config.session_id
    if isinstance(config, ResumeFailedSubConfig):
        # The model validator keeps exactly one of the two set.
        return (config.workspace_id, None) if config.workspace_id is not None else (None, config.session_id)
    return None


def caller_scope(ctx: Any) -> Person | None:
    """The person a trigger tool call acts as (:func:`primer.access.person.person_for_tool`), or ``None`` for an admin (nothing is filtered)."""
    person = person_for_tool(ctx)
    return None if person.is_admin else person


async def _target_refusal(storage_provider: Any, person: Person, config: Any) -> str | None:
    """Why ``person`` may not target ``config``, else ``None``: they need full on the target workspace.

    A workspace or session they hold no full on, or a missing session, is refused in the words of a missing one.
    """
    from primer.session.peer_messages import REFUSE_NOT_FOUND

    target = _reach_target(config)
    if target is None:
        # A kind added later without a rule here is refused until it gets one (fail closed).
        return f"a {getattr(config, 'kind', '?')} subscription cannot be saved until its kind names a workspace its owner is checked on"
    workspace_id, session_id = target
    if workspace_id is not None:
        if _full(await workspace_level(storage_provider, person, workspace_id)):
            return None
        return f"Workspace {workspace_id!r} does not exist"
    row = await storage_provider.get_storage(WorkspaceSession).get(session_id)
    if row is not None and _full(await workspace_level(storage_provider, person, row.workspace_id)):
        return None
    return REFUSE_NOT_FOUND.format(session_id=session_id)


async def refuse_target_out_of_access(storage_provider: Any, owner: PrincipalRef | None, config: Any) -> str | None:
    """The refusal of ``config`` for an ``owner`` without full on its target, else ``None`` (a ``None`` owner refuses nothing)."""
    if owner is None:
        return None
    return await _target_refusal(storage_provider, person_from_ref(owner), config)


async def subscription_in_reach(storage_provider: Any, reach: Person | None, sub: Subscription) -> bool:
    """Whether ``reach`` may see or act on ``sub``; ``None`` (an admin) sees all. One out of reach reads as unknown."""
    return reach is None or await _target_refusal(storage_provider, reach, sub.config) is None


async def subscriptions_in_reach(
    storage_provider: Any, reach: Person | None, subs: list[Subscription],
) -> list[Subscription]:
    """The ``subs`` that pass :func:`subscription_in_reach`, in order, with one read per distinct session and workspace.

    A kind with no rule stays out (fail closed).
    """
    if reach is None or not subs:
        return list(subs)
    targets = [_reach_target(s.config) for s in subs]
    session_ids = sorted({t[1] for t in targets if t is not None and t[1] is not None})
    session_rows: dict[str, WorkspaceSession] = {}
    if session_ids:
        for start in range(0, len(session_ids), _PAGE):
            chunk = session_ids[start : start + _PAGE]
            page = await storage_provider.get_storage(WorkspaceSession).find(
                Q(WorkspaceSession).where_in("id", chunk).build(),
                OffsetPage(offset=0, length=len(chunk)),
            )
            session_rows.update({row.id: row for row in page.items})
    ws_ids = sorted(
        {t[0] for t in targets if t is not None and t[0] is not None}
        | {row.workspace_id for row in session_rows.values()}
    )
    ws_rows: dict[str, Workspace] = {}
    if ws_ids:
        for start in range(0, len(ws_ids), _PAGE):
            chunk = ws_ids[start : start + _PAGE]
            page = await storage_provider.get_storage(Workspace).find(
                Q(Workspace).where_in("id", chunk).build(),
                OffsetPage(offset=0, length=len(chunk)),
            )
            ws_rows.update({row.id: row for row in page.items})

    def _full_on(ws_id: str) -> bool:
        row = ws_rows.get(ws_id)
        return row is not None and _full(level_of(reach, row.access))

    out: list[Subscription] = []
    for sub, target in zip(subs, targets, strict=True):
        if target is None:
            continue  # a kind with no rule is refused, as the one-row version fails closed
        workspace_id, session_id = target
        if workspace_id is None:
            row = session_rows.get(session_id)
            workspace_id = row.workspace_id if row is not None else None
        if workspace_id is not None and _full_on(workspace_id):
            out.append(sub)
    return out


async def subscription_reaches_outside(storage_provider: Any, reach: Person | None, sub: Subscription) -> bool:
    """Whether ``sub`` targets a workspace ``reach`` holds no full on (asked of every subscription before update, fire, delete).

    A target session that is gone is not outside; a kind with no rule is (fail closed).
    """
    if reach is None:
        return False
    config = sub.config
    target = _reach_target(config)
    if target is not None and target[1] is not None:
        if await storage_provider.get_storage(WorkspaceSession).get(target[1]) is None:
            return False
    return await _target_refusal(storage_provider, reach, config) is not None


async def current_person(ref: PrincipalRef, storage_provider: Any) -> Person:
    """``ref`` now: its recorded role capped by the current one. An unresolvable owner keeps the recorded role."""
    from primer.trigger.owner import resolve_current_role

    recorded = person_from_ref(ref)
    role = await resolve_current_role(ref, storage_provider)
    return recorded if role is None else Person(recorded.user_id, "admin" if role == "system" else role)


async def owner_holds_full(sub: Subscription, storage_provider: Any, workspace_id: str) -> bool:
    """Whether ``sub``'s owner now holds full on ``workspace_id``: an admin (system) passes, no owner is False."""
    owner = sub.owner
    if owner is None:
        return False
    person = await current_person(owner, storage_provider)
    if person.is_admin:
        return True
    return _full(await workspace_level(storage_provider, person, workspace_id))


async def _refuse_lost_trigger_access(sub: Subscription, storage_provider: Any) -> str | None:
    """Why a fire must not run because someone lost access to its TRIGGER, else ``None``.

    The trigger's run-as owner must still hold FULL and the subscription's owner READ. Admin, system, unattributed and ownerless
    ones are not checked; a gone trigger is the caller's business.
    """
    trigger = await storage_provider.get_storage(Trigger).get(sub.trigger_id)
    if trigger is None:
        return None
    checks = (
        (trigger.owner, AccessLevel.FULL, "the trigger's run-as owner no longer has access; an owner must save it"),
        (
            sub.owner,
            AccessLevel.READ,
            "the owner of this subscription no longer has access to its trigger; the fire starts and feeds no session (re-save it from a user that does)",
        ),
    )
    for ref, need, reason in checks:
        if ref is None or ref.type == "system" or (ref.type, ref.id) == (PrincipalRef.unattributed().type, PrincipalRef.unattributed().id):
            continue
        person = await current_person(ref, storage_provider)
        if person.is_admin:
            continue
        held = level_of(person, trigger.access)
        if held is None or LEVEL_RANK[held] < LEVEL_RANK[need]:
            logger.warning("trigger %s subscription %s refused: %s", sub.trigger_id, sub.id, reason)
            return reason
    return None


async def refuse_fire_out_of_reach(sub: Subscription, storage_provider: Any) -> str | None:
    """Why a fire of ``sub`` may not start or feed its target, else ``None``.

    Refused when someone lost access to the trigger, ``sub.owner`` is missing or holds no full on the target workspace, or the
    kind has no rule (fail closed). A gone target session passes: the dispatcher reports it. Stored as ``last_fire_error``.
    """
    lost = await _refuse_lost_trigger_access(sub, storage_provider)
    if lost is not None:
        return lost
    owner = getattr(sub, "owner", None)
    if owner is None:
        logger.warning("trigger %s subscription %s refused: it has no owner; the fire starts and feeds no session", sub.trigger_id, sub.id)
        return "this subscription has no owner, so nobody can be checked on its target; the fire starts and feeds no session (re-save it)"
    # Judged by the role the owner holds NOW, capped by the recorded one.
    person = await current_person(owner, storage_provider)
    if person.is_admin:
        return None  # an admin or system owner reaches every workspace, one whose row is gone included (as require_session)
    reach_target = _reach_target(sub.config)
    if reach_target is None:
        target = None  # a kind with no rule here: refused (fail closed)
    else:
        workspace_id, session_id = reach_target
        if workspace_id is not None:
            target = workspace_id
        else:
            row = await storage_provider.get_storage(WorkspaceSession).get(session_id)
            if row is None:
                return None
            target = row.workspace_id
    level = await workspace_level(storage_provider, person, target) if target is not None else None
    if target is not None and _full(level):
        return None
    logger.warning(
        "trigger %s subscription %s refused: its owner %s holds no full on its target workspace %s; the fire starts and feeds no session",
        sub.trigger_id, sub.id, owner.display, target,
    )
    return (
        f"the owner of this subscription holds no full on its target workspace {target!r}; "
        "the fire starts and feeds no session (re-save it from a user that does)"
    )


__all__ = [
    "TARGET_OUT_OF_REACH",
    "caller_scope",
    "owner_holds_full",
    "refuse_fire_out_of_reach",
    "refuse_target_out_of_access",
    "subscription_in_reach",
    "subscription_reaches_outside",
]
