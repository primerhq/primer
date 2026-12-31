"""Migration 56: the stored Primer row learns that a ``jsx live`` code block in an answer runs.

A row whose description, prompt and tools still equal the definition it replaces is re-stamped to the current one.
An edited row is left as it is, with one INFO line.
"""

from __future__ import annotations

from typing import Any

from primer.int.storage_provider import StorageProvider
from primer.storage.migrations._primer_row import Agent, change_primer_row, current_definition, digest, is_current

#: :func:`digest` of the definition this replaces.
_REPLACED = "5d0dd02eadebff9062d10dcdd0941a4b77fd1d43cb209cd1fe55ed3a6ae8271c"


def _changes(row: Agent) -> dict[str, Any] | None:
    if is_current(row):
        return {}
    return current_definition() if digest(row) == _REPLACED else None


class M056PrimerLiveBlocks:
    """Move the unedited primer row to the definition that knows about live blocks."""

    version = 56
    description = "Move the unedited primer row to the prompt with live blocks"

    async def apply(self, sp: StorageProvider) -> None:
        await change_primer_row(sp, _changes)


__all__ = ["M056PrimerLiveBlocks"]
