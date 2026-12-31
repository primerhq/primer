"""``stored_files`` reserved toolset: agents keep files with a workspace, share them by link, and copy them to and from its disk.

The bytes of a copy never pass through the model. Every call asks whether the person behind the run may, so a revoke counts at once.
"""

from __future__ import annotations

import asyncio
import bisect
import codecs
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

from primer.access.person import person_for_tool
from primer.access.workspaces import require_workspace
from primer.bus.watch_notify import wake_watchers_best_effort
from primer.model.access import AccessLevel
from primer.model.chat import Tool, ToolCallResult
from primer.model.except_ import (
    AccessDeniedError,
    BadRequestError,
    ConfigError,
    ConflictError,
    NotFoundError,
    PrimerError,
    WorkspaceUnreachableError,
)
from primer.model.except_ import ValidationError as InvalidError
from primer.model.stored_file import StoredFile, StoredFileInfo
from primer.model.workspace_refusal import MachineOfflineError, WorkspaceRefusedError
from primer.object_store.stored_files import StoredFiles
from primer.toolset._describe import make_tool
from primer.toolset._system_common import _err, _err_from_validation
from primer.toolset.internal import InternalToolsetProvider, ToolHandler
from primer.workspace.reserved import reserved_tree_for_resolved
from primer.workspace.runtime.runtime_client import RuntimeError as RuntimeOpError

if TYPE_CHECKING:
    from primer.access.person import Person
    from primer.api.registries.object_store_registry import ObjectStoreRegistry
    from primer.api.registries.workspace_registry import WorkspaceRegistry
    from primer.int.event_bus import EventBus
    from primer.int.storage_provider import StorageProvider
    from primer.int.workspace import Workspace
    from primer.model.yield_ import ToolContext

logger = logging.getLogger(__name__)

STORED_FILES_TOOLSET_ID = "stored_files"

#: Most bytes of text one ``read_file`` answers, as JSON. The whole answer has to stay below the 50 KiB at which a tool's output is cut.
MAX_TEXT = 40 * 1024
#: Most failures a folder copy names; it always says how many there were.
MAX_FAILED = 50
_SHOWN = {"path", "size", "mime_type", "updated_at", "link"}
_LINE = re.compile(r"[^\n]*\n|[^\n]+")
#: What the model is told in the error's own words. The last is a container or a machine refusing, such as a link that leads out.
_ERROR_TYPES = (
    (NotFoundError, "not-found"), (AccessDeniedError, "forbidden"), (MachineOfflineError, "unavailable"), (ConflictError, "conflict"),
    (BadRequestError, "bad-request"), (InvalidError, "validation-error"), (WorkspaceUnreachableError, "unavailable"),
    (RuntimeOpError, "bad-request"),
)

#: A stored path that may be a folder, where a slash at the end changes nothing.
_FolderPath = Annotated[str, AfterValidator(lambda path: path.rstrip("/"))]


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str | None = Field(default=None, description="The workspace; the run's own when left out.")


class _ListArgs(_Args):
    under: _FolderPath = Field(default="", description="The folder to list; the top when left out.")
    recursive: bool = Field(default=False, description="List every file below the folder, not only what is directly in it.")
    cursor: str | None = Field(default=None, description="The next_cursor of the page before.")
    limit: int = Field(default=100, ge=1, le=100, description="Most files in one page.")


class _ReadArgs(_Args):
    path: str = Field(description="The stored file.")
    offset: int = Field(default=0, ge=0, description="First line to answer, counted from 0.")
    limit: int = Field(default=2000, ge=1, le=5000, description="Most lines to answer.")


class _WriteArgs(_Args):
    path: str = Field(description="Where to keep the file, such as reports/may.md.")
    content: str = Field(description="The text of the file.")
    mime_type: str | None = Field(default=None, description="The media type; the one the file's name suggests when left out.")
    overwrite: bool = Field(default=True, description="False refuses a path that is taken.")


