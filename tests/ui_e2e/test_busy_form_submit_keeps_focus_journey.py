"""Journey: the Create button of a form dialog keeps the focus while its POST is out (board task 01a12480-2176, PR 2).

``<Btn disabled={busy || !name.trim() || ...}>`` turned the focused "Create" natively disabled the moment Enter was pressed, and Chromium moves the focus of a disabled control to ``<body>``: the keyboard user
lost their place in the dialog and the next Tab began at the top of the page behind the scrim. The button is ``aria-disabled`` and ``aria-busy`` now (``Btn busy``): it keeps the focus, a second Enter sends
nothing, and Tab stays in the dialog. The Create user dialog stands for the create/edit forms converted in this PR (it needs no other entity); the POST is held by the test, so it does not race the server.
"""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests.ui_e2e._shell_helpers import default_wid, open_view

_WHERE = """() => {
  const m = document.querySelector('.modal'), a = document.activeElement;
  return { inside: !!(m && a && m.contains(a)), body: a === document.body, testid: (a && a.getAttribute && a.getAttribute('data-testid')) || null,
           busy: a && a.getAttribute ? a.getAttribute('aria-busy') : null, disabled: !!(a && a.disabled) };
}"""


@pytest.mark.ui_e2e
def test_the_focused_create_button_keeps_the_focus_while_the_post_is_out(page: Page, base_url: str, console_url: str, unique_suffix: str) -> None:
    username = f"busy-{unique_suffix}"
    held: list = []
    page.route("**/v1/admin/users", lambda route: held.append(route) if route.request.method == "POST" else route.continue_())
    try:
        expect(page.get_by_test_id("nv-root")).to_be_visible(timeout=20_000)
        open_view(page, console_url, default_wid(console_url), "system:users")
        page.get_by_test_id("create-user-btn").click()
        expect(page.locator(".modal-overlay")).to_contain_text("Create user", timeout=10_000)
        page.get_by_label("Username").fill(username)
        # by id: get_by_label("Password") also matches the "Generate a temp password" checkbox label (strict-mode violation)
        page.locator("#adm-password").fill(f"busy-{unique_suffix}-pw")
        save = page.get_by_test_id("create-user-submit")
        expect(save).to_be_enabled(timeout=5_000)
        save.focus()
        page.keyboard.press("Enter")
        page.wait_for_function("() => { const b = document.querySelector('[data-testid=create-user-submit]'); return b && (b.disabled || b.getAttribute('aria-busy') === 'true'); }", timeout=5_000)
        page.wait_for_timeout(400)                                      # Chromium hands the focus of a disabled control to <body> within about 50 ms
        state = page.evaluate(_WHERE)
        assert len(held) == 1, f"the POST was sent {len(held)} times"
        assert state["inside"] and not state["body"], f"the focus left the dialog when the request went out: {state}"
        assert state["testid"] == "create-user-submit" and state["busy"] == "true" and not state["disabled"], f"the focused button is not the busy Create: {state}"

        page.keyboard.press("Enter")                                    # a second Enter on a busy button sends nothing
        page.wait_for_timeout(300)
        assert len(held) == 1, f"a second Enter on the busy button sent another POST ({len(held)})"

        for key in ("Tab", "Tab", "Shift+Tab", "Shift+Tab"):
            page.keyboard.press(key)
            state = page.evaluate(_WHERE)
            assert state["inside"], f"{key} with the button busy left the dialog for the page behind it: {state}"
    finally:
        for route in held:
            route.continue_()
        page.wait_for_timeout(300)
        page.unroute_all(behavior="ignoreErrors")
        with httpx.Client(base_url=base_url, timeout=30.0) as client:
            for row in client.get("/v1/admin/users", params={"limit": 200}).json().get("items", []):
                if row.get("username") == username:
                    client.delete(f"/v1/admin/users/{row['id']}")
