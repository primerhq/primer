"""Pydantic models for the self-repair subsystem.

* :class:`SelfRepairPreference` - singleton row at id
  :data:`SELF_REPAIR_PREFERENCE_ID`. Holds the remote action the operator
  chose for the self-repair loop (spec 5.5), one of
  :class:`RemoteAction`. Follows the :class:`ActiveWebSearchConfig`
  singleton pattern.
"""

from __future__ import annotations

from enum import Enum

from primer.model.common import Identifiable


class RemoteAction(str, Enum):
    """What the self-repair loop does once a fix is ready for upstream (spec 5.5)."""

    ASK = "ask"
    FORK_PULL_REQUEST = "fork_pull_request"
    ISSUE = "issue"
    NONE = "none"


class SelfRepairPreference(Identifiable):
    """Singleton row at id :data:`SELF_REPAIR_PREFERENCE_ID`.

    ``GET /v1/self_repair/preference`` reads this row; ``PUT`` replaces it.
    Bootstrap (at app lifespan) is the only path that initially creates the
    row; GET returns 503 ``subsystem_not_bootstrapped`` if missing.
    """

    remote_action: RemoteAction = RemoteAction.ASK


#: The reserved singleton id of the self-repair remote preference.
SELF_REPAIR_PREFERENCE_ID = "_self_repair_preference"


__all__ = [
    "RemoteAction",
    "SELF_REPAIR_PREFERENCE_ID",
    "SelfRepairPreference",
]
