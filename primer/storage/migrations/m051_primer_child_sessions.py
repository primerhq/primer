"""Migration 51: the stored Primer row learns to hand off work as child sessions.

A row whose description, prompt and tools still equal the definition 1.0 seeded is re-stamped to the current one.
An edited row is left as it is, with one INFO line.
"""

from __future__ import annotations

from typing import Any

from primer.int.storage_provider import StorageProvider
from primer.storage.migrations._primer_row import Agent, change_primer_row, current_definition, digest, is_current

#: :func:`digest` of the definition every 1.0 release seeded.
_SEEDED_1_0 = "a234b2d2df9a6083c0dc6b960a8f5a950df7866abeb39fde56b1e7f583f37aa7"


def _changes(row: Agent) -> dict[str, Any] | None:
    if is_current(row):
        return {}
    return current_definition() if digest(row) == _SEEDED_1_0 else None


class M051PrimerChildSessions:
    """Move the unedited primer row to the child-sessions definition."""

    version = 51
    description = "Move the unedited primer row to the child-sessions prompt"

    async def apply(self, sp: StorageProvider) -> None:
        await change_primer_row(sp, _changes)


__all__ = ["M051PrimerChildSessions"]
