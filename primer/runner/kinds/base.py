"""The protocol one kind of workspace answers to: what ``MachineWorkspaces`` calls on a kind, and the rules a
driver must keep. The machine keeps the record, the per-id locks and the order of the steps.

- Policy first: ``check_policy`` runs before the first engine call and again right before the record write, with
  no await between that check and the write.
- ``resolve`` raises for a sandbox that exists but does not answer, and returns None only when it is really absent.
- ``destroy`` returns only when the engine confirms the workspace is gone; it raises otherwise. ``confirm_gone``
  answers the yes/no separately, for the failed-make path.
- Failures translate: an unreachable engine is ``KindUnavailable``, an engine answer is ``ConfigError``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from primer.model.runner import CreateParams, CreateResult
    from primer.model.workspace import WorkspaceResourceOverrides, WorkspaceTemplate
    from primer.runner.workspaces import WorkspaceRecord


class MachineKindDriver(Protocol):
    """What ``MachineWorkspaces`` calls on a kind. One driver per ``kind`` string."""

    def check_policy(
        self, params: CreateParams, *, existing: int
    ) -> tuple[WorkspaceTemplate, WorkspaceResourceOverrides]:
        """The kind's policy applied to one create, returning a copy of the template and the sizes. ``existing``
        counts the records that occupy a place, so a create of an id already held does not use up its own place."""
        ...

    def check_switch(self) -> None:
        """Refuse when the owner switched this kind off, before the engine."""
        ...

    async def open_engine(self) -> None:
        """Open this kind's engine client without using it."""
        ...

    async def place(self) -> str:
        """Where this kind's workspaces are on this machine now, as the record keeps it: two places that differ hold
        different workspaces. Empty for a kind with one place. Raises as the other calls do when it cannot tell."""
        ...

    async def check_foreign(self, workspace_id: str) -> None:
        """Refuse the create when a name another process already holds, before anything is written or made."""
        ...

    async def resolve(self, workspace_id: str, record: WorkspaceRecord) -> object | None:
        """The live sandbox for a known id, or None when it is really absent. A sandbox that exists but does not
        answer raises here, so a silent workspace is never read as "gone"."""
        ...

    async def create(
        self,
        workspace_id: str,
        params: CreateParams,
        *,
        checked: WorkspaceTemplate,
        sizes: WorkspaceResourceOverrides,
    ) -> CreateResult:
        """Make the workspace. *checked* and *sizes* are required: every path that makes one runs the policy check
        first and passes its result."""
        ...

    async def confirm_gone(self, workspace_id: str) -> bool:
        """Whether the engine confirms the workspace is gone. Raises when the engine cannot answer."""
        ...

    async def destroy(self, workspace_id: str) -> None:
        """Remove the workspace. Returns only when it is confirmed gone; raises otherwise, never a silent success."""
        ...

    async def runtime(self, workspace_id: str, record: WorkspaceRecord, env: dict[str, str]) -> tuple[str, str]:
        """The runtime URL and token for a known id, on this machine. Neither is ever logged."""
        ...

    async def available(self) -> str | None:
        """``None`` when this kind can run, else the reason it cannot (the machine's ``kinds()`` report)."""
        ...

    async def aclose(self) -> None:
        """End this kind's engine client (the runner shutting down)."""
        ...
