"""``WorkspaceIO`` shim for the worker pool.

Extracted verbatim from :mod:`primer.worker.pool` (no behaviour change). This
is a pure adapter class — it takes a workspace registry at construction and
carries NO reference to the :class:`~primer.worker.pool.WorkerPool`, so unlike
the other extracted helpers it needs no ``pool`` argument.

Re-exported from ``primer.worker.pool`` so existing importers
(``tests/worker/test_pool.py``) keep resolving
``primer.worker.pool._WorkspaceIOShim``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime

from primer.model.except_ import NotFoundError, PrimerError
from primer.model.runner import ONLINE_WITHIN, RECONNECT_WAIT_SECONDS
from primer.model.workspace_refusal import MachineOfflineError
from primer.session.persistence import write_timeout_seconds

logger = logging.getLogger(__name__)

_RECONNECT_ASK_SECONDS = 1.0


class _WorkspaceIOShim:
    """``WorkspaceIO`` adapter that delegates to the workspace runtime.

    Satisfies the :class:`primer.session.persistence.WorkspaceIO` protocol
    used by :class:`WorkspaceMessageWriter`.

    Dispatch: resolves the workspace from the registry and calls
    ``workspace.append_message_line(session_id, line)`` directly.  Every
    concrete :class:`primer.int.workspace.Workspace` backend now implements
    this method (added in Task 9).

    The shim calls ``_workspace_registry.get_workspace(workspace_id)`` on
    each flush so hot-reloaded workspace instances are picked up during
    long-lived workers.  Because the session_id alone is enough to identify
    the session slot inside the workspace, but the workspace_id is needed to
    locate the workspace, the shim tracks the mapping via a lightweight
    ``_session_to_workspace`` dict populated via :meth:`register_session`
    before the first write.
    """

    def __init__(self, workspace_registry, *, waits_for_machine: bool = False) -> None:
        self._registry = workspace_registry
        #: Whether a call waits for a machine whose link has just dropped. Only the shim of a running turn does: the
        #: API builds this shim for a person's request too, which is answered at once.
        self.waits_for_machine = waits_for_machine
        # session_id -> workspace_id mapping; populated via register_session()
        # from the _build_session_executor path before any append is called.
        self._session_to_workspace: dict[str, str] = {}
        #: The outage already being waited for: the machine's ``last_seen_at``, and when the wait for it ends.
        self._outage: tuple[datetime, float] | None = None

    def register_session(self, session_id: str, workspace_id: str) -> None:
        """Pre-register the workspace_id for a session (called by the pool)."""
        self._session_to_workspace[session_id] = workspace_id

    async def _workspace(self, workspace_id: str):
        """``get_workspace``, waiting a moment for a machine that was seen just now.

        A turn must not lose its session to a link that is back in a second or two. A machine that has been away for
        longer than it takes to count as offline is answered at once, so a turn does not wait at each record.

        One outage is waited for once: the steps of a turn's exit meet it one after another, and a wait at each held a
        shutdown for minutes. The wait is counted from the first call that met the outage, also when that caller gave
        up on it sooner. A machine that came back and dropped again has a newer ``last_seen_at``.
        """
        while True:
            try:
                return await self._registry.get_workspace(workspace_id)
            except MachineOfflineError as exc:
                seen = exc.last_seen_at
                if not self.waits_for_machine or seen is None or datetime.now(UTC) - seen > ONLINE_WITHIN:
                    raise
                if self._outage is None or self._outage[0] != seen:
                    # Done well before the message writer gives up on the write this is part of, so the caller hears
                    # that the machine is offline and not that a write timed out.
                    wait = min(RECONNECT_WAIT_SECONDS, write_timeout_seconds() * 2 / 3)
                    self._outage = (seen, time.monotonic() + wait)
                if time.monotonic() >= self._outage[1]:
                    raise
            await asyncio.sleep(_RECONNECT_ASK_SECONDS)

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        """Append ``line`` to the session's ``messages.jsonl`` via the workspace runtime."""
        if self._registry is None:
            logger.warning(
                "_WorkspaceIOShim: no workspace_registry configured; "
                "dropping %d bytes for session %s",
                len(line), session_id,
            )
            return

        workspace_id = self._session_to_workspace.get(session_id)
        if workspace_id is None:
            logger.warning(
                "_WorkspaceIOShim: no workspace_id registered for session %s; "
                "dropping %d bytes",
                session_id, len(line),
            )
            return

        workspace = await self._workspace(workspace_id)
        if workspace is None:
            logger.warning(
                "_WorkspaceIOShim: workspace %r not found for session %s; "
                "dropping %d bytes",
                workspace_id, session_id, len(line),
            )
            return

        await workspace.append_message_line(session_id, line)

    def workspace_id_for(self, session_id: str) -> str | None:
        """Public lookup for the workspace id bound to a session.

        Replaces direct reads of the private ``_session_to_workspace``
        dict by call sites that need to resolve a session's workspace
        (e.g. dispatch's turn-log factory closure).
        """
        return self._session_to_workspace.get(session_id)

    async def append_state_line(
        self, workspace_id: str, state_relative_path: str, line: bytes,
    ) -> None:
        """Append ``line`` to ``<workspace.state_path>/<state_relative_path>``.

        Resolves the workspace via the registry, prepends the workspace's
        own ``state_path`` (so operators can override the default
        ``.state`` via :class:`WorkspaceTemplate` without losing the
        writer/reader path agreement), then delegates to the backend's
        ``append_state_line``. Logs and drops the bytes if the registry
        is absent or the workspace can't be resolved (mirroring
        ``append_message_line``'s best-effort policy).
        """
        if self._registry is None:
            logger.warning(
                "_WorkspaceIOShim: no workspace_registry configured; "
                "dropping %d state bytes for workspace %s",
                len(line), workspace_id,
            )
            return
        workspace = await self._workspace(workspace_id)
        if workspace is None:
            logger.warning(
                "_WorkspaceIOShim: workspace %r not found; "
                "dropping %d state bytes",
                workspace_id, len(line),
            )
            return
        state_path = getattr(workspace, "state_path", ".state")
        full_path = f"{state_path}/{state_relative_path}"
        try:
            await workspace.append_state_line(full_path, line)
        except NotImplementedError:
            # Backend without turn-log support; silently no-op so
            # the dispatch doesn't bubble the failure.
            logger.debug(
                "_WorkspaceIOShim: workspace %r has no append_state_line; "
                "dropping %d bytes", workspace_id, len(line),
            )

    async def read_state_file(
        self, workspace_id: str, state_relative_path: str,
    ) -> bytes:
        """Read ``<workspace.state_path>/<state_relative_path>`` from the workspace.

        Returns ``b""`` ONLY when there is genuinely nothing to read: no
        registry is configured (``append_state_line`` drops its bytes in
        that case too, so there is no log to mis-number), or the file does
        not exist (both workspace backends raise :class:`NotFoundError`).

        A workspace the registry cannot resolve and any other read failure
        RAISE. They used to collapse into ``b""``, which the turn-log
        writer's lazy bootstrap reads as "brand-new log" and seeds its seq
        counter at 0 -- so a transient failure here made the next append
        write ``seq=1`` after lines already holding higher seqs. The
        workspace lookup is repeated on every append, so "not found" now can
        be "found" a moment later (hot reload): that case must not be
        mistaken for an absent file. Used by the writer's bootstrap so the
        same path-resolution rule applies to both reads and writes.
        """
        if self._registry is None:
            return b""
        workspace = await self._workspace(workspace_id)
        if workspace is None:
            # Deliberately NOT NotFoundError: the writer treats that as an
            # absent file.
            raise PrimerError(
                f"workspace {workspace_id!r} could not be resolved while "
                f"reading {state_relative_path!r}"
            )
        state_path = getattr(workspace, "state_path", ".state")
        full_path = f"{state_path}/{state_relative_path}"
        try:
            return await workspace.read_file(full_path)
        except NotFoundError:
            return b""

    async def read_session_log(self, workspace_id: str, slot_relative_path: str) -> bytes:
        """The whole session log under ``slot_relative_path`` (``sessions/<id>``, state relative): every segment in order, empty when there is none."""
        from primer.workspace.segments import SessionLog, ShimSource

        return await SessionLog(ShimSource(self, workspace_id), slot_relative_path).read_all()

    async def _state_target(self, workspace_id: str, state_relative_path: str):
        if self._registry is None:
            return None, ""
        workspace = await self._workspace(workspace_id)
        if workspace is None:
            raise PrimerError(f"workspace {workspace_id!r} could not be resolved while reading {state_relative_path!r}")
        return workspace, f"{getattr(workspace, 'state_path', '.state')}/{state_relative_path}"

    async def list_state_dir(self, workspace_id: str, state_relative_path: str) -> list[str] | None:
        """The names of the files directly under a directory of the workspace's state tree (empty when there is none): the session log's segments.

        ``None`` when the workspace cannot list (a test fake): the caller then reads the log as a single file.
        """
        workspace, full_path = await self._state_target(workspace_id, state_relative_path)
        if workspace is None:
            return []
        listing = getattr(workspace, "list_files", None)
        if listing is None:
            return None
        try:
            return [str(e.path).rsplit("/", 1)[-1] for e in await listing(full_path)]
        except NotFoundError:
            return []

    async def state_size(self, workspace_id: str, state_relative_path: str) -> int | None:
        """The size of a state file, or ``None`` when it is absent."""
        workspace, full_path = await self._state_target(workspace_id, state_relative_path)
        if workspace is None:
            return None
        info = getattr(workspace, "file_info", None)
        try:
            return (await info(full_path)).size_bytes if info is not None else len(await workspace.read_file(full_path))
        except NotFoundError:
            return None

    async def read_state_from(self, workspace_id: str, state_relative_path: str, offset: int) -> bytes:
        """A state file from ``offset`` on (empty when it is absent)."""
        workspace, full_path = await self._state_target(workspace_id, state_relative_path)
        if workspace is None:
            return b""
        ranged = getattr(workspace, "read_file_from", None)
        try:
            return await ranged(full_path, offset) if ranged is not None else (await workspace.read_file(full_path))[offset:]
        except NotFoundError:
            return b""

    async def read_state_tail(
        self, workspace_id: str, state_relative_path: str, max_bytes: int,
    ) -> tuple[bytes, bool] | None:
        """The last ``max_bytes`` of ``<workspace.state_path>/<state_relative_path>`` and whether that is the whole file.

        ``None`` when the workspace backend cannot say how long the file is or read from an offset (the caller reads it whole). The same
        failure rules as :meth:`read_state_file`: an absent file raises :class:`NotFoundError`, a workspace the registry cannot resolve
        raises, and neither is mistaken for an empty log.
        """
        if self._registry is None:
            return b"", True
        workspace = await self._workspace(workspace_id)
        if workspace is None:
            raise PrimerError(
                f"workspace {workspace_id!r} could not be resolved while reading {state_relative_path!r}"
            )
        full_path = f"{getattr(workspace, 'state_path', '.state')}/{state_relative_path}"
        from primer.workspace.tail_read import tail_of

        return await tail_of(workspace, full_path, max_bytes)
