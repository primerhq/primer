"""The filesystem object store: ``<root>/<2 hex>/<2 hex>/<id>`` plus a ``<id>.json`` sidecar, in a folder every server
pod mounts at the same path. Each file is written aside, synced and renamed, the bytes first.

A root needs the ``.primer-artifact-root`` marker, so a pod without the shared volume refuses instead of writing to its
own disk. Paths never leave the root: ids are validated, shard folders must be real and resolve inside it (the root
itself may be a link) and files are opened with ``O_NOFOLLOW``. File work runs in a thread.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import functools
import hashlib
import json
import logging
import os
import secrets
import stat
import tempfile
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, ClassVar, TypeVar

from primer.object_store.ids import is_backend_artifact_id, new_backend_artifact_id
from primer.int.object_store import READ_CHUNK, ArtifactBlob, ObjectInfo, ObjectStore, StoredBytes
from primer.model.except_ import ConfigError
from primer.model.providers.object_store import ObjectStoreProvider, ObjectStoreProviderType

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: The file a prepared root holds. Its presence is what tells a process that the folder at ``root`` is the one the provider was prepared on.
ROOT_MARKER = ".primer-artifact-root"

_MARKER_TEXT = (
    b"This folder holds the files of a primer object store. Every primer server pod (the API and every worker) mounts it at the same path.\n"
    b"Do not edit or remove what it holds.\n"
)
_STARTED_EMPTY_LINE = "Started empty in place of a missing folder at "
_SIDECAR_SUFFIX = ".json"
# O_NONBLOCK keeps an open of a planted FIFO from hanging the thread; it changes nothing for a regular file.
_OPEN_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_OPEN_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


#: Cleanups of puts cancelled while their write was running. The event loop keeps only weak references to tasks, so they are held here until
#: they finish.
_PENDING_CLEANUPS: set[asyncio.Task[None]] = set()


class UnsafeArtifactPath(ValueError):
    """A path below the root that could lead outside it: a link, a non-regular file, or a folder resolving elsewhere."""


def _reason(exc: OSError) -> str:
    return exc.strerror or str(exc)


def _require_absolute(root: str) -> None:
    if not isinstance(root, str) or not root or not os.path.isabs(root):
        raise ConfigError(f"object store folder {root!r} must be an absolute path")
    # A NUL makes every os call raise a bare ValueError (a 500 through the REST route), so it is refused here, by name.
    if "\x00" in root:
        raise ConfigError(f"object store folder {root!r} must not contain a NUL character")


def _not_writable(root: str, exc: OSError) -> ConfigError:
    return ConfigError(f"object store folder {root!r} is not writable: {_reason(exc)}")


def _write_probe(root: str) -> None:
    """Create, write, sync and remove a temporary file in ``root``."""
    name: str | None = None
    try:
        fd, name = tempfile.mkstemp(prefix=".primer-write-probe-", suffix=".tmp", dir=root)
        with os.fdopen(fd, "wb") as handle:
            handle.write(b"primer write probe")
            handle.flush()
            os.fsync(handle.fileno())
        os.unlink(name)
        name = None
    except OSError as exc:
        raise _not_writable(root, exc) from exc
    finally:
        if name is not None:
            with contextlib.suppress(OSError):
                os.unlink(name)


def _fsync_dir(path: Path | str) -> None:
    """Sync a folder, so the entries renamed into it or created in it survive a crash. A filesystem that cannot sync a folder says EINVAL or
    ENOTSUP, and there is nothing more to do on it."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
            raise
    finally:
        os.close(fd)


