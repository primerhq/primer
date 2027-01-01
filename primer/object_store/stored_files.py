"""The one way to the files kept with a workspace. Every call asks whether the person may, so a revoke counts at once.

A write stores a new object and then points the path at it, so a reader sees the old file or the new one, never a mix. The
row and the holds on both objects change in one transaction; what nobody holds is removed by :mod:`primer.object_store.sweep`.
"""

from __future__ import annotations

import contextlib
import logging
import mimetypes
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from primer.access.person import Person
from primer.access.policy import require
from primer.access.workspaces import require_workspace
from primer.int.object_store import ObjectStore, StoredBytes
from primer.model.access import AccessLevel
from primer.model.except_ import BadRequestError, ConflictError, NotFoundError, ServerError
from primer.model.storage import CursorPage, OffsetPage, Op, OrderBy, Predicate
from primer.model.stored_file import MAX_PATH_LENGTH, StoredFile, StoredObject, folders_of, stored_file_id
from primer.model.workspace import Workspace
from primer.object_store.holds import hold, register, release
from primer.storage._locking import drain_cleanup
from primer.storage.migrations._rows import iter_rows
from primer.storage.q import Q

if TYPE_CHECKING:
    from primer.api.registries.object_store_registry import ObjectStoreRegistry
    from primer.int.storage_provider import StorageProvider

logger = logging.getLogger(__name__)

#: How often a change is tried again when somebody else changed the same path meanwhile.
_TRIES = 5
#: How many files one transaction of a folder's deletion covers.
_BATCH = 200
_MEDIA_TYPE = re.compile(r"[\w.+-]+/[\w.+-]+", re.ASCII)
_UNKNOWN = "application/octet-stream"


class PathTaken(ConflictError):
    """Something else is at that path."""


class StoredBytesMissing(NotFoundError):
    """The file is on record, but its bytes are not in the store."""


class _Changed(Exception):
    """A row is not as it was read; the caller reads again."""


class StoredFilePage(BaseModel):
    """What is in a folder of a workspace's stored files."""

    folders: list[str] = Field(default_factory=list, description="Full paths of the folders directly in this one; on the first page only.")
    files: list[StoredFile] = Field(..., description="The files, by path.")
    next_cursor: str | None = Field(default=None, description="Pass it as ``cursor`` for the next page; null on the last.")


class StoredFilesUsage(BaseModel):
    """How much a workspace keeps."""

    files: int = Field(..., description="Number of stored files.")
    bytes: int = Field(..., description="Their size together, in bytes.")


def safe_relative_path(path: str) -> bool:
    """Whether ``path`` is a plain relative path: no leading ``/``, no backslash, no control character, and no empty,
    ``.`` or ``..`` segment.
    """
    if not path or "\\" in path or any(ord(c) < 0x20 or ord(c) == 0x7F for c in path):
        return False
    return all(segment not in ("", ".", "..") for segment in path.split("/"))


def _checked(path: str) -> str:
    """``path``, or a refusal in words the caller can act on."""
    try:
        path.encode()
    except UnicodeEncodeError:
        raise BadRequestError("the path is not valid text") from None
    if not safe_relative_path(path):
        raise BadRequestError(f"{path!r} is not a plain relative path such as 'reports/may.pdf'")
    if len(path.encode()) > MAX_PATH_LENGTH:
        raise BadRequestError(f"the path is longer than {MAX_PATH_LENGTH} bytes")
    return path


def media_type_of(given: str | None, path: str) -> str:
    """The type the caller named, else the one the file's name suggests."""
    named = (given or "").split(";", 1)[0].strip().lower()
    guess, packed = mimetypes.guess_type(path)
    # A guess can echo the name ("data:text/x,y"), and for "notes.txt.gz" it is the type of what is packed inside.
    for media_type in (named, "" if packed or guess is None else guess):
        if media_type != _UNKNOWN and _MEDIA_TYPE.fullmatch(media_type):
            return media_type
    return _UNKNOWN


def _holder(workspace_id: str) -> str:
    """Who holds a stored file's object. It names the workspace, not the path, so a move changes no object."""
    return f"file:{workspace_id}"


def _in(workspace_id: str, folder: str = "") -> Predicate | None:
    """Every file of the workspace, or every file anywhere below ``folder``."""
    files = Q(StoredFile).where("workspace_id", workspace_id)
    return (files.where("folders", folder, Op.CONTAINS) if folder else files).build()


