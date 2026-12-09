"""The docs for the ``system`` toolset: one module per area, merged here.

The system toolset spans every content batch, so its docs live in
``tool_docs/system/<area>.py`` (``access``, ``egress``, ``web``, ``models``, ``agents``,
``knowledge``, ``toolsets``, ``automation``, ``sessions``, ``prime``,
``secrets``), one per batch
area. This package imports the area modules and merges their ``DOCS`` into
the single ``DOCS`` the registry reads: ``doc_for`` and ``all_docs`` treat
the package exactly like a module. A bare tool id documented by two area
modules fails the build at import time. Every other toolset keeps one
module.
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Mapping

from primer.toolset.tool_docs import ToolDoc


def merge_area_docs(areas: Mapping[str, Mapping[str, ToolDoc]]) -> dict[str, ToolDoc]:
    """Merge the per-area ``DOCS`` maps into one, in area-name order.

    A bare tool id that two area modules both document is a build error:
    the registry keys docs by the bare id, so one tool may not read two
    descriptions.
    """
    merged: dict[str, ToolDoc] = {}
    owner: dict[str, str] = {}
    for name in sorted(areas):
        for tool_id, doc in areas[name].items():
            if tool_id in merged:
                raise ValueError(
                    f"tool system__{tool_id}: documented in both {owner[tool_id]} and {name}"
                )
            merged[tool_id] = doc
            owner[tool_id] = name
    return merged


def _area_docs() -> dict[str, Mapping[str, ToolDoc]]:
    """Every area module's ``DOCS``, keyed by the area (module) name."""
    areas: dict[str, Mapping[str, ToolDoc]] = {}
    for info in pkgutil.iter_modules(__path__):
        if info.name.startswith("_"):
            continue
        module = importlib.import_module(f"{__name__}.{info.name}")
        docs = getattr(module, "DOCS", None)
        if docs:
            areas[info.name] = docs
    return areas


DOCS: dict[str, ToolDoc] = merge_area_docs(_area_docs())

__all__ = ["DOCS", "merge_area_docs"]
