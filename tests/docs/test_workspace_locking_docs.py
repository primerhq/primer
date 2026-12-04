"""Hygiene checks that the write-safety/locking docs cover the required
concepts: the two lock tiers, the workdir-scoped default vs. strict mode,
the event-loop-safety guarantee, and the exec tool's access/writes hints.

These are content-presence assertions (not exhaustive prose review); the
em-dash ban and link resolution are enforced separately by
``test_docs_hygiene.py`` / ``test_agent_docs_hygiene.py``.
"""

from __future__ import annotations

from pathlib import Path

from tests.docs._wiki import wiki_dir

ROOT = Path(__file__).resolve().parents[2]


def test_subsystem_doc_covers_lock_tiers():
    s = (ROOT / "docs/dev/subsystems/workspaces.md").read_text("utf-8")
    for token in ["Tier A", "Tier B", "strict", "workdir", "event loop", "asyncio.Lock"]:
        assert token in s, token
    assert "—" not in s  # no em-dash (U+2014)


def test_agent_doc_covers_access_writes():
    a = (wiki_dir() / "workspaces/write-safety.md").read_text("utf-8")
    assert "access" in a and "writes" in a
    assert "same directory" in a.lower() or "same-directory" in a.lower()


def test_exec_tool_description_mentions_intent():
    # The description moved to the registry doc (description batch 1); read the resolved
    # one (the class attribute is the empty fallback now), the way the LLM sees it.
    from primer.agent.tool_manager import _workspace_tool_descriptor
    from primer.workspace.local.tools.exec_ import Exec

    tool = _workspace_tool_descriptor(Exec.__new__(Exec), scoped_id="workspace__exec")
    assert "access" in tool.description and "writes" in tool.description
