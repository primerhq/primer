"""The core kit: the five tools every seeded agent run gets.

``CORE_KIT_TOOLS`` is what the seeded agents are granted and the agent form's "Core kit" preset copies; anything else
goes through ``system__call_tool``.
"""

from __future__ import annotations

CORE_KIT_TOOLS: tuple[str, ...] = (
    "system__call_tool",
    "system__wiki_read",
    "system__wiki_search",
    "system__ask_user",
    "misc__inform_user",
)
