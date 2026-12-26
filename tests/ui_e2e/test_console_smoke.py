"""One smoke pass over the built console at ``/console/`` in headless Chromium.

The strict CSP header arrives (the policy of ``tests/api/test_console_mount.py``), there is no page or console
error, studio, platform and system each load, and ``Ctrl+K`` opens the palette. Skips when the server has no
``web/dist``.
"""

from __future__ import annotations

import httpx
import pytest

# Generous for a cold chunk fetch on a loaded runner; a shell not painted by then is not coming.
_RENDER_TIMEOUT_MS = 30_000


@pytest.fixture(scope="module")
def console_root_url(base_url: str) -> str:
    """The SPA root, or a skip: ``config.json`` answers without a build, the mount itself does not."""
    url = f"{base_url}/console/"
    try:
        with httpx.Client(timeout=10.0) as c:
            resp = c.get(url)
    except httpx.HTTPError as exc:
        pytest.skip(f"server at {base_url} not reachable: {exc}")
    if resp.status_code != 200:
        pytest.skip(
            f"{url} answered {resp.status_code}: the server has no "
            "console build (run pnpm build inside web/)"
        )
    return url


def _script_src(csp: str) -> str:
    for directive in csp.split(";"):
        directive = directive.strip()
        if directive.startswith("script-src"):
            return directive
    return ""


def test_console_shell_smoke(
    page,
    console_root_url: str,
    console_messages: list[dict],
    failed_requests: list[dict],
    assert_no_console_errors_fn,
) -> None:
    # Drop traces of any earlier document this page loaded.
    console_messages.clear()
    failed_requests.clear()

    resp = page.goto(console_root_url, wait_until="domcontentloaded")
    assert resp is not None, f"no response for {console_root_url}"
    assert resp.status == 200
    csp = resp.headers.get("content-security-policy", "")
    script_src = _script_src(csp)
    assert script_src == "script-src 'self'", (
        f"the console must serve the strict policy, got script-src: {script_src!r}"
    )
    assert "unsafe-eval" not in script_src
    assert "unsafe-inline" not in script_src

    # Past the auth gate the navigation rail is the first paint.
    nav = page.get_by_role("navigation", name="Primary")
    nav.wait_for(state="visible", timeout=_RENDER_TIMEOUT_MS)

    base = console_root_url.rstrip("/")
    for area, expected_prefix in (
        ("/studio", "/studio"),
        ("/platform", "/platform"),
        ("/system", "/system"),
    ):
        page.goto(base + area, wait_until="domcontentloaded")
        nav.wait_for(state="visible", timeout=_RENDER_TIMEOUT_MS)
        # No bounce back to the studio.
        assert expected_prefix in page.url, (
            f"{area} redirected away to {page.url}"
        )

    page.keyboard.press("Control+KeyK")
    page.get_by_role("dialog").wait_for(state="visible", timeout=10_000)
    assert page.get_by_role("combobox", name="Search").is_visible()
    page.keyboard.press("Escape")

    assert_no_console_errors_fn(console_messages)
    assert not failed_requests, (
        "the console made failing requests:\n"
        + "\n".join(f"  {r['status'] or r['failure']} {r['url']}" for r in failed_requests)
    )