def _write_atomic(path: Path, payload: bytes) -> None:
    """Write ``payload`` to a new temporary file next to ``path``, sync it and rename it over ``path``. The temporary file never follows a link."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, _OPEN_NEW, 0o666)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


#: Entries that do not make a folder "hold files" for :func:`prepare_root`: the ``lost+found`` of a freshly formatted volume, the marker and
#: the temporary files of a preparation.
_NOT_CONTENT_PREFIXES = (".primer-write-probe-", ROOT_MARKER, "." + ROOT_MARKER + ".")


def _holds_content(root: str) -> bool:
    try:
        names = os.listdir(root)
    except OSError as exc:
        raise ConfigError(f"object store folder {root!r} cannot be listed: {_reason(exc)}") from exc
    return any(name != "lost+found" and not name.startswith(_NOT_CONTENT_PREFIXES) for name in names)


def prepare_root(root: str, *, note: bytes = b"") -> None:
    """Create ``root`` when missing, check that it takes a write and add the marker (on create, on a new root and by
    Test).

    A non-empty folder without the marker is refused, so ``/`` or a data folder is never taken over. Raises
    :class:`ConfigError` naming the root.
    """
    _require_absolute(root)
    if os.path.lexists(root) and not os.path.isdir(root):
        raise ConfigError(f"object store folder {root!r} is not a directory")
    # Listed first: the marker goes in before any file, so a process that prepares the folder meanwhile is not mistaken
    # for someone else's files.
    if os.path.isdir(root) and _holds_content(root) and not (Path(root) / ROOT_MARKER).is_file():
        raise ConfigError(
            f"object store folder {root!r} already holds files and has no {ROOT_MARKER} marker, so it is not an object store folder; "
            "name a new or empty folder"
        )
    try:
        os.makedirs(root, exist_ok=True)
    except OSError as exc:
        raise _not_writable(root, exc) from exc
    _write_probe(root)
    marker = Path(root) / ROOT_MARKER
    if not marker.is_file():
        try:
            _write_atomic(marker, _MARKER_TEXT + note)
            _fsync_dir(root)
        except OSError as exc:
            raise _not_writable(root, exc) from exc


def _root_missing(root: str) -> ConfigError:
    return ConfigError(
        f"object store folder {root!r} does not exist in this process; mount the shared object store volume at this path in every server pod "
        "(the API and every worker)"
    )


def _marker_missing(root: str) -> ConfigError:
    # The message never says to save the provider again: that could mark a pod's own empty mount point as the shared
    # root.
    return ConfigError(
        f"object store folder {root!r} has no {ROOT_MARKER} marker in this process, so the shared object store volume is not mounted here: mount the "
        "shared object store volume at this path in every server pod (the API and every worker). A new store starts in a new or empty folder: "
        "register a provider with that root"
    )


def _require_marker(root: str) -> None:
    """Refuse a root that has lost its marker (the volume is gone from this process) without creating anything."""
    if not os.path.exists(root):
        raise _root_missing(root)
    if not (Path(root) / ROOT_MARKER).is_file():
        raise _marker_missing(root)


def ready_root(root: str, start_empty: bool) -> None:
    """Refuse a root without its marker, or, with ``start_empty``, start a fresh folder there and say so in its marker,
    which every process reads.
    """
    if (Path(root) / ROOT_MARKER).is_file():
        return
    if not start_empty:
        _require_marker(root)
        return
    prepare_root(root, note=f"{_STARTED_EMPTY_LINE}{datetime.now(UTC).isoformat()}\n".encode())
    logger.warning(
        "object store folder %r was missing or empty, so an empty one was started; files kept there before cannot be read until the old "
        "folder is back",
        root,
    )


def started_empty_at(root: str) -> datetime | None:
    """When the folder at ``root`` was started empty because the old one was gone."""
    try:
        lines = (Path(root) / ROOT_MARKER).read_text(encoding="utf-8").splitlines()
        return next(
            (datetime.fromisoformat(line.removeprefix(_STARTED_EMPTY_LINE)).astimezone(UTC)
             for line in lines if line.startswith(_STARTED_EMPTY_LINE)),
            None,
        )
    except (OSError, ValueError):
        return None


def check_root(root: str) -> None:
    """Refuse a root this process cannot use (not absolute, missing, no marker, or not writable) with
    :class:`ConfigError`. It creates nothing.
    """
    _require_absolute(root)
    if not os.path.exists(root):
        raise _root_missing(root)
    if not os.path.isdir(root):
        raise ConfigError(f"object store folder {root!r} is not a directory")
    _require_marker(root)
    _write_probe(root)


def _sidecar_of(path: Path) -> Path:
    return path.with_name(path.name + _SIDECAR_SUFFIX)


def _shard_dir(root: str, path: Path, *, create: bool) -> Path | None:
    """The checked folder of ``path``: every shard folder below the root is a real folder (never a link) and resolves
    inside it. Without ``create`` a missing one is ``None``.
    """
    current = Path(root)
    for part in path.parent.relative_to(root).parts:
        current = current / part
        if create:
            try:
                os.mkdir(current)
            except FileExistsError:
                pass
            else:
                _fsync_dir(current.parent)          # the new folder's entry in its parent survives a crash
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            if create:
                raise
            return None
        if not stat.S_ISDIR(mode):
            raise UnsafeArtifactPath(f"{str(current)!r} is not a folder; a link there could lead outside the object store folder {root!r}")
    resolved_root = os.path.realpath(root)
    resolved = os.path.realpath(current)
    if os.path.commonpath([resolved_root, resolved]) != resolved_root:
        raise UnsafeArtifactPath(f"{str(current)!r} resolves to {resolved!r}, outside the object store folder {root!r}")
    return current


def _open_nofollow(path: Path) -> BinaryIO:
    try:
        fd = os.open(path, _OPEN_READ)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise UnsafeArtifactPath(f"{str(path)!r} is a link; artifact files are never read through a link") from exc
        raise
    handle = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
        handle.close()
        raise UnsafeArtifactPath(f"{str(path)!r} is not a regular file")
    return handle


def _read_nofollow(path: Path) -> bytes:
    with _open_nofollow(path) as handle:
        return handle.read()


def _write_files(root: str, path: Path, data: bytes, sidecar: bytes, start_empty: bool) -> None:
    """Write the bytes, then the sidecar; a failed sidecar removes the bytes.

    The root is made ready on every put: the store is cached, so a volume that went away later would otherwise be
    written into an empty mount point.
    """
    ready_root(root, start_empty)
    _shard_dir(root, path, create=True)
    _write_atomic(path, data)
    try:
        _write_atomic(_sidecar_of(path), sidecar)
        _fsync_dir(path.parent)                     # both renames survive a crash
    except BaseException:
        for written in (_sidecar_of(path), path):
            with contextlib.suppress(OSError):
                os.unlink(written)
        raise


def _parse_sidecar(raw: bytes) -> tuple[str, str | None, int]:
    """``(mime_type, filename, size)`` from a sidecar. Raises ``ValueError`` for anything that is not the object a put writes."""
    meta = json.loads(raw.decode("utf-8"))
    if not isinstance(meta, dict):
        raise ValueError("not a JSON object")
    mime_type, filename, size = meta.get("mime_type"), meta.get("filename"), meta.get("size")
    if not isinstance(mime_type, str):
        raise ValueError("mime_type is missing or not text")
    if filename is not None and not isinstance(filename, str):
        raise ValueError("filename is not text")
    if not isinstance(size, int) or isinstance(size, bool):
        raise ValueError("size is missing or not a number")
    return mime_type, filename, size


def _open_checked(root: str, path: Path) -> tuple[BinaryIO, ObjectInfo] | None:
    """The open file and its facts, or ``None`` when a file is missing, unsafe or unreadable or the size disagrees with
    the sidecar: a damaged artifact is never served. The caller closes the file.
    """
    try:
        if _shard_dir(root, path, create=False) is None:
            return None
        sidecar = _read_nofollow(_sidecar_of(path))
        handle = _open_nofollow(path)
    except FileNotFoundError:
        return None
    except UnsafeArtifactPath as exc:
        logger.warning("filesystem object store: refused to read %s: %s", path.name, exc)
        return None
    try:
        mime_type, filename, size = _parse_sidecar(sidecar)
    except ValueError as exc:                   # a JSON or UTF-8 decode error is a ValueError too
        handle.close()
        logger.warning("filesystem object store: the sidecar of %s cannot be read (%s); the artifact reads as missing", path.name, exc)
        return None
    found = os.fstat(handle.fileno()).st_size
    if found != size:
        handle.close()
        logger.warning(
            "filesystem object store: %s holds %d bytes but its sidecar says %d; the artifact reads as missing", path.name, found, size,
        )
        return None
    return handle, ObjectInfo(id=path.name, size=size, mime_type=mime_type, filename=filename)


def _read_files(root: str, path: Path) -> ArtifactBlob | None:
    opened = _open_checked(root, path)
    if opened is None:
        return None
    handle, info = opened
    with handle:
        return ArtifactBlob(data=handle.read(), mime_type=info.mime_type, filename=info.filename)


def _stat_files(root: str, path: Path) -> ObjectInfo | None:
    opened = _open_checked(root, path)
    if opened is None:
        return None
    handle, info = opened
    handle.close()
    return info


def _remove_files(root: str, path: Path) -> None:
    """Remove the sidecar, then the bytes; missing files are fine. ``unlink`` removes a link itself, never the file it points at."""
    try:
        if _shard_dir(root, path, create=False) is None:
            return
    except UnsafeArtifactPath as exc:
        logger.warning("filesystem object store: refused to delete %s: %s", path.name, exc)
        return
    for target in (_sidecar_of(path), path):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(target)


def _cleanup_done(task: asyncio.Task[None]) -> None:
    _PENDING_CLEANUPS.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.warning("filesystem object store: removing the files of a cancelled put failed: %s", task.exception())


class _StreamFile:
    """The file a streamed put grows next to its target. Every method runs in a thread, one at a time."""

    def __init__(self, root: str, path: Path, start_empty: bool) -> None:
        self._root, self._path = root, path
        self._start_empty = start_empty
        self._tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
        self._handle: BinaryIO | None = None

    def begin(self) -> None:
        ready_root(self._root, self._start_empty)
        _shard_dir(self._root, self._path, create=True)
        self._handle = os.fdopen(os.open(self._tmp, _OPEN_NEW, 0o666), "wb")

    def write(self, chunk: bytes) -> None:
        assert self._handle is not None
        self._handle.write(chunk)

    def commit(self, sidecar: bytes) -> None:
        assert self._handle is not None
        self._handle.flush()
        os.fsync(self._handle.fileno())
        self._handle.close()
        os.replace(self._tmp, self._path)
        _write_atomic(_sidecar_of(self._path), sidecar)
        _fsync_dir(self._path.parent)

    def discard(self) -> None:
        if self._handle is not None:
            with contextlib.suppress(OSError):  # a full disk fails the flush in close
                self._handle.close()
        for written in (_sidecar_of(self._path), self._path, self._tmp):
            with contextlib.suppress(OSError):
                os.unlink(written)


async def _in_thread(fn: Callable[..., T], *args: Any) -> T:
    """Run ``fn`` in a thread. A cancel, however often it is repeated, is raised only once the thread is done, so a
    cleanup never races it."""
    work = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    cancel: asyncio.CancelledError | None = None
    while not work.done():
        try:
            await asyncio.wait([work])
        except asyncio.CancelledError as exc:
            cancel = cancel or exc
    if cancel is None:
        return work.result()
    if not work.cancelled():
        work.exception()   # retrieve it: the cancel is what the caller sees
    raise cancel


async def _iter_file(handle: BinaryIO, start: int, stop: int) -> AsyncIterator[bytes]:
    await asyncio.to_thread(handle.seek, start)
    while start < stop:
        chunk = await asyncio.to_thread(handle.read, min(READ_CHUNK, stop - start))
        if not chunk:
            return
        start += len(chunk)
        yield chunk


class FilesystemObjectStore(ObjectStore):
    """Artifacts as files under ``root``, a folder shared by every server pod. Its ids are not database ids, so the routing store records them."""

    needs_location_record: ClassVar[bool] = True

    def __init__(self, root: str, *, start_empty: bool = False) -> None:
        # No IO here: the factory builds stores for rows whose root this process may not see (the checks and tests build with fake roots).
        self._root = root
        self._start_empty = start_empty

    @property
    def root(self) -> str:
        return self._root

    def serves(self, row: ObjectStoreProvider) -> bool:
        """True for a filesystem row whose root is this store's, compared as the paths the store writes under (``Path`` drops a trailing slash
        and a ``.`` component, and keeps a ``..``)."""
        if row.provider is not ObjectStoreProviderType.FILESYSTEM:
            return False
        return Path(row.config.root) == Path(self._root)

    async def initialize(self) -> None:
        def ready() -> None:
            if self._start_empty:
                ready_root(self._root, True)
            check_root(self._root)

        await asyncio.to_thread(ready)

    def path_for(self, artifact_id: str) -> Path:
        """``root/<hex[0:2]>/<hex[2:4]>/<id>``. Raises ``ValueError`` for an id that is not a backend artifact id, before any path is built."""
        if not is_backend_artifact_id(artifact_id):
            raise ValueError(f"{artifact_id!r} is not a backend artifact id")
        hexpart = artifact_id.removeprefix("artifact-")
        return Path(self._root) / hexpart[:2] / hexpart[2:4] / artifact_id

    def _path_or_none(self, artifact_id: str, verb: str) -> Path | None:
        try:
            return self.path_for(artifact_id)
        except ValueError:
            logger.warning("filesystem object store %r: refused to %s %r, which is not a backend artifact id", self._root, verb, artifact_id)
            return None

    async def put(self, *, data: bytes, mime_type: str, filename: str | None = None) -> str:
        artifact_id = new_backend_artifact_id()
        path = self.path_for(artifact_id)
        sidecar = json.dumps({"mime_type": mime_type, "filename": filename, "size": len(data)}, ensure_ascii=False).encode("utf-8")
        write = asyncio.ensure_future(
            asyncio.to_thread(_write_files, self._root, path, data, sidecar, self._start_empty),
        )
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            # The caller went away and the thread cannot be stopped: once it finishes, remove what no one can ever ask
            # for.
            write.add_done_callback(functools.partial(self._remove_after_cancel, path))
            raise
        return artifact_id

    def _remove_after_cancel(self, path: Path, write: asyncio.Future[None]) -> None:
        if not write.cancelled():
            write.exception()   # retrieve it: no one is waiting for this write any more
        cleanup = asyncio.ensure_future(asyncio.to_thread(_remove_files, self._root, path))
        _PENDING_CLEANUPS.add(cleanup)
        cleanup.add_done_callback(_cleanup_done)

    async def put_stream(
        self, chunks: AsyncIterator[bytes], *, mime_type: str, filename: str | None = None,
    ) -> StoredBytes:
        artifact_id = new_backend_artifact_id()
        file = _StreamFile(self._root, self.path_for(artifact_id), self._start_empty)
        digest = hashlib.sha256()
        size = 0
        try:
            await _in_thread(file.begin)
            async for chunk in chunks:
                digest.update(chunk)
                size += len(chunk)
                await _in_thread(file.write, chunk)
            sidecar = json.dumps({"mime_type": mime_type, "filename": filename, "size": size}, ensure_ascii=False)
            await _in_thread(file.commit, sidecar.encode("utf-8"))
        except BaseException:
            await _in_thread(file.discard)
            raise
        return StoredBytes(id=artifact_id, size=size, sha256=digest.hexdigest())

    @contextlib.asynccontextmanager
    async def open(
        self, artifact_id: str, *, start: int = 0, end: int | None = None,
    ) -> AsyncIterator[AsyncIterator[bytes] | None]:
        path = self._path_or_none(artifact_id, "read")
        opened = None if path is None else await asyncio.to_thread(_open_checked, self._root, path)
        if opened is None:
            yield None
            return
        handle, info = opened
        try:
            yield _iter_file(handle, start, info.size if end is None else min(end, info.size))
        finally:
            await asyncio.to_thread(handle.close)

    async def stat(self, artifact_id: str) -> ObjectInfo | None:
        path = self._path_or_none(artifact_id, "read")
        return None if path is None else await asyncio.to_thread(_stat_files, self._root, path)

    async def get(self, artifact_id: str) -> ArtifactBlob | None:
        path = self._path_or_none(artifact_id, "read")
        if path is None:
            return None
        return await asyncio.to_thread(_read_files, self._root, path)

    async def delete(self, artifact_id: str) -> None:
        path = self._path_or_none(artifact_id, "delete")
        if path is None:
            return
        await asyncio.to_thread(_remove_files, self._root, path)

    async def aclose(self) -> None:
        return None


__all__ = ["ROOT_MARKER", "FilesystemObjectStore", "UnsafeArtifactPath", "check_root", "prepare_root", "started_empty_at"]
