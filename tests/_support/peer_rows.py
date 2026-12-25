"""Reading the peer messages and the queued messages of a test world."""

from __future__ import annotations

from primer.model.storage import OffsetPage
from primer.model.workspace_session import PeerMessage, PendingSessionMessage


async def peer_messages(world) -> list[PeerMessage]:
    return list((await world.sp.get_storage(PeerMessage).find(None, OffsetPage(offset=0, length=200))).items)


async def pending_messages(world) -> list[PendingSessionMessage]:
    return list((await world.sp.get_storage(PendingSessionMessage).find(None, OffsetPage(offset=0, length=50))).items)
