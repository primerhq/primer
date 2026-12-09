"""The console lets a person choose a session's model at create and change it later (session model override plan, Task 2).

Source pins in the house style of the other ``tests/ui/`` tests, plus MiniRacer
proofs for the pure label helper. What the pins hold:

* the header shows the effective model for an agent session, marked when it is
  an override, and a profile deleted after the session was created still
  renders (the raw id, never blank) - review focus 4;
* the create form lists "Agent default" first and only the choices the server
  serves (already access-filtered), sends ``binding.profile_id`` for a chosen
  profile and omits it for the default - review focus 3;
* the "Change model..." row is hidden for graph sessions, disabled with the
  rank reason the binding chip uses, preselects the current override, says
  "Applies from the next turn" on a busy session, and applies through the
  binding route with the session's own agent.
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = (ROOT / "ui" / "components" / "console" / "nv-session-doc.jsx").read_text(encoding="utf-8")
OVERLAYS = (ROOT / "ui" / "components" / "console" / "nv-overlays.jsx").read_text(encoding="utf-8")
MOBILE = (ROOT / "ui" / "components" / "console" / "nv-mobile-shell.jsx").read_text(encoding="utf-8")


def _profile_name(choices: dict | None, profile_id: str | None):
    from py_mini_racer import MiniRacer

    start = SRC.index("function NV_profileName(")
    end = SRC.index("\n}\n", start) + 3
    ctx = MiniRacer()
    ctx.eval("var window = {};")
    ctx.eval(SRC[start:end])
    return json.loads(
        ctx.eval(
            f"JSON.stringify(NV_profileName({json.dumps(choices)}, "
            f"{json.dumps(profile_id)}))"
        )
    )


CHOICES = {"items": [{"id": "p-a", "description": "Alpha"}, {"id": "p-b", "description": "Beta"}]}


def test_the_label_prefers_the_served_description_and_never_goes_blank():
    """Review focus 4: a profile the choices no longer serve (deleted after the
    session was created) renders as its raw id, and no id renders as nothing."""
    assert _profile_name(CHOICES, "p-a") == "Alpha"
    assert _profile_name(CHOICES, "p-gone") == "p-gone"
    assert _profile_name(None, "p-gone") == "p-gone"
    assert _profile_name(CHOICES, None) is None
    # A served row with no description falls back to the id too.
    assert _profile_name({"items": [{"id": "p-x", "description": ""}]}, "p-x") == "p-x"


def test_the_desktop_create_form_offers_the_default_first_and_sends_the_choice():
    assert 'data-testid="nv-ns-model"' in OVERLAYS
    # The first option is the agent default, named with the profile it runs.
    assert "Agent default" in OVERLAYS
    # The choice reaches the body only for an agent binding; a graph binding
    # never carries it, and the default omits the key entirely.
    assert "profile_id" in OVERLAYS
    assert "binding.profile_id = profileId" in OVERLAYS


def test_the_mobile_create_form_offers_the_same_choice():
    assert 'data-testid="nv-mob-ns-model"' in MOBILE
    assert "Agent default" in MOBILE
    assert "binding.profile_id = profileId" in MOBILE
    # The sheet's reset clears the choice with every other field.
    assert "setProfileId(null)" in MOBILE


def test_the_session_header_shows_the_effective_model_and_marks_an_override():
    assert 'data-testid="nv-session-model"' in SRC
    # Marked when it is an override, so the choice is visible at a glance.
    assert "data-override=" in SRC
    # The label resolves through the helper that survives a deleted profile.
    assert "NV_profileName(" in SRC
    # Graph sessions carry no single model: the indicator renders only for an
    # agent session that resolved a model name, so that rendered guard - not a
    # stray isGraph reference - is what keeps it off a graph. Pin the actual
    # condition so deleting it fails here.
    header = SRC[SRC.index("function NV_SessionHeader("):]
    header = header[: header.index("\nfunction ")]
    assert "isAgentSession && modelName" in header


def test_the_change_model_row_is_hidden_for_graphs_and_gated_like_the_chip():
    menu = SRC[SRC.index('data-testid="nv-session-overflow"'):]
    menu = menu[: menu.index("nv-session-model-dialog") + 2000]
    assert "nv-session-change-model" in menu
    # Offered only for an agent session: a graph session (nodes carry their
    # own models) never sees the row.
    assert "isAgentSession ?" in menu
    # Disabled with the reason for a viewer below the creator's rank: the
    # reason is the same predicate the binding chip computes.
    assert "disabled={!!modelBlocked}" in menu
    assert "NV_bindingBlockedReason(session, principal)" in SRC


def test_the_dialog_preselects_the_override_warns_when_busy_and_applies_the_binding():
    assert 'data-testid="nv-session-model-select"' in SRC
    assert "nv-session-model-apply" in SRC
    # A busy session queues the change: the dialog says so.
    assert "Applies from the next turn" in SRC
    # Applies through the binding route with the session's OWN agent: the
    # switch body requires an agent_id, and the plan pins the session's.
    assert "SH_api.switchBinding(con.wid, sid" in SRC
    assert "agent_id: binding0.agent_id" in SRC
    # The current override preselects: opening the dialog seeds the select
    # from the binding's own profile_id.
    assert "setModelSel((binding0 && binding0.profile_id)" in SRC


def test_selecting_the_agent_default_clears_the_override():
    """Review focus 3: the default option is the explicit reset path; applying
    it sends a null profile_id, and the create forms omit the key for it."""
    # The apply handler sends null when the default is chosen (never leaves
    # the previous override in place by omission).
    assert "profile_id: chosen || null" in SRC
    # The create forms carry the choice only for an agent binding with a
    # non-empty selection: the default omits the key entirely.
    assert 'binding.kind === "agent" && profileId' in OVERLAYS
    assert 'binding.kind === "agent" && profileId' in MOBILE