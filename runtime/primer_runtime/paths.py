"""The paths of the protocol on Windows.

On the wire a path is always written the Unix way, ``/c/Users/x``, on every system, so the platform needs no Windows rules.
The runtime converts at its own edge with :func:`to_native` and :func:`to_wire`. On Linux and macOS both return what
they are given, and :func:`check_name` accepts everything.
"""

from __future__ import annotations

import ntpath
import os
import pathlib
import re
import sys

from primer_runtime.protocol import ErrorCode

WINDOWS = sys.platform == "win32"

# Characters Windows cannot have in a name. A colon would name a hidden stream inside a file, not a file.
_BAD_CHARS = frozenset('<>:"|?*') | frozenset(map(chr, range(32)))


def to_native(path: str, *, windows: bool = WINDOWS) -> str:
    """``/c/Users/x`` as ``C:\\Users\\x``; a relative path only changes its slashes.

    Refused (:class:`~primer_runtime.ops.OpError`, ``EACCES``): what names a place some other way, that is a drive
    letter, a share, and an absolute path that does not start with a drive (``/tmp``).
    """
    if not windows:
        return path
    if path.startswith("/") and not path.startswith("//"):
        drive, _, rest = path[1:].partition("/")
        if len(drive) == 1 and drive.isascii() and drive.isalpha():
            return f"{drive.upper()}:\\{rest}".replace("/", "\\")
    elif not path.startswith(("\\", "//")) and not ntpath.splitdrive(path)[0]:
        return path.replace("/", "\\")
    from primer_runtime.ops import OpError

    raise OpError(ErrorCode.EACCES, f"Path escapes workspace root: {path!r}")


def to_wire(path: str | os.PathLike[str], *, windows: bool = WINDOWS) -> str:
    """``C:\\Users\\x`` as ``/c/Users/x``: the form every path is sent back in."""
    text = os.fspath(path)
    if not windows:
        return text
    text = text.replace("\\", "/")
    drive, colon, rest = text.partition(":")
    if colon and len(drive) == 1 and drive.isascii() and drive.isalpha():
        return f"/{drive.lower()}{rest}".rstrip("/")
    return text


def check_name(path: str, *, windows: bool = WINDOWS) -> None:
    """Refuse a path Windows would not store under the name it was given.

    Windows drops a dot or a space at the end of a name, treats ``a.txt:x`` as part of ``a.txt`` and ``nul`` as a
    device that swallows what is written. Called when something is made or written, not when it is read or listed.
    """
    if not windows:
        return
    for part in re.split(r"[/\\]+", path):
        if part in ("", ".", ".."):
            continue
        if _BAD_CHARS.intersection(part):
            reason = 'a name cannot hold < > : " | ? * or control characters. Choose another name.'
        elif part.endswith((".", " ")):
            reason = "Windows would drop the dot or space at its end. Remove it."
        elif pathlib.PureWindowsPath(part).is_reserved():
            reason = "it is the name of a device. Choose another name."
        else:
            continue
        from primer_runtime.ops import OpError

        raise OpError(ErrorCode.EACCES, f"Windows cannot store {part!r}: {reason}")
