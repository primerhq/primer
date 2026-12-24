"""The concrete workspace runtime and tools behind the contract in :mod:`primer.int.workspace`."""

from typing import TYPE_CHECKING

from primer.model.workspace import CommitInfo
from primer.workspace.session import AgentSession
from primer.workspace.tool import ToolCallContext, ToolResult, WorkspaceTool

if TYPE_CHECKING:
    from primer.workspace.factory import WorkspaceBackendFactory
    from primer.workspace.local import LocalWorkspace, LocalWorkspaceBackend
    from primer.workspace.local.cache import LocalTruncationStore, TruncatedOutput
    from primer.workspace.local.state import LocalStateRepo


# ToolCallContext refers to AgentSession by name; finalise the model now that it is imported.
ToolCallContext.model_rebuild()


__all__ = [
    "AgentSession",
    "CommitInfo",
    "LocalStateRepo",
    "LocalTruncationStore",
    "LocalWorkspace",
    "LocalWorkspaceBackend",
    "ToolCallContext",
    "ToolResult",
    "TruncatedOutput",
    "WorkspaceBackendFactory",
    "WorkspaceTool",
]


# The names below live under primer.workspace.local (fcntl state, process confinement), which the runner must not load,
# so they resolve on first access.
def __getattr__(name: str):
    if name in ("LocalWorkspace", "LocalWorkspaceBackend"):
        from primer.workspace.local import LocalWorkspace, LocalWorkspaceBackend

        value = {"LocalWorkspace": LocalWorkspace, "LocalWorkspaceBackend": LocalWorkspaceBackend}[name]
    elif name == "WorkspaceBackendFactory":
        from primer.workspace.factory import WorkspaceBackendFactory

        value = WorkspaceBackendFactory
    elif name in ("LocalTruncationStore", "TruncatedOutput"):
        from primer.workspace.local.cache import LocalTruncationStore, TruncatedOutput

        value = {"LocalTruncationStore": LocalTruncationStore, "TruncatedOutput": TruncatedOutput}[name]
    elif name == "LocalStateRepo":
        from primer.workspace.local.state import LocalStateRepo

        value = LocalStateRepo
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    globals()[name] = value
    return value
