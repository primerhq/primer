"""Scheduler, claim engine and store fakes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from primer.claim.adapters.sessions import SessionClaimAdapter
from primer.claim.in_memory import InMemoryClaimEngine
from primer.int.claim import ClaimKind


class RecordingScheduler:
    def __init__(self) -> None:
        self.enqueued: list[str] = []

    async def enqueue(self, sid: str) -> None:
        self.enqueued.append(sid)


class RecordingClaimEngine:
    def __init__(self) -> None:
        self.upserts: list = []

    async def upsert(self, kind, entity_id, *, priority=100, next_attempt_at=None):
        self.upserts.append((kind, entity_id, priority))


class SilentScheduler:
    async def enqueue(self, session_id) -> None: ...


class TypedSilentScheduler:
    async def enqueue(self, session_id: str) -> None:
        return None


class SilentEngine:
    async def upsert(self, *args, **kwargs) -> None: ...


def build_session_engine(session_storage) -> InMemoryClaimEngine:
    return InMemoryClaimEngine(
        adapters={
            ClaimKind.SESSION: SessionClaimAdapter(session_storage=session_storage),
        },
    )


class NoopPersist:
    pass


class OneObjectStore:
    def __init__(self, obj: Any) -> None:
        self._obj = obj

    async def get(self, _id: str) -> Any:
        return self._obj


@dataclass
class SessionIds:
    workspace_id: str
    session_id: str
