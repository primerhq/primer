"""Where a session's browser is: the variables that tie ``agent-browser`` to a session, and the files it uses.

The runtime holds the same functions word for word (``primer_runtime/browser_files.py``). They are for POSIX only,
which the callers check: Windows has no ``getuid``, and ``kill`` with signal 0 sends Ctrl+C there.
"""

from __future__ import annotations

import contextlib
import logging
import os
import stat
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: The saved cookies and page storage, one file per workspace, inside its reserved temp folder.
SIGN_INS = "browser/sign-ins.json"
EMPTY_STATE = '{"cookies": [], "origins": []}'

#: Short, because the path of a socket may have only about 100 characters.
SOCKET_ROOT = Path("/tmp")


def may_have_a_browser(template: Any) -> bool:
    """Only a privileged local workspace: a sandboxed command cannot start one."""
    return os.name == "posix" and bool(getattr(getattr(template, "backend", None), "privileged", False))


def socket_folder(env: Mapping[str, str]) -> tuple[Path, bool]:
    """The folder of the browser's sockets, and whether ``env`` named it."""
    own = env.get("AGENT_BROWSER_SOCKET_DIR")
    return (Path(own), True) if own else (SOCKET_ROOT / f"primer-browser-{os.getuid()}", False)


def _make_private(folder: Path) -> bool:
    """Make ``folder`` for this user only. False when somebody else put something in its place."""
    with contextlib.suppress(FileExistsError):
        os.mkdir(folder, 0o700)
    info = os.lstat(folder)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        return False
    if info.st_mode & 0o077:
        os.chmod(folder, 0o700)
    return True


def sign_in_file(root: Path, template: Any) -> Path:
    return root / (getattr(template, "tmp_path", None) or ".tmp") / SIGN_INS


def clear_sign_ins(state: Path) -> None:
    """Forget every sign-in. The file itself stays: the tool does not start a browser when it is missing."""
    state.parent.mkdir(parents=True, exist_ok=True)
    handle, fresh = tempfile.mkstemp(dir=state.parent)   # mode 0600
    with os.fdopen(handle, "w") as out:
        out.write(EMPTY_STATE)
    os.replace(fresh, state)


def command_env(env: Mapping[str, str], state: Path, session_id: str) -> dict[str, str]:
    """The variables that tie a command's browser to its session, and the files they name.

    A file that cannot be made costs the live view, never the command.
    """
    folder, named = socket_folder(env)
    state = state.absolute()
    try:
        if not named and not _make_private(folder):
            logger.warning("%s is not a folder of this user; an agent's browser cannot be shown", folder)
            return {}
        ignore = state.parent / ".gitignore"
        if not ignore.exists():
            state.parent.mkdir(parents=True, exist_ok=True)
            ignore.write_text("*\n")
        if not state.exists():
            clear_sign_ins(state)
    except OSError as exc:
        logger.warning("the files of the agent's browser could not be made (%s); it cannot be shown", exc)
        return {}
    return {
        "AGENT_BROWSER_SESSION": session_id,
        "AGENT_BROWSER_STATE": str(state),
        "AGENT_BROWSER_SOCKET_DIR": str(folder),
    }


def port_of(folder: Path, session_id: str) -> int | None:
    """The port of the session's live connection, as the tool wrote it, while the process that wrote it lives.

    A killed tool leaves the file, and its port can be another session's browser later.
    """
    if "/" in session_id:
        return None
    try:
        port = int((folder / f"{session_id}.stream").read_text())
        pid = int((folder / f"{session_id}.pid").read_text())
        if pid <= 0:      # ``kill`` takes 0 and below to mean a whole group
            return None
        os.kill(pid, 0)
    except (OSError, ValueError, OverflowError):
        return None
    return port if 1 <= port <= 65535 else None


__all__ = [
    "EMPTY_STATE", "SIGN_INS", "clear_sign_ins", "command_env", "may_have_a_browser", "port_of", "sign_in_file",
    "socket_folder",
]
