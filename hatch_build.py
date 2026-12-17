"""Hatch build hook: optional force-includes that a plain Python checkout may lack.

Two force-included trees live outside the ``primer/`` package and may not exist
yet in a fresh checkout:

* the platform wiki (``docs/wiki``), fetched by ``scripts/fetch_wiki.sh`` from
  the primerhq/primer-wiki repository. A standard build ships it as
  ``primer/_docs/wiki`` and REFUSES to build without it (a released wheel never
  ships without the wiki); an editable build drops the entry, since an editable
  install resolves the wiki from the checkout at runtime (``resolve_wiki_dir()``),
  so a fresh clone can ``uv sync`` before the fetch.
* the console-next SPA build (``web/dist``), produced by ``pnpm build`` in
  ``web/``. A standard build ships it as ``primer/_ui_next`` when it exists and
  silently drops the entry when it does not (a Python-only dev environment has
  no Node toolchain, and ``_resolve_ui_next_dir()`` simply skips the mount);
  an editable build always drops the entry, mirroring the wiki: the dev server
  and dev checkouts serve ``/console-next`` from the repo-root ``web/dist``
  path, not from a copied tree.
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
            # Keep the map non-empty (the ui console): an empty
            # force_include_editable falls back to the pyproject map, which
            # still names the wiki and the SPA build.
            build_data["force_include_editable"] = {
                source: target
                for source, target in forced.items()
                if source not in (wiki, web_dist)
            }
            return
        # Standard build: the wiki is mandatory, the SPA build is optional.
        if wiki in forced and not os.path.isdir(wiki):
            raise RuntimeError(
                "a standard build ships the platform wiki: docs/wiki is missing, "
                "run scripts/fetch_wiki.sh first"
            )
        if web_dist in forced and not os.path.isdir(web_dist):
            # No web/dist (a Python-only environment): drop the entry
            # instead of failing; the wheel simply has no /console-next
            # mount. The standard builder reads the force-include map from
            # the build config (not from build_data), so the entry comes
            # out of the config itself. The config object is constructed
            # per build from pyproject.toml, so mutating it here only
            # affects this build; the cached force_include mapping is
            # invalidated so the next read re-resolves from the pruned map.
            raw = self.build_config.target_config.get("force-include", {})
            if isinstance(raw, dict):
                for source in [s for s in raw if s.endswith(WEB_DIST_SOURCE)]:
                    del raw[source]
                self.build_config.__dict__.pop("force_include", None)


def get_build_hook():
    return OptionalTreeForceIncludeHook