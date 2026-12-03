"""The agent form names the rows that hold a custom widget (console review C-003, the agents surface).

``AG_NewAgentModal`` had already given its plain inputs an ``id`` and a ``htmlFor``; three rows were left as a bare ``<label className="field-label">``: the model-profile
picker (a column of buttons), the system-prompt parts (a list of textareas) and the tool picker. None of them names its widget now: each row is a ``FormField`` (a
``role="group"`` named by its label, since no native control is its direct child), and every system-prompt part carries its own ``aria-label``.

The overlay rebuild (platform revamp plan 05, design 9) draws every row as a kit ``PK_Field`` (the same ``FormField`` with the kit's classes): the model profile is a native
select labelled by its row, the prompt tabs and the tool picker are named groups, and the editor of the prompt tabs is named after the part it shows. The real kit's labels
are checked in ``tests/ui/test_agent_overlay_real_kit.py``.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = (ROOT / "ui" / "components" / "agents.jsx").read_text(encoding="utf-8")


def _function(name: str) -> str:
    start = SRC.index("function " + name + "(")
    return SRC[start:SRC.index("\n}\n", start) + len("\n}\n")]


def test_the_custom_widget_rows_are_kit_fields() -> None:
    assert '<PK_Field label="System prompt"' in SRC
    assert re.search(r'<PK_Field label="Tools"[^>]*>\s*<window\.ToolPicker', SRC)
    assert '<PK_Field label="Model profile"' in SRC and 'id="na-model-profile"' in SRC, "the profile is a native select now, labelled by its row"
    assert 'id="na-model-profile-label"' not in SRC, "the hand-made label id is the FormField's now"


def test_each_system_prompt_part_is_named() -> None:
    """The parts are tabs over one editor now (``AG_PromptTabs``): the editor is named after the part it shows."""
    assert "aria-label={`System prompt part ${current + 1}`}" in _function("AG_PromptTabs")


def test_the_form_declares_the_row_it_uses() -> None:
    for name in ("PK_FormOverlay", "PK_Grid", "PK_Field", "PK_Fold"):
        assert re.match(r"/\* global [^*]*\b" + name + r"\b", SRC), name
    assert not re.match(r"/\* global [^*]*\bFormField\b", SRC), "no FormField is left in the file; the kit's PK_Field wraps it"


