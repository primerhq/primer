"""The server's file operations below a local workspace root. None of them follows a link.

A workspace's own commands write below its root and the server is not confined, so the server follows nothing they
leave there. Each operation opens the root once, walks the path part by part (``openat`` with ``O_NOFOLLOW``) and acts
relative to the parent's descriptor: nothing is checked first and used later. The root itself is the operator's and may
be a link.

A path is given below the root, absolute or relative, without ``..``. In the part of a workspace that belongs to the
user, where links that stay inside are legitimate, resolve and contain first (:func:`contained`) and pass the result.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import secrets
import shutil
import stat
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

logger = logging.getLogger(__name__)

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_BINARY = getattr(os, "O_BINARY", 0)
# A folder on the way is only passed through, so it is opened to be searched, not read. O_DIRECTORY must stay with it:
# O_PATH and O_NOFOLLOW alone open a link itself instead of failing.
# macOS's O_SEARCH (sys/fcntl.h) is O_EXEC | O_DIRECTORY. Python names it only when it was built with a new enough SDK,
# which python.org's was not. A kernel before macOS 13 ignores the O_EXEC bit and opens the folder to read it.
_WITHOUT_O_SEARCH = 0x40000000 | _DIRECTORY if sys.platform == "darwin" else os.O_RDONLY
_SEARCH = getattr(os, "O_PATH", getattr(os, "O_SEARCH", _WITHOUT_O_SEARCH))
# shortcut: a platform without dir_fd (Windows, which has no command sandbox either) uses the joined path as it is.
_DIR_FD = os.open in os.supports_dir_fd


class Refused(OSError):
    """A link, or something that is not a regular file, where the server needs a folder or a file."""


def _refuse(what: str, rel: str) -> Refused:
    message = f"refusing {what} below the workspace root: {rel}"
    logger.warning("%s", message)
    return Refused(errno.ELOOP, message)


def _below(path: Path, base: Path) -> list[str] | None:
    """The names of ``path`` below ``base``, or ``None``. Not ``Path.relative_to``: on Python 3.12 that builds every parent
    of the path, and this runs more than once for each file of a listing or an archive."""
    depth = len(base.parts)
    if list(map(os.path.normcase, path.parts[:depth])) != list(map(os.path.normcase, base.parts)):
        return None
    return list(path.parts[depth:])


def _parts(root: Path, path: str | os.PathLike[str]) -> list[str]:
    """``path`` as the names below ``root``; none for the root itself."""
    given = Path(path)
    names: list[str] | None = list(given.parts)
    if given.is_absolute():
        names = _below(given, root)
        if names is None:
            names = _below(given, root.resolve())
        if names is None:
            raise ValueError(f"path is not below the workspace root: {os.fspath(path)!r}")
    if ".." in names:
        raise ValueError(f"path below the workspace root must not contain '..': {os.fspath(path)!r}")
    return names


def _is_link(name: str, dir_fd: int | None) -> bool:
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)
    except OSError:
        return False


@contextlib.contextmanager
def _folder(root: Path, parts: list[str], *, create: bool = False) -> Iterator[int | str]:
    """A descriptor of the folder ``root/parts``, reached without following a link."""
    if not _DIR_FD:
        path = root.joinpath(*parts)
        if create:
            path.mkdir(parents=True, exist_ok=True)
        yield str(path)
        return
    if create:
        # The root is the server's own path: making what is below it may make it too.
        os.makedirs(root, exist_ok=True)
    fd = os.open(root, _SEARCH | _DIRECTORY)
    try:
        for depth, part in enumerate(parts, start=1):
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, dir_fd=fd)
            try:
                below = os.open(part, _SEARCH | _DIRECTORY | _NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                if _is_link(part, fd):
                    raise _refuse("a link", "/".join(parts[:depth])) from exc
                raise
            os.close(fd)
            fd = below
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def _entry(root: Path, path: str | os.PathLike[str], *, create: bool = False) -> Iterator[tuple[str, int | None, str]]:
    """``(name, dir_fd, rel)`` for the entry ``path`` names; ``create`` makes the folders above it."""
    root = Path(root)
    parts = _parts(root, path)
    if not parts:
        raise IsADirectoryError(errno.EISDIR, "is the workspace root")
    with _folder(root, parts[:-1], create=create) as folder:
        if isinstance(folder, str):
            yield os.path.join(folder, parts[-1]), None, "/".join(parts)
        else:
            yield parts[-1], folder, "/".join(parts)


def contained(root: Path, path: str | os.PathLike[str]) -> Path:
    """``root/path`` with its links resolved, refused when that leaves the root."""
    base = Path(root).resolve()
    target = (base / path).resolve()
    if not target.is_relative_to(base):
        raise _refuse("a path that leaves the root", os.fspath(path))
    return target


def make_user_folder(root: Path, path: str) -> None:
    """``mkdir -p`` in the user's part of the workspace: links that stay inside are followed, then nothing else is."""
    makedirs(root, contained(root, path))


