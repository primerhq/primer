"""Migration 58: the saved canvases and the canvas settings are deleted. Nothing reads them since the canvas is gone."""

from __future__ import annotations

from pydantic import ConfigDict

from primer.int.storage_provider import StorageProvider
from primer.model.common import Identifiable
from primer.model.except_ import NotFoundError
from primer.storage.migrations._rows import iter_rows


class _Row(Identifiable):
    """Migration-local view: only the id is read."""

    model_config = ConfigDict(extra="allow")


# A class's name selects its storage table.
class SessionCanvas(_Row): ...


class CanvasSettings(_Row): ...


class M058DeleteCanvases:
    """Delete every row of the two canvas tables. The empty tables stay."""

    version = 58
    description = "Delete the saved canvases and the canvas settings"

    async def apply(self, sp: StorageProvider) -> None:
        for model in (SessionCanvas, CanvasSettings):
            rows = sp.get_storage(model)
            async for row in iter_rows(rows):
                try:
                    await rows.delete(row.id)
                except NotFoundError:
                    pass  # deleted since the read


__all__ = ["M058DeleteCanvases"]
