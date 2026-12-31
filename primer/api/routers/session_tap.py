"""One live stream for a session and everything below it.

``GET /v1/sessions/{session_id}/tap`` sends the frames of the workspace tap (:mod:`primer.api.routers.tap`) for the session and every session below it, in
every workspace the person may read. Each workspace has its own reader task, all feed one bounded queue, and the tree is read again every few seconds.
There is no selector and no cursor: a reconnect reads what it missed from the transcripts.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Request
from starlette.responses import StreamingResponse

from primer.access.person import Person, person_from_request
from primer.access.workspaces import WorkspaceAccessWatch, require_session, require_workspace
from primer.api.errors import common_responses
from primer.api.route_tools import route_tool
from primer.api.routers import tap
from primer.model.access import AccessLevel
from primer.model.except_ import AccessDeniedError, NotFoundError
from primer.model.workspace_session import WorkspaceSession
from primer.session.children import descendants
from primer.tap.cursor import TapCursor
from primer.tap.selector import TapSelector

logger = logging.getLogger(__name__)

session_tap_router = APIRouter(tags=["sessions"])

#: How often an open stream reads the tree again: a child started elsewhere is at most this late.
_TREE_POLL_S = 2.0
#: Frames waiting for the browser; a full queue makes the readers wait, so memory stays bounded.
_QUEUE_FRAMES = 256


def _joined_frame(session_id: str, workspace_id: str) -> str:
    data = json.dumps({"class": "joined", "session_id": session_id, "workspace_id": workspace_id})
    return f"data: {data}\n\n"


class _LazyWorkspace:
    """The reads the tap makes of one workspace; its handle is asked for at the first of them.

    Asking can start a stopped container. A read only follows a tick, so something just wrote there.
    """

    def __init__(self, registry: Any, workspace_id: str) -> None:
        self._registry, self._workspace_id = registry, workspace_id
        self._handle: Any = None

    async def _call(self, name: str, *args: Any) -> Any:
        if self._handle is None:
            self._handle = await self._registry.get_workspace(self._workspace_id)
        try:
            return await getattr(self._handle, name)(*args)
        except NotFoundError:
            raise
        except Exception:
            self._handle = None  # a dead link: the next read asks the registry again
            raise

    async def list_files(self, path: str = ".") -> list[Any]:
        return await self._call("list_files", path)

    async def file_info(self, path: str) -> Any:
        return await self._call("file_info", path)

    async def read_file(self, path: str) -> bytes:
        return await self._call("read_file", path)

    async def read_file_from(self, path: str, offset: int) -> bytes:
        return await self._call("read_file_from", path, offset)


@dataclass
class _Branch:
    """One workspace of the tree."""

    sessions: set[str]  # the live set its reader shows
    task: asyncio.Task[None] | None = None
    listening: bool = False


class _TreeTap:
    """The readers of one open stream and the queue they fill."""

    def __init__(self, *, router: Any, storage_provider: Any, registry: Any, person: Person, root_id: str) -> None:
        self._router, self._sp, self._registry, self._person, self._root_id = router, storage_provider, registry, person, root_id
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=_QUEUE_FRAMES)
        self._branches: dict[str, _Branch] = {}
        self._seen: set[str] | None = None  # every session a read of the tree has returned
        self._watcher: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._watcher = asyncio.create_task(self._watch())

    def close(self) -> None:
        """Cancel every task; each reader closes its own subscriptions on the way out. Does not await, so a cancel cannot cut it short."""
        for task in (self._watcher, *(branch.task for branch in self._branches.values())):
            task.cancel()

    async def _watch(self) -> None:
        while True:
            try:
                refusal = await self._refresh()
            except Exception:
                logger.exception("session tap: reading the tree of %s failed", self._root_id)
                refusal = None
            if refusal is not None:
                await self.queue.put(refusal)
                return
            await asyncio.sleep(_TREE_POLL_S)

    async def _refresh(self) -> str | None:
        """Read the tree again and start, feed or stop readers. The refusal frame once the root is gone or may not be read."""
        root = await self._sp.get_storage(WorkspaceSession).get(self._root_id)
        if root is None:
            return tap._refusal_frame(NotFoundError(f"Session {self._root_id!r} does not exist"))
        members: dict[str, list[WorkspaceSession]] = {}
        for row in (root, *await descendants(self._sp, self._root_id)):
            members.setdefault(row.workspace_id, []).append(row)
        ids = {row.id for rows in members.values() for row in rows}
        seen = ids if self._seen is None else self._seen
        self._seen = seen | ids
        for workspace_id in self._branches.keys() - members.keys():
            self._stop(workspace_id)
        for workspace_id, rows in members.items():
            try:
                await require_workspace(self._sp, self._person, workspace_id, AccessLevel.READ)
            except (AccessDeniedError, NotFoundError) as exc:
                if workspace_id == root.workspace_id:
                    return tap._refusal_frame(exc)
                self._stop(workspace_id)
                continue
            branch = self._branches.get(workspace_id)
            if branch is None or branch.task.done():
                self._start(workspace_id, rows, seen, is_root=workspace_id == root.workspace_id)
            else:
                await self._follow(branch, workspace_id, {row.id for row in rows})
        return None

    def _start(self, workspace_id: str, rows: list[WorkspaceSession], seen: set[str], *, is_root: bool) -> None:
        branch = _Branch(sessions={row.id for row in rows})
        stream = tap._stream_tap(
            router=self._router,
            sessions_storage=self._sp.get_storage(WorkspaceSession),
            workspace_io=_LazyWorkspace(self._registry, workspace_id),
            workspace_id=workspace_id,
            selector=TapSelector(),
            cursor=TapCursor.decode(None),
            had_cursor=False,
            watch=WorkspaceAccessWatch(self._sp, self._person, workspace_id, AccessLevel.READ),
            # A session seen before starts from where it is now; a newer one has no baseline, so its log is sent from the start.
            initial_rows=[row for row in rows if row.id in seen],
            live=branch.sessions,
        )
        branch.task = asyncio.create_task(self._forward(stream, branch, workspace_id, is_root=is_root))
        self._branches[workspace_id] = branch

    def _stop(self, workspace_id: str) -> None:
        branch = self._branches.pop(workspace_id, None)
        if branch is not None:
            branch.task.cancel()

    async def _follow(self, branch: _Branch, workspace_id: str, ids: set[str]) -> None:
        """Make the reader's set ``ids``; a session new to a listening reader is announced."""
        new = ids - branch.sessions
        # In place: the reader holds this very set.
        branch.sessions &= ids
        branch.sessions |= new
        if branch.listening:
            for session_id in new:
                await self.queue.put(_joined_frame(session_id, workspace_id))

    async def _forward(self, stream: AsyncGenerator[str, None], branch: _Branch, workspace_id: str, *, is_root: bool) -> None:
        """Move one workspace's frames into the queue."""
        try:
            async for frame in stream:
                if not frame:
                    # Listening first, then the frame: a transcript read made after ``joined`` misses nothing.
                    branch.listening = True
                    for session_id in list(branch.sessions):
                        await self.queue.put(_joined_frame(session_id, workspace_id))
                elif frame.startswith("retry:"):
                    if is_root:  # another workspace that is lost just goes silent
                        await self.queue.put(frame)
                    return
                elif not frame.startswith(":"):  # the stream has one keepalive of its own
                    # No id line: this stream takes no cursor back.
                    await self.queue.put(frame.partition("\n")[2] if frame.startswith("id: ") else frame)
        except Exception:
            logger.exception("session tap: reading workspace %s failed", workspace_id)
        finally:
            await stream.aclose()


