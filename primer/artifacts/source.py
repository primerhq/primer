"""Where the files of a page come from: the stored files of a workspace, or its disk. Both answer the files by their
path in the page and the one that opens; what happens to the source later changes nothing."""

from __future__ import annotations

import contextlib
from collections.abc import Collection
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from primer.access.person import Person
from primer.model.except_ import AccessDeniedError, BadRequestError, NotFoundError, WorkspaceUnreachableError
from primer.model.page_artifact import MAX_FILES, PageFile
from primer.object_store.stored_files import StoredFiles, media_type_of, store_on_record
from primer.workspace.reserved import reserved_tree_for_resolved
from primer.workspace.runtime.runtime_client import RuntimeError as RuntimeOpError

if TYPE_CHECKING:
    from primer.api.registries.object_store_registry import ObjectStoreRegistry
    from primer.int.object_store import ObjectStore
    from primer.int.storage_provider import StorageProvider
    from primer.int.workspace import Workspace
    from primer.model.stored_file import StoredFile

#: How many files an answer names.
_NAMED = 20
#: Where a walk over a disk stops, folders included: the whole disk is not read to say that it is too much.
_MOST_ENTRIES = 5 * MAX_FILES


async def from_stored_files(
    files: StoredFiles,
    person: Person,
    workspace_id: str,
    path: str,
    *,
    entry: str | None = None,
) -> tuple[dict[str, PageFile], str]:
    """The stored file or folder at ``path`` (empty: all of them). The page names the same objects, so nothing is copied."""
    folder = path.rstrip("/")
    rows: dict[str, StoredFile] = {}
    if folder:
        with contextlib.suppress(NotFoundError):    # then it can be a folder
            rows[PurePosixPath(folder).name] = await files.get(person, workspace_id, folder)
    cursor: str | None = None
    while not rows or cursor is not None:
        page = await files.list(person, workspace_id, under=folder, recursive=True, cursor=cursor)
        if not page.files and not rows and page.next_cursor is None:
            raise NotFoundError(f"There is no stored file or folder at {path!r}")
        rows.update({str(PurePosixPath(row.path).relative_to(folder)): row for row in page.files})
        if len(rows) > MAX_FILES:
            raise _too_many()
        cursor = page.next_cursor
    found = {name: PageFile.model_validate(row, from_attributes=True) for name, row in rows.items()}
    return found, _entry(found, entry, where=path)


async def from_disk(
    sp: StorageProvider,
    stores: ObjectStoreRegistry,
    disk: Workspace,
    path: str,
    *,
    entry: str | None = None,
) -> tuple[dict[str, PageFile], str]:
    """The file or folder at ``path`` on a workspace's disk, copied into the store of the files. One file that cannot be
    read fails it all. What a listing leaves out, such as links below a folder, is not taken."""
    if await reserved_tree_for_resolved(disk, path) is not None:
        raise BadRequestError(f"{path!r} is inside primer's own files")

    top = await disk.file_info(path)
    found = {PurePosixPath(path).name: path}
    if top.kind == "dir":
        below = await disk.list_files(path, recursive=True, skip_reserved=True, max_entries=_MOST_ENTRIES)
        if len(below) >= _MOST_ENTRIES:
            raise _too_many()
        found = {str(PurePosixPath(item.path).relative_to(top.path)): item.path for item in below if item.kind == "file"}
    if len(found) > MAX_FILES:
        raise _too_many()
    opens = _entry(found, entry, where=path)
    store = await stores.get_files()
    # ponytail: one after the other; several at once when pages of many files are slow to take.
    return {name: await _take(sp, store, disk, source, name) for name, source in sorted(found.items())}, opens


async def _take(sp: StorageProvider, store: ObjectStore, disk: Workspace, source: str, name: str) -> PageFile:
    """Copy one file on the disk into the store and answer its ``PageFile``."""
    media_type = media_type_of(None, name)
    try:
        stored = await store_on_record(
            sp, store, disk.read_file_stream(source), mime_type=media_type, filename=PurePosixPath(name).name,
        )
    except WorkspaceUnreachableError:     # it is the machine, not the file
        raise
    except (BadRequestError, NotFoundError, AccessDeniedError, RuntimeOpError) as exc:
        raise BadRequestError(f"{source!r} could not be taken: {getattr(exc, 'message', None) or exc}") from exc
    return PageFile(object_id=stored.id, size=stored.size, mime_type=media_type, sha256=stored.sha256)


def _entry(paths: Collection[str], named: str | None, *, where: str) -> str:
    """The file that opens: the one named, else ``index.html``, else the only HTML file there is."""
    pages = sorted(path for path in paths if path.lower().endswith((".html", ".htm")))
    if named is not None:
        if named in pages:
            return named
        raise BadRequestError(f"There is no HTML file {named!r} in {where!r}")
    if "index.html" in pages:
        return "index.html"
    if not pages:
        raise BadRequestError(f"There is no HTML file in {where!r}")
    if len(pages) > 1:
        raise BadRequestError(f"{where!r} has no index.html. Name the file that opens, one of: {', '.join(pages[:_NAMED])}")
    return pages[0]


def _too_many() -> BadRequestError:
    return BadRequestError(f"A page holds at most {MAX_FILES} files, and there are more here.")


__all__ = ["from_disk", "from_stored_files"]