def _at(row: StoredFile, path: str, *, person: Person, now: datetime) -> StoredFile:
    folders = folders_of(path)
    return row.model_copy(update={
        "id": stored_file_id(row.workspace_id, path), "path": path, "folder": folders[-1] if folders else "", "folders": folders,
        "updated_by": person.user_id, "updated_at": now,
    })


def _exists(path: str) -> PathTaken:
    return PathTaken(f"{path!r} exists already")


@contextlib.asynccontextmanager
async def open_object(
    stores: ObjectStoreRegistry, object_id: str, name: str, *, start: int = 0, end: int | None = None,
) -> AsyncIterator[AsyncIterator[bytes]]:
    """The bytes of an object of the files store, from ``start`` up to, not including, ``end``; ``name`` is what the error calls it."""
    store = await stores.get_files()
    async with store.open(object_id, start=start, end=end) as chunks:
        if chunks is None:
            raise StoredBytesMissing(f"The contents of {name!r} are missing from the store")
        yield chunks


class StoredFiles:
    """Read and change the stored files of a workspace, as one person."""

    def __init__(self, sp: StorageProvider, stores: ObjectStoreRegistry) -> None:
        self._sp = sp
        self._stores = stores
        self._files = sp.get_storage(StoredFile)

    async def list(
        self, person: Person, workspace_id: str, *, under: str = "", recursive: bool = False, cursor: str | None = None, limit: int = 200,
    ) -> StoredFilePage:
        """What is directly in ``under`` (empty: the top), or with ``recursive`` every file below it."""
        await require_workspace(self._sp, person, workspace_id, AccessLevel.READ)
        if under:
            _checked(under)
        wanted = _in(workspace_id, under) if recursive else Q(StoredFile).where("workspace_id", workspace_id).where("folder", under).build()
        page = await self._files.find(wanted, CursorPage(cursor=cursor, length=limit), order_by=[OrderBy(field="path", direction="asc")])
        folders: set[str] = set()
        if not recursive and cursor is None:
            depth = under.count("/") + 1 if under else 0
            # ponytail: reads every row below the folder; a grouped query in the storage layer when workspaces keep very many files.
            async for row in iter_rows(self._files, predicate=_in(workspace_id, under)):
                if row.folder != under:
                    folders.add(row.folders[depth])
        return StoredFilePage(folders=sorted(folders), files=page.items, next_cursor=page.next_cursor)

    async def get(self, person: Person, workspace_id: str, path: str) -> StoredFile:
        """The file at ``path``; its bytes are read with :meth:`read`."""
        await require_workspace(self._sp, person, workspace_id, AccessLevel.READ)
        row = await self._files.get(stored_file_id(workspace_id, _checked(path)))
        if row is None:
            raise NotFoundError(f"There is no stored file at {path!r}")
        return row

    @contextlib.asynccontextmanager
    async def read(self, row: StoredFile, *, start: int = 0, end: int | None = None) -> AsyncIterator[AsyncIterator[bytes]]:
        """The bytes of a file :meth:`get` answered, from ``start`` up to, not including, ``end``. A file that is replaced
        meanwhile is still read as it was.
        """
        async with open_object(self._stores, row.object_id, row.path, start=start, end=end) as chunks:
            yield chunks

    async def write(
        self, person: Person, workspace_id: str, path: str, chunks: AsyncIterator[bytes], *, mime_type: str | None = None, overwrite: bool = True,
    ) -> StoredFile:
        """Store what ``chunks`` yields at ``path``. A source that fails leaves the file that was there."""
        await require_workspace(self._sp, person, workspace_id, AccessLevel.FULL)
        await self._refuse_taken(workspace_id, _checked(path), overwrite=overwrite)
        store = await self._stores.get_files()
        media_type = media_type_of(mime_type, path)
        stored = await store_on_record(self._sp, store, chunks, mime_type=media_type, filename=path.rsplit("/", 1)[-1])
        for _ in range(_TRIES):
            await self._refuse_taken(workspace_id, path, overwrite=overwrite)   # again: an upload can take long
            try:
                return await self._point(person, workspace_id, path, stored, media_type, overwrite=overwrite)
            except PathTaken:
                raise
            except ConflictError:
                continue        # somebody else created the file between the read and the insert
        raise ConflictError(f"{path!r} keeps changing; try again")

    async def _point(
        self, person: Person, workspace_id: str, path: str, stored: StoredBytes, media_type: str, *, overwrite: bool,
    ) -> StoredFile:
        """Make ``path`` name the new object, and let go of the one it named before."""
        now = datetime.now(UTC)
        async with self._sp.locking_transaction(models=(StoredFile, StoredObject, Workspace)) as conn:
            old = await self._files.get_for_update(stored_file_id(workspace_id, path), conn=conn)
            if old is None:
                await self._refuse_below_a_file(workspace_id, path, conn=conn)
            elif not overwrite:
                raise _exists(path)
            folders = folders_of(path)
            row = StoredFile(
                id=stored_file_id(workspace_id, path), workspace_id=workspace_id, path=path, folder=folders[-1] if folders else "", folders=folders,
                object_id=stored.id, size=stored.size, mime_type=media_type, sha256=stored.sha256,
                created_by=old.created_by if old else person.user_id, created_at=old.created_at if old else now,
                updated_by=person.user_id, updated_at=now,
            )
            saved = await (self._files.update(row, conn=conn) if old else self._files.create(row, conn=conn))
            for object_id in sorted({stored.id, *([old.object_id] if old else [])}):
                if object_id != stored.id:
                    await release(self._sp, object_id, _holder(workspace_id), conn=conn, now=now)
                elif not await hold(self._sp, object_id, _holder(workspace_id), conn=conn):
                    raise ServerError("the upload was removed before it could be saved; try again")
            await self._check_workspace(person, workspace_id, conn=conn)
        return saved

    async def _check_workspace(self, person: Person, workspace_id: str, *, conn: object) -> None:
        """Ask again with the workspace's row locked, since an upload can take long: it may be gone, or the access revoked.

        A deletion marks that row first and removes the files after, so no file is left behind.
        """
        workspace = await self._sp.get_storage(Workspace).get_for_update(workspace_id, conn=conn)
        if workspace is None or workspace.phase == "terminating":
            raise NotFoundError(f"Workspace {workspace_id!r} does not exist")
        require(person, workspace.access, AccessLevel.FULL, what=f"Workspace {workspace_id!r}")

    async def _refuse_below_a_file(self, workspace_id: str, path: str, *, conn: object | None = None) -> None:
        for folder in folders_of(path):
            if await self._files.get(stored_file_id(workspace_id, folder), conn=conn) is not None:
                raise PathTaken(f"{folder!r} is a file, so nothing can be kept in it")

    async def _refuse_taken(self, workspace_id: str, path: str, *, overwrite: bool) -> None:
        """Refuse a path that cannot be written before anything is read or moved.

        Two first writes of ``a`` and ``a/b`` at the same instant can both pass. Both files can still be opened, moved and deleted.
        """
        if await self._files.get(stored_file_id(workspace_id, path)) is not None:
            if not overwrite:
                raise _exists(path)
            return
        await self._refuse_below_a_file(workspace_id, path)
        if (await self._files.find(_in(workspace_id, path), OffsetPage(offset=0, length=1, want_total=False))).items:
            raise PathTaken(f"{path!r} is a folder")

    async def _files_at(self, workspace_id: str, path: str) -> tuple[bool, list[StoredFile]]:
        """``(is a file, rows)``: the file at ``path``, else everything below it. Nothing at all is refused."""
        row = await self._files.get(stored_file_id(workspace_id, path))
        if row is not None:
            return True, [row]
        rows = [row async for row in iter_rows(self._files, predicate=_in(workspace_id, path))]
        if not rows:
            raise NotFoundError(f"There is no stored file or folder at {path!r}")
        return False, rows

    async def move(self, person: Person, workspace_id: str, src: str, dst: str) -> int:
        """Move or rename a file, or a folder with all in it, at once or not at all. Answers how many files moved."""
        await require_workspace(self._sp, person, workspace_id, AccessLevel.FULL)
        if _checked(dst) == _checked(src) or dst.startswith(f"{src}/"):
            raise BadRequestError(f"{src!r} cannot be moved into itself")
        for _ in range(_TRIES):
            _, rows = await self._files_at(workspace_id, src)
            await self._refuse_taken(workspace_id, dst, overwrite=False)    # after the read, which can take long for a big folder
            with contextlib.suppress(_Changed):
                await self._move_rows(person, workspace_id, rows, src, dst)
                return len(rows)
        raise ConflictError(f"the files in {src!r} keep changing; try again")

    async def _move_rows(self, person: Person, workspace_id: str, rows: list[StoredFile], src: str, dst: str) -> None:
        now = datetime.now(UTC)
        moved = [_at(row, _checked(dst + row.path[len(src):]), person=person, now=now) for row in rows]
        gone = {row.id: row for row in rows}
        try:
            async with self._sp.locking_transaction(models=(StoredFile, Workspace)) as conn:
                # A row's id comes from its path, so each file leaves one row and gets another; rows are locked in the order of their ids.
                for row in sorted([*rows, *moved], key=lambda row: row.id):
                    if row.id not in gone:
                        await self._files.create(row, conn=conn)
                    elif not await self._files.delete_if(row.id, where={"object_id": [row.object_id]}, conn=conn):
                        raise _Changed
                await self._refuse_below_a_file(workspace_id, dst, conn=conn)
                await self._check_workspace(person, workspace_id, conn=conn)
        except PathTaken:
            raise
        except ConflictError:
            raise _exists(dst) from None

    async def delete(self, person: Person, workspace_id: str, path: str, *, recursive: bool = False) -> int:
        """Delete a file, or with ``recursive`` a folder and all in it. Answers how many files were deleted."""
        await require_workspace(self._sp, person, workspace_id, AccessLevel.FULL)
        for _ in range(_TRIES):
            is_file, rows = await self._files_at(workspace_id, _checked(path))
            if not is_file:
                if not recursive:
                    raise BadRequestError(f"{path!r} is a folder; pass recursive to delete everything in it")
                return await _delete_all(self._sp, _in(workspace_id, path))
            if await _delete_rows(self._sp, rows):
                return 1
        raise ConflictError(f"{path!r} keeps changing; try again")

    async def usage(self, person: Person, workspace_id: str) -> StoredFilesUsage:
        """How many files the workspace keeps, and their size."""
        await require_workspace(self._sp, person, workspace_id, AccessLevel.READ)
        sizes = [row.size async for row in iter_rows(self._files, predicate=_in(workspace_id))]
        return StoredFilesUsage(files=len(sizes), bytes=sum(sizes))