class _CopyFromArgs(_Args):
    src: str = Field(description="A file or folder on the workspace's disk.")
    dst: str = Field(description="Where to keep it among the stored files. For a folder, the folder its files go in; empty is the top.")
    overwrite: bool = Field(default=True, description="False refuses a path that is taken.")


class _CopyToArgs(_Args):
    src: _FolderPath = Field(description="A stored file or folder.")
    dst: str = Field(min_length=1, description="Where to put it on the workspace's disk.")


class _MoveArgs(_Args):
    src: _FolderPath = Field(description="The stored file or folder to move.")
    dst: _FolderPath = Field(description="Its new path. It must be free.")


class _DeleteArgs(_Args):
    path: _FolderPath = Field(description="The stored file or folder.")
    recursive: bool = Field(default=False, description="Needed to delete a folder with everything in it.")


class _LinkArgs(_Args):
    path: str = Field(description="The stored file.")


def _shown(row: StoredFile) -> dict[str, Any]:
    return StoredFileInfo.of(row).model_dump(mode="json", include=_SHOWN)


def told(exc: Exception) -> tuple[str, str]:
    """The error type and the words for the model. A failure of the store or the database can name the server's own paths, so its words
    go to the log only.
    """
    for kind, name in _ERROR_TYPES:
        if isinstance(exc, kind):
            return name, getattr(exc, "message", None) or str(exc)
    logger.error("a tool of the object store failed", exc_info=exc)
    return "storage-error", "the store of this primer failed; its log says why"


def _json_size(text: str) -> int:
    return len(json.dumps(text, ensure_ascii=False).encode()) - 2


async def _text_page(chunks: AsyncIterator[bytes], offset: int, limit: int) -> tuple[str, int, int | None]:
    """At most ``limit`` lines and ``MAX_TEXT`` bytes from line ``offset``: the text, how many lines it is, and the line to go
    on with (``None`` at the end). It reads no further than that. ``UnicodeDecodeError`` when it meets something that is not text.
    """
    decoder = codecs.getincrementaldecoder("utf-8")()
    lines: list[str] = []
    line, size, number = "", 0, 0
    async for chunk in chunks:
        if b"\0" in chunk:
            raise UnicodeDecodeError("utf-8", chunk, chunk.index(b"\0"), chunk.index(b"\0") + 1, "not text")
        for part in _LINE.findall(decoder.decode(chunk)):
            if number == offset + limit:
                return "".join(lines), len(lines), number
            if number >= offset:
                line += part
                if size + _json_size(line) > MAX_TEXT:
                    if lines:
                        return "".join(lines), len(lines), number
                    # A single line that is too long is cut; what is left of it cannot be read here.
                    room = range(1, min(len(line), MAX_TEXT) + 1)
                    return line[:bisect.bisect_right(room, MAX_TEXT, key=lambda n: _json_size(line[:n]))], 1, number + 1
            if part.endswith("\n"):
                if number >= offset:
                    lines.append(line)
                    size += _json_size(line)
                    line = ""
                number += 1
    decoder.decode(b"", final=True)
    if line:
        lines.append(line)
    return "".join(lines), len(lines), None


async def _each(copies: AsyncIterator[tuple[str, Awaitable[Any]]]) -> dict[str, Any]:
    """Carry out the copies of a folder, going on when one fails, and say what came of them."""
    copied, failed, named = 0, 0, []
    async for path, copy in copies:
        try:
            await copy
            copied += 1
        except (WorkspaceUnreachableError, WorkspaceRefusedError):
            raise       # none of the others would get through either
        except Exception as exc:  # noqa: BLE001 - whatever it is, the answer must say which files are there and which are not
            failed += 1
            if failed <= MAX_FAILED:
                named.append({"path": path, "reason": told(exc)[1]})
    return {"copied": copied, "failed": named, **({"failed_total": failed} if failed > MAX_FAILED else {})}


