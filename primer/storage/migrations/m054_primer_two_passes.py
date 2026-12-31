"""Migration 54: the stored Primer row learns to work in two passes, with ten finish checks.

A row whose description, prompt and tools still equal the definition it replaces is re-stamped to the current one.
An edited row is left as it is, with one INFO line. The step count moves only from the old default, and only on a row
whose definition is unedited.
"""

from __future__ import annotations

from typing import Any

from primer.int.storage_provider import StorageProvider
from primer.storage.migrations._primer_row import Agent, change_primer_row, current_definition, digest, is_current

#: :func:`digest` of the definition this replaces.
_REPLACED = "ff06651c6706fa7fb6f829c5a1c3c2c7ddae29d0471ca3b7db8ad2f00d58d61f"
_OLD_STEPS, _NEW_STEPS = 1, 10


def _changes(row: Agent) -> dict[str, Any] | None:
    if is_current(row):
        wanted: dict[str, Any] = {}  # migration 51 moves a 1.0 row to the current prompt: its steps are still old
    elif digest(row) == _REPLACED:
        wanted = current_definition()
    else:
        return None
    if row.turn_continuation_steps == _OLD_STEPS:
        wanted["turn_continuation_steps"] = _NEW_STEPS
    return wanted


class M054PrimerTwoPasses:
    """Move the unedited primer row to the two-pass definition."""

    version = 54
    description = "Move the unedited primer row to the two-pass prompt"

    async def apply(self, sp: StorageProvider) -> None:
        await change_primer_row(sp, _changes)


__all__ = ["M054PrimerTwoPasses"]