async def _stream_tree(tree: _TreeTap) -> AsyncGenerator[str, None]:
    tree.start()
    try:
        while True:
            try:
                frame = await asyncio.wait_for(tree.queue.get(), timeout=tap._KEEPALIVE_INTERVAL_S)
            except TimeoutError:
                frame = ": keepalive\n\n"
            yield frame
            if frame.startswith("retry:"):
                return
    finally:
        tree.close()


@session_tap_router.get(
    "/sessions/{session_id}/tap",
    summary="Live stream of a session and every session below it",
    responses=common_responses(404, 422, 500),
)
@route_tool(mapping_state="skip", skip_code="console_only")
async def session_tap(session_id: str, request: Request) -> StreamingResponse:
    """A read-only SSE stream for a session and every session below it, in every workspace you may read.

    Frames are those of the workspace tap, without an ``id:`` line. There is no selector and no cursor: a reconnect
    reads what it missed from the transcripts. A ``joined`` frame (``class``, ``session_id``, ``workspace_id``) is sent
    once the stream is listening for that session, so a transcript read made after it misses nothing.
    """
    tap._require_tap_user(request)
    storage_provider = request.app.state.storage_provider
    person = person_from_request(request)
    await require_session(storage_provider, person, session_id, AccessLevel.READ)
    router, registry = tap._tap_backends(request.app.state)
    tree = _TreeTap(router=router, storage_provider=storage_provider, registry=registry, person=person, root_id=session_id)
    return StreamingResponse(_stream_tree(tree), media_type="text/event-stream", headers=tap._SSE_HEADERS)


__all__ = ["session_tap_router"]