class _Tools:
    """What each tool does, for one person in one workspace. The errors are turned into answers in one place, :meth:`handler`."""

    def __init__(
        self, sp: StorageProvider, stores: ObjectStoreRegistry, workspaces: WorkspaceRegistry | None, scheduler: Any, event_bus: EventBus | None,
    ) -> None:
        self._sp = sp
        self._files = StoredFiles(sp, stores)
        self._workspaces = workspaces
        self._scheduler = scheduler
        self._event_bus = event_bus

    def handler(self, model: type[_Args], act: Callable[[Any, Person, str], Awaitable[dict[str, Any]]]) -> ToolHandler:
        async def handle(arguments: dict, ctx: ToolContext | None = None) -> ToolCallResult:
            try:
                args = model.model_validate(arguments)
            except ValidationError as exc:
                return _err_from_validation(exc)
            workspace_id = args.workspace_id or (ctx.workspace_id if ctx else None)
            if not workspace_id:
                return _err("this run has no workspace; pass workspace_id", error_type="bad-request")
            try:
                answer = await act(args, person_for_tool(ctx), workspace_id)
            except (PrimerError, RuntimeOpError) as exc:
                error_type, message = told(exc)
                return _err(message, error_type=error_type)
            return ToolCallResult(output=json.dumps(answer, ensure_ascii=False), is_error=False)

        return handle

    async def _disk(self, person: Person, workspace_id: str) -> Workspace:
        """The live workspace, for someone who may work in it."""
        await require_workspace(self._sp, person, workspace_id, AccessLevel.FULL)
        if self._workspaces is None:
            raise BadRequestError("workspaces are not available here")
        try:
            return await self._workspaces.get_workspace(workspace_id)
        except ConfigError as exc:      # it says what to set right, and is not about the store
            raise BadRequestError(exc.message) from exc

    async def list_files(self, args: _ListArgs, person: Person, workspace_id: str) -> dict[str, Any]:
        page = await self._files.list(
            person, workspace_id, under=args.under, recursive=args.recursive, cursor=args.cursor, limit=args.limit,
        )
        # The cursor first: were the answer cut for its length, the model could still go on.
        return {"next_cursor": page.next_cursor, "folders": page.folders, "files": [_shown(row) for row in page.files]}

    async def read_file(self, args: _ReadArgs, person: Person, workspace_id: str) -> dict[str, Any]:
        row = await self._files.get(person, workspace_id, args.path)
        try:
            async with self._files.read(row) as chunks:
                content, lines, following = await _text_page(chunks, args.offset, args.limit)
        except UnicodeDecodeError:
            raise BadRequestError(
                f"{row.path!r} is {row.mime_type} of {row.size} bytes, not text; copy it to the workspace's disk with copy_to_workspace to "
                "work with it"
            ) from None
        cut = {"line_cut": True} if following is not None and not content.endswith("\n") else {}
        return {"path": row.path, "size": row.size, "offset": args.offset, "lines": lines, "next_offset": following, **cut, "content": content}

    async def write_file(self, args: _WriteArgs, person: Person, workspace_id: str) -> dict[str, Any]:
        async def content() -> AsyncIterator[bytes]:
            yield args.content.encode()

        return _shown(await self._files.write(
            person, workspace_id, args.path, content(), mime_type=args.mime_type, overwrite=args.overwrite,
        ))

    async def copy_from_workspace(self, args: _CopyFromArgs, person: Person, workspace_id: str) -> dict[str, Any]:
        disk = await self._disk(person, workspace_id)
        if await reserved_tree_for_resolved(disk, args.src) is not None:
            raise BadRequestError(f"{args.src!r} is inside primer's own files")     # a single file is asked again when it is opened
        top = await disk.file_info(args.src)

        def keep(src: str, dst: str) -> Awaitable[StoredFile]:
            return self._files.write(person, workspace_id, dst, disk.read_file_stream(src), overwrite=args.overwrite)

        if top.kind != "dir":
            return _shown(await keep(args.src, args.dst))
        folder = PurePosixPath(args.dst)

        async def copies() -> AsyncIterator[tuple[str, Awaitable[StoredFile]]]:
            for entry in await disk.list_files(args.src, recursive=True, skip_reserved=True):
                if entry.kind == "file":
                    dst = str(folder / PurePosixPath(entry.path).relative_to(top.path))
                    yield entry.path, keep(entry.path, dst)

        return await _each(copies())

    async def copy_to_workspace(self, args: _CopyToArgs, person: Person, workspace_id: str) -> dict[str, Any]:
        await self._disk(person, workspace_id)
        try:
            row = await self._files.get(person, workspace_id, args.src)
        except NotFoundError:
            page = await self._files.list(person, workspace_id, under=args.src, recursive=True)
            if not page.files:
                raise NotFoundError(f"There is no stored file or folder at {args.src!r}") from None
        else:
            return {"path": args.dst, "size": await self._put_on_disk(person, row, args.dst)}

        async def copies() -> AsyncIterator[tuple[str, Awaitable[int]]]:
            at = page
            while True:
                for row in at.files:
                    yield row.path, self._put_on_disk(person, row, f"{args.dst.rstrip('/')}/{row.path[len(args.src) + 1:]}")
                if at.next_cursor is None:
                    return
                at = await self._files.list(person, workspace_id, under=args.src, recursive=True, cursor=at.next_cursor)

        return await _each(copies())

    async def _put_on_disk(self, person: Person, row: StoredFile, path: str) -> int:
        disk = await self._disk(person, row.workspace_id)

        async def wake() -> None:
            await wake_watchers_best_effort(
                workspace_id=row.workspace_id, path=path, scheduler=self._scheduler, event_bus=self._event_bus,
            )

        try:
            async with self._files.read(row) as chunks:
                size = await disk.write_file_stream(path, chunks)
        except asyncio.CancelledError:
            await wake()    # a Stop can come just after the file changed
            raise
        await wake()
        return size

    async def move_file(self, args: _MoveArgs, person: Person, workspace_id: str) -> dict[str, Any]:
        return {"moved": await self._files.move(person, workspace_id, args.src, args.dst)}

    async def delete_file(self, args: _DeleteArgs, person: Person, workspace_id: str) -> dict[str, Any]:
        return {"deleted": await self._files.delete(person, workspace_id, args.path, recursive=args.recursive)}

    async def get_file_link(self, args: _LinkArgs, person: Person, workspace_id: str) -> dict[str, Any]:
        shown = _shown(await self._files.get(person, workspace_id, args.path))
        return {"path": shown["path"], "link": shown["link"]}


