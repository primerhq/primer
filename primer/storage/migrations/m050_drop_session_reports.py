"""Migration 50: delete the subscriptions that reported a session's end.

Their sink kind, ``session_report``, no longer loads, so one stored row would fail every read of the subscriptions.
A child that is running across the upgrade sends no report.
"""

from __future__ import annotations

from typing import Any

from pydantic import ConfigDict, Field

from primer.int.storage_provider import StorageProvider
from primer.model.common import Identifiable
from primer.model.except_ import NotFoundError
from primer.storage.migrations._rows import iter_rows


class EventSubscription(Identifiable):  # noqa: N801 - name selects the storage table
    """Migration-local view with an open sink."""

    model_config = ConfigDict(extra="allow")

    sink: dict[str, Any] = Field(default_factory=dict)


class M050DropSessionReports:
    """Delete the session report subscriptions and their cursors."""

    version = 50
    description = "Delete the session report subscriptions"

    async def apply(self, sp: StorageProvider) -> None:
        subscriptions = sp.get_storage(EventSubscription)
        events = sp.get_event_store()
        async for row in iter_rows(subscriptions):
            if row.sink.get("kind") != "session_report":
                continue
            # The cursor first: a boot that stops between the two still finds the row and ends the job.
            await events.delete_cursor(row.id)
            try:
                await subscriptions.delete(row.id)
            except NotFoundError:
                pass


__all__ = ["M050DropSessionReports"]
