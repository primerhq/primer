"""Workspace runtime + tool implementations.

This package holds the concrete classes that implement the workspace
contract defined under :mod:`primer.int.workspace`:

* :class:`WorkspaceTool` -- ABC for one workspace-scoped tool
  (``ls``, ``read``, ``write``, ``edit``, ``glob``, ``grep``, ``exec``).
* :class:`ToolCallContext` -- per-call context handed to a tool's
  ``execute()`` by the agent runtime.
* :class:`ToolResult` -- what a workspace tool returns.
* :class:`LocalStateRepo` -- git-backed per-workspace state (host-FS).
* :class:`LocalTruncationStore` -- per-session ``.tmp/`` cache (host-FS).
* :class:`AgentSession` -- per-execution state handle.
* :class:`LocalWorkspace` / :class:`LocalWorkspaceBackend` -- the
  host-FS workspace backend.

See ``docs/superpowers/specs/2026-05-02-workspace-design.md`` and
``docs/superpowers/specs/2026-05-11-workspace-backends-design.md``.
"""

from typing import TYPE_CHECKING

from primer.model.workspace import CommitInfo
from primer.workspace.session import AgentSession
from primer.workspace.tool import ToolCallContext, ToolResult, WorkspaceTool

if TYPE_CHECKING:
    from primer.workspace.factory import WorkspaceBackendFactory
    from primer.workspace.local import LocalWorkspace, LocalWorkspaceBackend
    from primer.workspace.local.cache import LocalTruncationStore, TruncatedOutput
    from primer.workspace.local.state import LocalStateRepo


# ToolCallContext carries ``session: "AgentSession"`` as a forward
# reference (declared in tool.py before AgentSession exists). Now that
# AgentSession is imported, finalise the model so callers can construct
# ToolCallContext instances without seeing a PydanticUserError.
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


# The names below live under primer.workspace.local, or (the factory) import
# it: a package the runner must not load, with fcntl-backed state and process
# confinement. Importing any submodule of it runs its __init__.py first, so
# they are resolved on first attribute access.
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
