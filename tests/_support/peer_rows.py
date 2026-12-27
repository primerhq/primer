"""Reading the queued messages of a test world."""

from __future__ import annotations

from primer.model.storage import OffsetPage
from primer.model.workspace_session import PendingSessionMessage


async def pending_messages(world) -> list[PendingSessionMessage]:
    return list((await world.sp.get_storage(PendingSessionMessage).find(None, OffsetPage(offset=0, length=50))).items)
