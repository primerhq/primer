"""The console's Self-repair section (spec 5.9, plan Task 9, the panel half).

Static pins over nv-system.jsx, nv-shell.jsx and shell-url.js: the section is
an admin-only System nav with an admin-only palette verb, the panel reads the
three self-repair routes, the preference offers the four remote actions with
a reset to ask, the patch rows carry their state, files and a Revert that
asks first and says a 409's changed files, the last restart reads the ticket
or none, and the panel keeps its loading, error and empty states.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "ui"
SYS = (UI / "components" / "console" / "nv-system.jsx").read_text(
    encoding="utf-8")
SHELL = (UI / "components" / "console" / "nv-shell.jsx").read_text(
    encoding="utf-8")
URLJS = (UI / "foundation" / "shell-url.js").read_text(encoding="utf-8")


def _navs(role) -> list[str]:
    """The role's System nav list, executed (not grepped): the list is the gate."""
    from py_mini_racer import MiniRacer

    start = SYS.index("function NV_sysNavsFor(")
    end = SYS.index("\n}\n", start) + 2
    ctx = MiniRacer()
    ctx.eval(SYS[start:end])
    ctx.eval(f"var out = NV_sysNavsFor({json.dumps(role)});")
    return json.loads(ctx.eval("JSON.stringify(out)"))


def test_the_nav_grammar_and_the_rail_cover_selfrepair():
    m = re.search(r"system: \[([\s\S]*?)\]", URLJS)
    assert m
    navs = re.findall(r'"([a-z]+)"', m.group(1))
    assert "selfrepair" in navs, "the URL grammar names the section"
    assert "selfrepair:" in SYS, "a row (icon or label) for the section"
    assert '"Self-repair"' in SYS, "the rail's label"


def test_the_section_is_admin_only():
    admin = _navs("admin")
    assert "selfrepair" in admin, admin
    assert admin.index("selfrepair") == admin.index("profile") - 1, (
        "the section sits before Profile, where the other admin surfaces sit")
    for role in ("user", "restricted", None):
        assert _navs(role) == ["profile"], (role, _navs(role))


def test_the_panel_reads_the_three_routes():
    for route in (
        "/self_repair/preference",
        "/self_repair/patches",
        "/self_repair/status",
    ):
        assert route in SYS, route
    assert "remote_action" in SYS, "the PUT body field"


def test_the_preference_offers_the_four_actions_and_a_reset_to_ask():
    for action in ("ask", "fork_pull_request", "issue", "none"):
        assert f'"{action}"' in SYS, action
    assert "nv-sys-selfrepair-action" in SYS
    assert "nv-sys-selfrepair-reset" in SYS


def test_the_patch_rows_carry_state_files_and_a_confirming_revert():
    assert "{p.state}" in SYS, "the row renders the record's state (live, stale, reverted)"
    assert 'p.state === "live"' in SYS, "the Revert offers a live patch only"
    assert "/revert" in SYS
    assert "confirmDialog" in SYS, "the revert asks first"
    assert "changed" in SYS, "the 409's file list is shown"
    assert "nv-sys-selfrepair-patch:" in SYS
    assert "nv-sys-selfrepair-revert:" in SYS


def test_the_last_restart_renders_the_ticket_or_none():
    assert "last_restart" in SYS
    assert "reason" in SYS
    i = SYS.index("nv-sys-selfrepair-last-restart")
    assert "None" in SYS[i:i + 600], "the no-restart reading"


def test_the_panel_keeps_loading_error_and_empty_states():
    assert "nv-sys-selfrepair-loading" in SYS
    assert "nv-sys-selfrepair-error" in SYS
    assert "nv-sys-selfrepair-empty" in SYS


def test_the_palette_verb_opens_the_section_for_an_admin_only():
    i = SHELL.index('id: "view.system.selfrepair"')
    window = SHELL[i:i + 400]
    assert 'label: "Open Self-repair"' in window
    assert 'c.role === "admin"' in window, "the verb is offered to an admin only"
    assert 'goView("system", "selfrepair")' in window


def test_the_panel_is_exported_for_the_harness():
    assert "window.NV_SysSelfRepair = NV_SysSelfRepair" in SYS
