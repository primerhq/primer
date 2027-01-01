"""Hatch build hook: force-includes that a plain Python checkout may lack.

Two force-included trees live outside the ``primer/`` package and may not exist
yet in a fresh checkout:

* the platform wiki (``docs/wiki``), fetched by ``scripts/fetch_wiki.sh`` from
  the primerhq/primer-wiki repository. A standard build ships it as
  ``primer/_docs/wiki`` and REFUSES to build without it (a released wheel never
  ships without the wiki); an editable build drops the entry, since an editable
  install resolves the wiki from the checkout at runtime (``resolve_wiki_dir()``),
  so a fresh clone can ``uv sync`` before the fetch.
* the console SPA build (``web/dist``), produced by ``pnpm build`` in
  ``web/``. A standard build ships it as ``primer/_ui_dist`` and REFUSES to
  build without it (a released wheel never ships without the console); an
  editable build drops the entry, so a checkout without Node can
  ``uv sync``: it serves ``/console`` from the repo-root ``web/dist`` once
  that is built, and skips the mount until then.
"""

from __future__ import annotations

import os
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

WIKI_SOURCE = "docs/wiki"
WEB_DIST_SOURCE = "web/dist"


class OptionalTreeForceIncludeHook(BuildHookInterface):
    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        forced = self.build_config.get_force_include()
        wiki = os.path.abspath(os.path.join(self.root, WIKI_SOURCE))
        web_dist = os.path.abspath(os.path.join(self.root, WEB_DIST_SOURCE))
        if version == "editable":
            # Keep the map non-empty (the script artifact pages load): an empty
            # force_include_editable falls back to the pyproject map, which
            # still names the wiki and the SPA build.
            build_data["force_include_editable"] = {
                source: target
                for source, target in forced.items()
                if source not in (wiki, web_dist)
            }
            return
        # Standard build: both are mandatory.
        if wiki in forced and not os.path.isdir(wiki):
            raise RuntimeError(
                "a standard build ships the platform wiki: docs/wiki is missing, "
                "run scripts/fetch_wiki.sh first"
            )
        if web_dist in forced and not _is_built_console(web_dist):
            raise RuntimeError(
                "a standard build ships the console: web/dist has no built console, "
                "run `pnpm install --frozen-lockfile && pnpm build` in web/ first"
            )


def _is_built_console(dist: str) -> bool:
    """The pages the server hands out (the console, the one around an artifact, the frame of a live answer block) and
    at least one of the files the console loads.
    """
    assets = os.path.join(dist, "assets")
    built = ("index.html", "artifact.html", "live/frame.js", "live/frame.css")
    if not all(os.path.isfile(os.path.join(dist, name)) for name in built):
        return False
    return os.path.isdir(assets) and bool(os.listdir(assets))


def get_build_hook():
    return OptionalTreeForceIncludeHook