def lstat(root: Path, path: str | os.PathLike[str]) -> os.stat_result | None:
    """The entry's own stat (a link is not followed), or ``None`` when there is none."""
    try:
        if not _parts(Path(root), path):
            return os.stat(root)
        with _entry(root, path) as (name, fd, _):
            return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return None


def listdir(root: Path, path: str | os.PathLike[str]) -> list[tuple[str, os.stat_result]]:
    """The names in a folder, each with its own (not followed) stat."""
    root = Path(root)
    out: list[tuple[str, os.stat_result]] = []
    with _folder(root, _parts(root, path)) as folder:
        # The walk's descriptor only searches; listing needs one that reads (without dir_fd ``folder`` is a path).
        readable = folder if isinstance(folder, str) else os.open(".", os.O_RDONLY | _DIRECTORY, dir_fd=folder)
        try:
            with os.scandir(readable) as entries:
                for entry in entries:
                    with contextlib.suppress(OSError):
                        out.append((entry.name, entry.stat(follow_symlinks=False)))
        finally:
            if readable is not folder:
                os.close(readable)
    return out


def readlink(root: Path, path: str | os.PathLike[str]) -> str:
    with _entry(root, path) as (name, fd, _):
        return os.readlink(name, dir_fd=fd)


def open_file(root: Path, path: str | os.PathLike[str], flags: int, *, create_parents: bool = False) -> int:
    """Open a regular file and return its descriptor. A FIFO or a device in its place is refused without blocking."""
    with _entry(root, path, create=create_parents) as (name, fd, rel):
        return _open_regular(name, fd, rel, flags)


def _open_regular(name: str, dir_fd: int | None, rel: str, flags: int) -> int:
    try:
        handle = os.open(name, flags | _NOFOLLOW | _NONBLOCK | _BINARY, 0o666, dir_fd=dir_fd)
    except OSError as exc:
        if _is_link(name, dir_fd):
            raise _refuse("a link", rel) from exc
        if exc.errno in (errno.ENXIO, errno.EOPNOTSUPP):
            raise _refuse("a special file", rel) from exc
        raise
    mode = os.fstat(handle).st_mode
    if stat.S_ISREG(mode):
        return handle
    os.close(handle)
    if stat.S_ISDIR(mode):
        raise IsADirectoryError(errno.EISDIR, f"is a directory: {rel}")
    raise _refuse("a special file", rel)


class LastFolder:
    """``lstat`` and ``open_read`` for many files taken folder by folder, inside one call and one thread. The folder of the
    last file stays open, so it is walked to once and not for every file in it. It was reached without following a link,
    and a link put in its place afterwards is not what the open descriptor refers to."""

    def __init__(self, root: Path) -> None:
        self._root = Path(root)
        self._walk: contextlib.AbstractContextManager[int | str] | None = None
        self._parts: list[str] = []
        self._folder: int | str = ""

    def __enter__(self) -> LastFolder:
        return self

    def __exit__(self, *_: object) -> None:
        walk, self._walk = self._walk, None
        if walk is not None:
            walk.__exit__(None, None, None)

    def _entry(self, parts: list[str]) -> tuple[str, int | None, str]:
        if self._walk is None or parts[:-1] != self._parts:
            self.__exit__()
            walk = _folder(self._root, parts[:-1])
            self._folder, self._parts, self._walk = walk.__enter__(), parts[:-1], walk
        if isinstance(self._folder, str):
            return os.path.join(self._folder, parts[-1]), None, "/".join(parts)
        return parts[-1], self._folder, "/".join(parts)

    def lstat(self, path: str | os.PathLike[str]) -> os.stat_result | None:
        """:func:`lstat`, from the held folder."""
        parts = _parts(self._root, path)
        try:
            if not parts:
                return os.stat(self._root)
            name, fd, _ = self._entry(parts)
            return os.stat(name, dir_fd=fd, follow_symlinks=False)
        except (FileNotFoundError, NotADirectoryError):
            return None

    def open_read(self, path: str | os.PathLike[str]) -> BinaryIO:
        """:func:`open_read`, from the held folder."""
        name, fd, rel = self._entry(_parts(self._root, path))
        return os.fdopen(_open_regular(name, fd, rel, os.O_RDONLY), "rb")


