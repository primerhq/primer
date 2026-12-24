"""The protocol a kind of workspace answers to (``MachineWorkspaces`` keeps the record, locks and order of steps).

``check_policy`` runs before the first engine call and again right before the record write, with no await between.
``resolve`` raises for a silent sandbox, None only when absent. ``destroy`` returns only once the engine confirms it
gone. An unreachable engine is ``KindUnavailable``, an engine answer ``ConfigError``.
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
        """The kind's policy for one create; ``existing`` excludes this id. Returns a copy of the template and the
        sizes.
        """
        ...

    def check_switch(self) -> None:
        """Refuse when the owner switched this kind off, before the engine."""
        ...

    async def open_engine(self) -> None:
        """Open this kind's engine client without using it."""
        ...

    async def place(self) -> str:
        """Where this kind's workspaces are now, as the record keeps it (empty for one place); raises when unknown."""
        ...

    async def check_foreign(self, workspace_id: str) -> None:
        """Refuse the create when a name another process already holds, before anything is written or made."""
        ...

    async def resolve(self, workspace_id: str, record: WorkspaceRecord) -> object | None:
        """The live sandbox of a known id, or None when really absent; a silent one raises, never reads as gone."""
        ...

    async def create(
        self,
        workspace_id: str,
        params: CreateParams,
        *,
        checked: WorkspaceTemplate,
        sizes: WorkspaceResourceOverrides,
    ) -> CreateResult:
        """Make the workspace; *checked* and *sizes* come from the policy check, which every path runs first."""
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
