"""The wiki build over the checked-in docs/wiki sources, for the coverage tests (pivot P1, task 13).

``tool_entries`` is the live catalog the tests share: the tools of the built-in
toolsets that ``tests/docs/_live_toolsets.py`` builds, plus the session file
tools and the client tool, exactly what ``regenerate_system_collection`` feeds
the build at boot. ``repo_wiki`` is the build of the fetched ``docs/wiki``
(scripts/fetch_wiki.sh copies it in from primerhq/primer-wiki) over that
catalog, with no legacy layer: the pages the coverage tests
read. Both are cached, so a suite that reads them many times lists the toolsets
once.
"""

from __future__ import annotations

import asyncio
from functools import lru_cache
from pathlib import Path
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from primer.knowledge.wiki.build import WikiBuild
    from primer.toolset.tool_catalog import ToolEntry

REPO = Path(__file__).resolve().parents[2]
WIKI_DIR = REPO / "docs" / "wiki"


def wiki_dir() -> Path:
    """The platform wiki the tests read (task 3.2 step B).

    The wiki no longer ships in this repository: ``docs/wiki`` is the ``pages/``
    tree that ``scripts/fetch_wiki.sh`` copies in from ``primerhq/primer-wiki``.
    A checkout that has not run it fails here, naming the script instead of a
    bare missing-file error deep in the build.
    """
    if not WIKI_DIR.is_dir():
        raise FileNotFoundError(
            "docs/wiki is missing: the platform wiki no longer ships in this "
            "repository (task 3.2 step B). Run `bash scripts/fetch_wiki.sh` to "
            "copy its pages/ tree in from primerhq/primer-wiki, then re-run the "
            "suite."
        )
    return WIKI_DIR


@lru_cache(maxsize=1)
def tool_entries() -> tuple[ToolEntry, ...]:
    """Every agent-callable tool, sorted by scoped id, built once and shared: the whole live catalogue the boot build
    feeds the wiki (M3: the ten curated toolsets and every generated REST-backed provider, plus the session and client
    scopes)."""
    from primer.toolset.tool_catalog import collect_tool_entries
    from tests.docs._live_toolsets import live_providers

    return tuple(asyncio.run(collect_tool_entries(live_providers())))


@lru_cache(maxsize=1)
def repo_wiki() -> WikiBuild:
    """The build of the platform wiki over the live catalog (no legacy pages)."""
    from primer.knowledge.wiki.build import build_wiki

    return build_wiki(wiki_dir(), tool_entries())


_ROLES_HEADING = re.compile(r"^## Roles\b", re.M)


def runner_audience(body: str) -> str:
    """The role a runbook's own Roles section gives its runner.

    A runbook's ``audience`` is the role of its runner (runbooks/conventions),
    stated on the section's runner line as ``user`` or ``admin``, backticked or
    plain (``- runner: `user`.``, `` `runner`: user.``, ``Runner: `user``` ,
    ``The runner is a user-role agent``). The frontmatter omits ``audience``
    when it is the default ``user``: compare ``meta.get("audience", "user")``
    with this.
    """
    start = _ROLES_HEADING.search(body)
    if start is None:
        raise ValueError("no Roles section: the runner line cannot be found")
    section = body[start.end():]
    stop = section.find("\n## ")
    if stop >= 0:
        section = section[:stop]
    line = next((l for l in section.splitlines() if re.search(r"\brunner\b", l, re.I)), None)
    if line is None:
        raise ValueError(f"the Roles section carries no runner line: {section.strip()[:120]!r}")
    marker = re.search(r"\brunner\b", line, re.I)
    role = re.search(r"\b(user|admin)\b", line[marker.end():], re.I)
    if role is None:
        raise ValueError(f"the runner line names no role: {line!r}")
    return role.group(1).lower()
