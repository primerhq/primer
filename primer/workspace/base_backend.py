"""BaseWorkspaceBackend: the ``workspace_id -> Workspace`` cache, the template merge and the file-source loop the local,
container and Kubernetes backends share. :meth:`get` evicts a handle whose runtime client is ``gone``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from primer.common.shielded import PENDING as _PENDING_CLEANUPS
from primer.common.shielded import run_in_background as _run_in_background
from primer.int.workspace import Workspace, WorkspaceBackend
from primer.workspace.files import (
    FileResolvers,
    ResolvedFile,
    resolve_file_sources,
)

if TYPE_CHECKING:
    from pydantic import SecretStr

    from primer.model.workspace import (
        FileMount,
        WorkspaceTemplate,
        WorkspaceTemplateOverrides,
    )


logger = logging.getLogger(__name__)


class MergedTemplate:
    """A template merged with its per-instantiation overrides (template entries first); ``env`` keeps ``SecretStr``
    wrappers.
    """

    __slots__ = ("env", "files", "init_commands")

    def __init__(
        self,
        *,
        env: "dict[str, SecretStr]",
        files: "list[FileMount]",
        init_commands: list[str],
    ) -> None:
        self.env = env
        self.files = files
        self.init_commands = init_commands

    def env_unwrapped(self) -> dict[str, str]:
        """Unwrap every :class:`SecretStr` for use as a real env mapping."""
        return {k: v.get_secret_value() for k, v in self.env.items()}


class BaseWorkspaceBackend(WorkspaceBackend):
    """Shared cache and lock lifecycle: a subclass calls ``super().__init__()``, implements :meth:`_reattach` and
    registers a new handle under ``_lock``.
    """

    def __init__(self) -> None:
        # ``Workspace`` value type is intentionally broad here; each
        # subclass narrows the concrete handle type in its own annotation.
        self._workspaces: dict[str, Workspace] = {}
        self._lock = asyncio.Lock()
        self._initialised = False

    # ---- template / override merge --------------------------------------

    @staticmethod
    def merge_overrides(
        template: "WorkspaceTemplate",
        overrides: "WorkspaceTemplateOverrides | None",
    ) -> MergedTemplate:
        """Merge ``overrides`` onto ``template``: ``env`` overlays (override wins), ``files`` and ``init_commands``
        extend.
        """
        merged_env = dict(template.env)
        files = list(template.files)
        init_commands = list(template.init_commands)
        if overrides is not None:
            merged_env.update(overrides.env)
            files = files + list(overrides.files)
            init_commands = init_commands + list(overrides.init_commands)
        return MergedTemplate(
            env=merged_env, files=files, init_commands=init_commands,
        )

    # ---- file materialisation -------------------------------------------

    @staticmethod
    async def materialize_files_on_backend(
        files: "list[FileMount]",
        writer: Callable[[ResolvedFile], Awaitable[None]],
        *,
        resolvers: FileResolvers | None,
    ) -> None:
        """Resolve every file source and write each with ``writer``; document and secret sources need ``resolvers``."""
        resolved_files = await resolve_file_sources(
            files,
            document_resolver=resolvers.document_resolver if resolvers else None,
            secret_resolver=resolvers.secret_resolver if resolvers else None,
        )
        for rf in resolved_files:
            await writer(rf)

    # ---- cache helpers --------------------------------------------------

    async def _register(self, workspace_id: str, ws: Workspace) -> None:
        """Insert ``ws`` into the cache under the lock."""
        async with self._lock:
            self._workspaces[workspace_id] = ws

    async def _cached_live(self, workspace_id: str) -> Workspace | None:
        """The cached handle if still live; a gone one is evicted (only released, bounded, its client already
        closed).
        """
        async with self._lock:
            cached = self._workspaces.get(workspace_id)
            if cached is None:
                return None
            if not cached.gone:
                return cached
            # Dead handle: drop it so we fall through to re-attach.
            self._workspaces.pop(workspace_id, None)
        logger.info(
            "%s: cached workspace %s is gone; evicting and re-attaching",
            type(self).__name__, workspace_id,
        )
        # ``aclose`` only releases the handle; bounded, because ``get`` is on the caller's path.
        await close_shielded(
            cached, what=f"{type(self).__name__}: evicted gone workspace {workspace_id}",
        )
        return None

    # ---- get (template method) ------------------------------------------

    async def get(
        self,
        workspace_id: str,
        *,
        template: "WorkspaceTemplate | None" = None,
    ) -> Workspace | None:
        """A live handle, else :meth:`_reattach` (a gone handle is evicted first), else ``None``."""
        cached = await self._cached_live(workspace_id)
        if cached is not None:
            return cached
        return await self._reattach(workspace_id, template)

    async def _reattach(
        self,
        workspace_id: str,
        template: "WorkspaceTemplate | None",
    ) -> Workspace | None:
        """Rebuild a handle for a workspace this process did not make; ``None`` without a template or backing object.

        The implementation re-checks ``_workspaces`` after building, against a concurrent caller.
        """
        raise NotImplementedError


#: How long a caller releasing a connection waits for the close before it carries on and leaves it running (a silent
#: peer would hold ``aclose`` for its own timeouts, and the caller often has a tighter bound).
_CLOSE_WAIT_S = 3.0

#: The same for the rollback of an unfinished ``create`` (several API calls, so longer, but still bounded).
_ROLLBACK_WAIT_S = 10.0

# Closes and rollbacks in flight, held so one that outlives its caller is not collected (``primer.common.shielded``).
_PENDING_CLOSES = _PENDING_CLEANUPS


async def close_shielded(closable: object, *, what: str) -> None:
    """Close what an unfinished build left open, on its own task so a second cancel cannot leave it half released.

    The caller waits at most ``_CLOSE_WAIT_S``; a failed close is logged and never replaces the error that ended the
    build.
    """
    aclose = getattr(closable, "aclose", None)
    if aclose is None:
        return
    await _run_in_background(aclose(), what=what, verb="aclose", wait_s=_CLOSE_WAIT_S)


async def end_sessions_shielded(workspace: object, *, what: str) -> None:
    """End the sessions of a workspace being destroyed, bounded and on its own task, like :func:`close_shielded`."""
    end = getattr(workspace, "end_all_sessions", None)
    if end is None:
        return
    await _run_in_background(end(), what=what, verb="end sessions", wait_s=_CLOSE_WAIT_S)


async def roll_back_shielded(rollback: "Awaitable[None]", *, what: str) -> None:
    """Undo an unfinished ``create`` on its own task, waiting at most ``_ROLLBACK_WAIT_S``; a failure is only logged.

    Nothing else reclaims what it made (no orphan sweep).
    """
    await _run_in_background(rollback, what=what, verb="rollback", wait_s=_ROLLBACK_WAIT_S)


__all__ = ["BaseWorkspaceBackend", "MergedTemplate", "close_shielded", "roll_back_shielded"]
