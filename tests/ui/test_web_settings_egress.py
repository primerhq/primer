"""The egress allowlist section on the web settings page (egress allowlist, task 2).

The route is task 1's: ``GET /v1/egress_policy`` answers ``{allow: [...],
baseline: [...]}`` (allow is the stored list, baseline the read-only env
entries) and ``PUT /v1/egress_policy`` takes ``{allow: [...]}``. This file
pins the console section against that interface with SH_api stubbed: the
stored entries render one per line and the baseline read-only, a save sends
the trimmed non-empty lines, a 422 shows inline naming the bad entry, and a
non-admin sees no section at all.
"""

from __future__ import annotations

from tests.ui._web_settings_harness import web_ui

EGRESS_KEY = "web:egress:policy"

# The section's two calls, stubbed where the harness stubs primerApi: the
# PUT records its body and rejects with a 422 when the test has answered one.
SH_API_STUB = r"""
window.SH_api = {
  egressPolicy: function (signal) {
    CALLS.push(["GET", "/egress_policy", null]);
    return Promise.resolve({ allow: [], baseline: [] });
  },
  setEgressPolicy: function (allow) {
    CALLS.push(["PUT", "/egress_policy", allow]);
    var ans = __ANSWERS["PUT /egress_policy"];
    if (ans && ans.envelope) {
      return Promise.reject(new window.primerApi.ApiError(ans.envelope));
    }
    return Promise.resolve({ ok: true });
  }
};
"""


def _mount_egress(ui, role: str = "admin",
                   allow: tuple[str, ...] = ("100.64.0.0/10", "registry.internal"),
                   baseline: tuple[str, ...] = ("192.168.0.0/16",)) -> None:
    ui.ctx.eval(SH_API_STUB)
    ui.set_resource(EGRESS_KEY, data={"allow": list(allow), "baseline": list(baseline)})
    ui.mount("WEB_SettingsPage")


def test_the_section_lists_the_stored_entries_one_per_line_and_the_baseline_read_only(web_ui) -> None:
    ui = web_ui(role="admin")
    _mount_egress(ui)

    all_text = "\n".join(ui.texts())
    assert "Allowed internal addresses" in all_text, "the section title"
    assert "Web tools refuse internal addresses" in all_text, "the help text"
    assert "Cloud metadata addresses stay blocked" in all_text, "the help text names the floor"

    area = ui.find("web-egress-entries")
    assert area is not None, "the entries control"
    assert area["type"] == "textarea"
    assert area["value"] == "100.64.0.0/10\nregistry.internal", "one stored entry per line"

    baseline = ui.find("web-egress-baseline")
    assert baseline is not None, "the baseline is shown"
    assert baseline["type"] == "div", "the baseline is read-only, not an input"
    assert "192.168.0.0/16" in all_text, "the env entries are listed"
    assert "Set by the server config" in all_text, "the baseline label"


def test_a_save_sends_the_trimmed_non_empty_lines(web_ui) -> None:
    ui = web_ui(role="admin")
    _mount_egress(ui)

    ui.change("web-egress-entries", "  10.0.0.0/8   \n\n   192.168.5.0/24  \n")
    ui.click("web-egress-save")

    puts = [c for c in ui.calls() if c[0] == "PUT" and c[1] == "/egress_policy"]
    assert len(puts) == 1, "one save call"
    assert puts[0][2] == ["10.0.0.0/8", "192.168.5.0/24"], "trimmed, non-empty lines only"

    assert any(
        t.get("kind") == "success" and t.get("title") == "Allowed internal addresses updated"
        for t in ui.toasts()
    ), "the success toast"


def test_a_422_shows_inline_naming_the_entry(web_ui) -> None:
    ui = web_ui(role="admin")
    _mount_egress(ui)

    # The route's real 422 shape: detail is an object whose message carries
    # the entry and the reason (task 1's contract, confirmed with the route
    # owner); readRefusal surfaces it as the inline text.
    envelope = {
        "type": "/errors/validation-error",
        "title": "Validation Failed",
        "status": 422,
        "detail": {
            "error": "validation-error",
            "message": (
                "argument validation failed: '169.0.0.0/8' covers the "
                "link-local / metadata range 169.254.0.0/16"
            ),
        },
        "instance": "/v1/egress_policy",
    }
    ui.answer("PUT /egress_policy", envelope=envelope)

    ui.change("web-egress-entries", "169.0.0.0/8")
    ui.click("web-egress-save")

    puts = [c for c in ui.calls() if c[0] == "PUT" and c[1] == "/egress_policy"]
    assert len(puts) == 1 and puts[0][2] == ["169.0.0.0/8"], "the bad entry is what was sent"

    err_text = ui.js("MR.findProp('role','alert') ? textOf(MR.findProp('role','alert')) : null")
    assert err_text is not None, "the refusal shows inline"
    assert "169.0.0.0/8" in err_text, "the inline error names the entry"

    assert any(
        t.get("kind") == "error" and t.get("title") == "Allowed internal addresses not saved"
        for t in ui.toasts()
    ), "the error toast"


def test_a_non_admin_sees_no_section(web_ui) -> None:
    ui = web_ui(role="user")
    _mount_egress(ui)

    assert ui.find("web-egress") is None, "no section for a non-admin"
    assert ui.find("web-egress-entries") is None
    assert "Allowed internal addresses" not in "\n".join(ui.texts())
    assert EGRESS_KEY not in ui.asked_keys(), "the policy is never even read for a non-admin"
    assert not any(c[1] == "/egress_policy" for c in ui.calls())

    ui_admin = web_ui(role="admin")
    _mount_egress(ui_admin)
    assert ui_admin.find("web-egress") is not None, "an admin does see it"
