"""The console-next SPA against a live server: one smoke pass over the shell.

This is the fast lane for the next-generation console (mounted at
``/console-next/`` beside the legacy ``/console/``): it loads the real
built SPA in headless Chromium and checks the contract the legacy
console never had to keep:

* the strict CSP header really arrives (``script-src 'self'``, neither
  ``unsafe-eval`` nor ``unsafe-inline``), the same policy the unit lane
  pins in ``tests/api/test_console_next_mount.py``;
* zero ``pageerror``s and zero console errors, which is where CSP
  refusals and failed chunk loads show up;
* the three shell areas (studio, platform, system) each load their own
  chrome without a page error;
* ``Ctrl+K`` opens the command palette over the authenticated shell.

The whole module skips when the server does not serve ``/console-next/``
(a checkout without ``web/dist`` built), so the unit sweep and any lane
whose server predates the SPA stay green.
"""

from __future__ import annotations

import httpx
import pytest

# How long a shell area gets to render before the smoke calls it broken.
# Generous: a cold chunk fetch on a loaded CI runner is slower than on
# the dev machine, but a shell that has not painted in 30 s is not coming.
_RENDER_TIMEOUT_MS = 30_000


@pytest.fixture(scope="module")
def console_next_url(base_url: str) -> str:
    """The SPA root, or a clean skip when the server has no build to serve.

    ``/console-next/config.json`` is answered even without a build (the
    config route registers before the mount check), so the check hits the
    mount itself: a server without ``web/dist`` answers 404 there.
    """
    url = f"{base_url}/console-next/"
    try:
        with httpx.Client(timeout=10.0) as c:
            resp = c.get(url)
    except httpx.HTTPError as exc:
        pytest.skip(f"server at {base_url} not reachable: {exc}")
    if resp.status_code != 200:
        pytest.skip(
            f"{url} answered {resp.status_code}: the server has no "
            "console-next build (run pnpm build inside web/)"
        )
    return url


def _script_src(csp: str) -> str:
    for directive in csp.split(";"):
        directive = directive.strip()
        if directive.startswith("script-src"):
            return directive
    return ""


def test_console_next_shell_smoke(
    page,
    console_next_url: str,
    console_messages: list[dict],
    failed_requests: list[dict],
    assert_no_console_errors_fn,
) -> None:
    # The page fixture already loaded the LEGACY console (that is where
    # the conftest's console-root fixture points). Drop its traces so every
    # message asserted below belongs to the console-next document alone.
    console_messages.clear()
    failed_requests.clear()

    # ---- the document itself: status and the strict CSP --------------------
    resp = page.goto(console_next_url, wait_until="domcontentloaded")
    assert resp is not None, f"no response for {console_next_url}"
    assert resp.status == 200
    csp = resp.headers.get("content-security-policy", "")
    script_src = _script_src(csp)
    assert script_src == "script-src 'self'", (
        f"console-next must serve the strict policy, got script-src: {script_src!r}"
    )
    assert "unsafe-eval" not in script_src
    assert "unsafe-inline" not in script_src

    # ---- the shell renders: the auth gate let us through -------------------
    # The session fixtures (conftest) left the install set up, so the gate
    # hands the shell over; the primary navigation rail is its first paint.
    nav = page.get_by_role("navigation", name="Primary")
    nav.wait_for(state="visible", timeout=_RENDER_TIMEOUT_MS)

    # ---- the three areas each load their own shell -------------------------
    base = console_next_url.rstrip("/")
    for area, expected_prefix in (
        ("/studio", "/studio"),
        ("/platform", "/platform"),
        ("/system", "/system"),
    ):
        page.goto(base + area, wait_until="domcontentloaded")
        nav.wait_for(state="visible", timeout=_RENDER_TIMEOUT_MS)
        # The router kept the area: no silent bounce back to the studio.
        assert expected_prefix in page.url, (
            f"{area} redirected away to {page.url}"
        )

    # ---- Ctrl+K opens the command palette over the shell -------------------
    page.keyboard.press("Control+KeyK")
    page.get_by_role("dialog").wait_for(state="visible", timeout=10_000)
    assert page.get_by_role("combobox", name="Search").is_visible()
    page.keyboard.press("Escape")

    # ---- clean console: no pageerror, no CSP refusal, no dead request ------
    assert_no_console_errors_fn(console_messages)
    assert not failed_requests, (
        "console-next made failing requests:\n"
        + "\n".join(f"  {r['status'] or r['failure']} {r['url']}" for r in failed_requests)
    )