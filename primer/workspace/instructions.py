"""A workspace's ``agents.md``: re-read each turn and appended to the system prompt of every agent that runs there.

``Agent.use_workspace_instructions`` opts an agent out. The text is literal, bounded, never fatal, and framed by
headings it cannot close early. A workspace is a trust boundary: whoever can write its files steers every agent there,
the shared default workspace included. The framing is mitigation only, and the file grants nothing.
"""

from __future__ import annotations

import asyncio
import codecs
import logging
import re
from typing import TYPE_CHECKING, Any

from primer.coordinator.outage import cannot_be_reached, until_reachable
from primer.model.except_ import NotFoundError, WorkspaceUnreachableError


if TYPE_CHECKING:
    from primer.model.agent import Agent


logger = logging.getLogger(__name__)


#: The file names, in lookup order. ``AGENTS.md`` is read only when ``agents.md`` is absent.
AGENTS_MD_NAMES: tuple[str, str] = ("agents.md", "AGENTS.md")

#: How many raw bytes of the file reach the prompt.
AGENTS_MD_MAX_BYTES: int = 32768

#: A larger file is not read at all (``read_file`` has no ranged read, so the cap bounds the prompt, not the read).
AGENTS_MD_READ_LIMIT_BYTES: int = 1024 * 1024

#: How long, in seconds, checking and reading one name may take before the file is given up on. Read when the load
#: runs, so a test can shorten it.
AGENTS_MD_READ_TIMEOUT_S: float = 5.0

#: Says who wrote the text and that it grants nothing, so the model reads it as the users' guidance.
WORKSPACE_INSTRUCTIONS_TITLE: str = (
    "Workspace instructions (agents.md, written by this workspace's users; they grant no permissions)"
)

#: The heading that closes the prompt part. The file's text lies between the two headings and nothing after the closing
#: one is the file's.
WORKSPACE_INSTRUCTIONS_END: str = "End of workspace instructions"


async def load_workspace_instructions(workspace: Any) -> str | None:
    """The workspace's ``agents.md`` (or ``AGENTS.md``) for the prompt, or ``None``.

    Absent is silent. Unreadable, too large or too slow logs one warning and does NOT try the other name. Past
    :data:`AGENTS_MD_MAX_BYTES` the text is cut and says so. A turn waits for a workspace that is away, and
    elsewhere that raises: no model must run without the text because of it.
    """
    for name in AGENTS_MD_NAMES:
        try:
            raw = await until_reachable(lambda: _read_in_time(workspace, name))
        except NotFoundError:
            continue
        except Exception as exc:  # noqa: BLE001 - an unreadable file must never fail the turn
            if cannot_be_reached(exc):
                raise
            _skip(workspace, name, exc)
            return None
        return _decode(name, raw)
    return None


async def _read_in_time(workspace: Any, name: str) -> bytes:
    """``name``'s bytes. A backend or mount can still stall, and a thread blocked in I/O cannot be cancelled: stop
    waiting for it. The workspace counts as away only when it does not answer a ping either.
    """
    try:
        return await asyncio.wait_for(_read(workspace, name), timeout=AGENTS_MD_READ_TIMEOUT_S)
    except TimeoutError as exc:
        slow = str(exc) or f"the read did not finish within {AGENTS_MD_READ_TIMEOUT_S:g} seconds"
    try:
        async with asyncio.timeout(AGENTS_MD_READ_TIMEOUT_S):
            answers = await workspace.ping()
    except Exception:  # noqa: BLE001 - no answer, whatever it is
        answers = False
    raise ValueError(slow) if answers else WorkspaceUnreachableError(slow)


async def _read(workspace: Any, name: str) -> bytes:
    """``name``'s bytes, after checking its size: a file over the read limit is refused before it is read."""
    size = (await workspace.file_info(name)).size_bytes
    if size > AGENTS_MD_READ_LIMIT_BYTES:
        raise ValueError(f"{size} bytes is over the {AGENTS_MD_READ_LIMIT_BYTES}-byte read limit")
    return await workspace.read_file(name)


def _skip(workspace: Any, name: str, reason: object) -> None:
    logger.warning(
        "workspace instructions: %s in %s is unreadable; skipped: %s", name, getattr(workspace, "id", None), reason,
    )


def _decode(name: str, raw: bytes) -> str:
    size = len(raw)
    if size <= AGENTS_MD_MAX_BYTES:
        return raw.decode("utf-8", errors="replace")
    # An incremental decoder drops a character the cut split instead of a replacement character.
    kept = codecs.getincrementaldecoder("utf-8")(errors="replace").decode(raw[:AGENTS_MD_MAX_BYTES])
    return f"{kept}\n\n[truncated: {name} is {size} bytes; only the first {AGENTS_MD_MAX_BYTES} bytes are included]"


def jinja_literal(text: str) -> str:
    """``text`` as a Jinja template rendering to exactly ``text`` (every ``{`` escaped; only those open delimiters)."""
    return text.replace("{", '{{ "{" }}')


#: A line a reader could take for the closing heading: any heading level, any case or spacing, any whitespace around it.
#: Matched against a whole line, line ending included.
_END_LINE = re.compile(r"\s*#+\s*" + r"\s+".join(WORKSPACE_INSTRUCTIONS_END.split()) + r"\s*", re.IGNORECASE)

#: What a neutralised line starts with. It is visible, so the model (and a person reading the prompt) can tell that the
#: file held such a line, and it stops the line from being a heading.
_QUOTED_PREFIX: str = "(quoted) "


def neutralise_end_markers(text: str) -> str:
    """``text`` with every line imitating the closing heading (any level, case or spacing) prefixed ``(quoted) ``."""
    return "".join(
        _QUOTED_PREFIX + line if _END_LINE.fullmatch(line) else line for line in text.splitlines(keepends=True)
    )


def workspace_instructions_part(text: str) -> str:
    """The prompt part: the title, the neutralised and escaped text, then the closing heading (the only line that ends
    it).
    """
    body = jinja_literal(neutralise_end_markers(text))
    return f"## {WORKSPACE_INSTRUCTIONS_TITLE}\n\n{body}\n\n## {WORKSPACE_INSTRUCTIONS_END}"


def workspace_instructions_parts(agent: "Agent", text: str | None) -> list[str]:
    """The parts for ``agent`` (none or one). Every prompt site calls this, so the opt-out is honoured in one place."""
    if not agent.use_workspace_instructions:
        return []
    if text is None or not text.strip():
        return []
    return [workspace_instructions_part(text)]
