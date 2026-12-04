"""Hatch build hook (task 3.2 step B, fix round 3): the platform wiki lives in a separate
repository; ``scripts/fetch_wiki.sh`` places it in the git-ignored ``docs/wiki`` of this
checkout. A standard build force-includes it as ``primer/_docs/wiki`` (see ``pyproject.toml``)
and refuses to build without it, so a released wheel never ships without the wiki. An
editable build includes nothing for it: an editable install resolves the wiki from the
checkout's ``docs/wiki`` at runtime (``resolve_wiki_dir()``), so a fresh clone can
``uv sync`` before the fetch.
"""

from __future__ import annotations

import os
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

WIKI_SOURCE = "docs/wiki"


class WikiForceIncludeHook(BuildHookInterface):
    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        wiki = os.path.abspath(os.path.join(self.root, WIKI_SOURCE))
        if version == "editable":
            # Keep the map non-empty (the ui console): an empty
            # force_include_editable falls back to the pyproject map, which
            # still names the wiki.
            forced = self.build_config.get_force_include()
            build_data["force_include_editable"] = {
                source: target
                for source, target in forced.items()
                if source != wiki
            }
            return
        if wiki in self.build_config.get_force_include() and not os.path.isdir(wiki):
            raise RuntimeError(
                "a standard build ships the platform wiki: docs/wiki is missing, "
                "run scripts/fetch_wiki.sh first"
            )


def get_build_hook():
    return WikiForceIncludeHook
