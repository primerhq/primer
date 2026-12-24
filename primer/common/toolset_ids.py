"""The retired ``_system``-style toolset ids and their current names; the registry resolves both to one toolset.

Anything keyed on a toolset id, the approval gate above all, must treat the spellings as one, or a policy on one misses
calls under the other. No imports, so ``primer.agent`` can use it.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

# Backward-compat: the ids that shipped before the underscore-prefix convention was retired, each with the id the registry resolves it to. Remove an entry after a
# deprecation window (when the operator-saved configs have been re-saved).
TOOLSET_ID_ALIASES: Mapping[str, str] = MappingProxyType({
    "_system": "system",
    "_workspaces": "workspaces",
    "_search": "search",
    "_misc": "misc",
})


def canonical_toolset_id(toolset_id: str) -> str:
    """The current id for ``toolset_id``; the approval gate looks a policy up under the id the call RUNS under."""
    return TOOLSET_ID_ALIASES.get(toolset_id, toolset_id)


def toolset_id_spellings(toolset_id: str) -> tuple[str, ...]:
    """Every spelling of the toolset, canonical first: rows stored under an alias are found by asking for each."""
    canonical = canonical_toolset_id(toolset_id)
    return (canonical, *(alias for alias, current in TOOLSET_ID_ALIASES.items() if current == canonical))


__all__ = ["TOOLSET_ID_ALIASES", "canonical_toolset_id", "toolset_id_spellings"]