def open_read(root: Path, path: str | os.PathLike[str]) -> BinaryIO:
    return os.fdopen(open_file(root, path, os.O_RDONLY), "rb")


def read_bytes(root: Path, path: str | os.PathLike[str]) -> bytes:
    with open_read(root, path) as handle:
        return handle.read()


def append(root: Path, path: str | os.PathLike[str], data: bytes, *, end_previous_line: bool = False) -> None:
    """Add ``data`` to the end of a file (made if absent); ``end_previous_line`` puts a missing newline first."""
    handle = open_file(root, path, os.O_RDWR | os.O_APPEND | os.O_CREAT, create_parents=True)
    with os.fdopen(handle, "a+b") as out:
        if end_previous_line and out.seek(0, os.SEEK_END) > 0:
            out.seek(-1, os.SEEK_END)
            if out.read(1) != b"\n":
                data = b"\n" + data
        out.write(data)


def write(root: Path, path: str | os.PathLike[str], data: bytes, *, mode: int | None = None, fsync: bool = False) -> None:
    """Replace a file in one step (a temp file beside it, renamed over it), so a reader never sees it half written and a
    link in its place is replaced, not followed. An existing file keeps its mode unless ``mode`` says otherwise."""
    with _entry(root, path, create=True) as (name, fd, _):
        if mode is None:
            with contextlib.suppress(OSError):
                found = os.stat(name, dir_fd=fd, follow_symlinks=False)
                mode = stat.S_IMODE(found.st_mode) if stat.S_ISREG(found.st_mode) else None
        # The target's name is not part of it: a name the file system takes must not make a temp name it refuses.
        temp = os.path.join(os.path.dirname(name), f".{secrets.token_hex(6)}.tmp")
        handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _BINARY, 0o666, dir_fd=fd)
        try:
            with os.fdopen(handle, "wb") as out:
                out.write(data)
                out.flush()
                if mode is not None and hasattr(os, "fchmod"):
                    with contextlib.suppress(OSError):  # a mode is best effort
                        os.fchmod(out.fileno(), mode)
                if fsync:
                    os.fsync(out.fileno())
            os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp, dir_fd=fd)
            raise


def makedirs(root: Path, path: str | os.PathLike[str], *, exist_ok: bool = True) -> None:
    root = Path(root)
    if not exist_ok:
        with _entry(root, path, create=True) as (name, fd, _):
            os.mkdir(name, dir_fd=fd)
        return
    with _folder(root, _parts(root, path), create=True):
        pass


def unlink(root: Path, path: str | os.PathLike[str], *, missing_ok: bool = False) -> None:
    try:
        with _entry(root, path) as (name, fd, _):
            os.unlink(name, dir_fd=fd)
    except FileNotFoundError:
        if not missing_ok:
            raise


def drop_link(root: Path, path: str | os.PathLike[str]) -> None:
    """Remove a link left where a file or folder of the server's own goes (the link, never what it points to)."""
    with contextlib.suppress(FileNotFoundError, IsADirectoryError), _entry(root, path) as (name, fd, _):  # not the root itself
        if _is_link(name, fd):
            os.unlink(name, dir_fd=fd)


def rmdir(root: Path, path: str | os.PathLike[str]) -> None:
    with _entry(root, path) as (name, fd, _):
        os.rmdir(name, dir_fd=fd)


def rmtree(root: Path, path: str | os.PathLike[str], *, ignore_errors: bool = False) -> None:
    """Remove a folder and what is in it. A link in its place is removed itself."""
    try:
        with _entry(root, path) as (name, fd, _):
            if _is_link(name, fd):
                os.unlink(name, dir_fd=fd)
            else:
                shutil.rmtree(name, dir_fd=fd)
    except OSError:
        if not ignore_errors:
            raise


def rename(root: Path, source: str | os.PathLike[str], destination: str | os.PathLike[str]) -> None:
    """Rename within the root, making the destination's folders. A link is moved as a link."""
    # shortcut: no copy fallback across file systems; a mount inside a workspace would need one.
    with _entry(root, source) as (old, old_fd, _), _entry(root, destination, create=True) as (new, new_fd, _):
        os.rename(old, new, src_dir_fd=old_fd, dst_dir_fd=new_fd)
