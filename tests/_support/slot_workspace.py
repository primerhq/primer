"""The session test's workspace fake with a session slot."""

from __future__ import annotations

from tests._support.fake_workspaces import FakeWorkspaceIO


class Slot:
    async def reopen(self) -> None: ...

    async def append_instruction(self, content, *, extra_parts=None) -> None: ...


class SlotWorkspace(FakeWorkspaceIO):
    async def get_session(self, session_id):
        return Slot()
