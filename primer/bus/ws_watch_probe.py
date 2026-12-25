"""Push-based file-watch probe backed by the workspace runtime WebSocket.

Forwards the inotify events the in-container runtime server pushes, instead of polling it.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from primer.workspace.runtime.runtime_client import RuntimeClient

logger = logging.getLogger(__name__)



@dataclass(frozen=True)
class Change:
    """A single filesystem change event yielded by a push-based watch probe.

    ``path`` is workspace-relative; ``event_type`` is ``"modify"``, ``"create"`` or ``"delete"``; ``mtime`` and ``size``
    are optional metadata.
    """

    path: str
    event_type: str  # "modify" | "create" | "delete"
    mtime: float | None = None
    size: int | None = None




class WatchProbe:
    """Protocol / base class for push-based watch probes.

    Concrete implementations override :meth:`watch` to yield :class:`Change` events as they arrive from the backend.
    """

    async def watch(self, paths: list[str]) -> AsyncIterator[Change]:  # pragma: no cover
        """Yield :class:`Change` events for the given workspace-relative paths.

        The iterator runs until the caller closes it or an unrecoverable backend error occurs.
        """
        raise NotImplementedError
        # satisfy type-checker — unreachable
        yield Change(path="", event_type="modify")  # type: ignore[misc]




class WSWatchProbe(WatchProbe):
    """Watch-probe that subscribes to the in-container runtime via WebSocket.

    Translates :class:`~primer.workspace.runtime.runtime_client.ChangeEvent` objects (absolute paths) into
    workspace-relative :class:`Change` objects by stripping the ``workspace_root`` prefix.
    """

    def __init__(
        self,
        *,
        runtime_client: "RuntimeClient",
        workspace_root: str,
    ) -> None:
        self._runtime_client = runtime_client
        self._workspace_root = workspace_root.rstrip("/")

    def _abs(self, rel: str) -> str:
        """Return the absolute container path for a workspace-relative path."""
        if rel.startswith("/"):
            return rel
        return f"{self._workspace_root}/{rel}"

    def _rel(self, abs_path: str) -> str:
        """Strip the workspace root prefix; return workspace-relative path."""
        prefix = self._workspace_root + "/"
        if abs_path.startswith(prefix):
            return abs_path[len(prefix):]
        # Already relative or outside root — return as-is.
        return abs_path

    async def watch(self, paths: list[str]) -> AsyncIterator[Change]:  # type: ignore[override]
        """Yield :class:`Change` events for the given workspace-relative paths.

        The iterator ends when the underlying stream closes (e.g. on WS disconnect).
        """
        abs_paths = [self._abs(p) for p in paths]
        async for ce in self._runtime_client.watch(abs_paths, ["modify", "create", "delete"]):
            rel = self._rel(ce.path)
            yield Change(
                path=rel,
                event_type=ce.event,
                mtime=ce.mtime,
                size=ce.size,
            )


__all__ = ["Change", "WatchProbe", "WSWatchProbe"]