def build_stored_files_toolset(
    *, storage_provider: StorageProvider, object_store_registry: ObjectStoreRegistry, workspace_registry: WorkspaceRegistry | None = None,
    scheduler: Any = None, event_bus: EventBus | None = None,
) -> InternalToolsetProvider:
    """The ``stored_files`` toolset. Without a workspace registry the two copies answer that workspaces are not available."""
    tools = _Tools(storage_provider, object_store_registry, workspace_registry, scheduler, event_bus)
    registry: dict[str, tuple[Tool, ToolHandler]] = {}
    for model, act, more in (
        (_ListArgs, tools.list_files, {"read_only": True}),
        (_ReadArgs, tools.read_file, {"read_only": True}),
        (_WriteArgs, tools.write_file, {}),
        # A copy can take long, so a Stop cancels it: each file arrives whole or not at all, and those before it stay.
        (_CopyFromArgs, tools.copy_from_workspace, {}),
        (_CopyToArgs, tools.copy_to_workspace, {}),
        (_MoveArgs, tools.move_file, {}),
        # A folder is deleted in several transactions.
        (_DeleteArgs, tools.delete_file, {"interruptible": False}),
        (_LinkArgs, tools.get_file_link, {"read_only": True}),
    ):
        name = act.__name__
        tool = make_tool(
            id=name, toolset_id=STORED_FILES_TOOLSET_ID, args_schema=model.model_json_schema(), required_role="user", **more,
        )
        registry[name] = (tool, tools.handler(model, act))
    return InternalToolsetProvider(STORED_FILES_TOOLSET_ID, registry)


__all__ = ["MAX_FAILED", "MAX_TEXT", "STORED_FILES_TOOLSET_ID", "build_stored_files_toolset", "told"]