async def store_on_record(
    sp: StorageProvider, store: ObjectStore, chunks: AsyncIterator[bytes], *, mime_type: str, filename: str,
) -> StoredBytes:
    """Store what ``chunks`` yields. The object is on record without a holder then, so whatever goes wrong next the sweep removes it."""
    stored = await store.put_stream(chunks, mime_type=mime_type, filename=filename)
    try:
        await register(sp, stored.id, now=datetime.now(UTC))
    except BaseException:
        await drain_cleanup(_discard(store, stored.id))
        raise
    return stored


async def _discard(store: ObjectStore, object_id: str) -> None:
    try:
        await store.delete(object_id)
    except Exception:  # noqa: BLE001 - the failure the caller must see is the write's own
        logger.exception("the bytes of an upload that failed could not be removed: %s", object_id)


async def _delete_rows(sp: StorageProvider, rows: list[StoredFile]) -> int:
    """Delete these rows and let go of their objects. One that was replaced since it was read is left alone."""
    files, now, deleted = sp.get_storage(StoredFile), datetime.now(UTC), []
    async with sp.locking_transaction(models=(StoredFile, StoredObject)) as conn:
        for row in sorted(rows, key=lambda row: row.id):
            if await files.delete_if(row.id, where={"object_id": [row.object_id]}, conn=conn):
                deleted.append(row)
        for row in sorted(deleted, key=lambda row: row.object_id):
            await release(sp, row.object_id, _holder(row.workspace_id), conn=conn, now=now)
    return len(deleted)


async def _delete_all(sp: StorageProvider, wanted: Predicate | None) -> int:
    """Delete every matching file, a batch at a time, until there are none."""
    deleted = 0
    while rows := (await sp.get_storage(StoredFile).find(wanted, OffsetPage(offset=0, length=_BATCH, want_total=False))).items:
        deleted += await _delete_rows(sp, rows)
    return deleted


async def delete_workspace_files(sp: StorageProvider, workspace_id: str) -> int:
    """Delete every stored file of a workspace. Only for the deletion of the workspace itself: it asks nobody."""
    return await _delete_all(sp, _in(workspace_id))


__all__ = [
    "PathTaken", "StoredBytesMissing", "StoredFilePage", "StoredFiles", "StoredFilesUsage", "delete_workspace_files",
    "media_type_of", "open_object", "store_on_record",
]
