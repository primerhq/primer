"""Migration 55: the stored Primer row learns that an answer can hold cards, charts, tables and suggested replies.

A row whose description, prompt and tools still equal the definition it replaces is re-stamped to the current one.
An edited row is left as it is, with one INFO line.
"""

from __future__ import annotations

from typing import Any

from primer.int.storage_provider import StorageProvider
from primer.storage.migrations._primer_row import Agent, change_primer_row, current_definition, digest, is_current

#: :func:`digest` of the definition this replaces.
_REPLACED = "5ce6106f4729a41739cef43eaf44f1a7d5a24397ce877562f87f9f86d3d4a1f6"


def _changes(row: Agent) -> dict[str, Any] | None:
    if is_current(row):
        return {}
    return current_definition() if digest(row) == _REPLACED else None


class M055PrimerRichAnswers:
    """Move the unedited primer row to the definition that knows the parts of an answer."""

    version = 55
    description = "Move the unedited primer row to the prompt with rich answers"

    async def apply(self, sp: StorageProvider) -> None:
        await change_primer_row(sp, _changes)


__all__ = ["M055PrimerRichAnswers"]
